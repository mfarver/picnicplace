"""The feeder service: finds feeders, feeds them, and knows where to pick from each.

Fixed feeders (strips of tape and trays held on the bed) have no slot and no bus: each
pick takes the next part in order, and when none are left the operator refills it.

A slot's pick location is the profile's nominal location plus the slot's correction from
the feeder setup. Corrections are taught by eye (center the top camera over the pocket)
or found from the feeder's alignment fiducial: once the fiducial's offset from the pick
location has been measured on one feeder, every other slot can be calibrated by finding
its fiducial with the camera.
"""

import asyncio
import contextlib
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import Field

from picnicplace.camera.synthetic import TapeScene
from picnicplace.feeders.ahead import FedAhead
from picnicplace.feeders.photon import MAX_FEED_AHEAD_MM, FeedUnderWay, PhotonBus
from picnicplace.feeders.pocket import (
    PocketFix,
    choose_pocket,
    pocket_choices,
    pocket_from_holes,
)
from picnicplace.feeders.rails import fit_rail, residual
from picnicplace.feeders.setup import (
    FeederAssignment,
    FeederSetupStore,
    FixedFeeder,
    PartTop,
    PickLearning,
    PickMethod,
    PickMisses,
    RailCalibration,
    RailPoint,
    SlotCalibration,
)
from picnicplace.feeders.sim import SimulatedPhotonBus
from picnicplace.feeders.slots import Slot, machine_slots
from picnicplace.library import Library, Part, Tape
from picnicplace.library.models import Size
from picnicplace.library.tape import (
    POCKET_TO_SPROCKET,
    SPROCKET_DIAMETER,
    SPROCKET_PITCH,
    geometry,
)
from picnicplace.machine.errors import (
    FeederEmptyError,
    FeederError,
    FeedNotAnsweredError,
    InvalidTargetError,
    NoSprocketHolesError,
    NotSupportedError,
)
from picnicplace.machine.profile import FeederBank, Nozzle, Point
from picnicplace.machine.service import MachineService
from picnicplace.machine.simulator import SimulatorDriver
from picnicplace.machine.sniff import SniffError, sniff
from picnicplace.operations import OperationManager
from picnicplace.schemas import Operation, WireModel
from picnicplace.simparts import PartShape, SimulatedParts
from picnicplace.vision.fiducial import Polarity
from picnicplace.vision.pockets import PocketRhythm
from picnicplace.vision.tape import holds_part

log = logging.getLogger(__name__)

DEFAULT_PITCH = 4.0
"""Feed distance when neither the feeder nor its part says: the most common pitch."""
PROFILE_TAPE_WIDTH = 8.0
"""The tape width the profile's feeder pick locations are for."""

FIDUCIAL_SEARCH_MM = 3.0

POCKET_KEEP_OUT_MM = 0.4
"""Loose parts are not looked for this far past a part's larger half-side round each
pocket: the pocket's own walls are darker than the paper."""
HOLE_KEEP_OUT_MM = 0.25
"""...nor this far round each sprocket hole."""
MATCH_SEARCH_MM = 1.0
"""Holes matched by their shape are looked for up to this far either side of the hole
line: as far as a hole may lie from it and still count (``pocket_from_holes``)."""
RHYTHM_SEARCH_MM = 0.6
"""Holes are looked for by their rhythm this far either side of where the hole line should
be: no further, as another tape's holes may lie beyond."""
RHYTHM_BAND_MM = 0.3
"""...in bands this wide along the line."""
RHYTHM_MAX_SHIFT_MM = 0.75
"""Holes found by their rhythm may move the pocket no further than this along the tape."""
POCKET_EDGE_BAND = 0.6
"""Pockets found by their edges (no sprocket holes in view) are sampled in a band this
fraction of the part's width across the tape: the pocket's middle, clear of its sides."""
POCKET_EDGE_SLACK_MM = (0.05, 0.6)
"""...and taken to be the part's outline along the tape long, plus between these: real
pockets measured 0.05 to 0.55 mm longer than the library's outline of their parts."""
POCKET_EDGE_SHORTEST_MM = 0.6
"""With no part known, pockets are looked for from this long to half a pitch."""
MIN_HOLES = 2
"""Sprocket holes found as round marks, fewer than this, are looked for again by their
rims: one hole alone may be something else on the hole line."""

RAIL_SEARCH_ACROSS_MM = (7.0, 14.0, 21.0)
"""Searching for a rail's end fiducial, the camera also looks this far to either side of
where it is expected, across the rail: with the frame's search radius, up to 26 mm. A
real rail was 17 mm across from its profile's place."""
RAIL_SEARCH_ALONG_MM = 5.0
"""And this far along the rail. A fiducial found more than half a slot along the rail
from where it was expected may be the next feeder's, so it is not taken."""
SIM_NOSE_RISE_MM = 2.0
"""In the simulator, how far a feeder's nose stands above its parts' tops."""
SIM_NOSE_RADIUS_MM = 3.0
"""...and how far round its fiducial it is flat, for a nozzle to seal on."""
NOSE_SEARCH_MM = 3.0
"""Calibrating rails, the first feeder nose is searched for from safe Z to the bottom of
the nozzle's travel; each after, only this far either side of the last found (the noses
on one machine lie within a millimeter or two), so a fiducial that does not seal does not
drive the nozzle to the bottom of its travel again."""
RAIL_SEARCH_RADIUS_MM = 5.0
"""How far from each frame's center a fiducial is looked for: within the top camera's
view."""
RAIL_MIN_SPAN = 1 / 3
"""A rail is fitted to fiducials at least this fraction of its length apart."""
RAIL_RESIDUAL_MM = 1.0
"""A rail fitted to more than two fiducials that misses one by more than this is
suspect: a fiducial was mistaken, or a rail is bent."""
"""Look for a feeder's fiducial this far from where it should be."""

Z_OFFSET_SAME_MM = 0.005
"""A nozzle's Z offset closer than this to the one a part top was found with is the
same: the top still holds."""
FIDUCIAL_POLARITY: Polarity = "bright"
"""A feeder's fiducial is copper on a black board: bright. Sprocket holes in tape lying
near it are dark, and round, and about the right size, so the finder must not take them
(seen on a real machine)."""

FIDUCIAL_DIAMETERS = (0.5, 2.5)
"""Diameter range searched when the profile does not give the fiducial's size."""

SIM_FIDUCIAL_OFFSET = Point(x=19.15, y=-4.1)
"""Where the simulator draws a feeder's fiducial when the profile gives none: as on
Opulo's Photon feeders, along the feed from the pick location and across from the
sprocket holes' line."""

PHOTON_WINDOW = (-7.7, 4.8, -5.5, 1.75)
"""A Photon feeder's pick window, from Opulo's design: along the feed from the pick
location, and across from the sprocket holes' line (toward the holes positive)."""
PHOTON_V2_WINDOW_EDGE = -1.0
"""A version 2 Photon feeder's window stops this far short of the sprocket holes' line
(across, toward the holes positive): it covers the holes."""

PHOTON_ACROSS = (-11.5, 3.5)
"""A Photon feeder's sides, across from the sprocket holes' line."""

SIM_FIDUCIAL_MARKS = 2.0
"""The two small marks beside a Photon feeder's fiducial, this far to either side across
the tape (on an 8 mm feeder)."""

SIM_PICK_RADIUS = 1.5
"""A simulated pick this close to a pocket takes its part."""

POCKET_FIT = 0.25
"""Teaching a strip's last part: how far (in pockets) from a whole number of pockets the
first and last parts may lie, for centering the camera by eye."""

SIM_FIXED_ERROR = Point(x=0.15, y=-0.1)
"""How far a simulated strip or tray really is from where its setup says."""

LEARN_FIRST = 4
"""A feeder's first picks are averaged evenly; after these, each counts for LEARN_GAIN."""
LEARN_GAIN = 0.25
LEARN_MAX_MISS_MM = 1.5
"""A pick this far off center is not learned from: likely a part that tipped or slid."""
LEARN_MAX_OFFSET_MM = 3.0
"""The learned offset never moves a pick further than this."""
MISS_WINDOW = 20


class FeederState(WireModel):
    uuid: str
    initialized: bool
    assignment: FeederAssignment | None


class PocketCheck(WireModel):
    """Where vision last found the pick pocket, from the tape's sprocket holes."""

    at: Point
    along: float
    """From the slot's pick location along the feed, in mm."""
    across: float
    holes: int
    part: bool | None = Field(
        default=None,
        description=(
            "Whether the pocket holds a part, as the top camera sees it: paper tape and "
            "parts with a known body only. None if not judged."
        ),
    )
    loose: list[Point] = Field(
        default_factory=list[Point],
        description="Parts seen lying loose on the tape in view, out of their pockets.",
    )
    outline: Size | None = Field(
        default=None,
        description=(
            "The part's outline, leads and all, along its footprint's X and Y (mm), where "
            "the library gives its body: for drawing the pocket on the camera's picture."
        ),
    )
    angle: float | None = Field(
        default=None,
        description="The footprint's X axis in machine degrees, with the outline.",
    )


@dataclass(frozen=True)
class PartSize:
    """A part's body and its whole outline, leads and all, in mm (length, width), and its
    rotation in the tape, if known."""

    body: tuple[float, float]
    outline: tuple[float, float]
    in_tape: float | None = None


class SlotState(WireModel):
    slot: Slot
    pick: Point
    """Where to pick: nominal plus the correction, if any."""
    calibration: SlotCalibration | None
    learned: PickLearning | None
    """What the bottom camera has learned of this slot's picks, with its feeder now."""
    pick_offset: Point | None = None
    """The feeder's own pick offset, taught over its pocket: how far its pick location
    is from where its fiducial puts it, in the tape's frame (mm along, across)."""
    feeder: FeederState | None
    error: str | None
    pocket: PocketCheck | None
    warning: str | None = None
    """Something to check, such as a part whose tape is not as wide as the feeder's."""


class FixedFeederState(WireModel):
    id: str
    feeder: FixedFeeder
    remaining: int
    next: Point | None
    """Where the next part is, or None when it is empty."""
    angle: float | None
    """The parts' machine angle, if known (a strip needs its part's tape rotation)."""
    pocket: PocketCheck | None
    learned: PickLearning | None
    warning: str | None = None
    """Something to check, such as a part whose tape is not as wide as the holder's."""


def width_mismatch(
    where: str, feeder_width: float | None, part: Part | None, tape: Tape | None
) -> str | None:
    """A warning when a feeder (or strip holder) takes tape of one width and its part's
    tape is another: the part was put in the wrong feeder, or given the wrong tape."""
    if feeder_width is None or part is None or tape is None or tape.width is None:
        return None
    if abs(feeder_width - tape.width) < 0.01:
        return None
    return (
        f"{where} takes {feeder_width:g} mm tape, but {part.id} comes in {tape.width:g} mm "
        "tape: check the part is in the right feeder, and its tape in the Parts workspace"
    )


class RailState(WireModel):
    bank: str
    label: str
    first_slot: str
    last_slot: str
    calibration: RailCalibration | None
    """Fiducials found on the rail, and the rail fitted to them, if any."""


class FeedersState(WireModel):
    bus: Literal["photon"] | None
    scanned: bool
    """Whether the bus has been scanned since the core started."""
    restored: bool = False
    """Not scanned since the core started: the slots show what the last scan before it
    found. Feeding needs a new scan (a run does one first)."""
    slots: list[SlotState]
    fiducial_offset: Point | None
    fiducial_offset_source: Literal["measured", "profile"] | None
    assignments: dict[str, FeederAssignment]
    """Every feeder the setup knows, by ID, found or not."""
    fixed: list[FixedFeederState]
    """Strips and trays on the bed."""
    rails: list[RailState]
    """Each feeder rail, and where it really is, if calibrated."""


def rotate(p: Point, degrees: float) -> Point:
    a = math.radians(degrees)
    c, s = math.cos(a), math.sin(a)
    return Point(x=p.x * c - p.y * s, y=p.x * s + p.y * c)


def sim_slot_error(number: int) -> Point:
    """How far a simulated slot really is from its nominal place: fixed per slot, within
    half a millimeter, so calibration has something to find."""
    return Point(x=((number * 37) % 11 - 5) * 0.1, y=((number * 53) % 9 - 4) * 0.1)


