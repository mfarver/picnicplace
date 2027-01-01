"""Homing's vacuum check: each nozzle's reading with its pump off and on, after homing."""

from typing import Any

import pytest
from fastapi.testclient import TestClient

from picnicplace.api import create_app
from tests.conftest import connect, fast_config
from tests.test_calibration import move_camera_over_disc, offsets_config
from tests.test_placement import ok, set_up

PICK = {"slot_id": "1", "nozzle_id": "N1", "feed": False, "pick_correction": "off"}


def driver(client: TestClient) -> Any:
    return client.app.state.ctx.machine.driver  # type: ignore[attr-defined]


def test_vacuum_sensors_that_do_not_answer_stop_picks_until_a_home_finds_them() -> None:
    """On a real LumenPnP the vacuum sensors' I2C bus hung: every reading stayed at -30
    counts (-1,966,080), pumps on or off, and the vacuum checks believed them. Homing now
    reads each nozzle with its pump off and on; readings that do not move stop picks."""
    config = fast_config(
        machine={"profile": "lumenpnp-v4.1", "sim_vacuum_frozen": -1_966_080.0},
        presence={"heartbeat_timeout_s": 300.0},
    )
    with TestClient(create_app(config)) as client, connect(client) as s:
        set_up(client, s, calibrate=False)  # homes
        state = s.state()
        assert any("vacuum sensors are not answering" in w for w in state["warnings"])
        op = s.wait(s.post("/api/v1/placement/pick", PICK))
        assert op["status"] == "failed", op
        assert op["error"] == (
            "Left nozzle's vacuum reads -1,966,080 with its pump on and off: the vacuum "
            "sensors are not answering (power the controller off and on), or its pump does "
            "not run; Right nozzle's vacuum reads -1,966,080 with its pump on and off: the "
            "vacuum sensors are not answering (power the controller off and on), or its "
            "pump does not run. Then home again"
        )

        driver(client).vacuum_frozen = None  # the controller power-cycled
        op = ok(s.wait(s.post("/api/v1/machine/home")))
        assert "Vacuum open: N1 " in op["message"] and ", N2 " in op["message"], op
        assert not any("Vacuum" in w for w in s.state()["warnings"])
        ok(s.wait(s.post("/api/v1/feeders/calibrate", {"slot_ids": ["1"]})))
        ok(s.wait(s.post("/api/v1/placement/pick", PICK)))


def test_the_threshold_follows_the_open_reading_and_a_stuck_part_is_found() -> None:
    """N1's open reading moved after calibrating (the stock LumenPnP firmware reads only
    the sensor's top byte, so weather and a warm pump move it in whole steps): its
    threshold moves with it. Then a part left on the tip at homing is found."""
    config = offsets_config(sim_vacuum_levels={"N1": (0.3, 0.5), "N2": (0.3, 0.5)})
    with TestClient(create_app(config)) as client, connect(client) as s:
        set_up(client, s)
        move_camera_over_disc(client, s, config)
        ok(s.wait(s.post("/api/v1/machine/nozzle-offsets", {})))
        machine = client.app.state.ctx.machine  # type: ignore[attr-defined]
        n1 = machine.nozzle("N1")
        assert n1.vacuum.open == pytest.approx(-750_000, rel=0.01)
        assert n1.vacuum.threshold == pytest.approx(-1_000_000, rel=0.01)

        # Open now reads 0.08 of the range (200,000 counts) stronger, held too.
        driver(client)._vacuum_levels["N1"] = (0.38, 0.58)
        op = ok(s.wait(s.post("/api/v1/machine/home")))
        assert "Vacuum open: N1 -950,000" in op["message"], op
        assert machine.vacuum_threshold(n1) == pytest.approx(-1_200_000, rel=0.01)
        ok(s.wait(s.post("/api/v1/placement/pick", {"slot_id": "1", "nozzle_id": "N1"})))
        ok(s.wait(s.post("/api/v1/placement/align", {"nozzle_id": "N1"})))
        target = {"nozzle_id": "N1", "x": 260.0, "y": 230.0, "rotation": 0.0}
        ok(s.wait(s.post("/api/v1/placement/place", target)))
        # The part-off check after placing read it open too.
        assert machine.vacuum_threshold(n1) == pytest.approx(-1_200_000, rel=0.01)

        # A part stays on the tip when let go by hand (Part removed), unseen.
        driver(client).sticks_on_release["N1"] = 1
        ok(s.wait(s.post("/api/v1/placement/pick", {"slot_id": "1", "nozzle_id": "N1"})))
        ok(s.wait(s.post("/api/v1/placement/release", {"nozzle_id": "N1"})))
        op = ok(s.wait(s.post("/api/v1/machine/home")))
        assert (
            "Left nozzle reads -1,450,000 with its pump on, as if it held something"
            in (op["message"])
        ), op
        op = s.wait(s.post("/api/v1/placement/pick", {"slot_id": "1", "nozzle_id": "N1"}))
        assert op["status"] == "failed" and "take whatever is on its tip off" in op["error"]
