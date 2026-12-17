"""
The two drawing styles, and the things a plan has to get right whichever is used.

`architectural` is the way architects draw a plan: poche walls, framed doors,
room names. `presentation` adds a fill per room *function family*. These tests
do not compare PNGs; they pin the decisions that are easy to regress without
anyone noticing - which room types land in which family, that an old style name
is rejected rather than silently drawn, that --width/--height are honoured to the
pixel, that a label never spills out of its room, and that the north arrow
follows the model's TrueNorth instead of always pointing up.
"""

import math

import pytest
from PIL import Image
from shapely.geometry import box

import ifcopenshell

from cli_runner import run_cli
from conftest import SYNTHETIC_MODEL, OPEN_DIR

import formatters
import ifc_processor
from formatters import FloorPlanImageFormatter


def rows_for(*extra):
    """A small plan: a wall ring-less slab of poche, two doors, and the given rooms."""
    rows = [
        ("IfcWall", "wall", box(-0.2, -0.2, 6.2, 0.0), None, ""),
        ("IfcDoor", "door", box(2.0, -0.2, 3.0, 0.0), None, ""),
    ]
    rows.extend(extra)
    return rows


def render(tmp_path, rows, **context):
    context.setdefault("style", "architectural")
    context["output_dir"] = tmp_path
    f = FloorPlanImageFormatter(context)
    f.process("L0", [], rows)
    return f


# ── old styles and flags are gone ────────────────────────────────────────────

@pytest.mark.parametrize("old", ["professional", "minimal", "colorful", "technical"])
def test_old_style_names_are_rejected_by_argparse(old, tmp_path):
    result = run_cli(SYNTHETIC_MODEL, "--style", old, "-f", "image", "-o", tmp_path)
    assert result.returncode == 2
    assert "invalid choice" in result.stderr
    assert "architectural" in result.stderr and "presentation" in result.stderr


def test_colored_spaces_flag_is_removed(tmp_path):
    result = run_cli(SYNTHETIC_MODEL, "--colored-spaces", "-f", "image", "-o", tmp_path)
    assert result.returncode == 2
    assert "unrecognized arguments" in result.stderr


# ── room function families ───────────────────────────────────────────────────

# The orchestrator-validated table, written out again here on purpose: the
# mapping in formatters.py must agree with it, not merely with itself.
EXPECTED_FAMILY = {
    "wet": "bathroom toilet shower wc washroom",
    "day": "livingroom;living room;kitchen;study;study room;dining;shops;stores;office",
    "sleeping": "bedroom",
    "outdoor": "balcony;terrace;patio;outside;inner courtyard;indoor garden",
    "circulation": "corridor;entrance;entrance hall;hall;traffic room;circulation;staircase;"
                   "elevator;elevator hall;gallery;general",
    "service": "storage;bike storage;bikes;scooters;scootmobiles;service room;serviceroom;"
               "server room;serverroom;shaft;elevator shaft;wtw;esco;"
               "central energy recovery airflow;walk-in",
}


def _expected_pairs():
    for family, text in EXPECTED_FAMILY.items():
        sep = ";" if ";" in text else " "
        for room_type in text.split(sep):
            yield room_type, family


@pytest.mark.parametrize("room_type,family", sorted(_expected_pairs()))
def test_listed_room_types_map_to_their_family(room_type, family):
    assert formatters.room_family(room_type) == family
    assert formatters.room_family(room_type.upper()) == family, "case-insensitive"


# Room types the conversion table or the cleaner can produce that deliberately
# have no function family. Anything else must be classified.
DELIBERATELY_UNMAPPED = {
    "not defined", "area", "room", "type",
    "go_logiesfunctie", "go_woonfunctie", "gbo_buitenruimte", "gbo", "vg",
    # Area zones drawn over the real rooms, and car/bike parking.
    "corridors zone", "dwellings zone", "technical zone",
    "parking", "parking garage", "bike parking",
}


def test_every_room_type_the_pipeline_can_produce_is_classified_or_deliberately_not(
        naming_conversion):
    produced = {str(v).strip().lower() for v in naming_conversion.values()
                if isinstance(v, str) and v.strip()}
    produced |= {v.lower() for v in ifc_processor.KEEP_AS_IS}
    accidental = sorted(t for t in produced
                        if formatters.room_family(t) == "unmapped"
                        and t not in DELIBERATELY_UNMAPPED)
    assert accidental == []


def test_unknown_none_and_untranslated_names_are_unmapped():
    for value in (None, "", "remaining_keuken", "something else"):
        assert formatters.room_family(value) == "unmapped"


def test_the_mapping_is_one_table_of_known_families():
    assert set(formatters.ROOM_FAMILY_BY_TYPE.values()) <= set(formatters.FAMILIES)
    assert all(k == k.lower() for k in formatters.ROOM_FAMILY_BY_TYPE)
    assert not hasattr(FloorPlanImageFormatter, "room_type_colors")