class FeederService:
    def __init__(
        self,
        machine: MachineService,
        operations: OperationManager,
        store: FeederSetupStore,
        library: Callable[[], Library | None],
        simulated: SimulatedPhotonBus | None = None,
    ) -> None:
        self._machine = machine
        self._operations = operations
        self._store = store
        self._library = library
        self._profile = machine.profile
        self._nominal = machine_slots(self._profile)
        """The slots where the profile puts them."""
        self._banks: dict[str, FeederBank] = {b.id: b for b in self._profile.feeder_banks}
        self._slots: list[Slot] = []
        """The slots where their rails really are (see ``_apply_rails``)."""
        self._by_id: dict[str, Slot] = {}
        self._apply_rails()
        self.sim_rail_errors: dict[str, tuple[float, float, float]] = {}
        self.sim_loose_tapes: list[tuple[float, float, float]] = []
        """In the simulator, lengths of empty tape lying loose on the machine, as (x, y,
        direction in degrees) of a point on their pockets' line: their sprocket holes are
        round and about a fiducial's size, but dark."""
        """Simulated rails: how far each bank really is from the profile, by bank ID: a
        shift (x, y) in mm and a turn in degrees about its first slot."""
        self.sim_part_height_error = 0.0
        self.sim_rail_heights: dict[str, tuple[float, float]] = {}
        """Simulated rails: how much higher than the profile says each bank really is at
        its first slot and at its last, by bank ID; in between, in proportion."""
        self.sim_parts_turned: dict[str, float] = {}
        """Simulated feeders: degrees each slot's parts really sit turned in their tape from
        what the library says (a reel of SOT-23s turned 180, say), by slot ID."""
        self.sim_pocket_offsets: dict[str, tuple[float, float]] = {}
        """Simulated feeders: how far each slot's pockets really sit from where its feeder's
        fiducial puts them (mm along the feed, across toward the sprocket holes), by slot
        ID: a feeder built a little differently, or one tooth off."""
        self.sim_no_fiducials: set[str] = set()
        """Simulated feeders with no fiducial (a version 2 Photon feeder), by slot ID: their
        window covers the sprocket holes too."""
        self.sim_empty_pockets: dict[str, int] = {}
        """Simulated feeders: how many empty pockets (a reel's leader) still come to each
        slot's pick location, by slot ID, the one there now first."""
        """Simulated parts: how far (mm, up positive) their tops in feeders, strips, and
        trays really are from the profile's or the setup's pick height."""
        self._bus = (
            PhotonBus(machine.driver.rs485) if self._profile.feeder_bus == "photon" else None
        )
        # What the last scan found, kept over a restart: the run's plan and the Studio
        # show it until the next scan, which a run does first, and which feeding needs.
        known = {s.id for s in self._slots}
        self._found: dict[str, str] = {
            k: v for k, v in store.setup.found.items() if k in known and self._bus is not None
        }
        """Slot ID to the ID of the feeder found there."""
        self._initialized: set[str] = set()
        self._errors: dict[str, str] = {}
        self._scanned = False
        self._pockets: dict[str, PocketCheck] = {}
        self._retry: dict[str, list[int]] = {}
        """Strips and trays: pockets a pick came up empty from, to try once more first (the
        part may still be in it)."""
        self._retried: dict[str, set[int]] = {}
        """Strips and trays: pockets given their one more try."""

        self._sim = simulated
        self._sim_full: dict[int, bool] = {}
        self._sim_fixed_taken: dict[str, set[int]] = {}
        """Simulated strips and trays: the parts really gone from each."""
        self._tapes: tuple[TapeScene, ...] | None = None
        self._tape_at: dict[int, TapeScene] = {}
        self.sim_parts: SimulatedParts | None = None
        if simulated is not None:
            simulated.on_change = self._invalidate
            machine.scene_tapes = self._scene_tapes
            driver = machine.driver
            if isinstance(driver, SimulatorDriver):
                parts = SimulatedParts(
                    self._take_from_tape, top_at=self._sim_top_at, board_at=driver.board_at
                )
                self.sim_parts = parts
                driver.pick_source = parts.pick
                plain = driver.surface_at
                driver.surface_at = lambda x, y: (
                    self._sim_nose_at(x, y) or (plain(x, y) if plain is not None else None)
                )
                driver.on_drop = parts.drop
                driver.rim_at = parts.rim_at
                machine.scene_parts = parts.scene

    # --- State ---------------------------------------------------------------------------

    @property
    def setup(self) -> FeederSetupStore:
        return self._store

    def fiducial_offset(self, bank: FeederBank) -> tuple[Point | None, str | None]:
        measured = self._store.setup.fiducial_offset
        if measured is not None:
            return measured, "measured"
        if bank.fiducial_offset is not None:
            return bank.fiducial_offset, "profile"
        return None, None

    def calibration(self, slot: Slot) -> SlotCalibration | None:
        """The slot's pick correction, if it applies to the feeder in it now: one found
        from another feeder's fiducial does not."""
        cal = self._store.setup.slots.get(slot.id)
        if cal is None or cal.feeder is None or cal.feeder == self._found.get(slot.id):
            return cal
        return None

    def pick(self, slot: Slot) -> Point:
        cal = self.calibration(slot)
        if cal is None:
            # The profile's pick location is for 8 mm tape; wider tape's pockets lie
            # farther from the sprocket holes, on the same feeder.
            line, _ = self._pocket_line(slot)
            wider = rotate(Point(x=0, y=_pocket_line_for(PROFILE_TAPE_WIDTH) - line), slot.rotation)
            return Point(x=slot.pick.x + wider.x, y=slot.pick.y + wider.y)
        pick = Point(x=slot.pick.x + cal.correction.x, y=slot.pick.y + cal.correction.y)
        offset = self._pick_offset(slot, cal)
        if offset is not None:
            shift = rotate(offset, slot.rotation)
            pick = Point(x=pick.x + shift.x, y=pick.y + shift.y)
        return pick

    def taught_for_feeder(self, slot: Slot) -> bool:
        """Whether the slot's pick location was taught by eye for the feeder in it now: a
        version 2 Photon feeder has no fiducial, so that is where its picks go."""
        cal = self.calibration(slot)
        return (
            cal is not None
            and cal.basis == "taught"
            and cal.feeder is not None
            and cal.feeder == self._found.get(slot.id)
        )

    def _pick_offset(self, slot: Slot, cal: SlotCalibration | None) -> Point | None:
        """The feeder's own pick offset, where its slot is calibrated from its fiducial."""
        if cal is None or cal.basis != "fiducial" or cal.feeder is None:
            return None
        if cal.feeder != self._found.get(slot.id):
            return None
        return self._store.setup.pick_offsets.get(cal.feeder)

    def state(self) -> FeedersState:
        setup = self._store.setup
        slots: list[SlotState] = []
        for slot in self._slots:
            uuid = self._found.get(slot.id)
            feeder = (
                FeederState(
                    uuid=uuid,
                    initialized=slot.id in self._initialized,
                    assignment=setup.feeders.get(uuid),
                )
                if uuid is not None
                else None
            )
            slots.append(
                SlotState(
                    slot=slot,
                    pick=self.pick(slot),
                    calibration=self.calibration(slot),
                    learned=self.learned(slot.id),
                    pick_offset=self._pick_offset(slot, self.calibration(slot)),
                    feeder=feeder,
                    error=self._errors.get(slot.id),
                    pocket=self._pockets.get(slot.id),
                    warning=self._width_warning(slot.label, feeder.assignment if feeder else None),
                )
            )
        offset, source = (
            self.fiducial_offset(self._profile.feeder_banks[0])
            if self._profile.feeder_banks
            else (None, None)
        )
        return FeedersState(
            bus=self._profile.feeder_bus,
            scanned=self._scanned,
            restored=not self._scanned and bool(self._found),
            slots=slots,
            fiducial_offset=offset,
            fiducial_offset_source=source,  # type: ignore[arg-type]
            assignments=dict(setup.feeders),
            fixed=[self.fixed_state(i) for i in sorted(setup.fixed, key=_fixed_order)],
            rails=[self._rail_state(bank) for bank in self._profile.feeder_banks],
        )

    def fixed_state(self, fixed_id: str) -> FixedFeederState:
        f = self.fixed(fixed_id)
        return FixedFeederState(
            id=fixed_id,
            feeder=f,
            remaining=f.remaining,
            next=f.position(f.picked) if f.remaining else None,
            angle=self.fixed_angle(f),
            pocket=self._pockets.get(fixed_id),
            learned=self.learned(fixed_id),
            warning=(
                width_mismatch(self.fixed_label(fixed_id), f.tape_width, part, self.tape_of(part))
                if f.kind == "strip" and (part := self.fixed_part(f)) is not None
                else None
            ),
        )

    def _width_warning(self, where: str, assignment: FeederAssignment | None) -> str | None:
        if assignment is None:
            return None
        part = self._part(assignment)
        return width_mismatch(where, assignment.tape_width, part, self.tape_of(part))

    def slot(self, slot_id: str) -> Slot:
        slot = self._by_id.get(slot_id)
        if slot is None:
            raise InvalidTargetError(f"no feeder slot {slot_id!r}")
        return slot

    def _need_bus(self) -> PhotonBus:
        if self._bus is None:
            raise NotSupportedError("this machine has no feeder bus")
        return self._bus

    def _address(self, slot: Slot) -> int:
        if slot.address is None:
            raise NotSupportedError(f"{slot.label} has no bus address")
        return slot.address

    # --- Bus -----------------------------------------------------------------------------

    def start_scan(self) -> Operation:
        """Ask every slot for its feeder, and initialize each feeder found."""
        self._need_bus()
        self._machine.check_can_actuate()
        return self._operations.start("feeder_scan", self.scan)

    @property
    def has_bus(self) -> bool:
        return self._bus is not None

    async def scan(self) -> str:
        """Ask every slot for its feeder, and initialize each feeder found."""
        bus = self._need_bus()
        for ahead in self._store.fed_ahead.all():
            # A feeder answers nothing while its tape moves, and would not be found.
            await self._settle(ahead)
        found: dict[str, str] = {}
        initialized: set[str] = set()
        errors: dict[str, str] = {}
        for slot in self._slots:
            if slot.address is None:
                continue
            try:
                uuid = await bus.feeder_id(slot.address)
                if uuid is None:
                    continue
                found[slot.id] = uuid
                await bus.initialize(slot.address, uuid)
                initialized.add(slot.id)
            except FeederError as e:
                errors[slot.id] = str(e)
        self._found, self._initialized, self._errors = found, initialized, errors
        self._scanned = True
        self._store.setup.found = dict(found)
        self._store.save()
        self._invalidate()
        new = [u for u in found.values() if u not in self._store.setup.feeders]
        parts = [f"Found {len(found)} feeder{'' if len(found) == 1 else 's'}"]
        if new:
            parts.append(f"{len(new)} new")
        if errors:
            parts.append(f"{len(errors)} with errors")
        return ", ".join(parts) + "."

    def feed_distance(self, slot: Slot) -> float:
        uuid = self._found.get(slot.id)
        assignment = self._store.setup.feeders.get(uuid) if uuid else None
        if assignment is not None and assignment.part_pitch:
            return assignment.part_pitch
        tape = self.tape_of(self._part(assignment))
        if tape is not None and tape.pitch:
            return tape.pitch
        return DEFAULT_PITCH

    def check_can_feed(self, slot: Slot) -> None:
        self._need_bus()
        self._address(slot)
        if slot.id not in self._initialized:
            raise FeederError(f"{slot.label}: no initialized feeder; scan the feeders first")

    async def feed(
        self,
        slot: Slot,
        distance: float | None = None,
        meanwhile: Callable[[], Awaitable[None]] | None = None,
    ) -> float:
        """Feed a slot's tape and wait for it. For use inside an operation. Returns the
        distance fed. ``meanwhile``: something to do while the tape moves, such as the
        head's travel to the slot (see ``PhotonBus.feed``); if the feeder does not take
        the command, it is not done, and the caller does it after."""
        self.check_can_feed(slot)
        bus = self._need_bus()
        address = self._address(slot)
        mm = self.feed_distance(slot) if distance is None else distance
        # Pause holds an advance as it holds a move.
        await self._machine.hold()
        if (ahead := self._store.fed_ahead.remove(self._found.get(slot.id))) is not None:
            # Fed on past the part that was waiting (by the Feed button, say).
            await self._settle(ahead)
        unanswered: FeedNotAnsweredError | None = None
        moving = False

        async def alongside() -> None:
            nonlocal moving
            moving = True
            if meanwhile is not None:
                await meanwhile()

        try:
            await bus.feed(address, mm, alongside if meanwhile is not None else None)
        except FeedNotAnsweredError as e:
            # The reply may be lost though the tape moved: what was seen of the pocket is
            # forgotten as after a feed, so the camera looks again.
            self._errors[slot.id] = str(e)
            unanswered = e
        except FeederError as e:
            self._errors[slot.id] = str(e)
            raise
        except BaseException:
            # What was done alongside failed, or the pick was cancelled, once the feeder had
            # taken the command: the tape moved, and is counted as fed.
            if moving:
                self._fed(slot, mm)
            raise
        if unanswered is None:
            self._errors.pop(slot.id, None)
        self._fed(slot, mm)
        if unanswered is not None:
            raise unanswered
        return mm

    # --- Feeding ahead -------------------------------------------------------------------

    def fed_ahead(self, slot: Slot) -> FedAhead | None:
        """The part waiting in a slot's pick pocket, fed there before its pick."""
        return self._store.fed_ahead.get(self._found.get(slot.id))

    async def feed_ahead(self, slot: Slot) -> bool:
        """Tell a slot's feeder to bring its next part, for a pick to come, and do not wait
        for it: ``finish_ahead`` does, at the pick. For use inside an operation, once no
        part from the slot is still to be confirmed on its nozzle (an empty pick is tried
        again from the same pocket). False if it was not fed: a part is waiting already,
        or the feed is for the pick itself to do, and to report what is wrong."""
        uuid = self._found.get(slot.id)
        mm = self.feed_distance(slot)
        if (
            uuid is None
            or slot.id not in self._initialized
            or mm > MAX_FEED_AHEAD_MM
            or self._store.fed_ahead.get(uuid) is not None
        ):
            return False
        bus, address = self._need_bus(), self._address(slot)
        # Pause holds an advance as it holds a move.
        await self._machine.hold()
        under_way: FeedUnderWay | None = None
        unanswered: FeedNotAnsweredError | None = None
        try:
            under_way = await bus.start_feed(address, mm)
        except FeedNotAnsweredError as e:
            unanswered = e  # the tape may have moved: the pick looks, and says so
        except FeederError as e:
            log.warning("%s: not fed ahead: %s", slot.label, e)
            return False
        self._store.fed_ahead.add(uuid, FedAhead(under_way, unanswered))
        self._machine.recorder.event("feed.ahead", slot=slot.id, mm=mm)
        self._fed(slot, mm)
        return True

    async def finish_ahead(self, slot: Slot, meanwhile: Callable[[], Awaitable[None]]) -> None:
        """At a pick from a slot fed ahead: do ``meanwhile`` (the head's travel), then wait
        for the tape if it is still moving. The part is then the pick's to take. If the
        travel fails or is stopped, the part stays waiting."""
        ahead = self.fed_ahead(slot)
        assert ahead is not None
        await meanwhile()
        loop = asyncio.get_running_loop()
        arrived = loop.time()
        try:
            if ahead.under_way is not None:
                await self._need_bus().finish_feed(ahead.under_way)
            if ahead.unanswered is not None:
                raise ahead.unanswered
        except FeederError as e:
            self._errors[slot.id] = str(e)
            self._store.fed_ahead.remove(self._found.get(slot.id))
            self._invalidate()
            raise
        self._errors.pop(slot.id, None)
        self._store.fed_ahead.remove(self._found.get(slot.id))
        self._machine.recorder.event(
            "feed.waited", slot=slot.id, seconds=round(loop.time() - arrived, 3)
        )

    def keep_ahead(self) -> None:
        """A run starts or resumes: the feeders may have been handled since they were fed,
        so a part waiting may be gone from its pocket (see ``FedAhead.kept``)."""
        for ahead in self._store.fed_ahead.all():
            ahead.kept = True

    async def _settle(self, ahead: FedAhead) -> None:
        """Wait for a feed ahead to end, whatever comes of it."""
        if ahead.under_way is not None:
            with contextlib.suppress(FeederError):
                await self._need_bus().finish_feed(ahead.under_way)
            ahead.under_way = None

    def _fed(self, slot: Slot, mm: float) -> None:
        """Keep count of a feed, and forget what was seen of the tape before it."""
        address = self._address(slot)
        # A feed with no answer most often moved the tape: counted as one that did.
        self._count_feed(slot, mm)
        # The simulator's tape: taken to have moved, as real tape most often has when a
        # reply is lost (on a machine, the camera sees the tape; this is kept only here).
        if mm > 0:
            left = self.sim_empty_pockets.get(slot.id, 0)
            if left > 0:
                self.sim_empty_pockets[slot.id] = left - 1
            self._sim_full[address] = left <= 1
        self._invalidate()

    def start_feed(self, slot_id: str, distance: float | None) -> Operation:
        slot = self.slot(slot_id)
        self._machine.check_can_actuate()
        self._machine.check_not_paused()
        self.check_can_feed(slot)

        async def work() -> str:
            mm = await self.feed(slot, distance)
            return f"{slot.label}: fed {mm:g} mm."

        return self._operations.start("feed", work)

    def part(self, slot: Slot) -> Part | None:
        """The library part in the feeder found in a slot, if it has one."""
        uuid = self._found.get(slot.id)
        return self._part(self._store.setup.feeders.get(uuid) if uuid else None)

    def bank(self, slot: Slot) -> FeederBank:
        return self._banks[slot.bank]

    async def identify(self, slot_id: str) -> bool:
        slot = self.slot(slot_id)
        bus = self._need_bus()
        uuid = self._found.get(slot.id)
        if uuid is None:
            raise FeederError(f"{slot.label}: no feeder found there; scan the feeders first")
        self._machine.check_can_actuate()
        return await bus.identify(uuid)

    # --- Setup ---------------------------------------------------------------------------

    def assign(self, uuid: str, assignment: FeederAssignment) -> None:
        """Say what a feeder holds. Its reel count is kept (set with ``set_reel``), unless
        the part changed: another part is another reel."""
        old = self._store.setup.feeders.get(uuid)
        if old is not None and old.part_id == assignment.part_id:
            assignment = assignment.model_copy(
                update={"reel_left": old.reel_left, "reel_low": old.reel_low}
            )
        else:
            assignment = assignment.model_copy(update={"reel_left": None, "reel_low": None})
            self._store.fed_ahead.remove(uuid)  # its tape was changed
        self._store.setup.feeders[uuid] = assignment
        self._store.save()
        self._invalidate()

    def set_reel(self, uuid: str, left: int | None, low: int | None) -> FeederAssignment:
        """How many parts are on a feeder's reel (counted down by each feed from now), and
        the level to warn the operator at. None: not counted, or no warning."""
        assignment = self._store.setup.feeders.get(uuid)
        if assignment is None or assignment.part_id is None:
            raise InvalidTargetError(
                f"feeder {uuid} holds no part: say which part it holds before counting its reel"
            )
        assignment = assignment.model_copy(update={"reel_left": left, "reel_low": low})
        self._store.setup.feeders[uuid] = assignment
        self._store.save()
        return assignment

    def _count_feed(self, slot: Slot, mm: float) -> None:
        """Take what a feed advanced off its reel's count, in parts (a feed back adds)."""
        uuid = self._found.get(slot.id)
        assignment = self._store.setup.feeders.get(uuid) if uuid else None
        if assignment is None or assignment.reel_left is None:
            return
        parts = round(mm / self.feed_distance(slot))
        if parts == 0:
            return
        left = max(0, assignment.reel_left - parts)
        assert uuid is not None
        self._store.setup.feeders[uuid] = assignment.model_copy(update={"reel_left": left})
        self._store.save()
        low = assignment.reel_low
        if low is not None and left <= low < assignment.reel_left:
            log.warning("%s: its reel is low, %d parts left", slot.label, left)

    def forget(self, uuid: str) -> None:
        self._store.setup.feeders.pop(uuid, None)
        self._store.save()
        self._invalidate()

    def teach_pick(self, slot_id: str, at: Point) -> SlotCalibration:
        """The pick location is here (the camera was centered over the pocket by eye).

        Where the slot is calibrated from its feeder's fiducial, what is taught is that
        feeder's own pick offset from it: kept with the feeder, so finding its fiducial
        again (as every run does) keeps it. Otherwise the slot's pick location is taught,
        for the feeder in it now; finding that feeder's fiducial later turns it into the
        feeder's offset."""
        slot = self.slot(slot_id)
        setup = self._store.setup
        feeder = self._found.get(slot.id)
        cal = self.calibration(slot)
        setup.learned.pop(slot.id, None)
        if cal is not None and cal.basis == "fiducial" and cal.feeder is not None:
            base = Point(x=slot.pick.x + cal.correction.x, y=slot.pick.y + cal.correction.y)
            setup.pick_offsets[cal.feeder] = _round_point(
                rotate(Point(x=at.x - base.x, y=at.y - base.y), -slot.rotation)
            )
            self._store.save()
            return cal
        cal = SlotCalibration(
            correction=Point(x=round(at.x - slot.pick.x, 3), y=round(at.y - slot.pick.y, 3)),
            basis="taught",
            feeder=feeder,
        )
        setup.slots[slot.id] = cal
        self._store.save()
        return cal

    def forget_pick(self, slot_id: str) -> None:
        """Back to the slot's nominal pick location, forgetting its feeder's own offset."""
        slot = self.slot(slot_id)
        setup = self._store.setup
        cal = setup.slots.pop(slot.id, None)
        for feeder in (cal.feeder if cal else None, self._found.get(slot.id)):
            if feeder is not None:
                setup.pick_offsets.pop(feeder, None)
        setup.learned.pop(slot.id, None)
        self._store.save()

    # --- Fiducials -----------------------------------------------------------------------

    def _fiducial_vector(self, slot: Slot, offset: Point, width: float | None = None) -> Point:
        """From a slot's pick location to its feeder's fiducial, in machine coordinates.
        The offset is measured across from the sprocket holes, so the tape's pocket line
        is added to make it relative to the pocket: the tape's in the slot, or ``width``'s."""
        line = _pocket_line_for(width) if width is not None else self._pocket_line(slot)[0]
        return rotate(Point(x=offset.x, y=offset.y + line), slot.rotation)

    def _fiducial_size(self, bank: FeederBank) -> tuple[float, float]:
        if bank.fiducial_diameter is not None:
            return bank.fiducial_diameter * 0.6, bank.fiducial_diameter * 1.5
        return FIDUCIAL_DIAMETERS

    def start_measure_fiducial(self, slot_id: str) -> Operation:
        """With the top camera over a feeder's fiducial, find it, and record its offset
        from the slot's pick location. Teach that slot's pick location first."""
        slot = self.slot(slot_id)
        bank = self._banks[slot.bank]

        async def work() -> str:
            low, high = self._fiducial_size(bank)
            found = await self._machine.locate_circle(
                low, high, FIDUCIAL_SEARCH_MM, bank.fiducial_diameter, polarity=FIDUCIAL_POLARITY
            )
            if found is None:
                raise FeederError(
                    "no fiducial found near the camera's center; center it within "
                    f"{FIDUCIAL_SEARCH_MM:g} mm"
                )
            pick = self.pick(slot)
            seen = rotate(Point(x=found.x - pick.x, y=found.y - pick.y), -slot.rotation)
            line, _ = self._pocket_line(slot)
            offset = Point(x=round(seen.x, 3), y=round(seen.y - line, 3))
            setup = self._store.setup
            old, _ = self.fiducial_offset(bank)
            if old is not None:
                # A pick location is the fiducial, less this offset, plus the feeder's
                # own: those taught keep their pick locations (this feeder's comes to 0).
                for uuid, own in list(setup.pick_offsets.items()):
                    setup.pick_offsets[uuid] = _round_point(
                        Point(x=own.x + offset.x - old.x, y=own.y + offset.y - old.y)
                    )
            setup.fiducial_offset = offset
            self._store.save()
            taught = slot.id in self._store.setup.slots
            note = "" if taught else " The slot's pick location was not taught: check it."
            return (
                f"Feeder fiducial is {offset.x:+.2f} mm along the feed from the pick location "
                f"and {offset.y:+.2f} mm across from the sprocket holes.{note}"
            )

        return self._machine.start_task("feeder_fiducial", work)

    def start_calibrate(self, slot_ids: list[str] | None) -> Operation:
        """Find each slot's feeder fiducial and correct the slot's pick location. With no
        slots given, every slot with a feeder found on the bus."""
        targets = (
            [self.slot(s) for s in slot_ids]
            if slot_ids
            else [s for s in self._slots if s.id in self._found]
        )
        if not targets:
            raise FeederError("no slots to calibrate; scan the feeders first")
        for slot in targets:
            if self.fiducial_offset(self._banks[slot.bank])[0] is None:
                raise FeederError(
                    "the feeder fiducial's offset is not known yet: teach one slot's pick "
                    "location, then measure its fiducial"
                )

        async def work() -> str:
            done: list[str] = []
            kept: list[str] = []
            failed: list[str] = []
            for slot in targets:
                try:
                    await self.locate_feeder(slot)
                except FeederError:
                    if self.taught_for_feeder(slot):
                        self._errors.pop(slot.id, None)
                        kept.append(slot.label)
                    else:
                        failed.append(slot.label)
                    continue
                done.append(slot.label)
            message = f"Calibrated {len(done)} slot{'' if len(done) == 1 else 's'}."
            if kept:
                message += (
                    f" No fiducial at {', '.join(kept)}: kept the pick location taught for "
                    "its feeder."
                )
            if failed:
                message += (
                    f" No fiducial found at: {', '.join(failed)}. A version 2 Photon feeder "
                    "has none: teach its pick location over the pocket."
                )
            return message

        return self._machine.start_task("feeder_calibrate", work)

    async def locate_feeder(self, slot: Slot) -> float:
        """Find the fiducial of the feeder in a slot, near where its last fix (or else its
        rail) puts it, and set the slot's pick location from it: the fiducial, less the
        feeder's design offset. The fix is kept with that feeder. Returns how far the pick
        location moved, in mm. For use inside a machine task."""
        bank = self._banks[slot.bank]
        offset, _ = self.fiducial_offset(bank)
        if offset is None:
            raise FeederError(
                "the feeder fiducial's offset is not known yet: teach one slot's pick "
                "location, then measure its fiducial"
            )
        turned = self._fiducial_vector(slot, offset)
        before = self.pick(slot)
        guess = Point(x=before.x + turned.x, y=before.y + turned.y)
        await self._machine.move_camera_to(guess.x, guess.y)
        low, high = self._fiducial_size(bank)
        found = await self._machine.locate_circle(
            low, high, FIDUCIAL_SEARCH_MM, bank.fiducial_diameter, polarity=FIDUCIAL_POLARITY
        )
        if found is None:
            found = await self._search_fiducial(bank, guess)
        if found is None:
            self._errors[slot.id] = "feeder fiducial not found"
            raise FeederError(
                f"{slot.label}: its feeder's fiducial was not found near "
                f"({guess.x:.1f}, {guess.y:.1f}). Check that the feeder is seated, then "
                "calibrate its slot and resume. A version 2 Photon feeder (with a window over "
                "the tape) has no fiducial: teach its pick location over the pocket."
            )
        self._errors.pop(slot.id, None)
        pick = Point(x=found.x - turned.x, y=found.y - turned.y)
        feeder = self._found.get(slot.id)
        setup = self._store.setup
        old = setup.slots.get(slot.id)
        if (
            old is not None
            and old.basis == "taught"
            and feeder is not None
            and old.feeder in (None, feeder)
        ):
            # The pick location taught for this feeder: kept, as its own offset from the
            # fiducial just found.
            taught = Point(x=slot.pick.x + old.correction.x, y=slot.pick.y + old.correction.y)
            setup.pick_offsets[feeder] = _round_point(
                rotate(Point(x=taught.x - pick.x, y=taught.y - pick.y), -slot.rotation)
            )
        elif old is None or old.basis != "fiducial" or old.feeder != feeder:
            # What the bottom camera learned was from another starting point.
            setup.learned.pop(slot.id, None)
        setup.slots[slot.id] = SlotCalibration(
            correction=Point(x=round(pick.x - slot.pick.x, 3), y=round(pick.y - slot.pick.y, 3)),
            basis="fiducial",
            feeder=feeder,
        )
        self._store.save()
        after = self.pick(slot)
        return math.hypot(after.x - before.x, after.y - before.y)

    # --- Rails -------------------------------------------------------------------------

    def _apply_rails(self) -> None:
        """Place the slots where their rails really are: the profile's places, moved by
        each rail's calibration."""
        rails = self._store.setup.rails
        slots: list[Slot] = []
        for nominal in self._nominal:
            rail = rails.get(nominal.bank)
            if rail is None or not rail.fitted:
                slots.append(nominal)
                continue
            slots.append(
                nominal.model_copy(
                    update={
                        "pick": rail.apply(nominal.pick),
                        "rotation": round(nominal.rotation + rail.angle, 4),
                    }
                )
            )
        self._slots = slots
        self._by_id = {s.id: s for s in slots}

    def _rail_state(self, bank: FeederBank) -> RailState:
        mine = [s for s in self._nominal if s.bank == bank.id]
        return RailState(
            bank=bank.id,
            label=bank.label,
            first_slot=mine[0].id,
            last_slot=mine[-1].id,
            calibration=self._store.setup.rails.get(bank.id),
        )

    def _bank(self, bank_id: str) -> FeederBank:
        bank = self._banks.get(bank_id)
        if bank is None:
            raise InvalidTargetError(f"no feeder rail {bank_id!r}")
        return bank

    def _expected_fiducial(self, slot: Slot) -> Point:
        """Where the profile's rail puts a slot's feeder fiducial. The fiducial is on the
        feeder, at the same place on 8 mm and 12 mm feeders: only the tape's pockets move.
        The profile's pick locations are for 8 mm tape, so that is the width used, whatever
        the slot holds."""
        nominal = self._nominal[slot.number - 1]
        offset, _ = self.fiducial_offset(self._banks[nominal.bank])
        assert offset is not None
        turned = self._fiducial_vector(nominal, offset, PROFILE_TAPE_WIDTH)
        return Point(x=nominal.pick.x + turned.x, y=nominal.pick.y + turned.y)

    def _need_fiducial_offset(self, bank: FeederBank) -> None:
        if self.fiducial_offset(bank)[0] is None:
            raise FeederError(
                "the feeder fiducial's place on a feeder is not known: the machine profile "
                "does not give it. Teach one slot's pick location, then measure its fiducial"
            )

    def _min_span(self, bank: FeederBank) -> int:
        return max(2, round((bank.count - 1) * RAIL_MIN_SPAN))

    def start_calibrate_rails(self, bank_ids: list[str] | None = None) -> Operation:
        """Find where each rail really is: the fiducials of the two feeders farthest apart
        on it, and the profile's rail fitted to them. Every slot on the rail moves with
        it, and the rail's slot corrections and what was learned of its picks are
        cleared, since they were measured from the old places."""
        return self._machine.start_task("rail_calibrate", self.calibrate_rails_work(bank_ids))

    def calibrate_rails_work(
        self, bank_ids: list[str] | None = None
    ) -> Callable[[], Awaitable[str]]:
        """Calibrating the rails (see ``start_calibrate_rails``): checked now, run when
        awaited."""
        banks = [self._bank(b) for b in bank_ids] if bank_ids else list(self._profile.feeder_banks)
        if not banks:
            raise FeederError("this machine has no feeder rails")
        if not self._scanned and self._bus is not None:
            raise FeederError("scan the feeders first, so the core knows where they are")
        plans: list[tuple[FeederBank, list[Slot]]] = []
        for bank in banks:
            self._need_fiducial_offset(bank)
            mine = [s for s in self._nominal if s.bank == bank.id]
            fitted = [s for s in mine if s.id in self._found]
            if len(fitted) < 2 or fitted[-1].number - fitted[0].number < self._min_span(bank):
                raise FeederError(
                    f"the {bank.label.lower()} needs feeders in two slots far apart to find "
                    f"where it is: put feeders in {mine[0].label.lower()} and "
                    f"{mine[-1].label.lower()} (the ends), scan, and try again"
                )
            plans.append((bank, [fitted[0], fitted[-1]]))

        async def work() -> str:
            notes: list[str] = []
            missing: list[str] = []
            untouched: list[str] = []
            near: float | None = None
            for bank, ends in plans:
                points: dict[str, RailPoint] = {}
                for slot in ends:
                    expected = self._expected_fiducial(slot)
                    rail = self._store.setup.rails.get(bank.id)
                    guess = rail.apply(expected) if rail is not None else expected
                    found = await self._search_fiducial(bank, guess)
                    if found is None:
                        missing.append(slot.label.lower())
                        self._errors[slot.id] = "feeder fiducial not found near its rail place"
                        continue
                    self._errors.pop(slot.id, None)
                    z, why = await self._touch_nose(slot, found, near)
                    if z is None:
                        untouched.append(f"{why} the fiducial at {slot.label.lower()}")
                    else:
                        near = z
                    points[slot.id] = RailPoint(expected=expected, found=found, basis="found", z=z)
                notes.append(self._fit(bank, points))
            self._store.save()
            message = " ".join(notes)
            if missing:
                message += (
                    f" No feeder fiducial was found at {', '.join(missing)}: jog the camera "
                    "onto it and use Fiducial is here."
                )
            if untouched:
                message += (
                    f" The rail's height is not known where {'; '.join(untouched)}. If it "
                    "did not seal, check the feeder's nose is clean and the nozzle's tip is "
                    "clear, and calibrate again."
                )
            return message

        return work

    def start_rail_fiducial_here(self, slot_id: str) -> Operation:
        """The operator has centered the top camera on a slot's feeder fiducial (when the
        search did not find it): find it there and fit its rail again with it."""
        slot = self.slot(slot_id)
        bank = self._banks[slot.bank]
        self._need_fiducial_offset(bank)

        async def work() -> str:
            low, high = self._fiducial_size(bank)
            found = await self._machine.locate_circle(
                low, high, FIDUCIAL_SEARCH_MM, bank.fiducial_diameter, polarity=FIDUCIAL_POLARITY
            )
            if found is None:
                raise FeederError(
                    "no feeder fiducial near the camera's center: center the camera on the "
                    f"small round dot on the feeder's nose, within {FIDUCIAL_SEARCH_MM:g} mm"
                )
            self._errors.pop(slot.id, None)
            rail = self._store.setup.rails.get(bank.id)
            points = dict(rail.points) if rail else {}
            known = [p.z for r in self._store.setup.rails.values() for p in r.points.values()]
            near = next((z for z in known if z is not None), None)
            z, _ = await self._touch_nose(slot, found, near)
            points[slot.id] = RailPoint(
                expected=self._expected_fiducial(slot), found=found, basis="taught", z=z
            )
            message = self._fit(bank, points)
            self._store.save()
            return message

        return self._machine.start_task("rail_fiducial", work)

    def forget_rail(self, bank_id: str) -> None:
        """Go back to the profile's place for a rail."""
        bank = self._bank(bank_id)
        if self._store.setup.rails.pop(bank.id, None) is not None:
            self._clear_bank(bank)
            self._store.save()
            self._apply_rails()
            self._invalidate()

    def _fit(self, bank: FeederBank, points: dict[str, RailPoint]) -> str:
        """Fit a rail to the points found on it, keep it, and move its slots. Returns
        what happened, for the operator."""
        numbers = sorted(int(s) for s in points)
        if len(numbers) < 2 or numbers[-1] - numbers[0] < self._min_span(bank):
            self._store.setup.rails[bank.id] = RailCalibration(points=points)
            return (
                f"{bank.label}: {len(points)} feeder fiducial{'' if len(points) == 1 else 's'} "
                "found, not enough far apart to place the rail yet."
            )
        rail = fit_rail(points)
        worst = residual(rail)
        if worst > RAIL_RESIDUAL_MM:
            raise FeederError(
                f"the {bank.label.lower()}'s feeder fiducials do not lie on one straight rail "
                f"(one is {worst:.1f} mm off): check that each feeder is seated, and that the "
                "camera was on the right fiducial"
            )
        self._store.setup.rails[bank.id] = rail
        self._clear_bank(bank)
        self._apply_rails()
        self._invalidate()
        moved = math.hypot(rail.shift.x, rail.shift.y)
        stretch = (rail.scale - 1) * 100
        return (
            f"{bank.label} placed: {moved:.2f} mm from the profile's place, turned "
            f"{rail.angle:+.2f} degrees, slots {abs(stretch):.2f}% "
            f"{'farther apart' if stretch >= 0 else 'closer'}.{self._level_note(rail)} Its "
            "slots' corrections were cleared: calibrate them again."
        )

    def _level_note(self, rail: RailCalibration) -> str:
        """The rail's height where its feeders' noses were touched, for the operator."""
        labels = {s.id: s.label.lower() for s in self._slots}
        touched = sorted(
            ((int(k), k, p.z) for k, p in rail.points.items() if p.z is not None and k.isdigit())
        )
        if not touched:
            return ""
        heights = ", ".join(f"Z {z:.2f} at {labels.get(k, k)}" for _, k, z in touched)
        slope = rail.slope()
        if slope is None:
            return f" Feeder nose touched at {heights}."
        return (
            f" Feeder noses at {heights}: {abs(slope) * 100:.2f} mm per 100 mm "
            f"{'higher' if slope > 0 else 'lower'} toward {labels.get(touched[-1][1])}."
        )

    async def _touch_nose(
        self, slot: Slot, at: Point, near: float | None
    ) -> tuple[float | None, str]:
        """Sniff down onto a feeder's fiducial, at ``at``, with the first nozzle that reaches
        it (a height holds for every nozzle), for the height of the feeder's nose: from
        safe Z to the bottom of the nozzle's travel, or, with a nose already found at
        ``near``, within ``NOSE_SEARCH_MM`` of it. Returns the height, or None and why."""
        profile = self._machine.profile
        reach = profile.nozzle_reach
        nozzle = next(
            (
                n
                for n in profile.nozzles
                if (r := reach.get(n.id)) is not None
                and r.x_min <= at.x <= r.x_max
                and r.y_min <= at.y <= r.y_max
            ),
            None,
        )
        if nozzle is None:
            return None, "no nozzle reaches"
        axis = profile.axis(nozzle.z_axis)
        lowest = (axis.min if nozzle.z_sign == 1 else -axis.max) - nozzle.z_offset
        if near is None:
            start, floor = profile.safe_z, lowest
        else:
            start = min(profile.safe_z, near + NOSE_SEARCH_MM)
            floor = max(lowest, near - NOSE_SEARCH_MM)
        what = f"the nose of the feeder in {slot.label.lower()}"
        try:
            z = await sniff(
                self._machine, nozzle, at, floor, above=start - floor, below=0.0, what=what
            )
        except SniffError as e:
            log.warning("%s: not touched: %s", slot.label, e)
            return None, f"{nozzle.label.lower()} could not touch ({e})"
        return z, "" if z is not None else f"{nozzle.label.lower()} did not seal on"

    def _clear_bank(self, bank: FeederBank) -> None:
        for slot in self._nominal:
            if slot.bank == bank.id:
                self._store.setup.slots.pop(slot.id, None)
                self._store.setup.learned.pop(slot.id, None)
                self._pockets.pop(slot.id, None)

    async def _search_fiducial(self, bank: FeederBank, guess: Point) -> Point | None:
        """Look for a feeder fiducial around where it is expected, frame by frame, nearest
        first, skipping places the camera cannot reach. A fiducial more than half a slot
        along the rail from where it was expected is not taken: it may be the next
        feeder's."""
        length = math.hypot(bank.pitch.x, bank.pitch.y)
        ux, uy = (bank.pitch.x / length, bank.pitch.y / length) if length else (1.0, 0.0)
        acrosses = (0.0, *RAIL_SEARCH_ACROSS_MM, *(-a for a in RAIL_SEARCH_ACROSS_MM))
        steps = [
            (along, across)
            for along in (0.0, -RAIL_SEARCH_ALONG_MM, RAIL_SEARCH_ALONG_MM)
            for across in acrosses
        ]
        steps.sort(key=lambda s: math.hypot(*s))
        low, high = self._fiducial_size(bank)
        for along, across in steps:
            x = guess.x + ux * along - uy * across
            y = guess.y + uy * along + ux * across
            try:
                await self._machine.move_camera_to(x, y)
            except InvalidTargetError:
                continue  # beyond where the camera can go
            found = await self._machine.locate_circle(
                low, high, RAIL_SEARCH_RADIUS_MM, bank.fiducial_diameter, polarity=FIDUCIAL_POLARITY
            )
            if found is None:
                continue
            off_along = (found.x - guess.x) * ux + (found.y - guess.y) * uy
            if abs(off_along) <= length * 0.45:
                return found
        return None

    # --- Learning from the bottom camera ------------------------------------------------

    def learned(self, source_id: str) -> PickLearning | None:
        """What the bottom camera has learned of a slot's or a strip's or tray's picks. For a
        slot, only while the same feeder is in it."""
        learning = self._store.setup.learned.get(source_id)
        if learning is None or self.is_fixed(source_id):
            return learning
        return learning if learning.feeder == self._found.get(source_id) else None

    def learned_offset(self, source_id: str) -> Point:
        learning = self.learned(source_id)
        return learning.offset if learning is not None else Point(x=0, y=0)

    def learn_pick(
        self, source_id: str, base: Point, part_at: Point, miss: float, how: PickMethod
    ) -> PickLearning | None:
        """The bottom camera saw a part picked from ``source_id`` that lay at ``part_at``
        when it was picked, ``miss`` mm from the nozzle's axis; the setup put it at
        ``base``. Returns what is learned now, or None when the pick was too far off center
        to learn from."""
        if miss > LEARN_MAX_MISS_MM:
            return None
        setup = self._store.setup
        learning = self.learned(source_id)
        if learning is None:
            feeder = None if self.is_fixed(source_id) else self._found.get(source_id)
            learning = PickLearning(feeder=feeder, offset=Point(x=0, y=0), samples=0)
        seen = Point(x=part_at.x - base.x, y=part_at.y - base.y)
        n = learning.samples
        gain = 1 / (n + 1) if n < LEARN_FIRST else LEARN_GAIN
        x = learning.offset.x + gain * (seen.x - learning.offset.x)
        y = learning.offset.y + gain * (seen.y - learning.offset.y)
        size = math.hypot(x, y)
        if size > LEARN_MAX_OFFSET_MM:
            x, y = x * LEARN_MAX_OFFSET_MM / size, y * LEARN_MAX_OFFSET_MM / size
        stats = learning.misses.get(how, PickMisses())
        count = stats.count + 1
        mean = stats.mean + (miss - stats.mean) / min(count, MISS_WINDOW)
        misses = dict(learning.misses)
        misses[how] = PickMisses(count=count, mean=round(mean, 4), last=round(miss, 4))
        learning = learning.model_copy(
            update={
                "offset": Point(x=round(x, 4), y=round(y, 4)),
                "samples": n + 1,
                "misses": misses,
            }
        )
        setup.learned[source_id] = learning
        self._store.save()
        return learning

    def forget_learned(self, source_id: str) -> None:
        if not self.is_fixed(source_id):
            self.slot(source_id)
        self._store.setup.learned.pop(source_id, None)
        self._store.save()

    # --- Part tops, found by sniffing -------------------------------------------------

    def _source_part_id(self, source_id: str) -> str | None:
        if self.is_fixed(source_id):
            return self.fixed(source_id).part_id
        part = self.part(self.slot(source_id))
        return part.id if part is not None else None

    def part_top(self, source_id: str) -> float | None:
        """The top of the parts in a slot or strip or tray, as sniffed: only for the part
        it holds now and, for a slot, the feeder in it now."""
        top = self._store.setup.part_tops.get(source_id)
        if top is None or top.part_id != self._source_part_id(source_id):
            return None
        if not self.is_fixed(source_id) and top.feeder != self._found.get(source_id):
            return None
        nozzle = next((n for n in self._machine.profile.nozzles if n.id == top.nozzle), None)
        if nozzle is None or nozzle.tip != top.tip:
            return None
        if abs(nozzle.z_offset - top.z_offset) > Z_OFFSET_SAME_MM:
            return None
        return top.z

    def set_part_top(self, source_id: str, z: float, nozzle: Nozzle) -> None:
        feeder = None if self.is_fixed(source_id) else self._found.get(source_id)
        self._store.setup.part_tops[source_id] = PartTop(
            z=round(z, 3),
            part_id=self._source_part_id(source_id),
            feeder=feeder,
            nozzle=nozzle.id,
            tip=nozzle.tip,
            z_offset=round(nozzle.z_offset, 4),
        )
        self._store.save()

    def forget_part_top(self, source_id: str) -> None:
        if self._store.setup.part_tops.pop(source_id, None) is not None:
            self._store.save()

    # --- Fixed feeders: strips and trays on the bed -----------------------------------

    def is_fixed(self, source_id: str) -> bool:
        return source_id in self._store.setup.fixed

    def fixed(self, fixed_id: str) -> FixedFeeder:
        f = self._store.setup.fixed.get(fixed_id)
        if f is None:
            raise InvalidTargetError(f"no strip or tray {fixed_id!r}")
        return f

    def fixed_label(self, fixed_id: str) -> str:
        f = self.fixed(fixed_id)
        return f"{fixed_id} ({f.label})" if f.label else fixed_id

    def add_fixed(self, feeder: FixedFeeder) -> str:
        taken = self._store.setup.fixed
        n = 1
        while f"T{n}" in taken:
            n += 1
        fixed_id = f"T{n}"
        self.put_fixed(fixed_id, feeder)
        return fixed_id

    def put_fixed(self, fixed_id: str, feeder: FixedFeeder) -> None:
        if fixed_id not in self._store.setup.fixed and not _is_fixed_id(fixed_id):
            raise InvalidTargetError(f"a strip or tray's ID is T and a number, not {fixed_id!r}")
        old = self._store.setup.fixed.get(fixed_id)
        if old is None or _geometry(old) != _geometry(feeder):
            self._store.setup.learned.pop(fixed_id, None)
        if old is None or (_geometry(old), old.pick_height) != (
            _geometry(feeder),
            feeder.pick_height,
        ):
            self._store.setup.part_tops.pop(fixed_id, None)
        self._store.setup.fixed[fixed_id] = feeder
        self._store.save()
        self._sim_fixed_taken[fixed_id] = set(range(feeder.picked))
        self._forget_retries(fixed_id)
        self._pockets.pop(fixed_id, None)
        self._invalidate()

    def remove_fixed(self, fixed_id: str) -> None:
        self.fixed(fixed_id)
        del self._store.setup.fixed[fixed_id]
        self._store.setup.learned.pop(fixed_id, None)
        self._store.setup.part_tops.pop(fixed_id, None)
        self._store.save()
        self._invalidate()

    def refill(self, fixed_id: str, picked: int = 0) -> FixedFeeder:
        """The operator refilled a strip or tray. ``picked``: parts already gone from the
        start of the new one (0 for a full one)."""
        f = self.fixed(fixed_id)
        if picked > f.capacity:
            raise InvalidTargetError(f"{fixed_id} holds only {f.capacity} parts")
        f = f.model_copy(update={"picked": picked})
        self._store.setup.fixed[fixed_id] = f
        self._store.save()
        self._sim_fixed_taken[fixed_id] = set(range(picked))
        self._forget_retries(fixed_id)
        self._pockets.pop(fixed_id, None)
        self._invalidate()
        return f

    def teach_fixed(
        self, fixed_id: str, which: Literal["first", "row_end", "last"], at: Point
    ) -> FixedFeeder:
        """Teach where a part is, by the camera centered over it: the first part, the
        last part of the first row (giving the step along a row), or the last part of
        the last row (giving the step from row to row). On a strip whose tape's pitch the
        library gives, the last part also gives how many parts it holds: one more than
        the pockets from the first part to the last."""
        f = self.fixed(fixed_id)
        update: dict[str, Point | int]
        if which == "first":
            update = {"first": Point(x=round(at.x, 3), y=round(at.y, 3))}
        elif which == "row_end":
            tape = self.tape_of(self.fixed_part(f)) if f.kind == "strip" else None
            if tape is not None and tape.pitch is not None and f.rows == 1:
                n = self._pockets_between(fixed_id, f.first, at, tape.pitch)
                update = {"columns": n + 1}
            elif f.columns < 2:
                raise InvalidTargetError(f"{fixed_id} has one part per row: nothing to step")
            else:
                n = f.columns - 1
                update = {}
            update["step"] = Point(
                x=round((at.x - f.first.x) / n, 4), y=round((at.y - f.first.y) / n, 4)
            )
        else:
            if f.rows < 2:
                raise InvalidTargetError(f"{fixed_id} has one row: teach the end of the row")
            n, k = f.rows - 1, f.columns - 1
            update = {
                "row_step": Point(
                    x=round((at.x - f.first.x - k * f.step.x) / n, 4),
                    y=round((at.y - f.first.y - k * f.step.y) / n, 4),
                )
            }
        f = f.model_copy(update=update)
        self._store.setup.fixed[fixed_id] = f
        self._store.setup.learned.pop(fixed_id, None)
        self._store.save()
        self._invalidate()
        return f

    def _pockets_between(self, fixed_id: str, first: Point, last: Point, pitch: float) -> int:
        """How many pockets of ``pitch`` lie from a strip's first part to its last."""
        distance = math.hypot(last.x - first.x, last.y - first.y)
        pockets = distance / pitch
        n = round(pockets)
        if n < 1:
            raise InvalidTargetError(
                f"the camera is {distance:.2f} mm from {fixed_id}'s first part, less than one "
                f"pocket ({pitch:g} mm): center it on the strip's last part"
            )
        if abs(pockets - n) > POCKET_FIT:
            raise InvalidTargetError(
                f"{fixed_id}'s last part is {distance:.2f} mm from its first, {pockets:.2f} "
                f"pockets of {pitch:g} mm: not a whole number. Check the camera is centered on "
                "the last part, the first part was taught, and the tape's pitch in the library"
            )
        return n

    def fixed_part(self, f: FixedFeeder) -> Part | None:
        return self._part(FeederAssignment(part_id=f.part_id))

    def fixed_angle(self, f: FixedFeeder) -> float | None:
        """The machine angle of the parts' 0 degree direction."""
        if f.kind == "tray":
            return f.part_angle
        tape = self.tape_of(self.fixed_part(f))
        if tape is None:
            return None
        return _strip_direction(f) + (tape.rotation or 0.0)

    def fixed_pick_height(self, f: FixedFeeder, label: str) -> float:
        """The setup's height for the top of the parts in a strip or tray. A tray with
        none set: the board height plus the part's height. A strip with none set has no
        such height: its tape sits in a holder, lifted off the bed by however much the
        holder lifts it, so its parts' top is found by touch (``strip_search_floor``)."""
        if f.pick_height is not None:
            return f.pick_height
        if f.kind == "strip":
            raise FeederError(
                f"{label} has no pick height: set one (the nozzle height at the top of a part, "
                "in the Feeders workspace), or turn on sniff_heights in the config to find it "
                "by touch"
            )
        board = self._profile.board_height
        part = self.fixed_part(f)
        if board is None or part is None or part.height is None:
            raise FeederError(
                f"{label} has no pick height: set one (the nozzle height at the top of a part)"
            )
        return board + part.height

    def strip_search_floor(self, f: FixedFeeder, label: str) -> float:
        """How low a search for the top of a strip's parts may go: the top they would
        have lying at the board's height. A holder only lifts the tape higher."""
        board = self._profile.board_height
        if board is None:
            raise FeederError(
                f"{label} has no pick height, and the machine profile gives no board height "
                "to search for its parts' top above: set its pick height (the nozzle height "
                "at the top of a part, in the Feeders workspace)"
            )
        part = self.fixed_part(f)
        return board + (part.height if part is not None and part.height is not None else 0.0)

    def next_fixed(self, fixed_id: str) -> tuple[int, Point]:
        """The next part to take from a strip or tray, and where it lies: a pocket given
        back for one more try (``return_fixed``) first."""
        f = self.fixed(fixed_id)
        if not f.enabled:
            raise FeederError(f"{self.fixed_label(fixed_id)} is turned off")
        retry = self._retry.get(fixed_id)
        if retry:
            return retry[0], f.position(retry[0])
        if f.remaining == 0:
            raise FeederEmptyError(
                f"{self.fixed_label(fixed_id)} is empty after {f.capacity} parts: refill it "
                "and mark it refilled, then carry on"
            )
        return f.picked, f.position(f.picked)

    def took_fixed(self, fixed_id: str, index: int | None = None) -> None:
        """A pick was tried at the next part (``index``, as ``next_fixed`` gave it): whether
        or not it came up, move past it."""
        f = self.fixed(fixed_id)
        retry = self._retry.get(fixed_id, [])
        if index is not None and index in retry:
            retry.remove(index)  # counted when first tried
        else:
            self._store.setup.fixed[fixed_id] = f.model_copy(update={"picked": f.picked + 1})
            self._store.save()
        self._pockets.pop(fixed_id, None)
        self._invalidate()

    def return_fixed(self, fixed_id: str, index: int) -> bool:
        """A pick from a strip or tray's pocket came up empty, and the part may still lie
        in it (a tip that stopped short of it): try that pocket once more before the next.
        False if it has had its one more try."""
        retried = self._retried.setdefault(fixed_id, set())
        if fixed_id not in self._store.setup.fixed or index in retried:
            return False
        retried.add(index)
        self._retry.setdefault(fixed_id, []).append(index)
        self._retry[fixed_id].sort()
        self._pockets.pop(fixed_id, None)
        self._invalidate()
        return True

    def _forget_retries(self, fixed_id: str) -> None:
        self._retry.pop(fixed_id, None)
        self._retried.pop(fixed_id, None)

    async def locate_strip_pocket(self, fixed_id: str) -> PocketCheck:
        """Find a strip's next pocket from its sprocket holes. For use inside a machine
        task."""
        f = self.fixed(fixed_id)
        index, at = self.next_fixed(fixed_id)
        tape = self.tape_of(self.fixed_part(f))
        width = tape.width if tape and tape.width else 8.0
        pitch = math.hypot(f.step.x, f.step.y) or DEFAULT_PITCH
        line = _pocket_line_for(width)
        direction = _strip_direction(f)
        # Look at the holes: on wide tape they are out of view from the pocket.
        check = await self._find_pocket(
            self.fixed_label(fixed_id),
            at,
            direction,
            line,
            pitch,
            look_across=line,
            body=self._paper_body(self.fixed_part(f)),
            look_again=_toward_middle(f, index, pitch),
            by_edges=True,
            outline=self._outline(self.fixed_part(f)),
        )
        check = self._with_outline(check, self.fixed_part(f), direction)
        self._pockets[fixed_id] = check
        return check

    async def check_strip_holes(self, fixed_id: str) -> str:
        """Check a strip was taught the way its tape feeds: its sprocket holes beside its
        last part, on the side its first and last parts say. If none are there but there
        are on the other side, it was taught the wrong way round (that side is only looked
        at to say so: a neighboring strip's holes may lie there). For use inside a machine
        task; the camera ends over its last part."""
        f = self.fixed(fixed_id)
        if f.kind != "strip":
            raise InvalidTargetError(f"{fixed_id} is a tray: trays have no sprocket holes")
        label = self.fixed_label(fixed_id)
        last = f.position(f.capacity - 1)
        tape = self.tape_of(self.fixed_part(f))
        width = tape.width if tape and tape.width else 8.0
        pitch = math.hypot(f.step.x, f.step.y) or DEFAULT_PITCH
        line = _pocket_line_for(width)
        direction = _strip_direction(f)
        again = _toward_middle(f, f.capacity - 1, pitch)
        try:
            check = await self._find_pocket(
                label, last, direction, line, pitch, look_across=line, look_again=again
            )
            message = (
                f"{label}: sprocket holes found beside its last part, on the side its first "
                f"and last parts say ({check.holes} holes): taught the way its tape feeds."
            )
        except NoSprocketHolesError:
            try:
                await self._find_pocket(
                    label,
                    last,
                    direction + 180.0,
                    line,
                    pitch,
                    look_across=line,
                    look_again=-again,
                )
            except NoSprocketHolesError:
                await self._machine.move_camera_to(last.x, last.y)
                return (
                    f"{label}: no sprocket holes seen beside its last part on either side: "
                    "check by eye that its first part is at the end its tape feeds from."
                )
            await self._machine.move_camera_to(last.x, last.y)
            raise FeederError(
                f"{label}: its sprocket holes are on the other side from the one its first "
                "and last parts say: it was taught the wrong way round. Teach its first part "
                "at the other end (the end its tape feeds from: the part a feeder would bring "
                "to the pick first), then its last part again."
            ) from None
        await self._machine.move_camera_to(last.x, last.y)
        return message

    def start_check_strip_holes(self, fixed_id: str) -> Operation:
        f = self.fixed(fixed_id)
        if f.kind != "strip":
            raise InvalidTargetError(f"{fixed_id} is a tray: trays have no sprocket holes")
        return self._machine.start_task("feeder_pocket", lambda: self.check_strip_holes(fixed_id))

    def start_locate_strip_pocket(self, fixed_id: str) -> Operation:
        f = self.fixed(fixed_id)
        if f.kind != "strip":
            raise InvalidTargetError(f"{fixed_id} is a tray: trays have no sprocket holes")
        self.next_fixed(fixed_id)
        label = self.fixed_label(fixed_id)

        async def work() -> str:
            check = await self.locate_strip_pocket(fixed_id)
            await self._machine.move_camera_to(check.at.x, check.at.y)
            return (
                f"{label}: the next pocket is {check.along:+.2f} mm along the tape and "
                f"{check.across:+.2f} mm across from where it should be "
                f"(from {check.holes} sprocket holes)."
            )

        return self._machine.start_task("feeder_pocket", work)

    # --- Pockets -------------------------------------------------------------------------

    def _pocket_line(self, slot: Slot) -> tuple[float, float]:
        """The tape's pocket line (F) and pitch for the part in a slot."""
        uuid = self._found.get(slot.id)
        tape = self.tape_of(self._part(self._store.setup.feeders.get(uuid) if uuid else None))
        width = tape.width if tape is not None and tape.width else 8.0
        return _pocket_line_for(width), self.feed_distance(slot)

    def _paper_body(self, part: Part | None) -> PartSize | None:
        """The part's body and outline (mm), if it comes in paper tape and its footprint
        gives a body: then the top camera can tell whether a pocket holds it."""
        tape = self.tape_of(part)
        if tape is None or tape.kind != "paper":
            return None
        return self._outline(part)

    def _outline(self, part: Part | None) -> PartSize | None:
        """The part's body and its outline, leads and all (mm), if its footprint gives a
        body."""
        library = self._library()
        if part is None or library is None:
            return None
        footprint = library.find_footprint(part.footprint_id)
        if footprint is None or footprint.body is None:
            return None
        body = (footprint.body.x, footprint.body.y)
        x, y = body[0] / 2, body[1] / 2
        for pad in footprint.pads:
            w, h = pad.width / 2, pad.height / 2
            if round(pad.rotation / 90) % 2 == 1 and abs(pad.rotation % 90) < 1:
                w, h = h, w
            elif abs(pad.rotation % 90) >= 1:
                w = h = math.hypot(w, h)
            x, y = max(x, abs(pad.x) + w), max(y, abs(pad.y) + h)
        tape = self.tape_of(part)
        return PartSize(body=body, outline=(2 * x, 2 * y), in_tape=tape.rotation if tape else None)

    def _with_outline(self, check: PocketCheck, part: Part | None, direction: float) -> PocketCheck:
        """The check, with the part's outline and angle for drawing it, where known."""
        size = self._outline(part)
        tape = self.tape_of(part)
        if size is None or tape is None or tape.rotation is None:
            return check
        angle = (direction + tape.rotation) % 360
        outline = Size(x=round(size.outline[0], 3), y=round(size.outline[1], 3))
        return check.model_copy(update={"outline": outline, "angle": round(angle, 3)})

    async def locate_pocket(self, slot: Slot) -> PocketCheck:
        """Look at a slot's pick location and find the pick pocket from the sprocket
        holes. For use inside a machine task."""
        line, pitch = self._pocket_line(slot)
        uuid = self._found.get(slot.id)
        part = self._part(self._store.setup.feeders.get(uuid) if uuid else None)
        body = self._paper_body(part)
        try:
            check = await self._find_pocket(
                slot.label,
                self.pick(slot),
                slot.rotation,
                line,
                pitch,
                body=body,
                by_edges=True,
                outline=self._outline(part),
            )
            check = self._with_outline(check, part, slot.rotation)
        except FeederError:
            self._pockets.pop(slot.id, None)
            raise
        self._pockets[slot.id] = check
        return check

    async def _find_pocket(
        self,
        label: str,
        pick: Point,
        rotation: float,
        line: float,
        pitch: float,
        look_across: float = 0.0,
        body: PartSize | None = None,
        look_again: float = 0.0,
        by_edges: bool = False,
        outline: PartSize | None = None,
    ) -> PocketCheck:
        """``look_across``: center the camera this far across the tape from the pick
        location, toward the holes. ``body``: the part's, in paper tape: then whether the
        pocket holds it, and parts lying loose on the tape, are looked at too, and of two
        pockets about as near, the one holding a part is taken. ``look_again``: if fewer
        than two holes are seen, look again this far along the tape (mm, signed): at a
        strip's end, its last hole may lie past the camera's view of the pocket.
        ``by_edges``: if no sprocket holes are seen (a version 2 Photon feeder's window
        covers them), find the pockets by their edges instead, as long as ``outline`` (the
        part's, in any tape) says; the check then says ``holes=0``."""
        fix, seen = await self._look_for_holes(pick, rotation, line, pitch, 0.0, look_across)
        if (fix is None or fix.holes < MIN_HOLES) and look_again:
            again, seen_again = await self._look_for_holes(
                pick, rotation, line, pitch, look_again, look_across
            )
            if again is not None and (fix is None or again.holes > fix.holes):
                fix, seen = again, seen_again
        if fix is None:
            edges = (
                await self._pocket_by_edges(pick, rotation, pitch, outline) if by_edges else None
            )
            if edges is None:
                raise NoSprocketHolesError(
                    f"{label}: no sprocket holes found near the pick location"
                    + (", and no pocket found by its edges either" if by_edges else "")
                )
            along, part = edges, None
            if body is not None:
                # Whether the pocket holds a part, and of two about as near, which; not
                # parts lying loose: without the holes, the feeder's window is not told
                # from a part's edge.
                along, part, _ = await self._look_at_tape(
                    pick, rotation, along, 0.0, line, pitch, body, []
                )
            shift = rotate(Point(x=along, y=0.0), rotation)
            return PocketCheck(
                at=Point(x=round(pick.x + shift.x, 3), y=round(pick.y + shift.y, 3)),
                along=round(along, 3),
                across=0.0,
                holes=0,
                part=part,
            )
        along, part, loose = fix.along, None, []
        if body is not None:
            along, part, loose = await self._look_at_tape(
                pick, rotation, fix.along, fix.across, line, pitch, body, seen
            )
        shift = rotate(Point(x=along, y=fix.across), rotation)
        return PocketCheck(
            at=Point(x=round(pick.x + shift.x, 3), y=round(pick.y + shift.y, 3)),
            along=round(along, 3),
            across=round(fix.across, 3),
            holes=fix.holes,
            part=part,
            loose=loose,
        )

    async def _look_for_holes(
        self,
        pick: Point,
        rotation: float,
        line: float,
        pitch: float,
        look_along: float,
        look_across: float,
    ) -> tuple[PocketFix | None, list[Point]]:
        """The pocket the sprocket holes in one view say, and the holes seen (machine
        coordinates), with the camera this far along and across the tape from the pick
        location."""
        look = rotate(Point(x=look_along, y=look_across), rotation)
        await self._machine.move_camera_to(pick.x + look.x, pick.y + look.y)
        low, high = SPROCKET_DIAMETER * 0.7, SPROCKET_DIAMETER * 1.3
        seen = await self._machine.locate_circles(low, high, faint=True)

        def fix_from(marks: list[Point]) -> PocketFix | None:
            holes = [
                (q.x, q.y)
                for q in (rotate(Point(x=p.x - pick.x, y=p.y - pick.y), -rotation) for p in marks)
            ]
            return pocket_from_holes(holes, line, pitch)

        fix = fix_from(seen)
        if fix is None or fix.holes < MIN_HOLES:
            # Holes too faint to stand out (black tape over a black holder): their shape,
            # looked for only near the hole line.
            matched = await self._holes_by_shape(pick, rotation, line)
            by_shape = fix_from(matched)
            if (
                by_shape is not None
                and by_shape.holes >= MIN_HOLES
                and (fix is None or by_shape.holes > fix.holes)
            ):
                fix, seen = by_shape, matched
        if fix is None or fix.holes < MIN_HOLES:
            # Black tape, or a strip's holder over the holes: look for their rims instead.
            rims = await self._machine.locate_rims(SPROCKET_DIAMETER, SPROCKET_PITCH * 0.6)
            by_rims = fix_from(rims)
            # A rim alone may be anything round near the hole line (on a real strip, a
            # letter on the part beside it): rims count only as two or more holes.
            if (
                by_rims is not None
                and by_rims.holes >= MIN_HOLES
                and (fix is None or by_rims.holes > fix.holes)
            ):
                fix, seen = by_rims, rims
        if fix is None or fix.holes < MIN_HOLES:
            # Holes half covered by a strip holder's rail: their rhythm along the line.
            along = await self._holes_by_rhythm(pick, rotation, line)
            by_rhythm = pocket_from_holes([(s, line) for s in along], line, pitch)
            # The weakest evidence: it may only nudge the pocket (a holder's rail gave a
            # rhythm 1 mm off; real strips needed under 0.1 mm).
            if (
                by_rhythm is not None
                and abs(by_rhythm.along) <= RHYTHM_MAX_SHIFT_MM
                and (fix is None or by_rhythm.holes > fix.holes)
            ):
                fix = by_rhythm
                seen = [
                    Point(x=pick.x + q.x, y=pick.y + q.y)
                    for q in (rotate(Point(x=s, y=line), rotation) for s in along)
                ]
        return fix, seen

    async def _holes_by_shape(self, pick: Point, rotation: float, line: float) -> list[Point]:
        """Sprocket holes found by their shape near the hole line (``match_holes``): their
        machine positions."""
        machine = self._machine
        camera = machine.top_camera()
        frame = await machine.frame(camera.id, settle=False)
        image = frame.image
        h, w = image.shape[:2]
        mm = camera.field_of_view.x / w
        here = machine.camera_position()

        def pixel(s: float) -> tuple[float, float]:
            q = rotate(Point(x=s, y=line), rotation)
            right, down = machine.profile.machine_to_image(
                pick.x + q.x - here.x, pick.y + q.y - here.y
            )
            return w / 2 + right / mm, h / 2 + down / mm

        (x0, y0), (x1, y1) = pixel(0.0), pixel(1.0)
        holes = await machine.recorder.vision(
            "match_holes",
            image,
            (x0, y0),
            math.degrees(math.atan2(y1 - y0, x1 - x0)),
            SPROCKET_DIAMETER / mm,
            MATCH_SEARCH_MM / mm,
            SPROCKET_PITCH * 0.6 / mm,
            camera=camera.id,
            position=dict(machine.driver.position),
            mm_per_px=mm,
        )
        out: list[Point] = []
        for hole in holes:
            dx, dy = machine.profile.image_to_machine((hole.x - w / 2) * mm, (hole.y - h / 2) * mm)
            out.append(Point(x=here.x + dx, y=here.y + dy))
        return out

    async def _holes_by_rhythm(self, pick: Point, rotation: float, line: float) -> list[float]:
        """Sprocket holes found by their rhythm along the hole line (``find_hole_rhythm``):
        how far each is along the tape from the pick location, in mm. Not across: the
        holes may be half covered."""
        machine = self._machine
        camera = machine.top_camera()
        frame = await machine.frame(camera.id, settle=False)
        image = frame.image
        h, w = image.shape[:2]
        mm = camera.field_of_view.x / w
        here = machine.camera_position()

        def pixel(s: float) -> tuple[float, float]:
            q = rotate(Point(x=s, y=line), rotation)
            right, down = machine.profile.machine_to_image(
                pick.x + q.x - here.x, pick.y + q.y - here.y
            )
            return w / 2 + right / mm, h / 2 + down / mm

        (x0, y0), (x1, y1) = pixel(0.0), pixel(1.0)
        px_per_mm = math.hypot(x1 - x0, y1 - y0)
        holes = await machine.recorder.vision(
            "find_hole_rhythm",
            image,
            (x0, y0),
            math.degrees(math.atan2(y1 - y0, x1 - x0)),
            SPROCKET_PITCH * px_per_mm,
            SPROCKET_DIAMETER * px_per_mm,
            RHYTHM_SEARCH_MM * px_per_mm,
            RHYTHM_BAND_MM * px_per_mm,
            camera=camera.id,
            position=dict(machine.driver.position),
            mm_per_px=mm,
        )
        return [hole.along / px_per_mm for hole in holes]

    async def _pocket_by_edges(
        self, pick: Point, rotation: float, pitch: float, size: PartSize | None
    ) -> float | None:
        """The pocket nearest the pick location found by its edges (``find_pocket_rhythm``),
        with the camera where it is: how far it is along the tape from the pick location,
        in mm. None if no pockets stand out. ``size``: the part's; unknown, any pocket up
        to half a pitch long, as for parts on 4 mm pitch up to 1206."""
        machine = self._machine
        camera = machine.top_camera()
        frame = await machine.frame(camera.id, settle=False)
        image = frame.image
        h, w = image.shape[:2]
        mm = camera.field_of_view.x / w
        here = machine.camera_position()

        def pixel(s: float) -> tuple[float, float]:
            q = rotate(Point(x=s, y=0.0), rotation)
            right, down = machine.profile.machine_to_image(
                pick.x + q.x - here.x, pick.y + q.y - here.y
            )
            return w / 2 + right / mm, h / 2 + down / mm

        low, high = POCKET_EDGE_SLACK_MM
        if size is None:
            shortest, along, across = POCKET_EDGE_SHORTEST_MM - low, pitch / 2 - high, 1.6
        elif size.in_tape is None:
            ox, oy = size.outline
            shortest, along, across = min(ox, oy), max(ox, oy), min(ox, oy)
        else:
            ox, oy = size.outline
            a = math.radians(size.in_tape)
            along = abs(ox * math.cos(a)) + abs(oy * math.sin(a))
            across = abs(ox * math.sin(a)) + abs(oy * math.cos(a))
            shortest = along
        (x0, y0), (x1, y1) = pixel(0.0), pixel(1.0)
        px_per_mm = math.hypot(x1 - x0, y1 - y0)
        found: PocketRhythm | None = await machine.recorder.vision(
            "find_pocket_rhythm",
            image,
            (x0, y0),
            math.degrees(math.atan2(y1 - y0, x1 - x0)),
            pitch * px_per_mm,
            ((shortest + low) * px_per_mm, (along + high) * px_per_mm),
            POCKET_EDGE_BAND * across * px_per_mm,
            camera=camera.id,
            position=dict(machine.driver.position),
            mm_per_px=mm,
        )
        return None if found is None else found.along / px_per_mm

    async def _look_at_tape(
        self,
        pick: Point,
        rotation: float,
        along: float,
        across: float,
        line: float,
        pitch: float,
        size: PartSize,
        holes: list[Point],
    ) -> tuple[float, bool | None, list[Point]]:
        """With the top camera over paper tape: which pocket to take (``along``, or of two
        about as near, the one holding a part), whether it holds one, and parts lying
        loose on the tape in view."""
        machine = self._machine
        camera = machine.top_camera()
        frame = await machine.frame(camera.id, settle=False)
        image = frame.image
        h, w = image.shape[:2]
        mm = camera.field_of_view.x / w
        here = machine.camera_position()
        position = dict(machine.driver.position)

        def pixel(s: float, d: float) -> tuple[float, float]:
            """A point in the tape frame, from the pick location, in the image."""
            q = rotate(Point(x=s, y=d), rotation)
            right, down = machine.profile.machine_to_image(
                pick.x + q.x - here.x, pick.y + q.y - here.y
            )
            return w / 2 + right / mm, h / 2 + down / mm

        candidates = pocket_choices(along, pitch)
        verdicts: list[bool | None] = []
        for s in candidates:
            u, v = pixel(s, across)
            darkness = await machine.recorder.vision(
                "pocket_darkness",
                image,
                u,
                v,
                size.body,
                mm,
                size.outline,
                camera=camera.id,
                position=position,
                mm_per_px=mm,
            )
            ends: float | None = None
            if size.in_tape is not None and darkness is not None:
                # A gray part's middle is no darker than an empty pocket's floor: its metal
                # ends tell. Its longer side, in the picture (counterclockwise from right).
                a = math.radians(size.in_tape + (90.0 if size.body[1] > size.body[0] else 0.0))
                u2, v2 = pixel(s + math.cos(a), across + math.sin(a))
                axis = math.degrees(math.atan2(v - v2, u2 - u))
                ends = await machine.recorder.vision(
                    "pocket_ends",
                    image,
                    u,
                    v,
                    size.body,
                    mm,
                    size.outline,
                    axis,
                    camera=camera.id,
                    position=position,
                    mm_per_px=mm,
                )
            verdicts.append(holds_part(darkness, ends))
        chosen = choose_pocket(verdicts)
        # Round each pocket, a rectangle turned with the part (or, turn unknown, a square
        # as wide as its longer side), and a square round each sprocket hole.
        m = POCKET_KEEP_OUT_MM
        if size.in_tape is not None:
            a = math.radians(size.in_tape)
            hx, hy = size.outline[0] / 2 + m, size.outline[1] / 2 + m
            corners = [
                (
                    sx * hx * math.cos(a) - sy * hy * math.sin(a),
                    sx * hx * math.sin(a) + sy * hy * math.cos(a),
                )
                for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))
            ]
        else:
            r = max(size.outline) / 2 + m
            corners = [(-r, -r), (r, -r), (r, r), (-r, r)]
        r = SPROCKET_DIAMETER / 2 + HOLE_KEEP_OUT_MM
        square = [(-r, -r), (r, -r), (r, r), (-r, r)]
        view = max(camera.field_of_view.x, camera.field_of_view.y)
        reach = math.ceil(view / min(pitch, SPROCKET_PITCH)) + 1
        keep_out: list[list[tuple[float, float]]] = []
        for k in range(-reach, reach + 1):
            s = along + k * pitch
            keep_out.append([pixel(s + cx, across + cy) for cx, cy in corners])
            s = along + POCKET_TO_SPROCKET + k * SPROCKET_PITCH
            keep_out.append([pixel(s + cx, across + line + cy) for cx, cy in square])
        for p in holes:
            q = rotate(Point(x=p.x - pick.x, y=p.y - pick.y), -rotation)
            keep_out.append([pixel(q.x + cx, q.y + cy) for cx, cy in square])
        spots = await machine.recorder.vision(
            "loose_parts", image, keep_out, mm, camera=camera.id, position=position, mm_per_px=mm
        )
        loose: list[Point] = []
        for u, v, _ in spots:
            dx, dy = machine.profile.image_to_machine((u - w / 2) * mm, (v - h / 2) * mm)
            loose.append(Point(x=round(here.x + dx, 3), y=round(here.y + dy, 3)))
        return candidates[chosen], verdicts[chosen], loose

    def start_locate_pocket(self, slot_id: str) -> Operation:
        slot = self.slot(slot_id)

        async def work() -> str:
            check = await self.locate_pocket(slot)
            await self._machine.move_camera_to(check.at.x, check.at.y)
            return (
                f"{slot.label}: the pocket is {check.along:+.2f} mm along the feed and "
                f"{check.across:+.2f} mm across from the pick location "
                f"(from {check.holes} sprocket holes)."
            )

        return self._machine.start_task("feeder_pocket", work)

    # --- Simulation ----------------------------------------------------------------------

    def _part(self, assignment: FeederAssignment | None) -> Part | None:
        library = self._library()
        if assignment is None or assignment.part_id is None or library is None:
            return None
        return library.find_part(assignment.part_id)

    def tape_of(self, part: Part | None) -> Tape | None:
        """The tape a part comes in, from the library."""
        library = self._library()
        return library.tape_of(part) if library is not None else None

    def _invalidate(self) -> None:
        self._tapes = None

    def _sim_true_pick(self, slot: Slot) -> Point:
        nominal = self._nominal[slot.number - 1]
        dx, dy, angle = self.sim_rail_errors.get(nominal.bank, (0.0, 0.0, 0.0))
        first = self._banks[nominal.bank].first_pick
        turned = rotate(Point(x=nominal.pick.x - first.x, y=nominal.pick.y - first.y), angle)
        error = sim_slot_error(slot.number)
        return Point(x=first.x + turned.x + dx + error.x, y=first.y + turned.y + dy + error.y)

    def _sim_true_rotation(self, slot: Slot) -> float:
        nominal = self._nominal[slot.number - 1]
        return nominal.rotation + self.sim_rail_errors.get(nominal.bank, (0.0, 0.0, 0.0))[2]

    def _sim_rail_rise(self, slot: Slot) -> float:
        """How much higher than the profile says a simulated slot really is."""
        first, last = self.sim_rail_heights.get(slot.bank, (0.0, 0.0))
        mine = [s.number for s in self._nominal if s.bank == slot.bank]
        span = max(mine) - min(mine)
        return first + (last - first) * (slot.number - min(mine)) / span if span else first

    def _sim_nose_at(self, x: float, y: float) -> float | None:
        """The top of a simulated feeder's nose under (x, y), if one is there: flat round
        its fiducial, ``SIM_NOSE_RISE_MM`` above its parts' tops."""
        self._scene_tapes()
        by_address = {s.address: s for s in self._nominal if s.address is not None}
        for address, tape in self._tape_at.items():
            slot = by_address.get(address)
            if slot is None or tape.fiducial is None or tape.top is None:
                continue
            if math.hypot(x - tape.fiducial[0], y - tape.fiducial[1]) <= SIM_NOSE_RADIUS_MM:
                return tape.top + SIM_NOSE_RISE_MM
        return None

    def _tape_under(self, x: float, y: float) -> tuple[int, TapeScene, float, float] | None:
        """The feeder whose pocket is under (x, y): its address, tape, and the pocket's
        true center."""
        self._scene_tapes()
        for address, tape in self._tape_at.items():
            a = math.radians(tape.rotation)
            phase = tape.advance % tape.pitch
            along = phase if phase <= tape.pitch / 2 else phase - tape.pitch
            px = tape.pick[0] + math.cos(a) * along
            py = tape.pick[1] + math.sin(a) * along
            if math.hypot(px - x, py - y) <= SIM_PICK_RADIUS:
                return address, tape, px, py
        return None

    def _sim_top_at(self, x: float, y: float) -> float | None:
        """The top of the part in the feeder pocket or on the strip or tray under (x, y),
        if one is there."""
        under = self._tape_under(x, y)
        if under is not None:
            return under[1].top
        fixed = self._fixed_under(x, y)
        if fixed is None:
            return None
        f = fixed[1]
        top = f.pick_height
        if top is None:
            part, board = self.fixed_part(f), self._profile.board_height
            if part is None or part.height is None or board is None:
                return None
            top = board + part.height
        return top + self.sim_part_height_error

    def _fixed_under(self, x: float, y: float) -> tuple[str, FixedFeeder, int, float, float] | None:
        """The strip or tray place under (x, y), if any: its ID, the strip or tray, the
        place's number, and where its part really lies."""
        for fixed_id, f in self._store.setup.fixed.items():
            for n in range(f.capacity):
                at = f.position(n)
                px, py = at.x + SIM_FIXED_ERROR.x, at.y + SIM_FIXED_ERROR.y
                if math.hypot(px - x, py - y) <= SIM_PICK_RADIUS:
                    return fixed_id, f, n, px, py
        return None

    def _take_from_tape(self, x: float, y: float) -> tuple[PartShape, float, float, float] | None:
        """The part in the pocket under (x, y), taken out of its tape: its shape, true
        center, and angle. None if no full pocket is there."""
        under = self._tape_under(x, y)
        if under is None:
            return self._take_from_fixed(x, y)
        address, tape, px, py = under
        if not tape.pick_full:
            return None
        self._sim_full[address] = False
        self._invalidate()
        shape = PartShape(body=tape.body, pads=tape.pads, height=tape.part_height)
        return shape, px, py, tape.rotation + tape.part_rotation

    def _take_from_fixed(self, x: float, y: float) -> tuple[PartShape, float, float, float] | None:
        under = self._fixed_under(x, y)
        if under is None:
            return None
        fixed_id, f, n, px, py = under
        taken = self._sim_fixed_taken.setdefault(fixed_id, set(range(f.picked)))
        if n in taken:
            return None
        taken.add(n)
        self._invalidate()
        library = self._library()
        part = self.fixed_part(f)
        footprint = library.find_footprint(part.footprint_id) if part and library else None
        shape = PartShape(
            body=(footprint.body.x, footprint.body.y)
            if footprint is not None and footprint.body is not None
            else None,
            pads=tuple((q.x, q.y, q.width, q.height, q.rotation) for q in footprint.pads)
            if footprint is not None
            else (),
            height=part.height if part is not None else None,
        )
        return shape, px, py, self.fixed_angle(f) or 0.0

    def _scene_tapes(self) -> tuple[TapeScene, ...]:
        if self._tapes is None:
            self._tapes = self._build_tapes()
        loose = tuple(
            TapeScene(pick=(x, y), rotation=angle, on_feeder=False)
            for x, y, angle in self.sim_loose_tapes
        )
        return self._tapes + loose

    def _build_tapes(self) -> tuple[TapeScene, ...]:
        if self._sim is None:
            return ()
        library = self._library()
        tapes: list[TapeScene] = []
        self._tape_at = {}
        by_address = {s.address: s for s in self._nominal if s.address is not None}
        for address, feeder in sorted(self._sim.feeders.items()):
            slot = by_address.get(address)
            if slot is None:
                continue
            bank = self._banks[slot.bank]
            pick = self._sim_true_pick(slot)
            assignment = self._store.setup.feeders.get(feeder.uuid.hex().upper())
            part = self._part(assignment)
            footprint = (
                library.find_footprint(part.footprint_id) if part is not None and library else None
            )
            tape = self.tape_of(part)
            width = tape.width if tape is not None and tape.width else 8.0
            pitch = tape.pitch if tape is not None and tape.pitch else DEFAULT_PITCH
            offset = bank.fiducial_offset or SIM_FIDUCIAL_OFFSET
            line = _pocket_line_for(width)
            turn = self._sim_true_rotation(slot)
            # The feeder and its fiducial are where an 8 mm feeder's would be; wider tape's
            # pockets lie farther from the sprocket holes.
            wider = rotate(Point(x=0, y=_pocket_line_for(PROFILE_TAPE_WIDTH) - line), turn)
            pick = Point(x=pick.x + wider.x, y=pick.y + wider.y)
            fid = rotate(Point(x=offset.x, y=offset.y + line), turn)
            # The fiducial stays where the feeder is; its pockets may sit off from it.
            along, across = self.sim_pocket_offsets.get(slot.id, (0.0, 0.0))
            off = rotate(Point(x=along, y=across), turn)
            fid = Point(x=fid.x - off.x, y=fid.y - off.y)
            pick = Point(x=pick.x + off.x, y=pick.y + off.y)
            side = rotate(Point(x=0, y=SIM_FIDUCIAL_MARKS), turn)
            marks = tuple(
                (pick.x + fid.x + k * side.x, pick.y + fid.y + k * side.y) for k in (-1, 1)
            )
            tapes.append(
                TapeScene(
                    pick=(pick.x, pick.y),
                    rotation=turn,
                    width=width,
                    pitch=pitch,
                    pocket_line=_pocket_line_for(width),
                    advance=feeder.fed_mm,
                    pick_full=self._sim_full.get(
                        address, self.sim_empty_pockets.get(slot.id, 0) == 0
                    ),
                    part_rotation=((tape.rotation or 0.0) if tape is not None else 0.0)
                    + self.sim_parts_turned.get(slot.id, 0.0),
                    body=(footprint.body.x, footprint.body.y)
                    if footprint is not None and footprint.body is not None
                    else None,
                    pads=tuple((p.x, p.y, p.width, p.height, p.rotation) for p in footprint.pads)
                    if footprint is not None
                    else (),
                    part_height=part.height if part is not None else None,
                    top=bank.pick_height + self.sim_part_height_error + self._sim_rail_rise(slot)
                    if bank.pick_height is not None
                    else None,
                    fiducial=None
                    if slot.id in self.sim_no_fiducials
                    else (pick.x + fid.x, pick.y + fid.y),
                    fiducial_diameter=bank.fiducial_diameter or 1.0,
                    fiducial_marks=() if slot.id in self.sim_no_fiducials else marks,
                    feeder_ahead=bank.pick_to_front,
                    feeder_center=(PHOTON_ACROSS[0] + PHOTON_ACROSS[1]) / 2 + line,
                    window=(
                        PHOTON_WINDOW[0],
                        PHOTON_WINDOW[1],
                        PHOTON_WINDOW[2] + line,
                        (
                            PHOTON_V2_WINDOW_EDGE
                            if slot.id in self.sim_no_fiducials
                            else PHOTON_WINDOW[3]
                        )
                        + line,
                    ),
                    feeder_width=bank.width,
                    feeder_length=bank.length,
                )
            )
            self._tape_at[address] = tapes[-1]
        tapes.extend(self._build_strips())
        return tuple(tapes)

    def _build_strips(self) -> list[TapeScene]:
        """Strips on the bed, drawn from the next pocket on."""
        library = self._library()
        out: list[TapeScene] = []
        for fixed_id, f in self._store.setup.fixed.items():
            part = self.fixed_part(f)
            tape = self.tape_of(part)
            if f.kind != "strip" or part is None or tape is None:
                continue
            if f.remaining == 0 and not self._retry.get(fixed_id):
                continue
            footprint = library.find_footprint(part.footprint_id) if library else None
            taken = self._sim_fixed_taken.setdefault(fixed_id, set(range(f.picked)))
            width = tape.width or 8.0
            pitch = math.hypot(f.step.x, f.step.y) or DEFAULT_PITCH
            line = _pocket_line_for(width)
            first = min([f.picked, *self._retry.get(fixed_id, [])])
            at = f.position(first)
            length = ((f.capacity - first) * pitch + 8) / 0.8
            out.append(
                TapeScene(
                    pick=(at.x + SIM_FIXED_ERROR.x, at.y + SIM_FIXED_ERROR.y),
                    rotation=_strip_direction(f),
                    width=width,
                    pitch=pitch,
                    pocket_line=line,
                    pick_full=first not in taken,
                    part_rotation=tape.rotation or 0.0,
                    body=(footprint.body.x, footprint.body.y)
                    if footprint is not None and footprint.body is not None
                    else None,
                    pads=tuple((q.x, q.y, q.width, q.height, q.rotation) for q in footprint.pads)
                    if footprint is not None
                    else (),
                    feeder_ahead=8.0,
                    feeder_center=line + 1.75 - width / 2,
                    feeder_width=width + 6,
                    feeder_length=length,
                    # Cut half a pocket past its first part (drawn up to 6 mm ahead).
                    tape_ahead=min(6.0, first * pitch + pitch / 2),
                )
            )
        return out


