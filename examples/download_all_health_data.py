"""Download many kinds of Garmin Personal API data for a date range, save the raw JSON, and build CSV files.

Data types
----------
activities, steps, sleep, sleep-summaries, daily-summaries, heart-rate, hrv,
hrv-summaries, spo2 and wellness-activity-summaries.

Pacing
------
Garmin does not publish a request limit for the Personal API, so this script is
deliberately slow: it waits 1 second between requests, and after every 5 requests
it pauses 15 seconds. That is about 15 requests a minute. A 111-day range needs
roughly 465 requests, so a first run takes about 30 minutes.

Saved files and resuming
------------------------
Every response is saved untouched in raw/ as a JSON file. On the next run, any
saved file is read from disk instead of being requested again, so stopping and
rerunning costs no extra requests.

Today's data is downloaded too, even though the day isn't over. A saved file only
counts as final if it was downloaded at least SETTLE_DAYS full day(s) after its day
ended (a watch that syncs late can still add to a day). Any file saved earlier than
that, such as today's partial data, is downloaded again and overwritten on the next
run, however long you wait between runs. Use --refresh to request everything again.

Output files (in ~/garmin-data/full-export unless you pass --out-dir)
---------------------------------------------------------------------
raw/<type>/...json      The untouched Garmin responses.
daily_summary.csv       One row per day: summary numbers from sleep, heart-rate, hrv and spo2.
<type>_<list>.csv       Granular rows, e.g. heart_rate_heartRateValues.csv has every sample.
steps.csv, hrv_summaries_..., etc.
                        The range data types, usually one row per day.
activities.csv          One row per activity.

Examples
--------
    python examples/download_all_health_data.py
    python examples/download_all_health_data.py --start-date 2026-07-23 --end-date 2026-11-10
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from garmin_personal_api import (
    GarminPersonalApiClient,
    GarminPersonalApiError,
    HttpError,
    PersonalApiAuthenticator,
    resolve_api_key,
)

DEFAULT_START_DATE = date(2026, 7, 23)
DEFAULT_END_DATE = date.today()  # today; its partial data is replaced on later runs

# Pacing: a short gap between every request, and a longer pause after each batch.
SECONDS_BETWEEN_REQUESTS = 1
REQUESTS_PER_BATCH = 5
PAUSE_SECONDS = 15

# A saved day counts as final only if it was downloaded this many full days after it ended.
SETTLE_DAYS = 1

# Range data types are requested in windows of this many days, so no single
# request asks for too much at once.
RANGE_CHUNK_DAYS = 28

# How many activities to ask for per request.
ACTIVITIES_PER_PAGE = 50

# Data types fetched one calendar day at a time -> the client method that fetches them.
DAILY_KINDS = {
    "sleep": "get_daily_sleep",
    "heart-rate": "get_daily_heart_rate",
    "hrv": "get_daily_hrv",
    "spo2": "get_daily_spo2",
}

# Data types fetched for a start and end date -> the client method that fetches them.
RANGE_KINDS = {
    "steps": "get_daily_steps",
    "sleep-summaries": "get_daily_sleep_summaries",
    "daily-summaries": "get_daily_summaries",
    "hrv-summaries": "get_daily_hrv_summaries",
    "wellness-activity-summaries": "get_wellness_activity_summaries",
}


def log(message: str) -> None:
    """Print a progress message to stderr."""
    print(message, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Pacing and talking to Garmin
# ---------------------------------------------------------------------------


class StopDownload(Exception):
    """Raised when it is not safe or useful to keep making requests."""


class Pacer:
    """Space out requests: a short gap between each, and a longer pause after every batch."""

    def __init__(self) -> None:
        self.count = 0

    def wait_if_needed(self) -> None:
        if self.count:
            if self.count % REQUESTS_PER_BATCH == 0:
                time.sleep(PAUSE_SECONDS)
            else:
                time.sleep(SECONDS_BETWEEN_REQUESTS)
        self.count += 1


def fetch(pacer: Pacer, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Make one paced request. Retries count toward the pacing too.

    Stops the whole download on 401 (bad token) or repeated 429 (too many requests).
    """
    for attempt in range(1, 4):
        pacer.wait_if_needed()
        try:
            return func(*args, **kwargs)
        except HttpError as error:
            if error.status_code == 401:
                raise StopDownload(
                    "Garmin rejected the token (401). Run `gc-personal refresh-token`, then rerun."
                ) from error
            if error.status_code == 429:
                if attempt == 3:
                    raise StopDownload(
                        "Garmin kept asking us to slow down (429). Wait a few hours, then rerun."
                    ) from error
                wait = 120 * attempt
                log(f"  Garmin asked us to slow down; waiting {wait} seconds...")
                time.sleep(wait)
                continue
            raise
    return None  # not reached


