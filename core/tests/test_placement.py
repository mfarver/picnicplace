"""Picking, aligning, and placing single parts, on the simulated LumenPnP.

The simulator knows where every part really is: picked from its pocket where the nozzle
really was, held off-center and turned as it was picked, and left where it was let go.
So these tests check where the part landed, not what the core believes.
"""

import dataclasses
import math
import re
from collections.abc import Iterator
from typing import Any

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from picnicplace.api import create_app
from picnicplace.feeders.photon import Command, Packet
from picnicplace.feeders.service import FeederService
from picnicplace.library import Footprint, Pad, Part, Size
from picnicplace.machine.errors import NoSprocketHolesError
from picnicplace.recorder import VISION_FUNCTIONS
from picnicplace.simparts import PlacedPart
from tests.conftest import Session, connect, fast_config, put_taped


async def no_edges(*args: Any, **kwargs: Any) -> None:
    """No pockets found by their edges either: the tape shows nothing to go by."""
    return None


@pytest.fixture
def lumen() -> Iterator[TestClient]:
    config = fast_config(machine={"profile": "lumenpnp-v4.1", "sim_home_error": (0.3, -0.2)})
    with TestClient(create_app(config)) as c:
        yield c


@pytest.fixture
def lumen_patient() -> Iterator[TestClient]:
    """A LumenPnP whose client may go quiet for longer: training takes many frames."""
    config = fast_config(
        machine={"profile": "lumenpnp-v4.1", "sim_home_error": (0.3, -0.2)},
        presence={"heartbeat_timeout_s": 300.0},
    )
    with TestClient(create_app(config)) as c:
        yield c


def feeders(client: TestClient) -> FeederService:
    return client.app.state.ctx.feeders  # type: ignore[attr-defined,no-any-return]


def placed(client: TestClient) -> list[PlacedPart]:
    parts = feeders(client).sim_parts
    assert parts is not None
    return parts.placed


def ok(op: dict[str, Any]) -> dict[str, Any]:
    assert op["status"] == "succeeded", op
    return op


def set_up(
    client: TestClient, s: Session, slots: tuple[str, ...] = ("1", "2"), calibrate: bool = True
) -> None:
    library = client.app.state.ctx.library  # type: ignore[attr-defined]
    library.put_footprint(
        Footprint(
            id="R0805",
            body=Size(x=2.0, y=1.25),
            pads=[
                Pad(name="1", x=-0.95, y=0, width=0.9, height=1.35),
                Pad(name="2", x=0.95, y=0, width=0.9, height=1.35),
            ],
        )
    )
    put_taped(library, Part(id="RC0805-1K", footprint_id="R0805", height=0.5), "paper", 8, 4, 90)
    s.home()
    ok(s.wait(s.post("/api/v1/feeders/scan")))
    state = s.client.get("/api/v1/feeders").json()
    for slot in state["slots"]:
        if slot["slot"]["id"] in slots:
            uuid = slot["feeder"]["uuid"]
            r = s.put(f"/api/v1/feeders/assignments/{uuid}", {"part_id": "RC0805-1K"})
            assert r.status_code == 200, r.json()
    if calibrate:
        ok(s.wait(s.post("/api/v1/feeders/calibrate", {"slot_ids": list(slots)})))


def angle_error(a: float, b: float, period: float = 180.0) -> float:
    """Difference of two part angles; a two-pad part looks the same turned 180 degrees."""
    d = math.fmod(a - b, period)
    return min(abs(d), period - abs(d))


def test_pick_align_place_step_by_step(lumen: TestClient) -> None:
    with connect(lumen) as s:
        set_up(lumen, s)
        op = ok(s.wait(s.post("/api/v1/placement/pick", {"slot_id": "1", "nozzle_id": "N1"})))
        assert "N1 picked RC0805-1K from Slot 1" in op["message"]
        load = lumen.get("/api/v1/placement").json()["loads"][0]
        assert load["nozzle"] == "N1" and load["alignment"] is None

        op = ok(s.wait(s.post("/api/v1/placement/align", {"nozzle_id": "N1"})))
        assert "check the part" not in op["message"], op["message"]
        load = lumen.get("/api/v1/placement").json()["loads"][0]
        assert load["alignment"] is not None

        target = {"nozzle_id": "N1", "x": 300.0, "y": 250.0, "rotation": 45.0}
        ok(s.wait(s.post("/api/v1/placement/place", target)))
        assert lumen.get("/api/v1/placement").json()["loads"] == []
        part = placed(lumen)[-1]
        assert (part.x, part.y) == pytest.approx((300.0, 250.0), abs=0.05)
        assert angle_error(part.angle, 45.0) < 0.5


@pytest.mark.parametrize("correction", ["top", "off"])
def test_the_tape_advances_while_the_head_travels_to_the_feeder(
    lumen: TestClient, correction: str
) -> None:
    """A pick from across the machine has the feeder advance its tape while the head
    travels to it, rather than before it sets off: the feeder moves its tape by itself.
    The camera looks, or the nozzle goes down, only once the tape has moved: the part
    comes from the fed pocket."""
    with connect(lumen) as s:
        set_up(lumen, s)
        machine = lumen.app.state.ctx.machine  # type: ignore[attr-defined]
        sim = feeders(lumen)._sim  # type: ignore[attr-defined]
        assert sim is not None
        slot = feeders(lumen).slot("1")
        pick = feeders(lumen).pick(slot)
        s.move(X=300.0, Y=250.0)
        away = math.hypot(
            *(machine.camera_position().x - pick.x, machine.camera_position().y - pick.y)
        )
        assert away > 100

        # Where the head is each time the core asks the feeder whether it has finished.
        polls: list[float] = []
        answer = sim.handle

        def spy(raw: bytes) -> bytes | None:
            if Packet.decode(raw).payload[:1] == bytes([Command.MOVE_FEED_STATUS]):
                here = machine.camera_position()
                polls.append(math.hypot(here.x - start.x, here.y - start.y))
            return answer(raw)

        start = machine.camera_position()
        sim.handle = spy
        body = {"slot_id": "1", "nozzle_id": "N1", "pick_correction": correction}
        op = ok(s.wait(s.post("/api/v1/placement/pick", body)))
        assert "N1 picked RC0805-1K from Slot 1" in op["message"], op["message"]
        # The head was on its way while the tape moved, not waiting where it started.
        assert polls and max(polls) > 1.0, polls

        # The part came from the fed pocket: it is placed where it is sent.
        target = {"nozzle_id": "N1", "x": 300.0, "y": 250.0, "rotation": 0.0}
        ok(s.wait(s.post("/api/v1/placement/align", {"nozzle_id": "N1"})))
        ok(s.wait(s.post("/api/v1/placement/place", target)))
        part = placed(lumen)[-1]
        assert (part.x, part.y) == pytest.approx((300.0, 250.0), abs=0.05)


