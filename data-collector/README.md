# air-quality-collector

Polls the [Open-Meteo air quality API](https://open-meteo.com/en/docs/air-quality-api)
on a fixed interval, keeps three files up to date in the `data/` folder next to
`docker-compose.yml` and stores the history in PostgreSQL:

| File               | Content                                                    |
|--------------------|------------------------------------------------------------|
| `air_quality.json` | The whole raw API response, byte for byte                  |
| `air_quality.xml`  | Only `european_aqi`, `pm2_5` and `pm10`, built from the JSON |
| `air_quality_history.xml` | Every collected hour, oldest first (see below)     |

All files are rewritten on every poll (atomically, so readers never see a partial file).

```xml
<?xml version='1.0' encoding='utf-8'?>
<air_quality time="2026-11-16T16:00">
  <european_aqi unit="EAQI">35</european_aqi>
  <pm2_5 unit="μg/m³">12.3</pm2_5>
  <pm10 unit="μg/m³">16.8</pm10>
</air_quality>
```

`time` is the hour the values belong to, as reported by the API (GMT).

`air_quality_history.xml` gains one `<measurement>` per hour and location. The
API returns the same hour on every poll within it, so a repeated poll replaces
that hour's entry with the newest values instead of adding a duplicate:

```xml
<air_quality_history>
  <measurement time="2026-11-25T00:00" latitude="46.7712" longitude="23.6236">
    <european_aqi unit="EAQI">21</european_aqi>
    <pm2_5 unit="μg/m³">5.7</pm2_5>
    <pm10 unit="μg/m³">6.9</pm10>
  </measurement>
  ...
</air_quality_history>
```

Because the files only hold the latest reading, every successful poll is also
stored in PostgreSQL, in the `air_quality_measurements` table:

| Column         | Type               | Content                                         |
|----------------|--------------------|-------------------------------------------------|
| `id`           | `bigint`           | Primary key                                     |
| `measured_at`  | `timestamptz`      | Hour the values belong to (the XML `time`)      |
| `latitude` / `longitude` | `double precision` | Location that was requested           |
| `european_aqi` | `integer`          | EAQI                                            |
| `pm2_5` / `pm10` | `double precision` | μg/m³                                         |
| `collected_at` | `timestamptz`      | Last poll that wrote the row                    |

There is one row per location and hour: the API returns the same hour on every
poll within it, so a repeated poll updates that hour's row instead of adding one.

## Run with Docker Compose

Run from the repository root, where `docker-compose.yml` and `.env` live:

```sh
cp .env.example .env        # already done if .env exists
mkdir -p data && sudo chown 1000:1000 data   # the collector runs as uid 1000
docker compose up -d --build
docker compose logs -f air-quality-collector
cat data/air_quality.xml
docker compose exec postgres sh -c \
  'psql -U $POSTGRES_USER -d $POSTGRES_DB -c "SELECT * FROM air_quality_measurements ORDER BY measured_at"'
```

The files live in `./data` on the host, bind-mounted at `/data` in the
container. If Docker creates the folder itself it belongs to root and the
collector cannot write to it, hence the `chown` above. Another service in the
stack reads the files by mounting the same folder:

```yaml
    volumes:
      - ./data:/data:ro
```

The database lives in the named volume `postgres_data`. Other services in the
stack reach it at `postgres:5432` with the credentials from `.env`; the port is
not published on the host.

## Grafana dashboard

The stack includes Grafana at `http://<host>:3002/grafana/` (port `GRAFANA_PORT`),
logging in with `GRAFANA_ADMIN_USER` / `GRAFANA_ADMIN_PASSWORD` (default
`admin` / `admin`, which Grafana asks you to change). Everything is provisioned
from `grafana/` in the repository root, so nothing needs clicking together:

- `grafana/provisioning/datasources/postgres.yml`: the PostgreSQL data source,
  using the `POSTGRES_*` credentials from `.env`.
- `grafana/dashboards/air-quality.json`: the **Air quality** dashboard (also the
  home page): three rows of EAQI / PM2.5 / PM10 gauges (latest value, average
  and peak over the selected time range), coloured by EAQI band, and EAQI and
  PM time series.
  A *Location* selector at the top picks between locations if `LATITUDE` /
  `LONGITUDE` were changed over time.

The dashboard is read-only in the UI; to change it, edit the JSON file (Grafana
reloads it within 30 s), or save a copy under another name in the UI.

### Email alerts

Grafana emails `GRAFANA_ALERT_EMAIL` through Gmail (`GRAFANA_SMTP_USER` with a
Gmail [app password](https://myaccount.google.com/apppasswords) in
`GRAFANA_SMTP_PASSWORD`) when the latest stored value goes above the start of
the EAQI "moderate" band, and again when it drops back:

| Rule                   | Threshold   |
| ---------------------- | ----------- |
| `EAQI above 40`        | EAQI > 40   |
| `PM2.5 above 20 μg/m³` | > 20 μg/m³  |
| `PM10 above 40 μg/m³`  | > 40 μg/m³  |

Rules are checked every 5 minutes and repeat every 4 hours while firing. They
live in `grafana/provisioning/alerting/rules.yml` (the contact point and
notification policy in `contact-points.yml`); the latest-value gauges' info
text states the same thresholds, so change both together. Restart Grafana
(`docker compose restart grafana`) after editing.

### Loading past days

The regular poll only stores the current hour, so a new database and XML history
start empty. To fill both in with the hourly history the API still has (up to 92 days back):

```sh
docker compose run --rm air-quality-collector air-quality-backfill --days 7
```

Hours that are already stored are left untouched, so it is safe to run again.

## Configuration (`.env`)

| Variable                  | Default                                                  | Meaning                         |
|---------------------------|----------------------------------------------------------|---------------------------------|
| `POLL_INTERVAL_SECONDS`   | `60`                                                     | Seconds between collections     |
| `LATITUDE` / `LONGITUDE`  | `46.7712` / `23.6236`                                    | Location to monitor             |
| `OPEN_METEO_API_URL`      | `https://air-quality-api.open-meteo.com/v1/air-quality`  | API endpoint                    |
| `REQUEST_TIMEOUT_SECONDS` | `10`                                                     | Per-request timeout             |
| `JSON_FILENAME`           | `air_quality.json`                                       | Raw response file name          |
| `XML_FILENAME`            | `air_quality.xml`                                        | Reduced file name               |
| `HISTORY_FILENAME`        | `air_quality_history.xml`                                | XML history file name           |
| `LOG_LEVEL`               | `INFO`                                                   | `DEBUG`/`INFO`/`WARNING`/`ERROR` |
| `POSTGRES_DB`             | `air_quality`                                            | Database name                   |
| `POSTGRES_USER`           | `air_quality`                                            | Database user                   |
| `POSTGRES_PASSWORD`       | –                                                        | Database password               |
| `GRAFANA_PORT`            | `3002`                                                   | Host port of the Grafana UI     |
| `GRAFANA_DOMAIN`          | `localhost`                                              | Host name used in Grafana links |
| `GRAFANA_ADMIN_USER` / `GRAFANA_ADMIN_PASSWORD` | `admin` / `admin`              | Grafana admin login             |
| `GRAFANA_SMTP_USER` / `GRAFANA_SMTP_PASSWORD` | (empty)                          | Gmail account + app password for alert emails |
| `GRAFANA_ALERT_EMAIL`     | (empty)                                                  | Inbox that receives alerts      |

Changes take effect after `docker compose up -d` (the container is recreated).
`DATA_DIR` is set to `/data` by `docker-compose.yml`; it defaults to `./data` outside Docker.

The `POSTGRES_*` variables are shared by both containers. The postgres image
creates the database and user from them only on its first start (empty
`postgres_data` volume); changing them later does not change an existing database.
`POSTGRES_HOST` (`postgres`) and `POSTGRES_PORT` (`5432`) are set by
`docker-compose.yml`. Without `POSTGRES_HOST`, as in a plain local run, the
collector only writes the files.

## Behaviour

- A failed poll (network error, HTTP error, malformed payload) is logged and the
  previous files are left untouched; the next poll runs on schedule.
- The database is written after the files. If PostgreSQL is unreachable, the
  files are still updated, the error is logged, and the next poll reconnects;
  the reading of a poll that could not be stored is not retried later.
- The table is created by the collector on its first connection.
- The container is reported `healthy` while the XML file is fresher than
  `max(3 × POLL_INTERVAL_SECONDS, 120 s)`.
- `SIGTERM` stops the loop immediately, so `docker compose down` is fast.

## Local development (uv)

`uv.lock` is not committed: the image build resolves dependencies itself, and a
local `uv sync` creates a git-ignored one.

```sh
cd data-collector
uv sync
uv run air-quality-collector
uv run pytest
uv run ruff check
```

## Layout

```
├── docker-compose.yml          collector and postgres services, volumes, healthchecks
├── .env / .env.example         runtime settings
├── data/                       output files (git-ignored), mounted at /data
└── data-collector/
    ├── pyproject.toml          project metadata, entry points, dev tools
    ├── Dockerfile              multi-stage build with uv, non-root runtime
    ├── src/air_quality_collector/
    │   ├── config.py           settings from environment variables
    │   ├── client.py           HTTP request to Open-Meteo
    │   ├── storage.py          raw JSON file, JSON -> XML conversion, XML history
    │   ├── database.py         PostgreSQL table and upsert
    │   ├── main.py             polling loop and signal handling
    │   └── healthcheck.py      container healthcheck
    └── tests/
```
