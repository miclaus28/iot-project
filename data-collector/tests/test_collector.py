import json
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import psycopg
import pytest

from air_quality_collector import main as main_module
from air_quality_collector.client import FetchError, build_url
from air_quality_collector.config import ConfigError, Settings
from air_quality_collector.database import (
    SCHEMA,
    UPSERT,
    Database,
    DatabaseError,
    parse_measured_at,
)
from air_quality_collector.storage import (
    PayloadError,
    append_history,
    build_xml,
    convert_json_to_xml,
    save_raw_json,
)

SAMPLE = {
    "latitude": 46.7712,
    "longitude": 23.6236,
    "current_units": {"european_aqi": "", "pm2_5": "μg/m³", "pm10": "μg/m³"},
    "current": {
        "time": "2026-11-04T20:00",
        "interval": 3600,
        "european_aqi": 34,
        "pm2_5": 8.4,
        "pm10": 18.2,
    },
}
RAW = json.dumps(SAMPLE, ensure_ascii=False).encode()


def test_settings_defaults_and_overrides():
    assert Settings.from_env({}).poll_interval_seconds == 60
    settings = Settings.from_env({"POLL_INTERVAL_SECONDS": "15", "DATA_DIR": "/data"})
    assert settings.poll_interval_seconds == 15
    assert settings.xml_path == Path("/data/air_quality.xml")


@pytest.mark.parametrize(
    "env",
    [{"POLL_INTERVAL_SECONDS": "abc"}, {"POLL_INTERVAL_SECONDS": "0"}, {"LATITUDE": "91"}],
)
def test_settings_reject_bad_values(env):
    with pytest.raises(ConfigError):
        Settings.from_env(env)


def test_build_url_matches_spec():
    assert build_url(Settings()) == (
        "https://air-quality-api.open-meteo.com/v1/air-quality"
        "?latitude=46.7712&longitude=23.6236&current=european_aqi,pm2_5,pm10"
    )


def test_xml_contains_only_the_three_parameters():
    root = ET.fromstring(build_xml(SAMPLE))
    assert root.tag == "air_quality"
    assert root.attrib == {"time": "2026-11-04T20:00"}
    assert [(child.tag, child.text) for child in root] == [
        ("european_aqi", "34"),
        ("pm2_5", "8.4"),
        ("pm10", "18.2"),
    ]
    assert root.find("pm2_5").get("unit") == "μg/m³"


@pytest.mark.parametrize(
    "payload",
    [
        {"error": True, "reason": "bad latitude"},
        {"current": {"european_aqi": 1, "pm2_5": 2}},
        {"current": {"european_aqi": 1, "pm2_5": None, "pm10": 3}},
    ],
)
def test_xml_rejects_incomplete_payload(payload):
    with pytest.raises(PayloadError):
        build_xml(payload)


def test_json_is_saved_verbatim_and_overwritten(tmp_path):
    path = tmp_path / "nested" / "aq.json"
    save_raw_json(b'{"old": 1}', path)
    save_raw_json(RAW, path)
    assert path.read_bytes() == RAW
    assert list(path.parent.iterdir()) == [path]  # no temp files left behind


def test_invalid_json_does_not_overwrite(tmp_path):
    path = tmp_path / "aq.json"
    save_raw_json(RAW, path)
    with pytest.raises(PayloadError):
        save_raw_json(b"<html>502</html>", path)
    assert path.read_bytes() == RAW


def test_convert_reads_json_file(tmp_path):
    json_path, xml_path = tmp_path / "aq.json", tmp_path / "aq.xml"
    save_raw_json(RAW, json_path)
    values = convert_json_to_xml(json_path, xml_path)
    assert values == {"time": "2026-11-04T20:00", "european_aqi": 34, "pm2_5": 8.4, "pm10": 18.2}
    assert ET.parse(xml_path).getroot().find("pm10").text == "18.2"


def test_collect_once_success_and_failure(tmp_path):
    settings = Settings(data_dir=tmp_path)
    with mock.patch.object(main_module, "fetch_raw", return_value=RAW):
        assert main_module.collect_once(settings) is True
    before = settings.xml_path.read_bytes()

    with mock.patch.object(main_module, "fetch_raw", side_effect=FetchError("down")):
        assert main_module.collect_once(settings) is False
    assert settings.xml_path.read_bytes() == before


VALUES = {"time": "2026-11-04T20:00", "european_aqi": 34, "pm2_5": 8.4, "pm10": 18.2}


def test_settings_postgres_is_optional():
    assert Settings.from_env({}).postgres_host == ""
    settings = Settings.from_env({"POSTGRES_HOST": "postgres", "POSTGRES_PORT": "5433"})
    assert (settings.postgres_host, settings.postgres_port) == ("postgres", 5433)


def test_measured_at_is_read_as_utc():
    assert parse_measured_at("2026-11-04T20:00") == datetime(2026, 11, 4, 20, tzinfo=UTC)
    with pytest.raises(DatabaseError):
        parse_measured_at(None)


