"""Application factory."""

from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import TypeAdapter
from starlette.responses import Response
from starlette.types import Scope

from picnicplace import __version__
from picnicplace.api import boards as board_routes
from picnicplace.api import calibration as calibration_routes
from picnicplace.api import cameras as camera_routes
from picnicplace.api import feeders as feeder_routes
from picnicplace.api import jobs as job_routes
from picnicplace.api import library as library_routes
from picnicplace.api import placement as placement_routes
from picnicplace.api import recordings as recording_routes
from picnicplace.api import routes, websocket
from picnicplace.api import run as run_routes
from picnicplace.api import setup as setup_routes
from picnicplace.api import wizard as wizard_routes
from picnicplace.api.context import AppContext
from picnicplace.api.fingerprint import openapi_text
from picnicplace.auth import Authenticator
from picnicplace.bringup import BringUpStore
from picnicplace.calibration import CalibrationStore
from picnicplace.camera.manager import CameraManager
from picnicplace.camera.source import Frame
from picnicplace.capture import CaptureStore
from picnicplace.config import Config
from picnicplace.events import EventBus
from picnicplace.feeders.service import FeederService
from picnicplace.feeders.setup import FeederSetupStore
from picnicplace.job.run import JobRunner
from picnicplace.job.store import JobStore
from picnicplace.lease import LeaseManager
from picnicplace.library import Library
from picnicplace.machine.errors import MachineError
from picnicplace.machine.factory import build_driver
from picnicplace.machine.local import LocalProfile, LocalProfileStore
from picnicplace.machine.runout import forget_runout, runout_after_tip_change
from picnicplace.machine.seat_check import check_seats
from picnicplace.machine.service import MachineService
from picnicplace.machine.tips import TipStore
from picnicplace.machine_setup import SetupStore, setup_facts
from picnicplace.operations import OperationManager
from picnicplace.panel import PanelLink
from picnicplace.placement import PlacementService
from picnicplace.presence import PresenceTracker
from picnicplace.recorder import FlightRecorder
from picnicplace.schemas import ClientMessage, ErrorResponse, ServerEvent
from picnicplace.simparts import (
    SIM_DISC_DIAMETER_MM,
    SIM_DISC_THICKNESS_MM,
    SIM_TOKEN,
    PartShape,
    PlacedPart,
)
from picnicplace.tip_picks import TipPicks
from picnicplace.training import TrainedPartStore
from picnicplace.wizard import SetupFacts, Wizard, WizardStore

TITLE = "PicnicPlace Core API"


