"""Photon feeders: the protocol, simulated feeders, and the feeder service end to end."""

import asyncio
import math
import time
from collections.abc import Iterator
from itertools import pairwise
from typing import Any

import pytest
from fastapi.testclient import TestClient

from picnicplace.api import create_app
from picnicplace.feeders.photon import (
    Command,
    Packet,
    PhotonBus,
    crc8,
    format_uuid,
)
from picnicplace.feeders.pocket import pocket_from_holes
from picnicplace.feeders.service import (
    FeederService,
    rotate,
    sim_slot_error,
)
from picnicplace.feeders.sim import SimulatedPhotonBus, simulated_uuid
from picnicplace.library import Footprint, Pad, Part, Size
from picnicplace.machine.errors import FeederError, FeedNotAnsweredError
from picnicplace.machine.profile import Point
from tests.conftest import Session, connect, fast_config, put_taped

# --- Protocol ------------------------------------------------------------------------


async def no_edges(*args: Any, **kwargs: Any) -> None:
    """No pockets found by their edges either: the tape shows nothing to go by."""
    return None


def test_checksum_matches_the_protocol_description() -> None:
    # The GET_FEEDER_ID example in Opulo's protocol description: checksum 0xC0.
    assert crc8(bytes([0x02, 0x00, 0x07, 0x01, 0x01])) == 0xC0
    packet = Packet(2, 0, 7, bytes([Command.GET_FEEDER_ID])).encode()
    assert packet.hex().upper() == "02000701C001"


def test_packets_round_trip_and_reject_damage() -> None:
    packet = Packet(0, 5, 200, bytes([0]) + simulated_uuid(5))
    raw = packet.encode()
    assert Packet.decode(raw) == packet
    damaged = raw[:-1] + bytes([raw[-1] ^ 1])
    with pytest.raises(FeederError, match="checksum"):
        Packet.decode(damaged)
    with pytest.raises(FeederError, match="length"):
        Packet.decode(raw[:-1])


def bus_with(*addresses: int, **feeder: Any) -> tuple[PhotonBus, SimulatedPhotonBus]:
    sim = SimulatedPhotonBus.with_feeders(list(addresses), time_scale=100)
    for f in sim.feeders.values():
        for key, value in feeder.items():
            setattr(f, key, value)

    async def exchange(packet: bytes) -> bytes | None:
        return sim.handle(packet)

    return PhotonBus(exchange, poll_interval_s=0.001), sim


def test_find_initialize_and_feed() -> None:
    async def scenario() -> None:
        bus, sim = bus_with(3, step_scale=1.0)
        assert await bus.feeder_id(2) is None
        uuid = format_uuid(simulated_uuid(3))
        assert await bus.feeder_id(3) == uuid
        with pytest.raises(FeederError, match="not been initialized"):
            await bus.feed(3, 4)
        await bus.initialize(3, uuid)
        await bus.feed(3, 4)
        assert sim.feeders[3].fed_mm == pytest.approx(4.0)
        # Longer than one command can carry (25.5 mm): sent in steps.
        await bus.feed(3, 30)
        assert sim.feeders[3].fed_mm == pytest.approx(34.0)
        await bus.feed(3, -2)
        assert sim.feeders[3].fed_mm == pytest.approx(32.0)
        assert await bus.version(3) == 1

    asyncio.run(scenario())


def test_a_feed_runs_the_heads_travel_while_the_tape_moves() -> None:
    """The feeder is told to move, the travel runs while its tape moves, and only then is
    it asked whether it has finished: on a LumenPnP the travel holds the serial link the
    feeder's packets share. A travel that fails still waits for the feed before its error
    goes on."""

    async def scenario() -> None:
        bus, sim = bus_with(3, step_scale=1.0)
        await bus.initialize(3, format_uuid(simulated_uuid(3)))
        events: list[str] = []
        answer = sim.handle

        def spy(raw: bytes) -> bytes | None:
            events.append(Command(Packet.decode(raw).payload[0]).name)
            return answer(raw)

        sim.handle = spy  # type: ignore[method-assign]

        async def travel() -> None:
            events.append("travel")
            await asyncio.sleep(0.05)
            events.append("arrived")

        await bus.feed(3, 4, travel)
        assert events[:3] == ["MOVE_FEED_FORWARD", "travel", "arrived"]
        assert events[3:] and set(events[3:]) == {"MOVE_FEED_STATUS"}
        assert sim.feeders[3].fed_mm == pytest.approx(4.0)

        events.clear()

        async def crash() -> None:
            events.append("travel")
            raise RuntimeError("the head could not move")

        with pytest.raises(RuntimeError, match="could not move"):
            await bus.feed(3, 4, crash)
        assert events[:2] == ["MOVE_FEED_FORWARD", "travel"]
        assert events[-1] == "MOVE_FEED_STATUS"
        assert sim.feeders[3].fed_mm == pytest.approx(8.0)

    asyncio.run(scenario())


def test_a_late_reply_is_not_taken_for_the_next() -> None:
    """On a real LumenPnP a feeder's reply sometimes came too late for its request and was
    read as the answer to the next one. A late answer to a poll is asked again; a late
    answer in place of the feed command's own goes on as a feed not answered, for the
    camera and the vacuum to judge."""

    async def scenario() -> None:
        bus, sim = bus_with(3, step_scale=1.0)
        await bus.initialize(3, format_uuid(simulated_uuid(3)))
        answer = sim.handle
        held: list[bytes] = []
        late: set[str] = set()

        def lagging(raw: bytes) -> bytes | None:
            name = Command(Packet.decode(raw).payload[0]).name
            reply = answer(raw)
            if held:
                return held.pop()
            if name in late and reply is not None:
                late.discard(name)
                held.append(reply)
                return None
            return reply

        sim.handle = lagging  # type: ignore[method-assign]

        # A poll's "done" comes one poll late: the feed finishes all the same.
        late.add("MOVE_FEED_STATUS")
        await bus.feed(3, 4)
        assert sim.feeders[3].fed_mm == pytest.approx(4.0)
        assert not held

        # The feed command's reply is held back, so the poll that follows the next feed
        # command reads it: that feed is not known to have been taken.
        late.add("MOVE_FEED_FORWARD")
        with pytest.raises(FeedNotAnsweredError):
            await bus.feed(3, 4)
        with pytest.raises(FeedNotAnsweredError, match="answered an earlier request"):
            await bus.feed(3, 4)
        held.clear()
        # The bus is in step again, once the feeder has finished the moves it took.
        await asyncio.sleep(0.2)
        before = sim.feeders[3].fed_mm
        await bus.feed(3, 4)
        assert sim.feeders[3].fed_mm == pytest.approx(before + 4.0)

    asyncio.run(scenario())


