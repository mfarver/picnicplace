"""Feeding one pick ahead: a run tells the next batch's feeders to bring their parts while
the last batch is placed, and no part is fed past, whatever interrupts it.

The demo job's first batch is R1 and R2 (both from slot 2), its second C1 and U2 (slots 1
and 5)."""

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from picnicplace.api import create_app
from tests.conftest import Session, connect, fast_config
from tests.test_run import check_landed, ok, runner, set_up

START = {"job_id": "demo", "skip_blocked": True}
PITCH = {1: 4.0, 2: 4.0, 5: 8.0}
ONCE = {1: 1, 2: 2, 5: 1}
"""The feeds the whole job needs, by feeder address: one for each part."""


def feeders(client: TestClient) -> Any:
    return client.app.state.ctx.feeders  # type: ignore[attr-defined]


def config() -> Any:
    return fast_config(
        machine={"profile": "lumenpnp-v4.1"}, presence={"heartbeat_timeout_s": 300.0}
    )


@pytest.fixture
def lumen() -> Iterator[TestClient]:
    with TestClient(create_app(config())) as c:
        yield c


class Fed:
    """Parts each simulated feeder has really brought since this was made, by address."""

    def __init__(self, client: TestClient) -> None:
        self.sim = feeders(client)._sim
        self.start = {a: self.sim.feeders[a].fed_mm for a in PITCH}

    def __call__(self) -> dict[int, int]:
        return {
            a: round((self.sim.feeders[a].fed_mm - self.start[a]) / p) for a, p in PITCH.items()
        }


def pause_once_fed_ahead(client: TestClient, slot: str = "5", stop: bool = False) -> None:
    """Press Pause (or Stop) as soon as ``slot`` is fed ahead."""
    service, real = feeders(client), feeders(client).feed_ahead

    async def spy(s: Any) -> bool:
        fed = await real(s)
        if fed and s.id == slot:
            service.feed_ahead = real
            (runner(client).stop if stop else runner(client).pause)()
        return bool(fed)

    service.feed_ahead = spy


def paused_ahead(client: TestClient, s: Session) -> Fed:
    """A run paused after its first batch, the second's two feeders already fed."""
    set_up(client, s)
    fed = Fed(client)
    pause_once_fed_ahead(client)
    ok(s.wait(s.post("/api/v1/run/start", START)))
    run = client.get("/api/v1/run").json()
    assert run["status"] == "paused" and run["placed"] == 2, run["message"]
    assert fed() == ONCE
    return fed


def test_feeders_bring_the_next_parts_while_the_last_are_placed(lumen: TestClient) -> None:
    with connect(lumen) as s:
        set_up(lumen, s)
        fed = Fed(lumen)
        recorder = lumen.app.state.ctx.machine.recorder  # type: ignore[attr-defined]
        event, seen = recorder.event, list[tuple[str, Any]]()

        def spy(kind: str, **data: Any) -> None:
            if kind in ("feed.ahead", "run.placed", "pick"):
                seen.append((kind, data.get("slot") or data.get("ref")))
            event(kind, **data)

        recorder.event = spy
        ok(s.wait(s.post("/api/v1/run/start", START)))
        run = lumen.get("/api/v1/run").json()
        assert run["placed"] == check_landed(lumen, run) == 4
        # The first batch's one feeder before its first pick (the second pick feeds for
        # itself); the second's two before the first batch is placed.
        kinds = [k for k, _ in seen]
        assert kinds[:5] == ["feed.ahead"] + ["pick"] * 2 + ["feed.ahead"] * 2, seen
        assert kinds[5:7] == ["run.placed"] * 2, seen
        assert {slot for k, slot in seen if k == "feed.ahead"} == {"1", "2", "5"}
        assert fed() == ONCE
        assert feeders(lumen)._store.fed_ahead.all() == []  # nothing left uncovered


def test_a_pause_does_not_feed_past_the_parts_waiting(lumen: TestClient) -> None:
    with connect(lumen) as s:
        fed = paused_ahead(lumen, s)
        ok(s.wait(s.post("/api/v1/run/resume")))
        run = lumen.get("/api/v1/run").json()
        assert run["placed"] == check_landed(lumen, run) == 4
        assert fed() == ONCE


def test_a_stop_leaves_the_parts_for_the_next_run(lumen: TestClient) -> None:
    with connect(lumen) as s:
        set_up(lumen, s)
        fed = Fed(lumen)
        pause_once_fed_ahead(lumen, stop=True)
        s.wait(s.post("/api/v1/run/start", START))
        run = lumen.get("/api/v1/run").json()
        assert run["status"] == "stopped", run["message"]
        assert fed() == ONCE
        ok(s.wait(s.post("/api/v1/run/start", START)))
        assert lumen.get("/api/v1/run").json()["placed"] == 4
        # The second run scanned the feeders, and still took the two parts waiting.
        assert fed() == ONCE | {2: 4}


