"""Tests for the FIT conversion scripts in examples/. All values here are made up."""

from __future__ import annotations

import csv
import sys
from pathlib import Path

import pytest

pytest.importorskip("garmin_fit_sdk")
sys.path.insert(0, str(Path(__file__).parents[1] / "examples"))

import combine_fit_csv  # noqa: E402
import convert_fit_files  # noqa: E402


def row(folder: str, message: dict, documented: bool = False, include_unknown: bool = False):
    return convert_fit_files.message_to_row(folder, message, documented, include_unknown)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def read(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def test_undocumented_fields_are_named_and_scaled():
    result = row("activity_metrics", {253: 0, 4: 25, 7: 65536 * 10, 11: 1, 41: 3})
    assert result == {
        "timestamp": "1989-12-31T00:00:00+00:00",
        "aerobic_training_effect": 2.5,
        "vo2_max": 35.0,
        "sport": "running",
        "primary_benefit": "tempo",
    }


def test_unmatched_fields_go_last_with_their_number():
    assert list(row("activity_metrics", {2: 5, 9: 60})) == ["recovery_time", "field_2"]


def test_unknown_codes_stay_numeric():
    assert row("activity_metrics", {41: 99}) == {"primary_benefit": 99}
    assert row("epo_status", {0: 7}) == {"status": 7}


def test_unofficial_fields_in_documented_messages_are_kept():
    message = {"capacity": 90, 0: 4100, 3: 21, 4: 1}
    assert row("battery", message, documented=True) == {
        "capacity": 90,
        "battery_voltage": 4.1,
        "temperature": 21,
    }


def test_missing_values_stay_blank():
    assert row("user_metrics", {0: None, 16: None}) == {"vo2_max": None, "start_of_activity": None}


def test_local_timestamp_is_readable():
    assert row("activity", {"local_timestamp": 86400}, documented=True) == {
        "local_timestamp": "1990-01-01T00:00:00"
    }


def test_ant_id_is_split_like_the_viewer():
    assert row("sensor_settings", {0: 0xA5781234})["ant_id"] == (
        '{"ant_extended_device_number_upper_nibble":"A",'
        '"ant_transmission_type_lower_nibble":"5",'
        '"ant_device_type":"78","ant_device_number":"1234"}'
    )


def test_combine_merges_different_columns(tmp_path):
    write(tmp_path / "in/lap/200.csv", "activity_id,b,a,field_9\n200,2,1,x\n")
    write(tmp_path / "in/lap/100.csv", 'activity_id,a\n100,"x,\ny"\n')
    assert combine_fit_csv.combine_all(tmp_path / "in", tmp_path / "out") == {"lap": (2, 2)}
    assert read(tmp_path / "out/lap.csv") == [
        {"activity_id": "100", "a": "x,\ny", "b": ""},
        {"activity_id": "200", "a": "1", "b": "2"},
    ]


def test_combine_can_keep_unnamed_columns_and_is_repeatable(tmp_path):
    write(tmp_path / "in/lap/100.csv", "activity_id,field_9,a\n100,x,1\n")
    for _ in range(2):
        combine_fit_csv.combine_all(tmp_path / "in", tmp_path / "out", keep_unnamed=True)
    assert (tmp_path / "out/lap.csv").read_text().splitlines() == ["activity_id,a,field_9", "100,1,x"]
    assert [p.name for p in (tmp_path / "out").iterdir()] == ["lap.csv"]