def test_wrong_feeder_and_jams_are_reported() -> None:
    async def scenario() -> None:
        bus, sim = bus_with(4, jammed=True)
        with pytest.raises(FeederError, match="different feeder"):
            await bus.initialize(4, format_uuid(simulated_uuid(9)))
        await bus.initialize(4, format_uuid(simulated_uuid(4)))
        with pytest.raises(FeederError, match="could not reach"):
            await bus.feed(4, 4)
        assert sim.feeders[4].fed_mm == 0

    asyncio.run(scenario())


def test_broadcast_commands() -> None:
    async def scenario() -> None:
        bus, sim = bus_with(1, 2)
        uuid = format_uuid(simulated_uuid(2))
        assert await bus.find_address(uuid) == 2
        assert await bus.identify(uuid)
        assert sim.feeders[2].identified == 1
        await bus.program_floor(uuid, 7)
        assert await bus.find_address(uuid) == 7
        assert await bus.feeder_id(7) == uuid
        with pytest.raises(FeederError):
            await bus.program_floor(uuid, 1)  # slot 1's address is taken

    asyncio.run(scenario())


# --- Pockets -------------------------------------------------------------------------


def holes_for(along: float, across: float, pocket_line: float = 3.5) -> list[tuple[float, float]]:
    """Sprocket holes seen with the pick pocket at (along, across): EIA-481 puts them
    2 mm along from it, every 4 mm, F across."""
    return [(along + 2 + 4 * k, across + pocket_line) for k in range(-2, 2)]


@pytest.mark.parametrize(
    ("along", "across", "pitch"),
    [(0.0, 0.0, 4), (0.4, -0.2, 4), (-1.3, 0.3, 4), (1.9, 0.0, 4), (0.6, 0.1, 2), (1.5, 0, 8)],
)
def test_pocket_from_holes(along: float, across: float, pitch: float) -> None:
    fix = pocket_from_holes(holes_for(along, across), 3.5, pitch)
    assert fix is not None
    expected = along - pitch * round(along / pitch) if pitch < 4 else along
    assert fix.along == pytest.approx(expected, abs=1e-6)
    assert fix.across == pytest.approx(across, abs=1e-6)
    assert fix.holes == 4


def test_pocket_ignores_other_round_things() -> None:
    holes = [*holes_for(0.2, 0.0), (1.0, -6.0), (-3.0, 9.0)]  # a fiducial, a plate hole
    fix = pocket_from_holes(holes, 3.5, 4)
    assert fix is not None
    assert fix.along == pytest.approx(0.2)
    assert pocket_from_holes([(1.0, -6.0)], 3.5, 4) is None


# --- The service, with simulated feeders on the LumenPnP profile ------------------------


def test_lumenpnp_slots_are_numbered_as_owners_number_them() -> None:
    """1-25 along the front rail from left to right, 26-50 along the back rail from right
    to left, each number also its Photon address. On the v4.1, +X is right and +Y back."""
    from picnicplace.feeders.slots import machine_slots
    from picnicplace.machine.profile import load_profile

    slots = machine_slots(load_profile("lumenpnp-v4.1"))
    assert [s.number for s in slots] == list(range(1, 51))
    assert all(s.address == s.number and s.id == str(s.number) for s in slots)
    front, back = slots[:25], slots[25:]
    assert all(a.pick.x < b.pick.x for a, b in pairwise(front))
    assert all(a.pick.x > b.pick.x for a, b in pairwise(back))
    assert max(s.pick.y for s in front) < min(s.pick.y for s in back)
    assert slots[0].label == "Slot 1"


@pytest.fixture
def lumen() -> Iterator[TestClient]:
    config = fast_config(machine={"profile": "lumenpnp-v4.1", "sim_home_error": (0.3, -0.2)})
    with TestClient(create_app(config)) as c:
        yield c


def service(client: TestClient) -> FeederService:
    return client.app.state.ctx.feeders  # type: ignore[attr-defined,no-any-return]


def slot_state(s: Session, slot_id: str) -> dict[str, Any]:
    state = s.client.get("/api/v1/feeders").json()
    return next(x for x in state["slots"] if x["slot"]["id"] == slot_id)


def true_pick(slot: dict[str, Any]) -> Point:
    """Where the simulator really put a slot's tape."""
    error = sim_slot_error(slot["slot"]["number"])
    return Point(x=slot["slot"]["pick"]["x"] + error.x, y=slot["slot"]["pick"]["y"] + error.y)


def succeeded(op: dict[str, Any]) -> dict[str, Any]:
    assert op["status"] == "succeeded", op
    return op


def add_part(client: TestClient) -> None:
    library = client.app.state.ctx.library  # type: ignore[attr-defined]
    library.put_footprint(
        Footprint(
            id="R0603",
            body=Size(x=1.6, y=0.8),
            pads=[
                Pad(name="1", x=-0.8, y=0, width=0.8, height=0.9),
                Pad(name="2", x=0.8, y=0, width=0.8, height=0.9),
            ],
        )
    )
    put_taped(
        library,
        Part(id="RC0603-10K", footprint_id="R0603", height=0.45),
        "paper",
        8,
        4,
        90,
    )


