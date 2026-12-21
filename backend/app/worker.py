"""Standalone ModelGuard worker process: ``python -m app.worker``.

Runs durable jobs (eval / probe runs) from the ``jobs`` table with lease-based
claims plus the notification and OTLP outbox loops. Use ``--once`` to recover
leases, execute at most one job and drain due outbox rows, then exit.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from contextlib import suppress

from .bootstrap import bootstrap
from .config import Settings, get_settings
from .db import make_engine, make_session_factory
from .services.jobs import WorkerRuntime
from .services.notifications import NotificationDispatcher
from .services.notifications import process_due as process_notifications
from .services.retention import RetentionWorker, run_retention
from .services.telemetry_export import OtlpExporter
from .services.telemetry_export import process_due as process_exports
from .services.upstream_http import close_upstream_clients

logger = logging.getLogger("modelguard.worker")


async def process_outbox_once(factory, settings: Settings) -> dict[str, object]:
    stats: dict[str, object] = {}
    if settings.notification_worker_enabled:
        try:
            stats["notifications"] = await process_notifications(factory, settings)
        except Exception:  # pragma: no cover - outbox failures are retried on the next pass
            logger.exception("Notification outbox pass failed")
    if settings.otlp_worker_enabled and settings.otlp_export_enabled:
        try:
            stats["exports"] = await process_exports(factory, settings)
        except Exception:  # pragma: no cover
            logger.exception("OTLP export pass failed")
    return stats


async def run_worker(settings: Settings, *, once: bool = False) -> int:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings)
    factory = make_session_factory(engine, settings)
    bootstrap(engine, factory, settings)
    runtime = WorkerRuntime(factory, settings, worker_kind="worker")
    try:
        if once:
            stats = await runtime.run_once()
            stats["outbox"] = await process_outbox_once(factory, settings)
            if settings.retention_enabled:
                stats["retention"] = await asyncio.to_thread(run_retention, factory, settings, trigger="worker-once")
            logger.info("Worker once pass: %s", stats)
            return 0
        dispatcher = NotificationDispatcher(factory, settings)
        exporter = OtlpExporter(factory, settings)
        retention = RetentionWorker(factory, settings)
        dispatcher.start()
        exporter.start()
        retention.start()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with suppress(NotImplementedError, RuntimeError):  # pragma: no cover - Windows
                loop.add_signal_handler(sig, runtime.request_stop)
        try:
            await runtime.run_forever()
        finally:
            await retention.stop()
            await exporter.stop()
            await dispatcher.stop()
        return 0
    finally:
        await close_upstream_clients()
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ModelGuard background worker")
    parser.add_argument("--once", action="store_true", help="Run one job/outbox pass, then exit")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        return asyncio.run(run_worker(get_settings(), once=args.once))
    except KeyboardInterrupt:  # pragma: no cover
        return 0


if __name__ == "__main__":
    sys.exit(main())