def test_pick_and_place_with_the_other_nozzle(lumen: TestClient) -> None:
    with connect(lumen) as s:
        set_up(lumen, s)
        body = {"slot_id": "2", "nozzle_id": "N2", "x": 260.0, "y": 230.0, "rotation": -30.0}
        op = ok(s.wait(s.post("/api/v1/placement/pick-and-place", body)))
        assert "N2 placed its part at (260.000, 230.000)" in op["message"]
        part = placed(lumen)[-1]
        assert (part.x, part.y) == pytest.approx((260.0, 230.0), abs=0.05)
        assert angle_error(part.angle, -30.0) < 0.5


def test_alignment_corrects_an_off_center_pick(lumen: TestClient) -> None:
    """Picked blind from an uncalibrated slot, the part sits about 0.45 mm off the nozzle
    (the simulator's error for slot 3); bottom vision must find and remove that."""
    with connect(lumen) as s:
        set_up(lumen, s, slots=("3",), calibrate=False)
        pick = {"slot_id": "3", "nozzle_id": "N1", "feed": False, "pick_correction": "off"}
        ok(s.wait(s.post("/api/v1/placement/pick", pick)))
        op = ok(s.wait(s.post("/api/v1/placement/align", {"nozzle_id": "N1"})))
        alignment = lumen.get("/api/v1/placement").json()["loads"][0]["alignment"]
        assert math.hypot(alignment["dx"], alignment["dy"]) == pytest.approx(0.447, abs=0.05)
        assert "0.4" in op["message"]
        target = {"nozzle_id": "N1", "x": 150.0, "y": 280.0, "rotation": 180.0}
        ok(s.wait(s.post("/api/v1/placement/place", target)))
        part = placed(lumen)[-1]
        assert (part.x, part.y) == pytest.approx((150.0, 280.0), abs=0.05)
        assert angle_error(part.angle, 180.0) < 0.5


def test_alignment_with_a_turned_bottom_camera() -> None:
    """A real LumenPnP's bottom camera was mounted turned a quarter turn, and saw 3.7 times
    the profile's field of view. Calibrating it measures both; bottom vision then undoes
    the turn, so the off-center pick is still found and removed the right way."""
    config = fast_config(
        machine={
            "profile": "lumenpnp-v4.1",
            "sim_home_error": (0.3, -0.2),
            "sim_bottom_camera_turn": 90.0,
            "sim_bottom_camera_scale": 3.7,
        },
        presence={"heartbeat_timeout_s": 300.0},
    )
    with TestClient(create_app(config)) as client, connect(client) as s:
        set_up(client, s, slots=("3",), calibrate=False)
        op = ok(s.wait(s.post("/api/v1/machine/bottom-camera", {})))
        assert "image turned +90" in op["message"] or "image turned 90" in op["message"], op
        bottom = next(
            c
            for c in client.get("/api/v1/machine/description").json()["cameras"]
            if c["looking"] == "up"
        )
        assert bottom["image_rotation"] == pytest.approx(90.0, abs=0.5)

        pick = {"slot_id": "3", "nozzle_id": "N1", "feed": False, "pick_correction": "off"}
        ok(s.wait(s.post("/api/v1/placement/pick", pick)))
        ok(s.wait(s.post("/api/v1/placement/align", {"nozzle_id": "N1"})))
        alignment = client.get("/api/v1/placement").json()["loads"][0]["alignment"]
        assert math.hypot(alignment["dx"], alignment["dy"]) == pytest.approx(0.447, abs=0.08)
        target = {"nozzle_id": "N1", "x": 150.0, "y": 280.0, "rotation": 30.0}
        ok(s.wait(s.post("/api/v1/placement/place", target)))
        part = placed(client)[-1]
        assert (part.x, part.y) == pytest.approx((150.0, 280.0), abs=0.08)
        assert angle_error(part.angle, 30.0) < 1.0


def test_alignment_with_a_flipped_bottom_camera() -> None:
    """A real LumenPnP's bottom camera picture is flipped (flip_y) to show the machine as
    from above, not mirrored as from below. Taken for a mirrored one, its X seemed turned
    180 degrees and its Y not at all, and calibrating it found a turn of +89.7 degrees:
    the pads were looked for a quarter turn off. Calibrating now finds it flipped and not
    turned, and the part is found and placed."""
    config = fast_config(
        machine={
            "profile": "lumenpnp-v4.1",
            "sim_home_error": (0.3, -0.2),
            "sim_bottom_camera_flipped": True,
        },
        presence={"heartbeat_timeout_s": 300.0},
    )
    with TestClient(create_app(config)) as client, connect(client) as s:
        set_up(client, s, slots=("3",), calibrate=False)
        op = ok(s.wait(s.post("/api/v1/machine/bottom-camera", {})))
        assert "flipped to show the machine as from above" in op["message"], op
        assert "Measured with Left nozzle," in op["message"], op
        bottom = next(
            c
            for c in client.get("/api/v1/machine/description").json()["cameras"]
            if c["looking"] == "up"
        )
        assert bottom["image_rotation"] == pytest.approx(0.0, abs=0.5)
        assert bottom["image_mirrored"] is False

        pick = {"slot_id": "3", "nozzle_id": "N1", "feed": False, "pick_correction": "off"}
        ok(s.wait(s.post("/api/v1/placement/pick", pick)))
        ok(s.wait(s.post("/api/v1/placement/align", {"nozzle_id": "N1"})))
        alignment = client.get("/api/v1/placement").json()["loads"][0]["alignment"]
        assert math.hypot(alignment["dx"], alignment["dy"]) == pytest.approx(0.447, abs=0.08)
        target = {"nozzle_id": "N1", "x": 150.0, "y": 280.0, "rotation": 30.0}
        ok(s.wait(s.post("/api/v1/placement/place", target)))
        part = placed(client)[-1]
        assert (part.x, part.y) == pytest.approx((150.0, 280.0), abs=0.08)
        assert angle_error(part.angle, 30.0) < 1.0


