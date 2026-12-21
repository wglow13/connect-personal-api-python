"""Download the original activity file (a ZIP holding the FIT file) for every activity you haven't downloaded yet.

What it does
------------
1. Reads the activity IDs from the activityId column of
   ~/garmin-data/full-export/activities.csv (made by download_all_health_data.py).
2. Skips any activity that already has a file in ~/garmin-data/activities
   (activity-<ID>.zip, or a .fit file with the ID in its name).
3. Downloads the rest, slowly: 1 second between downloads and a 15-second pause
   after every 5, the same pacing as download_all_health_data.py.

Each download is saved as ~/garmin-data/activities/activity-<ID>.zip, the same name
`gc-personal activity-download` uses. convert_fit_files.py can read these ZIPs directly.

Some activities (for example ones entered by hand) have no original file. Garmin answers
those with an error; their IDs are listed in _no_file.txt so they aren't requested again.

Examples
--------
    python examples/download_activity_files.py
    python examples/download_activity_files.py --dry-run      # only show what would be downloaded
    python examples/convert_fit_files.py --skip-existing      # then convert the new ones to CSV
"""

from __future__ import annotations

import argparse
import csv
import sys
import time
from pathlib import Path

from garmin_personal_api import (
    GarminPersonalApiClient,
    GarminPersonalApiError,
    HttpError,
    PersonalApiAuthenticator,
    resolve_api_key,
)

# Pacing: a short gap between every download, and a longer pause after each batch.
SECONDS_BETWEEN_REQUESTS = 1
REQUESTS_PER_BATCH = 5
PAUSE_SECONDS = 15

NO_FILE_LIST = "_no_file.txt"


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


class StopDownload(Exception):
    """Raised when it is not safe or useful to keep making requests."""


class Pacer:
    """Space out requests: a short gap between each, and a longer pause after every batch."""

    def __init__(self) -> None:
        self.count = 0

    def wait_if_needed(self) -> None:
        if self.count:
            time.sleep(PAUSE_SECONDS if self.count % REQUESTS_PER_BATCH == 0 else SECONDS_BETWEEN_REQUESTS)
        self.count += 1


# ---------------------------------------------------------------------------
# Working out what to download
# ---------------------------------------------------------------------------


def read_activity_ids(csv_path: Path, column: str) -> list[str]:
    """Return the activity IDs in the CSV column, in file order, without duplicates."""
    with csv_path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        if column not in (reader.fieldnames or []):
            raise SystemExit(f"{csv_path} has no column named {column!r}.")
        ids: list[str] = []
        for row in reader:
            value = (row.get(column) or "").strip()
            if value.endswith(".0"):  # in case a spreadsheet saved the IDs as decimals
                value = value[:-2]
            if value.isdigit() and value not in ids:
                ids.append(value)
    return ids


def already_downloaded(activity_id: str, activities_dir: Path) -> bool:
    """True if any .zip or .fit file in the folder (or its subfolders) has this ID in its name."""
    for path in activities_dir.rglob(f"*{activity_id}*"):
        if path.is_file() and path.suffix.lower() in (".zip", ".fit"):
            return True
    return False


def read_no_file_list(activities_dir: Path) -> set[str]:
    path = activities_dir / NO_FILE_LIST
    if not path.exists():
        return set()
    return {line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}


def add_to_no_file_list(activities_dir: Path, activity_id: str) -> None:
    with (activities_dir / NO_FILE_LIST).open("a", encoding="utf-8") as handle:
        handle.write(activity_id + "\n")


# ---------------------------------------------------------------------------
# Downloading
# ---------------------------------------------------------------------------


def download(pacer: Pacer, client: GarminPersonalApiClient, activity_id: str) -> bytes:
    """Download one activity's ZIP. Stops everything on 401 or repeated 429."""
    for attempt in range(1, 4):
        pacer.wait_if_needed()
        try:
            return client.download_activity(int(activity_id))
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
    raise StopDownload("Unreachable")


