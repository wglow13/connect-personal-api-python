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

Every CSV starts with an activity_id column. combine_fit_csv.py uses it to stack the files
from each folder into one table.

Columns called field_<number> are values Garmin doesn't document and nobody has identified.
They are always at the end of the file.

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
import json
import re
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from garmin_fit_sdk import Decoder, Profile, Stream

# FIT timestamps in undocumented messages count seconds from 31 Dec 1989 (UTC).
FIT_EPOCH = datetime(1989, 12, 31, tzinfo=timezone.utc)

# GPS positions are stored in "semicircles"; multiply by this to get degrees.
SEMICIRCLES_TO_DEGREES = 180 / 2**31

# Messages Garmin's official reader returns only as numbers. These names are the ones
# FIT File Viewer shows for them; they are not official.
UNDOCUMENTED_MESSAGE_NAMES = {
    "22": "device_used",
    "79": "user_metrics",
    "140": "activity_metrics",
    "141": "epo_status",
    "147": "sensor_settings",
    "394": "cpe_status",
}


# ---------------------------------------------------------------------------
# Naming and decoding undocumented fields
# ---------------------------------------------------------------------------


def scaled(factor: float, digits: int) -> Callable[[int], float]:
    """Turn a stored whole number into its real value, e.g. 36 -> 3.6."""
    return lambda value: round(value * factor, digits)


def coded(names: dict[int, str]) -> Callable[[int], Any]:
    """Turn a code number into its name. Codes that aren't in the list stay numbers."""
    return lambda value: names.get(value, value)


def fit_time(value: int) -> datetime:
    return FIT_EPOCH + timedelta(seconds=value)


def local_time(value: int) -> datetime:
    """Local clock time. It has no UTC offset, so none is written."""
    return fit_time(value).replace(tzinfo=None)


def split_ant_id(value: int) -> str:
    """Split an ANT sensor ID into its parts, in the format FIT File Viewer uses."""
    parts = {
        "ant_extended_device_number_upper_nibble": f"{value >> 28 & 0xF:X}",
        "ant_transmission_type_lower_nibble": f"{value >> 24 & 0xF:X}",
        "ant_device_type": f"{value >> 16 & 0xFF:02X}",
        "ant_device_number": f"{value & 0xFFFF:04X}",
    }
    return json.dumps(parts, separators=(",", ":"))


FIT_TYPES = Profile["types"]
on_off = coded({0: "off", 1: "on"})
gender = coded(FIT_TYPES["gender"])
primary_benefit = coded(
    {
        0: "unknown",
        1: "recovery",
        2: "base",
        3: "tempo",
        4: "threshold",
        5: "vo2_max",
        6: "anaerobic_capacity",
    }
)
# VO2 max is stored as METs (1 MET = 3.5 ml/kg/min), multiplied by 65536 or 1024.
vo2_max_65536 = scaled(3.5 / 65536, 4)
vo2_max_1024 = scaled(3.5 / 1024, 2)

