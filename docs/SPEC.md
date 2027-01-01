# PicnicPlace — Specification (Draft 0.1)

> Status: **Draft**. Sections marked **[OPEN]** need a decision before work in that area starts.
> Last updated: 2026-12-11

## 1. Summary

PicnicPlace is an open source pick-and-place (PnP) machine controller in the spirit of
OpenPnP. It differs in one structural way: it is **network first**. A headless **core**
process owns the machine (motion, vision, feeders, job execution), and every user interface
is a **client** that talks to the core over a documented network API. The flagship
interface is a modern GUI with a visual style inspired by OrcaSlicer.

The first-class hardware target is the **Opulo LumenPnP**.

## 2. Goals

1. **Separation of control and interface.** The core runs headless on the machine's host
   computer (a PC, mini PC, or SBC). GUIs, CLIs, scripts, and automation connect over the
   network. Closing or crashing a GUI never stops or corrupts a running job.
2. **A documented, versioned API** that third parties can build against (custom UIs, MES
   integration, Home Assistant/OctoPrint-style dashboards, scripted calibration).
3. **A modern, attractive GUI** with sensible defaults, guided calibration, and clear
   visual feedback, while still exposing advanced settings.
4. **Strong vision** built on OpenCV: fiducials, top-camera part and feeder vision, and
   bottom-camera part alignment.
5. **Linux first.** The 1.0 core targets Linux. The core avoids Linux-only assumptions
   outside of driver and camera backends, so macOS and Windows can be added later (see §9).
6. **Approachable for contributors.** A popular language, conventional tooling, a
   simulator so most work needs no hardware, and good tests.
7. **Reliable operation that lowers the operator's load.** A primary reason for the
   rewrite. The machine handles routine trouble itself: it finds pockets and fiducials
   by vision, learns where feeders really put their parts, retries, and counts what is
   left. It asks the operator only for what needs a person (loading parts, clearing a
   jam, a decision it cannot make), in a dialog that says plainly what is wrong and what
   to do, and warns before a run runs short rather than during it. Calibration is as
   hands-off as running a job. The operator's screen shows only
   what running the machine needs (§8.2).

## 3. Non-goals (for 1.0)

- Real-time motion planning on the host. Step generation, acceleration, and kinematics
  stay in machine firmware (Marlin, Klipper, grblHAL, etc.). The core sends motion
  commands; it does not generate step pulses.
- Configuration compatibility with OpenPnP's `machine.xml`. An **importer** for OpenPnP
  configs and part/package libraries is planned for 1.0 (PAR-7, §11.1), but it is not a
  constraint on the design.
- Multi-machine fleet management. The API should not preclude it, but 1.0 targets one core
  per machine.
- PCB design or CAM features beyond importing placement data.

## 4. Language and technology choice

### 4.1 Requirements

| Requirement | Weight |
|---|---|
| Cross platform (Linux for 1.0; macOS and Windows later) | High |
| First-class OpenCV support, hardware acceleration where available | Must |
| Large contributor pool / easy onboarding | High |
| Adequate performance for vision and serial I/O at PnP rates | Must |
| Good networking/API ecosystem | High |

### 4.2 Candidates

| Language | OpenCV support | Acceleration | Contributor pool | Notes |
|---|---|---|---|---|
| **Python** | Official bindings (`cv2`), the most-used OpenCV interface | OpenCL via T-API (`cv2.UMat`) in standard wheels; CUDA needs a custom build | Very large; common among hardware hobbyists | GIL limits CPU parallelism, but OpenCV and NumPy release it. Packaging a desktop app is weaker, which matters less for a headless core. |
| **C++** | Native; OpenCV is written in it | Full: CUDA, OpenCL, Metal via backends, vendor libraries | Large but onboarding is slow | Best raw performance. Highest friction for contributors (build systems, memory safety, slower iteration). |
| C# / .NET 8+ | OpenCvSharp, Emgu CV (third-party wrappers) | Partial, depends on wrapper build | Large | Good cross-platform runtime and async story. Wrappers lag upstream and are less widely used. |
| Rust | `opencv` crate (generated bindings) | Partial | Smaller, growing | Excellent safety and performance; bindings are awkward and builds are painful on Windows/macOS. |
| Java | Official bindings | Limited | Large | What OpenPnP uses. No clear advantage over staying with OpenPnP. |
| Go | GoCV | Partial (CUDA build) | Medium | Nice for network services; vision ecosystem is thin. |

### 4.3 Decision: Python for the core, TypeScript for the GUI

**Core (machine control + vision): Python 3.12+.**

- PnP vision workloads are light: a handful of 1–5 MP frames per placement, processed
  with classic algorithms (thresholding, contours, template matching, minimum-area
  rectangles, circle detection). OpenCV does the heavy lifting in native code, so Python's
  overhead is not the bottleneck; camera latency and machine motion are.
- The real-time-sensitive work (step generation) lives in firmware. The host's job is
  orchestration: send G-code, wait for acknowledgments, read sensors, grab frames. Python's
  `asyncio` fits this well.
- Python is the most common language for OpenCV examples, tutorials, and research, and the
  most likely language for a hobbyist contributor to already know. It is also the natural
  language for user scripting, which OpenPnP supports through JavaScript/Jython.
- Acceleration: the standard `opencv-python` wheels support OpenCL through the T-API, which
  covers integrated and discrete GPUs on all three OSes. Users with NVIDIA hardware can
  install a CUDA-enabled OpenCV build. The vision layer will be written so either path works
  without code changes (see §7.5).
- Escape hatch: if a specific pipeline stage proves too slow, it can be moved to a C++
  extension (via `nanobind`/`pybind11`) without changing the architecture.

**GUI: TypeScript web app** (see §8). Because of the network split, the GUI language is
independent of the core language. A web front end gives the widest pool of UI contributors,
the richest set of modern design tools, and lets the same GUI run in a browser on a tablet
or laptop or as a packaged desktop app.

**Considered and rejected for now:** C++ as the core language. It would give the best
performance and acceleration, but it raises the barrier for contributors more than the
performance gain is worth for this workload. Revisit only if profiling on real hardware
shows Python cannot hold target throughput.

### 4.4 Core stack

| Concern | Choice | Notes |
|---|---|---|
| Runtime | CPython 3.12+ | Evaluate free-threaded builds (3.13+) later. |
| Concurrency | `asyncio` | Vision runs in a thread pool; OpenCV releases the GIL. |
| API server | FastAPI (on Starlette/Uvicorn) | OpenAPI schema generated from code. |
| Schemas & config validation | Pydantic v2 | One source of truth for API models and config files. |
| Serial | `pyserial` + async wrapper | |
| Vision | `opencv-python` (or `opencv-contrib-python`), NumPy | |
| Camera capture | OpenCV `VideoCapture` with per-OS backend (V4L2, AVFoundation, Media Foundation) | Abstracted behind a `Camera` interface so other backends (e.g. GenICam) can be added. |
| Persistence | SQLite (job history, logs, part library) + human-editable TOML for machine config | TOML: unambiguous types, comments, `tomllib` in the standard library. |
| Tooling | `uv`, `ruff`, `pyright`/`mypy` (strict), `pytest` | Type hints required in the core. |
| Distribution | `pip`/`uv` install; Docker image for Linux; later PyInstaller/Briefcase bundles | |

## 5. Architecture

```
 ┌──────────────────────────┐   ┌─────────────┐   ┌───────────────┐
 │  PicnicPlace Studio (GUI)│   │  CLI (picnic)│   │ Scripts / 3rd │
 │  browser or desktop shell│   │              │   │ party clients │
 └────────────┬─────────────┘   └──────┬──────┘   └───────┬───────┘
              │   HTTPS REST + WebSocket events + video   │
              └──────────────────┬────────────────────────┘
                                 │
 ┌───────────────────────────────▼───────────────────────────────┐
 │                       PicnicPlace Core (picnicd)               │
 │  ┌──────────┐ ┌───────────┐ ┌───────────┐ ┌────────────────┐   │
 │  │ API layer│ │ Job engine│ │ Vision    │ │ Config & data  │   │
 │  │ auth,    │ │ planner,  │ │ pipelines,│ │ machine, parts,│   │
 │  │ sessions │ │ executor  │ │ cameras   │ │ packages, jobs │   │
 │  └────┬─────┘ └─────┬─────┘ └─────┬─────┘ └────────────────┘   │
 │       └────────┬────┴─────────────┘                            │
 │        ┌───────▼────────┐                                      │
 │        │ Machine model  │  heads, nozzles, axes, cameras,      │
 │        │                │  feeders, actuators, sensors         │
 │        └───────┬────────┘                                      │
 │        ┌───────▼────────┐                                      │
 │        │ Drivers        │  Marlin (LumenPnP), Klipper, grblHAL,│
 │        │                │  Simulator; Photon feeder bus        │
 │        └───────┬────────┘                                      │
 └────────────────┼──────────────────────────────────────────────┘
                  │ USB serial / USB video
          ┌───────▼────────┐
          │  Machine       │
          └────────────────┘
```

### 5.1 Process model

- **`picnicd`** is a single long-running process per machine. It can run as a systemd
  service, a launchd agent, a Windows service, or in a terminal for development.
- It serves the GUI's static files, so a user can browse to `http://<host>:<port>` with no
  install on the client.
- All machine access goes through one owner task per device (serial port, camera) to avoid
  interleaved commands.

### 5.2 Safety principles

- **The core owns safety.** Soft limits, collision-safe Z, vacuum checks, and motion
  interlocks are enforced in the core, never only in a client.
- **Motion requires a connected client.** The core enables motion only while at least one
  client holds a live event-socket connection. See §5.3.
- **Pause, not a software emergency stop.** The stop for an emergency is physical: an
  E-stop switch that cuts the motors' power or, on machines without one (such as the
  LumenPnP), unplugging the controller or pressing its reset button. An E-stop switch is
  recommended, never required: the LumenPnP's motors are small, and owners should not
  have to change their hardware to run PicnicPlace. Marlin acts on a software `M112` only
  after the move under way (unless built with its emergency parser) and then hangs until
  the controller is reset or power-cycled, so the Studio does not send one. Its **Pause** button, which any client
  may press, holds the machine before its next move or feeder advance: the running
  operation waits, nothing new starts, and **Resume** (by the client in control) carries
  on. **Stop** ends the
  running operation before its next move. Both leave the firmware running and the
  machine homed. The API keeps `POST /machine/estop` for firmware that does act on it at
  once.
