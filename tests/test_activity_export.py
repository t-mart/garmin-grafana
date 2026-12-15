import json
import unittest
from datetime import UTC, datetime, timedelta

from garmin_grafana.activity_export import export_activity


class ExportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.start = datetime(2026, 12, 14, 22, tzinfo=UTC)
        self.activity = {
            "activityId": 7,
            "startTimeGMT": self.start,
            "sport": "running",
            "distance": 1200,
            "duration": 600,
            "elapsedDuration": 600,
        }
        self.messages = {
            "record": [self.record(i) for i in range(601)],
            "split": [self.segment(0, 600, "rwd_run")],
            "lap": [self.lap(0, 600, "active", 0)],
        }

    def record(self, seconds: int) -> dict:
        return {
            "timestamp": self.start + timedelta(seconds=seconds),
            "distance": seconds * 2,
            "heart_rate": 120 + seconds / 20,
            "cadence": 70,
            "fractional_cadence": 0.5,
            "power": 200,
            "enhanced_altitude": 100 + seconds / 100,
        }

    def segment(self, start: int, end: int, kind: str) -> dict:
        return {
            "start_time": self.start + timedelta(seconds=start),
            "end_time": self.start + timedelta(seconds=end - 1),
            "split_type": kind,
        }

    def lap(self, start: int, end: int, kind: str, index: int) -> dict:
        return {
            "message_index": index,
            "start_time": self.start + timedelta(seconds=start),
            "intensity": kind,
            "total_timer_time": end - start,
            "total_elapsed_time": end - start,
            "total_distance": (end - start) * 2,
        }

    def export(self) -> dict:
        return export_activity(self.activity, self.messages, None, "America/Chicago")

    def test_weight_has_measurement_time_and_uses_pounds(self) -> None:
        measured = self.start - timedelta(hours=4)
        result = export_activity(
            self.activity,
            self.messages,
            None,
            "America/Chicago",
            body_weight={"weight": 100000, "time": measured.isoformat()},
        )
        self.assertEqual(result["context"]["body_weight_lb"], 220.462)
        self.assertEqual(
            result["context"]["body_weight_measured_at"], measured.isoformat()
        )
        for weight in (
            None,
            {"weight": 100000},
            {"weight": 0, "time": measured},
            {"weight": float("nan"), "time": measured},
            {"weight": float("inf"), "time": measured},
            {"weight": 100000, "time": self.start + timedelta(seconds=1)},
        ):
            with self.subTest(weight=weight):
                context = export_activity(
                    self.activity,
                    {},
                    None,
                    "America/Chicago",
                    body_weight=weight,
                )["context"]
                self.assertIsNone(context["body_weight_lb"])
                self.assertIsNone(context["body_weight_measured_at"])

    def test_full_export_uses_weighted_samples_and_keeps_partial_split(self) -> None:
        result = self.export()
        summary = result["summary"]
        self.assertEqual(result["activity"]["start_time"], "2026-12-14T16:00:00-06:00")
        self.assertEqual(summary["run_distance_m"], 1200)
        self.assertEqual(summary["run_time_s"], 600)
        self.assertEqual(summary["run_cadence_avg_spm"], 141)
        self.assertEqual(summary["run_hr_avg_bpm"], 135)
        self.assertEqual(summary["run_power_avg_w"], 200)
        self.assertEqual(result["quality"]["hr_coverage_pct"], 100)
        self.assertEqual(
            result["quality"]["reconciliation"]["movement_time_residual_s"], 0
        )
        splits = result["intervals"][0]["splits"]
        self.assertEqual(len(splits), 3)
        self.assertEqual(splits[-1]["end_distance_m"], 1200)
        self.assertAlmostEqual(sum(s["recorded_time_s"] for s in splits), 600)
        self.assertEqual(result["summary"]["longest_continuous_run_s"], 600)
        json.dumps(result, allow_nan=False)

    def test_pause_excludes_timer_time_and_breaks_continuous_run(self) -> None:
        self.messages["event"] = [
            {
                "event": "timer",
                "event_type": kind,
                "timestamp": self.start + timedelta(seconds=t),
            }
            for t, kind in (
                (0, "start"),
                (200, "stop_all"),
                (300, "start"),
                (600, "stop_all"),
            )
        ]
        self.activity.update(duration=500, distance=1000)
        for r in self.messages["record"]:
            t = (r["timestamp"] - self.start).total_seconds()
            r["distance"] = 2 * (t - min(100, max(0, t - 200)))
        result = self.export()
        self.assertEqual(result["summary"]["run_time_s"], 500)
        self.assertEqual(result["summary"]["paused_time_s"], 100)
        self.assertEqual(result["summary"]["run_distance_m"], 1000)
        self.assertEqual(result["summary"]["longest_continuous_run_s"], 300)
        self.assertEqual(result["events"][0]["type"], "timer_pause")
        self.assertEqual(result["events"][0]["duration_s"], 100)
        self.assertEqual(
            result["quality"]["reconciliation"]["movement_time_residual_s"], 0
        )

    def test_gap_is_not_a_pause_and_breaks_continuous_run(self) -> None:
        self.messages["record"] = [
            r for i, r in enumerate(self.messages["record"]) if not 201 <= i < 300
        ]
        result = self.export()
        self.assertEqual(result["summary"]["unknown_time_s"], 100)
        self.assertEqual(result["summary"]["paused_time_s"], 0)
        self.assertEqual(result["summary"]["longest_continuous_run_s"], 300)
        self.assertEqual(result["events"][0]["type"], "data_gap")
        self.assertEqual(result["quality"]["gap_count"], 1)
        self.assertLess(result["quality"]["hr_coverage_pct"], 100)
        self.assertTrue(
            any(s["recorded_time_s"] is None for s in result["intervals"][0]["splits"])
        )

    def test_recovery_checkpoints_do_not_cross_the_next_work_interval(self) -> None:
        self.messages["lap"] = [
            self.lap(0, 200, "active", 0),
            self.lap(200, 240, "recovery", 1),
            self.lap(240, 600, "active", 2),
        ]
        self.messages["split"] = [
            self.segment(0, 200, "rwd_run"),
            self.segment(200, 240, "rwd_walk"),
            self.segment(240, 600, "rwd_run"),
        ]
        result = self.export()
        recovery = result["intervals"][1]["recovery"]
        self.assertEqual(recovery["hr_reference_bpm"], 130)
        self.assertEqual(recovery["hr_at_30s_bpm"], 131.5)
        self.assertIsNone(recovery["hr_at_60s_bpm"])
        self.assertIsNone(recovery["hr_drop_120s_bpm"])
        self.assertEqual(result["summary"]["between_rep_recovery_time_s"], 40)
        self.assertEqual(result["summary"]["run_time_s"], 560)
        self.assertEqual(result["summary"]["walk_time_s"], 40)

    def test_missing_native_labels_do_not_classify_by_activity_type(self) -> None:
        self.messages["split"] = []
        for r in self.messages["record"]:
            r["activity_type"] = "running"
        result = self.export()
        self.assertEqual(result["quality"]["run_walk_classification"], "unavailable")
        self.assertIsNone(result["summary"]["run_distance_m"])
        self.assertEqual(result["summary"]["unknown_time_s"], 600)

    def test_missing_file_retains_source_totals_and_unknowns(self) -> None:
        self.messages = {}
        result = self.export()
        self.assertEqual(result["summary"]["distance_m"], 1200)
        self.assertEqual(result["summary"]["recorded_time_s"], 600)
        self.assertIsNone(result["summary"]["run_distance_m"])
        self.assertIsNone(result["summary"]["run_hr_avg_bpm"])
        self.assertIsNone(result["intervals"][0]["distance_m"])
        self.assertEqual(result["intervals"][0]["type"], "unknown")
        self.assertTrue(result["quality"]["warnings"])

    def test_timer_uncertainty_does_not_turn_elapsed_time_into_recorded_time(
        self,
    ) -> None:
        self.activity["duration"] = 500
        result = self.export()
        self.assertIsNone(result["summary"]["run_time_s"])
        self.assertIsNone(result["summary"]["longest_continuous_run_s"])
        self.assertIsNone(result["summary"]["paused_time_s"])
        self.assertIsNone(result["intervals"][0]["splits"][0]["recorded_time_s"])

    def test_missing_sensor_values_are_not_zero_and_averages_use_time(self) -> None:
        self.messages["record"] = [self.record(t) for t in (0, 1, 10)]
        self.messages["record"][0]["heart_rate"] = 100
        self.messages["record"][1]["heart_rate"] = 100
        self.messages["record"][2]["heart_rate"] = 200
        self.messages["record"][1].pop("power")
        self.activity.update(duration=10, elapsedDuration=10, distance=20)
        self.messages["lap"] = [self.lap(0, 10, "active", 0)]
        result = self.export()
        self.assertEqual(result["summary"]["run_hr_avg_bpm"], 145)
        self.assertIsNone(result["summary"]["run_power_avg_w"])
        self.assertEqual(result["intervals"][0]["power"]["coverage_pct"], 0)

    def test_longest_distance_and_duration_belong_to_the_same_bout(self) -> None:
        self.messages["split"] = [
            self.segment(0, 200, "rwd_run"),
            self.segment(200, 400, "rwd_walk"),
            self.segment(400, 600, "rwd_run"),
        ]
        for i, r in enumerate(self.messages["record"]):
            r["distance"] = i if i <= 400 else 400 + (i - 400) * 3
        result = self.export()
        self.assertEqual(result["summary"]["longest_continuous_run_m"], 600)
        self.assertEqual(result["summary"]["longest_continuous_run_s"], 200)

    def test_export_uses_allowlisted_fields(self) -> None:
        self.activity.update(
            activityName="PRIVATE", ownerFullName="PRIVATE", startLatitude="PRIVATE"
        )
        self.messages["device_info"] = [
            {
                "device_index": "creator",
                "garmin_product": "fr165",
                "serial_number": "PRIVATE",
            }
        ]
        self.messages["workout_step"] = [
            {
                "message_index": 0,
                "notes": "PRIVATE",
                "wkt_step_name": "PRIVATE",
                "duration_distance": 500,
            }
        ]
        for r in self.messages["record"]:
            r.update(position_lat="PRIVATE", position_long="PRIVATE")
        result = self.export()
        self.assertNotIn("PRIVATE", json.dumps(result))
        self.assertEqual(result["activity"]["device"], "fr165")
        self.assertEqual(
            result["context"]["recorded_workout_steps"][0]["duration_distance"], 500
        )

    def test_distance_discontinuity_does_not_create_large_split_arrays(self) -> None:
        self.messages["record"][300]["distance"] = 1e12
        result = self.export()
        self.assertEqual(result["intervals"][0]["splits"], [])
        self.assertTrue(
            any("distance counter" in note for note in result["quality"]["warnings"])
        )
        self.assertLess(result["summary"]["longest_continuous_run_s"], 600)

    def test_absent_classification_remains_unknown_inside_intervals(self) -> None:
        self.messages["split"] = []
        result = self.export()
        row = result["intervals"][0]
        self.assertIsNone(row["run_distance_m"])
        self.assertIsNone(row["walk_time_s"])
        self.assertEqual(row["unknown_time_s"], 600)

    def test_recovery_gap_does_not_interpolate_checkpoint_hr(self) -> None:
        self.messages["lap"] = [
            self.lap(0, 200, "active", 0),
            self.lap(200, 400, "recovery", 1),
            self.lap(400, 600, "active", 2),
        ]
        self.messages["record"] = [
            r for i, r in enumerate(self.messages["record"]) if not 250 <= i <= 270
        ]
        recovery = self.export()["intervals"][1]["recovery"]
        self.assertIsNone(recovery["hr_at_60s_bpm"])
        self.assertIsNone(recovery["hr_drop_60s_bpm"])
        self.assertIsNotNone(recovery["hr_at_120s_bpm"])
