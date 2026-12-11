"""
Mesh geometry reaches the pipeline in metres, whatever the kernel did (#48).

`create_shape` normally converts vertices to metres, and everything downstream -
section heights, WKT coordinates, the scale bar - assumes it always has. It does
not. On `wall-with-opening-and-window.ifc` (buildingSMART, IFC4, declared in
millimetres) it hands back raw file units, and a 3 m wall is written to the CSV
as a 3000 m one under a run log reporting "Valid geometries: 100%".

The trigger is a second `IfcContext`: that file carries an `IfcProjectLibrary`
alongside its `IfcProject`, and the kernel then resolves no length unit at all.
Removing the library makes the same file convert correctly; giving the library
the project's own units does not, so it is the presence of the second context
that matters, not its contents.

These tests are written against the *outcome* rather than against that kernel
behaviour on purpose. CI runs two different ifcopenshell versions (3.9 pins
0.8.4.post1, 3.13 takes the newest), and a future release may well fix this. The
pipeline measures what the kernel actually did instead of assuming either way,
so a fixed kernel makes the correction a no-op rather than a double-scaling -
and these tests keep passing in both worlds, which is the point.
"""

import ifcopenshell
import ifcopenshell.util.unit
import pytest

from geometry_engine import IFCGeometryProcessor, mesh_unit_correction
from ifc_processor import space_geometry_settings, space_outline_polygon

from conftest import OPEN_DIR

WALL_FIXTURE = OPEN_DIR / "wall-with-opening-and-window.ifc"

# The wall as modelled: IfcExtrudedAreaSolid, depth 2000, under a declared
# IfcSIUnit(MILLI, METRE) -- 3.0 x 0.3 x 2.0 m, read straight off the STEP data.
WALL_SIZE_METRES = (3.0, 0.3, 2.0)


@pytest.fixture(scope="module")
def wall_model():
    if not WALL_FIXTURE.exists():
        pytest.fail(
            f"{WALL_FIXTURE.name} is committed; restore it with "
            "`python examples/fetch_open_models.py`"
        )
    return ifcopenshell.open(str(WALL_FIXTURE))


def mesh_size(model, element):
    """Bounding-box size of an element as the pipeline actually builds it."""
    mesh = IFCGeometryProcessor().process_ifc_element(element, model)
    assert mesh is not None, f"{element.is_a()} #{element.id()} failed to convert"
    lo, hi = mesh.bounds
    return tuple(hi - lo)


def test_the_fixture_is_the_one_this_is_about(wall_model):
    """Guards the premise: two contexts, millimetres, IFC4."""
    assert wall_model.schema == "IFC4"
    assert ifcopenshell.util.unit.calculate_unit_scale(wall_model) == pytest.approx(0.001)
    assert len(wall_model.by_type("IfcContext")) == 2
    assert wall_model.by_type("IfcProjectLibrary")


def test_wall_mesh_is_in_metres(wall_model):
    """The defect in #48: this wall used to come back a thousand times too big."""
    wall = wall_model.by_type("IfcWall")[0]
    assert mesh_size(wall_model, wall) == pytest.approx(WALL_SIZE_METRES, abs=0.01)


def test_example_model_is_not_scaled_twice(example_ifc):
    """
    The control, and the risk the fix carries.

    Schependomlaan declares millimetres too, but its geometry *is* converted, so
    a correction applied unconditionally would shrink this wall to 0.7 mm.
    """
    wall = example_ifc.by_type("IfcWall")[0]
    size = mesh_size(example_ifc, wall)
    assert size == pytest.approx((0.6902, 0.1, 0.51), abs=0.01)


def test_correction_is_measured_not_assumed(wall_model, example_ifc):
    """
    Whatever the kernel does, the correction lands the geometry in metres.

    Stated as a round-trip rather than an expected constant, so this still holds
    on an ifcopenshell that converts this file correctly.
    """
    for model in (wall_model, example_ifc):
        correction = mesh_unit_correction(model)
        assert correction > 0
        # Either the kernel converted (correction 1.0) or it did not, in which
        # case the correction is exactly the model's declared scale.
        scale = ifcopenshell.util.unit.calculate_unit_scale(model)
        assert correction == pytest.approx(1.0) or correction == pytest.approx(scale)


# ── the space path, which never goes near a mesh ──────────────────────────────
#
# Spaces bypass sectioning entirely (#4): a FootPrint curve already is the plan
# outline. It comes from the same create_shape call, so it has the same exposure,
# and an area is the unit error squared - an 18 m2 room reads as 18,495,000 m2.
#
# No committed model triggers this on its own, so the fixture is built at
# runtime: adding a bare IfcProjectLibrary to a model that converts correctly is
# enough to stop it converting, which is also the cleanest statement of what the
# trigger actually is.

PCERT = OPEN_DIR / "PCERT-Building-Architecture-IFC4.ifc"


def test_a_second_context_is_what_breaks_unit_conversion():
    """
    The mechanism, stated as a difference rather than asserted from the outside.

    If a future ifcopenshell resolves units regardless of the extra context, the
    two areas simply agree and this passes - it says "one context or two, the
    outline is the same size", which is the property that matters either way.
    """
    settings = space_geometry_settings()

    # Held in a name: an entity does not keep its file alive on ifcopenshell 0.9,
    # so a temporary model is freed under create_shape and the interpreter dies.
    plain = ifcopenshell.open(str(PCERT))
    baseline, _ = space_outline_polygon(plain.by_type("IfcSpace")[0], settings)

    with_library = ifcopenshell.open(str(PCERT))
    with_library.create_entity("IfcProjectLibrary", GlobalId=ifcopenshell.guid.new())
    space = with_library.by_type("IfcSpace")[0]

    polygon, reason = space_outline_polygon(
        space, settings, unit_correction=mesh_unit_correction(with_library))
    assert polygon is not None, reason
    assert polygon.area == pytest.approx(baseline.area, rel=1e-6)


def test_space_outline_is_not_scaled_twice(example_ifc):
    """The control for the space path: a correct file must not move."""
    settings = space_geometry_settings()
    space = example_ifc.by_type("IfcSpace")[0]

    uncorrected, _ = space_outline_polygon(space, settings)
    corrected, _ = space_outline_polygon(
        space, settings, unit_correction=mesh_unit_correction(example_ifc))
    assert corrected.area == pytest.approx(uncorrected.area, rel=1e-9)


def test_models_declaring_metres_need_no_correction():
    """
    Where the declared scale is 1.0 there is nothing to tell apart, so the probe
    must short-circuit rather than sample geometry it cannot learn from.
    """
    metre_models = [
        p for p in OPEN_DIR.glob("*.ifc")
        if ifcopenshell.util.unit.calculate_unit_scale(ifcopenshell.open(str(p)))
        == pytest.approx(1.0)
    ]
    assert metre_models, "no committed model declares metres; see test_open_models.py"
    for path in metre_models:
        assert mesh_unit_correction(ifcopenshell.open(str(path))) == pytest.approx(1.0)
