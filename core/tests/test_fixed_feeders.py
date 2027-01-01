"""Strips of tape and trays of parts held on the bed (fixed feeders).

Parts come out in order, along each row and then row by row; each pick moves on to the
next one (a pick that comes up empty tries its pocket once more first), and when none are
left the operator refills it. The run tests
use the demo board from ``test_run``, with one part moved from its Photon feeder to a
strip or tray.
"""

from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from picnicplace.api import create_app
from picnicplace.camera.synthetic import TapeScene
from picnicplace.feeders.setup import FixedFeeder
from picnicplace.machine.profile import Point
from tests.conftest import Session, connect, fast_config, put_taped
from tests.test_run import check_landed, lumen, ok, publish, set_up  # noqa: F401 (fixture)


def tray(**update: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "label": "SOIC tray",
        "kind": "tray",
        "part_id": "EX-MCU-8",
        "first": {"x": 100, "y": 250},
        "step": {"x": 10, "y": 0},
        "columns": 4,
        "rows": 3,
        "row_step": {"x": 0, "y": -12},
        "part_angle": 90,
        "pick_height": -26.0,
    }
    return base | update


def test_positions_go_along_each_row_then_down_the_rows() -> None:
    f = FixedFeeder.model_validate(tray())
    assert f.capacity == 12 and f.remaining == 12
    assert f.position(0) == Point(x=100, y=250)
    assert f.position(3) == Point(x=130, y=250)
    assert f.position(4) == Point(x=100, y=238)
    assert f.position(11) == Point(x=130, y=226)
    assert f.corners() == [f.position(i) for i in (0, 3, 8, 11)]


def test_add_teach_refill_and_remove(lumen: TestClient) -> None:  # noqa: F811
    with connect(lumen) as s:
        r = s.post("/api/v1/feeders/fixed", tray(step={"x": 0, "y": 0}))
        assert r.status_code == 201, r.json()
        assert r.json()["id"] == "T1" and r.json()["next"] == {"x": 100, "y": 250}
        assert s.post("/api/v1/feeders/fixed", tray(label="")).json()["id"] == "T2"

        # Teach by where the parts are: the first, the end of the first row, the last.
        teach = "/api/v1/feeders/fixed/T1/teach"
        s.home()
        r = s.put(teach, {"which": "first", "at": {"x": 101, "y": 251}})
        assert r.status_code == 200, r.json()
        r = s.put(teach, {"which": "row_end", "at": {"x": 131.3, "y": 251.3}})
        assert r.json()["feeder"]["step"] == {"x": 10.1, "y": 0.1}
        r = s.put(teach, {"which": "last", "at": {"x": 131.3, "y": 227.3}})
        feeder = r.json()["feeder"]
        assert feeder["row_step"] == pytest.approx({"x": 0, "y": -12})
        assert r.json()["angle"] == 90

        # Refill with some already used.
        r = s.post("/api/v1/feeders/fixed/T1/refill", {"picked": 5})
        assert r.json()["remaining"] == 7
        assert s.post("/api/v1/feeders/fixed/T1/refill", {"picked": 13}).status_code == 422

        state = lumen.get("/api/v1/feeders").json()
        assert [f["id"] for f in state["fixed"]] == ["T1", "T2"]
        assert s.put("/api/v1/feeders/fixed/X9", tray()).status_code == 422
        assert lumen.delete("/api/v1/feeders/fixed/T2").status_code == 200
        assert [f["id"] for f in lumen.get("/api/v1/feeders").json()["fixed"]] == ["T1"]

        # A tray has no sprocket holes to find.
        assert s.post("/api/v1/feeders/fixed/T1/pocket").status_code == 422


def move_to_bed(client: TestClient, s: Session, part_id: str, feeder: dict[str, Any]) -> None:
    """Take a part's Photon feeder off it and hold the part on the bed instead."""
    for slot in client.get("/api/v1/feeders").json()["slots"]:
        a = slot["feeder"] and slot["feeder"]["assignment"]
        if a and a["part_id"] == part_id:
            assert client.delete(f"/api/v1/feeders/assignments/{slot['feeder']['uuid']}")
    r = s.post("/api/v1/feeders/fixed", feeder)
    assert r.status_code == 201, r.json()


