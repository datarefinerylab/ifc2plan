"""
--opening-boxes: doors and windows drawn as a box taken from their opening.

A door's own geometry is the expensive part of a plan (leaf, frame, glazing,
hardware) and its plan footprint is the gap in the wall, which the IfcOpeningElement
it fills already is, as a plain extrusion. So with the flag on, a door that fills
an opening is never converted at all; one that does not is cut and boxed.

Run on a committed open-access model whose doors and windows all fill openings.
"""

from types import SimpleNamespace

import pytest
import ifcopenshell
import ifcopenshell.geom
from shapely.geometry import Polygon

import ifc_processor
from conftest import OPEN_DIR
from geometry_engine import ShapelyTrimeshEngine
from ifc_processor import default_filter, process_storeys

FZK = OPEN_DIR / "AC20-FZK-Haus.ifc"

pytestmark = pytest.mark.open_model


class Collect:
    """A formatter that keeps what it was given instead of writing it."""

    def __init__(self):
        self.rows = []

    def process(self, name, storey_elements, level_polygons):
        self.rows.extend(level_polygons)


def run(monkeypatch, capsys, opening_boxes):
    """process_storeys over the FZK house; returns (rows, ids create_shape saw, log)."""
    converted = []
    real = ifcopenshell.geom.create_shape

    def spy(settings, element, *args, **kwargs):
        converted.append(element.id())
        return real(settings, element, *args, **kwargs)

    monkeypatch.setattr(ifcopenshell.geom, "create_shape", spy)
    collector = Collect()
    context = {
        "ifc_path": FZK, "engine": ShapelyTrimeshEngine(),
        "filter_fn": default_filter(), "formatters": [collector],
        "opening_boxes": opening_boxes,
    }
    process_storeys(context)
    return collector.rows, converted, capsys.readouterr().out


def doors_and_windows():
    model = ifcopenshell.open(str(FZK))
    return {el.id(): el for el in list(model.by_type("IfcDoor")) + list(model.by_type("IfcWindow"))}


def is_four_corner_rectangle(polygon):
    return (len(polygon.exterior.coords) == 5
            and polygon.area == pytest.approx(polygon.minimum_rotated_rectangle.area))


def test_doors_filling_openings_are_boxes_and_never_converted(monkeypatch, capsys):
    rows, converted, log = run(monkeypatch, capsys, opening_boxes=True)
    openers = doors_and_windows()

    assert not set(converted) & set(openers), "a door/window was converted despite its opening"

    boxed = [row for row in rows if row[0] in ("IfcDoor", "IfcWindow")]
    assert boxed, "no door/window rows at all"
    assert all(is_four_corner_rectangle(row[2]) for row in boxed)
    assert "16 door/window(s)" not in log  # reported per storey, so split across storeys
    assert "from their opening" in log and "0 from the element itself" in log

    # The box stands in for the door: its own type and name, every one present.
    names = {el.Name for el in openers.values()}
    assert {row[1] for row in boxed} == names


def test_without_the_flag_doors_are_converted(monkeypatch, capsys):
    rows, converted, log = run(monkeypatch, capsys, opening_boxes=False)

    assert set(converted) & set(doors_and_windows())
    assert "Opening boxes" not in log


def test_without_an_opening_the_element_is_cut_and_boxed(monkeypatch, capsys):
    monkeypatch.setattr(ifc_processor, "filled_opening", lambda element: None)

    rows, converted, log = run(monkeypatch, capsys, opening_boxes=True)
    openers = doors_and_windows()

    assert set(openers) <= set(converted), "the fallback must convert the element itself"
    boxed = [row for row in rows if row[0] in ("IfcDoor", "IfcWindow")]
    assert boxed and all(is_four_corner_rectangle(row[2]) for row in boxed)
    assert "0 from their opening" in log and "from the element itself" in log


# ── the decision itself, with stand-ins ──────────────────────────────────────

L_SHAPE = Polygon([(0, 0), (2, 0), (2, 1), (1, 1), (1, 2), (0, 2)])


class Meshes:
    """A processor whose meshes are just z-extents; the engine returns what it is told."""

    def __init__(self, cuts, reach):
        self.engine = SimpleNamespace(
            intersect_with_plane=lambda mesh, plane_origin, plane_normal: cuts[mesh])
        self.reach = reach

    def process_ifc_element(self, element, model):
        z0, z1 = self.reach[element.tag]
        return SimpleNamespace(bounds=[(0, 0, z0), (1, 1, z1)], tag=element.tag)


def stand_in(tag, opening=None):
    fills = [SimpleNamespace(RelatingOpeningElement=opening)] if opening else []
    return SimpleNamespace(tag=tag, FillsVoids=fills, is_a=lambda *a: "IfcDoor", id=lambda: 1)


def cut_table(**by_tag):
    class ByMesh(dict):
        def __getitem__(self, mesh):
            return by_tag[mesh.tag]
    return ByMesh()


def test_an_opening_that_misses_the_plane_falls_back_to_the_element():
    opening = stand_in("opening")
    door = stand_in("door", opening)
    processor = Meshes(cut_table(door=[L_SHAPE], opening=[L_SHAPE]),
                       reach={"opening": (0, 1), "door": (0, 3)})

    polygons, source = ifc_processor.opening_box_polygons(door, processor, None, height=2.0)

    assert source == "element"
    assert len(polygons) == 1 and is_four_corner_rectangle(polygons[0])
    assert polygons[0].area == pytest.approx(4.0)   # box around the L, not the L


def test_nothing_reaching_the_plane_gives_no_box():
    door = stand_in("door", stand_in("opening"))
    processor = Meshes(cut_table(door=[L_SHAPE], opening=[L_SHAPE]),
                       reach={"opening": (0, 1), "door": (0, 1)})

    assert ifc_processor.opening_box_polygons(door, processor, None, height=2.0) == ([], None)
