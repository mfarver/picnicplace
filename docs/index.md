---
title: Open source pick-and-place control
description: PicnicPlace is an open source, network-first controller for PCB pick-and-place machines.
hide:
  - navigation
  - toc
---

<div class="pp-hero" markdown>

![PicnicPlace. Assemble. Picnic. Repeat.](brand/picnicplace-logo-cropped.jpg){ .pp-logo }

<div markdown>

# PicnicPlace

An open source controller for PCB pick-and-place machines, built **network first**: a
headless core runs the machine, and every interface connects to it over a documented API.

[Try the simulator](guide/try-the-simulator.md){ .md-button .md-button--primary }
[Read the specification](SPEC.md){ .md-button }

</div>
</div>

!!! note "Assembling real boards, still early"

    PicnicPlace assembles real boards on a LumenPnP v4.1: on 23 November 2026 it placed
    all 179 machine parts of a board, at 165 parts per hour while working, calibrated by
    its own setup wizard. Only one machine has run it so far, and there is nothing to
    download yet: run it from source. Follow along on
    [GitHub](https://github.com/mfarver/picnicplace), or talk about it on
    [Discord](https://discord.gg/t3hbxJZkPN).

## A look at the Studio

These are real screens from the Studio, connected to the built-in simulator and running
the demo board from PicnicPlace's tests: a KiKit panel of four.

=== "Machine"

    ![The Machine workspace: the map, cameras, jog controls and head](images/studio-machine.jpg){ .pp-screenshot }
    /// caption
    The Machine workspace, with a run paused partway: the map of the bed (feeder rails,
    staging plates, the panel, and where each nozzle is), the top and bottom cameras, jog
    controls, the head's vacuum, pumps, valves and lights, and the run's next steps.
    ///

=== "Setup wizard"

    ![The setup wizard at its third stop](images/studio-wizard.jpg){ .pp-screenshot }
    /// caption
    The setup wizard calibrates the machine in three stops, each started with one
    button: homing, the cameras and the feeders; then, with a paper disc on the datum
    board, each nozzle's offset, height and vacuum levels; then the discard and park
    locations. Until it is done, the machine is limited and a banner says so.
    ///

=== "Prepare"

    ![The Prepare workspace with the demo panel placed on the bed](images/studio-prepare.jpg){ .pp-screenshot }
    /// caption
    Prepare: a KiCad board and its KiKit panel, imported and placed on the bed where
    every nozzle can reach every part, then published as a revision that runs exactly as
    it was checked.
    ///

=== "Parts"

    ![A part in the library with its footprint and a tape preview](images/studio-parts.jpg){ .pp-screenshot }
    /// caption
    The parts library: a part's footprint with pin 1 marked, and a preview of it in its
    tape, with a check that it fits.
    ///

=== "Feeders"

    ![The Feeders workspace with Photon feeders on the front rail](images/studio-feeders.jpg){ .pp-screenshot }
    /// caption
    Feeders: Photon feeders found on the bus, each with its part, and the rails
    calibrated from the fiducials of the feeders farthest apart.
    ///

=== "Run"

    ![The Run workspace, paused on a part that landed off its target](images/studio-run.jpg){ .pp-screenshot }
    /// caption
    A run in the simulator, with one nozzle made to drop its parts 0.3 mm off: each part
    is checked with the top camera once placed, the run pauses on one off its target, and
    its picture is on its line. Above, the run's statistics; below, the parts left out and
    why.
    ///

## Why PicnicPlace

<div class="grid cards" markdown>

-   **Network first**

    ---

    The core (`picnicd`) runs on the machine's computer. The Studio GUI, scripts, and
    your own tools connect over a versioned REST and WebSocket API. Closing a browser
    never stops a job.

-   **Safety in the core**

    ---

    Moves travel at safe Z, a physical safe-Z sensor is authoritative when the machine
    has one, only one client controls the machine at a time, and any client can pause
    it.

-   **Vision built in**

    ---

    OpenCV-based visual homing on the machine's datum, camera and nozzle calibration,
    board fiducials, pockets found by their tape's sprocket holes, and parts aligned on
    the bottom camera.

-   **Develop without a machine**

    ---

    A built-in simulator renders camera images from the machine's real geometry, and a
    fake Marlin firmware exercises the real driver, so most work needs no hardware.

-   **Machine profiles**

    ---

    One TOML file describes a machine: axes, nozzles, cameras, staging plates, keep-outs,
    and I/O. Where boards can go is computed from where every nozzle can reach.

-   **Open, and staying open**

    ---

    Licensed under the MPL-2.0: improvements to PicnicPlace stay open, while separate
    add-ons and API clients may use any license.

</div>

## Machines

The first machine is the **LumenPnP v4.1**, with a machine profile built from the
machine's published design files and real OpenPnP configurations. The **v4.2** has
its own profile, built on the v4.1's (its camera, datum, and discard tray are near the
left end of the front plate); it has not been run on a real v4.2 yet. A
[Quad 4c](SPEC.md#10-lumenpnp-target)
conversion is planned next, and the driver and profile design avoid LumenPnP-only
assumptions. See the [LumenPnP notes](hardware/lumenpnp-v4.md).

## Roadmap

| Milestone | Scope | Status |
|---|---|---|
| M0: Skeleton | Core, simulator, event socket, Studio shell | Done |
| M1: Manual control | Machine profiles, machine view, jogging, safe-Z interlock, control lease, Marlin driver, camera streams | Done, and working on a real LumenPnP v4.1 |
| M2: Calibration | Visual homing (also on a real LumenPnP), camera scale, the bottom camera, nozzle offsets (with a paper disc or the calibration token, found by its opening), heights by touch, vacuum levels, nozzle runout, a tip seat check on a paper pad after each tip change, discard and park locations, camera exposure, gain, and white balance (on Linux), and the setup wizard, all run on a real LumenPnP v4.1; lens calibration | In progress |
| M3: Single placement | Parts library (with shared tapes, pin 1, and a tape preview), Photon feeders (discovery, part assignment (with reel counts, shown on each feeder on the map, and a low-reel warning), feeding, slots calibrated from feeder fiducials (with a feeder's own offset from its fiducial, taught over its pocket and kept with it; and rails' heights by touching them), pockets found from sprocket holes (by their rims in black tape), and in paper tape whether a pocket holds a part and parts lying loose, tested on real frames), pick, bottom-camera alignment (the part's outline, then its footprint's pads, both ways round for a SOT-23; tested on real frames), ring lights set to a color, training how the bottom camera sees a part (approved by the operator from its footprint drawn over it; in a run, with the part it then places, on a new part's first pick and before a part no other look sees is given up), and place: done, and placing real boards on a LumenPnP v4.1 | In progress |
| M4: Jobs | KiCad board and KiKit panel import (footprint bodies read without leads drawn on F.Fab, and each new part's tape guessed from its footprint), placing a job within every nozzle's reach (or from a fiducial under the camera), board fiducials, planner and dry run (warning of a part whose footprint is not the board's, and listing first what will run out (strips, trays, and counted reels) beside Start, naming the placements that would wait; with a printable load list), blocked placements planned again on resume, running a whole job with pause, step, and skip (its steps listed in the order the run takes them, parking the head on a pause for the operator, and kept on disk to resume after a restart), strips and trays on the bed (drawn to scale on the map), and a placement's or pick's footprint drawn on the top camera's picture, feeders rescanned (the last scan kept over a restart) and each one's fiducial found on its first pick in a run, picks kept centered by the top or the bottom camera or both (auto), parts sent to the nozzles whose tips suit them (by size, and learned from picks), each part looked at again by the bottom camera after its last turn, and checked against its pads by the top camera once placed (those off held for one review at the end of the run), run statistics with placements per hour (working, and overall with pauses), and a flight recorder (done, and run on a real LumenPnP v4.1: a first board with 170 of its 179 machine parts on 20 November 2026, a second with all 179 on 23 November); run history | In progress |
| M5: 1.0 | Packaging and user documentation; the operator app at the machine and the Creator, a website for preparing jobs (job revisions, accounts, house parts, problem reports), a calibration checklist, and parts counted on every reel and tray | Started: job revisions and job files, which runs run; the calibration checklist; the top and bottom cameras and the nozzle offsets calibrated; board and part heights found by touch; each nozzle's vacuum levels measured; heights and vacuum levels kept for each nozzle tip, and the fitted tip's size seen by the bottom camera; tip changes asked for in a dialog, with the head at the front; the setup wizard, choosing the machine, its serial port and cameras and calibrating it, with the machine limited until it is done; homing asks that the nozzles be level; the PicnicPlace datum and test board drawn in KiCad, and the datum's printed holder modeled (not yet made); a first control panel at the machine, a 7" touchscreen on USB showing the machine's state, with Home, Pause and Stop, and a printed enclosure for it and an E-stop, printed, with a bill of materials |

Before 1.0, some work is added to those milestones (see the
[specification, §11.1](SPEC.md#111-before-10-what-users-will-expect)):

| For | What | Milestone |
|---|---|---|
| Parity with other LumenPnP software | Operator takeover of a failed feed, pick, or alignment; preflight; run history and reports; running the next board; backlash compensation; vision datasets with scores | M2 to M4 |
| Parity with other LumenPnP software | Installing on a Raspberry Pi; OpenPnP machine import and job export; a feedback button | M5 |
| Adoption | Placement files from EasyEDA, Altium, Eagle and Fusion, and CSV; recovering from hardware dropouts; changing feeders during a run | M4 |
| Adoption | Updates from the Studio, a ready-made SD card image, backup and restore, an owner's guide, error reports by choice, and releases | M5 |
| Adoption | Other machines, controllers, and feeders | After 1.0 |

## Get involved

PicnicPlace is written in Python (the core) and TypeScript with React (the Studio), on
Linux first, with macOS supported for development. Start with
[Contributing](contributing.md), and open an issue or a discussion on
[GitHub](https://github.com/mfarver/picnicplace). For questions and talk, join the
[PicnicPlace Discord](https://discord.gg/t3hbxJZkPN).

<small>LumenPnP and Opulo are trademarks of Opulo. PicnicPlace is an independent project
and is not affiliated with or endorsed by Opulo.</small>