def create_app(
    config: Config | None = None,
    *,
    pinned: frozenset[str] = frozenset(),
    restart: Callable[[], None] | None = None,
) -> FastAPI:
    """The core's app. ``pinned``: the setup wizard's keys the config file sets itself.
    ``restart``: stops the core and starts it again, with the wizard's choices (given by
    ``picnicd``; without it, the owner restarts the core)."""
    config = config or Config()
    bus = EventBus()
    presence = PresenceTracker(bus, config.presence.grace_period_s)
    operations = OperationManager(bus)
    # This machine's own facts (its discard tray, measured keep-outs, ...), laid over the
    # built-in profile before anything uses it.
    local_store = LocalProfileStore(config.data.local_profile_path)
    applied = local_store.get()
    if applied:
        config.machine.apply_local(applied)
    profile = config.machine.machine_profile
    bundle = build_driver(config.machine)
    driver = bundle.driver
    recorder = FlightRecorder(
        config.data.recordings_dir,
        bus,
        keep=config.recorder.keep,
        max_bytes=config.recorder.max_mb * 1_000_000,
    )
    machine = MachineService(
        profile,
        driver,
        bus,
        presence,
        operations,
        speed_scale=config.machine.speed_scale,
        axis_speed_scale=config.machine.axis_speed_scale,
        recorder=recorder,
    )
    lease = LeaseManager(bus, presence)
    cameras = CameraManager(config, profile, machine.scene)

    async def grab(camera_id: str, after: float, wait_s: float) -> Frame | None:
        hub = cameras.hub(camera_id)
        if hub is None:
            return None
        async with hub.viewer() as source:
            return await source.fresh_frame(after, wait_s)

    machine.use_calibration(CalibrationStore(config.data.calibration_path))
    machine.sim_tips = dict(config.machine.sim_tips)
    machine.camera_lights = {
        camera_id: c.light for camera_id, c in config.cameras.items() if c.light is not None
    }
    machine.use_tips(TipStore(config.data.tips_path))
    machine.on_tip_changed.append(lambda n, tip: forget_runout(machine, n, tip))

    async def after_tip_change(fitted: list[str], changed: list[str]) -> str:
        # How each tip sits, then the runout of each new one.
        seats = await check_seats(machine, fitted)
        return seats + await runout_after_tip_change(machine, changed)

    machine.after_tip_change = after_tip_change
    machine.attach_cameras(grab)
    lease.on_holder_left.append(machine.stop_manual_motion)
    bring_up = BringUpStore(config.data.bringup_path)
    setup = SetupStore(config.data.setup_path)

    def facts() -> SetupFacts:
        return setup_facts(config, setup.get(), pinned, machine.connected, machine.firmware)

    wizard = Wizard(
        machine,
        WizardStore(config.data.wizard_path),
        bring_up,
        enforced=config.machine.driver != "simulator" or config.machine.sim_calibration_limits,
        facts=facts,
    )
    if wizard.enforced:
        machine.limits = wizard.limit
        machine.limited = wizard.limited
    ctx = AppContext(
        config=config,
        auth=Authenticator(config.server.token),
        bus=bus,
        presence=presence,
        operations=operations,
        machine=machine,
        lease=lease,
        cameras=cameras,
        bring_up=bring_up,
        captures=CaptureStore(config.data.captures_dir),
        local_profile=LocalProfile(local_store, config.machine.with_local, profile, applied),
        wizard=wizard,
        setup=setup,
        pinned=pinned,
        restart=restart,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        ctx.library = Library(config.data.library_path)
        ctx.feeders = FeederService(
            machine,
            operations,
            FeederSetupStore(config.data.feeders_path),
            lambda: ctx.library,
            bundle.photon_sim,
        )
        wizard.feeders = ctx.feeders
        ctx.feeders.sim_rail_errors = dict(config.machine.sim_rail_error)
        ctx.feeders.sim_part_height_error = config.machine.sim_part_height_error
        ctx.feeders.sim_empty_pockets = dict(config.machine.sim_empty_pockets)
        ctx.feeders.sim_parts_turned = dict(config.machine.sim_parts_turned)
        if ctx.feeders.sim_parts is not None:
            ctx.feeders.sim_parts.place_shift = dict(config.machine.sim_place_shift)
        disc = config.machine.sim_calibration_disc
        if disc is not None and ctx.feeders.sim_parts is not None:
            ctx.feeders.sim_parts.placed.append(
                PlacedPart(
                    PartShape(disc=SIM_DISC_DIAMETER_MM, height=SIM_DISC_THICKNESS_MM),
                    disc[0],
                    disc[1],
                    0.0,
                )
            )
        token = config.machine.sim_calibration_token
        if token is not None and ctx.feeders.sim_parts is not None:
            d, opening, thick = SIM_TOKEN
            shape = PartShape(disc=d, opening=opening, height=thick)
            ctx.feeders.sim_parts.placed.append(PlacedPart(shape, token[0], token[1], 0.0))
        paper = config.machine.sim_paper
        if paper is not None and ctx.feeders.sim_parts is not None:
            ctx.feeders.sim_parts.placed.append(
                PlacedPart(
                    PartShape(disc=paper[2], height=SIM_DISC_THICKNESS_MM),
                    paper[0],
                    paper[1],
                    0.0,
                )
            )
        ctx.placement = PlacementService(
            machine,
            ctx.feeders,
            lambda: ctx.library,
            config.machine.pick_correction,
            TrainedPartStore(config.data.trained_parts_path, config.data.trained_frames_dir),
            TipPicks(config.data.tip_picks_path),
        )
        jobs = JobStore(config.data.jobs_dir, config.data.setups_dir)
        ctx.runner = JobRunner(
            machine,
            ctx.feeders,
            ctx.placement,
            lambda: ctx.library,
            jobs,
            config.machine.sim_board_error,
        )
        ctx.runner.record_runs = config.recorder.record_runs
        ctx.placement.sniff_heights = config.machine.sniff_heights
        ctx.placement.place_press = config.machine.place_press
        ctx.placement.pick_press = config.machine.pick_press
        ctx.placement.train_new = config.machine.train_new
        ctx.runner.sniff_board = config.machine.sniff_heights
        ctx.runner.check_placements = config.machine.check_placements
        ctx.runner.sim_board_bump = config.machine.sim_board_bump
        ctx.runner.checks_dir = config.data.dir.expanduser() / "run-checks"
        ctx.runner.run_path = config.data.dir.expanduser() / "run.json"
        ctx.runner.restore()
        recorder.snapshot = recording_routes.snapshot_builder(ctx, jobs.get)
        await machine.start()
        if config.panel.port:
            ctx.panel = PanelLink.serial(
                config.panel.port,
                machine=machine,
                lease=lease,
                presence=presence,
                bus=bus,
                runner=lambda: ctx.runner,
            )
            ctx.panel.start()
        try:
            yield
        finally:
            if ctx.panel is not None:
                await ctx.panel.stop()
                ctx.panel = None
            recorder.stop("the core stopped")
            ctx.library.close()
            ctx.library = None
            ctx.feeders = None
            wizard.feeders = None
            ctx.placement = None
            ctx.runner = None
            await cameras.shutdown()
            await operations.shutdown()
            await presence.shutdown()
            await machine.shutdown()
            await bundle.shutdown()

    app = FastAPI(title=TITLE, version=__version__, lifespan=lifespan)
    app.state.ctx = ctx
    app.include_router(routes.public)
    app.include_router(routes.router)
    app.include_router(camera_routes.router)
    app.include_router(library_routes.router)
    app.include_router(board_routes.router)
    app.include_router(job_routes.router)
    app.include_router(feeder_routes.router)
    app.include_router(placement_routes.router)
    app.include_router(placement_routes.media)
    app.include_router(run_routes.media)
    app.include_router(run_routes.router)
    app.include_router(calibration_routes.router)
    app.include_router(wizard_routes.router)
    app.include_router(setup_routes.router)
    app.include_router(recording_routes.router)
    app.include_router(websocket.router)

    @app.exception_handler(MachineError)
    async def _machine_error(_request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, MachineError)
        body = ErrorResponse(detail=str(exc), code=exc.code)
        return JSONResponse(body.model_dump(), status_code=exc.http_status)

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            app.openapi_schema = build_openapi(app)
        return app.openapi_schema

    app.openapi = openapi

    if config.server.studio_dir is not None:
        app.mount("/", StudioFiles(directory=config.server.studio_dir, html=True), name="studio")

    return app


class StudioFiles(StaticFiles):
    """The built Studio. Its pages must be re-checked on every load, or browsers keep an
    old page after an update (asset files have content hashes in their names, so they
    can be cached)."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if response.media_type == "text/html":
            response.headers["Cache-Control"] = "no-cache"
        return response


def build_openapi(app: FastAPI) -> dict[str, Any]:
    """OpenAPI document, extended with the WebSocket message schemas."""
    schema = get_openapi(
        title=TITLE,
        version=__version__,
        description=(
            "REST API for PicnicPlace Core. Live state streams over the WebSocket at "
            "`/api/v1/events`; its messages are described by the `ServerEvent` and "
            "`ClientMessage` schemas."
        ),
        routes=app.routes,
    )
    schemas: dict[str, Any] = schema.setdefault("components", {}).setdefault("schemas", {})
    ref = "#/components/schemas/{model}"
    for name, adapter in (
        ("ServerEvent", TypeAdapter(ServerEvent)),
        ("ClientMessage", TypeAdapter(ClientMessage)),
    ):
        adapter_any: TypeAdapter[Any] = adapter
        sub = adapter_any.json_schema(ref_template=ref, mode="serialization")
        schemas.update(sub.pop("$defs", {}))
        if "$ref" in sub and sub["$ref"] == ref.format(model=name):
            continue
        schemas[name] = sub
    return schema


def openapi_json(app: FastAPI | None = None) -> str:
    return openapi_text((app or create_app()).openapi())
