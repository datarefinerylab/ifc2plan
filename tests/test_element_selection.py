"""
--filter, --exclude-types and --exclude-names.

--filter was parsed, stored in the context and then never read, so a tester who
used it saw nothing change and concluded it "did not seem to work". The exclusion
options exist so that BIM coordination volumes (clash volumes, door-swing objects,
all IfcBuildingElementProxy, distinguishable only by name) can be left out.

The shared failure mode is silence: a filter that matches nothing looks identical
to one that worked. So the tests pin the element set that comes out, the report
that says what was removed, and the errors/warnings for terms that did nothing.

Data: the committed PCERT IFC4 model - one storey holding 2 IfcBuildingElementProxy
(Group#18, Group#19), 2 IfcSpace, 4 IfcWall, a slab, furniture and a chimney - small
enough to run in well under a second per call. Its proxies carry no geometry, so the
runs below use a permissive base filter (any IfcProduct) to keep them in play: what
is being tested is the selection, not which elements happen to section.
"""

from collections import Counter

import pytest

from cli_runner import run_cli

import ifc_processor
from geometry_engine import ShapelyTrimeshEngine
from ifc_processor import process_storeys, process_storeys_space_only

from conftest import OPEN_DIR

MODEL = OPEN_DIR / "PCERT-Building-Architecture-IFC4.ifc"

pytestmark = pytest.mark.open_model


class CaptureFormatter:
    """Collects what would have been written, without writing anything."""

    def __init__(self):
        self.rows = []
        self.elements = []

    def process(self, name, elements, polygons):
        self.elements.extend(elements)
        self.rows.extend((kind, label) for kind, label, *_ in polygons)


def run(**overrides):
    """Run process_storeys over the model and return what the formatter received."""
    formatter = CaptureFormatter()
    context = {
        "ifc_path": MODEL,
        "engine": ShapelyTrimeshEngine(),
        "filter_fn": lambda el: el.is_a("IfcProduct"),
        "formatters": [formatter],
        "storey_selection": None,
        "section_offset": 1.5,
    }
    context.update(overrides)
    process_storeys(context)
    return formatter


def types_out(formatter):
    """Element classes that reached the formatter (the storey's element set)."""
    return Counter(el.is_a() for el in formatter.elements)


def rows_out(formatter):
    """Classes of the polygons that were actually produced."""
    return Counter(kind for kind, _ in formatter.rows)


def test_baseline_has_spaces_proxies_and_walls():
    """If this changes, the tests below are no longer testing what they say."""
    kinds = types_out(run())
    assert kinds["IfcSpace"] == 2
    assert kinds["IfcWall"] == 4
    assert kinds["IfcBuildingElementProxy"] == 2
    assert rows_out(run())["IfcSpace"] == 2


def test_filter_restricts_meshed_elements_and_spaces():
    """--filter must narrow both the sectioned elements and the room outlines."""
    walls = run(filter="IfcWall")
    assert set(types_out(walls)) == {"IfcWall"}, (
        f"--filter IfcWall left other types in: {dict(types_out(walls))}")
    assert types_out(walls)["IfcWall"] == 4
    assert rows_out(walls)["IfcSpace"] == 0


def test_filter_can_keep_spaces_and_drop_everything_else():
    spaces = run(filter="IfcSpace")
    assert set(types_out(spaces)) == {"IfcSpace"}
    assert rows_out(spaces) == {"IfcSpace": 2}


def test_filter_negation_matches_the_documented_example():
    kinds = types_out(run(filter="IfcProduct, ! IfcBuildingElementProxy"))
    assert kinds["IfcBuildingElementProxy"] == 0
    assert kinds["IfcSpace"] == 2
    assert kinds["IfcWall"] == 4


def test_exclude_types_removes_the_type(capsys):
    formatter = run(exclude_types=["IfcBuildingElementProxy"])
    kinds = types_out(formatter)
    assert kinds["IfcBuildingElementProxy"] == 0
    assert kinds["IfcWall"] == 4
    assert kinds["IfcSpace"] == 2
    assert "excluded 2 element(s)" in capsys.readouterr().out


