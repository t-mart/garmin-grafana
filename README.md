# Garmin Grafana

This fork of [arpanghosh8453/garmin-grafana](https://github.com/arpanghosh8453/garmin-grafana)
archives Garmin data in TimescaleDB. It includes personal Grafana dashboards with imperial units.

The collector retains complete API responses and original activity files, including fields that the dashboards do not use.
Changed responses remain in the archive. Identical responses share one archive entry.
The collector replaces corrected documents in a transaction. Repeat imports do not add duplicate rows.
There is no retention policy.

The collector computes best efforts and requests activity weather.
Dashboard SQL computes activity labels, step records, sleep stages, and record progression.

## Setup

Use Python 3.14, uv, and a database with the TimescaleDB extension.

```sh
uv sync --locked
uv run --env-file .env.local garmin-grafana init
uv run --env-file .env.local garmin-grafana login
uv run --env-file .env.local garmin-grafana
```

Run `init` again after a schema update.

Set these environment variables in `.env.local` or the container environment:

| Variable | Purpose | Default |
| --- | --- | --- |
| `GARMINCONNECT_EMAIL` | Garmin account email | None |
| `GARMINCONNECT_BASE64_PASSWORD` | Base64 Garmin password | None |
| `DATABASE_URL` | PostgreSQL connection URI | Standard `PG*` variables |
| `USER_TIMEZONE` | Local calendar dates | `TZ`, then `America/Chicago` |
| `TOKEN_DIR` | Persistent Garmin token directory | `.local/tokens`; `/data/tokens` in Docker |
| `UPDATE_INTERVAL_SECONDS` | Delay between collection cycles | `300` |
| `RATE_LIMIT_CALLS_SECONDS` | Delay before each Garmin request | `5` |
| `METRICS_HOST` | Prometheus listener address | `0.0.0.0` |
| `METRICS_PORT` | Prometheus listener port; `0` disables metrics | `9000` |
| `FETCH_SELECTION` | Comma-separated data categories | See `collector.py` |

The default categories match the upstream collector. Additional categories include training status, training readiness, hill score, endurance score, blood pressure, hydration, and lactate threshold.
All tables are in the `garmin` schema. All responses enter `garmin.responses`. Original activity files enter `garmin.files`.
The collector projects each Garmin document into relational tables with the Garmin names, for example `garmin."heartRateValues"."heartrate"`.
FIT messages enter tables with a `fit_` prefix and FIT SDK field names, for example `garmin.fit_record.heart_rate`.
Best efforts enter `garmin.best_effort`. Each effort includes the start and end FIT sample times and distances.
Activity weather enters `garmin.activity_weather`.
The additional categories stay in the archive only. Use `rebuild` to fill the tables again from the archive.

Use `login` in a terminal if Garmin requires MFA. Retain the token directory between container runs.

Use the database owner for `init` and the collector. If necessary, ask the database administrator to install the TimescaleDB extension first.
The collector does not require a superuser. Use a separate reader role for Grafana:

```sql
GRANT USAGE ON SCHEMA garmin TO grafana;
GRANT SELECT ON ALL TABLES IN SCHEMA garmin TO grafana;
ALTER DEFAULT PRIVILEGES IN SCHEMA garmin GRANT SELECT ON TABLES TO grafana;
```

Run those grants as the owner after `init`. The reader role must already exist.
The former InfluxDB variables have no effect.

## Historical data

```sh
uv run --env-file .env.local garmin-grafana sync --start 2026-10-05 --end 2026-10-07
```

Both dates are inclusive. The collector processes recent dates first, then exits.
`MANUAL_START_DATE` and `MANUAL_END_DATE` also set these bounds.
Without explicit bounds, the collector refreshes three recent days and covers gaps since the last successful cycle.
Use `--once` for one cycle. Use `--force` to download unchanged activities again.

The collector archives all returned Garmin fields. It cannot retrieve data that Garmin no longer exposes through its APIs.

## Activity exports

In Activities, select an activity. Use **Copy JSON**, **Download JSON**, or **Show JSON** in **Export for analysis**.
The export contains activity totals, movement totals, intervals, recovery heart rate, distance splits, events, weather, and quality notes.
It excludes coordinates, account names, and device serial numbers.
Native Garmin movement labels define run, walk, and stationary segments. Absent labels remain unknown.
Sample gaps and timer pauses interrupt continuous runs. Source discrepancies remain explicit.

The collector stores one JSON document per run in `garmin.activity_export`.
It refreshes the document when source data, the calculation version, or the time zone changes.
The dashboard and CLI read the same document. No export server or additional Grafana plugin is necessary.

After an upgrade, run `init` to add the export table. The next collection cycle backfills archived runs automatically.
No raw-table rebuild or Garmin download is necessary for that backfill.
For an offline backfill, stop the collector before this command:

```sh
uv run --env-file .env.local garmin-grafana exports
```

The command reads the database archive and needs no Garmin login.
To save a stored export through the CLI:

```sh
uv run --env-file .env.local garmin-grafana export --activity-id 25397631108 > activity.json
```

Workout intent, subjective notes, and official race results remain null unless a future context source supplies them.
Historical comparisons are not part of this export version.


## Metrics

The daemon exposes Prometheus metrics at `http://<collector>:9000/metrics`.
Commands with `--once` or date bounds do not start the listener.
Publish port 9000 for Docker, or expose it through a Kubernetes Service for Prometheus.
The endpoint has no authentication. Restrict access to your internal network.

| Metric | Meaning |
| --- | --- |
| `garmin_fetches_total{endpoint,result}` | API calls after client retries; results: `success`, `error`, `empty` |
| `garmin_collection_cycles_total{result}` | Complete cycles; results: `success`, `error` |
| `garmin_last_collection_success_timestamp_seconds` | Last successful cycle; zero until the first success |
| `garmin_collection_in_progress` | One during a cycle; otherwise zero |

HTTP 204/404 exceptions count as `empty`, not errors.
A cycle succeeds after all selected Garmin data, database writes, and derivations succeed.
Optional weather failures increment the fetch error counter but do not fail the cycle.
Metrics reset on process restart. Prometheus also receives standard Python and process metrics.

Use these PromQL expressions for alerts. Replace the job name with your scrape job name.

```promql
sum by (instance, endpoint) (increase(garmin_fetches_total{job="garmin-grafana",result="error"}[15m])) > 0
increase(garmin_collection_cycles_total{job="garmin-grafana",result="error"}[15m]) > 0
time() - garmin_last_collection_success_timestamp_seconds{job="garmin-grafana"} > 1800
up{job="garmin-grafana"} == 0
```

Set `for: 30m` on the stale-cycle alert to allow initial collection time.
Adjust that threshold for longer cycles or a larger `UPDATE_INTERVAL_SECONDS`.
Use the `up` alert to detect process exits, including authentication and startup failures.

## Development

The Compose service uses TimescaleDB 2.30.2 and PostgreSQL 18, like the production deployment.
It binds port 55432 on localhost and stores its data in memory. Container removal deletes that data.

```sh
docker compose up --detach --wait
```

Use `postgresql://garmin:garmin@127.0.0.1:55432/garmin` as `DATABASE_URL` for this database.

```sh
uv run ruff check .
uv run ruff format --check .
uv run ty check
uv run python -m unittest discover --start-directory tests
node --test tests/test_export_panel.mjs
```

Set `TEST_DATABASE_URL` to the temporary database URI to include database and dashboard SQL checks.
These checks use synthetic data and require no Garmin credentials or Grafana instance.

```sh
docker compose down
```

## Container

```sh
docker build --tag garmin-grafana:latest .
docker run --rm --env-file .env.local --volume garmin-tokens:/data garmin-grafana:latest
```

Set `DATABASE_URL` to an address that the container can reach.
Run the container with `init` once before its first collection cycle.

The GitHub workflow checks the code, then publishes `latest` to Docker Hub on pushes to `main`.
Set the repository variable `DOCKERHUB_USERNAME` and the repository secret `DOCKERHUB_TOKEN`.
The image name is `<DOCKERHUB_USERNAME>/garmin-grafana:latest`.
Pull requests run checks without publication.

See [dashboards/README.md](dashboards/README.md) for the dashboard datasource configuration.
