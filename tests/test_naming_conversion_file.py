"""
--naming-conversion: a table that cannot be read stops the run (#60).

Reported by a user whose command said `naming-conversion.csv` for a file called
`naming_conversion.csv`. That was one warning line, after which every room came out
as `remaining_...` with an empty legend, and it looked like a bug in the drawing.
"""

import pandas as pd
import pytest

from cli_runner import run_cli
from conftest import EXAMPLE_MODEL, REPO_ROOT

TABLE = REPO_ROOT / "naming_conversion.csv"


def run(table, out, *extra):
    return run_cli(EXAMPLE_MODEL, "--storey", "1", "--space-only", "-f", "wkt",
                   "--naming-conversion", table, "-o", out, *extra)


def test_a_mistyped_file_name_stops_the_run_and_names_the_real_file(tmp_path):
    result = run(REPO_ROOT / "naming-conversion.csv", tmp_path / "out")
    assert result.returncode == 2
    assert "naming-conversion.csv" in result.stdout
    assert "Did you mean" in result.stdout and "naming_conversion.csv" in result.stdout
    assert not list(tmp_path.rglob("*.csv")), "output was written without the translations"


@pytest.mark.parametrize("content", ["", "original;english\nbadkamer;bathroom\n"],
                         ids=["empty", "semicolons"])
def test_an_unusable_table_stops_the_run(content, tmp_path):
    table = tmp_path / "table.csv"
    table.write_text(content, encoding="utf-8")
    result = run(table, tmp_path / "out")
    assert result.returncode == 2
    assert "table.csv" in result.stdout


@pytest.mark.parametrize("mode", [["--space-only"], []], ids=["space-only", "full"])
def test_the_log_counts_translated_rooms_and_names_the_gaps(mode, tmp_path):
    """The count has to agree with the CSV, not merely be printed."""
    table = tmp_path / "table.csv"
    table.write_text("original,english\nslaapkamer,bedroom\n", encoding="utf-8")
    result = run_cli(EXAMPLE_MODEL, "--storey", "1", "-f", "wkt", *mode,
                     "--naming-conversion", table, "-o", tmp_path / "out")
    assert result.returncode == 0, result.stderr

    (path,) = (tmp_path / "out").glob("*/*.csv")
    rows = pd.read_csv(path, keep_default_na=False)
    rooms = rows[rows["type"] == "IfcSpace"]["room_type"]
    missing = rooms.str.startswith("remaining_").sum()
    assert 0 < missing < len(rooms)
    assert f"Room names: {len(rooms) - missing} of {len(rooms)} recognised" in result.stdout
    assert "woonkamer" in result.stdout


@pytest.mark.parametrize("name,english", [
    ("Hydrofoor", "service room"), ("netbeheerdersruimte", "service room"),
    ("Stallingsgarage", "parking garage"), ("bike", "bike parking"), ("parking", "parking"),
    ("Corridors", "corridors zone"), ("Woningen", "dwellings zone"),
    ("Technical", "technical zone"),
])
def test_names_from_the_reported_model_are_in_the_table(name, english, naming_conversion):
    assert naming_conversion.get(name) == english