def test_a_wide_part_from_a_strip(lumen: TestClient) -> None:  # noqa: F811
    """U2 on 24 mm tape, which no Photon feeder takes, held in a strip on the bed. The
    run finds the strip's next pocket from its sprocket holes."""
    with connect(lumen) as s:
        set_up(lumen, s)
        library = lumen.app.state.ctx.library  # type: ignore[attr-defined]
        mcu = library.find_part("EX-MCU-8")
        put_taped(library, mcu, "embossed", 24.0, 12.0, library.tape_of(mcu).rotation)
        publish(s)
        strip = {
            "label": "24 mm holder",
            "kind": "strip",
            "part_id": "EX-MCU-8",
            "first": {"x": 150, "y": 250},
            "step": {"x": -12, "y": 0},
            "columns": 5,
        }
        move_to_bed(lumen, s, "EX-MCU-8", strip)

        plan = s.post("/api/v1/run/plan", {"job_id": "demo"}).json()
        u2 = next(i for i in plan["items"] if i["ref"] == "U2")
        assert (u2["status"], u2["slot_id"]) == ("pending", "T1")
        assert [i["ref"] for i in plan["items"] if i["status"] == "pending"][-1] == "U2"

        op = ok(s.wait(s.post("/api/v1/run/start", {"job_id": "demo", "skip_blocked": True})))
        assert op["message"] == "finished: 4 placed, 1 blocked, 3 skipped"
        assert check_landed(lumen, lumen.get("/api/v1/run").json()) == 4
        t1 = lumen.get("/api/v1/feeders").json()["fixed"][0]
        assert t1["remaining"] == 4 and t1["next"] == {"x": 138, "y": 250}
        # The simulated strip really is 0.15 mm right of and 0.1 mm in front of where it
        # was taught; the tape points right (+X), so the holes are behind (+Y).
        ok(s.wait(s.post("/api/v1/feeders/fixed/T1/pocket")))
        pocket = lumen.get("/api/v1/feeders").json()["fixed"][0]["pocket"]
        assert (pocket["along"], pocket["across"]) == pytest.approx((0.15, -0.1), abs=0.05)


def test_an_empty_pick_from_a_strip_tries_the_same_pocket_again(
    lumen: TestClient,  # noqa: F811
) -> None:
    """The nozzle comes up from U2's strip empty, leaving the part in its pocket, as a tip
    that stopped short of a part did on a real LumenPnP. The run tries that pocket again,
    searching down for the part's top, rather than the next: no part is left behind in the
    strip, and only one pocket is used."""
    with connect(lumen) as s:
        set_up(lumen, s)
        library = lumen.app.state.ctx.library  # type: ignore[attr-defined]
        mcu = library.find_part("EX-MCU-8")
        put_taped(library, mcu, "embossed", 24.0, 12.0, library.tape_of(mcu).rotation)
        publish(s)
        strip = {
            "label": "24 mm holder",
            "kind": "strip",
            "part_id": "EX-MCU-8",
            "first": {"x": 150, "y": 250},
            "step": {"x": -12, "y": 0},
            "columns": 5,
        }
        move_to_bed(lumen, s, "EX-MCU-8", strip)

        ctx = lumen.app.state.ctx  # type: ignore[attr-defined]
        driver = ctx.machine.driver
        pick = ctx.placement.pick
        tried: list[tuple[str, Point]] = []

        async def short_of_it(slot_id: str, nozzle: Any, *args: Any, **kw: Any) -> Any:
            if slot_id == "T1":
                if not tried:
                    driver.misses[nozzle.id] = 1
                tried.append((nozzle.id, ctx.feeders.next_fixed("T1")[1]))
            return await pick(slot_id, nozzle, *args, **kw)

        ctx.placement.pick = short_of_it
        start = s.post("/api/v1/run/start", {"job_id": "demo", "skip_blocked": True})
        op = ok(s.wait(start, limit=3000))
        assert op["message"] == (
            "finished: 4 placed, 1 blocked, 3 skipped (1 of 5 picks came up empty)"
        )
        assert check_landed(lumen, lumen.get("/api/v1/run").json()) == 4
        # Both tries went to the first pocket, and the part in it is the one placed.
        assert [at for _, at in tried] == [Point(x=150, y=250)] * 2
        assert ctx.feeders._sim_fixed_taken["T1"] == {0}  # pyright: ignore[reportPrivateUsage]
        t1 = lumen.get("/api/v1/feeders").json()["fixed"][0]
        assert t1["remaining"] == 4 and t1["next"] == {"x": 138, "y": 250}


