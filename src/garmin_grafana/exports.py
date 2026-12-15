import logging
import zipfile
from collections import defaultdict

import fitdecode
from psycopg.types.json import Jsonb

from .activity_export import CALCULATION_VERSION, export_activity
from .project import fit_messages
from .storage import Fields, Store, digest, encode

LOG = logging.getLogger(__name__)
EXPORT_MESSAGES = (
    "record",
    "lap",
    "split",
    "split_summary",
    "event",
    "workout_step",
    "device_info",
)


def refresh_exports(store: Store, timezone: str) -> None:
    if "activity_export" not in store.columns:
        raise RuntimeError(
            "Run garmin-grafana init before exports to add the export table."
        )
    sources = store.connection.execute("""
        SELECT a."activityId", a."startTimeGMT", a.distance, a.duration,
               a."elapsedDuration", a."movingDuration", a."averageHR", a."maxHR",
               a."elevationGain", a."elevationLoss", a.calories, t."typeKey" AS sport,
               f.digest AS file_digest, w.weather, b.body_weight,
               x.source_fingerprint, x.calculation_version
        FROM garmin.activities a
        JOIN garmin."activityType" t ON t."typeId" = a."activityType"
        LEFT JOIN garmin.state s ON s.key = 'activity:' || a."activityId"
        LEFT JOIN LATERAL (
            SELECT digest FROM garmin.files WHERE key = a."activityId"::text
            ORDER BY (digest = s.value->>'file') DESC NULLS LAST, captured_at DESC, digest
            LIMIT 1
        ) f ON true
        LEFT JOIN LATERAL (
            SELECT to_jsonb(w) - 'activity_id' AS weather
            FROM garmin.activity_weather w WHERE w.activity_id = a."activityId"
            ORDER BY abs(extract(epoch FROM w.time - a."startTimeGMT")), w.time
            LIMIT 1
        ) w ON true
        LEFT JOIN LATERAL (
            SELECT jsonb_build_object('weight', weight, 'time', "timestampGMT") AS body_weight
            FROM garmin."allWeightMetrics"
            WHERE "timestampGMT" <= a."startTimeGMT"
              AND weight > 0 AND weight < 'Infinity'::float8
            ORDER BY "timestampGMT" DESC, "samplePk" DESC
            LIMIT 1
        ) b ON true
        LEFT JOIN garmin.activity_export x ON x.activity_id = a."activityId"
        WHERE t."typeKey" LIKE '%running%' AND a."startTimeGMT" IS NOT NULL
        ORDER BY a."startTimeGMT" DESC
    """).fetchall()
    for source in sources:
        activity = {
            k: v
            for k, v in source.items()
            if k
            not in {
                "file_digest",
                "weather",
                "body_weight",
                "source_fingerprint",
                "calculation_version",
            }
        }
        fingerprint = digest(
            [
                activity,
                source["file_digest"],
                source["weather"],
                source["body_weight"],
                timezone,
            ]
        )
        if (
            source["source_fingerprint"] == fingerprint
            and source["calculation_version"] == CALCULATION_VERSION
        ):
            continue
        messages: dict[str, list[Fields]] = defaultdict(list)
        warnings = []
        if source["file_digest"]:
            archive = store.connection.execute(
                "SELECT content FROM garmin.files WHERE key = %s AND digest = %s",
                (str(activity["activityId"]), source["file_digest"]),
            ).fetchone()
            if archive:
                try:
                    for name, fields in fit_messages(
                        bytes(archive["content"]), EXPORT_MESSAGES
                    ):
                        messages[name].append(fields)
                except fitdecode.FitError, ValueError, zipfile.BadZipFile:
                    messages.clear()
                    warnings.append(
                        "The archived activity file cannot be decoded. The export contains source activity totals only."
                    )
        document = export_activity(
            activity,
            messages,
            source["weather"],
            timezone,
            warnings,
            body_weight=source["body_weight"],
        )
        store.connection.execute(
            """
            INSERT INTO garmin.activity_export
                (activity_id, calculation_version, source_fingerprint, document)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (activity_id) DO UPDATE SET
                calculation_version = excluded.calculation_version,
                source_fingerprint = excluded.source_fingerprint,
                document = excluded.document,
                generated_at = now()
        """,
            (
                activity["activityId"],
                CALCULATION_VERSION,
                fingerprint,
                Jsonb(document, dumps=encode),
            ),
        )
        LOG.info("Prepared activity export %s", activity["activityId"])


def read_export(store: Store, activity_id: int) -> Fields:
    row = store.connection.execute(
        "SELECT document FROM garmin.activity_export WHERE activity_id = %s",
        (activity_id,),
    ).fetchone()
    if row is None:
        raise ValueError(
            "The activity has no export. Run garmin-grafana exports first."
        )
    return row["document"]
