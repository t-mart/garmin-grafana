import math
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from .derive import METERS_PER_MILE
from .storage import Fields

CALCULATION_VERSION = 2
MAX_SAMPLE_GAP_S = 10
MAX_DISTANCE_SPEED_M_S = 15
KINDS = ("run", "walk", "stationary", "unknown")
MOVEMENT = {"rwd_run": "run", "rwd_walk": "walk", "rwd_stand": "stationary"}
SENSORS = ("heart_rate", "cadence", "power", "altitude")


def number(value: Any) -> float | None:
    if isinstance(value, int | float) and math.isfinite(value):
        return float(value)
    return None


def total(values: Sequence[float | None]) -> float | None:
    return (
        None
        if any(v is None for v in values)
        else sum(v for v in values if v is not None)
    )


def pace(seconds: float | None, meters: float | None) -> float | None:
    return (
        seconds * METERS_PER_MILE / meters
        if seconds is not None and meters and meters > 0
        else None
    )


def moment(value: Any) -> datetime | None:
    return (
        value
        if isinstance(value, datetime)
        else datetime.fromisoformat(value)
        if isinstance(value, str)
        else None
    )


def offset(value: Any, start: datetime) -> float | None:
    at = moment(value)
    return (at - start).total_seconds() if at else None


def rounded(value: Any, key: str = "") -> Any:
    if isinstance(value, float):
        precision = (
            1
            if any(unit in key for unit in ("bpm", "spm", "s_per_mi"))
            or key.endswith("_w")
            else 3
        )
        return round(value, precision) if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: rounded(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [rounded(v) for v in value]
    return value


@dataclass(frozen=True)
class Span:
    start: float
    end: float
    kind: str


@dataclass(frozen=True)
class Piece:
    start: float
    end: float
    kind: str
    distance: float | None
    sensors: dict[str, tuple[float, float]]

    @property
    def seconds(self) -> float:
        return self.end - self.start


def clipped(piece: Piece, start: float, end: float) -> Piece:
    a = (start - piece.start) / piece.seconds
    b = (end - piece.start) / piece.seconds
    return Piece(
        start,
        end,
        piece.kind,
        piece.distance * (b - a) if piece.distance is not None else None,
        {
            k: (lo + (hi - lo) * a, lo + (hi - lo) * b)
            for k, (lo, hi) in piece.sensors.items()
        },
    )


def select(pieces: Sequence[Piece], start: float, end: float) -> list[Piece]:
    return [
        clipped(p, max(start, p.start), min(end, p.end))
        for p in pieces
        if p.end > start and p.start < end
    ]


def average(pieces: Sequence[Piece], field: str) -> float | None:
    valid = [p for p in pieces if field in p.sensors and p.kind != "pause"]
    seconds = sum(p.seconds for p in valid)
    return (
        sum(sum(p.sensors[field]) / 2 * p.seconds for p in valid) / seconds
        if seconds
        else None
    )


def maximum(pieces: Sequence[Piece], field: str) -> float | None:
    return max(
        (v for p in pieces if p.kind != "pause" for v in p.sensors.get(field, ())),
        default=None,
    )


def coverage(pieces: Sequence[Piece], field: str) -> float | None:
    seconds = sum(p.seconds for p in pieces if p.kind != "pause")
    valid = sum(p.seconds for p in pieces if p.kind != "pause" and field in p.sensors)
    return 100 * valid / seconds if seconds else None


def longest(pieces: Sequence[Piece]) -> tuple[float, float]:
    best = (0.0, 0.0)
    current = (0.0, 0.0)
    for p in pieces:
        if p.kind == "run" and p.distance is not None:
            current = (current[0] + p.distance, current[1] + p.seconds)
            if current[0] > best[0]:
                best = current
        else:
            current = (0.0, 0.0)
    return best


def measures(pieces: Sequence[Piece], timer_known: bool) -> Fields:
    active = [p for p in pieces if p.kind != "pause"]
    run = [p for p in active if p.kind == "run"]
    result: Fields = {}
    for kind in KINDS:
        selected = [p for p in active if p.kind == kind]
        result[f"{kind}_time_s"] = (
            sum(p.seconds for p in selected) if timer_known else None
        )
        result[f"{kind}_distance_m"] = total([p.distance for p in selected])
    result["run_pace_s_per_mi"] = pace(result["run_time_s"], result["run_distance_m"])
    distance, seconds = longest(pieces)
    result.update(
        longest_continuous_run_m=distance if timer_known else None,
        longest_continuous_run_s=seconds if timer_known else None,
        recorded_time_s=sum(p.seconds for p in active) if timer_known else None,
        elapsed_time_s=sum(p.seconds for p in pieces),
        paused_time_s=sum(p.seconds for p in pieces if p.kind == "pause")
        if timer_known
        else None,
        hr_avg_bpm=average(active, "heart_rate"),
        hr_max_bpm=maximum(active, "heart_rate"),
        run_hr_avg_bpm=average(run, "heart_rate"),
        run_hr_max_bpm=maximum(run, "heart_rate"),
        run_cadence_avg_spm=average(run, "cadence"),
        run_power_avg_w=average(run, "power"),
    )
    changes = [
        p.sensors["altitude"][1] - p.sensors["altitude"][0]
        for p in active
        if "altitude" in p.sensors
    ]
    complete = bool(active) and all("altitude" in p.sensors for p in active)
    result.update(
        elevation_net_m=sum(changes) if complete else None,
        elevation_gain_m=sum(max(0, d) for d in changes) if complete else None,
        elevation_loss_m=sum(max(0, -d) for d in changes) if complete else None,
    )
    if active and all(p.kind == "unknown" for p in active):
        for key in result:
            if key.startswith(("run_", "walk_", "stationary_", "longest_continuous_")):
                result[key] = None
    if not timer_known:
        for key in (
            "hr_avg_bpm",
            "run_hr_avg_bpm",
            "run_cadence_avg_spm",
            "run_power_avg_w",
        ):
            result[key] = None
    return result


@dataclass(frozen=True)
class Track:
    points: tuple[Fields, ...]
    times: tuple[float, ...]
    pieces: tuple[Piece, ...]
    timer_known: bool

    def observed(
        self, start: float, end: float, field: str, running: bool = False
    ) -> list[Fields]:
        starts = [p.start for p in self.pieces]
        values = []
        for point in self.points:
            if not start <= point["time"] <= end or point.get(field) is None:
                continue
            i = bisect_right(starts, point["time"]) - 1
            if i < 0 or self.pieces[i].kind == "pause":
                continue
            if running and self.pieces[i].kind != "run":
                continue
            values.append(point)
        return values

    def maximum(
        self, start: float, end: float, field: str, running: bool = False
    ) -> float | None:
        return max(
            (p[field] for p in self.observed(start, end, field, running)), default=None
        )

    def value(self, time: float, field: str) -> float | None:
        i = bisect_right(self.times, time) - 1
        if i < 0:
            return None
        left = self.points[i]
        if self.times[i] == time:
            return left.get(field)
        if i + 1 == len(self.points):
            return None
        right = self.points[i + 1]
        a, b = left.get(field), right.get(field)
        if a is None or b is None or right["time"] - left["time"] > MAX_SAMPLE_GAP_S:
            return None
        return a + (b - a) * (time - left["time"]) / (right["time"] - left["time"])

    def crossing(self, distance: float, start: float, end: float) -> float | None:
        for a, b in zip(self.points, self.points[1:], strict=False):
            if b["time"] < start or a["time"] > end:
                continue
            lo, hi = a.get("distance"), b.get("distance")
            if lo is None or hi is None or b["time"] - a["time"] > MAX_SAMPLE_GAP_S:
                continue
            if lo <= distance <= hi and hi > lo:
                if (hi - lo) / (b["time"] - a["time"]) > MAX_DISTANCE_SPEED_M_S:
                    continue
                at = a["time"] + (b["time"] - a["time"]) * (distance - lo) / (hi - lo)
                if start <= at <= end:
                    return at
        return None


def timer_spans(
    messages: Sequence[Fields], start: datetime, end: float
) -> tuple[list[Span], bool]:
    events = sorted(
        (e for e in messages if e.get("event") == "timer" and e.get("timestamp")),
        key=lambda e: e["timestamp"],
    )
    stopped = None
    spans = []
    valid = (
        bool(events)
        and events[0].get("event_type") == "start"
        and offset(events[0]["timestamp"], start) == 0
    )
    for event in events:
        at = offset(event["timestamp"], start)
        assert at is not None
        if event.get("event_type") in {
            "stop",
            "stop_all",
            "stop_disable",
            "stop_disable_all",
        }:
            if stopped is not None:
                valid = False
            stopped = max(0.0, at)
        elif event.get("event_type") == "start":
            if stopped is not None and at > stopped:
                spans.append(Span(stopped, min(at, end), "pause"))
            stopped = None
    if stopped is not None and end - stopped > 2:
        valid = False
    return [s for s in spans if s.end > s.start], valid


def movement_spans(
    messages: Sequence[Fields], start: datetime, end: float
) -> list[Span]:
    native = sorted(
        (
            s
            for s in messages
            if s.get("split_type") in MOVEMENT and s.get("start_time")
        ),
        key=lambda s: s["start_time"],
    )
    spans = []
    for i, segment in enumerate(native):
        a = offset(segment["start_time"], start)
        b = offset(segment.get("end_time"), start)
        assert a is not None
        next_start = (
            offset(native[i + 1]["start_time"], start) if i + 1 < len(native) else end
        )
        if b is not None:
            b += 1
        elif number(segment.get("total_elapsed_time")) is not None:
            b = a + segment["total_elapsed_time"]
        else:
            continue
        b = min(b, next_start if next_start is not None else end, end)
        if b > a:
            spans.append(Span(max(0.0, a), b, MOVEMENT[segment["split_type"]]))
    return spans


def track(
    records: Sequence[Fields],
    start: datetime,
    end: float,
    movement: Sequence[Span],
    pauses: Sequence[Span],
    timer_known: bool,
    running: bool,
) -> Track:
    by_time: dict[float, Fields] = {}
    for r in records:
        at = offset(r.get("timestamp"), start)
        if at is None or not 0 <= at <= end:
            continue
        point: Fields = {"time": at, "distance": number(r.get("distance"))}
        for key, alternate in (
            ("heart_rate", "heart_rate"),
            ("power", "power"),
            ("altitude", "enhanced_altitude"),
        ):
            point[key] = number(r.get(alternate, r.get(key)))
        if point["heart_rate"] is not None and point["heart_rate"] <= 0:
            point["heart_rate"] = None
        cad = number(r.get("cadence"))
        point["cadence"] = (
            2 * (cad + (number(r.get("fractional_cadence")) or 0))
            if cad is not None and cad >= 0 and running
            else None
        )
        by_time[at] = point
    points = tuple(by_time[t] for t in sorted(by_time))
    times = tuple(p["time"] for p in points)
    base = Track(points, times, (), timer_known)
    boundaries = sorted(
        {0.0, end, *times, *(v for s in (*movement, *pauses) for v in (s.start, s.end))}
    )
    pieces = []
    for a, b in zip(boundaries, boundaries[1:], strict=False):
        if b <= a:
            continue
        kind = next((s.kind for s in pauses if s.start <= a < s.end), None)
        if kind is None:
            kind = next((s.kind for s in movement if s.start <= a < s.end), "unknown")
        i = bisect_right(times, a) - 1
        supported = (
            i >= 0
            and i + 1 < len(times)
            and times[i + 1] - times[i] <= MAX_SAMPLE_GAP_S
        )
        if not supported and kind != "pause":
            kind = "unknown"
        sensors = {}
        for field in SENSORS:
            lo, hi = base.value(a, field), base.value(b, field)
            if supported and lo is not None and hi is not None:
                sensors[field] = (lo, hi)
        lo, hi = base.value(a, "distance"), base.value(b, "distance")
        distance = hi - lo if lo is not None and hi is not None and hi >= lo else None
        if distance is not None and distance / (b - a) > MAX_DISTANCE_SPEED_M_S:
            distance = None
        if distance is None and kind != "pause":
            kind = "unknown"
        pieces.append(Piece(a, b, kind, distance, sensors))
    return Track(points, times, tuple(pieces), timer_known)


def split_rows(
    series: Track, start: float, end: float, increment: float
) -> list[Fields]:
    lo, hi = series.value(start, "distance"), series.value(end, "distance")
    if lo is None or hi is None or hi <= lo:
        return []
    if any(p.distance is None for p in select(series.pieces, start, end)):
        return []
    distances = [
        lo + i * increment for i in range(math.ceil((hi - lo) / increment))
    ] + [hi]
    times = [start, *(series.crossing(d, start, end) for d in distances[1:-1]), end]
    rows = []
    for i, (a, b) in enumerate(zip(times, times[1:], strict=False)):
        parts = select(series.pieces, a, b) if a is not None and b is not None else []
        m = measures(parts, series.timer_known) if parts else {}
        row: Fields = {
            "start_distance_m": distances[i] - lo,
            "end_distance_m": distances[i + 1] - lo,
        }
        row.update(
            {
                key: m.get(key)
                for key in (
                    "recorded_time_s",
                    "elapsed_time_s",
                    "run_time_s",
                    "run_distance_m",
                    "run_pace_s_per_mi",
                    "walk_time_s",
                    "stationary_time_s",
                    "paused_time_s",
                    "unknown_time_s",
                    "hr_avg_bpm",
                    "hr_max_bpm",
                    "run_cadence_avg_spm",
                    "elevation_net_m",
                    "elevation_gain_m",
                    "elevation_loss_m",
                )
            }
        )
        row["pace_s_per_mi"] = pace(
            row["recorded_time_s"], distances[i + 1] - distances[i]
        )
        row["hr_end_bpm"] = series.value(b, "heart_rate") if b is not None else None
        row["hr_max_bpm"] = (
            series.maximum(a, b, "heart_rate")
            if a is not None and b is not None
            else None
        )
        if not parts or any(p.kind == "unknown" for p in parts):
            row["notes"] = (
                "This split contains unsupported samples or unknown movement labels."
            )
        rows.append(row)
    return rows


def intervals(
    laps: Sequence[Fields], series: Track, start: datetime, end: float
) -> list[Fields]:
    ordered: list[Fields] = sorted(
        (lap for lap in laps if lap.get("start_time")),
        key=lambda lap: lap["start_time"],
    )
    if not ordered:
        ordered = [{"start_time": start, "intensity": "unknown"}]
    result = []
    rep = 0
    for i, lap in enumerate(ordered):
        a = offset(lap["start_time"], start)
        b = offset(ordered[i + 1]["start_time"], start) if i + 1 < len(ordered) else end
        if a is None or b is None or b <= a or a < 0 or b > end:
            continue
        kind = {
            "active": "work",
            "warmup": "warmup",
            "cooldown": "cooldown",
            "recovery": "recovery",
            "rest": "recovery",
        }.get(lap.get("intensity"), "unknown")
        rep += kind == "work"
        parts = select(series.pieces, a, b)
        m = measures(parts, series.timer_known)
        distance = number(lap.get("total_distance"))
        seconds = number(lap.get("total_timer_time"))
        observed = series.observed(a, b, "heart_rate")
        peak = max(observed, key=lambda p: p["heart_rate"]) if observed else None
        first, last = series.value(a, "altitude"), series.value(b, "altitude")
        row = {
            "index": len(result) + 1,
            "rep_number": rep if kind == "work" else None,
            "type": kind,
            "source_lap_indices": [lap["message_index"] + 1]
            if "message_index" in lap
            else [],
            "boundary_source": "workout_step"
            if "wkt_step_index" in lap
            else "recorded_lap"
            if "message_index" in lap
            else "inferred",
            "confidence": "high" if "message_index" in lap else "low",
            "start_offset_s": a,
            "end_offset_s": b,
            **{
                k: v
                for k, v in m.items()
                if k.startswith(
                    (
                        "run_distance",
                        "run_time",
                        "run_pace",
                        "walk_",
                        "stationary_",
                        "unknown_",
                        "longest_",
                    )
                )
            },
            "distance_m": distance,
            "recorded_time_s": seconds,
            "elapsed_time_s": number(lap.get("total_elapsed_time")),
            "paused_time_s": m["paused_time_s"],
            "pace_s_per_mi": pace(seconds, distance),
            "hr": {
                "avg_bpm": m["hr_avg_bpm"],
                "max_bpm": series.maximum(a, b, "heart_rate"),
                "run_avg_bpm": m["run_hr_avg_bpm"],
                "run_max_bpm": series.maximum(a, b, "heart_rate", True),
                "start_bpm": series.value(a, "heart_rate"),
                "end_bpm": series.value(b, "heart_rate"),
                "first_60s_avg_bpm": average(select(parts, a, a + 60), "heart_rate")
                if b - a >= 60
                and coverage(select(parts, a, a + 60), "heart_rate") == 100
                else None,
                "last_60s_avg_bpm": average(select(parts, b - 60, b), "heart_rate")
                if b - a >= 60
                and coverage(select(parts, b - 60, b), "heart_rate") == 100
                else None,
                "peak_offset_s": peak["time"] - a if peak else None,
                "coverage_pct": coverage(parts, "heart_rate"),
            },
            "cadence": {
                "run_avg_spm": m["run_cadence_avg_spm"],
                "run_max_spm": series.maximum(a, b, "cadence", True),
                "coverage_pct": coverage(parts, "cadence"),
            },
            "elevation": {
                "start_m": first,
                "end_m": last,
                "net_m": last - first
                if first is not None and last is not None
                else None,
                "gain_m": number(lap.get("total_ascent")),
                "loss_m": number(lap.get("total_descent")),
            },
            "power": {
                "run_avg_w": m["run_power_avg_w"],
                "run_max_w": series.maximum(a, b, "power", True),
                "coverage_pct": coverage(parts, "power"),
            },
            "source_reported_hr": {
                "avg_bpm": number(lap.get("avg_heart_rate")),
                "max_bpm": number(lap.get("max_heart_rate")),
            },
            "splits": split_rows(series, a, b, METERS_PER_MILE / 4)
            if kind == "work"
            else [],
            "event_ids": [],
        }
        if kind == "work":
            row.update(
                split_basis="sample_distance_m", split_increment_m=METERS_PER_MILE / 4
            )
        if kind == "recovery" and result and result[-1]["type"] == "work":
            reference = series.value(a, "heart_rate")
            recovery = {
                "hr_reference_bpm": reference,
                "hr_end_bpm": series.value(b, "heart_rate"),
                "hr_min_bpm": min((p["heart_rate"] for p in observed), default=None),
            }
            for checkpoint in (30, 60, 120):
                value = (
                    series.value(a + checkpoint, "heart_rate")
                    if a + checkpoint < b
                    else None
                )
                recovery[f"hr_at_{checkpoint}s_bpm"] = value
                if checkpoint != 30:
                    recovery[f"hr_drop_{checkpoint}s_bpm"] = (
                        reference - value
                        if reference is not None and value is not None
                        else None
                    )
            row["recovery"] = recovery
        result.append(row)
    return result


def export_activity(
    activity: Fields,
    messages: dict[str, list[Fields]],
    weather: Fields | None,
    timezone: str,
    warnings: Sequence[str] = (),
    *,
    body_weight: Fields | None = None,
) -> Fields:
    start = moment(activity.get("startTimeGMT"))
    if start is None:
        raise ValueError("The activity has no start time.")
    duration = number(activity.get("duration"))
    elapsed = number(activity.get("elapsedDuration"))
    records = messages.get("record", [])
    end = (
        elapsed
        if elapsed is not None
        else max(
            (offset(r.get("timestamp"), start) or 0 for r in records),
            default=duration or 0,
        )
    )
    end = max(0, end)
    notes = list(warnings)
    pauses, timer_known = timer_spans(messages.get("event", []), start, end)
    if (
        not pauses
        and duration is not None
        and elapsed is not None
        and abs(duration - elapsed) < 0.01
    ):
        timer_known = True
    movement = movement_spans(messages.get("split", []), start, end)
    series = track(
        records,
        start,
        end,
        movement,
        pauses,
        timer_known,
        "running" in activity.get("sport", ""),
    )
    rows = intervals(messages.get("lap", []), series, start, end)
    m = measures(series.pieces, timer_known)
    m["run_hr_max_bpm"] = series.maximum(0, end, "heart_rate", True)
    if not movement:
        notes.append(
            "Native run/walk labels are unavailable. Movement remains unknown."
        )
    if not timer_known:
        notes.append(
            "Timer event locations are incomplete. Derived timer durations and uninterrupted run totals remain null."
        )
    if not series.points:
        notes.append(
            "Sensor samples are unavailable. Source activity and lap totals remain available."
        )
    if any(p.distance is None and p.kind != "pause" for p in series.pieces):
        notes.append(
            "Some distance spans lack valid samples. Classification distances remain null where support is incomplete."
        )
    gaps = [
        Span(a, b, "data_gap")
        for a, b in zip(series.times, series.times[1:], strict=False)
        if b - a > MAX_SAMPLE_GAP_S
        and not any(s.start <= a and s.end >= b for s in pauses)
    ]
    if gaps:
        notes.append(
            "Sample gaps exceed 10 seconds. No interpolation crosses these gaps."
        )
    if any(
        a.get("distance") is not None
        and b.get("distance") is not None
        and not 0
        <= b["distance"] - a["distance"]
        <= MAX_DISTANCE_SPEED_M_S * (b["time"] - a["time"])
        for a, b in zip(series.points, series.points[1:], strict=False)
    ):
        notes.append(
            "The distance counter drops or implies speed above 15 m/s. Affected distance spans and splits remain unavailable."
        )
    notes += [
        "Movement labels come from Garmin. They are not independent gait verification.",
        "Lap totals use Garmin values. Derived movement metrics use sample differences within native movement boundaries.",
        "Lap start times have one-second resolution. Boundary durations can differ from source lap durations.",
        "Split elevation gain and loss use unsmoothed sample differences. Lap elevation totals use Garmin values.",
        "Weather describes an hourly model estimate, not an on-site observation or wrist temperature.",
    ]
    if any(lap.get("timestamp") == start for lap in messages.get("lap", [])[1:]):
        notes.append(
            "Some lap timestamps equal the activity start. Interval bounds use start_time and the next lap start_time."
        )
    if series.times and end > series.times[-1]:
        notes.append(
            "The final sample precedes the source activity end. The export does not extend sensor values beyond it."
        )
    work = [r for r in rows if r["type"] == "work"]
    recoveries = [
        r
        for i, r in enumerate(rows)
        if r["type"] == "recovery"
        and any(p["type"] == "work" for p in rows[:i])
        and any(p["type"] == "work" for p in rows[i + 1 :])
    ]
    summary = {
        **m,
        "distance_m": number(activity.get("distance")),
        "recorded_time_s": duration,
        "elapsed_time_s": elapsed,
        "pace_s_per_mi": pace(duration, number(activity.get("distance"))),
        "moving_time_s": number(activity.get("movingDuration")),
        "work_interval_count": len(work),
        "work_interval_distance_m": total([r["distance_m"] for r in work]),
        "work_interval_time_s": total([r["recorded_time_s"] for r in work]),
        "longest_work_interval_m": max(
            (r["distance_m"] for r in work if r["distance_m"] is not None), default=None
        ),
        "between_rep_recovery_time_s": total(
            [r["recorded_time_s"] for r in recoveries]
        ),
        "between_rep_recovery_distance_m": total([r["distance_m"] for r in recoveries]),
        "hr_avg_bpm": number(activity.get("averageHR")),
        "hr_max_bpm": number(activity.get("maxHR")),
        "elevation_gain_m": number(activity.get("elevationGain")),
        "elevation_loss_m": number(activity.get("elevationLoss")),
        "calories_kcal": number(activity.get("calories")),
    }
    for kind in ("warmup", "cooldown"):
        summary[f"{kind}_time_s"] = total(
            [r["recorded_time_s"] for r in rows if r["type"] == kind]
        )
        summary[f"{kind}_distance_m"] = total(
            [r["distance_m"] for r in rows if r["type"] == kind]
        )
    if not movement:
        for key in summary:
            if key.startswith(("run_", "walk_", "stationary_", "longest_continuous_")):
                summary[key] = None
    events = []
    event_spans = [(s, "timer_pause", "Recorded FIT timer events.") for s in pauses]
    event_spans += [
        (s, "data_gap", "The sample gap is not an identified timer pause.")
        for s in gaps
    ]
    event_spans += [
        (
            s,
            "stationary_stop",
            "Garmin records a stationary segment. The cause is unknown.",
        )
        for s in movement
        if s.kind == "stationary"
    ]
    event_spans += [
        (
            Span(
                max(s.start, r["start_offset_s"]), min(s.end, r["end_offset_s"]), "walk"
            ),
            "walk_break",
            "Garmin records walk within a work interval. Transition latency can affect boundaries.",
        )
        for s in movement
        if s.kind == "walk"
        for r in work
        if s.end > r["start_offset_s"] and s.start < r["end_offset_s"]
    ]
    for span, kind, note in sorted(event_spans, key=lambda item: item[0].start):
        overlapping = [
            r
            for r in rows
            if r["start_offset_s"] < span.end and r["end_offset_s"] > span.start
        ]
        row = overlapping[0] if overlapping else None
        lo, hi = (
            series.value(span.start, "distance"),
            series.value(span.end, "distance"),
        )
        origin = series.value(row["start_offset_s"], "distance") if row else None
        identity = f"e{len(events) + 1}"
        events.append(
            {
                "id": identity,
                "type": kind,
                "start_offset_s": span.start,
                "end_offset_s": span.end,
                "duration_s": span.end - span.start,
                "distance_m": hi - lo
                if lo is not None
                and hi is not None
                and hi >= lo
                and kind != "timer_pause"
                else None,
                "interval_index": row["index"] if row else None,
                "distance_into_interval_m": lo - origin
                if lo is not None and origin is not None
                else None,
                "cause": None,
                "confidence": "medium" if kind == "walk_break" else "high",
                "notes": note,
            }
        )
        for row in overlapping:
            row["event_ids"].append(identity)

    def residual(source: float | None, values: Sequence[float | None]) -> float | None:
        summed = total(values)
        return source - summed if source is not None and summed is not None else None

    reconciliation = {
        "interval_distance_residual_m": residual(
            summary["distance_m"], [r["distance_m"] for r in rows]
        ),
        "interval_time_residual_s": residual(
            duration, [r["recorded_time_s"] for r in rows]
        ),
        "movement_distance_residual_m": residual(
            summary["distance_m"], [summary[f"{k}_distance_m"] for k in KINDS]
        ),
        "movement_time_residual_s": residual(
            duration, [summary[f"{k}_time_s"] for k in KINDS]
        ),
        "per_interval": [
            {
                "index": r["index"],
                "distance_residual_m": residual(
                    r["distance_m"], [r[f"{k}_distance_m"] for k in KINDS]
                ),
                "time_residual_s": residual(
                    r["recorded_time_s"], [r[f"{k}_time_s"] for k in KINDS]
                ),
            }
            for r in rows
        ],
        "notes": "Residuals equal source totals minus component totals. Null means that a component is unavailable. No normalization forces agreement.",
    }
    native_summaries = [
        {
            "type": s.get("split_type"),
            "distance_m": number(s.get("total_distance")),
            "recorded_time_s": number(s.get("total_timer_time")),
        }
        for s in messages.get("split_summary", [])
        if s.get("split_type") in MOVEMENT
    ]
    if native_summaries:
        reconciliation["native_movement_distance_residual_m"] = residual(
            summary["distance_m"], [s["distance_m"] for s in native_summaries]
        )
        reconciliation["native_movement_time_residual_s"] = residual(
            duration, [s["recorded_time_s"] for s in native_summaries]
        )
    device = next(
        (
            d.get("garmin_product")
            for d in messages.get("device_info", [])
            if d.get("device_index") == "creator"
        ),
        None,
    )
    steps = [
        {
            k: s[k]
            for k in (
                "message_index",
                "intensity",
                "duration_type",
                "duration_distance",
                "duration_time",
                "duration_step",
                "repeat_steps",
                "target_type",
            )
            if k in s
        }
        for s in messages.get("workout_step", [])
    ]
    weather = weather or {}
    context: Fields = dict.fromkeys(
        (
            "planned_structure",
            "goal",
            "temperature_f",
            "humidity_pct",
            "dew_point_f",
            "weather_notes",
            "rpe_0_10",
            "breathing_notes",
            "notes",
            "official_race_distance_m",
            "official_race_time_s",
        )
    )
    weather_time = moment(weather.get("time"))
    body_weight = body_weight or {}
    weight_g = number(body_weight.get("weight"))
    weight_time = moment(body_weight.get("time"))
    has_weight = (
        weight_g is not None
        and weight_g > 0
        and weight_time is not None
        and weight_time <= start
    )
    context.update(
        body_weight_lb=weight_g / 453.59237
        if has_weight and weight_g is not None
        else None,
        body_weight_measured_at=weight_time.isoformat()
        if has_weight and weight_time
        else None,
        temperature_f=number(weather.get("temperature_2m")),
        humidity_pct=number(weather.get("relative_humidity_2m")),
        apparent_temperature_f=number(weather.get("apparent_temperature")),
        wind_speed_mph=number(weather.get("wind_speed_10m")),
        wind_direction_deg=number(weather.get("wind_direction_10m")),
        weather_time=weather_time.isoformat() if weather_time else None,
    )
    context["recorded_workout_steps"] = steps
    last_time = series.times[-1] if series.times else 0
    return rounded(
        {
            "schema_version": "1.0",
            "activity": {
                "id": str(activity["activityId"]),
                "start_time": start.astimezone(ZoneInfo(timezone)).isoformat(),
                "sport": activity.get("sport"),
                "device": str(device) if device is not None else None,
                "route_label": None,
                "workout_type": "unknown",
            },
            "context": context,
            "summary": summary,
            "intervals": rows,
            "events": events,
            "distance_splits": {
                "split_basis": "cumulative_sample_distance_m",
                "miles": split_rows(series, 0, last_time, METERS_PER_MILE),
                "checkpoints": [
                    {
                        "distance_m": d,
                        "elapsed_time_s": at,
                        "recorded_time_s": measures(
                            select(series.pieces, 0, at), timer_known
                        )["recorded_time_s"],
                    }
                    for d in (5000, 10000)
                    if (at := series.crossing(d, 0, end)) is not None
                ],
            },
            "quality": {
                "calculation_version": CALCULATION_VERSION,
                "hr_coverage_pct": coverage(series.pieces, "heart_rate"),
                "cadence_coverage_pct": coverage(series.pieces, "cadence"),
                "distance_coverage_pct": 100
                * sum(
                    p.seconds
                    for p in series.pieces
                    if p.kind != "pause" and p.distance is not None
                )
                / sum(p.seconds for p in series.pieces if p.kind != "pause")
                if any(p.kind != "pause" for p in series.pieces)
                else None,
                "elevation_coverage_pct": coverage(series.pieces, "altitude"),
                "run_walk_classification": "recorded" if movement else "unavailable",
                "classification_confidence": "medium" if movement else "low",
                "cadence_source_convention": "single_leg_cycles"
                if "running" in activity.get("sport", "")
                else "unknown",
                "hr_source": "unknown",
                "lap_integrity": "intact"
                if messages.get("lap") and len(rows) == len(messages["lap"])
                else "uncertain",
                "gap_count": len(gaps),
                "warnings": notes,
                "reconciliation": reconciliation,
                "source_reported_movement": native_summaries,
                "methods": {
                    "movement": "Native FIT rwd labels define movement spans. Timer pauses and unsupported sample spans interrupt continuous runs.",
                    "averages": "Derived sensor averages use time-weighted linear interpolation between adjacent valid samples, at most 10 seconds apart.",
                    "cadence": "Run cadence uses twice the FIT cadence plus fractional cadence. Output values describe total steps per minute.",
                    "intervals": "Source lap totals remain unchanged. Sample intervals use lap start_time and the next lap start_time. Lap references are one-based FIT indices.",
                    "splits": "Distance splits use cumulative sample distance. Linear interpolation locates crossings. Final partial splits remain; gaps produce null values.",
                    "longest_run": "Distance selects the longest continuous run. Its distance and duration describe the same bout.",
                    "recovery": "Recovery reference HR is the sample at the work/recovery boundary. Checkpoints never extend into the next interval.",
                    "power": "Power is a device estimate. It does not measure metabolic output.",
                },
            },
            "history": [],
        }
    )