def test_a_strip_taught_the_wrong_way_round_is_caught(
    lumen: TestClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A strip's first and last parts say which way its tape feeds, and so which side its
    sprocket holes are on. Checking that, once taught, catches a strip taught the wrong way
    round (on a real machine one was: its holes were looked for beside its holder), and
    its pockets are not looked for on the other side, where another strip's holes may be."""
    with connect(lumen) as s:
        set_up(lumen, s)
        library = lumen.app.state.ctx.library  # type: ignore[attr-defined]
        mcu = library.find_part("EX-MCU-8")
        put_taped(library, mcu, "embossed", 24.0, 12.0, library.tape_of(mcu).rotation)
        strip = {
            "label": "24 mm holder",
            "kind": "strip",
            "part_id": "EX-MCU-8",
            "first": {"x": 150, "y": 250},
            "step": {"x": -12, "y": 0},
            "columns": 5,
        }
        move_to_bed(lumen, s, "EX-MCU-8", strip)
        op = ok(s.wait(s.post("/api/v1/feeders/fixed/T1/check-holes")))
        assert "taught the way its tape feeds" in op["message"], op

        feeders = lumen.app.state.ctx.feeders  # type: ignore[attr-defined]
        build = feeders._build_strips  # pyright: ignore[reportPrivateUsage]

        def turned() -> list[TapeScene]:
            # The same tape the other way round, from the last part (102, 250), with the
            # simulated strip's error, back over the others.
            return [replace(t, rotation=t.rotation + 180.0, pick=(102.15, 249.9)) for t in build()]

        monkeypatch.setattr(feeders, "_build_strips", turned)
        feeders._invalidate()  # pyright: ignore[reportPrivateUsage]
        op = s.wait(s.post("/api/v1/feeders/fixed/T1/check-holes"))
        assert op["status"] == "failed"
        assert "taught the wrong way round" in op["error"], op
        op = s.wait(s.post("/api/v1/feeders/fixed/T1/pocket"))
        assert op["status"] == "failed" and "no sprocket holes found" in op["error"], op


def test_a_strips_first_pocket_is_found_by_looking_again_toward_its_middle(
    lumen: TestClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cut strip ends half a pocket past its first part, so a view of its first pocket
    may hold one sprocket hole and half of another (on a real machine one did). Looking
    again half a pocket toward the strip's middle finds two, both for its first pocket and
    for checking the holes beside its last."""
    with connect(lumen) as s:
        set_up(lumen, s)
        library = lumen.app.state.ctx.library  # type: ignore[attr-defined]
        cap = library.find_part("EX-C0805-1U")
        put_taped(library, cap, "embossed", 8.0, 4.0, library.tape_of(cap).rotation)
        strip = {
            "label": "8 mm strip",
            "kind": "strip",
            "part_id": "EX-C0805-1U",
            "first": {"x": 150, "y": 250},
            "step": {"x": 0, "y": 4},
            "columns": 10,
        }
        move_to_bed(lumen, s, "EX-C0805-1U", strip)
        # A real camera missed a hole the frame's edge cut through: only whole ones count.
        machine = lumen.app.state.ctx.machine  # type: ignore[attr-defined]

        def whole(find: Any) -> Any:
            async def run(*args: Any, **kwargs: Any) -> list[Point]:
                here = machine.camera_position()
                return [p for p in await find(*args, **kwargs) if abs(p.y - here.y) < 4.5]

            return run

        for name in ("locate_circles", "locate_rims"):
            monkeypatch.setattr(machine, name, whole(getattr(machine, name)))
        op = ok(s.wait(s.post("/api/v1/feeders/fixed/T1/pocket")))
        assert "(from 1 " not in op["message"], op
        pocket = lumen.get("/api/v1/feeders").json()["fixed"][0]["pocket"]
        # The simulated strip is 0.15 mm right of and 0.1 mm in front of where it was
        # taught; its tape feeds -Y, so its holes are on the right (+X), toward which it
        # lies off.
        assert (pocket["along"], pocket["across"]) == pytest.approx((0.1, 0.15), abs=0.05)
        op = ok(s.wait(s.post("/api/v1/feeders/fixed/T1/check-holes")))
        assert "taught the way its tape feeds" in op["message"], op

        # Without looking again, its first pocket shows too few holes.
        import picnicplace.feeders.service as service

        monkeypatch.setattr(service, "_toward_middle", lambda *args: 0.0)
        op = s.wait(s.post("/api/v1/feeders/fixed/T1/pocket"))
        assert op["status"] == "failed" or "(from 1 " in op["message"], op


def test_a_tray_higher_than_its_pick_height_is_found_by_touch() -> None:
    """The tray's parts stand 0.6 mm higher than the pick height it was given: picking
    there would press into them. The first pick finds their top by touch, and keeps it
    with the tray until its pick height or where its parts lie is changed."""
    config = fast_config(
        machine={"profile": "lumenpnp-v4.1", "sim_part_height_error": 0.6},
        presence={"heartbeat_timeout_s": 300.0},
    )
    with TestClient(create_app(config)) as client, connect(client) as s:
        set_up(client, s)
        move_to_bed(client, s, "EX-MCU-8", tray())
        op = ok(s.wait(s.post("/api/v1/placement/pick", {"slot_id": "T1", "nozzle_id": "N1"})))
        assert "by touch, +0.80 mm" in op["message"], op["message"]
        feeders = client.app.state.ctx.feeders  # type: ignore[attr-defined]
        assert feeders.part_top("T1") == pytest.approx(-26.0 + 0.8)
        assert feeders.sim_parts.crashes == []
        assert s.put("/api/v1/feeders/fixed/T1", tray(pick_height=-25.4)).status_code == 200
        assert feeders.part_top("T1") is None


def strip(**update: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "label": "8 mm holder",
        "kind": "strip",
        "part_id": "EX-C0805-1U",
        "first": {"x": 150, "y": 250},
        "step": {"x": -4, "y": 0},
        "columns": 10,
    }
    return base | update


def test_teaching_a_strips_last_part_counts_its_parts(lumen: TestClient) -> None:  # noqa: F811
    """A strip's tape gives its pitch: the first and last parts, centered by eye, give
    how many parts it holds and the step from one to the next."""
    with connect(lumen) as s:
        set_up(lumen, s)
        move_to_bed(lumen, s, "EX-C0805-1U", strip(columns=1))
        teach = "/api/v1/feeders/fixed/T1/teach"
        assert s.put(teach, {"which": "first", "at": {"x": 150.1, "y": 250}}).status_code == 200
        # Seven 4 mm pockets on, a little off by eye.
        r = s.put(teach, {"which": "row_end", "at": {"x": 122.2, "y": 250.1}})
        assert r.status_code == 200, r.json()
        feeder = r.json()["feeder"]
        assert feeder["columns"] == 8 and r.json()["remaining"] == 8
        assert feeder["step"] == pytest.approx({"x": -3.9857, "y": 0.0143}, abs=1e-4)

        # Halfway between pockets, or on the first part again: refused, nothing changed.
        r = s.put(teach, {"which": "row_end", "at": {"x": 140.1, "y": 250}})
        assert r.status_code == 422 and "2.50 pockets of 4 mm" in r.json()["detail"], r.json()
        r = s.put(teach, {"which": "row_end", "at": {"x": 150.3, "y": 250}})
        assert r.status_code == 422 and "less than one pocket" in r.json()["detail"], r.json()
        assert lumen.get("/api/v1/feeders").json()["fixed"][0]["feeder"]["columns"] == 8


def test_a_strip_with_no_pick_height_is_searched_for_from_above_the_board() -> None:
    """The strip's holder lifts its tape 3 mm above where its parts would lie on the
    board's plane, and no pick height is set: going to that plane's height would press
    into them. The first pick steps down from a little above that plane (not from safe Z,
    which took over a minute on a real machine) until it seals on the part's top, and
    keeps that height for the next picks."""
    config = fast_config(
        machine={"profile": "lumenpnp-v4.1", "sim_part_height_error": 3.0},
        presence={"heartbeat_timeout_s": 300.0},
    )
    with TestClient(create_app(config)) as client, connect(client) as s:
        set_up(client, s)
        move_to_bed(client, s, "EX-C0805-1U", strip())
        plan = s.post("/api/v1/run/plan", {"job_id": "demo"}).json()
        warnings = [i["message"] for i in plan["issues"] if i["severity"] == "warning"]
        assert any(
            w.startswith("T1 has no pick height: the first pick from each") for w in warnings
        )

        op = ok(s.wait(s.post("/api/v1/placement/pick", {"slot_id": "T1", "nozzle_id": "N1"})))
        assert "no pick height set: found the part's top at Z" in op["message"], op["message"]
        ctx = client.app.state.ctx  # type: ignore[attr-defined]
        feeders = ctx.feeders
        part = ctx.library.find_part("EX-C0805-1U")
        board = ctx.machine.profile.board_height
        assert feeders.part_top("T1") == pytest.approx(board + part.height + 3.0, abs=0.3)
        assert feeders.sim_parts.crashes == []

        op = ok(s.wait(s.post("/api/v1/placement/pick", {"slot_id": "T1", "nozzle_id": "N2"})))
        assert "by touch" not in op["message"], op["message"]


def test_a_strip_with_no_pick_height_is_not_used_without_sniffing() -> None:
    config = fast_config(
        machine={"profile": "lumenpnp-v4.1", "sniff_heights": False},
        presence={"heartbeat_timeout_s": 300.0},
    )
    with TestClient(create_app(config)) as client, connect(client) as s:
        set_up(client, s)
        move_to_bed(client, s, "EX-C0805-1U", strip())
        plan = s.post("/api/v1/run/plan", {"job_id": "demo"}).json()
        warnings = [i["message"] for i in plan["issues"] if i["severity"] == "warning"]
        assert "T1 is not used: it has no pick height (set one in the Feeders workspace" in (
            " ".join(warnings)
        )
        op = s.wait(s.post("/api/v1/placement/pick", {"slot_id": "T1", "nozzle_id": "N1"}))
        assert op["status"] == "failed"
        assert op["error"].startswith("T1 (8 mm holder) has no pick height: set one"), op
        assert client.get("/api/v1/feeders").json()["fixed"][0]["remaining"] == 10


def empty_tray_run(client: TestClient, s: Session) -> dict[str, Any]:
    """Run the demo job with C1's part from a tray that is empty: the run pauses."""
    set_up(client, s)
    move_to_bed(
        client,
        s,
        "EX-C0805-1U",
        tray(part_id="EX-C0805-1U", columns=2, rows=1, part_angle=0, pick_height=None),
    )
    assert s.post("/api/v1/feeders/fixed/T1/refill", {"picked": 2}).json()["remaining"] == 0

    plan = s.post("/api/v1/run/plan", {"job_id": "demo"}).json()
    warnings = [i for i in plan["issues"] if i["severity"] == "warning"]
    # What will run out comes first, flagged, naming the placement that would wait.
    assert warnings[0]["shortage"] is True, warnings
    assert warnings[0]["message"] == (
        "T1 (SOIC tray) has 0 parts left and this job takes 1, so C1 (board 1) would wait: "
        "refill it before starting, or the run will pause for you to"
    )
    assert not any(w["shortage"] for w in warnings[1:])

    op = s.wait(s.post("/api/v1/run/start", {"job_id": "demo", "skip_blocked": True}))
    assert op["status"] == "failed"
    assert op["error"].startswith("T1 (SOIC tray) is empty after 2 parts: refill it")
    run = client.get("/api/v1/run").json()
    # The other nozzle's part is placed before the run pauses: none waits on a nozzle.
    assert run["status"] == "paused" and run["placed"] == 3 and run["held"] == {}
    assert run["error"] == op["error"]
    return op


def test_an_empty_tray_pauses_the_run_until_refilled(lumen: TestClient) -> None:  # noqa: F811
    with connect(lumen) as s:
        op = empty_tray_run(lumen, s)
        # Out of the operator's way: no park location is set, so the back of the machine.
        assert op["error"].endswith("The head moved to the back (no park location is set).")
        machine = lumen.get("/api/v1/machine").json()
        profile = lumen.app.state.ctx.machine.profile  # type: ignore[attr-defined]
        y = next(a for a in profile.axes if a.name == "Y")
        assert machine["position"]["Y"] == pytest.approx(y.max)

        assert s.post("/api/v1/feeders/fixed/T1/refill", {}).json()["remaining"] == 2
        op = ok(s.wait(s.post("/api/v1/run/resume")))
        assert op["message"] == "finished: 4 placed, 1 blocked, 3 skipped"
        assert check_landed(lumen, lumen.get("/api/v1/run").json()) == 4
        assert lumen.get("/api/v1/feeders").json()["fixed"][0]["remaining"] == 1


def test_an_empty_tray_parks_the_head() -> None:
    park = {
        "id": "park",
        "label": "Park position",
        "kind": "park",
        "position": {"x": 400, "y": 380},
    }
    config = fast_config(
        machine={"profile": "lumenpnp-v4.1", "locations": [park]},
        presence={"heartbeat_timeout_s": 300.0},
    )
    with TestClient(create_app(config)) as client, connect(client) as s:
        op = empty_tray_run(client, s)
        assert op["error"].endswith("The head moved to the park position.")
        position = client.get("/api/v1/machine").json()["position"]
        assert (position["X"], position["Y"]) == pytest.approx((400, 380))
        # Nozzles up, out of the way too.
        profile = client.app.state.ctx.machine.profile  # type: ignore[attr-defined]
        for nozzle in profile.nozzles:
            assert position[nozzle.z_axis] == pytest.approx(0)


def test_teaching_positions_never_changes_a_rotation(lumen: TestClient) -> None:  # noqa: F811
    """A camera has no rotation to capture: teaching a tray's corners, or a slot's pick
    location, takes the camera's X and Y and leaves every angle as it was."""
    with connect(lumen) as s:
        set_up(lumen, s)
        move_to_bed(lumen, s, "EX-MCU-8", tray(part_angle=-90))
        fixed_id = lumen.get("/api/v1/feeders").json()["fixed"][0]["id"]
        for which in ("first", "last", "row_end"):
            r = s.put(f"/api/v1/feeders/fixed/{fixed_id}/teach", {"which": which, "at": None})
            assert r.status_code == 200, r.json()
        f = lumen.get("/api/v1/feeders").json()["fixed"][0]
        assert f["feeder"]["part_angle"] == -90 and f["angle"] == -90

        slot = next(
            x for x in lumen.get("/api/v1/feeders").json()["slots"] if x["slot"]["id"] == "2"
        )
        before = slot["slot"]["rotation"]
        assert s.put("/api/v1/feeders/slots/2/pick", {"at": None}).status_code == 200
        slot = next(
            x for x in lumen.get("/api/v1/feeders").json()["slots"] if x["slot"]["id"] == "2"
        )
        assert slot["slot"]["rotation"] == before
