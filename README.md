# Garmin Grafana

Archive Garmin data in TimescaleDB and view it in Grafana with imperial units. A
fork of
[arpanghosh8453/garmin-grafana](https://github.com/arpanghosh8453/garmin-grafana).

Fetches Garmin Connect health and activity data and converts it data into tables
for Grafana, adds activity weather, calculates best efforts, and more.

Useful for self-hosted backup of Garmin data and better control over
visualization than Garmin Connect.

Use the published image:
[tmmrtn/garmin-grafana](https://hub.docker.com/r/tmmrtn/garmin-grafana). Supply
your own TimescaleDB database and Grafana instance.

Copy [.env.example](.env.example) to `.env.local`. Set your Garmin credentials,
database URL, and time zone. Use a Base64-encoded Garmin password. Use a
database address reachable from the container. Set `TOKEN_DIR` to
`/data/tokens`.

Initialize the database:

```sh
docker run --rm --env-file .env.local tmmrtn/garmin-grafana:latest init
```

Log in to Garmin. Enter an MFA code if prompted.

```sh
docker run --rm --interactive --tty --env-file .env.local --volume garmin-tokens:/data tmmrtn/garmin-grafana:latest login
```

Start the collector:

```sh
docker run --detach --name garmin-grafana --restart unless-stopped --env-file .env.local --volume garmin-tokens:/data tmmrtn/garmin-grafana:latest
```

Retain the `garmin-tokens` volume between runs. After an image upgrade, run
`init` again before the collector starts. For command options, run
`docker run --rm tmmrtn/garmin-grafana:latest --help`.

Configure a Grafana PostgreSQL datasource with your database and the UID
`garmin_timescaledb`. Install Grafana's Business Charts plugin
(`volkovlabs-echarts-panel`). Import the dashboard JSON files:

| Dashboard                                | Contents                                                                             |
| ---------------------------------------- | ------------------------------------------------------------------------------------ |
| [Activities](dashboards/activities.json) | Individual workouts: route, laps, pace, heart rate, weather, and a JSON copy button. |
| [Day](dashboards/day.json)               | Daily health, activity totals, and sleep detail.                                     |
| [Trends](dashboards/trends.json)         | Changes over time in activity, sleep, fitness, and body composition.                 |
| [Records](dashboards/records.json)       | Best efforts, record progression, distance totals, and step records.                 |

The JSON summarizes an activity's intervals, movement, heart rate, and data
quality, and can provide context for an LLM coach.
