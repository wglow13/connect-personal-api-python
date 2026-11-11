"""Download sleep, heart rate and HRV data from Garmin's Personal API into CSV files.

What it does
------------
For every calendar day in the range you choose, it asks Garmin for three things:
sleep, heart rate and HRV. Then it saves:

1. raw/<kind>/<date>.json   The untouched response from Garmin. This is the most
                            complete copy of your data, and it lets the script resume
                            if it is interrupted (finished days are not downloaded again).
2. daily_summary.csv        One row per day with the summary numbers from all three kinds.
3. <kind>_<list>.csv        Granular files: one row per reading, such as every
                            heart-rate sample or every sleep stage period.

Example
-------
    python download_health_data.py --days 3          # a quick test run first
    python download_health_data.py --days 180        # about six months
    python download_health_data.py --start-date 2026-05-01 --end-date 2026-10-31
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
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

# The name we use for each kind of data -> the client method that fetches one day of it.
DATA_KINDS = {
    "sleep": "get_daily_sleep",
    "heart_rate": "get_daily_heart_rate",
    "hrv": "get_daily_hrv",
}

# The last couple of days are always downloaded again, because a watch that synced
# late can add to them. Older days are only downloaded once.
REFETCH_RECENT_DAYS = 2


def log(message: str) -> None:
    """Print a progress message. stderr keeps it separate from any real output."""
    print(message, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Talking to Garmin
# ---------------------------------------------------------------------------


def fetch_with_retry(client: GarminPersonalApiClient, method_name: str, day: date) -> Any:
    """Call one client method for one day. If Garmin says "slow down" (HTTP 429), wait and retry."""
    method = getattr(client, method_name)
    for attempt in range(1, 4):
        try:
            return method(day)
        except HttpError as error:
            if error.status_code == 429 and attempt < 3:
                wait = 30 * attempt
                log(f"  Garmin asked us to slow down; waiting {wait} seconds...")
                time.sleep(wait)
                continue
            raise


def get_day(
    client: GarminPersonalApiClient,
    kind: str,
    day: date,
    raw_dir: Path,
    refresh: bool,
) -> tuple[Any, bool]:
    """Return (data, downloaded_now) for one kind of data on one day.

    Uses the saved copy in raw/ when there is one, unless it is recent or --refresh was given.
    """
    raw_file = raw_dir / kind / f"{day.isoformat()}.json"
    is_recent = day >= date.today() - timedelta(days=REFETCH_RECENT_DAYS)
    if raw_file.exists() and not refresh and not is_recent:
        return json.loads(raw_file.read_text(encoding="utf-8")), False

    data = fetch_with_retry(client, DATA_KINDS[kind], day)
    raw_file.parent.mkdir(parents=True, exist_ok=True)
    # A day with no data is saved as "null" so we don't keep asking about it.
    raw_file.write_text(json.dumps(data), encoding="utf-8")
    return data, True


# ---------------------------------------------------------------------------
# Turning Garmin's nested JSON into flat table rows
# ---------------------------------------------------------------------------


def flatten(obj: Any, prefix: str = "") -> dict[str, Any]:
    """Flatten nested dictionaries into one level, joining names with dots.

    {"a": {"b": 1}} becomes {"a.b": 1}. Lists are not expanded here (they become
    the granular CSVs); each list is summarised as "<name>.count", its length.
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
    log(f"Wrote {len(rows):>7} rows to {path}")


def safe_name(text: str) -> str:
    """Make a string safe to use inside a file name."""
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_")


# ---------------------------------------------------------------------------
# The main program
# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--start-date", type=date.fromisoformat, metavar="YYYY-MM-DD")
    parser.add_argument(
        "--end-date",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        default=date.today(),
        help="Last day to download (default: today).",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=90,
        help="How many days back from the end date, used when --start-date is not given (default: 90).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("~/garmin-data"),
        help="Where to save everything (default: ~/garmin-data, outside your repository).",
    )
    parser.add_argument(
        "--pause",
        type=float,
        default=0.3,
        help="Seconds to wait between requests, to be polite to Garmin (default: 0.3).",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Download every day again, even if a saved copy exists.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    end_date: date = args.end_date
    start_date: date = args.start_date or end_date - timedelta(days=args.days - 1)
    if start_date > end_date:
        log("The start date is after the end date.")
        return 1

    out_dir = args.out_dir.expanduser()
    raw_dir = out_dir / "raw"
    out_dir.mkdir(parents=True, exist_ok=True)

    # Step 1: trade your API key for a bearer token (see auth.py).
    try:
        with PersonalApiAuthenticator() as authenticator:
            token = authenticator.obtain_token(resolve_api_key())
    except GarminPersonalApiError as error:
        log(f"Could not get a token: {error}")
        return 1

    total_days = (end_date - start_date).days + 1
    log(f"Downloading {total_days} days ({start_date} to {end_date}) into {out_dir}")

    daily_rows: dict[str, dict[str, Any]] = {}  # date -> combined summary row
    granular_rows: dict[tuple[str, str], list[dict[str, Any]]] = {}  # (kind, list name) -> rows
    problems: list[str] = []
    stopped_early = False

    # Step 2: use the token to fetch each day.
    with GarminPersonalApiClient(token.access_token) as client:
        day = start_date
        while day <= end_date:
            iso = day.isoformat()
            summary_row = daily_rows.setdefault(iso, {"date": iso})
            status = []
            downloaded_anything = False

            for kind in DATA_KINDS:
                try:
                    data, downloaded = get_day(client, kind, day, raw_dir, args.refresh)
                except HttpError as error:
                    if error.status_code == 401:
                        log("Garmin rejected the token (401). Run `gc-personal refresh-token`, then rerun.")
                        stopped_early = True
                        break
                    problems.append(f"{iso} {kind}: HTTP {error.status_code}")
                    status.append(f"{kind}=ERROR {error.status_code}")
                    continue
                except (OSError, ValueError) as error:
                    problems.append(f"{iso} {kind}: {error}")
                    status.append(f"{kind}=ERROR")
                    continue

                downloaded_anything = downloaded_anything or downloaded
                if data is None:
                    status.append(f"{kind}=none")
                    continue
                status.append(f"{kind}=ok")

                # The summary numbers for this day.
                for key, value in add_readable_times(flatten(data)).items():
                    summary_row[f"{kind}.{key}"] = value

                # Every list of readings becomes rows in its own granular CSV.
                for list_name, items in find_record_lists(data):
                    bucket = granular_rows.setdefault((kind, list_name), [])
                    for item in items:
                        bucket.append({"date": iso, **add_readable_times(record_to_row(item))})

            if stopped_early:
                break
            log(f"{iso}  " + "  ".join(status))
            if downloaded_anything:
                time.sleep(args.pause)
            day += timedelta(days=1)

    # Step 3: write the CSV files (even if we stopped early, so nothing is wasted).
    write_csv(out_dir / "daily_summary.csv", list(daily_rows.values()))
    for (kind, list_name), rows in sorted(granular_rows.items()):
        write_csv(out_dir / f"{kind}_{safe_name(list_name)}.csv", rows)

    if problems:
        log(f"\n{len(problems)} requests failed (rerun to retry them):")
        for problem in problems[:20]:
            log(f"  {problem}")
    return 1 if stopped_early else 0


if __name__ == "__main__":
    raise SystemExit(main())
