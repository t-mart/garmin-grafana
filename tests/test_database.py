import hashlib
import json
import os
import re
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import LiteralString, cast
from unittest.mock import patch

from garmin_grafana import exports
from garmin_grafana.derive import Distance, derive
from garmin_grafana.project import project
from garmin_grafana.storage import Rows, Store, connect


def dashboard_queries() -> list[tuple[str, str]]:
    queries = []
    for path in Path("dashboards").glob("*.json"):
        dashboard = json.loads(path.read_text())
        for panel in dashboard["panels"]:
            for target in panel.get("targets", []):
                queries.append(
                    (f"{path.name}:{panel['id']}:{target['refId']}", target["rawSql"])
                )
        for variable in dashboard["templating"]["list"]:
            if variable["type"] == "query":
                queries.append((f"{path.name}:{variable['name']}", variable["query"]))
    return queries


def expand(query: str, activity: str = "1") -> str:
    query = re.sub(
        r"\$__timeFilter\(([^)]*)\)",
        r"\1 BETWEEN '2026-10-01'::timestamptz AND '2026-10-09'::timestamptz",
        query,
    )
    for key, value in {
        "${TimeZone:sqlstring}": "'America/Chicago'",
        "${Activity:sqlstring}": f"'{activity}'",
        "${Distance:sqlstring}": "'1 km'",
        "${Group:sqlstring}": "'auto'",
        "${Bucket:sqlstring}": "'week'",
        "$__interval_ms": "300000",
        "$__timeFrom()": "'2026-10-01T12:00:00Z'",
        "$__timeTo()": "'2026-10-09T00:00:00Z'",
    }.items():
        query = query.replace(key, value)
    return query