def test_database_creates_schema_once_and_upserts():
    database = Database(Settings(postgres_host="db"))
    with mock.patch.object(psycopg, "connect") as connect:
        database.save(VALUES)
        database.save(VALUES)
    conn = connect.return_value
    assert connect.call_count == 1
    assert [call.args[0] for call in conn.execute.call_args_list] == [SCHEMA, UPSERT, UPSERT]
    assert conn.execute.call_args.args[1] == {
        "measured_at": datetime(2026, 11, 4, 20, tzinfo=UTC),
        "latitude": 46.7712,
        "longitude": 23.6236,
        "european_aqi": 34,
        "pm2_5": 8.4,
        "pm10": 18.2,
    }


def test_database_reconnects_when_the_kept_connection_died():
    database = Database(Settings(postgres_host="db"))
    dead, fresh = mock.Mock(), mock.Mock()
    with mock.patch.object(psycopg, "connect", side_effect=[dead, fresh]):
        database.save(VALUES)
        dead.execute.side_effect = psycopg.OperationalError("server closed the connection")
        database.save(VALUES)
    dead.close.assert_called_once()
    assert fresh.execute.call_args.args[0] == UPSERT


def test_database_unreachable_raises_database_error():
    database = Database(Settings(postgres_host="db"))
    with mock.patch.object(psycopg, "connect", side_effect=psycopg.OperationalError("refused")):
        with pytest.raises(DatabaseError):
            database.save(VALUES)


def test_collect_once_stores_in_database_after_the_files(tmp_path):
    settings = Settings(data_dir=tmp_path)
    database = mock.Mock()
    with mock.patch.object(main_module, "fetch_raw", return_value=RAW):
        assert main_module.collect_once(settings, database) is True
    database.save.assert_called_once_with(VALUES)

    # A database failure is reported, but the files are still written.
    settings.xml_path.unlink()
    database.save.side_effect = DatabaseError("down")
    with mock.patch.object(main_module, "fetch_raw", return_value=RAW):
        assert main_module.collect_once(settings, database) is False
    assert settings.json_path.read_bytes() == RAW
    assert settings.xml_path.exists()

    # A failed fetch stores nothing.
    database.reset_mock()
    with mock.patch.object(main_module, "fetch_raw", side_effect=FetchError("down")):
        assert main_module.collect_once(settings, database) is False
    database.save.assert_not_called()


def test_backfill_keeps_only_complete_past_hours():
    from air_quality_collector.backfill import hourly_rows

    payload = json.dumps({"hourly": {
        "time": ["2026-11-04T19:00", "2026-11-04T20:00", "2026-11-04T21:00"],
        "european_aqi": [30, None, 40],
        "pm2_5": [7.0, 8.0, 9.0],
        "pm10": [15.0, 16.0, 17.0],
    }}).encode()
    now = datetime(2026, 11, 4, 20, 30, tzinfo=UTC)
    # 20:00 has no EAQI, 21:00 is still a forecast.
    assert hourly_rows(payload, now) == [
        {"time": "2026-11-04T19:00", "european_aqi": 30, "pm2_5": 7.0, "pm10": 15.0}
    ]
    with pytest.raises(FetchError):
        hourly_rows(b'{"current": {}}', now)


def test_database_backfill_never_overwrites():
    from air_quality_collector.database import INSERT_MISSING

    database = Database(Settings(postgres_host="db"))
    with mock.patch.object(psycopg, "connect") as connect:
        connect.return_value.execute.return_value.rowcount = 0
        assert database.save(VALUES, overwrite=False) is False
    assert connect.return_value.execute.call_args.args[0] == INSERT_MISSING


def test_history_keeps_one_entry_per_hour_in_time_order(tmp_path):
    path = tmp_path / "history.xml"
    later = {**VALUES, "time": "2026-11-04T21:00"}
    assert append_history(path, [later], 46.7712, 23.6236) == 1
    assert append_history(path, [VALUES], 46.7712, 23.6236) == 1
    # Same hour again: replaced with the newer values.
    assert append_history(path, [{**later, "european_aqi": 50}], 46.7712, 23.6236) == 1
    # The backfill never replaces an hour that is there.
    assert append_history(path, [{**VALUES, "pm10": 1}], 46.7712, 23.6236, overwrite=False) == 0

    root = ET.parse(path).getroot()
    assert root.tag == "air_quality_history"
    entries = root.findall("measurement")
    assert [e.get("time") for e in entries] == ["2026-11-04T20:00", "2026-11-04T21:00"]
    assert entries[0].find("pm10").text == "18.2"
    assert entries[1].find("european_aqi").text == "50"
    assert entries[0].get("latitude") == "46.7712"


def test_history_refuses_to_overwrite_a_corrupt_file(tmp_path):
    path = tmp_path / "history.xml"
    path.write_text("<air_quality_history>")
    with pytest.raises(PayloadError):
        append_history(path, [VALUES], 46.7712, 23.6236)
    assert path.read_text() == "<air_quality_history>"


def test_collect_once_appends_to_history(tmp_path):
    settings = Settings(data_dir=tmp_path)
    with mock.patch.object(main_module, "fetch_raw", return_value=RAW):
        assert main_module.collect_once(settings) is True
        assert main_module.collect_once(settings) is True
    assert len(ET.parse(settings.history_path).getroot().findall("measurement")) == 1