def test_scan_assign_and_feed(lumen: TestClient) -> None:
    add_part(lumen)
    with connect(lumen) as s:
        op = succeeded(s.wait(s.post("/api/v1/feeders/scan")))
        assert op["message"].startswith("Found 6 feeders, 6 new")
        slot = slot_state(s, "2")
        assert slot["slot"]["address"] == 2
        assert slot["feeder"]["initialized"]
        uuid = slot["feeder"]["uuid"]
        assert slot_state(s, "26")["slot"]["address"] == 26

        r = s.put(f"/api/v1/feeders/assignments/{uuid}", {"part_id": "RC0603-10K"})
        assert r.status_code == 200, r.json()
        assert slot_state(s, "2")["feeder"]["assignment"]["part_id"] == "RC0603-10K"

        assert succeeded(s.wait(s.post("/api/v1/feeders/slots/2/feed", {})))["message"] == (
            "Slot 2: fed 4 mm."
        )
        sim = lumen.app.state.ctx.feeders._sim  # type: ignore[attr-defined]
        assert sim.feeders[2].fed_mm == pytest.approx(4.04)

        r = s.post("/api/v1/feeders/slots/9/feed", {})
        assert r.status_code == 409
        assert "scan the feeders" in r.json()["detail"]

        sim.feeders[3].jammed = True
        op = s.wait(s.post("/api/v1/feeders/slots/3/feed", {}))
        assert op["status"] == "failed"
        assert "could not reach" in op["error"]
        assert "could not reach" in slot_state(s, "3")["error"]

        # The assignment is saved, by feeder ID, and survives a restart.
        assert service(lumen).setup.setup.feeders[uuid].part_id == "RC0603-10K"


def test_the_last_scan_is_shown_after_a_restart_until_the_next() -> None:
    """A core restart keeps which feeder the last scan found in each slot, so the plan
    and the Studio still know what is loaded; feeding waits for a new scan, which
    initializes the feeders."""
    config = fast_config(machine={"profile": "lumenpnp-v4.1"})
    with TestClient(create_app(config)) as client:
        add_part(client)
        with connect(client) as s:
            succeeded(s.wait(s.post("/api/v1/feeders/scan")))
            uuid = slot_state(s, "2")["feeder"]["uuid"]
            s.put(f"/api/v1/feeders/assignments/{uuid}", {"part_id": "RC0603-10K"})
            assert not client.get("/api/v1/feeders").json()["restored"]

    with TestClient(create_app(config)) as client, connect(client) as s:
        state = client.get("/api/v1/feeders").json()
        assert state["restored"] and not state["scanned"]
        slot = slot_state(s, "2")
        assert slot["feeder"]["uuid"] == uuid and not slot["feeder"]["initialized"]
        assert slot["feeder"]["assignment"]["part_id"] == "RC0603-10K"
        r = s.post("/api/v1/feeders/slots/2/feed", {})
        assert r.status_code == 409 and "scan the feeders" in r.json()["detail"]

        succeeded(s.wait(s.post("/api/v1/feeders/scan")))
        assert not client.get("/api/v1/feeders").json()["restored"]
        assert succeeded(s.wait(s.post("/api/v1/feeders/slots/2/feed", {})))


def test_pause_holds_a_feeder_advance(lumen: TestClient) -> None:
    """Pause holds an advance as it holds a move: one asked for inside a run waits until
    Resume, and a new feed is refused while paused."""
    with connect(lumen) as s:
        succeeded(s.wait(s.post("/api/v1/feeders/scan")))
        feeders = service(lumen)
        sim = feeders._sim  # type: ignore[attr-defined]
        assert sim is not None
        assert s.post("/api/v1/machine/pause").status_code == 200

        r = s.post("/api/v1/feeders/slots/2/feed", {})
        assert r.status_code == 409 and "paused" in r.json()["detail"], r.json()

        portal = lumen.portal
        assert portal is not None
        advance = portal.start_task_soon(feeders.feed, feeders.slot("2"))
        time.sleep(1.0)
        assert not advance.done() and sim.feeders[2].fed_mm == 0

        assert s.post("/api/v1/machine/resume").status_code == 200
        assert advance.result(timeout=10) == 4
        assert sim.feeders[2].fed_mm == pytest.approx(4.04)


def test_teach_measure_fiducial_and_calibrate(lumen: TestClient) -> None:
    with connect(lumen) as s:
        s.home()
        succeeded(s.wait(s.post("/api/v1/feeders/scan")))

        # Teach 1 by eye: center the camera over its pocket.
        slot = slot_state(s, "1")
        pick = true_pick(slot)
        succeeded(s.move(X=pick.x, Y=pick.y))
        r = s.put("/api/v1/feeders/slots/1/pick", {})
        assert r.status_code == 200, r.json()
        taught = slot_state(s, "1")
        assert taught["calibration"]["basis"] == "taught"
        assert (taught["pick"]["x"], taught["pick"]["y"]) == pytest.approx(
            (pick.x, pick.y), abs=0.02
        )

        # Then the fiducial: jog roughly onto it and let vision find its center. On a
        # Photon feeder it is 19.15 mm along the feed from the pick location and 4.1 mm
        # from the sprocket holes' line toward the pockets: 0.6 mm past the pocket line
        # of 8 mm tape, whose pockets are 3.5 mm from the holes.
        fid = rotate(Point(x=19.15, y=-0.6), slot["slot"]["rotation"])
        succeeded(s.move(X=pick.x + fid.x + 0.6, Y=pick.y + fid.y - 0.4))
        succeeded(s.wait(s.post("/api/v1/feeders/slots/1/fiducial")))
        offset = service(lumen).setup.setup.fiducial_offset
        assert offset is not None
        assert (offset.x, offset.y) == pytest.approx((19.15, -4.1), abs=0.05)

        # Now every slot with a feeder is found from its fiducial.
        op = succeeded(s.wait(s.post("/api/v1/feeders/calibrate", {})))
        assert op["message"] == "Calibrated 6 slots."
        for slot_id in ("2", "5", "26"):
            state = slot_state(s, slot_id)
            want = true_pick(state)
            assert state["calibration"]["basis"] == "fiducial"
            assert (state["pick"]["x"], state["pick"]["y"]) == pytest.approx(
                (want.x, want.y), abs=0.05
            ), slot_id


