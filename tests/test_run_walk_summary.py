"""Tests for examples/run_walk_summary.py. All values here are made up."""

from __future__ import annotations

import csv
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "examples"))

import run_walk_summary as rw  # noqa: E402

MILE = 1609.344


def split(kind: str, meters: float, seconds: float) -> dict:
    return {"split_type": kind, "total_distance": str(meters), "total_timer_time": str(seconds)}


def records(*stretches: tuple[int, int | None, float]) -> list[dict]:
    """Build one record a second from (seconds, steps per minute, meters per second)."""
    rows, distance, second = [], 0.0, 0
    for seconds, steps, speed in stretches:
        for _ in range(seconds):
            rows.append({
                "timestamp": f"2026-01-01T00:{second // 60:02d}:{second % 60:02d}+00:00",
                "distance": str(distance),
                "cadence": "" if steps is None else str(steps // 2),
                "fractional_cadence": "0.0",
            })
            distance += speed
            second += 1
    return rows


def session(sport: str, meters: float, seconds: float) -> dict:
    return {"activity_id": "1", "sport": sport, "sub_sport": "generic",
            "start_time": "2026-01-01T12:00:00+00:00", "total_distance": str(meters),
            "total_timer_time": str(seconds)}


def test_garmin_labels_are_used_and_phases_are_not_double_counted():
    row = rw.summarize(session("running", 2 * MILE, 1500), [
        split("rwd_run", 1.5 * MILE, 900), split("rwd_walk", 0.5 * MILE, 540),
        split("rwd_stand", 0, 60), split("interval_warmup", 0.5 * MILE, 500),
        split("interval_active", 1.5 * MILE, 1000),
    ], [])
    assert (row["method"], row["run_mi"], row["walk_mi"]) == ("garmin", 1.5, 0.5)
    assert (row["run_min"], row["walk_min"], row["stand_min"]) == (15.0, 9.0, 1.0)
    assert row["run_share_pct"] == 75
    assert (row["warmup_mi"], row["active_mi"], row["cooldown_mi"]) == (0.5, 1.5, 0)


def test_step_rate_finds_jogging_in_a_walk():
    row = rw.summarize(session("walking", 260, 120), [], records((60, 100, 1.3), (60, 156, 3.0)))
    assert row["method"] == "step_rate"
    assert row["run_min"] == pytest.approx(1, abs=0.05)
    assert row["walk_min"] == pytest.approx(1, abs=0.05)
    assert row["run_mi"] > row["walk_mi"]


def test_short_bursts_are_not_running():
    row = rw.summarize(session("hiking", 100, 65), [], records((30, 100, 1), (5, 160, 1), (30, 100, 1)))
    assert row["run_mi"] == 0


def test_a_walk_without_step_data_is_all_walking():
    row = rw.summarize(session("walking", MILE, 1200), [], [])
    assert (row["run_mi"], row["walk_mi"], row["walk_min"]) == (0, 1.0, 20.0)


def test_a_run_without_step_data_counts_as_running():
    row = rw.summarize(session("running", MILE, 600), [], [])
    assert (row["run_mi"], row["walk_mi"], row["method"]) == (1.0, 0, "assumed")


def test_other_sports_are_left_out(tmp_path):
    folder = tmp_path / "session"
    folder.mkdir()
    for activity, sport in (("1", "cycling"), ("2", "walking")):
        with (folder / f"{activity}.csv").open("w", newline="") as handle:
            data = {**session(sport, MILE, 1200), "activity_id": activity}
            writer = csv.DictWriter(handle, data)
            writer.writeheader()
            writer.writerow(data)
    assert [r["activity_id"] for r in rw.summarize_all(tmp_path)] == ["2"]
