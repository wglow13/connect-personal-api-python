"""Convert Garmin FIT activity files into CSV files, one folder per data type.

What it does
------------
Give it FIT files, the ZIP files Garmin downloads (activity-<ID>.zip), or a folder
containing either. For every activity it writes one CSV per data type, into a folder
named after that data type:

    ~/garmin-data/fit-csv/
        record/25314888618.csv        second-by-second readings (heart rate, GPS, ...)
        lap/25314888618.csv
        session/25314888618.csv
        time_in_zone/25314888618.csv
        ...

Every CSV starts with an activity_id column, so files from the same folder can be
stacked into one table later.

Examples
--------
    python examples/convert_fit_files.py                       # everything in ~/garmin-data/activities
    python examples/convert_fit_files.py activity-25314888618.zip
    python examples/convert_fit_files.py ~/garmin-data/activities --skip-existing

Requires Garmin's FIT reader:  python -m pip install garmin-fit-sdk
"""

from __future__ import annotations

import argparse
import csv
import io
import re
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from garmin_fit_sdk import Decoder, Stream

# FIT timestamps in undocumented messages count seconds from 31 Dec 1989 (UTC).
FIT_EPOCH = datetime(1989, 12, 31, tzinfo=timezone.utc)

# GPS positions are stored in "semicircles"; multiply by this to get degrees.
SEMICIRCLES_TO_DEGREES = 180 / 2**31

# Messages Garmin's official reader returns only as numbers. These names are the ones
# FIT File Viewer shows for them; they are not official, and their columns stay numbered.
UNDOCUMENTED_MESSAGE_NAMES = {
    "22": "device_used",
    "79": "user_metrics",
    "140": "activity_metrics",
    "141": "epo_status",
    "147": "sensor_settings",
    "394": "cpe_status",
}

# Undocumented fields inside documented messages that FIT File Viewer names.
# Also unofficial; spot-check them against the viewer before relying on them.
UNDOCUMENTED_FIELD_NAMES = {
    "record": {136: "wrist_heart_rate", 143: "body_battery"},
}

# Field numbers that mean the same thing in every FIT message.
STANDARD_FIELD_NAMES = {253: "timestamp", 254: "message_index"}


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Finding activities
# ---------------------------------------------------------------------------


def activity_id_for(path: Path) -> str:
    """Use the first long number in the file name (e.g. 25314888618), else the file name."""
    match = re.search(r"\d{6,}", path.name)
    return match.group(0) if match else path.stem


def find_activities(inputs: list[Path]) -> dict[str, Path]:
    """Map activity ID -> file. If an activity has both a .fit and a .zip, the .fit wins."""
    files: list[Path] = []
    for item in inputs:
        if item.is_dir():
            files += [p for p in item.rglob("*") if p.suffix.lower() in (".fit", ".zip")]
        elif item.exists():
            files.append(item)
        else:
            log(f"Not found: {item}")
    activities: dict[str, Path] = {}
    for path in sorted(files):
        key = activity_id_for(path)
        if key not in activities or path.suffix.lower() == ".fit":
            activities[key] = path
    return activities


def read_fit_bytes(path: Path) -> list[bytes]:
    """Return the FIT file contents, opening a ZIP if needed."""
    if path.suffix.lower() != ".zip":
        return [path.read_bytes()]
    with zipfile.ZipFile(path) as archive:
        return [archive.read(n) for n in archive.namelist() if n.lower().endswith(".fit")]


# ---------------------------------------------------------------------------
# Turning FIT messages into rows
# ---------------------------------------------------------------------------


def folder_name(message_key: str) -> str | None:
    """'record_mesgs' -> 'record'; '140' -> 'activity_metrics'; other numbers -> None (skipped)."""
    if message_key.endswith("_mesgs"):
        return message_key[: -len("_mesgs")]
    return UNDOCUMENTED_MESSAGE_NAMES.get(message_key)