def save(activities_dir: Path, activity_id: str, content: bytes) -> Path:
    """Write to a temporary name first, so a stopped download never looks finished."""
    final = activities_dir / f"activity-{activity_id}.zip"
    partial = final.with_suffix(".zip.part")
    partial.write_bytes(content)
    partial.replace(final)
    return final


# ---------------------------------------------------------------------------
# The main program
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--csv",
        type=Path,
        default=Path("~/garmin-data/full-export/activities.csv"),
        help="CSV with the activity IDs (default: ~/garmin-data/full-export/activities.csv).",
    )
    parser.add_argument(
        "--column",
        default="activityId",
        help="Name of the column holding the IDs (default: activityId).",
    )
    parser.add_argument(
        "--activities-dir",
        type=Path,
        default=Path("~/garmin-data/activities"),
        help="Where downloaded files are kept (default: ~/garmin-data/activities).",
    )
    parser.add_argument(
        "--retry-no-file",
        action="store_true",
        help=f"Also try again the activities listed in {NO_FILE_LIST}.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be downloaded, without contacting Garmin.",
    )
    args = parser.parse_args()

    csv_path = args.csv.expanduser()
    activities_dir = args.activities_dir.expanduser()
    activities_dir.mkdir(parents=True, exist_ok=True)

    all_ids = read_activity_ids(csv_path, args.column)
    no_file = set() if args.retry_no_file else read_no_file_list(activities_dir)
    have = [i for i in all_ids if already_downloaded(i, activities_dir)]
    skipped_no_file = [i for i in all_ids if i in no_file and i not in have]
    to_download = [i for i in all_ids if i not in have and i not in no_file]

    batches = -(-len(to_download) // REQUESTS_PER_BATCH)
    minutes = (len(to_download) * SECONDS_BETWEEN_REQUESTS + batches * PAUSE_SECONDS) / 60
    log(f"{len(all_ids)} activities in {csv_path.name}: {len(have)} already downloaded, "
        f"{len(skipped_no_file)} known to have no file, {len(to_download)} to download "
        f"(about {minutes:.0f} minutes).")
    if args.dry_run:
        for activity_id in to_download:
            log(f"  would download {activity_id}")
        return 0
    if not to_download:
        return 0

    try:
        with PersonalApiAuthenticator() as authenticator:
            token = authenticator.obtain_token(resolve_api_key())
    except GarminPersonalApiError as error:
        log(f"Could not get a token: {error}")
        return 1

    pacer = Pacer()
    downloaded = 0
    problems: list[str] = []
    with GarminPersonalApiClient(token.access_token) as client:
        try:
            for number, activity_id in enumerate(to_download, start=1):
                prefix = f"[{number}/{len(to_download)}] {activity_id}"
                try:
                    content = download(pacer, client, activity_id)
                except HttpError as error:
                    if error.status_code in (400, 404):
                        add_to_no_file_list(activities_dir, activity_id)
                        log(f"{prefix}  no file (HTTP {error.status_code}); won't ask again")
                    else:
                        problems.append(f"{activity_id}: HTTP {error.status_code}")
                        log(f"{prefix}  ERROR {error.status_code}; will retry next run")
                    continue
                except GarminPersonalApiError as error:  # e.g. an empty file
                    add_to_no_file_list(activities_dir, activity_id)
                    log(f"{prefix}  no file ({error}); won't ask again")
                    continue
                except OSError as error:  # network trouble
                    problems.append(f"{activity_id}: {error}")
                    log(f"{prefix}  ERROR ({error}); will retry next run")
                    continue
                path = save(activities_dir, activity_id, content)
                downloaded += 1
                log(f"{prefix}  saved {path.name} ({len(content) // 1024} KB)")
        except StopDownload as reason:
            log(f"\nStopped: {reason}")
        except KeyboardInterrupt:
            log("\nStopped by you. Finished downloads are kept; rerun to continue.")

    log(f"\nDownloaded {downloaded} files with {pacer.count} requests.")
    if problems:
        log(f"{len(problems)} failed and will be retried next run:")
        for problem in problems:
            log(f"  {problem}")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