# {data type: {field number: (column name, how to decode it)}}
#
# None of these are official. The names come from FIT File Viewer. Each field number was
# found by comparing the viewer's CSV files with the raw FIT values, then checked against
# all downloaded activities and Garmin Connect's activity list where it has the same value.
#
# The viewer also shows these, but the evidence fits more than one field number, so they are
# left out rather than guessed:
#   sensor_settings: use_for_speed, use_for_distance (two of 45, 46, 51 and 53)
#   training_settings: power_averaging, auto_scroll, broadcast_heart_rate, touch
#   user_profile: gender_x (62 or 70)
UNDOCUMENTED_FIELDS: dict[str, dict[int, tuple[str, Callable[[int], Any] | None]]] = {
    "activity_metrics": {
        1: ("new_hr_max", None),
        4: ("aerobic_training_effect", scaled(0.1, 1)),
        7: ("vo2_max", vo2_max_65536),
        9: ("recovery_time", None),
        11: ("sport", coded(FIT_TYPES["sport"])),
        17: ("ending_performance_condition", None),
        20: ("anaerobic_training_effect", scaled(0.1, 1)),
        25: ("ending_body_battery", None),
        29: ("first_vo2_max", vo2_max_65536),
        41: ("primary_benefit", primary_benefit),
        48: ("local_timestamp", local_time),
        50: ("ending_potential", None),
        60: ("total_ascent", None),
        61: ("total_descent", None),
        63: ("average_heartrate", None),
    },
    "battery": {
        0: ("battery_voltage", scaled(0.001, 3)),
        3: ("temperature", None),
    },
    "cpe_status": {
        0: ("status", coded({1: "current"})),
        1: ("start_time", fit_time),
        2: ("end_time", fit_time),
    },
    "device_used": {
        0: ("speed", None),
        1: ("distance", None),
        2: ("cadence", None),
        3: ("elevation", None),
        4: ("heart_rate", None),
    },
    "epo_status": {0: ("status", coded({0: "expired"}))},
    "lap": {
        145: ("est_sweat_loss", None),
        152: ("execution_score", None),
    },
    "record": {
        136: ("wrist_heart_rate", None),
        143: ("body_battery", None),
    },
    "sensor_settings": {
        0: ("ant_id", split_ant_id),
        2: ("name", None),
        32: ("product", coded({**FIT_TYPES["garmin_product"], 4607: "hrm_600"})),
        33: ("manufacturer", coded(FIT_TYPES["manufacturer"])),
        73: ("connection_type", coded(FIT_TYPES["source_type"])),
        94: ("device_type", coded({1: "external_heart_rate"})),
    },
    "session": {
        151: ("total_sets", None),
        152: ("volume", scaled(0.01, 2)),
        178: ("est_sweat_loss", None),
        188: ("primary_benefit", primary_benefit),
        220: ("pack_weight", scaled(0.1, 1)),
    },
    "sport": {15: ("popularity_routing", on_off)},
    "training_settings": {
        2: ("virtual_partner_pace", scaled(0.001, 3)),
        3: ("auto_lap_mode", coded({6: "manual_only"})),
        4: ("auto_lap_distance", scaled(0.01, 2)),
        7: ("auto_pause", on_off),
        8: ("auto_pause_threshold", scaled(0.001, 3)),
        27: ("satellites", coded({8: "all_multi_band"})),
        35: ("speed_3d", on_off),
        36: ("distance_3d", on_off),
        37: ("auto_climb", on_off),
        41: ("auto_climb_vertical_speed", scaled(0.036, 1)),
        42: ("auto_climb_mode_switch", None),
        46: ("lap_key", on_off),
        63: ("climb_pro", on_off),
        106: ("record_temperature", on_off),
    },
    "user_metrics": {
        0: ("vo2_max", vo2_max_1024),
        1: ("age", None),
        2: ("height", scaled(0.01, 2)),
        3: ("weight", scaled(0.1, 1)),
        4: ("gender", gender),
        6: ("max_hr", None),
        8: ("remaining_recovery_time", None),
        11: ("lthr", None),
        12: ("ltpower", None),
        13: ("ltspeed", scaled(0.1, 1)),
        15: ("beginning_body_battery", None),
        16: ("start_of_activity", fit_time),
        19: ("first_vo2_max", vo2_max_65536),
        32: ("beginning_potential", None),
        35: ("end_of_previous_activity", fit_time),
        39: ("wake_up_time", fit_time),
    },
    "user_profile": {
        24: ("year_of_birth", lambda value: 1900 + value),
        37: ("ltspeed", scaled(0.1, 1)),
        41: ("time_last-lthr_update", fit_time),
    },
}

# Field numbers that mean the same thing in every FIT message.
STANDARD_FIELDS = {253: ("timestamp", fit_time), 254: ("message_index", None)}

UNNAMED_COLUMN = re.compile(r"field_\d+")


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
    named: dict[str, Any] = {}
    unnamed: dict[str, Any] = {}
    known_fields = {**STANDARD_FIELDS, **UNDOCUMENTED_FIELDS.get(folder, {})}
    for key, value in message.items():
        if isinstance(key, int):
            if key in known_fields:
                name, decode = known_fields[key]
                if decode and isinstance(value, int):
                    value = decode(value)
                named[name] = to_cell(name, value)
            elif not documented or include_unknown:
                unnamed[f"field_{key}"] = to_cell("", value)
            # Otherwise hide the unnamed field, like the viewer's User Mode.
        elif key == "developer_fields" and isinstance(value, dict):
            for dev_key, dev_value in value.items():
                named[f"developer_{dev_key}"] = to_cell(str(dev_key), dev_value)
        else:
            if key == "local_timestamp" and isinstance(value, int):
                value = local_time(value)
            named[str(key)] = to_cell(str(key), value)
    return {**named, **unnamed}


def write_csv(path: Path, rows: list[dict]) -> None:
    columns: list[str] = []
    for row in rows:
        for key in row:
            if key not in columns:
                columns.append(key)
    columns.sort(key=lambda c: bool(UNNAMED_COLUMN.fullmatch(c)))  # unnamed columns last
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
        # --skip-existing looks for the file_id CSV, so write it last: an activity that was
        # interrupted halfway is then converted again next time.
        for key, items in sorted(messages.items(), key=lambda pair: pair[0] == "file_id_mesgs"):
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