- **Nozzles level before homing.** Homing moves the head across the machine before Z is
  known, so a nozzle hanging low can be dragged into feeders, boards or the bed. On the
  LumenPnP nothing can sense it, so every way a client starts homing (Home, and the
  wizard's first stop) first asks the operator to check the nozzles are roughly level.
  This is the one check a client makes rather than the core: only the operator can make
  it. A safe-Z input that reads safe answers it, and homing goes ahead without asking; one
  is recommended, never required. The LumenPnP homes Z by lowering one nozzle until the
  other reaches the switch, which is safe only at X/Y home, where there is open space
  below: the core homes only with the profile's whole home commands, never Z alone.
- **Safe-Z interlock.** A machine profile may declare a physical safe-Z input (a switch
  that reads true when every nozzle is at or above safe-travel height). When present it is
  authoritative:
  - X/Y motion is refused unless the input reads safe, whatever the computed Z position.
  - Before homing, if it reads not safe, homing is refused with nothing moved until the
    nozzles are raised by hand: on a machine that homes X and Y first (as the LumenPnP
    does), homing would drag a low nozzle across the bed. A profile whose home commands
    raise Z before X and Y move says so (`homes_z_first`), and homes anyway. The Studio's
    question before homing says so too, and does not offer to home.
  - If the computed Z position says safe but the input says not safe, Z has lost steps.
    The core stops motion, reports a fault, and requires re-homing (with the nozzles
    raised by hand first, unless the machine raises Z before X and Y move).
  - Machines without the input use a computed safe-Z state, and clients label it as
    computed rather than sensed.
  - After homing, Z must read the profile's `home_z` (where the nozzles are level). If
    the firmware calls level something else, every height would be off and the lift to
    safe Z could drive a nozzle down, so homing fails and the machine stays unhomed.
  - The core can only check the input before sending a move. A firmware-level interlock
    (firmware refuses or halts X/Y motion while the input is unsafe) is the stronger
    guarantee and is recommended where firmware supports it.
- **Moves travel at safe Z.** A move that changes X or Y first raises every nozzle to
  travel height (if any is below safe Z), then moves X, Y, and rotation, then lowers Z to
  its target. Jogs never move Z on their own: an X or Y jog with a nozzle below safe Z is
  refused, so the operator decides when Z moves.
- **Nozzles come down gently.** A nozzle going down slows to 10 mm/s for its last 2 mm,
  whatever the machine's speed, so it meets a part, a pocket, or the board gently. On a
  real LumenPnP at a quarter of full speed, Z ran at 100 mm/s, a jab onto the part.
- **Control lease.** Many clients may observe; only one holds the **control lease** at a
  time and can move the machine or switch outputs. Leases can be requested, handed over,
  or forcibly taken with confirmation.
  - A client that commands motion while no one holds the lease takes it implicitly, so a
    single operator never has to think about it.
  - Taking the lease from another client needs an explicit `force`, which clients confirm
    with the user first.
  - Motion requests name the sending client (the ID from the event socket's `hello`,
    in the `X-PicnicPlace-Client` header). The client must be connected; one-shot
    requests from nowhere cannot move the machine.
  - Pause, stop and the emergency stop need no lease: any client can pause or stop the
    machine. Resuming needs control.

### 5.3 Client presence rules

- **Presence** means at least one authenticated client has an open WebSocket on
  `/api/v1/events` and is answering heartbeats. One-shot REST calls do not count.
  The Studio's heartbeat comes from a dedicated worker, because browsers slow a hidden
  tab's own timers (Chrome to once a minute) far below the heartbeat timeout; on a real
  run (2026-11-20), the Studio twice missed its heartbeat and the machine stopped mid-move.
  Observer clients count; the point is that a person can see the machine.
- **Manual motion** (jog, move, actuators) is allowed only from the lease holder while it
  is connected. If the lease holder disconnects, manual motion stops immediately and the
  lease is released.
- **Jobs survive disconnects but pause.** If no clients are present, a running job
  pauses. The job is not ended and its progress is kept.
- **Grace period.** The pause triggers after the last client has been gone for a short,
  configurable time (default 5 s), so a browser reload or a Wi-Fi blip does not interrupt
  a job.
- **Safe pause point.** The job pauses at the next safe point: the current move finishes,
  the head goes to safe Z, and vacuum stays on so a part already picked is held on the
  nozzle. A part on the nozzle is not placed before pausing; the job continues with it
  on resume. (A vacuum check runs on resume in case the part was lost while paused.)
- **Resume is manual.** A job paused for lost presence resumes only when a client
  reconnects and an operator chooses Resume. It never resumes automatically.
- The CLI's `run` command stays connected while the job runs (it follows progress), so
  it counts as presence. Detaching from a job leaves it to pause unless another client is
  connected.

### 5.4 The Creator and the machines

Preparing jobs and running machines are split into two programs, because they are
different work done by different people, often in different places.

```
 Engineers' browsers                         Operator at each machine
        │                                              │
 ┌──────▼──────────────────────┐          ┌────────────▼─────────────┐
 │ PicnicPlace Creator (server)│◄─────────┤ picnicd (the core)       │
 │ accounts, library, house    │ the core │ + the operator app       │
 │ parts, jobs and revisions,  │ connects │ calibration, learned     │
 │ problem reports, machines   │ out      │ corrections, job cache,  │
 └─────────────────────────────┘          │ reports waiting to send  │
                                          └────────────┬─────────────┘
                                                       │ USB
                                                    Machine
```

- **The Creator** is a website and server for engineers. It holds the parts library
  (with a library that ships with PicnicPlace, under the site's own, the way built-in
  profiles sit under local ones), house parts, the KiCad importer, every job and its
  revisions, and the problem reports operators send. It is the **source of truth** for
  all of these. Engineers sign in with their own accounts, so every change to a job is
  recorded with who made it.
- **The core** keeps only what belongs to its machine: the machine's local profile and
  calibration, what it has learned (pick corrections, feeder positions), what is loaded
  on it, a cache of the job revisions it has been given, and the reports and run records
  it has not yet sent. It serves the **operator app** (§8.2).
- **Where the Creator runs.** The same Creator server runs:
  - **on the machine's own computer**, beside the core, for a small site with one
    machine (the default; the core finds it and pairs with it by itself);
  - **on a server of its own** (in the building or in the cloud), shared by several
    engineers and several machines.

  It is built so that it could also be offered as a hosted service, which assumes
  nothing about being on the same network as the machines. PicnicPlace does not run such
  a service: whether to is decided later (§13). Many owners will not want their board
  designs on someone else's server, so self-hosting always remains the main way.
- **The core connects out to the Creator; the Creator never connects in.** The core pulls
  the jobs published to it and pushes problem reports, run records, its calibration
  status, and what is loaded on it. This works through any firewall, and it keeps the
  safety line simple: **a Creator can never move a machine.** It can only offer jobs;
  an operator at the machine chooses to run one. Machine control stays on the
  machine's network, as §6.3 says.
- **Pairing.** A core is attached to a Creator the way a device is paired: the core
  shows a short code, an engineer with the right to manage machines enters it in the
  Creator, and the core is issued its own token, which can be revoked. A Creator on the
  same computer pairs without asking.
- **Machines run offline.** A job revision the core has cached runs to the end without
  the Creator: a revision holds everything needed to run it, nothing during a run waits
  on the network, and reports and run records wait in a queue until the Creator can be
  reached. A core never paired with a Creator can still run a job file loaded from disk.

#### Job revisions

- Each time an engineer saves a job, the Creator keeps it as a new **revision** that never
  changes afterward: a number, a hash of its contents, who made it, when, and a short
  reason ("Fixed U3's rotation, from report 12"). A revision can be compared with any
  other in plain terms ("U3: rotation 90° → −90°", "C12 now uses HOUSE-C0603-100N").
- A revision is **published** to one or more machines when it is ready to run. A machine
  only runs published revisions, and each run's record names the revision, so it is
  known which boards were built from which revision.
- A revision is **self-contained**: the boards and panel, the placements, fiducials, and
  a copy of every part, footprint, and tape it uses, with their vision settings. It does
  not depend on the library as it is later, so a job runs next year as it did today.
  Its file form (§8.2) is how a job moves to a machine with no Creator, and its format
  is text that compares well in Git, for owners who want to keep jobs there too.
- **Today** (before the Creator exists), the core keeps revisions beside each job's
  working copy: Prepare publishes the saved job as the next revision, with the author's
  name and what changed; each revision's file can be downloaded, and a job file can be
  loaded from disk. A part or footprint the library lacks is named in the revision
  rather than guessed. A run runs the job's newest revision (or one asked for), with
  parts, footprints, and tapes from the revision's copy of the library; a job not yet
  published can be planned but not run. Where the panel sits on the bed and the board's
  height are the machine's **setup** for the job, kept apart from the job and its
  revisions, so a job loaded from a file is placed on the bed without changing it.

#### Problem reports

An operator does not fix a job at the machine; they say what is wrong, and the engineer
fixes it.

- **Report a problem** is one button on the current step of a run (and on any step
  already done). The operator picks a reason (placed turned, wrong part, part missing,
  will not pick, does not fit the nozzle, something else) and may add a few words.
- The core adds the rest by itself: the job and revision, the placement, part, feeder,
  and tape, a frame from each camera, and where the head was. The report is sent to the
  Creator (or waits in the queue).
- In the Creator, reports are listed on their job, each pointing at its placement. An
  engineer fixes the job and publishes a new revision, which closes the reports it
  answers and says so.
- An operator who is also trusted to change jobs has an **Open in the Creator** button
  instead of making do; whether it appears is a permission of their account, not a
  separate program.

#### House parts and where parts live

- **House parts.** A library part can be marked as a **house part**: one kept in stock
  and on the machine, to be used in designs wherever it fits (a 100 nF 0603 capacitor, a
  10 kΩ resistor). When a board is imported, the Creator suggests a house part for any
  part with the same value and footprint ("C12 is 100 nF 0603: use HOUSE-C0603-100N?").
  The list of house parts can be exported for designers, so boards use them from the
  start.
- **Where a part lives is a property of its reel, not of the part.** A reel is one of:
  - **fixed in a slot**: it lives in one slot on one machine for every run (house parts,
    usually);
  - **on its own feeder**: it stays loaded on one feeder, which is put on the machine
    when needed and stored otherwise. It is tied to the feeder's ID, so the machine knows
    where the part is whichever slot the feeder goes in (Photon feeders give their ID
    on the bus; §7.4);
  - **loaded for a job**: put on a feeder, strip, or tray for one job and taken off after.
- **The job only says which parts it needs.** When a run is set up, the machine works out,
  part by part, what is already there, which stored feeder to fetch, and what must be
  loaded, and gives the operator a short setup list in an order that changes the least
  (§8.2). In the Creator, each job shows what it will take to set up on each machine
  ("14 parts: 10 in fixed slots, 2 on stored feeders, 2 to load"), which is a reason to
  prefer house parts.
- What is physically loaded is known by the machine (it scans its feeders), and the core
  reports it to the Creator. What is meant to be where (a house part's slot, which
  stored feeder holds which reel) is decided in the Creator.

#### Later: more than one machine on a job

A job's plan names the machine for each placement rather than assuming one machine does
all of them, so a job can later be split across machines (one places half the parts,
the next the rest, doubling the feeders a job can use). Splitting raises its own
questions (which parts first, finding the fiducials again on the second machine, moving
the panel between them), answered by the Creator's planner when it is built.

## 6. Network API

### 6.1 Transport

| Channel | Purpose | Format |
|---|---|---|
| REST over HTTP(S) | Resources and commands (config, parts, jobs, motion requests) | JSON, described by OpenAPI 3.1 |
| WebSocket `/api/v1/events` | Server-to-client state, progress, logs, alerts; low-latency jog/E-stop from client | JSON messages with a `type` field |
| Video | Live camera feeds | MJPEG over HTTP (always available) and WebRTC (preferred for Studio). See §6.5. |

Alternatives considered: gRPC (strong typing, streaming) was rejected as the primary API
because browsers cannot call it directly. MQTT may be offered later as an optional bridge
for factory/home automation.

### 6.2 Principles

- **Versioned** under `/api/v1/…`. Breaking changes require a new version.
- **Schema first.** The OpenAPI document is generated from Pydantic models and published.
  The GUI's TypeScript client is generated from it, so the GUI cannot drift from the API.
- **Long-running commands are operations.** Commands such as `home`, `calibrate`, or
  `run job` return an operation ID immediately; progress and results stream over the event
  socket and are also available at `/api/v1/operations/{id}`.
- **Everything the GUI can do, the API can do.** The GUI uses no private endpoints.
- **Units:** millimeters, degrees, seconds, in all API payloads and config files.

### 6.3 Security

- Default bind is `127.0.0.1`. Binding to the network is an explicit setting.
- When network-bound: token authentication (API tokens for scripts; login for the GUI),
  and TLS with a self-signed certificate generated on first run, or a user-supplied one.
- **1.0: single shared secret.** One token/password grants full access. This fits the
  common setup of one operator with a GUI running at the machine.
- **Built for more later.** Every request is resolved internally to a `Principal`
  (identity, client kind, and permission set), and every endpoint declares the
  permission it needs (`view`, `motion`, `job`, `config`). In 1.0 the one principal has
  all permissions, so adding the features below does not change the API.

#### Planned next: local-only motion

Expected soon after 1.0: remote clients can watch, but anything that causes motion must
come from a client flagged as **local**, meaning physically at the machine.

- **Local clients:**
  - Connections over loopback (a GUI running on the machine's host computer) are local
    automatically.
  - Other devices, such as an ESP32 touchscreen mounted on the machine, become local by
    **pairing at the machine**: the device shows a short code that is confirmed on an
    already-local client (or the reverse). Pairing issues that device its own token
    flagged local, which can be revoked.
  - IP address or subnet alone is not used to decide "local," since it is easy to spoof
    on a LAN.
- **Remote clients** get `view` (and optionally `job` actions that do not move the
  machine, such as editing a job), but not `motion`.
- The control lease (§5.2) can only be held by a local client.
- Presence (§5.3) may later be tightened to require a local client, not just any client.

#### Later: user roles

`observer` (view only), `operator` (run jobs, jog), and `admin` (change config, manage
users), layered on the same permission model.

### 6.4 Sketch of resources

```
GET    /api/v1/machine                 machine description and live state
POST   /api/v1/machine/home
POST   /api/v1/machine/estop
POST   /api/v1/machine/jog             (also available over the WebSocket)
POST   /api/v1/machine/move
GET    /api/v1/cameras                 list; /cameras/{id}/stream for video
POST   /api/v1/cameras/{id}/snapshot
POST   /api/v1/vision/run              run a pipeline against a camera, return results + debug images
GET/PUT /api/v1/config/...             machine configuration
CRUD   /api/v1/parts, /packages, /feeders
CRUD   /api/v1/jobs                    import boards, edit placements
POST   /api/v1/jobs/{id}/run | pause | resume | stop | step
GET    /api/v1/operations/{id}
POST   /api/v1/lease                   request/release control lease
```

### 6.5 Video streaming

Live video is for people only. Vision always runs inside the core on raw, uncompressed
frames, so stream compression never affects placement accuracy.

Besides the machine's cameras, the config may name **monitor cameras**: webcams for
watching the machine itself, such as one in front of it looking at the head and the bed.
They stream and capture like the others and appear in the Studio's camera list, with no
crosshair. Vision never uses them, and they are not part of the machine profile.

A real camera on Linux has its **exposure, gain and white balance** set from the config
(`exposure_ms`, `gain`, `white_balance`, each left as the camera is when unset) whenever
it opens, through V4L2 controls on a handle of its own, so the stream does not stop. They
can be tried live through the API (`PUT /api/v1/cameras/{id}/controls`, with control),
and are kept until the core restarts; the config, which the core never writes, keeps them.
A LumenPnP's top camera came set to a fixed 7.8 ms exposure with no gain and its white
balance fixed at 4000 K: black tape was half pixels darker than 8 of 255, and the white
ring light looked blue.

The core offers two transports from one capture pipeline per camera:

| | MJPEG over HTTP | WebRTC |
|---|---|---|
| Role | Universal fallback; embedded and simple clients | Default for Studio |
| Client support | Anything that can decode JPEG: browsers, `<img>` tags, scripts, ESP32-S3/P4 displays | Browsers, native WebRTC libraries |
| Latency on LAN | Low (one frame plus encode) | Low (about 100–200 ms with jitter buffer) |
| Bandwidth | High (roughly 5–20 Mbit/s per 1080p stream) | Low and adaptive (roughly 1–4 Mbit/s) |
| Wi-Fi / remote | Struggles | Good; adapts to the link |
| Host cost | JPEG encode is cheap; often native from UVC cameras | H.264/VP8 encode. The Raspberry Pi 5 has no hardware video encoder, so this is software encode there. |
| Complexity | Very low | Signaling, ICE, codec negotiation (`aiortc`) |

Requirements:

- **MJPEG stays a permanent, supported endpoint.** Clients can request resolution, frame
  rate, and JPEG quality (e.g. `?width=320&fps=10&quality=70`) so small displays such as
  ESP32-based control panels receive a stream they can decode. A single-frame JPEG
  snapshot endpoint is also provided.
- **Embedded clients do not need video.** An ESP32 control panel should work with the
  REST and WebSocket API alone; video is optional for it.
- **WebRTC** is negotiated over the existing authenticated API (no separate signaling
  server), LAN-only by default. Studio uses WebRTC when available and falls back to MJPEG.
- **Overlays are data, not pixels.** Crosshairs, detected features, and vision results are
  sent as vector data over the event socket and drawn by the client, so they stay sharp
  at any stream quality and work with both transports.
- **Frame timestamps** are attached to frames on both transports so clients can line up
  video with machine position and overlay data.
- When no client is watching a stream, the core stops encoding it.
- **Endpoints (built in M1):** `GET /api/v1/cameras`, `.../{id}/snapshot.jpg`, and
  `.../{id}/stream.mjpg` with `width`, `fps`, `quality`, and `frames` parameters. Each
  JPEG carries `X-Timestamp` and `X-Frame` headers. Media endpoints also accept the token
  as a `token` query parameter, since `<img>` tags cannot send headers. Each camera
  captures once however many clients watch, and stops a few seconds after the last
  leaves. The simulator renders synthetic views from the machine state (bed, a demo board
  with fiducials, feeder tape, nozzles and held parts) that match the machine geometry,
  so vision can be tested against known truth.

## 7. Core subsystems

### 7.1 Machine model

A declarative, data-driven model, loaded from config:

- **Axes** (X, Y, Z per nozzle or shared, rotation per nozzle), with limits, safe Z, and
  backlash compensation settings. A rotation axis is either continuous (a rotating
  coupling on the vacuum line, as on the LumenPnP) or kept within its limits: on a head
  whose hoses or wires would twist, every turn goes to the same angle a whole number of
  turns away that lies within the limits, the nearest to where the nozzle is, so it never
  winds up however many parts it turns.
- **Head** containing **nozzles**, **cameras** (top/"down-looking"), and **actuators**.
- **Fixed cameras** (bottom/"up-looking").
- **Nozzle tips** with sizes, vacuum thresholds, and tool-changer positions. Today the
  profile lists the kinds of tip (an ID, a label, and the diameters of its hole and its
  end and its length, where known; the LumenPnP's are Samsung CP40-style, named for the
  hole, with sizes from Samsung's table and lengths from Opulo's models), and the operator
  says which is fitted on each nozzle; that is kept in the data directory, not the
  profile. Each nozzle's Z offset and vacuum levels are measured and kept for each tip it
  is calibrated with, and come back when that tip is fitted again. The head view draws
  each tip's end to its size, and so does the simulated bottom camera. Calibrating the
  bottom camera finds the tip by its hole (the nozzle's rings behind it are farther away
  and would give a wrong scale), looks for a circle the fitted tip's size, and says how
  big its end looked, noting one that looks unlike the tip said to be fitted; tips are
  named by the size of their end or hole. Checking the fitted tip by camera before a run
  is planned.
  Changing tips by hand is done with the head at the front, the machine asking which tip
  is on each nozzle (section 8.2). Which tips suit which parts is decided by size and
  learned from picks: the core keeps, for each part and tip, the parts picked and the
  empty picks (`tip-picks.json`), and leaves out a tip that never picked a part where
  another has. Tip changes in a run and tool changers are planned.
- **Feeders** (see §7.4).
- **Actuators and sensors**: vacuum pumps, valves, lights, vacuum pressure sensors.
- **Transforms**: camera-to-nozzle offsets, camera pixel scale (units per pixel at a given
  Z), lens distortion calibration, nonsquareness/skew compensation.

The model comes in layers, merged in order (tables key by key, lists of tables item by
item by their `id`, anything else replaced):

1. **Built-in profile** for the machine model: its design facts. A later model
   `extends` an earlier one and gives only what differs, such as a standard discard
   tray.
2. **`[[machine.locations]]` in the config**, for owners who keep places there.
3. **Local profile** (`local-profile.json` in the core's data directory): what is true of
   this one machine. The Studio writes it. The discard and park locations are set on
   the setup wizard's discard and park page by centering the top camera on them, and
   take effect at once.
   Bring-up findings (axis directions, measured keep-outs) are saved there with **Save
   to this machine** and take effect when the core restarts. A local value can be reset
   to fall back to the layers under it.

Which machine the core runs, and how it reaches it (the profile, the driver, the serial
port, and the cameras with their flips), come from the config laid over the setup
wizard's choices: `machine-setup.json` in the data directory, written by the wizard and
used when the core next starts (it restarts itself when the wizard asks, if `picnicd`
started it). Anything the config file or the command line sets wins, and the wizard shows
it as set there. The core never edits the config file.

The config holds how the machine is run (serial port, cameras, speed, preferences), not
what it is, and the core never writes it. Speed is a fraction of each axis's profile
maximum: `speed_scale` for every axis, and `axis_speed_scale` for any axis that should
differ (Z slower than X and Y, say). A move is capped by the slowest of its axes.

### 7.2 Drivers

A `MotionDriver` interface with implementations:

| Driver | Priority | Notes |
|---|---|---|
| **Simulator** | 1.0, first | Simulated motion and synthetic camera images. Required for CI and contributor development without hardware. |
| **Marlin (LumenPnP)** | 1.0 | G-code over USB serial, `ok`-based flow control, position reports, vacuum sensor reads, RS-485 passthrough for Photon feeders. A move's wait for its end (`M400`, which holds the link) is sent only as the move should be ending, so sensor reads and feeder packets go out while the head travels. The machine-specific G-code lives in the machine profile's `[marlin]` table, with named firmware variants. A fake LumenPnP firmware (`fake-marlin`) lets the real driver run without hardware. |
| Klipper (via Moonraker API) | Post-1.0 | |
| grblHAL / Smoothieware | Post-1.0 | |

Driver responsibilities: connect/handshake, queue commands with flow control, report
position and status, wait for motion completion, read sensors, issue immediate stop.

### 7.3 Job engine

- **Import** placement (centroid) files from KiCad, Eagle/Fusion, Altium, and generic CSV
  with column mapping. Import BOMs to link placements to parts.
- **Board setup**: board origin and rotation via fiducials (2+ fiducials; affine fit with
  3+), panels/arrays, and bottom-side placements.
- **Planner** orders placements to minimize travel and nozzle-tip changes, and to use
  multiple nozzles in parallel (pick N, align N, place N).
- **What runs** is a job's published revision (§5.4), set up as the machine keeps it
  (where the panel sits, the board's height), with the revision's own copy of the parts,
  footprints, and tapes.
- **Executor** runs the plan as a state machine with pause, resume, single step, skip, and
  retry. A run can start in step mode: it finds the board, then pauses before the first
  part, and each step places one batch. **Check fiducials** finds a job's board and shows
  the fit, each fiducial's offset, and a button to look at each one, placing nothing (it
  works with every placement turned off). Every step emits events. Errors (mis-pick, vacuum failure, vision failure) stop or
  retry according to policy and ask the operator through the API when needed.
- **History**: each run records placements, timings, vision results, and errors in SQLite.

### 7.4 Feeders

A `Feeder` interface: `prepare()`, `feed()`, `pick_location()`, plus optional vision
correction. Implementations:

- **Photon feeders (LumenPnP)**: addressed over RS-485 through the motherboard. Support
  discovery, address assignment, feed, and status. 1.0. Done so far:
  - Slots come from the profile's feeder banks (pick location, pitch, tape direction,
    and each slot's bus address). The owner's feeder setup (`feeders.json` in the data
    directory) holds which part each feeder holds, by feeder ID, so the part follows the
    feeder and its reel to another slot, and each slot's pick correction. It also keeps
    what the last scan found in each slot: after the core restarts, the plan and the
    Studio show that until the next scan, and feeding waits for that scan (a run scans
    first anyway), which initializes the feeders. Nothing is sent on the bus at startup.
  - **A pick's feed overlaps the head's travel.** A feeder moves its tape by itself once
    told to, so a pick tells it, then the head travels at safe Z to where the pick
    starts (the top camera over the pocket, or the nozzle over the part), and only then
    asks the feeder whether it has finished (on a LumenPnP its packets share the
    motherboard's serial link, which a move holds only as it should be ending). The camera
    looks, and the nozzle goes down, only once the tape has moved. On a real 179-part
    board, waiting for feeds before moving took 171 s.
  - **A run feeds one pick ahead.** Travel is shorter than a feed, so the head still waited
    about 1 s at each pick, or 3 s on a change of feeder: 4 of a real 205-part board's 49
    minutes. Once every part of a batch is known to be on its nozzle, and before they are
    placed, the run tells the next batch's feeders to bring their parts; the pick waits
    only for what is left of the feed. Two picks in a row from one feeder still wait for
    the second. Not before then, as an empty pick is tried again from the same pocket;
    not after a miss, when the camera looks before the tape is fed; and not in step mode
    or before a pause. A part waiting in its pocket is kept with its feeder's ID
    (`fed-ahead.json` in the data directory), so a pause, a stop, a restart, or a move to
    another slot does not feed past it. Feeders may be handled during a pause: if the
    first pick of such a part comes up empty, the next try feeds.
  - Pick corrections are taught by eye, or found from the feeder's alignment fiducial,
    which sits at a fixed place on the feeder's design (in the profile; it can also be
    measured once by eye): every slot is calibrated by finding its feeder's fiducial
    with the top camera.
  - **Rails are calibrated first**, once, at setup: where each rail really is depends
    on how the machine was assembled. The core finds the fiducials of the two feeders
    farthest apart on a rail (the feeders already mounted; only if a rail has fewer
    than two, far enough apart, does it ask for feeders at its ends). Fitting the
    profile's rail to them (a shift, a turn, and a stretch) places every slot between.
    It searches around where it expects each fiducial, about 10 mm along the rail and
    25 mm across it (one real rail was 17 mm across from its profile's place), nearest
    first; if that fails, it asks the operator to jog the camera onto it. A feeder's
    fiducial is bright copper, so only bright marks are taken: the dark sprocket holes
    of loose tape lying near it are round and about its size, and on a real machine one
    was taken for it. Feeder corrections that all come out alike later say the rail has
    moved. Each fiducial found is then touched with a nozzle (sniffed, as for a height
    by touch: §7.7) for the height of the feeder's nose there, and so how level the rail
    is: a real LumenPnP's rails were about 0.7 mm lower at the left than at the right,
    and picks at the left end missed. No part heights are known yet, so the first touch
    searches from safe Z to the bottom of the nozzle's travel; each after it only 3 mm
    either side of the last nose found, so a fiducial that does not seal does not drive
    the nozzle down again. A nozzle seals on a Photon feeder's fiducial (tried on a real
    one).
  - **At the start of a job** the feeders are scanned again, so a feeder moved or
    swapped since the job was planned is picked from where it is now (a part no longer
    loaded pauses the run). On the first pick from each feeder in the run, its fiducial
    is found (near where its last fix, or else its calibrated rail, puts it, searching
    wider if needed) and the pick location set from it, so feeders the job does not use
    cost nothing. The fix belongs to the feeder (its ID), not the slot, since each
    feeder's fiducial board sits a little differently: another feeder put in the slot
    does not use it. A feeder may also put its pocket off from where its fiducial says;
    teaching its pick location over the pocket keeps that as the feeder's own offset from
    its fiducial, by its ID, and every fix after keeps it. A version 2 Photon feeder (a
    window over its tape) has no fiducial: its pick location, taught over a pocket for the
    feeder in the slot, is used as taught. Picks with no correction ("off") skip this.
    Its window also covers the sprocket holes, and its feeds may stop short (on a real
    LumenPnP, 1.4 to 2.0 mm, at times with the part still under the cover film; a quarter
    of its blind picks came up empty, against 2.5% for version 1 feeders), so **auto**
    looks with the top camera at every pick from it, and finds the pocket by its edges
    (below).
  - The **auto** pick correction finds the pocket from the sprocket holes on that first
    pick (and while nothing is learned of a feeder), then keeps picks centered with the
    bottom camera. It goes back to the top camera for the next pick after an empty pick
    (the vacuum said no part was held) or a part the bottom camera could not find, and
    for the next three after a part sat more than 0.3 mm off the nozzle's center (a
    feeder stepping unevenly, which learning cannot follow); the top camera's picks keep
    teaching the bottom camera meanwhile. A version 2 Photon feeder's picks always use the
    top camera. Trays, with no sprocket holes, always use the bottom camera.
  - Feeders do not step exactly and their errors add up, so the pick pocket can be found
    at pick time from the tape's sprocket holes: EIA-481 fixes each pocket's place
    relative to them (2 mm along the tape, F across). Errors over 2 mm along the tape
    cannot be told from the next pocket. A feed the feeder does not answer (on a busy bus a
    reply can be lost though the tape moved) does not stop the pick: the pocket check and the
    vacuum tell, and only a pick that then fails says the feeder did not answer. A reply
    can also come late, and be read as the answer to the feeder's next packet (about once a
    board on a real LumenPnP): a late answer to a poll is asked again, and one read in place
    of a feed's own answer goes on as a feed not answered. A sniff for a
    part's top that finds nothing searches once more, 1 mm further down (a real LumenPnP's
    feeder rails were 0.6 to 0.9 mm lower at one end). Later picks go the profile's
    `pick_press` (0.3 mm on a LumenPnP) below the top it found: with suction on, a light part
    can jump up to a tip stepping slowly down to it, so its top is found a little high. Holes are looked for as faint round
    marks: in each pixel's brightest channel, not gray (under a real LumenPnP's blue top
    light, gray kept a tenth of the contrast between light tape and its holes), at 29
    threshold levels spread across the frame's own range of brightness (its 1st to 99th
    percentile, at least 32 of 255 apart), so a dim frame is cut as finely as a bright one.
    On 83 real strip pockets that found two or more holes at 26, where gray at fixed levels
    had found them at 1. Fiducials, nozzle tips and the disc keep gray at fixed levels: the
    bottom camera's tips are seen better in gray, and a fiducial's strength is how many
    fixed levels find it. Where fewer than two are found, they are looked for by their
    shape: within 1 mm of the hole line, places that match a dark (or bright) hole-sized disk in a ring of
    tape, at least 0.6 of a perfect match, with tape both before and after along the line,
    and in line with the likeliest one (within a tenth of a hole across). That needs no
    particular brightness: on a real LumenPnP's strips of black tape in black and red
    holders the holes were plain to see but too faint for gray round marks; matched, 72 of 83
    pockets gave two or more holes, and none disagreed with the rims; a hole cut through
    by a strip's end, 0.2 mm off the line, is left out. Still fewer than two, they are
    looked for again by their rims (a
    Hough transform for circles of the holes' size, on the frame with its contrast evened
    out), keeping those on the hole line a whole sprocket pitch apart. In black tape on a
    real LumenPnP's Photon feeders each hole shows the feeder's bright tooth in a dark ring
    that merges with the tape, and a strip's holder can cover part of a hole: neither is a
    round mark, but enough of each rim shows (on real frames, the pocket found within 0.2 mm
    of the hole in an empty pocket's middle); rims count only as two or more holes, as one
    may be a round letter on a part. Holes still not found are looked for by their rhythm:
    in narrow bands along the hole line, up to 0.6 mm either side of it, the band darkening
    most strongly every sprocket pitch is the one through the holes, and each dip at least
    20 levels (of 255) darker than the tape halfway to the next is a hole, if the holes
    found are about as dark as one another and clear of how much the line's brightness
    varies elsewhere (a holder's machined rail darkened twice a pitch apart). As the
    weakest evidence, it may move the pocket no more than 0.75 mm. With no holes found at
    all (a version 2 Photon feeder's window covers them), the pockets are found by their
    own edges: along the pocket line, the place and length that put a sharp edge at both
    ends of every pocket in view, a pitch apart, the length looked for only from the part's
    outline along the tape plus 0.05 to 0.6 mm (the land between pockets is edged the same
    way, and is the pitch less a pocket long), and taken if those edges are on average six
    times as sharp as the line's median edge (on a real machine's version 2 feeders 9 to 27;
    on the bed beside them under 4.3). On paper tape whose holes show, it agreed with them
    within 0.12 mm. A pocket so found more than 1 mm from the pick location is fed to it
    (the feeder moves its tape the rest of the way, to a tenth of a millimeter), not picked
    where it is: toward the window's ends the cover film or the window's edge may lie over
    the part. If no pocket is seen after feeding on, it feeds and looks again, twice at most,
    then picks where the feeder's setup says, for the vacuum and the bottom camera to check,
    rather than pause the run. Parts lying loose are not looked for there: without the holes, the window's
    edge is not told from a part's. That finds holes half covered by a strip
    holder's rail (two real strips), but only along the tape: across, the pocket stays
    where the strip was taught. A strip's first and last parts must be taught the way its
    tape feeds (the first is the part a feeder would bring to the pick first), which puts
    its holes on a known side; once its last part is taught, the top camera checks they are
    there, and says so if they are on the other side instead (one real strip was taught the
    wrong way round). Holes are never looked for on the other side to pick: another strip's
    holes may lie there. A cut strip ends half a pocket past its first part, so a view of
    a pocket at either end may hold one hole and part of another (on a real strip, one and
    a half): with fewer than two seen, the camera looks again half a pocket toward the
    strip's middle. Where no holes can be seen at all, the pick goes where the
    feeder's setup or the strip's teaching says, and the bottom camera finds the part on
    the nozzle as for every pick.
  - In paper tape, with the part's body known from its footprint, the same picture also
    says whether the pocket holds a part, and whether any part lies loose on the tape (as
    0603 resistors did on a real LumenPnP, jumping out as the cover tape was peeled). A
    pocket with a part has much of its middle as dark as a part's body, or (a gray ceramic
    capacitor, whose body is no darker than an empty pocket's floor) bright metal ends where a
    part's ends would lie; an empty one shows its paper floor. A pocket seen empty is fed past once and looked at again (past the
    last pocket of a reel's empty leader, say). One seen empty after that is tried
    anyway, and the vacuum tells: a gray ceramic capacitor looks to the camera just like
    an empty pocket (on a real LumenPnP, 0.02 to 0.04 of its middle dark, against 0.95 or
    more for a black resistor). A run tries a pick three times before pausing; after a
    miss it does not feed first but looks, so a part still in its pocket is tried again,
    not fed past and lost. (A strip on the bed, with nothing to feed, takes
    an empty pocket for an empty pick, and a run tries its next pocket.) A loose part
    pauses the run, saying where it lies. Of two pockets about as near the pick
    location (within 0.5 mm of 2 mm either way; real feeders stopped 1.9 and 2.0 mm off),
    the one holding a part is taken. Embossed tape shows the feeder through clear pockets,
    so it is not judged. The Feeders workspace draws the pocket taken on the top camera's
    picture (green with a part, amber empty) and rings loose parts in red; the footprint
    with pin 1 marked, to compare with the part in the tape, is planned.
  - Or the bottom camera keeps picks centered instead (suggested on the LumenPnP
    Discord): how far off the nozzle's center it sees each part says where that part
    really lay when it was picked, and each feeder (slot, strip, or tray) learns the
    offset from where its setup puts its parts: an even average of its first four picks,
    then each new pick counting for a quarter. Picks more than 1.5 mm off center are
    not learned from, and the offset is capped at 3 mm. It saves the top camera's trip
    before each pick, but cannot follow an error that changes from part to part, such
    as a feeder that steps unevenly. Teaching, calibrating, or moving a feeder, or a
    different Photon feeder in the slot, starts it again.
  - Which one is used is the owner's choice (`machine.pick_correction` in the config:
    `top`, `bottom`, or `off`), and each run or single pick can choose again. The bottom
    camera learns, and keeps score of how far off center each way's picks have been,
    whichever is chosen, so the two can be compared on the machine. Trays have no
    sprocket holes, so they use what it learned unless the choice is `off`.
  - The simulator has Photon feeders on its bus (and the fake firmware answers `M485`),
    with tape, parts from the library, a fiducial, a fixed error per slot, and feeders
    that step 1% long, so all of the above runs without hardware.
- **Strip and tray feeders** (fixed feeders: cut tape on a fixture, or a grid of parts in
  a tray), supported. Each is kept in the feeder setup by ID (T1, T2, ...) with its
  part, the first part's location, the step along a row and from row to row, the
  number of parts and rows, a pick height, and how many parts have been taken. Parts
  are taken along each row, then row by row; every pick moves on to the next part, but
  one the vacuum says came up empty gives its pocket one more try first: the part may
  still lie in it (on a real LumenPnP, a tip had stopped short of a part sitting lower
  than the rest), and the try looks with the top camera and searches down for the part's
  top. A pocket the camera sees empty, or a second empty pick, moves on. The first part, the end of the first row, and the last part are taught
  with the top camera; on a strip whose tape's pitch is known, the first and last
  parts also give the number of parts. A strip's parts take their angle from the part's tape, and its
  next pocket can be found from its sprocket holes (the camera looks at the holes, since
  on wide tape they are out of view from the pocket); a tray's parts have one angle.
  The planner uses feeder slots first, warns when a strip or tray has fewer parts than
  the job takes from it, warns of a part whose footprint is not the board's where it
  goes (unless their pads are the same: the same places, pin 1 on pin 1), and lets a part on tape too wide for the feeders come from a
  strip. An empty one pauses the run until the operator marks it refilled, with the nozzles
  raised and the head moved to the owner's park location (or, without one, to the back
  of its travel) so it is out of the way. The machine
  map shows each with the parts left.
