"""
The CSV must contain what the pipeline validated (#43).

`space_outline_polygon` validates and repairs a polygon before returning it, so
nothing invalid is supposed to reach a formatter. But `FloorWKTFormatter` wrote
its rows with a bare `to_wkt()`, which rounds to 6 decimal places *after* that
check — a different, lower-precision geometry than the one that was validated.

A polygon whose features are finer than the rounding grid can therefore go in
valid and come out self-intersecting, while the run log still reports
"Valid geometries: 100%". Found on real client data: 1 row in ~214,000.

These tests drive the real formatter rather than `to_wkt` directly, because the
defect was never in `to_wkt` — it was in validating one geometry and persisting
another.
"""

import pandas as pd
import pytest
from shapely import from_wkt
from shapely.geometry import Polygon

from formatters import FloorWKTFormatter


# 4e-7 m is a fraction of a micron: well above zero, so the polygon below is
# genuinely valid, but finer than the 1e-6 grid `to_wkt` rounds onto. Rounding
# collapses the slot and folds the ring back through itself.
SUB_GRID_SLOT = 4e-7


def sub_grid_slot_polygon():
    """
    A 10x10 room with a slot in its top edge narrower than the WKT grid.

    Stands in for the kind of near-degenerate geometry a modelling kernel
    leaves behind; the real one was an IfcSpace in a client model.
    """
    return Polygon([
        (0.0, 0.0),
        (10.0, 0.0),
        (10.0, 10.0),
        (5.0 + SUB_GRID_SLOT, 10.0),
        (5.0 + SUB_GRID_SLOT, 5.0),   # down one side of the slot
        (5.0, 5.0),
        (5.0, 10.0),                  # and back up the other
        (0.0, 10.0),
    ])


@pytest.fixture
def wkt_formatter(tmp_path):
    return FloorWKTFormatter({"output_dir": tmp_path}), tmp_path


def written_geometries(output_dir):
    """Every geometry in the single CSV the formatter wrote, parsed back."""
    csvs = list(output_dir.glob("*.csv"))
    assert len(csvs) == 1, f"expected one CSV, got {[p.name for p in csvs]}"
    return [from_wkt(w) for w in pd.read_csv(csvs[0])["geometry"]]


def test_the_polygon_this_is_about_is_valid_going_in():
    """Guards the premise: without this, the test below proves nothing."""
    poly = sub_grid_slot_polygon()
    assert poly.is_valid
    assert not poly.is_empty


def test_written_geometry_is_valid_when_source_polygon_was(wkt_formatter):
    """The defect in #43, at the call site that had it."""
    formatter, out = wkt_formatter
    formatter.process("storey", [], [("IfcSpace", "3.01", sub_grid_slot_polygon(), "bedroom")])

    written = written_geometries(out)
    assert len(written) == 1
    assert written[0].is_valid, (
        "formatter wrote an invalid polygon from a valid one - rounding was "
        "applied after validation"
    )


def test_written_geometry_keeps_its_area(wkt_formatter):
    """
    Repairing must not quietly replace the room with something else.

    A fix that snapped to a coarse grid, or that dropped the row, would satisfy
    the validity test alone.
    """
    formatter, out = wkt_formatter
    source = sub_grid_slot_polygon()
    formatter.process("storey", [], [("IfcSpace", "3.01", source, "bedroom")])

    written = written_geometries(out)[0]
    assert written.area == pytest.approx(source.area, rel=1e-6)


def test_ordinary_polygons_are_written_byte_for_byte_unchanged(wkt_formatter):
    """
    The overwhelmingly common case must not move - textually, not just
    geometrically.

    Building coordinates land nowhere near the precision grid, so a fix for the
    rare case has no business perturbing them. Comparing parsed geometries is
    too weak to notice: passing every row through GEOS's precision reducer
    renumbers the ring, which is geometrically identical and a diff on every
    line of every CSV. That is what this asserts against, and an earlier version
    of the fix did exactly it.
    """
    formatter, out = wkt_formatter
    room = Polygon([(0, 0), (4.25, 0), (4.25, 3.5), (0, 3.5)])
    formatter.process("storey", [], [("IfcWall", "IfcWall_1001928", room, "")])

    csv = next(out.glob("*.csv"))
    written = pd.read_csv(csv)["geometry"][0]
    assert written == "POLYGON ((0 0, 4.25 0, 4.25 3.5, 0 3.5, 0 0))"


def test_repair_is_confined_to_the_rows_that_need_it(wkt_formatter):
    """
    A pathological row in the same file must not disturb its neighbours.

    Rows are written together, so a fix applied per-file rather than per-row
    would repair the broken one and renumber every sound one alongside it.
    """
    formatter, out = wkt_formatter
    sound = Polygon([(0, 0), (4.25, 0), (4.25, 3.5), (0, 3.5)])
    formatter.process("storey", [], [
        ("IfcWall", "IfcWall_1001928", sound, ""),
        ("IfcSpace", "3.01", sub_grid_slot_polygon(), "bedroom"),
    ])

    rows = pd.read_csv(next(out.glob("*.csv")))["geometry"]
    assert rows[0] == "POLYGON ((0 0, 4.25 0, 4.25 3.5, 0 3.5, 0 0))"
    assert from_wkt(rows[1]).is_valid