def _strip_direction(f: FixedFeeder) -> float:
    """A strip's tape direction (the EIA-481 view's +X) in machine degrees: the tape
    would feed opposite to the step from one pocket to the next one to pick."""
    return math.degrees(math.atan2(-f.step.y, -f.step.x))


def _toward_middle(f: FixedFeeder, index: int, pitch: float) -> float:
    """Half a pitch along the tape (mm, in the strip's tape frame) from one of its pockets
    toward its middle: where to look again for holes at its ends; 0 for a one-part strip."""
    if f.capacity < 2:
        return 0.0
    # The tape frame's +X is opposite the step from one pocket to the next.
    return -pitch / 2 if index <= (f.capacity - 1) / 2 else pitch / 2


def _geometry(f: FixedFeeder) -> tuple[object, ...]:
    """What says where a strip's or tray's parts lie."""
    return (f.kind, f.first, f.step, f.columns, f.rows, f.row_step)


def _is_fixed_id(fixed_id: str) -> bool:
    return fixed_id[:1] == "T" and fixed_id[1:].isdigit() and int(fixed_id[1:]) > 0


def _fixed_order(fixed_id: str) -> int:
    return int(fixed_id[1:]) if _is_fixed_id(fixed_id) else 1_000_000


def _round_point(p: Point) -> Point:
    return Point(x=round(p.x, 3), y=round(p.y, 3))


def _pocket_line_for(width: float) -> float:
    try:
        return geometry(width, DEFAULT_PITCH).pocket_line
    except ValueError:
        return geometry(8.0, DEFAULT_PITCH).pocket_line