- Push-pull/drag feeders and tube feeders. Post-1.0.

### 7.5 Vision

- **Pipelines** are defined as data (a list of stages with parameters), editable in the
  GUI with live preview, and stored per part/package/feeder. Users can also write a
  pipeline stage in Python.
- **Built-in pipelines**: fiducial locate, bottom-vision part alignment (rectangle/
  body/lead fit), sprocket hole detection, nozzle-tip runout calibration, camera
  calibration (checkerboard/ChArUco).
- **Bottom-vision alignment** finds the part's outline first: everything bright about the
  nozzle, its body and its metal, boxed. The angle nearest the tape's gives a start; the
  footprint's pads are then fitted to the metal from there, which places a part whose
  leads stand off its body by its leads. A body looks the same turned 180°, but a
  SOT-23's or a diode's pads do not: for those the pads are fitted both ways round, and
  the better fit is taken, saying the part sat turned in its tape. With no metal to fit
  to (an 0603 under full white light showed its tin ends and white underside as one
  saturated rectangle, on a real LumenPnP), the outline alone places it, matched to the
  footprint's body or to its pads' extent; a part whose pads are not symmetric then
  takes its way round from the tape, and the message says so.
  An outline of neither size is tried again with one bright thing beside the part (a
  reflection) left out. If it still matches neither, but is large enough to be the whole
  part and lies across the angle it would be placed at, it is not taken for the part: the
  look fails, as when no part is seen. (On a real LumenPnP an M.2 socket and an electrolytic
  capacitor that had turned 65° and 48° on the nozzle were placed a quarter turn wrong.)