def test_a_washed_out_part_is_found_by_its_outline() -> None:
    """As on a real LumenPnP at full white: the bottom camera's picture is flipped, and
    the part's tin and white underside are one overexposed rectangle, with no metal to
    fit its pads to. Its outline is its body's: it is found, turned and placed by that."""
    config = fast_config(
        machine={
            "profile": "lumenpnp-v4.1",
            "sim_bottom_camera_flipped": True,
            "sim_bottom_washed_out": True,
        },
        presence={"heartbeat_timeout_s": 300.0},
    )
    with TestClient(create_app(config)) as client, connect(client) as s:
        set_up(client, s, slots=("3",), calibrate=False)
        ok(s.wait(s.post("/api/v1/machine/bottom-camera", {})))
        pick = {"slot_id": "3", "nozzle_id": "N1", "feed": False, "pick_correction": "off"}
        ok(s.wait(s.post("/api/v1/placement/pick", pick)))
        op = ok(s.wait(s.post("/api/v1/placement/align", {"nozzle_id": "N1"})))
        assert "Found by its body's outline." in op["message"], op["message"]
        target = {"nozzle_id": "N1", "x": 150.0, "y": 280.0, "rotation": 30.0}
        ok(s.wait(s.post("/api/v1/placement/place", target)))
        part = placed(client)[-1]
        assert (part.x, part.y) == pytest.approx((150.0, 280.0), abs=0.08)
        assert angle_error(part.angle, 30.0) < 1.0


@pytest.mark.parametrize("turned", [0.0, 180.0])
def test_a_sot23_is_placed_the_right_way_round(turned: float) -> None:
    """A SOT-23's body looks the same turned 180 degrees; its pads, one on one side and
    two on the other, do not. With its reel's parts turned half way from what the library
    says, the pads show it, the message says so, and it is still placed the right way."""
    config = fast_config(
        machine={"profile": "lumenpnp-v4.1", "sim_parts_turned": {"3": turned}},
        presence={"heartbeat_timeout_s": 300.0},
    )
    with TestClient(create_app(config)) as client, connect(client) as s:
        library = client.app.state.ctx.library  # type: ignore[attr-defined]
        library.put_footprint(
            Footprint(
                id="SOT-23-T",
                body=Size(x=2.9, y=1.3),
                pads=[
                    Pad(name="1", x=-0.95, y=-1.1, width=0.6, height=0.8),
                    Pad(name="2", x=0.95, y=-1.1, width=0.6, height=0.8),
                    Pad(name="3", x=0.0, y=1.1, width=0.6, height=0.8),
                ],
            )
        )
        part = Part(id="SOT23-PART", footprint_id="SOT-23-T", height=1.0)
        put_taped(library, part, "embossed", 8, 4, 90)
        set_up(client, s, slots=("3",))
        uuid = next(
            slot["feeder"]["uuid"]
            for slot in s.client.get("/api/v1/feeders").json()["slots"]
            if slot["slot"]["id"] == "3"
        )
        r = s.put(f"/api/v1/feeders/assignments/{uuid}", {"part_id": "SOT23-PART"})
        assert r.status_code == 200, r.json()
        pick = {"slot_id": "3", "nozzle_id": "N1", "pick_correction": "off"}
        ok(s.wait(s.post("/api/v1/placement/pick", pick)))
        op = ok(s.wait(s.post("/api/v1/placement/align", {"nozzle_id": "N1"})))
        assert ("turned about 180 degrees" in op["message"]) == (turned == 180), op["message"]
        target = {"nozzle_id": "N1", "x": 200.0, "y": 260.0, "rotation": 30.0}
        ok(s.wait(s.post("/api/v1/placement/place", target)))
        landed = placed(client)[-1]
        assert (landed.x, landed.y) == pytest.approx((200.0, 260.0), abs=0.05)
        assert angle_error(landed.angle, 30.0, 360.0) < 0.5


def test_bottom_vision_sets_the_configured_light() -> None:
    """The config gives the bottom camera's ring light a warmer white: aligning sets it
    so, and the part is still found."""
    blue = {"red": 255, "green": 255, "blue": 200, "brightness": 255}
    config = fast_config(
        machine={"profile": "lumenpnp-v4.1"},
        cameras={"top": {"source": "synthetic"}, "bottom": {"source": "synthetic", "light": blue}},
        presence={"heartbeat_timeout_s": 300.0},
    )
    with TestClient(create_app(config)) as client, connect(client) as s:
        set_up(client, s, slots=("3",))
        pick = {"slot_id": "3", "nozzle_id": "N1", "feed": False, "pick_correction": "off"}
        ok(s.wait(s.post("/api/v1/placement/pick", pick)))
        ok(s.wait(s.post("/api/v1/placement/align", {"nozzle_id": "N1"})))
        assert s.state()["lights"]["light_bottom"] == blue


def test_a_part_whose_leads_are_off_its_center_lands_on_them(lumen: TestClient) -> None:
    """Three leads 0.8 mm to one side of the body's center, as on a connector, in a tape
    on a rail turned 2 degrees: bottom vision fits the footprint's pads, finds the turn,
    and the part's origin, not its leads' middle, goes where it is sent."""
    feeders(lumen).sim_rail_errors = {"front": (0.0, 0.0, 2.0), "back": (0.0, 0.0, 2.0)}
    with connect(lumen) as s:
        library = lumen.app.state.ctx.library  # type: ignore[attr-defined]
        library.put_footprint(
            Footprint(
                id="LEADS3",
                body=Size(x=3.0, y=1.4),
                pads=[
                    Pad(name=str(i + 1), x=x, y=0.8, width=0.5, height=1.0)
                    for i, x in enumerate((-1.0, 0.0, 1.0))
                ],
            )
        )
        part = Part(id="LEADS3-PART", footprint_id="LEADS3", height=1.0)
        put_taped(library, part, "paper", 8, 4, 90)
        set_up(lumen, s, slots=("3",))
        uuid = next(
            slot["feeder"]["uuid"]
            for slot in s.client.get("/api/v1/feeders").json()["slots"]
            if slot["slot"]["id"] == "3"
        )
        r = s.put(f"/api/v1/feeders/assignments/{uuid}", {"part_id": "LEADS3-PART"})
        assert r.status_code == 200, r.json()
        pick = {"slot_id": "3", "nozzle_id": "N1", "pick_correction": "off"}
        ok(s.wait(s.post("/api/v1/placement/pick", pick)))
        op = ok(s.wait(s.post("/api/v1/placement/align", {"nozzle_id": "N1"})))
        assert "pads" not in op["message"], op["message"]
        turned = re.search(r"turned ([-+]\d+\.\d) degrees", op["message"])
        assert turned is not None, op["message"]
        assert float(turned[1]) == pytest.approx(2.0, abs=0.3)
        target = {"nozzle_id": "N1", "x": 200.0, "y": 260.0, "rotation": 30.0}
        ok(s.wait(s.post("/api/v1/placement/place", target)))
        landed = placed(lumen)[-1]
        assert (landed.x, landed.y) == pytest.approx((200.0, 260.0), abs=0.05)
        # Three leads in a row look alike turned 180 degrees; the body does not.
        assert angle_error(landed.angle, 30.0, 360.0) < 0.5