def test_presentation_legend_lists_only_the_families_on_the_storey(tmp_path):
    rooms = [
        ("IfcSpace", "a", box(0, 0.5, 3, 4), "bathroom", "badkamer"),
        ("IfcSpace", "b", box(3.2, 0.5, 6, 4), "bedroom", "slaapkamer"),
    ]
    f = render(tmp_path, rows_for(*rooms), style="presentation",
               naming_conversion={"x": "y"})
    assert f.last_render["families"] == ["wet", "sleeping"]


def test_architectural_has_no_legend_families(tmp_path):
    rooms = [("IfcSpace", "a", box(0, 0.5, 3, 4), "bathroom", "badkamer")]
    f = render(tmp_path, rows_for(*rooms))
    assert f.last_render["families"] == []


# ── labels ───────────────────────────────────────────────────────────────────

def test_a_label_that_does_not_fit_its_room_is_skipped(tmp_path):
    big = ("IfcSpace", "big", box(0, 0.5, 6, 5), "bedroom", "slaapkamer")
    tiny = ("IfcSpace", "tiny", box(7, 0.5, 7.2, 0.7), "bathroom", "badkamer")
    f = render(tmp_path, rows_for(big, tiny))

    labelled = [text for text, _ in f.last_render["labelled"]]
    assert labelled == ["Bedroom"]
    assert f.last_render["skipped"] == ["Bathroom"]


def test_every_drawn_label_lies_inside_its_room_and_none_overlap(tmp_path):
    rooms = [
        ("IfcSpace", "a", box(0, 0.5, 6, 5), "bedroom", "slaapkamer"),
        ("IfcSpace", "b", box(6.5, 0.5, 9, 3), "bathroom", "badkamer"),
        ("IfcSpace", "c", box(9.5, 0.5, 9.9, 0.9), "storage", "berging"),  # too small
        # Same outline as "a" shifted a little: its label would sit on a's.
        ("IfcSpace", "d", box(0.1, 0.6, 6.1, 5.1), "corridor", "gang"),
    ]
    f = render(tmp_path, rows_for(*rooms))
    drawn = f.last_render["labelled"]
    assert drawn, "nothing was labelled; the test would pass vacuously"

    polys = {"Bedroom": rooms[0][2], "Bathroom": rooms[1][2]}
    for text, label_box in drawn:
        assert polys[text].contains(label_box), f"{text} spills out of its room"
    boxes = [b for _, b in drawn]
    for i, one in enumerate(boxes):
        for other in boxes[i + 1:]:
            assert not one.intersects(other)
    assert "Storage" in f.last_render["skipped"]
    assert "Corridor" in f.last_render["skipped"]


def test_an_area_zone_never_takes_the_label_of_the_room_under_it(tmp_path):
    """Reported model: living rooms came out labelled "VG", their area zone (#62)."""
    zone = ("IfcSpace", "z", box(0, 0.5, 9, 5), "VG", "VG 101")
    living = ("IfcSpace", "a", box(0, 0.5, 6, 5), "livingroom", "woonkamer")
    bath = ("IfcSpace", "b", box(6.2, 0.5, 9, 5), "bathroom", "badkamer")
    f = render(tmp_path, rows_for(zone, living, bath))
    assert sorted(t for t, _ in f.last_render["labelled"]) == ["Bathroom", "Livingroom"]


def test_an_unclassified_space_with_no_room_under_it_keeps_its_label(tmp_path):
    lone = ("IfcSpace", "z", box(0, 0.5, 6, 5), "VG", "VG 101")
    f = render(tmp_path, rows_for(lone))
    assert [t for t, _ in f.last_render["labelled"]] == ["VG"]


def test_untranslated_room_is_labelled_with_its_original_name(tmp_path):
    room = ("IfcSpace", "a", box(0, 0.5, 6, 5), "remaining_keuken", "keuken")
    f = render(tmp_path, rows_for(room))
    assert [t for t, _ in f.last_render["labelled"]] == ["Keuken"]


# ── image size ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("style", ["architectural", "presentation"])
@pytest.mark.parametrize("width,height", [(1600, 1000), (1001, 777), (640, 480), (3000, 500)])
def test_png_is_exactly_the_requested_size(tmp_path, style, width, height):
    room = ("IfcSpace", "a", box(0, 0.5, 6, 5), "bedroom", "slaapkamer")
    render(tmp_path, rows_for(room), style=style, width=width, height=height,
           naming_conversion={"x": "y"})
    (png,) = tmp_path.glob("*.png")
    with Image.open(png) as image:
        assert image.size == (width, height)


def test_without_width_and_height_the_long_side_is_4000(tmp_path):
    room = ("IfcSpace", "a", box(0, 0.5, 6, 5), "bedroom", "slaapkamer")
    render(tmp_path, rows_for(room))
    (png,) = tmp_path.glob("*.png")
    with Image.open(png) as image:
        assert max(image.size) == 4000
        assert min(image.size) < 4000