def is_final(raw_file: Path, last_day: date) -> bool:
    """True if the saved file was downloaded after `last_day` ended plus SETTLE_DAYS.

    Uses the file's modification time, which is when it was downloaded.
    """
    settled = datetime.combine(last_day + timedelta(days=1 + SETTLE_DAYS), datetime.min.time())
    return datetime.fromtimestamp(raw_file.stat().st_mtime) >= settled


def get_saved_or_fetch(
    pacer: Pacer,
    problems: list[str],
    label: str,
    raw_file: Path,
    last_day: date,
    refresh: bool,
    func: Callable[..., Any],
    *args: Any,
    **kwargs: Any,
) -> tuple[Any, str]:
    """Return (data, status) for one request, using the saved JSON file when possible.

    `last_day` is the latest date the file covers; it decides whether the saved copy is final.
    status is "saved" (read from disk), "ok", "none" (Garmin had no data) or "ERROR ...".
    A failure is recorded in `problems` and skipped; nothing is saved for it, so the
    next run tries it again.
    """
    if raw_file.exists() and not refresh and is_final(raw_file, last_day):
        return json.loads(raw_file.read_text(encoding="utf-8")), "saved"

    try:
        data = fetch(pacer, func, *args, **kwargs)
    except HttpError as error:
        problems.append(f"{label}: HTTP {error.status_code}")
        return None, f"ERROR {error.status_code}"
    except (OSError, ValueError) as error:  # network trouble or a garbled response
        problems.append(f"{label}: {error}")
        return None, "ERROR"

    raw_file.parent.mkdir(parents=True, exist_ok=True)
    # Empty responses are saved as "null" so they aren't requested again.
    raw_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return data, ("none" if data is None else "ok")


# ---------------------------------------------------------------------------
# Turning Garmin's nested JSON into flat table rows (same as download_health_data.py)
# ---------------------------------------------------------------------------


def flatten(obj: Any, prefix: str = "") -> dict[str, Any]:
    """Flatten nested dictionaries into one level, joining names with dots.

    {"a": {"b": 1}} becomes {"a.b": 1}. Lists are not expanded here (they become
    granular CSVs); each list is summarised as "<name>.count", its length.
    """
    flat: dict[str, Any] = {}
    if not isinstance(obj, dict):
        return flat
    for key, value in obj.items():
        name = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict):
            flat.update(flatten(value, name))
        elif isinstance(value, list):
            flat[f"{name}.count"] = len(value)
        else:
            flat[name] = value
    return flat


def add_readable_times(row: dict[str, Any]) -> dict[str, Any]:
    """Garmin stores many times as milliseconds since 1970. Add a readable UTC copy of each."""
    for key, value in list(row.items()):
        is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
        if is_number and 1e12 <= value <= 4e12:  # roughly the years 2001 to 2096
            moment = datetime.fromtimestamp(value / 1000, tz=timezone.utc)
            row[f"{key}_utc"] = moment.isoformat()
    return row


