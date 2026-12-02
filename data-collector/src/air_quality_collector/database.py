"""PostgreSQL history of the collected values.

The JSON and XML files only ever hold the latest reading; this table keeps one
row per location and measurement hour, so the history survives the overwrites.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import psycopg

from air_quality_collector.config import Settings

CONNECT_TIMEOUT_SECONDS = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS air_quality_measurements (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    measured_at  timestamptz      NOT NULL,  -- hour the values belong to (API 'time')
    latitude     double precision NOT NULL,  -- requested location
    longitude    double precision NOT NULL,
    european_aqi integer          NOT NULL,  -- EAQI
    pm2_5        double precision NOT NULL,  -- μg/m³
    pm10         double precision NOT NULL,  -- μg/m³
    collected_at timestamptz      NOT NULL DEFAULT now(),  -- last poll that wrote the row
    UNIQUE (measured_at, latitude, longitude)
)
"""

# The API repeats the same hour on every poll within it, and may still revise
# the values: keep a single row per hour and location, with the latest values.
UPSERT = """
INSERT INTO air_quality_measurements
    (measured_at, latitude, longitude, european_aqi, pm2_5, pm10)
VALUES
    (%(measured_at)s, %(latitude)s, %(longitude)s, %(european_aqi)s, %(pm2_5)s, %(pm10)s)
ON CONFLICT (measured_at, latitude, longitude) DO UPDATE SET
    european_aqi = EXCLUDED.european_aqi,
    pm2_5        = EXCLUDED.pm2_5,
    pm10         = EXCLUDED.pm10,
    collected_at = now()
"""


# Backfilled hours never replace a row the regular poll already wrote.
INSERT_MISSING = """
INSERT INTO air_quality_measurements
    (measured_at, latitude, longitude, european_aqi, pm2_5, pm10)
VALUES
    (%(measured_at)s, %(latitude)s, %(longitude)s, %(european_aqi)s, %(pm2_5)s, %(pm10)s)
ON CONFLICT (measured_at, latitude, longitude) DO NOTHING
"""


class DatabaseError(RuntimeError):
    """The measurement could not be stored in PostgreSQL."""


def parse_measured_at(value: Any) -> datetime:
    """Turn the API's 'time' ("2026-11-04T20:00", GMT) into an aware datetime."""
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise DatabaseError(f"unusable measurement time {value!r}") from None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


class Database:
    """One long-lived connection, opened on first use and reopened after a failure."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._conn: psycopg.Connection | None = None

    def _connect(self) -> psycopg.Connection:
        s = self._settings
        conn = psycopg.connect(
            host=s.postgres_host,
            port=s.postgres_port,
            dbname=s.postgres_db,
            user=s.postgres_user,
            password=s.postgres_password,
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            application_name="air-quality-collector",
            autocommit=True,
        )
        try:
            conn.execute(SCHEMA)
        except BaseException:
            conn.close()
            raise
        return conn

    def save(self, values: dict[str, Any], *, overwrite: bool = True) -> bool:
        """Store one reading, as returned by `storage.convert_json_to_xml`.

        With overwrite=False an hour that is already stored is left untouched.
        Returns whether a row was inserted or updated.
        """
        row = {
            "measured_at": parse_measured_at(values.get("time")),
            "latitude": self._settings.latitude,
            "longitude": self._settings.longitude,
            "european_aqi": values["european_aqi"],
            "pm2_5": values["pm2_5"],
            "pm10": values["pm10"],
        }
        # A connection kept since the previous poll may have died meanwhile
        # (PostgreSQL restarted, idle timeout): retry once on a fresh one.
        attempts = 2 if self._conn is not None else 1
        for attempt in range(1, attempts + 1):
            try:
                if self._conn is None:
                    self._conn = self._connect()
                cursor = self._conn.execute(UPSERT if overwrite else INSERT_MISSING, row)
                return cursor.rowcount != 0
            except psycopg.OperationalError as exc:
                self.close()
                if attempt == attempts:
                    raise DatabaseError(str(exc).strip()) from exc
            except psycopg.Error as exc:
                self.close()
                raise DatabaseError(str(exc).strip()) from exc

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except psycopg.Error:
                pass
