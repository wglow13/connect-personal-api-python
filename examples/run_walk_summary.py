"""Work out how much of each run, walk and hike was running, walking or standing.

What it does
------------
Reads your converted activities from ~/garmin-data/fit-csv and writes one row per run, walk
and hike to ~/garmin-data/activities_all/run_walk_summary.csv:

    run_mi, walk_mi, run_min, walk_min, stand_min     what your body was doing
    warmup_mi, active_mi, recovery_mi, rest_mi, ...   which part of the workout it was

These are two separate ways of dividing the same activity, so never add them together.
A warm-up can be running, walking or both.

The method column says where the run/walk numbers came from:
    garmin      Garmin's own run/walk detection, saved in the FIT file
    step_rate   no Garmin labels, so 140 or more steps a minute counts as running
    assumed     no step data: a run counts as all running, a walk or hike as all walking

Example
-------
    python examples/run_walk_summary.py
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from datetime import datetime
from pathlib import Path

SPORTS = {"running", "walking", "hiking"}
RUNNING_STEPS_PER_MINUTE = 140
MIN_RUN_SECONDS = 10      # shorter bursts in the step-rate method are noise, not running
MAX_GAP_SECONDS = 10      # a longer gap between readings is a pause, so its time isn't counted
METERS_PER_MILE = 1609.344

BODY = {"rwd_run": "run", "rwd_walk": "walk", "rwd_stand": "stand"}
PHASES = ("warmup", "active", "recovery", "rest", "cooldown")


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def number(text: str | None) -> float:
    return float(text) if text else 0.0


def read_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def from_step_rate(records: list[dict]) -> dict[str, list[float]] | None:
    """Return {"run": [meters, seconds], "walk": [...]}, or None if there is no step data."""
    if not any(r.get("cadence") for r in records):
        return None
    stretches: list[list] = []  # [is running, meters, seconds]
    for before, after in zip(records, records[1:]):
        seconds = (datetime.fromisoformat(after["timestamp"])
                   - datetime.fromisoformat(before["timestamp"])).total_seconds()
        meters = max(0.0, number(after.get("distance")) - number(before.get("distance")))
        # FIT files count one leg, so double it to get steps.
        steps = 2 * (number(before.get("cadence")) + number(before.get("fractional_cadence")))
        running = steps >= RUNNING_STEPS_PER_MINUTE
        if not stretches or stretches[-1][0] != running:
            stretches.append([running, 0.0, 0.0])
        stretches[-1][1] += meters
        stretches[-1][2] += seconds if seconds <= MAX_GAP_SECONDS else 0
    totals = {"run": [0.0, 0.0], "walk": [0.0, 0.0]}
    for running, meters, seconds in stretches:
        kind = "run" if running and seconds >= MIN_RUN_SECONDS else "walk"
        totals[kind][0] += meters
        totals[kind][1] += seconds
    return totals


def summarize(session: dict, splits: list[dict], records: list[dict]) -> dict:
    """Build one summary row from an activity's session, split and record rows."""
    total, seconds = number(session["total_distance"]), number(session["total_timer_time"])
    body = {"run": [0.0, 0.0], "walk": [0.0, 0.0], "stand": [0.0, 0.0]}
    phases = {name: [0.0, 0.0] for name in PHASES}
    method = ""
    for split in splits:
        kind = split["split_type"]
        if kind in BODY:
            method, target = "garmin", body[BODY[kind]]
        elif kind.removeprefix("interval_") in phases:
            target = phases[kind.removeprefix("interval_")]
        else:
            continue
        target[0] += number(split.get("total_distance"))
        target[1] += number(split.get("total_timer_time"))
    if not method:
        measured = from_step_rate(records)
        method = "step_rate" if measured else "assumed"
        body.update(measured or {"run" if session["sport"] == "running" else "walk": [total, seconds]})

    moving = body["run"][0] + body["walk"][0]
    row = {
        "activity_id": session["activity_id"],
        "start_time": session["start_time"],
        "sport": session["sport"],
        "sub_sport": session["sub_sport"],
        "method": method,
        "distance_mi": round(total / METERS_PER_MILE, 3),
        "run_mi": round(body["run"][0] / METERS_PER_MILE, 3),
        "walk_mi": round(body["walk"][0] / METERS_PER_MILE, 3),
        "run_share_pct": round(100 * body["run"][0] / moving) if moving else "",
        "run_min": round(body["run"][1] / 60, 1),
        "walk_min": round(body["walk"][1] / 60, 1),
        "stand_min": round(body["stand"][1] / 60, 1),
    }
    for name, (meters, phase_seconds) in phases.items():
        row[f"{name}_mi"] = round(meters / METERS_PER_MILE, 3)
        row[f"{name}_min"] = round(phase_seconds / 60, 1)
    return row


def summarize_all(fit_csv: Path) -> list[dict]:
    rows = []
    for path in sorted((fit_csv / "session").glob("*.csv")):
        splits = read_rows(fit_csv / "split" / path.name)
        for session in read_rows(path)[:1]:
            if session["sport"] not in SPORTS:
                continue
            labelled = any(s["split_type"] in BODY for s in splits)
            records = [] if labelled else read_rows(fit_csv / "record" / path.name)
            rows.append(summarize(session, splits, records))
    return sorted(rows, key=lambda row: row["start_time"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--fit-csv-dir", type=Path, default=Path("~/garmin-data/fit-csv"),
                        help="Converted activities (default: ~/garmin-data/fit-csv).")
    parser.add_argument("--out", type=Path,
                        default=Path("~/garmin-data/activities_all/run_walk_summary.csv"),
                        help="The file to write (default: activities_all/run_walk_summary.csv).")
    args = parser.parse_args()

    rows = summarize_all(args.fit_csv_dir.expanduser())
    if not rows:
        log(f"No runs, walks or hikes in {args.fit_csv_dir}. Run convert_fit_files.py first.")
        return 1
    out = args.out.expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    temporary = out.with_suffix(".csv.tmp")
    with temporary.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    os.replace(temporary, out)
    log(f"Run/walk summary: {len(rows)} activities in {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