def test_exclude_types_includes_subtypes():
    """IfcBuildingElement is abstract: walls, slabs, chimney and proxies are all it."""
    kinds = types_out(run(exclude_types=["IfcBuildingElement"]))
    for gone in ("IfcWall", "IfcSlab", "IfcChimney", "IfcBuildingElementProxy"):
        assert kinds[gone] == 0, f"{gone} survived excluding its supertype"
    # Not a subtype of IfcBuildingElement, so it must stay.
    assert kinds["IfcSpace"] == 2


def test_exclude_types_is_case_insensitive_about_the_class_name():
    kinds = types_out(run(exclude_types=["ifcbuildingelementproxy"]))
    assert kinds["IfcBuildingElementProxy"] == 0


def test_exclude_names_is_a_case_insensitive_substring():
    # 'floor' is the slab's name; 'FLOOR' must still find it, as a substring.
    before = types_out(run())
    after = types_out(run(exclude_names=["FLOOR"]))
    assert before["IfcSlab"] == 1
    assert after["IfcSlab"] == 0
    assert after["IfcWall"] == 4


def test_exclude_names_applies_to_spaces():
    formatter = run(exclude_names=["Living Room"])
    assert types_out(formatter)["IfcSpace"] == 1
    assert rows_out(formatter)["IfcSpace"] == 1


def test_exclusion_report_names_each_term(capsys):
    run(exclude_names=["room"], exclude_types=["IfcBuildingElementProxy"])
    out = capsys.readouterr().out
    assert "excluded 3 element(s):" in out
    assert "1 name~'room'" in out
    assert "2 IfcBuildingElementProxy" in out


def test_exclusions_apply_in_space_only_mode(capsys):
    formatter = CaptureFormatter()
    context = {
        "ifc_path": MODEL,
        "engine": ShapelyTrimeshEngine(),
        "filter_fn": ifc_processor.space_filter(),
        "formatters": [formatter],
        "storey_selection": None,
        "exclude_names": ["living"],
    }
    process_storeys_space_only(context)
    assert rows_out(formatter)["IfcSpace"] == 1


def test_term_matching_nothing_warns(capsys):
    run(exclude_names=["zzz-not-in-this-model"], exclude_types=["IfcDuctSegment"])
    out = capsys.readouterr().out
    assert "matches no element" in out
    assert "zzz-not-in-this-model" in out
    assert "IfcDuctSegment" in out


def test_term_that_matches_does_not_warn(capsys):
    run(exclude_names=["room"])
    assert "matches no element" not in capsys.readouterr().out


# ── errors that must stop the run ────────────────────────────────────────────

_cli = run_cli


def test_unknown_type_is_an_error(tmp_path):
    result = _cli(str(MODEL), "--exclude-types", "IfcNotAThing", "-o", str(tmp_path))
    assert result.returncode != 0
    assert "IfcNotAThing" in result.stdout
    assert "Traceback" not in result.stdout + result.stderr


def test_zero_match_filter_is_an_error(tmp_path):
    result = _cli(str(MODEL), "--filter", "IfcDuctSegment", "-o", str(tmp_path))
    assert result.returncode != 0
    assert "IfcDuctSegment" in result.stdout
    assert "Traceback" not in result.stdout + result.stderr


def test_invalid_filter_expression_is_an_error(tmp_path):
    result = _cli(str(MODEL), "--filter", "IfcWall, !!! (", "-o", str(tmp_path))
    assert result.returncode != 0
    assert "IfcWall, !!! (" in result.stdout
    assert "Traceback" not in result.stdout + result.stderr


def test_tolerance_option_is_gone(tmp_path):
    result = _cli(str(MODEL), "--tolerance", "0.1", "-o", str(tmp_path))
    assert result.returncode != 0
    assert "unrecognized arguments" in result.stderr
