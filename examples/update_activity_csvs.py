"""Bring every activity CSV up to date. This is the one command to run each day.

What it does
------------
1. Downloads activity files you don't have yet     (download_activity_files.py)
2. Converts the new ones to CSV                    (convert_fit_files.py --skip-existing)
3. Rebuilds the combined CSVs in activities_all    (combine_fit_csv.py)

Step 1 finds new activities in full-export/activities.csv, so run
download_all_health_data.py first. If the download fails, steps 2 and 3 still run on the
files you already have, and this script reports the failure at the end.

Examples
--------
    python examples/update_activity_csvs.py
    python examples/update_activity_csvs.py --skip-download   # only use files already here
    python examples/update_activity_csvs.py --reconvert       # redo every activity, for
                                                              # example after adding names to
                                                              # convert_fit_files.py
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent


def run(script: str, *options: str) -> bool:
    """Run another script from this folder. Returns True if it worked."""
    print(f"\n=== {script}", file=sys.stderr, flush=True)
    return subprocess.run([sys.executable, str(SCRIPTS / script), *options]).returncode == 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--skip-download", action="store_true",
                        help="Don't contact Garmin; only use files already downloaded.")
    parser.add_argument("--reconvert", action="store_true",
                        help="Convert every activity again, not just new ones.")
    args = parser.parse_args()

    results: dict[str, bool] = {}
    if not args.skip_download:
        results["download"] = run("download_activity_files.py")
    results["convert"] = run("convert_fit_files.py", *([] if args.reconvert else ["--skip-existing"]))
    results["combine"] = run("combine_fit_csv.py")

    failed = [step for step, worked in results.items() if not worked]
    if failed:
        print(f"\nFinished with problems in: {', '.join(failed)}", file=sys.stderr)
        return 1
    print("\nEverything is up to date.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