def test_a_restart_of_the_core_does_not_feed_past_them() -> None:
    cfg = config()
    with TestClient(create_app(cfg)) as client, connect(client) as s:
        paused_ahead(client, s)
    with TestClient(create_app(cfg)) as client, connect(client) as s:
        s.home()
        fed = Fed(client)
        ok(s.wait(s.post("/api/v1/run/resume")))
        assert client.get("/api/v1/run").json()["placed"] == 4
        assert fed() == {1: 0, 2: 0, 5: 0}


@pytest.mark.parametrize("correction", ["top", "auto", "off"])
def test_a_part_lost_from_its_pocket_while_paused_is_fed_past(
    lumen: TestClient, correction: str
) -> None:
    """The feeder was taken out during the pause, say, and its part fell out. In embossed
    tape the camera cannot tell: the pick comes up empty once, then the tape is fed."""
    with connect(lumen) as s:
        set_up(lumen, s)
        fed = Fed(lumen)
        pause_once_fed_ahead(lumen)
        ok(s.wait(s.post("/api/v1/run/start", START | {"pick_correction": correction})))
        feeders(lumen)._sim_full[1] = False
        feeders(lumen)._invalidate()
        ok(s.wait(s.post("/api/v1/run/resume")))
        run = lumen.get("/api/v1/run").json()
        assert run["placed"] == check_landed(lumen, run) == 4
        assert run["stats"]["empty_picks"] == 1
        assert fed() == ONCE | {1: 2}


def test_a_step_leaves_no_parts_waiting(lumen: TestClient) -> None:
    with connect(lumen) as s:
        set_up(lumen, s)
        fed = Fed(lumen)
        ok(s.wait(s.post("/api/v1/run/start", START | {"step": True})))
        ok(s.wait(s.post("/api/v1/run/step")))
        assert lumen.get("/api/v1/run").json()["placed"] == 2
        assert fed() == {1: 0, 2: 2, 5: 0}


def test_feeding_by_hand_while_a_part_waits(lumen: TestClient) -> None:
    """The Feed button moves the tape on as ever, and the next pick feeds as ever."""
    with connect(lumen) as s:
        fed = paused_ahead(lumen, s)
        ok(s.wait(s.post("/api/v1/feeders/slots/1/feed", {})))
        ok(s.wait(s.post("/api/v1/run/resume")))
        run = lumen.get("/api/v1/run").json()
        assert run["placed"] == check_landed(lumen, run) == 4
        assert fed() == ONCE | {1: 3}


def test_a_pick_by_hand_takes_the_part_waiting(lumen: TestClient) -> None:
    """Even one told not to feed: the run then feeds for its own part."""
    with connect(lumen) as s:
        fed = paused_ahead(lumen, s)
        pick = {"slot_id": "1", "nozzle_id": "N1", "feed": False}
        ok(s.wait(s.post("/api/v1/placement/pick", pick)))
        assert fed()[1] == 1
        assert feeders(lumen).fed_ahead(feeders(lumen).slot("1")) is None


def test_another_part_on_the_feeder_forgets_the_one_waiting(lumen: TestClient) -> None:
    with connect(lumen) as s:
        paused_ahead(lumen, s)
        service = feeders(lumen)
        slot = service.slot("1")
        assert service.fed_ahead(slot) is not None
        uuid = service._found["1"]
        r = s.put(f"/api/v1/feeders/assignments/{uuid}", {"part_id": "EX-R0603-1K"})
        assert r.status_code == 200, r.json()
        assert service.fed_ahead(slot) is None


@pytest.mark.parametrize("drops", [0, 1])
def test_both_nozzles_from_one_feeder(drops: int) -> None:
    """R1 and R2 are the same part: its feeder is fed ahead once, for the first nozzle,
    and the second pick feeds. An empty pick looks first, and never feeds past a part."""
    cfg = config()
    cfg.machine.sim_drops_on_lift = {"N2": drops} if drops else {}
    with TestClient(create_app(cfg)) as client, connect(client) as s:
        set_up(client, s)
        fed = Fed(client)
        ok(s.wait(s.post("/api/v1/run/start", START | {"pick_correction": "off"})))
        run = client.get("/api/v1/run").json()
        assert run["placed"] == 4 and run["stats"]["empty_picks"] == drops
        assert fed() == ONCE | {2: 2 + drops}


def test_an_unanswered_feed_ahead_is_picked_all_the_same(lumen: TestClient) -> None:
    """The feeder's reply is lost though its tape moved: the pick goes on, as when it feeds
    for itself."""
    from picnicplace.machine.errors import FeedNotAnsweredError

    with connect(lumen) as s:
        set_up(lumen, s)
        fed = Fed(lumen)
        bus = feeders(lumen)._need_bus()
        real = bus.start_feed

        async def silent(address: int, mm: float) -> Any:
            await real(address, mm)
            raise FeedNotAnsweredError(f"no feeder answered in slot {address}")

        bus.start_feed = silent
        ok(s.wait(s.post("/api/v1/run/start", START)))
        run = lumen.get("/api/v1/run").json()
        assert run["placed"] == check_landed(lumen, run) == 4
        assert fed() == ONCE
