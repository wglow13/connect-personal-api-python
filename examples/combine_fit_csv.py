"""Combine the per-activity CSV files into one CSV per data type.

    ~/garmin-data/fit-csv/lap/<activity ID>.csv  (one per activity)
        ->  ~/garmin-data/activities_all/lap.csv  (every activity)

The activity_id column says which activity each row came from. Each combined file is
rebuilt from scratch, so running this again never creates duplicate rows.

Columns still called field_<number> have no known meaning. They are left out here, but
stay in the per-activity files. Use --keep-unnamed to include them.

Examples
--------
    python examples/combine_fit_csv.py
    python examples/combine_fit_csv.py --keep-unnamed
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sys
from pathlib import Path

UNNAMED_COLUMN = re.compile(r"field_\d+")


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def combine_folder(folder: Path, out_path: Path, keep_unnamed: bool = False) -> tuple[int, int]:
    """Combine one data type. Returns (activities, rows)."""
    files = sorted(folder.glob("*.csv"))
    # Activities have different columns, so collect every column before writing anything.
    columns: dict[str, None] = {"activity_id": None}
    for path in files:
        with path.open(newline="", encoding="utf-8") as handle:
            columns.update(dict.fromkeys(next(csv.reader(handle), [])))
    named = [c for c in columns if not UNNAMED_COLUMN.fullmatch(c)]
    unnamed = sorted(columns.keys() - set(named), key=lambda c: int(c.removeprefix("field_")))
    fieldnames = named + unnamed if keep_unnamed else named

    # Write to a temporary file first, so an interrupted run can't leave half a file behind.
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = out_path.with_suffix(".csv.tmp")
    row_count = 0
    with temporary.open("w", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(out, fieldnames=fieldnames, restval="", extrasaction="ignore")
        writer.writeheader()
        for path in files:
            with path.open(newline="", encoding="utf-8") as handle:
                for row in csv.DictReader(handle):
                    writer.writerow(row)
                    row_count += 1
    os.replace(temporary, out_path)
    return len(files), row_count


def combine_all(in_dir: Path, out_dir: Path, keep_unnamed: bool = False) -> dict[str, tuple[int, int]]:
    """Combine every data type. Returns {data type: (activities, rows)}."""
    return {
        folder.name: combine_folder(folder, out_dir / f"{folder.name}.csv", keep_unnamed)
        for folder in sorted(in_dir.iterdir())
        if folder.is_dir() and any(folder.glob("*.csv"))
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--in-dir", type=Path, default=Path("~/garmin-data/fit-csv"),
                        help="Per-activity CSV folders (default: ~/garmin-data/fit-csv).")
    parser.add_argument("--out-dir", type=Path, default=Path("~/garmin-data/activities_all"),
                        help="Where the combined files go (default: ~/garmin-data/activities_all).")
    parser.add_argument("--keep-unnamed", action="store_true",
                        help="Also include the field_<number> columns.")
    args = parser.parse_args()

    in_dir = args.in_dir.expanduser()
    if not in_dir.is_dir():
        log(f"Not found: {in_dir}. Run convert_fit_files.py first.")
        return 1
    results = combine_all(in_dir, args.out_dir.expanduser(), args.keep_unnamed)
    for name, (activities, rows) in results.items():
        log(f"{name + '.csv':<28}{rows:>9,} rows from {activities} activities")
    log(f"\nDone: {len(results)} combined files in {args.out_dir.expanduser()}")
    return 0 if results else 1


if __name__ == "__main__":
    raise SystemExit(main())