- **Ring lights** that are RGB (the LumenPnP's, Marlin's `M150`) take a color and
  brightness: the profile gives the command, the config each camera's color for vision
  (a dimmer light, or a color that tells a part's metal from its body), and
  `PUT /machine/lights/{id}` sets one by hand.
- **Checking a placement**: once a run has placed a two-terminal chip, the top camera can
  look at it (the config's `check_placements`, or the run's choice). The chip is a dark
  body between two bright end caps; that pattern, filling its outline, is matched by
  normalized correlation at positions about the target and turns about the angle asked
  for, on the picture resampled to square pixels. The board's pads are found in the same
  picture: bare copper is the brightest thing on a board, so the picture is split into
  bright and dark (Otsu's threshold) and the footprint's pads, as the board's fit puts
  them, are slid over the bright part. The part is then judged against its pads, not
  against where it was sent: of each metal end, the share over its pad, and of the two
  the less. Where it was found, that share, and where the pads were found are kept with
  the placement; one with less than 75% of an end on its pad, turned more than 10°, or not
  found (when the pads cannot be seen, one more than 0.25 mm from where it was sent) is
  held, and the run goes on. Once every part is placed, the run parks the head and pauses
  once for the operator to look at all the held placements together (to cut the operator's
  work: on the second real iot_esp32 board, 15 of its 26 pauses were for placements): each
  is marked fine, or its part taken off and placed again, and Finish places those again
  (checking them in turn) and ends the run. Pads more than 0.4 mm from where the board's fit puts them mean the board
  has moved since its fiducials were found: the run pauses, says so, and finds the
  fiducials again on resume, keeping the board's measured height (a nozzle may hold a
  part). If the board's height cannot be measured before the first part (it sits high
  on a clip, say), the run pauses with nothing placed, and a resume finds the fiducials
  and measures the height again, for the operator has moved the board. A picture of each, with where it was sent, where it was found, and its pads
  drawn on it, is kept for the current run and shown, enlarged on a click, beside a bad
  one in the step list. On a real LumenPnP (2026-11-19) a board knocked by the parts
  pressed onto its tape slid after the first two of eight 0603s; checked against where
  they were sent, all eight passed, but their pads were 0.2 to 0.33 mm off, and one part
  had 23% of an end on its pad. Checked against the pads, the run would have paused at
  the third part. On a board held firmly, the pads were within 0.08 mm and every part
  had 97% or more of each end on its pad.