def test_an_empty_pocket_is_fed_past_once(lumen: TestClient) -> None:
    """Paper tape, and a part whose body the library knows: the top camera sees the pick
    pocket empty before a nozzle goes down to it, and the pick feeds once, looks again,
    and takes the part in the next pocket."""
    with connect(lumen) as s:
        set_up(lumen, s)
        pick = {"slot_id": "1", "nozzle_id": "N1", "feed": False, "pick_correction": "top"}
        ok(s.wait(s.post("/api/v1/placement/pick", pick)))
        # The same pocket again without feeding: it is empty, so the pick feeds on.
        again = {"slot_id": "1", "nozzle_id": "N2", "feed": False, "pick_correction": "top"}
        op = ok(s.wait(s.post("/api/v1/placement/pick", again)))
        assert op["message"].startswith(
            "N2 picked RC0805-1K from Slot 1 (fed once past an empty pocket) (pocket "
        ), op
        parts = feeders(lumen).sim_parts
        assert parts is not None
        assert sorted(parts.held) == ["N1", "N2"]


def test_a_pocket_seen_empty_twice_is_tried_anyway(lumen: TestClient) -> None:
    """The pocket fed to after an empty one looks empty too. A gray capacitor in paper
    tape looks just like an empty pocket to the top camera (on a real LumenPnP, 0.02 to
    0.04 of it dark, against 0.95 for a black resistor), so the nozzle goes down anyway and
    the vacuum tells: here the pockets really are empty, and the pick comes up empty."""
    with connect(lumen) as s:
        set_up(lumen, s)
        pick = {"slot_id": "1", "nozzle_id": "N1", "feed": False, "pick_correction": "top"}
        ok(s.wait(s.post("/api/v1/placement/pick", pick)))
        # The pocket just emptied, then one more empty one after it.
        feeders(lumen).sim_empty_pockets["1"] = 2
        again = {"slot_id": "1", "nozzle_id": "N2", "feed": False, "pick_correction": "top"}
        op = s.wait(s.post("/api/v1/placement/pick", again))
        assert op["status"] == "failed"
        assert op["error"].startswith("N2 picked nothing from Slot 1"), op
        loads = lumen.get("/api/v1/placement").json()["loads"]
        assert [x["nozzle"] for x in loads] == ["N1"]


