"""One-off: load the last days of hourly history into the XML history and PostgreSQL.

The regular poll only ever sees the current hour, so a fresh history starts
empty. This fetches the API's hourly series instead and adds every past hour
that is not stored yet, to the XML history file and (if POSTGRES_HOST is set)
to the database; hours already collected are left as they are, and forecast
hours (later than now) are skipped.

    docker compose run --rm air-quality-collector air-quality-backfill --days 7
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime

from air_quality_collector import PARAMETERS
from air_quality_collector.client import FetchError, build_history_url, fetch_url
from air_quality_collector.config import ConfigError, Settings
from air_quality_collector.database import Database, DatabaseError, parse_measured_at
from air_quality_collector.storage import PayloadError, append_history

MAX_PAST_DAYS = 92  # Open-Meteo's limit for past_days


def hourly_rows(payload: bytes, now: datetime) -> list[dict]:
    """Turn the API's column-wise `hourly` block into one dict per past hour."""
    try:
        hourly = json.loads(payload)["hourly"]
        times = hourly["time"]
        columns = [hourly[name] for name in PARAMETERS]
    except (ValueError, KeyError, TypeError) as exc:
        raise FetchError(f"unexpected API response: {exc}") from exc
    rows = []
    for i, time in enumerate(times):
        values = {name: column[i] for name, column in zip(PARAMETERS, columns, strict=True)}
        if any(v is None for v in values.values()):
            continue  # the API has no value for that hour
        if parse_measured_at(time) > now:
            continue  # forecast, not a measurement yet
        rows.append({"time": time, **values})
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="air-quality-backfill", description=__doc__.split("\n")[0]
    )
    parser.add_argument("--days", type=int, default=7, help="past days to load (default: 7)")
    args = parser.parse_args(argv)
    if not 1 <= args.days <= MAX_PAST_DAYS:
        parser.error(f"--days must be between 1 and {MAX_PAST_DAYS}")

    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2

    try:
        payload = fetch_url(build_history_url(settings, args.days), settings)
        rows = hourly_rows(payload, datetime.now(UTC))
    except FetchError as exc:
        print(f"fetching history failed: {exc}", file=sys.stderr)
        return 1

    first, last = (rows[0]["time"], rows[-1]["time"]) if rows else ("-", "-")
    print(f"{len(rows)} hours from {first} to {last}")

    try:
        added = append_history(
            settings.history_path, rows, settings.latitude, settings.longitude, overwrite=False
        )
    except (PayloadError, OSError) as exc:
        print(f"writing {settings.history_path} failed: {exc}", file=sys.stderr)
        return 1
    print(f"{settings.history_path}: {added} added, {len(rows) - added} already there")

    if not settings.postgres_host:
        print("POSTGRES_HOST is not set: PostgreSQL skipped")
        return 0
    database = Database(settings)
    inserted = 0
    try:
        for row in rows:
            inserted += database.save(row, overwrite=False)
    except DatabaseError as exc:
        print(f"storing history failed after {inserted} rows: {exc}", file=sys.stderr)
        return 1
    finally:
        database.close()
    print(f"PostgreSQL: {inserted} inserted, {len(rows) - inserted} already stored")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