def test_a_feeders_own_pick_offset_is_kept(lumen: TestClient) -> None:
    """A feeder whose pockets sit off from where its fiducial puts them (on a real
    LumenPnP, two feeders 1.6 mm along): its pick location, taught over its pocket, is
    kept with it when its fiducial is found again, as every run does; and one taught
    before its fiducial is found is kept too."""
    service(lumen).sim_pocket_offsets["2"] = (1.6, 0.2)
    with connect(lumen) as s:
        s.home()
        succeeded(s.wait(s.post("/api/v1/feeders/scan")))

        def pocket() -> Point:
            state = slot_state(s, "2")
            off = rotate(Point(x=1.6, y=0.2), state["slot"]["rotation"])
            pick = true_pick(state)
            return Point(x=pick.x + off.x, y=pick.y + off.y)

        def pick_at() -> tuple[float, float]:
            state = slot_state(s, "2")
            return state["pick"]["x"], state["pick"]["y"]

        def calibrate() -> None:
            succeeded(s.wait(s.post("/api/v1/feeders/calibrate", {"slot_ids": ["2"]})))

        # The fiducial alone puts the pick location where the feeder's design says.
        calibrate()
        fiducial = true_pick(slot_state(s, "2"))
        assert pick_at() == pytest.approx((fiducial.x, fiducial.y), abs=0.05)

        # Taught over the pocket: the feeder's own offset.
        want = pocket()
        succeeded(s.move(X=want.x, Y=want.y))
        assert s.put("/api/v1/feeders/slots/2/pick", {}).status_code == 200
        state = slot_state(s, "2")
        assert state["calibration"]["basis"] == "fiducial"
        offset = state["pick_offset"]
        assert (offset["x"], offset["y"]) == pytest.approx((1.6, 0.2), abs=0.05)
        assert pick_at() == pytest.approx((want.x, want.y), abs=0.05)

        # Finding the fiducial again keeps it.
        calibrate()
        assert pick_at() == pytest.approx((want.x, want.y), abs=0.05)

        # Forgotten, then taught before the fiducial is found: kept as the offset.
        assert s.client.delete("/api/v1/feeders/slots/2/pick").status_code == 200
        assert slot_state(s, "2")["pick_offset"] is None
        succeeded(s.move(X=want.x, Y=want.y))
        s.put("/api/v1/feeders/slots/2/pick", {})
        assert slot_state(s, "2")["calibration"]["basis"] == "taught"
        calibrate()
        state = slot_state(s, "2")
        assert state["calibration"]["basis"] == "fiducial"
        assert (state["pick_offset"]["x"], state["pick_offset"]["y"]) == pytest.approx(
            (1.6, 0.2), abs=0.05
        )
        assert pick_at() == pytest.approx((want.x, want.y), abs=0.05)


def wider_pocket(slot: dict[str, Any], line: float) -> Point:
    """Where the simulator really put the pockets of tape whose pocket line is ``line``:
    the feeder is where an 8 mm one would be, and its pockets lie farther from the holes."""
    pick = true_pick(slot)
    off = rotate(Point(x=0, y=3.5 - line), slot["slot"]["rotation"])
    return Point(x=pick.x + off.x, y=pick.y + off.y)


def test_calibrating_a_12mm_feeder(lumen: TestClient) -> None:
    """The fiducial is fixed relative to the sprocket holes, so on 12 mm tape (pockets
    5.5 mm from the holes, not 3.5) the pocket line is 2 mm farther from it; the pick
    location allows for that before calibration and after."""
    library = lumen.app.state.ctx.library  # type: ignore[attr-defined]
    add_part(lumen)
    put_taped(library, Part(id="BIG-12", footprint_id="R0603"), "embossed", 12, 8, 0)
    with connect(lumen) as s:
        s.home()
        succeeded(s.wait(s.post("/api/v1/feeders/scan")))
        uuid = slot_state(s, "4")["feeder"]["uuid"]
        s.put(f"/api/v1/feeders/assignments/{uuid}", {"part_id": "BIG-12"})
        before = slot_state(s, "4")
        want = wider_pocket(before, 5.5)
        got = (before["pick"]["x"], before["pick"]["y"])
        assert math.hypot(got[0] - want.x, got[1] - want.y) < 0.8, (got, want)
        succeeded(s.wait(s.post("/api/v1/feeders/calibrate", {"slot_ids": ["4", "5"]})))
        for slot_id in ("4", "5"):
            state = slot_state(s, slot_id)
            want = wider_pocket(state, 5.5) if slot_id == "4" else true_pick(state)
            assert (state["pick"]["x"], state["pick"]["y"]) == pytest.approx(
                (want.x, want.y), abs=0.05
            ), slot_id


def test_feeder_noses_keep_boards_off_the_plate_edge() -> None:
    from picnicplace.machine.profile import load_profile

    profile = load_profile("lumenpnp-v4.1")
    feeders = {k.id: k.area for k in profile.board_keep_outs() if k.id.startswith("feeders")}
    # Front rail picks at Y 73.24 and its feeders reach 27.3 mm past: over the camera
    # plate's front edge (Y 93.07). The back rail's stop short of the rear plate.
    assert feeders["feeders-front"].y_max == pytest.approx(73.24 + 27.3)
    assert feeders["feeders-back"].y_min == pytest.approx(388.58 - 27.3)


def test_vision_finds_the_drifted_pocket(lumen: TestClient) -> None:
    with connect(lumen) as s:
        s.home()
        succeeded(s.wait(s.post("/api/v1/feeders/scan")))
        slot = slot_state(s, "26")
        pick = true_pick(slot)
        s.put("/api/v1/feeders/slots/26/pick", {"at": {"x": pick.x, "y": pick.y}})
        # Simulated feeders step 1% long: ten 4 mm feeds leave the tape 0.4 mm ahead.
        for _ in range(10):
            succeeded(s.wait(s.post("/api/v1/feeders/slots/26/feed", {})))
        op = succeeded(s.wait(s.post("/api/v1/feeders/slots/26/pocket")))
        pocket = slot_state(s, "26")["pocket"]
        assert pocket["along"] == pytest.approx(0.4, abs=0.05), op
        assert pocket["across"] == pytest.approx(0.0, abs=0.05)
        # The back rail feeds toward -Y: along the feed is -Y in machine coordinates.
        assert pocket["at"]["y"] == pytest.approx(pick.y - 0.4, abs=0.05)
        assert pocket["at"]["x"] == pytest.approx(pick.x, abs=0.05)


