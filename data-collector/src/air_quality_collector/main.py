"""Entry point: poll the API on a fixed interval until asked to stop."""

from __future__ import annotations

import logging
import signal
import sys
import threading
import time

from air_quality_collector.client import FetchError, build_url, fetch_raw
from air_quality_collector.config import ConfigError, Settings
from air_quality_collector.database import Database, DatabaseError
from air_quality_collector.storage import (
    PayloadError,
    append_history,
    convert_json_to_xml,
    save_raw_json,
)

log = logging.getLogger("air_quality_collector")


def collect_once(settings: Settings, database: Database | None = None) -> bool:
    """Run one fetch -> JSON -> XML -> XML history (-> PostgreSQL) cycle.

    Returns True on success.

    A failed cycle leaves the previous files in place. The database is written
    last, so a database failure never affects the files.
    """
    try:
        raw = fetch_raw(settings)
        save_raw_json(raw, settings.json_path)
        values = convert_json_to_xml(settings.json_path, settings.xml_path)
        append_history(settings.history_path, [values], settings.latitude, settings.longitude)
    except (FetchError, PayloadError) as exc:
        log.error("collection failed: %s", exc)
        return False
    except OSError as exc:
        log.error("could not write output files: %s", exc)
        return False
    log.info("collected %s", " ".join(f"{k}={v}" for k, v in values.items()))
    if database is not None:
        try:
            database.save(values)
        except DatabaseError as exc:
            log.error("files updated, but storing in PostgreSQL failed: %s", exc)
            return False
    return True


def run(settings: Settings, stop: threading.Event, database: Database | None = None) -> None:
    interval = settings.poll_interval_seconds
    next_run = time.monotonic()
    while not stop.is_set():
        collect_once(settings, database)
        # Fixed-rate schedule: a slow request does not push later polls back.
        next_run += interval
        delay = next_run - time.monotonic()
        if delay < 0:  # overran one or more slots; restart the schedule from now
            next_run = time.monotonic()
            delay = 0
        stop.wait(delay)


def main() -> int:
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )

    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())

    log.info(
        "starting: every %gs, %s -> %s, %s, %s",
        settings.poll_interval_seconds,
        build_url(settings),
        settings.json_path,
        settings.xml_path,
        settings.history_path,
    )
    database = Database(settings) if settings.postgres_host else None
    if database is None:
        log.info("POSTGRES_HOST is not set: history is not stored in PostgreSQL")
    else:
        log.info(
            "history -> postgresql://%s@%s:%d/%s",
            settings.postgres_user,
            settings.postgres_host,
            settings.postgres_port,
            settings.postgres_db,
        )
    try:
        run(settings, stop, database)
    finally:
        if database is not None:
            database.close()
    log.info("stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
