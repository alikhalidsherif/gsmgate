from __future__ import annotations

import asyncio
import logging
import shutil
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.adapters.fake import FakeBackend
from app.api import admin, calls, dev, events, health, menus, messages, profiles, recordings
from app.core.config import Settings
from app.core.errors import install_error_handlers
from app.core.logging import setup_logging
from app.domain.events import EventBus
from app.domain.gateway_state import GatewayRuntime
from app.domain.policies import HourRateLimiter
from app.services.call_controller import CallController
from app.services.menu_library import register_builtin_menus
from app.services.message_service import MessageService
from app.services.profiles import ProfileStore
from app.workers.reconciler import Reconciler

log = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    setup_logging(settings.log_level)

    from app.adapters.storage.database import build_engine, ensure_dirs, init_schema, make_session_factory

    ensure_dirs(settings)
    engine = build_engine(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await init_schema(engine)
        session_factory = make_session_factory(engine)
        bus = EventBus()
        runtime = GatewayRuntime(settings.phone_device, armed=settings.armed)
        runtime.kill_switch = settings.kill_switch
        backend = _build_backend(settings)
        rate_limiter = HourRateLimiter()
        # Cross-call memory: caller profiles and multi-call sessions.
        profile_store = ProfileStore(settings, session_factory) if settings.memory_enabled else None
        controller = CallController(
            settings, backend, bus, runtime, session_factory, rate_limiter, profiles=profile_store
        )
        register_builtin_menus(controller, settings)
        messages_service = MessageService(settings, session_factory)
        # Share one TTS instance: a second Kokoro would load a second copy of
        # the model into memory (1.3 GB RSS already on this box).
        controller.tts = messages_service.tts

        app.state.settings = settings
        app.state.engine = engine
        app.state.session_factory = session_factory
        app.state.bus = bus
        app.state.runtime = runtime
        app.state.backend = backend
        app.state.controller = controller
        app.state.messages = messages_service
        app.state.profiles = profile_store

        def persist_runtime() -> None:
            """Keep arm/kill state across restarts, in .env."""
            if not settings.persist_state:
                return
            from pathlib import Path

            path = Path(".env")
            if not path.exists():
                return
            lines = path.read_text().splitlines()
            wanted = {
                "GSMGATE_ARMED": "true" if runtime.armed else "false",
                "GSMGATE_KILL_SWITCH": "true" if runtime.kill_switch else "false",
            }
            seen = set()
            for i, line in enumerate(lines):
                key = line.split("=", 1)[0].strip()
                if key in wanted:
                    lines[i] = f"{key}={wanted[key]}"
                    seen.add(key)
            for key, value in wanted.items():
                if key not in seen:
                    lines.append(f"{key}={value}")
            path.write_text("\n".join(lines) + "\n")

        app.state.persist_runtime = persist_runtime

        await backend.start()
        runtime.transition(_initial_state(backend))
        await controller.start_worker()
        # Warm the TTS model in the background so the first message request
        # doesn't pay the ~40s load cost mid-conversation.
        preload_task = asyncio.get_running_loop().create_task(messages_service.preload())
        stt_preload_task = asyncio.get_running_loop().create_task(controller.preload_stt())
        reconciler = Reconciler(settings, backend, runtime, bus, controller)
        reconciler_task = asyncio.get_running_loop().create_task(reconciler.run())
        try:
            yield
        finally:
            preload_task.cancel()
            stt_preload_task.cancel()
            reconciler_task.cancel()
            await controller.shutdown()
            await backend.stop()
            await engine.dispose()

    app = FastAPI(title="gsmgate", version="0.1.0", lifespan=lifespan)
    app.include_router(health.router)
    app.include_router(messages.router)
    app.include_router(calls.router)
    app.include_router(menus.router)
    app.include_router(events.router)
    app.include_router(admin.router)
    app.include_router(profiles.router)
    app.include_router(dev.router)
    app.include_router(recordings.router)
    install_error_handlers(app)
    return app


def _build_backend(settings: Settings):
    if settings.backend == "fake":
        return FakeBackend(recordings_dir=settings.recordings_dir)
    if settings.backend == "asterisk":
        from app.adapters.chan_mobile import ChanMobileBackend

        return ChanMobileBackend(settings)
    raise ValueError(f"unknown backend '{settings.backend}' (expected 'fake' or 'asterisk')")


def _initial_state(backend) -> str:
    from app.domain.gateway_state import GatewayState

    return GatewayState.AVAILABLE if getattr(backend, "connected", True) else GatewayState.OFFLINE


def create_default_app() -> FastAPI:
    ffmpeg_hint = "ffmpeg" if shutil.which("ffmpeg") else "no-ffmpeg"
    log.info("starting_gsmgate", extra={"audio_tools": ffmpeg_hint})
    return create_app()