def test_holes_not_seen_as_round_marks_are_found_by_their_rims(
    lumen: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Black tape on a real LumenPnP's feeders: each hole shows the feeder's bright tooth
    in a dark ring that merges with the tape, so no hole stands out as a round mark. Their
    rims still show, and the pocket is found from them as well as from the marks."""
    with connect(lumen) as s:
        s.home()
        machine = lumen.app.state.ctx.machine  # type: ignore[attr-defined]

        async def no_marks(*args: Any, **kwargs: Any) -> list[Any]:
            return []

        monkeypatch.setattr(machine, "locate_circles", no_marks)
        succeeded(s.wait(s.post("/api/v1/feeders/scan")))
        pick = true_pick(slot_state(s, "26"))
        s.put("/api/v1/feeders/slots/26/pick", {"at": {"x": pick.x, "y": pick.y}})
        for _ in range(10):
            succeeded(s.wait(s.post("/api/v1/feeders/slots/26/feed", {})))
        op = succeeded(s.wait(s.post("/api/v1/feeders/slots/26/pocket")))
        assert "sprocket holes" in op["message"] and "(from 1 " not in op["message"], op
        pocket = slot_state(s, "26")["pocket"]
        assert pocket["along"] == pytest.approx(0.4, abs=0.05), op
        assert pocket["across"] == pytest.approx(0.0, abs=0.05)


def test_holes_too_faint_for_round_marks_are_found_by_their_shape(
    lumen: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Black tape over a black strip holder on a real machine: the holes are plain to see
    but too faint to stand out as round marks. Their shape, near the hole line, finds them,
    along the tape and across it."""
    with connect(lumen) as s:
        s.home()
        machine = lumen.app.state.ctx.machine  # type: ignore[attr-defined]

        async def nothing(*args: Any, **kwargs: Any) -> list[Any]:
            return []

        monkeypatch.setattr(machine, "locate_circles", nothing)
        monkeypatch.setattr(machine, "locate_rims", nothing)
        feeders = lumen.app.state.ctx.feeders  # type: ignore[attr-defined]
        monkeypatch.setattr(feeders, "_holes_by_rhythm", nothing)
        succeeded(s.wait(s.post("/api/v1/feeders/scan")))
        pick = true_pick(slot_state(s, "26"))
        s.put("/api/v1/feeders/slots/26/pick", {"at": {"x": pick.x, "y": pick.y + 0.3}})
        for _ in range(10):
            succeeded(s.wait(s.post("/api/v1/feeders/slots/26/feed", {})))
        op = succeeded(s.wait(s.post("/api/v1/feeders/slots/26/pocket")))
        assert "(from 1 " not in op["message"], op
        pocket = slot_state(s, "26")["pocket"]
        assert pocket["at"]["x"] == pytest.approx(pick.x, abs=0.05), op
        assert pocket["at"]["y"] == pytest.approx(pick.y - 0.4, abs=0.05), op


def test_holes_neither_marks_nor_rims_are_found_by_their_rhythm(
    lumen: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A strip holder's rail over half of each hole on a real machine: no round marks, no
    rims, but the hole line darkens every 4 mm. The pocket is found along the tape from
    that; across, it stays where the setup says."""
    with connect(lumen) as s:
        s.home()
        machine = lumen.app.state.ctx.machine  # type: ignore[attr-defined]

        async def nothing(*args: Any, **kwargs: Any) -> list[Any]:
            return []

        monkeypatch.setattr(machine, "locate_circles", nothing)
        monkeypatch.setattr(lumen.app.state.ctx.feeders, "_holes_by_shape", nothing)  # type: ignore[attr-defined]
        monkeypatch.setattr(machine, "locate_rims", nothing)
        succeeded(s.wait(s.post("/api/v1/feeders/scan")))
        pick = true_pick(slot_state(s, "26"))
        s.put("/api/v1/feeders/slots/26/pick", {"at": {"x": pick.x, "y": pick.y}})
        for _ in range(10):
            succeeded(s.wait(s.post("/api/v1/feeders/slots/26/feed", {})))
        op = succeeded(s.wait(s.post("/api/v1/feeders/slots/26/pocket")))
        assert "(from 1 " not in op["message"], op
        pocket = slot_state(s, "26")["pocket"]
        assert pocket["along"] == pytest.approx(0.4, abs=0.1), op
        assert pocket["across"] == 0.0


def test_a_rhythm_may_only_nudge_the_pocket(
    lumen: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Holes found by their rhythm are the weakest evidence: along a strip holder's rail a
    real machine found a rhythm that would have moved the pocket 1 mm. One that far off is
    not used."""
    with connect(lumen) as s:
        s.home()
        machine = lumen.app.state.ctx.machine  # type: ignore[attr-defined]
        feeders = lumen.app.state.ctx.feeders  # type: ignore[attr-defined]

        async def nothing(*args: Any, **kwargs: Any) -> list[Any]:
            return []

        async def off_by_1mm(*args: Any, **kwargs: Any) -> list[float]:
            return [-1.0, 3.0]  # a pocket 1 mm along from the pick location

        monkeypatch.setattr(machine, "locate_circles", nothing)
        monkeypatch.setattr(feeders, "_holes_by_shape", nothing)
        monkeypatch.setattr(machine, "locate_rims", nothing)
        monkeypatch.setattr(feeders, "_holes_by_rhythm", off_by_1mm)
        monkeypatch.setattr(feeders, "_pocket_by_edges", no_edges)
        succeeded(s.wait(s.post("/api/v1/feeders/scan")))
        op = s.wait(s.post("/api/v1/feeders/slots/26/pocket"))
        assert op["status"] == "failed" and "no sprocket holes found" in op["error"], op


def test_one_rim_alone_is_not_taken_for_a_hole(
    lumen: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a real strip the camera looked on the wrong side of the tape, and the rim search
    found a round letter on the part next to it, near where holes should be: one rim is
    not enough to find a pocket from."""
    with connect(lumen) as s:
        s.home()
        machine = lumen.app.state.ctx.machine  # type: ignore[attr-defined]

        async def no_marks(*args: Any, **kwargs: Any) -> list[Any]:
            return []

        succeeded(s.wait(s.post("/api/v1/feeders/scan")))
        rotation = slot_state(s, "26")["slot"]["rotation"]

        async def one_rim(*args: Any, **kwargs: Any) -> list[Point]:
            # Right on the hole line, where a hole could be.
            here = machine.camera_position()
            off = rotate(Point(x=2.0, y=3.5), rotation)
            return [Point(x=here.x + off.x, y=here.y + off.y)]

        async def no_rhythm(*args: Any, **kwargs: Any) -> list[float]:
            return []

        monkeypatch.setattr(machine, "locate_circles", no_marks)
        monkeypatch.setattr(machine, "locate_rims", one_rim)
        feeders = lumen.app.state.ctx.feeders  # type: ignore[attr-defined]
        monkeypatch.setattr(feeders, "_holes_by_shape", no_marks)
        monkeypatch.setattr(feeders, "_holes_by_rhythm", no_rhythm)
        monkeypatch.setattr(feeders, "_pocket_by_edges", no_edges)
        op = s.wait(s.post("/api/v1/feeders/slots/26/pocket"))
        assert op["status"] == "failed"
        assert "no sprocket holes found" in op["error"]


def test_holes_must_be_a_sprocket_pitch_apart() -> None:
    """A rim search finds round things on the hole line that are not holes: those not a
    whole sprocket pitch from the rest are left out."""
    holes = [(2.0, 3.5), (-2.0, 3.5), (6.0, 3.5), (0.7, 3.6)]
    fix = pocket_from_holes(holes, 3.5, 4.0)
    assert fix is not None and fix.holes == 3
    assert fix.along == pytest.approx(0.0, abs=1e-9)


def test_a_simulated_pick_takes_the_part_from_its_pocket(lumen: TestClient) -> None:
    feeders = service(lumen)
    parts = feeders.sim_parts
    assert parts is not None
    tapes = feeders._scene_tapes()  # pyright: ignore[reportPrivateUsage]
    assert len(tapes) == 6
    first = tapes[0]
    assert first.pick_full and first.top is not None
    top = first.top
    # Nowhere near a pocket: nothing to pick.
    assert not parts.pick("N1", first.pick[0] + 5, first.pick[1] + 5, 0.0, top)
    # A millimeter above the part: the tip does not reach it.
    assert not parts.pick("N1", first.pick[0], first.pick[1], 0.0, top + 1.0)
    assert feeders._scene_tapes()[0].pick_full  # pyright: ignore[reportPrivateUsage]
    # 0.3 mm off the pocket: the part is held 0.3 mm off the nozzle, at its tape angle.
    assert parts.pick("N1", first.pick[0] + 0.3, first.pick[1], 0.0, top)
    assert parts.crashes == []
    held = parts.held["N1"]
    assert (held.dx, held.dy) == pytest.approx((-0.3, 0.0))
    assert held.angle == pytest.approx(first.rotation + first.part_rotation)
    after = feeders._scene_tapes()  # pyright: ignore[reportPrivateUsage]
    assert not after[0].pick_full
    assert after[1].pick_full
    # The pocket is empty now: a second pick there gets nothing.
    assert not parts.pick("N2", first.pick[0], first.pick[1], 0.0, top)


def test_bring_up_record_round_trips(lumen: TestClient) -> None:
    record = lumen.get("/api/v1/bring-up").json()
    assert record["steps"] == {}
    record["steps"]["jog"] = {"status": "done", "note": "", "values": {"x_points": "right"}}
    record["points"] = [{"label": "Datum corner", "x": 177.2, "y": 96.1}]
    r = lumen.put("/api/v1/bring-up", json=record)
    assert r.status_code == 200, r.json()
    again = lumen.get("/api/v1/bring-up").json()
    assert again["steps"]["jog"]["values"] == {"x_points": "right"}
    assert again["points"][0]["label"] == "Datum corner"


# --- Rails ---------------------------------------------------------------------------

RAIL_FEEDERS = [1, 13, 25, 26, 38, 50]
RAIL_ERRORS = {"front": (4.0, -2.5, 0.4), "back": (-3.0, 5.0, -0.3)}


def rails_client(**machine: Any) -> TestClient:
    config = fast_config(
        machine={
            "profile": "lumenpnp-v4.1",
            "sim_home_error": (0.3, -0.2),
            "sim_feeders": RAIL_FEEDERS,
            **machine,
        },
        presence={"heartbeat_timeout_s": 300.0},
    )
    return TestClient(create_app(config))


def sim_truth(client: TestClient, number: int) -> tuple[Point, Point]:
    """Where the simulator really put a slot's pick location and its feeder fiducial
    (8 mm tape): the profile's place, moved with its rail, plus the slot's own error."""
    from picnicplace.feeders.slots import machine_slots

    feeders = service(client)
    nominal = machine_slots(feeders._profile)[number - 1]  # pyright: ignore[reportPrivateUsage]
    bank = next(b for b in feeders._profile.feeder_banks if b.id == nominal.bank)  # pyright: ignore[reportPrivateUsage]
    dx, dy, angle = feeders.sim_rail_errors.get(bank.id, (0.0, 0.0, 0.0))
    turned = rotate(
        Point(x=nominal.pick.x - bank.first_pick.x, y=nominal.pick.y - bank.first_pick.y), angle
    )
    error = sim_slot_error(number)
    pick = Point(
        x=bank.first_pick.x + turned.x + dx + error.x, y=bank.first_pick.y + turned.y + dy + error.y
    )
    fid = rotate(Point(x=19.15, y=-4.1 + 3.5), nominal.rotation + angle)
    return pick, Point(x=pick.x + fid.x, y=pick.y + fid.y)


def test_rails_are_found_from_their_end_feeders() -> None:
    """Rails a few millimeters off the profile and a little turned: the end feeders'
    fiducials place every slot between, close enough for slot calibration to find each
    feeder's fiducial at its first look."""
    with rails_client() as client, connect(client) as s:
        service(client).sim_rail_errors = dict(RAIL_ERRORS)
        s.home()
        succeeded(s.wait(s.post("/api/v1/feeders/scan")))
        op = succeeded(s.wait(s.post("/api/v1/feeders/rails/calibrate", {})))
        assert op["message"].startswith("Front rail placed:")
        assert "Back rail placed:" in op["message"]
        rails = {r["bank"]: r for r in client.get("/api/v1/feeders").json()["rails"]}
        front = rails["front"]["calibration"]
        assert front["fitted"] and set(front["points"]) == {"1", "25"}
        # Each end feeder carries its slot's own error (up to 0.5 mm), so over the 378 mm
        # rail the angle can be off by up to about 0.15 degrees.
        assert front["angle"] == pytest.approx(0.4, abs=0.15)
        assert set(rails["back"]["calibration"]["points"]) == {"26", "50"}

        # The slot between, before its own calibration, is within its own small error.
        middle = slot_state(s, "13")
        pick, _ = sim_truth(client, 13)
        assert math.hypot(middle["pick"]["x"] - pick.x, middle["pick"]["y"] - pick.y) < 0.8

        op = succeeded(s.wait(s.post("/api/v1/feeders/calibrate", {})))
        assert op["message"] == "Calibrated 6 slots."
        for number in RAIL_FEEDERS:
            state = slot_state(s, str(number))
            pick, _ = sim_truth(client, number)
            assert (state["pick"]["x"], state["pick"]["y"]) == pytest.approx(
                (pick.x, pick.y), abs=0.05
            ), number

        # Back to the profile's places.
        r = s.delete("/api/v1/feeders/rails/front")
        assert r.status_code == 200
        assert next(x for x in r.json()["rails"] if x["bank"] == "front")["calibration"] is None
        assert slot_state(s, "13")["calibration"] is None


def test_a_12mm_feeder_at_a_rails_end_places_the_rail_as_an_8mm_one_would() -> None:
    """As on a real LumenPnP: slot 1 holds a 12 mm feeder. Its fiducial is where an 8 mm
    feeder's would be (only its pockets lie farther from it), so the rail comes out its
    true length and the slots between are where they are, not up to 2 mm off."""
    with rails_client() as client, connect(client) as s:
        library = client.app.state.ctx.library  # type: ignore[attr-defined]
        add_part(client)
        put_taped(library, Part(id="BIG-12", footprint_id="R0603"), "embossed", 12, 8, 0)
        s.home()
        succeeded(s.wait(s.post("/api/v1/feeders/scan")))
        uuid = slot_state(s, "1")["feeder"]["uuid"]
        s.put(f"/api/v1/feeders/assignments/{uuid}", {"part_id": "BIG-12"})
        succeeded(s.wait(s.post("/api/v1/feeders/rails/calibrate", {"bank_ids": ["front"]})))
        rails = {r["bank"]: r["calibration"] for r in client.get("/api/v1/feeders").json()["rails"]}
        # The end feeders' own errors (up to 0.5 mm) over the 378 mm rail.
        assert rails["front"]["scale"] == pytest.approx(1.0, abs=0.002)
        for number in (13, 25):
            pick, _ = sim_truth(client, number)
            state = slot_state(s, str(number))
            got = (state["pick"]["x"], state["pick"]["y"])
            assert math.hypot(got[0] - pick.x, got[1] - pick.y) < 0.8, (number, got, pick)
        first = slot_state(s, "1")
        pick, _ = sim_truth(client, 1)
        off = rotate(Point(x=0, y=3.5 - 5.5), first["slot"]["rotation"])
        got = (first["pick"]["x"], first["pick"]["y"])
        assert math.hypot(got[0] - pick.x - off.x, got[1] - pick.y - off.y) < 0.8, got


def test_a_rail_far_off_is_found_past_loose_tape() -> None:
    """As on a real machine: the back rail 17 mm across from the profile's place, and
    loose tape lying where the profile puts each end feeder's fiducial. The tape's
    sprocket holes are round and about the fiducial's size, but dark: the search passes
    them by and looks farther across, to the bright copper fiducials."""
    with rails_client() as client, connect(client) as s:
        feeders = service(client)
        feeders.sim_rail_errors = {"back": (0.0, 17.0, 0.0)}
        for number in ("26", "50"):
            expected = feeders._expected_fiducial(feeders.slot(number))  # pyright: ignore[reportPrivateUsage]
            # Along X, its sprocket holes' line through the expected fiducial, a hole on it.
            feeders.sim_loose_tapes.append((expected.x - 6, expected.y - 3.5, 0.0))
        s.home()
        succeeded(s.wait(s.post("/api/v1/feeders/scan")))
        op = succeeded(s.wait(s.post("/api/v1/feeders/rails/calibrate", {"bank_ids": ["back"]})))
        assert op["message"].startswith("Back rail placed:"), op["message"]
        back = next(r for r in client.get("/api/v1/feeders").json()["rails"] if r["bank"] == "back")
        shift = back["calibration"]["shift"]
        assert (shift["x"], shift["y"]) == pytest.approx((0, 17), abs=0.6)
        pick, _ = sim_truth(client, 38)
        middle = slot_state(s, "38")
        assert math.hypot(middle["pick"]["x"] - pick.x, middle["pick"]["y"] - pick.y) < 0.8


def test_a_rail_needs_two_feeders_far_apart(lumen: TestClient) -> None:
    with connect(lumen) as s:
        s.home()
        succeeded(s.wait(s.post("/api/v1/feeders/scan")))  # slots 1-5 and 26
        r = s.post("/api/v1/feeders/rails/calibrate", {"bank_ids": ["front"]})
        assert r.status_code == 409
        assert "put feeders in slot 1 and slot 25" in r.json()["detail"]
        r = s.post("/api/v1/feeders/rails/calibrate", {"bank_ids": ["back"]})
        assert "slot 26 and slot 50" in r.json()["detail"]


def test_the_operator_shows_a_fiducial_the_search_missed() -> None:
    """A rail more than half a slot along from the profile's place: the search will not
    take a fiducial that far along (it could be the next feeder's), so it asks; the
    operator centers the camera on it."""
    with rails_client() as client, connect(client) as s:
        service(client).sim_rail_errors = {"front": (10.0, 0.0, 0.0)}
        s.home()
        succeeded(s.wait(s.post("/api/v1/feeders/scan")))
        op = succeeded(s.wait(s.post("/api/v1/feeders/rails/calibrate", {"bank_ids": ["front"]})))
        assert "No feeder fiducial was found at slot 1, slot 25" in op["message"]
        assert "Fiducial is here" in op["message"]
        assert not client.get("/api/v1/feeders").json()["rails"][0]["calibration"]["fitted"]

        for number in (1, 25):
            _, fid = sim_truth(client, number)
            succeeded(s.move(X=fid.x + 0.7, Y=fid.y - 0.5))  # roughly, by jogging
            op = succeeded(s.wait(s.post(f"/api/v1/feeders/slots/{number}/rail-fiducial")))
        assert op["message"].startswith("Front rail placed: ")
        shift = client.get("/api/v1/feeders").json()["rails"][0]["calibration"]["shift"]
        assert (shift["x"], shift["y"]) == pytest.approx((10, 0), abs=0.6)
        pick, _ = sim_truth(client, 13)
        middle = slot_state(s, "13")
        assert math.hypot(middle["pick"]["x"] - pick.x, middle["pick"]["y"] - pick.y) < 0.8


def test_a_slot_fix_is_kept_with_its_feeder(lumen: TestClient) -> None:
    """A pick location found from a feeder's fiducial is that feeder's: after two feeders
    trade slots, neither slot uses the other's fix until it is found again."""
    with connect(lumen) as s:
        s.home()
        succeeded(s.wait(s.post("/api/v1/feeders/scan")))
        succeeded(s.wait(s.post("/api/v1/feeders/calibrate", {"slot_ids": ["1", "2"]})))
        first = slot_state(s, "1")
        assert first["calibration"]["feeder"] == first["feeder"]["uuid"]

        sim = service(lumen)._sim  # pyright: ignore[reportPrivateUsage]
        assert sim is not None
        sim.feeders[1].uuid, sim.feeders[2].uuid = sim.feeders[2].uuid, sim.feeders[1].uuid
        succeeded(s.wait(s.post("/api/v1/feeders/scan")))
        for slot_id in ("1", "2"):
            state = slot_state(s, slot_id)
            assert state["calibration"] is None
            assert state["pick"] == state["slot"]["pick"]

        succeeded(s.wait(s.post("/api/v1/feeders/calibrate", {"slot_ids": ["1"]})))
        state = slot_state(s, "1")
        want = true_pick(state)
        assert state["calibration"]["feeder"] == state["feeder"]["uuid"]
        assert (state["pick"]["x"], state["pick"]["y"]) == pytest.approx((want.x, want.y), abs=0.05)


def test_calibrating_a_rail_touches_its_end_feeders_for_its_level() -> None:
    """A rail 0.7 mm lower at its first slot than at its last, as on a real LumenPnP: the
    nozzle touches each end feeder's fiducial, from safe Z for the first (no part heights
    are known yet) and near that for the next, for the feeders' noses' heights."""
    with rails_client() as client, connect(client) as s:
        feeders = service(client)
        feeders.sim_rail_heights = {"front": (-0.7, 0.0), "back": (0.0, -0.4)}
        s.home()
        succeeded(s.wait(s.post("/api/v1/feeders/scan")))
        op = succeeded(s.wait(s.post("/api/v1/feeders/rails/calibrate", {})))
        message = op["message"]
        assert "mm per 100 mm higher toward slot 25" in message, message
        assert "mm per 100 mm lower toward slot 50" in message, message
        rails = {r["bank"]: r["calibration"] for r in client.get("/api/v1/feeders").json()["rails"]}
        front, back = rails["front"]["points"], rails["back"]["points"]
        profile = feeders.bank(feeders.slot("1")).pick_height
        assert profile is not None
        # The simulator's noses stand 2 mm above their parts' tops; a sniff finds one
        # within a step or two (it seals a little pressed in).
        assert front["1"]["z"] == pytest.approx(profile + 2.0 - 0.7, abs=0.25)
        assert front["25"]["z"] - front["1"]["z"] == pytest.approx(0.7, abs=0.15)
        assert back["50"]["z"] - back["26"]["z"] == pytest.approx(-0.4, abs=0.15)


def test_a_feeder_nose_that_does_not_seal_leaves_its_height_unknown() -> None:
    """No surface to seal on at slot 25's fiducial: the rail is still placed by its
    fiducials, its height there is not known, and the operator is told."""
    with rails_client() as client, connect(client) as s:
        feeders = service(client)
        s.home()
        succeeded(s.wait(s.post("/api/v1/feeders/scan")))
        touch = feeders._sim_nose_at  # pyright: ignore[reportPrivateUsage]
        far = feeders.slot("25").pick.x

        def nose(x: float, y: float) -> float | None:
            return None if abs(x - far) < 40 else touch(x, y)

        feeders._sim_nose_at = nose  # pyright: ignore[reportPrivateUsage]
        op = succeeded(s.wait(s.post("/api/v1/feeders/rails/calibrate", {"bank_ids": ["front"]})))
        message = op["message"]
        assert message.startswith("Front rail placed:"), message
        assert "did not seal on the fiducial at slot 25" in message, message
        assert "Feeder nose touched at Z" in message, message
        rails = {r["bank"]: r["calibration"] for r in client.get("/api/v1/feeders").json()["rails"]}
        points = rails["front"]["points"]
        assert points["1"]["z"] is not None and points["25"]["z"] is None