def to_cell(name: str, value: Any) -> Any:
    """Make one value CSV-friendly."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return "|".join("" if v is None else str(to_cell(name, v)) for v in value)
    if isinstance(value, int) and not isinstance(value, bool) and (
        name.endswith("_lat") or name.endswith("_long")
    ):
        return round(value * SEMICIRCLES_TO_DEGREES, 7)
    return value


def message_to_row(folder: str, message: dict, documented: bool, include_unknown: bool) -> dict:
    row: dict[str, Any] = {}
    extra_names = UNDOCUMENTED_FIELD_NAMES.get(folder, {})
    for key, value in message.items():
        if isinstance(key, int):
            if key in extra_names:
                name = extra_names[key]
            elif not documented and key in STANDARD_FIELD_NAMES:
                name = STANDARD_FIELD_NAMES[key]
                if name == "timestamp" and isinstance(value, int):
                    value = FIT_EPOCH + timedelta(seconds=value)
            elif documented and not include_unknown:
                continue  # hide unnamed fields, like the viewer's User Mode
            else:
                name = f"field_{key}"
        elif key == "developer_fields" and isinstance(value, dict):
            for dev_key, dev_value in value.items():
                row[f"developer_{dev_key}"] = to_cell(str(dev_key), dev_value)
            continue
        else:
            name = str(key)
        row[name] = to_cell(name, value)
    return row


def write_csv(path: Path, rows: list[dict]) -> None:
    columns: list[str] = []
    for row in rows:
        for key in row:
            if key not in columns:
                columns.append(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, restval="")
        writer.writeheader()
        writer.writerows(rows)


def convert_activity(activity_id: str, path: Path, out_dir: Path, include_unknown: bool) -> int:
    """Convert one activity. Returns the number of CSV files written."""
    written = 0
    contents = read_fit_bytes(path)
    if not contents:
        log(f"{activity_id}: no .fit file inside {path.name}")
        return 0
    for number, data in enumerate(contents):
        file_id = activity_id if len(contents) == 1 else f"{activity_id}_{number + 1}"
        decoder = Decoder(Stream.from_bytes_io(io.BytesIO(data)))
        if not decoder.is_fit():
            log(f"{file_id}: not a FIT file, skipped")
            continue
        messages, errors = decoder.read()
        if errors:
            log(f"{file_id}: the file has problems; saving what could be read ({errors[0]})")
        for key, items in messages.items():
            folder = folder_name(key)
            if folder is None:
                if not include_unknown:
                    continue
                folder = f"unknown_{key}"
            documented = key.endswith("_mesgs")
            rows = [
                {"activity_id": file_id, **message_to_row(folder, m, documented, include_unknown)}
                for m in items
            ]
            write_csv(out_dir / folder / f"{file_id}.csv", rows)
            written += 1
    return written


# ---------------------------------------------------------------------------
# The main program
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "inputs",
        nargs="*",
        type=Path,
        default=[Path("~/garmin-data/activities")],
        help="FIT files, ZIP files, or folders (default: ~/garmin-data/activities).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("~/garmin-data/fit-csv"),
        help="Where the data-type folders go (default: ~/garmin-data/fit-csv).",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip activities that were already converted.",
    )
    parser.add_argument(
        "--include-unknown",
        action="store_true",
        help="Also save unnamed fields and messages (like the viewer's Developer Mode).",
    )
    args = parser.parse_args()

    out_dir = args.out_dir.expanduser()
    activities = find_activities([p.expanduser() for p in args.inputs])
    if not activities:
        log("No .fit or .zip files found.")
        return 1
    log(f"Found {len(activities)} activities. Writing to {out_dir}")

    converted = skipped = failed = 0
    for activity_id, path in activities.items():
        if args.skip_existing and (out_dir / "file_id" / f"{activity_id}.csv").exists():
            skipped += 1
            continue
        try:
            count = convert_activity(activity_id, path, out_dir, args.include_unknown)
        except (OSError, zipfile.BadZipFile, ValueError) as error:
            log(f"{activity_id}: could not convert {path.name}: {error}")
            failed += 1
            continue
        log(f"{activity_id}: {count} CSV files")
        converted += 1

    log(f"\nDone: {converted} converted, {skipped} skipped, {failed} failed.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