def test_cli_width_and_height_set_the_png_size(tmp_path):
    result = run_cli(SYNTHETIC_MODEL, "-s", "0", "-f", "image", "--width", "1600",
                     "--height", "1000", "-o", tmp_path)
    assert result.returncode == 0, result.stderr + result.stdout
    (png,) = tmp_path.rglob("*.png")
    with Image.open(png) as image:
        assert image.size == (1600, 1000)


def test_both_writes_one_file_per_style(tmp_path):
    room = ("IfcSpace", "a", box(0, 0.5, 6, 5), "bedroom", "slaapkamer")
    render(tmp_path, rows_for(room), both=True, naming_conversion={"x": "y"},
           width=400, height=300)
    names = sorted(p.name for p in tmp_path.glob("*.png"))
    assert names == ["L0_floor_plan_architectural.png", "L0_floor_plan_presentation.png"]


def test_single_style_keeps_the_plain_file_name(tmp_path):
    room = ("IfcSpace", "a", box(0, 0.5, 6, 5), "bedroom", "slaapkamer")
    render(tmp_path, rows_for(room), width=400, height=300)
    assert [p.name for p in tmp_path.glob("*.png")] == ["L0_floor_plan.png"]


def test_presentation_without_naming_conversion_warns_once(tmp_path, capsys):
    FloorPlanImageFormatter({"style": "presentation", "output_dir": tmp_path})
    out = capsys.readouterr().out
    assert out.count("--naming-conversion") == 1
    FloorPlanImageFormatter({"style": "architectural", "output_dir": tmp_path})
    assert capsys.readouterr().out == ""


# ── true north ───────────────────────────────────────────────────────────────

def _model_with_true_north(ratios):
    model = ifcopenshell.file(schema="IFC4")
    origin = model.createIfcAxis2Placement3D(model.createIfcCartesianPoint((0.0, 0.0, 0.0)))
    north = model.createIfcDirection(ratios) if ratios else None
    model.createIfcGeometricRepresentationContext(None, "Model", 3, 1e-5, origin, north)
    return model


def test_absent_true_north_means_plus_y():
    assert ifc_processor.read_true_north(_model_with_true_north(None)) is None


def test_true_north_is_read_from_the_model_context_and_normalised():
    x, y = ifc_processor.read_true_north(_model_with_true_north((3.0, 4.0)))
    assert (x, y) == pytest.approx((0.6, 0.8))


def test_a_sub_context_does_not_override_the_model_context():
    model = _model_with_true_north((1.0, 0.0))
    parent = model.by_type("IfcGeometricRepresentationContext")[0]
    model.createIfcGeometricRepresentationSubContext(
        "Body", "Model", None, None, None, None, parent, None, "MODEL_VIEW", None)
    assert ifc_processor.read_true_north(model) == pytest.approx((1.0, 0.0))


@pytest.mark.parametrize("true_north,angle", [
    (None, 0.0),
    ((0.0, 1.0), 0.0),
    ((1.0, 0.0), 90.0),     # north points right on the page: arrow turns clockwise
    ((0.0, -1.0), 180.0),
    ((-1.0, 0.0), -90.0),
])
def test_north_arrow_angle_is_clockwise_from_up(true_north, angle):
    assert formatters.north_angle_degrees(true_north) == pytest.approx(angle)


def test_the_renderer_rotates_the_arrow_to_true_north(tmp_path):
    room = ("IfcSpace", "a", box(0, 0.5, 6, 5), "bedroom", "slaapkamer")
    f = render(tmp_path, rows_for(room), true_north=(1.0, 0.0), width=500, height=400)
    assert f.last_render["north_angle"] == pytest.approx(90.0)
    f = render(tmp_path, rows_for(room), width=500, height=400)
    assert f.last_render["north_angle"] == pytest.approx(0.0)


@pytest.mark.open_model
def test_a_committed_model_with_a_rotated_true_north_is_read_and_reported(capsys):
    path = OPEN_DIR / "AC20-FZK-Haus.ifc"
    if not path.exists():
        pytest.skip("open-access models not fetched")
    model = ifcopenshell.open(str(path))
    context = {}
    ifc_processor.report_true_north(model, context)
    x, y = context["true_north"]
    assert (x, y) == pytest.approx((0.766044, 0.642788), abs=1e-5)
    assert formatters.north_angle_degrees(context["true_north"]) == pytest.approx(50.0, abs=0.01)
    assert capsys.readouterr().out.count("not north") == 1


def test_default_north_is_not_reported(capsys):
    context = {}
    ifc_processor.report_true_north(_model_with_true_north((0.0, 1.0)), context)
    assert "not north" not in capsys.readouterr().out