@unittest.skipUnless(
    os.getenv("TEST_DATABASE_URL"), "Set TEST_DATABASE_URL for database checks."
)
class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.connection = connect(os.environ["TEST_DATABASE_URL"])
        self.addCleanup(self.connection.close)
        self.store = Store(self.connection)
        self.store.initialize()
        self.enterContext(self.connection.transaction(force_rollback=True))
        self.at = datetime(2026, 10, 5, 12, tzinfo=UTC)

    def count(self, query: LiteralString) -> int:
        row = self.connection.execute(query).fetchone()
        assert row is not None
        return row["count"]

    def test_archive_and_replacement_preserve_corrections(self) -> None:
        for extra in ([1, 2], [1, 2], [1, 3]):
            self.store.archive("test", "key", {"extra": extra})
        self.assertEqual(
            self.count("SELECT count(*) FROM garmin.responses WHERE endpoint = 'test'"),
            2,
        )
        day = {
            "args": ["2000-01-01"],
            "data": {
                "heartRateValueDescriptors": [
                    {"key": "timestamp", "index": 0},
                    {"key": "heartrate", "index": 1},
                ],
                "heartRateValues": [[946684800000, 60], [946684920000, 61]],
                "unknownField": 1,
            },
        }
        self.store.replace(project("get_heart_rates", "key", day))
        day["data"]["heartRateValues"] = [[946684800000, 62]]
        self.store.replace(project("get_heart_rates", "key", day))
        row = self.connection.execute(
            'SELECT "timestamp", heartrate FROM garmin."heartRateValues" '
            "WHERE \"calendarDate\" = '2000-01-01'"
        ).fetchall()
        self.assertEqual(
            row, [{"timestamp": datetime(2000, 1, 1, tzinfo=UTC), "heartrate": 62}]
        )

    def test_exports_cache_sources_and_replace_corrected_documents(self) -> None:
        activity = {
            "activityId": 91,
            "activityType": {"typeId": 1, "typeKey": "running"},
            "startTimeGMT": self.at.isoformat(),
            "distance": 100,
            "duration": 50,
            "elapsedDuration": 50,
        }
        self.store.replace(
            project("get_activities_by_date", "key", {"data": [activity]})
        )
        self.store.archive_file("91", b"not a FIT file")
        with patch.object(
            exports, "export_activity", wraps=exports.export_activity
        ) as calculate:
            exports.refresh_exports(self.store, "America/Chicago")
            exports.refresh_exports(self.store, "America/Chicago")
            self.assertEqual(calculate.call_count, 1)
            self.assertEqual(
                exports.read_export(self.store, 91)["summary"]["distance_m"], 100
            )
            self.assertIsNone(
                exports.read_export(self.store, 91)["summary"]["run_distance_m"]
            )
            activity["distance"] = 110
            self.store.replace(
                project("get_activities_by_date", "key", {"data": [activity]})
            )
            exports.refresh_exports(self.store, "America/Chicago")
            self.assertEqual(calculate.call_count, 2)
            self.assertEqual(
                exports.read_export(self.store, 91)["summary"]["distance_m"], 110
            )
            self.store.replace(
                [
                    Rows(
                        "activity_weather",
                        {"activity_id": 91},
                        [{"time": self.at, "temperature_2m": 51}],
                    )
                ]
            )
            exports.refresh_exports(self.store, "America/Chicago")
            self.assertEqual(calculate.call_count, 3)
            self.assertEqual(
                exports.read_export(self.store, 91)["context"]["temperature_f"], 51
            )
            content = b"corrected archive"
            self.store.archive_file("91", content)
            self.store.set_state(
                "activity:91", {"file": hashlib.sha256(content).hexdigest()}
            )
            exports.refresh_exports(self.store, "America/Chicago")
            self.assertEqual(calculate.call_count, 4)
            with patch.object(exports, "CALCULATION_VERSION", 999):
                exports.refresh_exports(self.store, "America/Chicago")
            self.assertEqual(calculate.call_count, 5)
            self.assertEqual(
                self.count(
                    "SELECT count(*) FROM garmin.activity_export WHERE activity_id = 91"
                ),
                1,
            )
        with self.assertRaises(ValueError):
            exports.read_export(self.store, 999999)

    def test_exports_select_weight_at_start_and_refresh_corrections(self) -> None:
        self.store.replace(
            project(
                "get_activities_by_date",
                "key",
                {
                    "data": [
                        {
                            "activityId": 92,
                            "activityType": {"typeId": 1, "typeKey": "running"},
                            "startTimeGMT": self.at.isoformat(),
                            "duration": 50,
                        }
                    ]
                },
            )
        )

        def weigh(sample: int, seconds: int, grams: float | None) -> None:
            self.store.replace(
                [
                    Rows(
                        "allWeightMetrics",
                        {"samplePk": sample},
                        [
                            {
                                "timestampGMT": self.at + timedelta(seconds=seconds),
                                "weight": grams,
                            }
                        ],
                    )
                ]
            )

        with patch.object(
            exports, "export_activity", wraps=exports.export_activity
        ) as calculate:
            exports.refresh_exports(self.store, "America/Chicago")
            self.assertIsNone(
                exports.read_export(self.store, 92)["context"]["body_weight_lb"]
            )
            weigh(1, -86400, 100000)
            exports.refresh_exports(self.store, "America/Chicago")
            self.assertEqual(calculate.call_count, 2)
            context = exports.read_export(self.store, 92)["context"]
            self.assertEqual(context["body_weight_lb"], 220.462)
            self.assertEqual(
                datetime.fromisoformat(context["body_weight_measured_at"]),
                self.at - timedelta(days=1),
            )

            weigh(2, 1, 110000)
            for sample, grams in enumerate(
                (None, 0, -100, float("nan"), float("inf")), 3
            ):
                weigh(sample, -1, grams)
            exports.refresh_exports(self.store, "America/Chicago")
            self.assertEqual(calculate.call_count, 2)

            weigh(8, 0, 99000)
            weigh(9, 0, 98000)
            exports.refresh_exports(self.store, "America/Chicago")
            self.assertEqual(calculate.call_count, 3)
            context = exports.read_export(self.store, 92)["context"]
            self.assertEqual(context["body_weight_lb"], 216.053)
            self.assertEqual(
                datetime.fromisoformat(context["body_weight_measured_at"]), self.at
            )

            weigh(9, 0, 97000)
            exports.refresh_exports(self.store, "America/Chicago")
            self.assertEqual(calculate.call_count, 4)
            self.assertEqual(
                exports.read_export(self.store, 92)["context"]["body_weight_lb"],
                213.848,
            )
            query = next(
                query
                for name, query in dashboard_queries()
                if name == "activities.json:127:A"
            )
            self.assertEqual(
                self.connection.execute(
                    cast(LiteralString, expand(query, "92"))
                ).fetchall(),
                [{"Value": 213.848}],
            )

    def test_best_efforts_recompute_and_dashboard_queries_execute(self) -> None:
        for activity_id, offset, seconds in ((1, 0, 400), (2, 1, 300)):
            at = self.at + timedelta(days=offset)
            activity = {
                "activityId": activity_id,
                "activityName": "Test run",
                "activityType": {"typeId": 1, "typeKey": "running"},
                "startTimeGMT": at.isoformat(),
                "startTimeLocal": at.replace(tzinfo=None).isoformat(),
                "distance": 1000,
            }
            self.store.replace(
                project("get_activities_by_date", "key", {"data": [activity]})
            )
            self.store.replace(
                [
                    Rows(
                        "fit_record",
                        {"activityId": activity_id},
                        [
                            {"timestamp": at, "distance": 0, "heart_rate": 120},
                            {
                                "timestamp": at + timedelta(seconds=seconds),
                                "distance": 1000,
                                "enhanced_speed": 3.0,
                                "heart_rate": 130,
                            },
                        ],
                    )
                ]
            )
        derive(self.store, [Distance("1 km", 1000)])
        derive(self.store, [Distance("1 km", 1000)])
        rows = self.connection.execute(
            "SELECT seconds, start_time, end_time, start_meters, end_meters "
            "FROM garmin.best_effort "
            "WHERE activity_id IN (1, 2) ORDER BY activity_id"
        ).fetchall()
        self.assertEqual([row["seconds"] for row in rows], [400, 300])
        self.assertEqual(
            [(row["start_meters"], row["end_meters"]) for row in rows],
            [(0, 1000), (0, 1000)],
        )
        self.assertEqual(
            [(row["start_time"], row["end_time"]) for row in rows],
            [
                (self.at, self.at + timedelta(seconds=400)),
                (
                    self.at + timedelta(days=1),
                    self.at + timedelta(days=1, seconds=300),
                ),
            ],
        )
        for name, query in dashboard_queries():
            with self.subTest(query=name):
                self.connection.execute(cast(LiteralString, expand(query))).fetchall()
        activity_query = next(
            query
            for name, query in dashboard_queries()
            if name == "activities.json:123:A"
        )
        activity_rows = self.connection.execute(
            cast(LiteralString, expand(activity_query))
        ).fetchall()
        self.assertEqual([row["Heart rate"] for row in activity_rows], [120, 130])
        self.assertIsNone(activity_rows[0]["Pace"])
        self.assertAlmostEqual(activity_rows[1]["Pace"], 1609.344 / 3)
        scatter_query = next(
            query
            for name, query in dashboard_queries()
            if name == "activities.json:55:A"
        )
        scatter_rows = self.connection.execute(
            cast(LiteralString, expand(scatter_query))
        ).fetchall()
        self.assertEqual([row["Pace (min/mi)"] for row in scatter_rows], [536])
        query = next(
            query
            for name, query in dashboard_queries()
            if name == "activities.json:122:A"
        )
        activity_query = cast(LiteralString, expand(query, "2"))
        rows = self.connection.execute(activity_query).fetchall()
        self.assertEqual([row["Distance"] for row in rows], ["1 km"])
        self.assertEqual((rows[0]["Start time"], rows[0]["End time"]), (0, 300))
        self.assertEqual(rows[0]["Start distance"], 0)
        self.assertAlmostEqual(rows[0]["End distance"], 1000 / 1609.344)
        self.connection.execute(
            "UPDATE garmin.best_effort SET end_meters = 1200 WHERE activity_id = 2"
        )
        self.assertEqual(self.connection.execute(activity_query).fetchall(), [])
        self.connection.execute(
            "UPDATE garmin.best_effort SET end_meters = 1000 WHERE activity_id = 2"
        )
        self.connection.execute(
            'UPDATE garmin.activities SET distance = 900 WHERE "activityId" = 2'
        )
        rows = self.connection.execute(activity_query).fetchall()
        self.assertEqual(rows, [])
        derive(self.store, [Distance("2 km", 2000)])
        self.assertEqual(
            self.count(
                "SELECT count(*) FROM garmin.best_effort WHERE activity_id IN (1, 2)"
            ),
            0,
        )