def find_record_lists(obj: Any, path: str = ""):
    """Find every non-empty list inside the response, at any depth, with its dotted path."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield from find_record_lists(value, f"{path}.{key}" if path else str(key))
    elif isinstance(obj, list) and obj:
        yield (path or "root"), obj


def record_to_row(item: Any) -> dict[str, Any]:
    """Turn one entry of a list into a table row."""
    if isinstance(item, dict):
        return flatten(item)
    if isinstance(item, (list, tuple)):
        # Some Garmin lists are [timestamp, value] pairs with no field names.
        return {f"col{i}": value for i, value in enumerate(item)}
    return {"value": item}


def safe_name(text: str) -> str:
    """Make a string safe to use inside a file name."""
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_")


def add_granular_rows(
    tables: dict[str, list[dict[str, Any]]],
    kind: str,
    data: Any,
    extra: dict[str, Any],
) -> None:
    """Add every list of records in a response to its own table.

    A response that is itself a list goes to "<kind>"; a list found inside the
    response goes to "<kind>_<list name>". `extra` columns (such as the date) go first.
    """
    for list_name, items in find_record_lists(data):
        name = safe_name(kind) if list_name == "root" else f"{safe_name(kind)}_{safe_name(list_name)}"
        rows = tables.setdefault(name, [])
        for item in items:
            rows.append({**extra, **add_readable_times(record_to_row(item))})


# ---------------------------------------------------------------------------
# Writing CSV files
# ---------------------------------------------------------------------------


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    """Write rows to a CSV. The columns are every key seen in any row, in first-seen order."""
    columns: list[str] = []
    seen: set[str] = set()
    for row in rows:
        for key in row:
            if key not in seen:
                seen.add(key)
                columns.append(key)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, restval="")
        writer.writeheader()
        writer.writerows(rows)
    log(f"Wrote {len(rows):>7} rows to {path.name}")


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------


def each_day(start: date, end: date):
    day = start
    while day <= end:
        yield day
        day += timedelta(days=1)


def date_chunks(start: date, end: date, size: int):
    """Split a date range into consecutive windows of at most `size` days."""
    chunk_start = start
    while chunk_start <= end:
        chunk_end = min(chunk_start + timedelta(days=size - 1), end)
        yield chunk_start, chunk_end
        chunk_start = chunk_end + timedelta(days=1)


# ---------------------------------------------------------------------------
# The main program
# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--start-date",
        type=date.fromisoformat,
        default=DEFAULT_START_DATE,
        metavar="YYYY-MM-DD",
        help=f"First day to download (default: {DEFAULT_START_DATE}).",
    )
    parser.add_argument(
        "--end-date",
        type=date.fromisoformat,
        default=DEFAULT_END_DATE,
        metavar="YYYY-MM-DD",
        help=f"Last day to download (default: {DEFAULT_END_DATE}).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("~/garmin-data/full-export"),
        help="Where to save the JSON and CSV files (default: ~/garmin-data/full-export).",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Request everything again, even data already saved in raw/.",
    )
    return parser.parse_args()


def download_activities(client, pacer, problems, tables, raw_dir, refresh, start_date, end_date):
    """Page through the activity list for the date range."""
    offset = 0
    while True:
        label = f"activities from #{offset}"
        raw_file = raw_dir / "activities" / f"{start_date}_{end_date}_from_{offset}.json"
        page, status = get_saved_or_fetch(
            pacer, problems, label, raw_file, end_date, refresh,
            client.search_activities,
            start=offset, limit=ACTIVITIES_PER_PAGE, start_date=start_date, end_date=end_date,
        )
        log(f"activities  #{offset}-{offset + ACTIVITIES_PER_PAGE - 1}  {status}")
        if page is None:
            return
        add_granular_rows(tables, "activities", page, {})
        # A full page means there may be more; a short page (or an unexpected shape) means done.
        if not isinstance(page, list) or len(page) < ACTIVITIES_PER_PAGE:
            return
        offset += ACTIVITIES_PER_PAGE


def download_ranges(client, pacer, problems, tables, raw_dir, refresh, start_date, end_date):
    """Fetch each range data type in windows of RANGE_CHUNK_DAYS days."""
    for kind, method_name in RANGE_KINDS.items():
        method = getattr(client, method_name)
        for chunk_start, chunk_end in date_chunks(start_date, end_date, RANGE_CHUNK_DAYS):
            label = f"{kind} {chunk_start} to {chunk_end}"
            raw_file = raw_dir / kind / f"{chunk_start}_{chunk_end}.json"
            data, status = get_saved_or_fetch(
                pacer, problems, label, raw_file, chunk_end, refresh,
                method, chunk_start, chunk_end,
            )
            log(f"{label}  {status}")
            if data is None:
                continue
            extra = {"chunk_start": chunk_start.isoformat(), "chunk_end": chunk_end.isoformat()}
            add_granular_rows(tables, kind, data, extra)
            # Keep any single numbers that sit next to the lists (totals, averages).
            totals = {k: v for k, v in flatten(data).items() if not k.endswith(".count")}
            if totals:
                rows = tables.setdefault(f"{safe_name(kind)}_totals", [])
                rows.append({**extra, **add_readable_times(totals)})


def download_days(client, pacer, problems, tables, daily_rows, raw_dir, refresh, start_date, end_date):
    """Fetch each day-by-day data type for every day in the range."""
    for day in each_day(start_date, end_date):
        iso = day.isoformat()
        summary_row = daily_rows.setdefault(iso, {"date": iso})
        statuses = []
        for kind, method_name in DAILY_KINDS.items():
            raw_file = raw_dir / kind / f"{iso}.json"
            data, status = get_saved_or_fetch(
                pacer, problems, f"{iso} {kind}", raw_file, day, refresh,
                getattr(client, method_name), day,
            )
            statuses.append(f"{kind}={status}")
            if data is None:
                continue
            for key, value in add_readable_times(flatten(data)).items():
                summary_row[f"{kind}.{key}"] = value
            add_granular_rows(tables, kind, data, {"date": iso})
        log(f"{iso}  " + "  ".join(statuses))


def main() -> int:
    args = parse_args()
    start_date: date = args.start_date
    end_date: date = args.end_date
    if start_date > end_date:
        log("The start date is after the end date.")
        return 1
    out_dir = args.out_dir.expanduser()
    raw_dir = out_dir / "raw"
    out_dir.mkdir(parents=True, exist_ok=True)

    days = (end_date - start_date).days + 1
    chunks = len(list(date_chunks(start_date, end_date, RANGE_CHUNK_DAYS)))
    estimate = days * len(DAILY_KINDS) + chunks * len(RANGE_KINDS) + 1
    seconds_per_batch = PAUSE_SECONDS + (REQUESTS_PER_BATCH - 1) * SECONDS_BETWEEN_REQUESTS
    minutes = estimate / REQUESTS_PER_BATCH * seconds_per_batch / 60
    log(f"{start_date} to {end_date}: {days} days, up to {estimate} requests.")
    log(f"If nothing is saved yet, that takes at least {minutes:.0f} minutes. "
        f"Already-saved data is read from {raw_dir} instead. Press Control+C to stop early.\n")

    # Step 1: trade your API key for a bearer token.
    try:
        with PersonalApiAuthenticator() as authenticator:
            token = authenticator.obtain_token(resolve_api_key())
    except GarminPersonalApiError as error:
        log(f"Could not get a token: {error}")
        return 1

    pacer = Pacer()
    problems: list[str] = []
    tables: dict[str, list[dict[str, Any]]] = {}  # CSV name -> rows
    daily_rows: dict[str, dict[str, Any]] = {}  # date -> combined summary row
    stopped_early = False

    # Step 2: fetch everything (or read it from raw/), a few requests at a time.
    with GarminPersonalApiClient(token.access_token) as client:
        try:
            download_activities(client, pacer, problems, tables, raw_dir, args.refresh, start_date, end_date)
            download_ranges(client, pacer, problems, tables, raw_dir, args.refresh, start_date, end_date)
            download_days(client, pacer, problems, tables, daily_rows, raw_dir, args.refresh, start_date, end_date)
        except StopDownload as reason:
            log(f"\nStopped: {reason}")
            stopped_early = True
        except KeyboardInterrupt:
            log("\nStopped by you. Saving CSVs for what was downloaded so far...")
            stopped_early = True

    # Step 3: write the CSV files.
    log(f"\nMade {pacer.count} requests to Garmin. Writing CSV files to {out_dir}")
    if daily_rows:
        write_csv(out_dir / "daily_summary.csv", list(daily_rows.values()))
    for name, rows in sorted(tables.items()):
        write_csv(out_dir / f"{name}.csv", rows)

    if problems:
        log(f"\n{len(problems)} requests failed (rerun to retry just those):")
        for problem in problems[:30]:
            log(f"  {problem}")
    return 1 if stopped_early else 0


if __name__ == "__main__":
    raise SystemExit(main())
