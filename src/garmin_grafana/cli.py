import argparse
import json
import logging
import os
import signal
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from threading import Event
from zoneinfo import ZoneInfo

from .collector import (
    DEFAULT_SELECTION,
    ENDPOINTS,
    Collector,
    collect_weather,
    login,
    rebuild,
)
from .derive import DISTANCES, derive
from .exports import read_export, refresh_exports
from .metrics import observe_cycle, serve
from .storage import Store, connect


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Archive Garmin data in TimescaleDB.")
    result.add_argument(
        "command",
        nargs="?",
        choices=("sync", "init", "login", "derive", "rebuild", "exports", "export"),
        default="sync",
    )
    result.add_argument(
        "--once", action="store_true", help="Fetch the date range, then exit."
    )
    result.add_argument(
        "--start", type=date.fromisoformat, default=os.getenv("MANUAL_START_DATE")
    )
    result.add_argument(
        "--end", type=date.fromisoformat, default=os.getenv("MANUAL_END_DATE")
    )
    result.add_argument(
        "--force", action="store_true", help="Download unchanged activities again."
    )
    result.add_argument(
        "--activity-id", type=int, help="Activity ID for the export command."
    )
    return result


def run(args: argparse.Namespace) -> None:
    if args.command == "login":
        login()
        return
    zone = ZoneInfo(os.getenv("USER_TIMEZONE") or os.getenv("TZ") or "America/Chicago")
    selection = {
        value.strip()
        for value in os.getenv("FETCH_SELECTION", DEFAULT_SELECTION).split(",")
    }
    unknown = selection - ENDPOINTS.keys() - {"activity"}
    if unknown:
        raise ValueError(f"Unknown FETCH_SELECTION: {', '.join(sorted(unknown))}")
    delay = float(os.getenv("RATE_LIMIT_CALLS_SECONDS", "5"))
    interval = float(os.getenv("UPDATE_INTERVAL_SECONDS", "300"))
    if delay < 0 or interval <= 0:
        raise ValueError(
            "The request delay must be nonnegative. The update interval must be positive."
        )
    with connect(os.getenv("DATABASE_URL", "")) as connection:
        store = Store(connection)
        if args.command == "init":
            store.initialize()
            return
        if args.command == "export":
            if args.activity_id is None:
                raise ValueError("Use --activity-id with the export command.")
            print(
                json.dumps(
                    read_export(store, args.activity_id), indent=2, allow_nan=False
                )
            )
            return
        acquired = connection.execute(
            "SELECT pg_try_advisory_lock(74190326) AS acquired"
        ).fetchone()
        if not acquired or not acquired["acquired"]:
            raise ValueError("Another collector holds the database lock.")
        if args.command == "rebuild":
            rebuild(store)
            derive(store, DISTANCES)
            refresh_exports(store, zone.key)
            return
        if args.command == "derive":
            derive(store, DISTANCES)
            collect_weather(store)
            refresh_exports(store, zone.key)
            return
        if args.command == "exports":
            refresh_exports(store, zone.key)
            return
        stop = Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        collector = Collector(login(), store, delay, args.force, stop)
        collector.fetch("get_user_profile")
        while not stop.is_set():
            today = datetime.now(zone).date()
            end = args.end or today
            last = store.state("pending-start") or store.state("last-success")
            start = args.start or min(
                end - timedelta(days=2),
                date.fromisoformat(last) if last and not args.end else end,
            )
            if start > end:
                raise ValueError("The start date must not follow the end date.")
            complete = observe_cycle(
                lambda start=start, end=end: collect_cycle(
                    store,
                    collector,
                    start,
                    end,
                    selection,
                    not args.start and not args.end,
                )
            )
            if args.once or args.start or args.end:
                if not complete:
                    raise RuntimeError(
                        "Some Garmin requests failed. Repeat the date range to retry them."
                    )
                return
            stop.wait(interval)


def collect_cycle(
    store: Store,
    collector: Collector,
    start: date,
    end: date,
    selection: set[str],
    automatic: bool,
) -> bool:
    if automatic:
        store.set_state("pending-start", start.isoformat())
    collector.device_sync()
    complete = True
    day = end
    while day >= start and not collector.stop.is_set():
        complete = collector.day(day, selection) and complete
        day -= timedelta(days=1)
    if collector.stop.is_set():
        raise InterruptedError("Collection stopped.")
    derive(store, DISTANCES)
    collect_weather(store)
    zone = os.getenv("USER_TIMEZONE") or os.getenv("TZ") or "America/Chicago"
    refresh_exports(store, zone)
    if collector.stop.is_set():
        raise InterruptedError("Collection stopped.")
    if complete and automatic:
        store.set_state("last-success", end.isoformat())
        store.set_state("pending-start", None)
    return complete


def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    try:
        args = parser().parse_args()
        daemon = args.command == "sync" and not (args.once or args.start or args.end)
        with serve() if daemon else nullcontext():
            run(args)
    except InterruptedError:
        return
    except (ValueError, RuntimeError) as error:
        logging.error("%s", error)
        raise SystemExit(1) from None
    except Exception as error:
        logging.error("Collector failed (%s)", type(error).__name__)
        raise SystemExit(1) from None