def test_tape_whose_sprocket_holes_cannot_be_seen_is_picked_where_the_setup_says(
    lumen: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Black tape over a dark holder, or holes with a feeder's sprocket teeth in them: the
    top camera finds no holes, and the pick goes where the feeder's setup says, the bottom
    camera finding the part on the nozzle as for every pick."""
    with connect(lumen) as s:
        set_up(lumen, s)
        machine = lumen.app.state.ctx.machine  # type: ignore[attr-defined]

        async def no_circles(*args: Any, **kwargs: Any) -> list[Any]:
            return []

        monkeypatch.setattr(machine, "locate_circles", no_circles)
        monkeypatch.setattr(machine, "locate_rims", no_circles)
        feeders = lumen.app.state.ctx.feeders  # type: ignore[attr-defined]
        monkeypatch.setattr(feeders, "_holes_by_rhythm", no_circles)
        monkeypatch.setattr(feeders, "_holes_by_shape", no_circles)
        monkeypatch.setattr(feeders, "_pocket_by_edges", no_edges)
        body = {
            "slot_id": "1",
            "nozzle_id": "N1",
            "x": 200.0,
            "y": 260.0,
            "rotation": 0.0,
            "pick_correction": "top",
        }
        op = ok(s.wait(s.post("/api/v1/placement/pick-and-place", body)))
        assert "no sprocket holes seen: picked where the feeder's setup says" in op["message"]
        landed = placed(lumen)[-1]
        assert (landed.x, landed.y) == pytest.approx((200.0, 260.0), abs=0.05)


@pytest.mark.parametrize(
    ("blind", "feeds", "said"),
    [
        (0, 2, "off the pick location) (pocket "),
        (1, 3, "(fed once more to see a pocket) (pocket "),
        (2, 4, "(fed 2 times more to see a pocket) (pocket "),
        (99, 4, "(no pocket seen: picked where the feeder's setup says)"),
    ],
)
def test_a_pocket_not_seen_after_feeding_on_is_looked_for_again(
    lumen: TestClient, monkeypatch: pytest.MonkeyPatch, blind: int, feeds: int, said: str
) -> None:
    """A version 2 feeder stops its tape off the pick location, and after feeding on the
    camera sees no pocket (on a real LumenPnP this paused the run, though the part was
    0.5 mm from the pick location). It feeds and looks again, twice at most, then picks
    where the setup says rather than stop."""
    with connect(lumen) as s:
        set_up(lumen, s)
        service = feeders(lumen)
        real_look, real_feed = service.locate_pocket, service.feed
        looks: list[bool] = []
        fed: list[float | None] = []

        async def look(slot: Any) -> Any:
            check = await real_look(slot)
            looks.append(True)
            if len(looks) == 1:
                # A whole pocket short, so that feeding on leaves the simulated tape right.
                return check.model_copy(update={"holes": 0, "along": -4.0})
            if len(looks) <= 1 + blind:
                raise NoSprocketHolesError("Slot 1: no sprocket holes found")
            return check

        async def feed(slot: Any, distance: float | None = None, **kwargs: Any) -> Any:
            fed.append(distance)
            return await real_feed(slot, distance, **kwargs)

        monkeypatch.setattr(service, "locate_pocket", look)
        monkeypatch.setattr(service, "feed", feed)
        pick = {"slot_id": "1", "nozzle_id": "N1", "pick_correction": "top"}
        op = ok(s.wait(s.post("/api/v1/placement/pick", pick)))
        assert "fed 4 mm more" in op["message"] and said in op["message"], op["message"]
        assert len(fed) == feeds, fed
        parts = service.sim_parts
        assert parts is not None and sorted(parts.held) == ["N1"] and parts.crashes == []


def test_picking_from_an_empty_pocket_fails(lumen: TestClient) -> None:
    with connect(lumen) as s:
        set_up(lumen, s)
        pick = {"slot_id": "1", "nozzle_id": "N1", "feed": False, "pick_correction": "off"}
        ok(s.wait(s.post("/api/v1/placement/pick", pick)))
        # The same pocket again, without feeding or looking: nothing there.
        again = {"slot_id": "1", "nozzle_id": "N2", "feed": False, "pick_correction": "off"}
        op = s.wait(s.post("/api/v1/placement/pick", again))
        assert op["status"] == "failed"
        assert "N2 picked nothing from Slot 1" in op["error"]
        # The part top found on the first pick is forgotten, to be found again.
        assert feeders(lumen).part_top("1") is None
        # N1 still holds its part, so it cannot pick another.
        r = s.post("/api/v1/placement/pick", pick)
        assert r.status_code == 409
        assert "already holds a part" in r.json()["detail"]


def test_a_part_lost_on_the_way_up_is_a_mispick() -> None:
    """N1 seals on its next two parts but drops each as it lifts. Just after the lift the
    vacuum still reads the seal: each pick waits for it to settle, and fails, both going
    straight to the part's known top and finding it by touch. The third pick holds."""
    config = fast_config(machine={"profile": "lumenpnp-v4.1", "sim_drops_on_lift": {"N1": 2}})
    with TestClient(create_app(config)) as client, connect(client) as s:
        set_up(client, s)
        parts = feeders(client).sim_parts
        assert parts is not None
        # N2 finds the part's top by touch, so N1's first pick goes straight to it.
        ok(s.wait(s.post("/api/v1/placement/pick", {"slot_id": "1", "nozzle_id": "N2"})))
        pick = {"slot_id": "1", "nozzle_id": "N1"}
        op = s.wait(s.post("/api/v1/placement/pick", pick))
        assert op["status"] == "failed", op
        assert "N1 picked nothing from Slot 1" in op["error"]
        assert "N1" not in parts.held

        # The top is forgotten after a miss: found by touch again, and lost again.
        op = s.wait(s.post("/api/v1/placement/pick", pick))
        assert op["status"] == "failed", op
        assert "N1 sealed at Z" in op["error"] and "lifted nothing" in op["error"]
        assert "N1" not in parts.held
        loads = client.get("/api/v1/placement").json()["loads"]
        assert [load["nozzle"] for load in loads] == ["N2"]

        ok(s.wait(s.post("/api/v1/placement/pick", pick)))
        assert sorted(parts.held) == ["N1", "N2"]


def test_the_first_pick_finds_the_parts_top_by_touch() -> None:
    """The parts in the feeders sit 0.4 mm lower than the profile's pick height, too low
    for a pick there to reach them. The first pick from a feeder steps down onto its part
    until the vacuum seals and keeps that height with the feeder; later picks go straight
    to it, with either nozzle."""
    config = fast_config(machine={"profile": "lumenpnp-v4.1", "sim_part_height_error": -0.4})
    with TestClient(create_app(config)) as client, connect(client) as s:
        set_up(client, s)
        f = feeders(client)
        expected = f.bank(f.slot("1")).pick_height
        assert expected is not None
        op = ok(s.wait(s.post("/api/v1/placement/pick", {"slot_id": "1", "nozzle_id": "N1"})))
        # The simulated vacuum takes a part from 0.25 mm above it.
        assert "found the part's top at" in op["message"], op["message"]
        assert "by touch, -0.20 mm" in op["message"], op["message"]
        assert f.part_top("1") == pytest.approx(expected - 0.2)

        op = ok(s.wait(s.post("/api/v1/placement/pick", {"slot_id": "1", "nozzle_id": "N2"})))
        assert "by touch" not in op["message"]
        parts = f.sim_parts
        assert parts is not None and parts.crashes == []
        assert sorted(parts.held) == ["N1", "N2"]


@pytest.mark.parametrize(("setting", "press"), [(None, 0.3), (0.1, 0.1), (0.0, 0.0)])
def test_later_picks_go_below_the_top_found_by_touch(
    setting: float | None, press: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A part can jump up to a tip feeling slowly for it, so its top is found high. The next
    pick goes a little below that (the profile's 0.3 mm, or the config's), and the height
    kept stays as found, so picks do not creep down."""
    machine: dict[str, Any] = {"profile": "lumenpnp-v4.1", "sim_part_height_error": -0.4}
    if setting is not None:
        machine["pick_press"] = setting
    with TestClient(create_app(fast_config(machine=machine))) as client, connect(client) as s:
        set_up(client, s)
        f = feeders(client)
        ok(s.wait(s.post("/api/v1/placement/pick", {"slot_id": "1", "nozzle_id": "N1"})))
        top = f.part_top("1")
        assert top is not None

        service = client.app.state.ctx.machine  # type: ignore[attr-defined]
        lower = service.lower_nozzle
        heights: list[float] = []

        async def watched(nozzle: Any, height: float, speed: float | None = None) -> None:
            heights.append(height)
            await lower(nozzle, height, speed)

        monkeypatch.setattr(service, "lower_nozzle", watched)
        ok(s.wait(s.post("/api/v1/placement/pick", {"slot_id": "1", "nozzle_id": "N2"})))
        assert heights == [pytest.approx(top - press)]
        assert f.part_top("1") == top
        parts = f.sim_parts
        assert parts is not None and parts.crashes == []
        assert sorted(parts.held) == ["N1", "N2"]


def test_without_sniffing_a_low_part_is_missed() -> None:
    config = fast_config(
        machine={
            "profile": "lumenpnp-v4.1",
            "sim_part_height_error": -0.4,
            "sniff_heights": False,
        }
    )
    with TestClient(create_app(config)) as client, connect(client) as s:
        set_up(client, s)
        op = s.wait(s.post("/api/v1/placement/pick", {"slot_id": "1", "nozzle_id": "N1"}))
        assert op["status"] == "failed" and "picked nothing" in op["error"]
        assert feeders(client).part_top("1") is None


def test_place_needs_alignment_and_discard_needs_a_bin(lumen: TestClient) -> None:
    with connect(lumen) as s:
        set_up(lumen, s)
        ok(s.wait(s.post("/api/v1/placement/pick", {"slot_id": "1", "nozzle_id": "N1"})))
        r = s.post("/api/v1/placement/place", {"nozzle_id": "N1", "x": 300, "y": 250})
        assert r.status_code == 409 and "align the part" in r.json()["detail"]
        r = s.post("/api/v1/placement/discard", {"nozzle_id": "N1"})
        assert r.status_code == 409 and "no discard location" in r.json()["detail"]


def test_captures_are_saved_with_the_machine_state(lumen: TestClient) -> None:
    with connect(lumen) as s:
        s.home()
        r = s.post("/api/v1/cameras/captures", {"label": "datum, light off"})
        assert r.status_code == 200, r.json()
        saved = r.json()
        assert {c["camera"] for c in saved} == {"top", "bottom"}
        top = next(c for c in saved if c["camera"] == "top")
        assert top["label"] == "datum, light off" and top["homed"]
        assert top["position"]["X"] == pytest.approx(217.0, abs=0.05)
        assert top["id"].endswith("-top-datum-light-off")
        listed = lumen.get("/api/v1/cameras/captures").json()
        assert {c["id"] for c in listed} >= {c["id"] for c in saved}
        image = lumen.get(f"/api/v1/cameras/captures/{top['id']}.png")
        assert image.status_code == 200
        assert image.content[:8] == b"\x89PNG\r\n\x1a\n"
        assert lumen.get("/api/v1/cameras/captures/../../etc/passwd.png").status_code == 404


def test_a_part_still_on_the_nozzle_after_placing_is_caught() -> None:
    """The part stuck to the tip when its suction went off. The part-off check turns
    suction on again in the air and judges the vacuum once it has settled: its first
    readings, before the pump has pulled anything, say no part whatever is there."""
    config = fast_config(
        machine={"profile": "lumenpnp-v4.1", "sim_sticks_on_release": {"N1": 1}},
        presence={"heartbeat_timeout_s": 300.0},
    )
    with TestClient(create_app(config)) as client, connect(client) as s:
        set_up(client, s, slots=("3",))
        pick = {"slot_id": "3", "nozzle_id": "N1", "feed": False, "pick_correction": "off"}
        ok(s.wait(s.post("/api/v1/placement/pick", pick)))
        ok(s.wait(s.post("/api/v1/placement/align", {"nozzle_id": "N1"})))
        target = {"nozzle_id": "N1", "x": 150.0, "y": 280.0, "rotation": 0.0}
        op = s.wait(s.post("/api/v1/placement/place", target))
        assert op["status"] == "failed" and "still on N1" in op["error"], op
        # Still known to be held: it can be discarded, and lets go this time.
        loads = s.client.get("/api/v1/placement").json()["loads"]
        assert [load["nozzle"] for load in loads] == ["N1"]


def _with_bin(sticks: int, z: float | None = None) -> Any:
    """A LumenPnP v4.1 with a discard bin, whose N1 keeps its next ``sticks`` parts when
    its suction goes off."""
    bin_: dict[str, Any] = {
        "id": "discard",
        "label": "Discard",
        "kind": "discard",
        "position": {"x": 150.0, "y": 110.0},
    }
    if z is not None:
        bin_["z"] = z
    return fast_config(
        machine={
            "profile": "lumenpnp-v4.1",
            "locations": [bin_],
            "sim_sticks_on_release": {"N1": sticks},
        },
        presence={"heartbeat_timeout_s": 300.0},
    )


def _pick_and_discard(client: TestClient, s: Session) -> dict[str, Any]:
    set_up(client, s, slots=("3",))
    pick = {"slot_id": "3", "nozzle_id": "N1", "feed": False, "pick_correction": "off"}
    ok(s.wait(s.post("/api/v1/placement/pick", pick)))
    return s.wait(s.post("/api/v1/placement/discard", {"nozzle_id": "N1"}))


def test_a_part_that_sticks_on_discard_is_let_go_again() -> None:
    """On a real LumenPnP an 0603 stayed on an N045 tip through three discards, each said
    to be done. A discard checks the part left, as a placement does, and lets go again."""
    with TestClient(create_app(_with_bin(sticks=1))) as client, connect(client) as s:
        op = ok(_pick_and_discard(client, s))
        assert op["message"] == "N1: dropped its part in the discard. It let go once shaken."
        assert client.get("/api/v1/placement").json()["loads"] == []
        sim = feeders(client).sim_parts
        assert sim is not None and "N1" not in sim.held


def test_a_part_that_will_not_leave_on_discard_is_left_for_the_operator() -> None:
    """Taken down into the bin first, and raised out of it before asking for help."""
    with TestClient(create_app(_with_bin(sticks=2, z=-20.0))) as client, connect(client) as s:
        op = _pick_and_discard(client, s)
        assert op["status"] == "failed", op
        assert op["error"] == (
            "the part is still on N1 after 2 tries at dropping it in the discard: take it "
            "off the tip by hand and click Part removed"
        )
        assert s.state()["position"]["Z"] == pytest.approx(0.0, abs=0.01)
        # Still known to be held: a pick on N1 is refused until it is taken off.
        loads = client.get("/api/v1/placement").json()["loads"]
        assert [load["nozzle"] for load in loads] == ["N1"]
        pick = {"slot_id": "3", "nozzle_id": "N1", "feed": False, "pick_correction": "off"}
        r = s.post("/api/v1/placement/pick", pick)
        assert r.status_code == 409 and "already holds a part" in r.json()["detail"]
        ok(s.wait(s.post("/api/v1/placement/release", {"nozzle_id": "N1"})))
        assert client.get("/api/v1/placement").json()["loads"] == []


@pytest.mark.parametrize("z", [None, -20.0])
def test_a_discard_bin_with_a_height_is_dropped_into_from_just_above(z: float | None) -> None:
    """With no height for the bin, a part is let go from travel height; given one, the
    nozzle takes the part down to just above the bin first (its bottom 2 mm above)."""
    with TestClient(create_app(_with_bin(sticks=0, z=z))) as client, connect(client) as s:
        machine = client.app.state.ctx.machine  # type: ignore[attr-defined]
        lowered: list[float] = []
        lower = machine.lower_nozzle

        async def recording(nozzle: Any, height: float, *args: Any, **kwargs: Any) -> Any:
            lowered.append(height)
            return await lower(nozzle, height, *args, **kwargs)

        set_up(client, s, slots=("3",))
        pick = {"slot_id": "3", "nozzle_id": "N1", "feed": False, "pick_correction": "off"}
        ok(s.wait(s.post("/api/v1/placement/pick", pick)))
        machine.lower_nozzle = recording
        ok(s.wait(s.post("/api/v1/placement/discard", {"nozzle_id": "N1"})))
        # RC0805-1K is 0.5 mm high.
        assert lowered == ([] if z is None else [pytest.approx(-20.0 + 0.5 + 2.0)])


def test_a_part_is_looked_at_again_after_its_turn_over_the_camera() -> None:
    """The reel's parts sit 12 degrees turned in their tape, and the left nozzle's tip is
    bent 0.5 mm off its axis, not yet measured. The bottom camera finds the part turned;
    the nozzle turns it the 12 degrees while still over the camera, and it is looked at
    again before it is placed. (The simulator's turns are exact, so the first look would
    have done here too; a real axis's backlash, or a part slipping as it turns, would
    not be caught without the second.)"""
    config = fast_config(
        machine={
            "profile": "lumenpnp-v4.1",
            "sim_parts_turned": {"2": 12.0},
            "sim_nozzle_runout": {"N1": (0.5, 0.0)},
        },
        presence={"heartbeat_timeout_s": 300.0},
    )
    with TestClient(create_app(config)) as client, connect(client) as s:
        set_up(client, s, slots=("2",))
        body = {
            "slot_id": "2",
            "nozzle_id": "N1",
            "x": 200.0,
            "y": 260.0,
            "rotation": 30.0,
            "pick_correction": "off",
        }
        op = ok(s.wait(s.post("/api/v1/placement/pick-and-place", body)))
        assert re.search(
            r"Turned -1[12]\.\d degrees over the camera and looked at again: "
            r"[+-]0\.\d degrees left",
            op["message"],
        ), op["message"]
        landed = placed(client)[-1]
        assert (landed.x, landed.y) == pytest.approx((200.0, 260.0), abs=0.03)
        assert angle_error(landed.angle, 30.0) < 0.5


@pytest.mark.parametrize("moved", [True, False])
def test_a_feed_the_feeder_does_not_answer_is_picked_all_the_same(
    moved: bool, lumen: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a real LumenPnP (2026-11-20) a feeder kept not answering its feed commands. A
    reply can be lost though the tape moved: the pick goes on, and the pocket check and the
    vacuum tell. Where the tape moved, the part is taken and the message says the feeder did
    not answer; where every pocket stays empty, the pick fails, saying so."""
    from picnicplace.machine.errors import FeedNotAnsweredError

    with connect(lumen) as s:
        set_up(lumen, s)
        pick = {"slot_id": "1", "nozzle_id": "N1", "feed": False, "pick_correction": "top"}
        ok(s.wait(s.post("/api/v1/placement/pick", pick)))
        bus = feeders(lumen)._need_bus()  # type: ignore[attr-defined]
        real = bus.feed

        async def silent(address: int, distance_mm: float, meanwhile: Any = None) -> None:
            await real(address, distance_mm, meanwhile)
            raise FeedNotAnsweredError(f"no feeder answered in slot {address}")

        if not moved:
            # A feeder that answers nothing because it is not advancing: every pocket it
            # brings is the empty one it had.
            feeders(lumen).sim_empty_pockets["1"] = 20

        monkeypatch.setattr(bus, "feed", silent)
        again = {"slot_id": "1", "nozzle_id": "N2", "feed": True, "pick_correction": "top"}
        op = s.wait(s.post("/api/v1/placement/pick", again))
        if moved:
            assert op["status"] == "succeeded", op
            assert "the feeder did not answer its feed" in op["message"], op
            assert "the part was there all the same" in op["message"]
        else:
            assert op["status"] == "failed", op
            assert "the feeder did not answer its feed" in op["error"], op
            assert "reseat it" in op["error"]


@pytest.mark.parametrize("lower", [0.9, 2.0])
def test_a_part_below_the_first_search_is_looked_for_once_more_deeper(lower: float) -> None:
    """On a real LumenPnP (2026-11-20) the feeder rails were lower at the left end, and the
    parts in the leftmost slots lay below the search. Here the parts lie ``lower`` mm
    below the feeder's pick height; paper tape is searched 0.5 mm below it, then once more,
    1 mm further down. At 0.9 mm the second search finds them; at 2 mm neither does, and
    the pick says both looked."""
    config = fast_config(
        machine={
            "profile": "lumenpnp-v4.1",
            "sniff_heights": True,
            "sim_part_height_error": -lower,
        },
        presence={"heartbeat_timeout_s": 300.0},
    )
    with TestClient(create_app(config)) as client, connect(client) as s:
        set_up(client, s)
        pick = {"slot_id": "1", "nozzle_id": "N1", "feed": False, "pick_correction": "top"}
        op = s.wait(s.post("/api/v1/placement/pick", pick))
        if lower < 1.5:
            assert op["status"] == "succeeded", op
            assert "the second, deeper one found it" in op["message"], op["message"]
            top = feeders(client).part_top("1")
            assert top is not None
        else:
            assert op["status"] == "failed", op
            assert "a second search 1 mm further down found nothing either" in op["error"]


def test_a_part_not_seen_the_usual_way_is_looked_for_other_ways(
    lumen: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a real board 13 parts the bottom camera did not see were discarded, though
    training later found several of them under another light (green, by its outline; blue,
    by its pads). Before giving a part up, alignment tries other lights and ways of looking,
    the part still over the camera, and keeps one only if two frames agree. Here the usual
    look sees nothing: the part is found another way and placed, and that way is kept for
    the part, waiting for approval, and used from then on."""
    import picnicplace.placement as placement_module

    with connect(lumen) as s:
        set_up(lumen, s)
        service = lumen.app.state.ctx.placement  # type: ignore[attr-defined]
        real = service._measure  # type: ignore[attr-defined]
        calls = {"n": 0}

        async def misses_first(*args: Any, **kwargs: Any) -> Any:
            calls["n"] += 1
            return None if calls["n"] == 1 else await real(*args, **kwargs)

        monkeypatch.setattr(service, "_measure", misses_first)
        body = {"slot_id": "1", "nozzle_id": "N1", "x": 200.0, "y": 260.0, "rotation": 0.0}
        op = ok(s.wait(s.post("/api/v1/placement/pick-and-place", body)))
        first = placement_module.RESCUE_WAYS[0]
        assert "The usual look saw nothing; it was found under" in op["message"], op
        assert "Kept for RC0805-1K, waiting for approval" in op["message"]
        landed = placed(lumen)[-1]
        assert (landed.x, landed.y) == pytest.approx((200.0, 260.0), abs=0.05)
        trained = s.client.get("/api/v1/placement/trained").json()
        assert [(t["part_id"], t["approved"], t["found_in_run"]) for t in trained] == [
            ("RC0805-1K", False, True)
        ]
        assert trained[0]["vision"] == first.model_dump(mode="json")
        r = s.client.get("/api/v1/placement/trained/RC0805-1K/images/overlay")
        assert r.status_code == 200

        # The next part of it is looked at that way from the start, and seen at once.
        body = {**body, "x": 210.0}
        op = ok(s.wait(s.post("/api/v1/placement/pick-and-place", body)))
        assert "The usual look saw nothing" not in op["message"]
        assert "Seen as trained" in op["message"]


def test_a_part_seen_no_quick_way_is_trained_and_placed_not_discarded(
    lumen_patient: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither the usual look nor the other quick ways see the part: alignment trains with
    the part it holds, and places it by what training found, rather than discard it (the
    dearer parts were the ones that needed training on a first real board). What was found
    is kept, waiting for approval, and used from then on."""
    with connect(lumen_patient) as s:
        set_up(lumen_patient, s)
        service = lumen_patient.app.state.ctx.placement  # type: ignore[attr-defined]
        real = service._measure  # type: ignore[attr-defined]
        calls = {"n": 0}

        async def misses_first(*args: Any, **kwargs: Any) -> Any:
            calls["n"] += 1
            return None if calls["n"] == 1 else await real(*args, **kwargs)

        async def nothing(*args: Any, **kwargs: Any) -> Any:
            return None

        monkeypatch.setattr(service, "_measure", misses_first)
        monkeypatch.setattr(service, "_rescue", nothing)
        body = {"slot_id": "1", "nozzle_id": "N1", "x": 200.0, "y": 260.0, "rotation": 30.0}
        op = ok(s.wait(s.post("/api/v1/placement/pick-and-place", body), limit=50000))
        assert "Trained RC0805-1K" in op["message"], op["message"]
        assert "Kept for RC0805-1K, waiting for approval" in op["message"]
        landed = placed(lumen_patient)[-1]
        assert (landed.x, landed.y) == pytest.approx((200.0, 260.0), abs=0.08)
        assert angle_error(landed.angle, 30.0) < 1.0
        assert s.client.get("/api/v1/placement").json()["loads"] == []
        trained = s.client.get("/api/v1/placement/trained").json()
        assert [(t["approved"], t["found_in_run"]) for t in trained] == [(False, True)]
        assert trained[0]["tried"] > 10


def test_a_new_part_is_trained_on_its_first_pick(lumen_patient: TestClient) -> None:
    """With the config's train_new, a part with no training is trained on its first pick,
    with the part it then places; later picks of it use what was found."""
    with connect(lumen_patient) as s:
        set_up(lumen_patient, s)
        service = lumen_patient.app.state.ctx.placement  # type: ignore[attr-defined]
        service.train_new = "multi-pad"
        body = {"slot_id": "1", "nozzle_id": "N1", "x": 200.0, "y": 260.0, "rotation": 0.0}
        op = ok(s.wait(s.post("/api/v1/placement/pick-and-place", body)))
        assert "Trained" not in op["message"]  # two pads: not a multi-pad part
        assert s.client.get("/api/v1/placement/trained").json() == []

        service.train_new = "all"
        r = s.post("/api/v1/placement/pick-and-place", {**body, "x": 210.0})
        op = ok(s.wait(r, limit=50000))
        assert "Trained RC0805-1K" in op["message"], op["message"]
        assert "Seen as trained" in op["message"]
        landed = placed(lumen_patient)[-1]
        assert (landed.x, landed.y) == pytest.approx((210.0, 260.0), abs=0.08)
        trained = s.client.get("/api/v1/placement/trained").json()
        assert [(t["approved"], t["found_in_run"]) for t in trained] == [(False, True)]

        op = ok(s.wait(s.post("/api/v1/placement/pick-and-place", {**body, "x": 220.0})))
        assert "Trained" not in op["message"] and "Seen as trained" in op["message"]


def test_a_part_no_way_of_looking_sees_is_given_up(
    lumen_patient: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing seen the usual way nor any other: the part is given up, saying both were
    tried."""
    with connect(lumen_patient) as s:
        set_up(lumen_patient, s)
        service = lumen_patient.app.state.ctx.placement  # type: ignore[attr-defined]

        async def blind(*args: Any, **kwargs: Any) -> Any:
            return None

        monkeypatch.setattr(service, "_measure", blind)
        ok(s.wait(s.post("/api/v1/placement/pick", {"slot_id": "1", "nozzle_id": "N1"})))
        op = s.wait(s.post("/api/v1/placement/align", {"nozzle_id": "N1"}), limit=50000)
        assert op["status"] == "failed"
        assert "nor under other lights and ways of looking" in op["error"], op
        assert "Training it: training found no way of seeing" in op["error"], op


def test_a_part_seen_a_quarter_turn_from_its_tape_is_not_placed_so(
    lumen: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A squarish outline read the wrong way round finds the part turned about 90 degrees
    from its tape's angle, further than a part in a pocket can turn: the look fails, and
    the part is not placed a quarter turn wrong (on a real LumenPnP a SOT-23-6 was)."""
    service = lumen.app.state.ctx.placement  # type: ignore[attr-defined]
    measure = service._measure

    async def quarter_turn(*args: Any, **kwargs: Any) -> Any:
        look = await measure(*args, **kwargs)
        return None if look is None else dataclasses.replace(look, angle=look.angle + 89.0)

    monkeypatch.setattr(service, "_measure", quarter_turn)
    with connect(lumen) as s:
        set_up(lumen, s)
        ok(s.wait(s.post("/api/v1/placement/pick", {"slot_id": "1", "nozzle_id": "N1"})))
        op = s.wait(s.post("/api/v1/placement/align", {"nozzle_id": "N1"}))
        assert op["status"] == "failed", op
        assert "turned +89 degrees from the tape's angle" in op["error"], op["error"]
        load = lumen.get("/api/v1/placement").json()["loads"][0]
        assert load["alignment"] is None


@pytest.mark.parametrize(
    ("length", "width", "turned", "found"),
    [
        (0.85, 0.5, 48.0, False),  # nearly the whole part, across the angle it would get
        (0.85, 0.5, 20.0, True),
        (0.35, 0.95, 0.0, True),  # one end only: it lies across a part that is as it should be
    ],
)
def test_a_poor_outline_lying_across_its_part_is_not_taken_for_it(
    lumen: TestClient, length: float, width: float, turned: float, found: bool
) -> None:
    """An outline that is not the footprint's size gives an angle to the nearest quarter
    turn. A part turned 48 degrees on the nozzle came out 42 the other way, and was placed
    a quarter turn wrong (a real electrolytic capacitor, 2026-12-30): its long side tells."""
    service = lumen.app.state.ctx.placement  # type: ignore[attr-defined]

    async def vision(name: str, image: Any, *args: Any) -> Any:
        return VISION_FUNCTIONS[name](image, *args)

    async def look() -> Any:
        camera = service._bottom_camera()
        library = service._library()
        part = library.find_part(service._loads["N1"].part_id)
        view = service._view(camera, part, library, 1920)
        assert view.pads is not None and view.size.x > view.size.y
        image = np.zeros((1080, 1920, 3), np.uint8)
        size = (view.size.x * length / view.mm_per_px, view.size.y * width / view.mm_per_px)
        corners = cv2.boxPoints(((960.0, 540.0), size, 0.0))
        sx, sy = service._machine.image_to_machine(camera, 1.0, 0.0)
        along_picture = math.degrees(math.atan2(sy, sx))
        cv2.fillPoly(image, [np.asarray(corners, np.int32)], (255, 255, 255))
        nozzle = service._machine.profile.nozzles[0]
        at = service._machine.nozzle_position(nozzle)
        # The part expected ``turned`` degrees from how it lies in the picture.
        expected = along_picture - turned
        return await service._measure(view, image, at, expected, vision, 120, "outline")

    with connect(lumen) as s:
        set_up(lumen, s)
        ok(s.wait(s.post("/api/v1/placement/pick", {"slot_id": "1", "nozzle_id": "N1"})))
        seen = lumen.portal.call(look)  # type: ignore[union-attr]
    assert (seen is not None) == found