- **Training a part** finds how the bottom camera sees it best, on this machine, on the
  operator's request. A part is picked and held over the bottom camera; the nozzle turns
  it to 0, 90, 180 and 270 degrees, and at each the camera takes two frames under every
  light (white at several brightnesses; red, green and blue too on a light that takes a
  color). Each frame is measured every way alignment can (by its pads, or by its
  outline, with metal taken as brighter than a fixed level or than one of several
  fractions of how bright the part looks). The turns are the test: the part turns with
  the nozzle, so its angle and place on the nozzle must come out the same in every
  frame. A way is chosen only if it found the part in all of them, the same way round,
  and is scored by how much the angle and place wandered and how well it fit; a part
  whose pads are not symmetric gets a way that fits its pads if any does. Under the light
  chosen, a last picture is taken, with the footprint drawn over the part (pin 1 red) and
  beside it, at the same scale and turn, for its markings; the part goes to the discard.
  The operator approves it in the Studio, and only then does alignment use it (its
  light, how it finds metal, and whether by pads or outline), saying "Seen as trained".
  Alignment trains too, with the part it holds, which it then places rather than
  discards: on the first pick of a part with no training (the config's `train_new`:
  parts with three or more pads by default, all, or none), and, whatever that says, when
  neither the usual look nor the quicker other ways (`RESCUE_WAYS`) see the part and the
  vacuum says one is held; once per part per core start, and never over approved
  training. What it finds, and a quicker way that saw the part, are kept the same way,
  marked found in a run, and used from then on before approval: they saw the part when
  nothing else did (on the first real board the parts that needed training were the
  dearer ones, and training from the Placement panel cost one of each). Training whose
  pads show the part turned from the tape's angle is not used until approved: the run
  pauses with the part on the nozzle. When training finds no way and no other look sees
  the part, it is discarded and the run skips that part's placements rather than pick
  another (the operator may un-skip them once it is trained).
  Trained parts are kept in the data directory (`trained-parts.json`, with their
  pictures in `trained-parts/`), with a recording of the training. Putting the part
  back in its pocket is planned.
- **Fiducial locate** sweeps many thresholds and keeps the round blobs found at several.
  It ranks them by how many levels found them and, when the fiducial's size is known
  (from its footprint, else 1 mm), how close they are to that size. Only among the
  strongest does nearness to the camera's center decide. A round silkscreen letter near
  a fiducial (the "D" of a "FID1" label fooled the first version on a real board) is
  found at fewer levels and is the wrong size.
- **Acceleration abstraction**: stages operate on an image type that maps to `cv2.UMat`
  (OpenCL) when available and to NumPy arrays otherwise. CUDA support is a later,
  optional backend. CPU must always work and is the reference for tests.
- **Debuggability**: every pipeline run can return intermediate images and numeric
  results over the API, so the GUI can show each stage.
- **Test corpus**: a collection of real LumenPnP camera images with expected results,
  used in CI to catch regressions. Flight recordings (below) are how real images arrive.
- **Flight recorder** (done): on request, or for every run, the core keeps every frame
  vision looked at (lossless PNG) with the vision function, its arguments, and its
  answer, a JSON-lines timeline of what the machine did (the event stream, the log,
  moves, vacuum readings, picks, alignments, learning, placements, run progress), and a
  snapshot of the setup (the config without its token or data folder, the profile, the
  feeders, the parts in use, the job). Recordings are kept in the data directory, the
  newest ten and at most 5 GB by default, and download as one zip from the Studio.
  `picnicd --replay` runs today's vision on a recording's frames and reports every answer
  that changed, so a user's recording becomes a regression test. Recording never stops
  the machine: what cannot be written is logged and dropped. A recording holds photos of
  the user's boards and, for a run, the job, and the guide says so before it is sent.
  Next: a replay camera for the simulator, so a run can be driven by recorded frames,
  and an optional upload to the project (see the guide).

### 7.6 Configuration and data

- Machine config: human-readable text files under a config directory, validated by
  Pydantic, versioned with automatic migrations. Easy to diff and back up.
- Part, tape, footprint (OpenPnP: package), and feeder libraries: SQLite, with
  import/export to text. Parts link to tapes and footprints by ID (§7.8). Imports merge: new entries are added and empty values filled in, but a value the
  library already has is kept and the difference reported, so values tuned on the
  machine survive re-importing a board.
- Jobs: one JSON file per job, holding the board, panel, side up, and location.
- Calibration results are stored separately from hand-written config so recalibration does
  not rewrite user edits.

### 7.7 Calibration from scratch

The built-in LumenPnP profile was drawn from one machine's OpenPnP configuration, so its
per-machine values (nozzle offsets, the bottom camera's position and focus, feeder pick
locations, heights) are close but not exact for any other machine. Without an OpenPnP
configuration to start from, they are found on the machine. The profile's values are where
each search starts; its design facts (axes, travel, feeder geometry, the datum board)
are not calibrated.

Each calibration below is done by the machine where it can be (§8.2): it moves, looks,
measures, checks its own result against the last one and the profile's, and asks the
operator, in a dialog, only for what needs a person. Results are kept apart from the
config (§7.6) with when they were measured, so the Studio can show what is stale (after a
crash, a nozzle tip change, or a camera knocked).

In order, since each needs the ones before it:

| # | Calibration | How | Operator | Status |
|---|---|---|---|---|
| 1 | **Machine frame**: homing, Z reading 0 with the nozzles level, which way each axis and nozzle moves, which output is each pump and valve, the vacuum sensors' format | Home and check Z against the profile. Jog over the bed and watch the top camera's picture move to find the axes' directions. Switch each output and watch the vacuum readings to tell pumps from valves. The probe reads the firmware and sensor format. | Watch the first homing and first moves with a hand on the power switch, until the machine has checked itself | Z check done. Directions and outputs are checked by hand (the bring-up checklist) today. |
| 2 | **Top camera orientation**: flips and rotation | Jog the head by known distances and track the bed's texture or a fiducial; the direction and angle of the motion give the flips and the rotation | None | Planned. Set by hand in the config today. |
| 3 | **Homing fiducial** (the datum board's dot) | Search around the profile's position after homing (the datum board's place varies with assembly) | Confirm, once, that the mark found is the datum board's center dot (a dialog with the picture) | Visual homing done. The search and confirmation are planned. |
| 4 | **Top camera scale and lens**: millimeters per pixel at board height and at feeder height, and lens distortion | Move a fiducial to many places in the view by known distances | None | Scale at one height done, kept and used by vision; heights and distortion planned |
| 5 | **Bottom camera**: where it is, its focus height, scale, and rotation | Bring a nozzle tip over it, center the tip by vision, step Z for the sharpest image, and step X and Y by known distances | Fit nozzle tips | Done: the focus search stays within 2 mm of the profile's focus height, never the last one found (so the nozzle cannot reach the camera, and repeated calibrations cannot creep toward it), and keeps that height when the picture is as sharp all through, within its own noise (a deep field); position, focus, and scale are kept and used, and the image's turn is reported. Whether the picture is mirrored is measured from the same steps: a camera looking up sees the machine mirrored, unless its picture is flipped to show it as from above (as a LumenPnP's flip_y does). Taking a flipped picture for a mirrored one made X seem turned 180° and Y not at all, and their average, a false quarter turn, sent bottom vision looking for a real machine's parts a quarter turn off. The position is the nozzle's axis: the tip is found at 0° and 180°, and the axis is halfway, so a tip's runout does not shift every alignment |
| 6 | **Nozzle offsets**: where each nozzle tip is from the top camera | With the round calibration token a LumenPnP ships with (a tiny round PCB, or a paper hole punch) on the datum board: find it with the top camera, pick it with the nozzle, turn it, put it down, and find it again. Where it lands against where the nozzle was sent gives the offset, and how it moves as it turns separates the tip's runout from the offset. Repeat until it stops changing. The height to pick it at is found by sniffing (line 8) on the token itself. | Put the token on the datum board, and center the top camera on it | Done: each nozzle sniffs for the token's top, with its old Z offset set aside (stepping down no more than 1.5 mm below the profile's height for the board plus the token), and the board's top is that less the token's thickness. Paper seals a tip on contact; bare datum board does not seal a big one (a real LumenPnP's N24 and N75 leaked on its printing until pressed 2.5 to 5 mm into their springs), and a seal much weaker than holding the token is refused. A small tip (a face up to 1.5 mm) pulls a paper token up from about a millimeter away, so its height would come out high; it sniffs bare solder mask instead, in the middle of a square of the board's copper grid, clear of the token, which on the same machine sealed an N045 at the same height four times out of four and an N08 within 0.1 mm of touching (its first 0.1 mm sealed only 46% as far as holding a part, which is not refused as a leak pressed shut); the top camera first checks the spot is dark mask, not paper. Measuring new small tips' heights on a paper square, they touch bare board the same way (the N045 lifted a plastic punch too), and pick the paper up only to read its vacuum. A tip without a millimeter of the token all round its face is changed before anything goes down (an N24 tip, 4 mm across, sealed half over a real 4.9 mm disc's edge and dropped it): the head comes to the front and asks for tips that leave that much, listing them, and asks again until they do. A LumenPnP comes with one tip of each size, so the two nozzles take different small tips. A tip too big for the disc (N24 and up) has its height and vacuum measured afterward on a square of plain paper on the datum board, the nozzle's offset being the same whatever tip it has: the top camera finds the point deepest inside the white, with room for the tip and a millimeter of paper all round, and the nozzle sniffs it, picks the paper up to read its vacuum holding it, and sets it down. The paper stop does this in place of measuring the offsets again when only a tip fitted since is new. Picking the token, suction comes on before the tip comes down, and the nozzle lifts once the vacuum says it holds it, the first millimeter slowly, and checks it still holds it once the readings have stayed past the held level for 0.25 s, none weaker than the last, or have settled (just after the lift it still reads the seal, so a token that slipped off looked held; a slipping one's readings weaken). Then it turns the token +90°, −90°, and 180°, and a least-squares fit gives where the nozzle turns. Kept and used; the bottom camera's place moves with the nozzle it was found with. Where each nozzle touched the board is kept for the tip fitted then, so each tip has its own Z offset; fitting a tip not calibrated yet marks this line out of date. A tip pushed on again may sit higher or lower, so with a paper pad set (a square of plain paper about 10 mm across glued flat on the datum board, a location of kind `paper_pad`; the bare board will not do, as a real tip leaks on its printing until pressed some 3 mm into its spring), each tip touches the pad right after its height is measured, and that touch is kept as its reference. A tip change by hand touches the pad again with each tip and warns of one more than 0.15 mm from its reference; the top camera checks it sees paper at the pad first. Searches for the disc and the paper square leave the pad out. The disc search starts where the disc was last found (kept with the offsets, and through a failed measurement) and stops at the first frame that shows paper, instead of looking over the whole board for the brightest mark (on a real LumenPnP it found the disc in 48 s and then looked on for 5 minutes). The PicnicPlace calibration token (a 5 mm round PCB, white, with a 2.5 mm opening of bare gold copper; see the hardware docs) is told from a paper disc by its opening, dark in the blue channel where its mask is bright, and found by the opening's center, which the mask sets, rather than by its routed outline; only tips that sit inside the opening with 0.5 mm of copper all round (the N045 and N08) are used on it, and it is taken as 0.9 mm thick. A disc with no opening seen is taken for paper, and the result says so. Repeating is planned. |
| 7 | **Nozzle runout**: how far each tip's center wanders as it turns | Turn the tip over the bottom camera and fit a circle to the tip's center | None (again after each tip change) | Done: the paper stop turns each tip not measured yet over the bottom camera, at its focus, through eight angles 45° apart, and a least-squares fit of a circle turning with the nozzle gives its axis and where its end is from it at 0°. A fit worse than 0.03 mm is refused; an end more than 0.15 mm off is warned of (check the tip is straight and on). Kept for the tip fitted, as the heights are, but a tip said again (fitted again) forgets its runout, since it sits as pushed on this time; a tip not measured yet is taken as having none, and this line is optional. A tip change by hand measures each tip just fitted once the bottom camera is calibrated, and the paper stop's Measure runout measures every tip again (after reseating one). Bottom vision already sees parts from the axis, so placing needs nothing more; picks put the tip's end over the part, and what a feeder learns from a pick allows for it. The bottom camera itself is calibrated on the axis: its tip is found at 0° and 180°, and the axis is halfway. |
| 8 | **Heights**: the board's top surface, the top of parts in each feeder bank, and each strip and tray | Lower a nozzle slowly with the vacuum on: when the open tip seals against a flat surface the vacuum jumps, which marks contact (OpenPnP finds heights this way). Part heights from the library are added. | Measure by jogging down where the vacuum cannot tell (a pocketed tray) | Done: each nozzle sniffs the token on the datum board in line 6, and where it touched shifts every height it is sent to, so a longer or shorter tip (or a frame higher or lower than the profile) reaches the same surfaces. Each run sniffs the board's top on a fiducial before the first part and places on it. The first pick from each feeder, strip, and tray takes its part by touch (at most 1.5 mm above and 0.5 mm below the expected height), and the part's top is kept with that feeder and part until an empty pick, or the measuring nozzle's Z offset changes. A strip's or tray's pick height is only where the sniff starts; a strip with none is searched for from 4 mm above the board's height plus the part's down to just below it (0.5 mm; in embossed tape, where a part lies in a pocket below the tape's top, down to 2.5 mm below the board's height whatever the part's: on a real LumenPnP a PMEG100V060 and an SRN8040 both lay below the board's height, while searching from safe Z took over a minute), and without sniffing is not used. Pocketed trays the vacuum cannot sniff are planned. |
| 9 | **Vacuum levels** for each nozzle tip: open, sealed, and holding a part | Read the vacuum open, and holding a part during step 6 | None | Done: calibrating the nozzle offsets (line 6) reads each nozzle's vacuum open at safe height, sealed on the disc, and holding it. Its threshold from then on is halfway from open to whichever of the other two is nearer, in place of the profile's, so a weak pump or a tip that leaks still tells a part held from none. Sniffing looks for the same jump from the open reading it takes before each sniff, so a pump that drifts does not throw it off. A nozzle whose readings barely change is refused, saying to check the tip, tubing, and pump. Kept for each nozzle and tip. Out of date after a crash, with the nozzle offsets. Each home then reads every nozzle with its pump off and on: the threshold moves by as much as the open reading has moved since calibrating (followed between homes by the part-off checks, the median of the latest five), as a LumenPnP's open reading moved four of the stock firmware's coarse steps from day to day, one step from its threshold. Readings that do not move when the pump starts (the sensors' I2C bus hung on a real LumenPnP, every reading frozen) or an open tip past its calibrated threshold stop picks, sniffs and runs until a home finds the vacuum working. |
| 10 | **Feeder rails and pick locations** | Rails first: find the fiducials of the two feeders farthest apart on each rail and fit the rail to them, which places every slot between; touch each with a nozzle for the rail's height at that end. Then each feeder's fiducial gives its pick location (the design offset; the fiducial is in the same place on 8 mm and 12 mm feeders, and 12 mm tape's pockets lie 2 mm farther from it), found on the first pick from each feeder in a job and kept with the feeder; the pocket is found by its sprocket holes. Picks are then kept centered by the top or bottom camera (§7.4). | Load the feeders. Jog the camera onto a rail's end fiducial only if the search does not find it; put feeders at a rail's ends only if it has fewer than two far apart. | Done in the simulator |
| 11 | **Strips and trays** | Teach the first part, the end of the first row, and the last part | Center the camera on each one; give the part count (a strip's comes from its first and last parts and its tape's pitch) and pick height (step 8 measures it, or searches for a strip's) | Done |
| 12 | **Each board** | Its fiducials, at the start of every run (or **Check fiducials**) | Fasten the board where the map shows it | Done |

Physical preparation the machine cannot do for itself: the datum board fitted, nozzle tips
in, feeders on the rails with reels loaded, the calibration token on the datum board for
step 6, and boards fastened down.
Everything else should come down to a sequence the operator starts and then answers
dialogs for.

### 7.8 Tapes, pin 1, and which way a part faces

A part placed turned 90° or 180° is the commonest pick-and-place mistake, and bottom
vision cannot catch it on a part that looks the same both ways (SOT-23, SOIC). The
library therefore says how each part sits in its tape, the Studio draws it so a mistake
is obvious, and nothing the machine measures overwrites it. Requirement IDs follow a
clean-room feature spec written for this project; status is as of November 2026.

**Frames.** The machine frame (+X right, +Y away from the operator, counterclockwise
positive), the footprint frame (as the board designer drew it, at 0°), and the tape frame
of EIA-481 (looking down on the cover tape, sprocket holes along the top, feeding left to
right; +X along the feed, +Y toward the holes). Camera images are shown in the machine
frame, so a footprint drawn over an up-looking camera is never mirrored.

| ID | Requirement | Status |
|---|---|---|
| TAPE-1, 2 | A **tape** is a library record of its own: kind (paper, embossed), width (W), pitch (P1), and the **rotation in tape** (the footprint frame's angle in the tape frame), each of which can be *not known*, distinct from 0. Parts link to a tape; parts packaged the same way share one, so fixing a tape fixes all of them. A tape is not tied to a footprint: makers package the same footprint differently, and different footprints share tapes. Libraries and export files from before tapes were records convert on opening, parts with the same values sharing one tape. | Done |
| TAPE-3 | A free-text note beside the values; feeders use only the values. | Done |
| TAPE-4 | A tapes table in the Parts workspace edits width, pitch, and rotation in place. An empty cell, or a length of zero or less, clears a value; a length may carry a unit (mm if not; in, ", cm, mil are converted to mm); text that is not a number is refused and the old value kept; rotation shows one decimal place. | Done |
| TAPE-5 | Help on reading the rotation: hold the tape holes up, feeding left to right; counterclockwise is positive; for pin 1 at the top left, the datasheet's quadrant gives it (Q1 0°, Q2 −90°, Q3 +90°, Q4 180°), and the tape editor's quadrant buttons apply it (to the footprint's marked pin 1, if any); for pin 1 on a center line, look at which way it points; a part the same both ways places the same at ±90° and at 0°/180°. | Done |
| PIN-1..4 | A footprint marks its pin-1 pad. The mark only changes how the pad is drawn: vision never reads footprints, and the simulator's shapes come from pad geometry alone. Imports suggest the pad named 1 (or A1); the footprint view sets or clears it with a click. | Done |
| DRAW-1, 2 | One footprint drawing everywhere: dashed body, outlined pads, the pin-1 pad filled red and drawn last, a "+" at the origin. Where X and Y scales differ (a camera), scale after rotating. | Done for the library views; camera views with the outline (OUTLINE) |
| PREVIEW-1..6 | The tape preview draws three pockets to EIA-481 dimensions with the feed direction, dimension lines for the width (such as "8 mm") and the pitch between pocket centers, the part in each at its rotation in tape, the quadrant pin 1 lands in shaded red, and a fit check: room of about P1 − 0.5 mm along the tape and 2 × (W − 1.75 − F) − 1 mm across, drawn dashed; a part too big is drawn once, in red, with the sizes. Missing values are said, not guessed. | Done |
| OUTLINE-1..6 | When the top camera is at a feeder's pick location or a placement, the camera view shows the footprint at the location's machine angle: inset in a corner (the default, so it never hides the pocket), drawn over the part to scale, or off, chosen per camera; labeled with the name, part, angle, and size; only while the location is in view. | Planned (next) |
| CAPTURE-1..4 | "Here" buttons take a camera's X and Y and never a rotation: a camera has none to give. | Done: no capture sets a rotation, and a test holds it |
| FEED-1, 2 | A pick's angle is the slot's (or strip's) orientation plus the rotation in tape, never one number merged in the feeder setup. Pitch: a feeder's own setting, if given, overrides the tape's (an owner's explicit override, unlike the clean-room spec's order); width and rotation come only from the tape. An unknown rotation is picked as 0° and the job check warns. | Done |
| FEED-4 | The feeder views say which tape is in use and where the pitch comes from. A feeder (or strip holder) can say which width of tape it takes; a part whose tape is another width is flagged in the Feeders workspace and the job check, since it is in the wrong feeder or has the wrong tape. | Done |
| FEED-5 | Feed direction comes from the rail's design, or for a strip from the first and last part taught, never from a slot number. | Done |
| MIGRATE | Feeders never held tape values, so there is nothing to move; older libraries convert as in TAPE-1. | Done |

## 8. GUI — PicnicPlace Studio

### 8.1 Technology

- **TypeScript**, **React**, built with **Vite**.
- 2D board/machine view on canvas or WebGL (e.g. PixiJS); 3D view optional later.
- Served by the core for browser use. Optionally packaged as a desktop app with **Tauri**,
  which also gives a native window, menus, and file dialogs.
- API client generated from the core's OpenAPI schema.

### 8.2 Design direction

Inspired by OrcaSlicer: a clean, dense-but-calm layout, dark and light themes, a single
accent color, flat icons, and a large central canvas with settings in a side panel.

Proposed top-level workspaces (tabs across the top, as in OrcaSlicer's Prepare / Preview /
Device):

| Workspace | Contents |
|---|---|
| **Prepare** | Import boards, edit placements, assign parts/packages, set up panels and fiducials. Central canvas shows the board with placements. |
| **Feeders** | Feeder layout on a machine-bed view, Photon feeder discovery, part assignment, pick-location teaching. An eye button on each slot and strip takes the top camera to its pick and draws the part's footprint over the picture as it should lie, pin 1 in red. |
| **Run** | The operator's view, for someone at the machine: the job's steps fill the main area as a checklist from the moment it is planned (scan feeders, find the board, each placement; done steps checked off, the step under way highlighted, and the one a problem stopped at marked), in large type, with error prompts and their actions above it; the sidebar holds the job, its checks, pause/step/stop, and the top camera. An eye button on each placement takes the top camera there and draws its footprint over the picture, pin 1 in red, to check against the silkscreen. |
| **Machine** | Machine view (§8.3), camera views in the sidebar (each with a scale bar in millimeters, and zoomed with the mouse wheel, the bar following), jog controls, actuators, guided calibration wizards, machine settings. During a job run, the map shows the job's board and placements, and a strip under it shows the run's status and a few steps around the current one, for someone watching from elsewhere. |
| **Vision** | Pipeline editor with live preview of each stage. |

#### Operating and engineering are separate

Running a machine and preparing a job are different work, often by different people.
The interface is split along that line, into two programs (§5.4):

- **The operator app**, served by the core at the machine, holds the minimum needed to
  run it: the job controls (choose a published job, or load a job file from disk; start,
  pause, step, stop, and the prompts a run raises), the setup list, **Report a problem**
  (§5.4), the camera views, the machine view, what is loaded on the machine and how much
  of it is left, and the calibration checklist. Large, touch-friendly controls; nothing
  that changes a job's design.
- **The Creator**, a website of its own (§5.4), holds everything for creating a job:
  importing boards and panels, placements, parts, tapes, and footprints, house parts,
  fiducials, and vision settings, with the problem reports operators send. A job is kept
  as revisions; a published revision holds everything needed to run the job, so what
  the engineer prepared is exactly what the operator runs. A revision can also be saved
  as a **job file**, to move a job to a machine with no Creator or keep it with the
  board's design files.
- **The setup list.** Before a run, the operator sees what to do to the machine for this
  job, worked out from what is loaded (§5.4): parts already in fixed slots need nothing;
  a stored feeder is named by its ID and part ("fetch feeder …003, 10 kΩ 0603, and put
  it in any free slot"); a part to load names the part, its tape and width, and where it
  can go. Each line is checked off as the machine sees it done (a feeder found on the
  bus, a strip taught), so the list doubles as the check that the machine is ready.
- **Inventory on the machine.** When the operator loads a reel or a tray, they enter how
  many parts it holds. The core takes one off each time it feeds (or, for a strip or
  tray, each time a part is taken), keeps the count with the feeder (a Photon feeder's
  count follows it to another slot, like its part), and shows what is left on the
  machine view. The run asks for a refill when one runs out. Strips and trays already
  count their parts (§7.4); reels on feeders are next.
- **An inventory check before every run.** Starting a run first compares what the job
  takes with what is loaded. If anything is short (a part with no feeder or tray on the
  machine, or one with fewer parts left than the job needs), the operator sees a dialog
  listing each short part: its part number, how many the job needs, how many are
  loaded, and where. They choose one of:
  - **Cancel**, and load what is missing before starting;
  - **Run, and pause when a part runs out**, to load more then (the run asks for it,
    as for any empty feeder);
  - **Run without the missing parts**, leaving those placements unplaced. This one asks
    again ("Really leave out these N placements? The boards will be missing …"), since
    it makes boards that are not complete.
  A run with nothing short starts without asking.
  Today the plan comes part way: it flags each strip, tray, and counted reel that holds
  fewer parts than the run takes as a shortage, listed before the other warnings with
  the placements that would wait, and the Run workspace shows them beside Start. It names
  the reels it cannot check, those with no count. The dialog is still to come.
- **When the machine needs help, it asks.** Whatever stops the machine and needs a
  person (a feeder out of parts, a part that will not pick, a fiducial not found, a
  nozzle tip to change) opens a dialog over the operator's screen. It says plainly what
  is wrong, what the operator needs to do, step by step, and what will happen after
  (for example, "Load a new reel of 10 kΩ 0603 in slot 12, enter its count, then press
  Continue; the run carries on from the next part"). Its buttons are the choices that
  make sense there (Continue, Skip this part, Stop the run), and the camera view or
  machine map shows where to look. The operator should never have to read a log or
  find a status line to learn why the machine stopped. **Today** the core asks through
  the machine state's `request`, which the running operation waits on until the client in
  control answers (`POST /machine/answer`) or anyone presses Stop; the Studio shows it as
  a dialog over every workspace. It asks for **tip changes**: the head raises the
  nozzles and goes to the front and center (within the X and Y limits), and the operator
  changes tips by hand and says which is on each nozzle, from a list of the tips that
  would do, if only some would. **Change tips** in the Machine workspace does this by
  hand; calibrating the nozzle offsets does it when a tip is too big for the disc. Runs
  will ask the same way when parts know which tips suit them.
- **Calibration is a checklist in the operator app.** Every calibration the machine
  needs (§7.7) is a line, in order, each showing whether it is done, its value and when
  it was measured, or that it is out of date and why (a crash, a nozzle tip changed, a
  value far from the last one). Whoever sets the machine up works down the list until
  every line is done; each line starts its calibration, which is as hands-off as the
  machine can make it: the machine moves, looks, measures, and checks its own results,
  and asks with the same kind of dialog only when it needs a person (put the calibration
  token down, fit a nozzle tip, confirm what the camera shows). Teaching feeders works
  the same way. Before a run, the checklist is compared with what the job needs: a job
  that aligns parts on the bottom camera does not start until the bottom camera is
  calibrated, and the operator is told which line to do. The core reports the
  checklist's state to the Creator, so engineers can see which machines are ready.
  **Today** the checklist is the setup wizard, a panel over the Machine workspace's map. It
  asks for the owner only where the machine cannot act or check for itself, in three
  stops, each one Start: (1) with the nozzles level and a hand on the power, it homes, runs visual homing
  (which confirms the axes, the top camera's orientation, and the keep-outs placed from
  the datum dot), measures the top camera's scale, calibrates the bottom camera (finding
  the tip without trusting the profile's scale, measuring the scale and the picture's
  turn by stepping the head, then centering and focusing), names each nozzle's tip by the
  size of its end (or, if its end does not stand out, of its dark hole), and scans the feeders and calibrates their rails where it can; (2) with
  a paper disc on the datum board, it finds the disc and measures each nozzle's offset,
  height and vacuum levels; (3) the owner checks the discard and park spots. Each step's
  progress shows as it runs, and a failure stops the run saying what to check. Hand
  checks stay available, but optional. What the machine measured and when is kept in
  `calibration.json`, and the pages confirmed in `wizard.json`, so the wizard can be left
  and taken up again from any Studio. Measured camera values (including the bottom
  camera's turn, undone in everything it sees), nozzle offsets, and vacuum thresholds
  take the place of the profile's from then on, and after a restart. Z losing steps marks
  the homing fiducial, the camera's scale, the nozzle offsets, and the vacuum levels out
  of date. Until calibrated, the machine service limits the machine: homing, jogging and
  the wizard's steps at a quarter of full speed at most; picks, placements and runs
  refused; teaching feeders once homing and the top camera are done (feeder rails and
  strips and trays are optional). Calibrated, a stop going out of date pauses runs until
  it is run again, while a single pick or placement goes ahead with a warning. The
  machine's travel limits are a separate check, always enforced. A banner across the top
  of every workspace says the machine is limited, names the next stop, and has Continue
  calibration. The simulator is held to the limits only when its config asks
  (`sim_calibration_limits`). Before the stops, when the config does not say, the owner
  chooses the machine (or the simulator), its serial port (probed without moving
  anything) and its cameras (with their flips), and the core restarts to use them. The
  wizard has Pause, Resume and Stop for a run (§5.2): the move under way finishes, then
  the run waits, or ends, before its next move, and the machine stays homed. The interview for an
  unlisted machine is planned. A run's plan also stops on a bottom camera with no focus height.

The job file is one JSON document, as saved jobs are today, holding a revision: its boards, panel,
placements, fiducials, and copies of the parts, footprints, and tapes it uses. It is
written in a fixed order so two revisions compare cleanly.

The workspaces below are today's Studio, which holds both sides for now; they will be
divided between the operator app and the Creator.

Design principles:

- **Guided first, advanced available.** Calibration and setup are wizards with
  explanations and pictures; raw settings are behind an "Advanced" toggle, as OrcaSlicer
  does with its simple/advanced modes.
- **Live state everywhere.** Machine position, connection state, lease holder, and E-stop
  are always visible in a status bar.
- **Touch friendly** on the Run and Machine workspaces, for tablets mounted near the
  machine.
- Design tokens (color, spacing, type) in one place so themes are easy to adjust.

### 8.3 Machine view

The center of the Machine workspace is the **machine view**: a scale overhead map of the
machine, with a **head inset** in its lower-right corner. Live camera feeds sit in the
sidebar beside it, and the axis positions are in the status bar.

#### Overhead view

- Drawn to scale in machine coordinates (X right, Y up), with zoom and pan. The machine
  coordinates under the cursor are shown.
- Shows:
  - the travel limits (soft limits) and machine bed outline
  - boards, with their placements as markers colored by status
  - feeders (Photon slots on the LumenPnP) and their pick locations, with the parts left
    on a feeder's reel written along it when its reel is counted (amber at or under its
    warning level, red when it should be empty)
  - the bottom camera, with its field of view
  - the homing fiducial
  - nozzle tip holders and the discard location
- The head is a crosshair at the current position, with the top camera's field-of-view
  rectangle and each nozzle's offset drawn around it. Its live position comes from the
  `machine.state` events.
- **Click to move**, only while motion is enabled. A modifier key or a confirm step is
  required so a stray click or tap cannot move the head. Moves to the target at safe Z.

#### Head inset

A side view of a generic head, floating in the lower-right corner of the overhead view.
It can be collapsed.

- Each nozzle's height, drawn to scale against the safe-Z line. On the LumenPnP v4 both
  nozzles share one Z motor and move in opposite directions, and the drawing shows that.
- Each nozzle's rotation as a small dial, the fitted nozzle tip, and whether a part is
  held.
- **Status lights along the edge**, generated from the machine profile rather than hard
  coded, so the panel matches each machine's actual I/O:
  - **Inputs** are read-only lights: endstops/home sensors, safe Z, and others the
    profile declares.
  - **Safe Z** is a solid light when sensed by a physical input (§5.2) and an outlined
    light when computed.
  - **Vacuum** per nozzle is a small bar showing the pressure reading with the pick
    threshold marked (the nozzle's measured one, once calibrated), plus a lit state. This makes weak picks visible before they fail.
  - **Outputs** (pump, valves, ring lights) look different from inputs and can be
    toggled with a click in manual mode, when the client holds the control lease.

#### Core support needed

- A **machine description** endpoint: bed size and limits, camera and fiducial positions,
  nozzles and their offsets, tip holders, feeders, and the list of inputs and outputs with
  their kinds (digital, analog, sensed or computed).
- Input and output states in the `machine.state` events.
- The simulator provides all of the above with simulated sensor values, so the machine
  view can be developed and tested without hardware.

### 8.4 CLI

A `picnic` command line client for scripting and headless use: connect, status, home,
jog, run a job, export logs. Uses the same API.

## 9. Platform support

**Decided: the 1.0 core supports Linux only.**

| Platform | Core | GUI (browser) | GUI (desktop) |
|---|---|---|---|
| Linux x86_64 | Supported (reference) | Supported | Supported |
| Linux ARM64 (Raspberry Pi 5, other SBCs) | Supported | Supported | Best effort |
| macOS (Apple silicon) | Development only (simulator) | Supported | Not in 1.0 |
| Windows 10/11 x86_64 | Not in 1.0 | Supported | Not in 1.0 |

- **Supported:** tested in CI and on real hardware before release.
- **Development only:** the core runs against the simulator so contributors can develop on
  a Mac, but real hardware is not supported or tested.
- The browser GUI works on any OS, since it only needs a modern browser.

Camera capture and serial port naming are kept behind interfaces, which is where most
porting work will be when macOS and Windows support is added.

## 10. LumenPnP target

To verify against the actual machine and Opulo's published configuration:

- Firmware: Marlin-based on the LumenPnP motherboard, G-code over USB serial.
- Two nozzles on a shared head, each with Z and rotation.
- Top camera on the head; bottom camera fixed under the head path. Both USB UVC cameras.
- Vacuum pump(s), valves, and vacuum pressure sensors per nozzle.
- Photon feeders on an RS-485 bus via the motherboard.
- Ring lights on both cameras: RGB, their color and brightness set with Marlin's `M150`.

**Likely second target: Quad 4c.** An older industrial machine the project lead plans to
convert. It has a physical safe-Z input. Driver and machine-profile interfaces must not
assume LumenPnP-only behavior.

PicnicPlace should ship a **LumenPnP machine profile** so a new user selects their machine
version and goes straight to guided calibration.

**Reference machine: LumenPnP v4.1.** The first machine profile targets v4.1 (PCB
staging plates, bottom camera at the center). v4.2 (metal plates, camera near one end)
needs its own profile. Other versions are community supported. The test machine was built by Opulo around October 2026, so it
should have recent stock firmware.

The Marlin driver reads the firmware name and version (`M115`) on connect, records it in
the machine state, and warns when the version is not in the known-tested list instead of
refusing to connect.

## 11. Milestones

| Milestone | Scope |
|---|---|
| **M0 — Skeleton** | Repo layout, tooling, CI, `picnicd` with health endpoint, simulator driver, event socket, GUI shell with theme and status bar. |
| **M1 — Manual control** | Machine description API and I/O state; machine view with head inset (built first, against the simulator); connect to LumenPnP, home, jog, actuators, vacuum readings, safe-Z interlock, MJPEG camera streams in the GUI, control lease, E-stop. Done, and run on a real LumenPnP v4.1 in November 2026 (homing, jogging, the cameras, the vacuum sensors). |
| **M2 — Calibration** | Camera scale and lens calibration, camera-to-nozzle offsets, nozzle runout, bottom camera position. Guided wizards. WebRTC video. Started: fiducial finder, visual homing (after `G28`, center the top camera on the homing fiducial and correct X/Y with `G92`), and a camera scale measurement, all tested against the simulator, whose homing has a realistic error for visual homing to find. Visual homing has since found a real LumenPnP v4.1 about 1 mm off after homing, and centered on the datum board's dot repeatably. Discard and park locations set by centering the top camera on them, kept in the machine's local profile (layered over the built-in profile, which can now extend another), along with bring-up findings. Nozzle runout measured over the bottom camera for each tip, with the bottom camera calibrated on the nozzle's axis, and picks putting the tip's end over the part; measured again after each tip change. A tip's seat checked after a tip change on a paper pad glued on the datum board. The calibration token found by its opening, and used with the tips that fit inside it. A real camera's exposure, gain, and white balance set from the config, or tried live (on Linux). |
| **M3 — Single placement** | Parts/packages library, Photon feeder support, pick, bottom vision alignment, place at a manually entered location. Started: the parts library (footprints, parts with height and its source, tapes after EIA-481 as records parts share, with rotation in tape, pin 1 marked on footprints, a tape preview with a fit check, and a check that a feeder's tape width matches its part's; §7.8), merge-only imports, OpenPnP library import, and a library editor in the Studio. Photon feeders: discovery and initialization, part assignment by feeder ID (with an optional count of the parts on its reel, taken down by each feed and written on the feeder on the map, a level at which the Studio warns that it is running low, and a warning in the plan when the job needs more than are left), feeding, simulated feeders with drawn tape, slot pick locations taught by eye or found from each feeder's fiducial (a feeder's own offset from its fiducial, taught over its pocket, kept with the feeder), rails placed and their height found by touching their end feeders' fiducials, and pockets found from the tape's sprocket holes (in black tape and strips, by the holes' rims; in paper tape, also whether a pocket holds a part, and parts lying loose on the tape, tested on real frames from a LumenPnP, and drawn on the top camera's picture); a Feeders workspace and a bring-up checklist in the Studio. Single placement: pick (feed while the head travels to the feeder, find the pocket, pick at the tape's part height, check the vacuum: held once its readings have stayed past the held level for 0.25 s after the lift without weakening, where waiting for a real LumenPnP's reading to stop creeping stronger took 0.76 s; in a run the check goes on as the head travels to the next pick or the bottom camera, the part is aligned only once it says held, and a nozzle that came up empty picks again), align on the bottom camera (turned to its place angle first, in a run or a pick-and-place, so the part is measured as it will be placed; a part not seen the usual (or trained) way is looked for under other lights and ways (by its outline, by its pads), a way kept only if two frames agree, and then trained with the part held, before it is given up; what was found is kept for the part, waiting for approval and used from then on; a new part with three or more pads is trained on its first pick, and placed; one found more than 0.5° from it is turned by that much over the camera and looked at again, so a turn cut short by the axis's backlash, or a part slipping on the nozzle, is caught before placing; the part's offset and angle on the nozzle, found by its outline and then by fitting its footprint's pads to the metal the camera sees, both ways round for parts whose pads are not symmetric, or by the outline alone when no metal shows, as for a white chip resistor, whose ends are as bright as its body under any light; tin is told from a white or ivory body by its color, and bright specks such as a wound inductor's wire ends are left out, so a connector whose leads stand out past its body is placed by its pads; tested on real frames from a LumenPnP), training how the bottom camera sees a part (every light, threshold and method tried over four turns, the steadiest chosen, approved by the operator from the footprint drawn over and beside the part), and place at a given location and angle (pressed into the paste or tape by the profile's `place_press`, 0.3 mm on a LumenPnP's spring-loaded nozzles; waiting for the vacuum to drain before lifting, then a part-off check on the settled vacuum), discard (the same part-off check after letting go over the bin, from just above it when the bin's height is known; a part still on the tip is let go once more, then left held and the run paused for the operator, as one on a real LumenPnP stayed on its tip through three discards said to be done), one step at a time or all three, in the simulator to within 0.05 mm; camera captures for tuning vision on real images. |
| **M4 — Jobs** | Import KiCad/CSV placements, fiducial board alignment, planner, executor with pause/step/stop, run history. Boards must lie inside the profile's placement area (where every nozzle can reach, on the staging plates) and clear of its keep-outs; import warns about any placement a nozzle cannot reach. Started: KiCad board import (footprints with pads, and the body from F.Fab, leaving out leads drawn over the pads, as vendor tools draw them, and saying so; part numbers from the board or the schematic's BOM; each new part's tape guessed from its footprint by EIA-481's usual tapes, marked as a guess, and named in the plan until it is checked against a reel), panels recovered from a KiKit panel file, jobs placed on the bed with reach, camera, and keep-out checks a search for a place that fits (parts within every nozzle's reach; empty rails may lie outside it), and the place set from a fiducial the top camera is centered on, saved as job files, and a Prepare workspace. Runs: a planner that is also a dry run against the loaded feeders (blocked placements and why, what will run out (listed first), parts only some nozzles reach, tape too wide for the feeders; its parts list a load list, with each part's value, footprint, tape, and references, printable and as CSV; blocked placements planned again on resume, so a part loaded while paused is placed), board alignment from up to three fiducials (a rigid fit), batches with a part on every nozzle that can take one (by the tips fitted, a part goes to the nozzles whose tip's hole is no wider than the part's narrower side and no narrower than 35% of it, else the largest that is not too wide: on a LumenPnP, 0603s and 0805s to the N045 or the N08, larger parts to the N08; a tip that comes up empty twice on a part it has never picked hands that placement to another nozzle without pausing, and once another tip picks the part it is left out of later plans for it, as the N08 was for 0603 capacitors it could not lift, while it picked 0603 resistors every time), lowest parts first, retries for empty picks (a pick that fails for good, or a feeder problem, lets the other nozzles pick and place first, then pauses), discard and retry after a failed alignment (with no discard location, the run parks the head and pauses for the operator to take the part off and click Part removed; a discard location must be where every nozzle reaches, and one set before that was checked, out of a nozzle's reach, is warned about in the plan and pauses the run saying so), pause, step, resume, stop, and skip (a pause that asks the operator to act, a problem or the Pause button, parks the head out of the way, and the Run workspace shows why in a panel that stays in view, with Resume and a button that brings the camera back over the placement), the run kept on disk after every batch and read back when the core starts (a run the core stopped in the middle of comes back paused and marked interrupted: once the nozzles are cleared and the machine homed, resuming finds the fiducials again and places what is left), an optional check of each two-terminal chip with the top camera once placed, against the board's pads in the same picture (holding one with less than 75% of an end on its pad, turned 10°, or not there for a review once every part is placed (each marked fine, or taken off and placed again), and marking not checked one matched too poorly to judge, as gray capacitors on a board were, and on pads 0.4 mm from where the board's fit puts them: the board has moved, and is found again on resume), run statistics (picks and empty picks, parts the bottom camera could not find, placements, and checked placements off their pads), given in the finish message and shown in the Run workspace with placements per hour (CPH) both while the machine worked and over the whole run, its pauses for the operator included, to be sent to a PicnicPlace server later if the owner opts in, and a Run workspace filled by the job's steps in the order the run takes them (batch by batch, so parts only one nozzle can take are listed beside the parts they are picked with), checked off and the one under way highlighted (the Machine workspace shows the map with a few of them under it, for remote viewers); in the simulator a whole board lands within 0.06 mm of where the misplaced board wants its parts. Strips and trays held on the bed as feeders, drawn to scale on the map (a strip's tape and sprocket holes, each part's footprint with pin 1 in red), with refills (the run pauses and parks the head). Feeders scanned again at the start of each run, and each feeder's fiducial found on its first pick in the run (kept with the feeder, not the slot). Picks kept centered by the top camera (pockets from sprocket holes), the bottom camera (each feeder learns where its parts really lie from earlier picks), or auto (the bottom camera, with the top camera on first picks and after a bad pick), the owner's choice. A flight recorder for sending real frames and timelines to developers, with vision replay. A first real board placed on a LumenPnP on 20 Nov 2026: 170 of the 179 parts meant for the machine, its lessons in the bring-up guide (section 10). A second on 23 Nov 2026 had all 179 placed, at 165 parts per hour while working (133 overall, with pauses). Run history is to come. |
| **M5 — 1.0 polish** | Installer/packaging, docs. The operator app and the Creator (§5.4, §8.2), in this order: the self-contained job revision and its job file, and the API between a core and a Creator (pairing, pulling published jobs, sending reports, run records, calibration status, and what is loaded); the calibration checklist in today's Studio, checked before each run; the Creator as a server of its own with accounts, revisions, the library that ships with PicnicPlace, house parts, and problem reports; the core's side (the job cache, the queue of reports, Report a problem, the setup list), with today's Studio becoming the operator app. Parts counted on reels as well as strips and trays. Started: job revisions (a design with a copy of the library entries it uses, a hash, kept once and never changed), published from Prepare, downloaded as job files, and loaded from disk; runs run published revisions, with where the panel sits kept by the machine; the calibration checklist in the Machine workspace, with measurements kept and dated, made out of date by a crash, and checked by each run's plan; the top camera's scale, the bottom camera (place, focus, scale), and the nozzle offsets (with a paper disc on the datum board, its height sniffed) calibrated and used; each nozzle's heights corrected from where it touched the datum board, and the board's top and each feeder's part tops found by touch; each nozzle's vacuum levels measured, and its own threshold used; which tip is fitted on each nozzle, with heights and vacuum levels kept for each tip, and the fitted tip's size seen by the bottom camera; the machine asking the operator, in a dialog, for tip changes at the front of the machine; the setup wizard, choosing the machine, its serial port and cameras and calibrating it, with the machine limited until it is done and a banner saying so; homing asks that the nozzles be level, unless a safe-Z sensor reads safe; the PicnicPlace datum and the test board (targets for measuring placement accuracy, nothing soldered) drawn in KiCad, with the datum's 3D-printed holder modeled in CadQuery, generated by scripts, licensed CERN-OHL-S-2.0, not yet made; a first control panel at the machine (firmware for the Waveshare 7" display, and the core's side of its USB link: the machine's state, Home, Pause or Resume, and Stop, under the control lease), and its 3D-printed enclosure with a 22 mm E-stop, generated by a CadQuery script, printed, with a bill of materials. Done early: strip and tray feeders (M4), OpenPnP library import (M3). |

### 11.1 Before 1.0: what users will expect

Two lists of work added to the milestones above. **Parity** is what other control
software for the LumenPnP already does and PicnicPlace does not yet. **Adoption** is what
no LumenPnP software does yet, but a new owner needs before they would choose it.

**Parity**

| ID | Item | What it means | Milestone |
|---|---|---|---|
| PAR-1 | Operator takeover | When a feed, pick, or alignment fails, the operator takes the step over: jogs the head, feeds again, teaches the feeder's pick position anew, confirms by eye that the part is right, or abandons the placement, and the run goes on from there. Today a run can skip, retry, and review placements, but not hand a failed step to the operator. | M4 |
| PAR-2 | Preflight | One guided pass before the first part: each feeder's pick position confirmed with the top camera, the board's fiducials found, and any placement looked at with the camera or the nozzle (held 1 mm above the paste). The board check and dry run are the start of it. | M4 |
| PAR-3 | Run history and reports | Every run kept: each placement's outcome, retries, and the time each step took, with a report to read after the run and to send with a problem. Already in M4's scope; listed here because it is needed for parity. | M4 |
| PAR-4 | Run the next board | Once a run ends, run the same job again on the next board without setting it up again; reset one placement or one board to run it again. | M4 |
| PAR-5 | Backlash compensation | The profile's backlash settings applied to moves (approach from one side). The model has the settings (§7.1); the moves do not use them yet. | M2 |
| PAR-6 | Install on a Raspberry Pi | An installer that sets up the core and the Studio as services on a Raspberry Pi, with HTTPS in front, the config editable from a browser, and a way back from a broken install. | M5 |
| PAR-7 | OpenPnP machine import and export | Read an OpenPnP `machine.xml`: the machine's calibration, feeders, and parts, so an owner can switch without starting over (§3 called it a later feature; it is now 1.0). Export a job for OpenPnP, so trying PicnicPlace is never a dead end. | M5 |
| PAR-8 | Vision datasets | Labeled frames from real machines (fiducials, nozzles, parts, under swept exposure and lighting), with scores CI checks, so a change to vision cannot quietly make it worse. `tests/data/vision/` is the start of it. | M3 |
| PAR-9 | Feedback button | A button in the Studio that opens an issue or the Discord, with the version and machine filled in. | M5 |

**Adoption**

| ID | Item | What it means | Milestone |
|---|---|---|---|
| ADOPT-1 | Placement files from any CAD | Centroid (CPL) files from EasyEDA, Altium, Eagle and Fusion, and generic CSV with column mapping; the board's outline from its Gerbers; part numbers from the BOM. KiCad alone is too narrow. | M4 |
| ADOPT-2 | Hardware dropouts | A USB serial port, camera, or feeder bus that drops during a run pauses the run with a clear message, and the run resumes once it is back. Tested in the simulator. | M4 |
| ADOPT-3 | Feeders changed during a run | Take a Photon feeder out, reload it, and put it back (or in another slot) while a run is paused, and the run carries on with it. | M4 |
| ADOPT-4 | Updates | Updating from the Studio in one step, with release notes, the owner's data converted on the way, and a way back to the last version. | M5 |
| ADOPT-5 | Ready-made SD card image | A Raspberry Pi image to write and boot, with Wi-Fi set from the card, so an owner never needs a terminal. | M5 |
| ADOPT-6 | Backup and restore | Calibration, the library, feeders, and jobs saved to one file and restored on a new computer. | M5 |
| ADOPT-7 | Owner's guide | From unboxing to a first board: install, the setup wizard, loading feeders, importing a board, running it; moving from OpenPnP; troubleshooting by symptom. | M5 |
| ADOPT-8 | Error reports, by choice | Crashes and machine errors sent to the project only if the owner turns it on, with the flight recorder's last minutes attached. | M5 |
| ADOPT-9 | Releases | Version numbers, a changelog, and data files whose format only changes with a conversion. | M5 |
| ADOPT-10 | Beyond the LumenPnP | Profiles for other machines (Klipper, grblHAL, other Marlin machines), a way to write one for a home-built machine, and push-pull, drag, and tube feeders (§7.4). The design allows it; no LumenPnP software does it today. | After 1.0 |

## 12. Repository layout

```
picnicplace/
  core/            Python package: picnicd, drivers, vision, job engine, CLI, and the
                   built-in machine profiles (core/src/picnicplace/profiles/); its
                   tests and their sample boards in core/tests/
  studio/          TypeScript GUI
  docs/            The website: spec, guides, code map, generated OpenAPI document
  hardware/        The datum and the test board: KiCad boards and the scripts that
                   generate them (CERN-OHL-S-2.0)
  AGENTS.md        Rules and commands for coding agents (CLAUDE.md points to it)
```

The [code map](developers/code-map.md) describes every module.

## 13. Open questions

1. ~~License~~ **Decided: MPL-2.0** (see §14).
2. ~~Config format~~ **Decided: TOML.**
3. ~~GUI framework~~ **Decided: React.**
4. ~~Video transport~~ **Decided: MJPEG and WebRTC** (see §6.5).
5. ~~Auth~~ **Decided:** single shared secret for 1.0; local-only motion planned next;
   roles later (§6.3).
6. ~~Client disconnect~~ **Decided:** motion requires a connected client; jobs pause, not
   end, when none are connected (§5.3).
7. Exact LumenPnP v4 firmware version: read it from the machine (`M115`) at M1.
8. ~~Platforms~~ **Decided:** Linux only for 1.0 (§9).
9. ~~Part on nozzle at pause~~ **Decided:** hold it (§5.3).
10. ~~Job creation apart from the machine~~ **Decided:** a Creator server, self-hosted on
    the machine or a server of its own, with engineers' accounts, is the source of truth
    for the library and jobs; cores connect out to it and keep calibration and a cache
    (§5.4).
11. A hosted Creator run by the PicnicPlace project: designed for, decided later (§5.4).
12. Splitting one job across machines: the job plan allows it; the planner comes later
    (§5.4).

## 14. Licensing (decided)

**License: Mozilla Public License 2.0 (MPL-2.0)** for all PicnicPlace code.

Goals: commercial users can adopt and integrate PicnicPlace without fear, while
improvements to PicnicPlace itself stay open.

- **File-level copyleft.** Anyone who distributes a modified version of a PicnicPlace
  source file must publish that file's source under MPL-2.0. Closed-source edits to the
  core are not allowed.
- **Proprietary additions are allowed in separate files.** A vendor can ship its own
  driver, feeder, or vision stage in its own files under its own license. This is an
  intentional tradeoff to keep commercial users comfortable.
- **Network clients are independent works.** Software that only talks to the core over
  the API (custom GUIs, MES or ERP integrations) can use any license.
- **Patent grant** protects users and contributors.
- **GPL compatible.** MPL-2.0 code can be combined into GPL projects.

Supporting policies:

- **Trademark.** The PicnicPlace name and logo are reserved by a written trademark policy.
  Forks may use the code but not the name, so a fork cannot present itself as the official
  project.
- **Contributions** use the Developer Certificate of Origin (`Signed-off-by` on
  commits), not a CLA. Copyright stays with the contributors, which keeps any later
  relicensing to a closed license impractical.
- **No OpenPnP code.** OpenPnP is GPL-3.0. Its code must not be copied or ported line by
  line. Reimplementing published algorithms and reading its file formats is fine.

Alternatives considered:

| License | Why not chosen |
|---|---|
| MIT / Apache-2.0 | Allows closed-source forks of the core. |
| GPL-3.0 | Many companies avoid it for products. Its copyleft also isn't triggered when software is only offered over a network, which matters for a network-first design. |
| AGPL-3.0 | Strongest protection, but many companies ban it outright. |
| LGPL-3.0 | Written around C-style linking, so it is ambiguous for Python and web code. MPL is clearer. |
| BSL / source-available | Not open source; would discourage contributors. |
