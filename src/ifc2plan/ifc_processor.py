import math
import os
import re
import sys
import time

import ifcopenshell
import ifcopenshell.geom
import ifcopenshell.util.element
import ifcopenshell.util.shape
import ifcopenshell.util.unit
import ifcopenshell.ifcopenshell_wrapper
import numpy as np
import networkx as nx
from ifcopenshell.util.element import get_decomposition
from shapely.geometry import Polygon, LineString
from shapely.ops import polygonize, split, unary_union
import shapely.affinity
import shapely.geometry.polygon
from tqdm import tqdm
from multiprocessing import Pool, cpu_count

from geometry_engine import IFCGeometryProcessor, SLOW_ELEMENT_SECONDS, mesh_unit_correction
from collections import Counter


# ── Room Type Cleaning Rules ─────────────────────────────────────────────────

KEEP_AS_IS = {
    "storage", "bathroom", "shaft", "corridor", "bedroom",
    "livingroom", "balcony", "area",
    "GO_Logiesfunctie", "esco", "VG", "staircase",
    "elevator shaft", "cera",
    "GO_Woonfunctie", "elevator",
    "GBO_buitenruimte", "GBO",
}

# Build a lowercase lookup for keep-as-is matching (preserves original casing)
KEEP_LOWER = {v.lower(): v for v in KEEP_AS_IS}


def clean_room_type(room_type: str, translated: bool = False) -> str:
    """
    Clean and normalize room type names according to standardized rules.

    Rules applied, in order:
      1. Empty / blank values          → unchanged (left empty)
      2. Values in the KEEP_AS_IS set  → unchanged (canonical casing)
      3. Values the naming conversion produced (`translated=True`)
                                       → unchanged
      4. Anything else non-empty       → prefix "remaining_"

    `remaining_` means "this room name has no entry in the naming conversion, so
    somebody needs to add one". Rule 3 is what makes that true. Without it the
    prefix landed on values the conversion had just successfully produced -
    `naming_conversion.csv` maps `Entree,entrance`, and `entrance` came out as
    `remaining_entrance` because KEEP_AS_IS happens not to list it. 18 of the 29
    target values in that table are missing from KEEP_AS_IS, so the prefix was
    pointing at the wrong rooms and "does this model translate cleanly?" could
    not be answered from the output (#10).

    Trusting the caller's `translated` flag rather than testing membership of the
    table's target column also handles the case where a target value collides
    with a genuinely untranslated name: what matters is whether *this* lookup
    hit, not whether the string appears somewhere in the table.

    KEEP_AS_IS is still consulted first, because it carries canonical casing.

    Args:
        room_type: Raw room type string
        translated: True if this value came out of the naming conversion

    Returns:
        str: Cleaned room type value
    """
    raw = room_type  # keep original for whitespace logic
    stripped = raw.strip()

    # Empty → leave alone
    if not stripped:
        return raw  # preserve whatever was there (blank stays blank)

    lower = stripped.lower()

    # Rule: keep-as-is set (case-sensitive exact match first, then case-insensitive)
    if stripped in KEEP_AS_IS:
        return stripped
    if lower in KEEP_LOWER:
        return KEEP_LOWER[lower]   # return canonical casing from the set

    # Rule: a value the conversion produced is by definition a known room type
    if translated:
        return stripped

    # Rule: everything else non-empty → prefix (idempotent: skip if already prefixed)
    if stripped.startswith("remaining_"):
        return stripped
    return "remaining_" + stripped



# ── True north ───────────────────────────────────────────────────────────────

def read_true_north(model):
    """
    The model's TrueNorth as a unit (x, y) in plan coordinates, or None.

    IFC keeps it on the IfcGeometricRepresentationContext whose ContextType is
    'Model' (sub-contexts inherit it). A model without one has +Y as north, which
    is also what a plan drawn with +Y up shows, so None needs no correction.
    """
    for context in model.by_type("IfcGeometricRepresentationContext"):
        if context.is_a("IfcGeometricRepresentationSubContext"):
            continue
        if context.ContextType != "Model" or context.TrueNorth is None:
            continue
        ratios = context.TrueNorth.DirectionRatios
        if len(ratios) < 2:
            continue
        x, y = float(ratios[0]), float(ratios[1])
        length = (x * x + y * y) ** 0.5
        if length == 0:
            continue
        return (x / length, y / length)
    return None


def report_true_north(model, context):
    """
    Store the model's true north on the run context for the formatters, and say
    so once when the plan's +Y is not north.
    """
    true_north = read_true_north(model)
    context["true_north"] = true_north
    if true_north is None:
        return
    angle = math.degrees(math.atan2(true_north[0], true_north[1]))
    if abs(angle) < 0.01:
        return
    sense = "clockwise" if angle > 0 else "counter-clockwise"
    print(f"  Plan +Y is not north: true north is {abs(angle):.1f}° {sense} from the top "
          f"of the plan; the north arrow shows it")


def progress(iterable, desc, total=None, leave=True):
    """
    A tqdm bar that stays silent when stderr is not a terminal.

    The element bar calls set_postfix per element, which forces a redraw; with
    no terminal to rewrite in place that wrote one full-width bar line per
    element - 150 lines for a 150-element storey - and buried the warnings that
    follow it. Interactive runs are unaffected.
    """
    return tqdm(iterable, desc=desc, total=total, leave=leave,
                disable=not sys.stderr.isatty(),
                bar_format='{l_bar}{bar}| {n_fmt}/{total_fmt} '
                           '[{elapsed}<{remaining}] {postfix}')


def storey_decomposition(storey):
    """
    The elements of a storey, in a stable order.

    `get_decomposition` returns a **set**, so iteration order varies between
    processes. Everything downstream preserves that order - the element loop, the
    section loop, `level_polygons`, the CSV writer - so the same command over the
    same file produced CSVs whose rows moved between runs (#9). The contents were
    always identical as a set; only the order shifted.

    That mattered because "run it against the example and diff against main" is
    the verification this repo relies on, and it reported differences that were
    not real. The failure mode is asymmetric: a reviewer who sees moved rows,
    shrugs and says "just ordering" will eventually wave through a real one.

    Sorting on `id()` is a total order with no tiebreak needed - IFC ids are
    unique within a file - and it is stable across runs because it is a property
    of the file rather than of the traversal.
    """
    return sorted(get_decomposition(storey), key=lambda element: element.id())


def storey_rows(model, unit_scale):
    """
    One summary row per storey: (index, name, elevation_m, elements, spaces).

    Elevations are converted to metres here. IfcBuildingStorey.Elevation is in
    raw model units - 3000 in a millimetre file - which read next to
    --section-offset in metres invites a real mistake.

    Spaces are counted over the raw decomposition, without the representation
    filter applied to the element count, because that is exactly the set
    --space-only iterates.
    """
    rows = []

    for idx, storey in enumerate(model.by_type("IfcBuildingStorey")):
        name = storey.Name or f"Storey_{storey.id()}"
        decomposition = storey_decomposition(storey)
        products = [el for el in decomposition
                    if el.is_a("IfcProduct") and el.Representation is not None]
        spaces = sum(1 for el in decomposition if el.is_a("IfcSpace"))

        rows.append((idx, name, storey_elevation_metres(storey, unit_scale),
                     len(products), spaces))

    return rows


def format_storey_table(rows, indent="  "):
    """Render storey_rows() as an aligned table. Shared by --overview and errors."""
    if not rows:
        return f"{indent}(no IfcBuildingStorey found)"

    width = max(len(name) for _, name, _, _, _ in rows)
    width = max(min(width, 40), len("name"))

    lines = [f"{indent}{'idx':>4}  {'name':<{width}}  {'elevation':>11}  "
             f"{'elements':>8}  {'spaces':>6}"]

    for idx, name, elevation, elements, spaces in rows:
        label = name if len(name) <= width else name[:width - 1] + "…"
        lines.append(f"{indent}{f'[{idx}]':>4}  {label:<{width}}  "
                     f"{elevation:>9.2f} m  {elements:>8}  {spaces:>6}")

    return "\n".join(lines)


def print_ifc_overview(ifc_path):
    """
    Print an overview of IFC file contents without processing geometry.

    The storey table comes first and is the point of this command: it is what
    you read to choose a --storey. Model-wide element counts follow it.

    Args:
        ifc_path: Path to IFC file
    """
    model = ifcopenshell.open(ifc_path)
    unit_scale = ifcopenshell.util.unit.calculate_unit_scale(model)

    project = model.by_type("IfcProject")[0] if model.by_type("IfcProject") else None
    building = model.by_type("IfcBuilding")[0] if model.by_type("IfcBuilding") else None

    all_products = model.by_type("IfcProduct")
    rows = storey_rows(model, unit_scale)

    print()
    if project:
        print(f"Project   {project.Name or 'N/A'}")
    if building:
        print(f"Building  {building.Name or 'N/A'}")
    print(f"Schema    {model.schema}   "
          f"1 model unit = {unit_scale:g} m   "
          f"{len(rows)} storeys, {len(all_products)} elements")

    print(f"\nStoreys")
    print(format_storey_table(rows))

    print(f"\nElement types")
    type_counts = Counter(el.is_a() for el in all_products)
    for element_type, count in type_counts.most_common():
        print(f"  {element_type:<28} {count:>6}")

    if rows:
        print(f"\nNext")
        print(f"  --storey {rows[0][0]}       cut one storey")
        print(f"  --storey all     cut every storey")

        # Name example: the first word that is not a bare number, since a
        # numeric one ('-1 fundering' -> '-1') would be read as an index.
        words = [word for _, name, _, _, _ in rows for word in name.split()
                 if not re.fullmatch(r"-?\d+", word)]
        if words:
            print(f"  --storey {words[0]!r}    select by name instead of index")
    print()


class StoreySelectionError(ValueError):
    """
    A --storey value that names no storey.

    Its own class so the CLI can exit non-zero on it. A mistyped selection used
    to print a message and exit 0, which in a scripted run is indistinguishable
    from a model that legitimately produced nothing.
    """


def resolve_storey_selection(storeys, spec):
    """
    Turn a --storey value into a list of storey indices, in storey order.

    Accepts an index (``2``), a comma-separated list (``0,2``), an inclusive
    range (``1-3``), the word ``all``, or a case-insensitive substring of the
    storey name (``begane``) - so a name read off the --overview table can be
    pasted straight back in. None means every storey.

    Raises ValueError carrying the storey table, so a mistyped selection shows
    the valid ones instead of sending you back to --overview.
    """
    names = [s.Name or f"Storey_{s.id()}" for s in storeys]

    def fail(message):
        listing = "\n".join(f"    [{i}] {n}" for i, n in enumerate(names))
        raise StoreySelectionError(f"{message}\n  Available storeys:\n{listing}")

    if spec is None or str(spec).strip().lower() == "all":
        return list(range(len(storeys)))

    selected = []

    for part in str(spec).split(","):
        part = part.strip()
        if not part:
            continue

        if re.fullmatch(r"-?\d+", part):
            index = int(part)
            if index < 0 or index >= len(storeys):
                fail(f"Storey index {index} is out of range (0-{len(storeys) - 1}).")
            selected.append(index)

        elif re.fullmatch(r"\d+\s*-\s*\d+", part):
            low, high = (int(bound) for bound in part.split("-"))
            if low > high:
                fail(f"Storey range {part!r} runs backwards.")
            if high >= len(storeys):
                fail(f"Storey range {part!r} exceeds the last storey "
                     f"({len(storeys) - 1}).")
            selected.extend(range(low, high + 1))

        else:
            matches = [i for i, name in enumerate(names)
                       if part.lower() in name.lower()]
            if not matches:
                fail(f"No storey name contains {part!r}.")
            selected.extend(matches)

    if not selected:
        fail(f"Storey selection {spec!r} selected nothing.")

    # Storey order, no duplicates: '1,0,1' and '0-1' mean the same run.
    return sorted(set(selected))


def default_filter():
    """Default filter function - exclude problematic element types"""

    def fn(el):
        # Skip annotations and other non-geometric elements that often cause issues
        skip_types = {
            "IfcAnnotation", "IfcGrid", "IfcGridAxis",
            "IfcOpeningElement", "IfcVirtualElement", "IfcProjectionElement"
        }

        return (el.is_a("IfcProduct") and
                el.Representation is not None and
                not any(el.is_a(skip_type) for skip_type in skip_types))

    return fn


def space_filter():
    """Filter function for IfcSpace elements only"""

    def fn(el):
        return el.is_a("IfcSpace") and el.Representation is not None

    return fn


def _name_haystacks(element):
    """Lower-cased Name and ObjectType of an element, whichever are set."""
    return [str(value).lower()
            for value in (getattr(element, "Name", None),
                          getattr(element, "ObjectType", None))
            if value]


class ElementSelectionError(ValueError):
    """
    A --filter, --exclude-types or --exclude-names value that cannot be honoured:
    an expression that does not parse, one that matches nothing, or a class name
    the model's schema does not have. Its own class so the CLI can exit non-zero.
    """


class ElementSelection:
    """
    What --filter, --exclude-types and --exclude-names do to a run.

    Built once per model, because the filter expression is evaluated over the whole
    model and the result is a set of ids to intersect with each storey. Applied per
    storey through select(), which also reports what was removed - a filter that
    silently removes nothing is indistinguishable from one that worked.
    """

    def __init__(self, filter_expr=None, allowed_ids=None, types=(), names=(),
                 matched_in_model=None):
        self.filter_expr = filter_expr
        self.allowed_ids = allowed_ids      # None means no --filter was given
        self.types = list(types)            # canonical IFC class names
        self.names = list(names)            # lower-cased substrings
        self.matched_in_model = matched_in_model or {}

    @property
    def has_exclusions(self):
        return bool(self.types or self.names)

    @staticmethod
    def name_label(text):
        return f"name~{text!r}"

    def excluded_by(self, element):
        """The label of the first exclusion term matching this element, or None."""
        if self.names:
            haystacks = _name_haystacks(element)
            for text in self.names:
                if any(text in haystack for haystack in haystacks):
                    return self.name_label(text)
        for ifc_class in self.types:
            if element.is_a(ifc_class):
                return ifc_class
        return None

    def unmatched_terms(self):
        """Exclusion terms that matched no element anywhere in the model."""
        return [label for label, count in self.matched_in_model.items() if count == 0]

    def warn_unmatched(self):
        for label in self.unmatched_terms():
            flag = "--exclude-names" if label.startswith("name~") else "--exclude-types"
            print(f"  \u26a0\ufe0f  {flag} term {label} matches no element in the model - "
                  f"nothing was excluded by it")

    def select(self, elements, base_fn=None):
        """
        The elements that survive base_fn, --filter and the exclusions, in order.

        One predicate for all of them, so a caller does not stack three passes. The
        exclusion counts only cover elements the other two would have kept, so they
        are the number actually removed by these options.
        """
        kept = []
        excluded = Counter()
        filtered_out = 0
        for element in elements:
            if base_fn is not None and not base_fn(element):
                continue
            if self.allowed_ids is not None and element.id() not in self.allowed_ids:
                filtered_out += 1
                continue
            label = self.excluded_by(element)
            if label is not None:
                excluded[label] += 1
                continue
            kept.append(element)

        if self.allowed_ids is not None:
            print(f"  --filter removed {filtered_out} element(s) from this storey")
        if self.has_exclusions:
            total = sum(excluded.values())
            detail = ", ".join(f"{n} {label}" for label, n in excluded.most_common())
            print(f"  excluded {total} element(s)" + (f": {detail}" if detail else ""))
        return kept


def build_element_selection(model, filter_expr=None, exclude_types=None, exclude_names=None):
    """
    Validate the three options against the model and evaluate --filter once.

    Raises ElementSelectionError, with one line naming the offending value, for an
    expression that does not parse, an expression matching no element, or an
    --exclude-types name the model's schema does not define.
    """
    allowed_ids = None
    if filter_expr:
        from ifcopenshell.util.selector import filter_elements
        try:
            matched = filter_elements(model, filter_expr)
        except Exception as exc:
            reason = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
            raise ElementSelectionError(
                f"Invalid --filter expression {filter_expr!r}: {reason}") from exc
        allowed_ids = {el.id() for el in matched if hasattr(el, "id")}
        if not allowed_ids:
            raise ElementSelectionError(
                f"--filter {filter_expr!r} matches no elements in this model")
        print(f"  --filter {filter_expr!r}: {len(allowed_ids)} element(s) in the model match")

    types = []
    if exclude_types:
        schema_name = getattr(model, "schema_identifier", None) or model.schema
        schema = ifcopenshell.ifcopenshell_wrapper.schema_by_name(schema_name)
        unknown = []
        for requested in exclude_types:
            try:
                declaration = schema.declaration_by_name(requested)
            except RuntimeError:
                declaration = None
            if declaration is None or not hasattr(declaration, "supertype"):
                unknown.append(requested)
            elif declaration.name() not in types:
                types.append(declaration.name())
        if unknown:
            raise ElementSelectionError(
                f"Unknown IFC class in --exclude-types: {', '.join(unknown)} "
                f"(not an entity in schema {model.schema})")

    names = []
    for text in exclude_names or []:
        if text and text.lower() not in names:
            names.append(text.lower())

    selection = ElementSelection(filter_expr, allowed_ids, types, names)

    # One pass over the model, so a term that matches nothing can be reported.
    if types or names:
        labels = [selection.name_label(text) for text in names] + types
        selection.matched_in_model = {label: 0 for label in labels}
        for element in model.by_type("IfcProduct"):
            if names:
                haystacks = _name_haystacks(element)
                for text in names:
                    if any(text in haystack for haystack in haystacks):
                        selection.matched_in_model[selection.name_label(text)] += 1
            for ifc_class in types:
                if element.is_a(ifc_class):
                    selection.matched_in_model[ifc_class] += 1
        selection.warn_unmatched()

    return selection


def get_room_type_from_space(space, naming_conversion=None):
    """
    Extract room type from an IfcSpace.

    Delegates to get_room_type so the two cannot drift apart. They had: this one
    looked only at Pset_SpaceCommon.Reference and returned None without it, which
    on the example file meant None for all 100 spaces while get_room_type
    returned a value for all 100.

    Args:
        space: IfcSpace element
        naming_conversion: dict mapping original names to English names (case-insensitive)

    Returns:
        str: Room type, or None if the element is not an IfcSpace
    """
    return get_room_type(space, naming_conversion=naming_conversion)


def get_room_type(element, naming_conversion=None):
    """
    Extract room type information from IFC element with fallback hierarchy.
    Only processes IfcSpace elements.

    Priority:
    1. Pset_SpaceCommon.Reference (first word) - for IfcSpace
    2. IfcSpace.LongName
    3. IfcSpace.ObjectType
    4. Other property sets
    5. Fallback to ObjectType

    Args:
        element: IFC element (must be IfcSpace)
        naming_conversion: optional dict mapping raw codes -> English names (case-insensitive)

    Returns:
        str: Room type or "Unknown" if not found, None if not IfcSpace (cleaned according to normalization rules)
    """
    # Only process IfcSpace elements
    if not element.is_a("IfcSpace"):
        return None

    naming_conversion = naming_conversion or {}

    # Create case-insensitive lookup dictionary
    # Filter out NaN/float keys and convert valid keys to strings
    naming_conversion_lower = {str(k).lower(): v for k, v in naming_conversion.items() if
                               k and not (isinstance(k, float) and k != k)}

    def _map(value: str):
        """(value, whether the conversion table supplied it).

        The caller needs the hit/miss, not just the result: `remaining_` is
        supposed to mean "no entry in the conversion", and the only way to know
        that is to ask the lookup rather than to inspect the value afterwards
        (#10).
        """
        value = (value or "").strip()
        if not value or not naming_conversion_lower:
            return value, False

        # Case-insensitive lookup
        mapped = naming_conversion_lower.get(value.lower())

        # A blank cell in the CSV reaches us as a float NaN via pandas, and
        # treating that as a translation would put "nan" in the output.
        if mapped is None or not isinstance(mapped, str) or not mapped.strip():
            return value, False

        return mapped.strip(), True

    def _first_word(value: str) -> str:
        value = (value or "").strip()
        if not value:
            return ""
        return value.split()[0]

    # 1) Preferred: Pset_SpaceCommon.Reference (first word)
    try:
        psets = ifcopenshell.util.element.get_psets(element)
        if 'Pset_SpaceCommon' in psets:
            reference = psets['Pset_SpaceCommon'].get('Reference', '')
            if reference:
                roomtype, translated = _map(_first_word(str(reference)))
                if roomtype:
                    # Apply room type cleaning/normalization
                    return clean_room_type(roomtype, translated)
    except:
        pass

    # 2) IfcSpace.LongName. The docstring has always promised this step but the
    # code went straight from the pset to ObjectType, so a model that names its
    # rooms only in LongName - as the Schependomlaan example does, where not one
    # of the 100 spaces carries Pset_SpaceCommon.Reference - came out entirely as
    # "Unknown". Matching on the first word is what makes 'slaapkamer 1' and
    # 'slaapkamer 2' resolve to the single 'slaapkamer' entry in the conversion.
    if getattr(element, "LongName", None):
        roomtype, translated = _map(_first_word(str(element.LongName)))
        if roomtype:
            return clean_room_type(roomtype, translated)

    if hasattr(element, "ObjectType") and element.ObjectType:
        roomtype, translated = _map(_first_word(str(element.ObjectType)))
        # Apply room type cleaning/normalization
        return clean_room_type(roomtype, translated)

    # Apply cleaning even to "Unknown"
    return clean_room_type("Unknown")


def report_room_names(rows, naming_conversion):
    """
    Say how many of a storey's rooms the table recognised, and which names it lacks.

    Only when a table was given: without one nothing was meant to be translated.
    """
    rooms = [row for row in rows if row[0] == "IfcSpace"]
    if not naming_conversion or not rooms:
        return
    missing = Counter(row[3][len("remaining_"):] for row in rooms
                      if row[3].startswith("remaining_"))
    line = f"  Room names: {len(rooms) - sum(missing.values())} of {len(rooms)} recognised"
    if missing:
        line += "; not in the naming conversion: " + ", ".join(
            f"{name} ({n})" for name, n in missing.most_common())
    print(line)


def get_room_name_original(element):
    """
    The raw room name as it appears in the model, before any mapping.

    Returned alongside the converted room type so the naming conversion is not
    lossy: 35 of the example file's 100 spaces have no entry in
    naming_conversion.csv, and without this their original Dutch name would only
    survive as a "remaining_" prefix. Downstream work can still group on the real
    name, and it makes the gaps in the conversion table visible.

    Args:
        element: IFC element (only IfcSpace carries room names)

    Returns:
        str: raw name, or "" when the element has none
    """
    if not element.is_a("IfcSpace"):
        return ""

    try:
        psets = ifcopenshell.util.element.get_psets(element)
        reference = psets.get('Pset_SpaceCommon', {}).get('Reference', '')
        if reference:
            return str(reference).strip()
    except Exception:
        pass

    if getattr(element, "LongName", None):
        return str(element.LongName).strip()

    if getattr(element, "ObjectType", None):
        return str(element.ObjectType).strip()

    return ""


def geometry_from_shape_fast(shape):
    """
    Fast path for simple geometries - skips graph construction when possible.

    For geometries where all vertices are at the same Z level, we can skip
    the expensive graph-based approach and create a polygon directly.

    Args:
        shape: ifcopenshell geometry shape

    Returns:
        Polygon: 2D polygon, or None if extraction fails
    """
    try:
        nodes = ifcopenshell.util.shape.get_vertices(shape.geometry)

        if len(nodes) < 3:
            return None

        # Check if all vertices at same Z level (simple case)
        z_values = np.unique(nodes[:, 2])

        if len(z_values) == 1:
            # Fast path: all points at same level - create polygon directly
            points_2d = [(x, y) for x, y, z in nodes]
            try:
                polygon = Polygon(points_2d)
                if not polygon.is_valid:
                    polygon = polygon.buffer(0)
                if polygon.is_valid and polygon.area > 1e-6:
                    return polygon
            except:
                pass  # Fall through to complex method

        # Complex case: use graph-based method
        return geometry_from_shape_complex(shape, nodes)

    except Exception:
        return None


def geometry_from_shape_complex(shape, nodes=None):
    """
    Extract 2D polygon from 3D shape - uses graph-based method for complex geometries.

    This handles:
    - Disconnected floor components (selects largest)
    - Complex geometries with proper edge connectivity
    - Multi-level spaces (extracts floor level only)

    Args:
        shape: ifcopenshell geometry shape
        nodes: optional pre-extracted vertices (for performance)

    Returns:
        Polygon: Largest valid 2D polygon, or None if extraction fails
    """
    try:
        # Extract vertices and edges from shape
        if nodes is None:
            nodes = ifcopenshell.util.shape.get_vertices(shape.geometry)
        edges = ifcopenshell.util.shape.get_edges(shape.geometry)

        # Build graph to understand connectivity
        graph = nx.Graph()
        graph.add_nodes_from([(i, {"position": d}) for i, d in enumerate(nodes)])
        graph.add_edges_from(edges)

        max_area = 0
        best_polygon = None

        # Process each connected component separately
        for subgraph in nx.connected_components(graph):
            nodes_subgraph = np.array([nodes[i] for i in list(subgraph)])

            # Find lowest Z level in this component
            z_values = np.unique(nodes_subgraph[:, 2])
            if len(z_values) == 0:
                continue

            z_low = z_values[0]

            # Extract 2D points at the lowest Z level
            nodes_2d = [(x, y) for x, y, z in nodes_subgraph
                        if z_low - 1e-6 < z < z_low + 1e-6]

            if len(nodes_2d) < 3:
                continue

            try:
                polygon = Polygon(nodes_2d)

                # Fix invalid polygons
                if not polygon.is_valid:
                    polygon = polygon.buffer(0)

                # Keep the largest valid polygon
                if polygon.is_valid and polygon.area > max_area:
                    best_polygon = polygon
                    max_area = polygon.area
            except Exception:
                continue

        return best_polygon

    except Exception:
        return None


# Use the fast path by default
geometry_from_shape = geometry_from_shape_fast


def space_geometry_settings():
    """
    Geometry settings for reading space outlines.

    dimensionality is the whole of issue #4. It defaults to SURFACES_AND_SOLIDS,
    which silently excludes curve-only representations - and 94 of the example
    file's 100 spaces carry nothing but a FootPrint/GeometricCurveSet, so
    create_shape raised "Failed to process shape" for all of them. Including
    curves makes all 100 load.

    The settings this replaced probed SEW_SHELLS and USE_BREP_DATA, neither of
    which exists in ifcopenshell 0.8.x; the surrounding `except AttributeError:
    pass` meant the block quietly configured almost nothing.
    """
    settings = ifcopenshell.geom.settings()
    settings.set("use-world-coords", True)
    settings.set("weld-vertices", True)
    settings.set("dimensionality",
                 ifcopenshell.ifcopenshell_wrapper.CURVES_SURFACES_AND_SOLIDS)
    return settings


def _polygon_from_edges(shape):
    """
    Assemble the outline by following the shape's edges.

    A footprint comes back as a vertex list plus an edge list. Building a polygon
    straight from the vertex list assumes ifcopenshell returns them in ring order.
    That happens to hold for every space in the example file - all 94 footprints
    have strictly sequential edges - but it is not guaranteed, and where it fails
    it fails silently by producing a self-intersecting shape rather than an error.
    Following the edges removes the assumption.

    Returns None when the edges close into no usable ring at all, leaving the
    caller to fall back on vertex order.
    """
    try:
        verts = ifcopenshell.util.shape.get_vertices(shape.geometry)
        edges = ifcopenshell.util.shape.get_edges(shape.geometry)
        if len(verts) < 3 or len(edges) < 3:
            return None

        lines = [LineString([verts[a][:2], verts[b][:2]]) for a, b in edges]
        rings = [p for p in polygonize(unary_union(lines))
                 if p.is_valid and p.area > 1e-6]
        if not rings:
            return None

        # A footprint with a courtyard, atrium or service shaft closes into more
        # than one ring: polygonize returns the outline already carrying the hole
        # as an interior, *plus* the hole again as a filled ring of its own.
        # Requiring exactly one ring rejected that correct result and sent the
        # caller to the vertex-order fallback, which concatenates the loops into
        # one self-intersecting list - so buffer(0) produced a shape matching
        # neither the outline-with-hole nor the outline alone, and it passed
        # every check in space_outline_polygon. Drop the rings that sit inside
        # another ring's hole and keep the outlines.
        filled = [Polygon(p.exterior) for p in rings]
        points = [p.representative_point() for p in rings]
        outlines = [p for i, p in enumerate(rings)
                    if not any(j != i and filled[j].contains(points[i])
                               for j in range(len(rings)))]
        if not outlines:
            return None

        # What survives can still be several *adjacent* faces rather than one
        # outline: any edge crossing the interior - an internal divider, or a
        # solid clipped by a roof or stair - splits the footprint into tiles
        # that are all equally "outer". Taking the largest would return one tile
        # and call half a room a whole one, so merge them first. The union runs
        # after the containment filter, not before: unioning the raw rings would
        # weld each hole back into its outline and quietly fill the courtyard in.
        merged = unary_union(outlines)
        if merged.geom_type == "Polygon":
            return merged

        # Genuinely disjoint parts of one IfcSpace. One polygon per space is all
        # the rest of the pipeline carries, so take the largest - still a real
        # outline, unlike the self-intersecting fallback.
        return max(outlines, key=lambda p: p.area)
    except Exception:
        return None


def space_outline_polygon(space, settings, unit_correction=1.0):
    """
    The plan outline of a single IfcSpace, or None.

    Used by both the default and the --space-only path so spaces are extracted the
    same way everywhere. Spaces are never sectioned: a FootPrint curve already is
    the plan geometry, and the 6 spaces that do have a Body are handled by the
    same call through geometry_from_shape's graph-based branch.

    `unit_correction` is `mesh_unit_correction` for the file this space came from
    - 1.0 unless create_shape failed to resolve the file's units (#48). Spaces
    take none of the mesh path, so they need it applied here or not at all, and
    an outline is the one place the error compounds: it is an area, so a
    thousand-fold unit error reads as a millionfold one. The caller passes it
    because it is measured once per file, not once per space.

    Returns:
        (polygon, reason) - reason is None on success, otherwise a short string
        naming why nothing came out, so the caller can report it instead of
        counting it as an anonymous "skipped".
    """
    try:
        shape = ifcopenshell.geom.create_shape(settings, space)
    except Exception as e:
        # An exception with a blank message splitlines() to [], so indexing it
        # raised out of the handler whose whole job is to keep one unreadable
        # space from taking the file down.
        detail = (str(e).splitlines() or [type(e).__name__])[0]
        return None, f"create_shape failed: {detail[:80]}"

    polygon = _polygon_from_edges(shape)
    if polygon is None:
        polygon = geometry_from_shape(shape)

    if polygon is None:
        return None, "no polygon could be built from the shape"

    # Before the checks below, not after: the degenerate-area threshold is in
    # square metres, so it can only judge a polygon that is already in metres.
    if unit_correction != 1.0:
        polygon = shapely.affinity.scale(
            polygon, xfact=unit_correction, yfact=unit_correction, origin=(0, 0))

    if not polygon.is_valid:
        polygon = polygon.buffer(0)
    if polygon.is_empty or not polygon.is_valid:
        return None, "polygon invalid after repair"
    if polygon.area <= 1e-6:
        return None, f"degenerate area {polygon.area:.2e}"

    return polygon, None


def space_representations(space):
    """Representation identifier/type pairs, for reporting what a space carries"""
    try:
        reps = space.Representation.Representations if space.Representation else []
        return ", ".join(f"{r.RepresentationIdentifier}/{r.RepresentationType}"
                         for r in reps) or "none"
    except Exception:
        return "unknown"


# Per-process state for the parallel path. Each worker process opens the model
# once in _init_worker and reuses it for every element it handles; these globals
# are how the initializer hands it to the worker, since Pool gives no other way
# to keep state between tasks.
_worker_model = None
_worker_processor = None


def _init_worker(ifc_path, slow_seconds=SLOW_ELEMENT_SECONDS, unit_correction=None):
    """Pool initializer: open the model once per worker process.

    `unit_correction` is the run's single measurement of the file, so a worker
    never repeats the probe (which costs seconds on a large model).
    """
    global _worker_model, _worker_processor
    _worker_model = ifcopenshell.open(ifc_path)
    _worker_processor = IFCGeometryProcessor(
        slow_seconds=slow_seconds, unit_correction=unit_correction)


def _process_element_worker(element_id):
    """Worker function for parallel processing - processes a single element.

    Opening the model belongs in _init_worker, not here. It used to happen per
    element, which on a 97 MB model cost 1.9 s of parsing for ~0.03 s of geometry
    - so the parallel path lost to plain sequential processing (2127 s against
    335 s for one storey of spot-a2). Same storey now takes 208 s.

    Returns the element's diagnostics alongside its mesh because the worker runs
    in another process: the processor's own lists accumulate there and the parent
    never sees them, so anything needed for the end-of-pass summary has to travel
    back with the result.
    """
    element = _worker_model.by_id(element_id)

    del _worker_processor.slow_elements[:]
    del _worker_processor.failed_elements[:]

    mesh = _worker_processor.process_ifc_element(element, _worker_model)

    diagnostics = (list(_worker_processor.slow_elements),
                   list(_worker_processor.failed_elements))

    return element_id, mesh, diagnostics


def _worker_count(ifc_path):
    """How many workers a model of this size can afford.

    A parsed model is roughly 6x the file on disk (97 MB -> ~600 MB resident) and
    every worker holds its own copy, so on a large model the core count is not the
    binding constraint - memory is. Overcommitting here is what turns a slow run
    into a swapping one.
    """
    cores = cpu_count()
    try:
        budget = _memory_budget_bytes()
        footprint = os.path.getsize(ifc_path) * 6
    except OSError:
        return cores

    if not budget or footprint <= 0:
        return cores

    return max(1, min(cores, int(budget // footprint)))


def _memory_budget_bytes():
    """Bytes of RAM the pool may use, or None if it cannot be determined.

    Half of physical memory: the parent process is holding its own copy of the
    model at the same time, and the OS needs room to not swap.
    """
    total = _physical_memory_bytes()
    return total // 2 if total else None


def _physical_memory_bytes():
    """Physical RAM in bytes, or None if neither platform route works.

    os.sysconf does not exist on Windows, which used to make the budget None and
    so give every core to a model that cannot afford them.
    """
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError, AttributeError):
        pass

    try:
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return int(status.ullTotalPhys)
    except (AttributeError, OSError, ImportError):
        # No windll (not Windows) or the call is unavailable: no figure.
        pass
    return None


def measure_unit_correction(model):
    """
    The run's mesh unit correction (#48), measured once and timed in the open.

    The probe is a handful of create_shape calls - ~16 s on a 123 MB model - so it
    is done here, once per run, outside any element's timing, and the value is
    handed to every processor. It used to run inside the first element each
    processor converted, which made that element look slow.
    """
    started = time.perf_counter()
    correction = mesh_unit_correction(model)
    elapsed = time.perf_counter() - started
    note = ("kernel already converts to metres" if correction == 1.0
            else f"kernel returned unconverted geometry, scaling by {correction:g}")
    print(f"Unit check: {note} ({elapsed:.1f}s)")
    return correction


def get_elements_and_shapes(model, ifc_path, filter_fn=None,
                            parallel=False, slow_seconds=SLOW_ELEMENT_SECONDS,
                            unit_correction=None):
    """
    Extract elements and their geometries from IFC model with optional parallel processing.

    Args:
        model: IFC model
        ifc_path: Path to IFC file (needed for parallel processing)
        filter_fn: Function to filter elements (--filter and the exclusions are
            applied by the caller, through ElementSelection)
        parallel: Use parallel processing (default: False - sequential is faster for most cases)
        slow_seconds: Name any element taking longer than this to convert
        unit_correction: The run's measured unit correction. Measured here, once,
            if the caller has not already done so.

    Returns:
        Tuple of (elements, meshes)
    """
    elements = model.by_type("IfcProduct")

    # Filter elements
    if filter_fn:
        elements = [el for el in elements if filter_fn(el)]

    if unit_correction is None:
        unit_correction = measure_unit_correction(model)

    print(f"📄 Processing {len(elements)} filtered elements...")

    # Convert to meshes with progress tracking
    valid_elements = []
    meshes = []
    failed_count = 0
    skipped_count = 0

    # Diagnostics for #13 and #26, gathered from whichever path runs below.
    slow_elements = []
    failed_elements = []

    if parallel and len(elements) > 10:  # Only use parallel for larger sets
        # Parallel processing
        workers = _worker_count(ifc_path)
        print(f"⚡ Using parallel processing with {workers} of {cpu_count()} cores")

        # Prepare arguments (element IDs; the model itself is opened per worker)
        element_ids = [el.id() for el in elements if el.Representation is not None]

        skipped_count = len(elements) - len(element_ids)

        # Process in parallel
        with Pool(workers, initializer=_init_worker,
                  initargs=(str(ifc_path), slow_seconds, unit_correction)) as pool:
            results = list(progress(
                pool.imap(_process_element_worker, element_ids),
                desc="Converting elements",
                total=len(element_ids),
            ))

        # Collect results
        element_id_to_mesh = {el_id: mesh for el_id, mesh, _ in results}

        for _, _, (slow, failed) in results:
            slow_elements.extend(slow)
            failed_elements.extend(failed)

        for element in elements:
            if element.Representation is None:
                continue
            mesh = element_id_to_mesh.get(element.id())
            if mesh is not None:
                valid_elements.append(element)
                meshes.append(mesh)
            else:
                failed_count += 1
    else:
        # Sequential processing (for small sets or when parallel is disabled)
        processor = IFCGeometryProcessor(slow_seconds=slow_seconds,
                                         unit_correction=unit_correction)
        slow_elements = processor.slow_elements
        failed_elements = processor.failed_elements

        progress_bar = progress(elements, desc="Converting elements")

        for i, element in enumerate(progress_bar):
            if element.Representation is None:
                skipped_count += 1
                continue

            mesh = processor.process_ifc_element(element, model)
            if mesh is not None:
                valid_elements.append(element)
                meshes.append(mesh)
            else:
                failed_count += 1

            # Update progress bar
            processed = i + 1
            success_rate = (len(valid_elements) / processed) * 100 if processed > 0 else 0
            progress_bar.set_postfix({
                'Valid': len(valid_elements),
                'Failed': failed_count,
                'Skipped': skipped_count,
                'Success': f'{success_rate:.1f}%'
            })

    # A filter matching nothing is reachable now that spaces are excluded from
    # the mesh pass: a storey holding only IfcSpace leaves it empty. Percentages
    # of nothing raised ZeroDivisionError, and process_ifc_file catches per file,
    # so one such storey took every remaining storey of that file down with it.
    total = len(elements)
    pct = (lambda n: f"{n / total * 100:.1f}%") if total else (lambda n: "n/a")

    print(f"\n✅ Processing complete!")
    print(f"   📊 Total processed: {total}")
    print(f"   ✅ Valid geometries: {len(valid_elements)} ({pct(len(valid_elements))})")
    print(f"   ❌ Failed conversions: {failed_count} ({pct(failed_count)})")
    print(f"   ⭐️ Skipped (no representation): {skipped_count} ({pct(skipped_count)})")

    # The point of #26: a count on its own is not a diagnosis. Failures group
    # tightly by reason - 64 of matchbox's 64 are the same one - so the reasons
    # are listed with a count and one named example each, rather than one line
    # per element. A model where 400 fail should not print 400 lines.
    if failed_elements:
        by_reason = Counter(reason for _, reason in failed_elements)
        example = {}
        for description, reason in failed_elements:
            example.setdefault(reason, description)
        print(f"\n   ❌ Why {len(failed_elements)} conversion(s) failed:")
        for reason, count in by_reason.most_common():
            print(f"      {count:>5}  {reason}")
            print(f"             e.g. {example[reason]}")

    # The point of #13: a storey that takes half an hour should say where the time
    # went. Four elements out of 669 were 99% of one storey's conversion time and
    # nothing in the output named them.
    if slow_elements:
        slowest = sorted(slow_elements, reverse=True)[:5]
        share = sum(elapsed for elapsed, _ in slow_elements)
        print(f"\n   ⏱  {len(slow_elements)} slow element(s), {share:.0f}s total:")
        for elapsed, description in slowest:
            print(f"      {elapsed:7.1f}s  {description}")
        if len(slow_elements) > len(slowest):
            print(f"      ... and {len(slow_elements) - len(slowest)} more")

    return valid_elements, meshes


def storey_elevation_metres(storey, unit_scale):
    """
    A storey's elevation in metres.

    IfcBuildingStorey.Elevation is in the model's own length unit, but
    ifcopenshell hands back geometry already converted to metres. Mixing the two
    is the unit half of issue #3: this model declares MILLI METRE, so dividing by
    1000 was accidentally right and the bug stayed invisible on it.
    """
    elevation = getattr(storey, "Elevation", None)
    return (elevation or 0.0) * unit_scale


def mesh_z_spans(meshes):
    """(low, high) z-extent of each mesh, skipping any without usable bounds"""
    spans = []
    for mesh in meshes:
        try:
            bounds = mesh.bounds
            if bounds is None:
                continue
            spans.append((float(bounds[0][2]), float(bounds[1][2])))
        except Exception:
            continue
    return spans


def best_covering_height(spans):
    """
    The height crossed by the most meshes, or None if there is nothing to cut.

    Used only as a fallback when the requested plane lies outside a storey's
    geometry entirely. Candidates are the midpoints between consecutive z edges,
    so the plane lands strictly inside a span rather than exactly on a face,
    where sectioning is degenerate.
    """
    if not spans:
        return None, 0

    edges = sorted({z for span in spans for z in span})
    candidates = [(a + b) / 2 for a, b in zip(edges, edges[1:])]
    if not candidates:
        return None, 0

    best_height, best_count = None, 0
    for height in candidates:
        count = sum(1 for low, high in spans if low <= height <= high)
        if count > best_count:
            best_height, best_count = height, count

    return best_height, best_count


def is_door_or_window(element):
    return element.is_a("IfcDoor") or element.is_a("IfcWindow")


def filled_opening(element):
    """The IfcOpeningElement a door/window fills, or None."""
    try:
        for rel in (getattr(element, "FillsVoids", None) or ()):
            opening = rel.RelatingOpeningElement
            if opening is not None:
                return opening
    except (AttributeError, RuntimeError) as exc:
        print(f"  ⚠️  Could not read the opening of {element.is_a()} "
              f"#{element.id()}: {exc}")
    return None


def box_polygon(polygons):
    """The minimum rotated rectangle around the union of polygons, or None."""
    if not polygons:
        return None
    box = unary_union(polygons).minimum_rotated_rectangle
    return box if isinstance(box, Polygon) and not box.is_empty else None


# Below this share of its rectangle, an opening is a shape of its own rather than a
# rectangle with reveals. On the model of #61 nothing lies in between: ordinary
# openings fill about 90% or more, corner windows 80% or less.
BOX_FILL = 0.85
# Square metres a rectangle may overstate before splitting is worth it; without this
# a short leg is cut again around its own lips, into slivers centimetres wide.
BOX_EXCESS = 0.05


def boxes_around(polygon, depth=3):
    """
    A polygon as four-cornered boxes: its minimum rotated rectangle, normally.

    A corner window's opening is an L, and one rectangle around that would cover
    the room inside the corner. So a polygon that fills too little of its rectangle
    is cut in two at the inner corner that leaves the best-filling pair.
    """
    box = polygon.minimum_rotated_rectangle
    if (depth == 0 or polygon.area >= BOX_FILL * box.area
            or box.area - polygon.area < BOX_EXCESS):
        return [box]

    ring = shapely.geometry.polygon.orient(polygon).exterior.coords[:-1]
    reach = polygon.length
    best, best_fill = None, polygon.area / box.area
    for i, (x, y) in enumerate(ring):
        (px, py), (nx_, ny_) = ring[i - 1][:2], ring[(i + 1) % len(ring)][:2]
        if (x - px) * (ny_ - y) - (y - py) * (nx_ - x) >= 0:
            continue    # an outer corner (the ring runs counter-clockwise)
        for dx, dy in ((x - px, y - py), (nx_ - x, ny_ - y)):
            scale = reach / math.hypot(dx, dy)
            line = LineString([(x - dx * scale, y - dy * scale),
                               (x + dx * scale, y + dy * scale)])
            parts = [p for p in split(polygon, line).geoms if p.area > 1e-6]
            fill = polygon.area / sum(p.minimum_rotated_rectangle.area for p in parts)
            if len(parts) > 1 and fill > best_fill:
                best, best_fill = parts, fill
    if best is None:
        return [box]
    return [b for part in best for b in boxes_around(part, depth - 1)]


def _cut_at(mesh, engine, height):
    """Polygons where a mesh crosses the plane, [] if it does not reach it."""
    if mesh is None:
        return []
    bounds = getattr(mesh, "bounds", None)
    if bounds is None or not (bounds[0][2] <= height <= bounds[1][2]):
        return []
    return engine.intersect_with_plane(
        mesh, plane_origin=(0, 0, height), plane_normal=(0, 0, 1))


def opening_box_polygons(element, processor, model, height):
    """
    Plan geometry for a door/window drawn as a simple box (--opening-boxes).

    Returns (polygons, source) with source 'opening', 'element' or None.
    'opening': the door fills an IfcOpeningElement, whose cut at the plane is the
    gap in the wall, boxed because it is modelled with reveals and lips (#61);
    the door's own (often very detailed) geometry is never converted. 'element': no opening, or it does not reach the plane, so the
    door/window itself is cut and replaced by the rectangle around the cut.
    None: neither reaches the plane.
    """
    opening = filled_opening(element)
    if opening is not None:
        mesh = processor.process_ifc_element(opening, model)
        cut = _cut_at(mesh, processor.engine, height)
        if cut:
            # An opening can be built from several solids that touch (a window
            # in a wall of two leaves); merge them so one door is one box.
            merged = unary_union(cut).simplify(0)
            parts = list(merged.geoms) if hasattr(merged, "geoms") else [merged]
            return [b for part in parts if isinstance(part, Polygon) and not part.is_empty
                    for b in boxes_around(part)], "opening"

    mesh = processor.process_ifc_element(element, model)
    box = box_polygon(_cut_at(mesh, processor.engine, height))
    if box is not None:
        return [box], "element"
    return [], None


def process_storeys(context):
    """Process floor plans using IfcBuildingStorey elements - OPTIMIZED with storey filtering."""

    model = ifcopenshell.open(context["ifc_path"])
    ifc_path = context["ifc_path"]
    report_true_north(model, context)

    print("Loading building storeys...")
    storeys = list(model.by_type("IfcBuildingStorey"))

    # Metres per model unit. Read from the model rather than assumed: a
    # metre-based file was previously cut at 1/1000 of the intended height.
    unit_scale = ifcopenshell.util.unit.calculate_unit_scale(model)
    section_offset = context.get("section_offset", 1.5)

    if not storeys:
        print("⚠️  No building storeys found in IFC file")
        return

    # A bad selection is a caller error, not an empty result: let it out so the
    # CLI can say so and exit non-zero.
    indices = resolve_storey_selection(storeys, context.get("storey_selection"))

    selected = [(index, storeys[index]) for index in indices]
    if len(selected) == len(storeys):
        print(f"Processing all {len(storeys)} storeys")
    else:
        print(f"Processing {len(selected)} of {len(storeys)} storeys: "
              f"{', '.join(str(index) for index in indices)}")

    # Validated and evaluated once per model, before any storey is cut.
    selection = build_element_selection(
        model, context.get("filter"), context.get("exclude_types"),
        context.get("exclude_names"))

    # Measured once for the whole run, here, outside any element's timing. The
    # mesh path applies it inside the processors (handed it, never re-measuring);
    # spaces never go through them, so they take the same value directly (#48).
    unit_correction = measure_unit_correction(model)
    slow_seconds = context.get("slow_seconds", SLOW_ELEMENT_SECONDS)
    opening_boxes = context.get("opening_boxes", False)
    processor = IFCGeometryProcessor(context['engine'], slow_seconds=slow_seconds,
                                     unit_correction=unit_correction)
    space_settings = space_geometry_settings()
    space_correction = unit_correction

    # Process each storey individually (OPTIMIZATION: only load elements for current storey)
    for position, (idx, storey) in enumerate(selected, start=1):
        s0 = storey
        name = s0.Name or f"Level_{s0.id()}"

        # Section height: a fixed offset above this storey's own elevation.
        # The old rule used the midpoint to the storey above, which depended on
        # the storey list and so gave a different height under --storey N than in
        # a full run (the single-storey path leaves one entry, taking the
        # last-storey branch). This depends on nothing but the storey itself.
        elevation = storey_elevation_metres(s0, unit_scale)
        section_height = elevation + section_offset

        print(f"\n{'─' * 66}")
        print(f"[{position}/{len(selected)}]  storey [{idx}] {name}   "
              f"elevation {elevation:.2f} m, cutting at {section_height:.2f} m")
        print(f"{'─' * 66}")

        # Get elements for THIS storey only
        storey_elements = storey_decomposition(s0)

        # Filter elements by type, --filter and the exclusions, as one predicate
        filter_fn = context.get("filter_fn")
        storey_elements = selection.select(storey_elements, filter_fn)

        print(f"Found {len(storey_elements)} elements in this storey")

        if not storey_elements:
            print(f"⚠️  No elements found in storey {name}, skipping")
            continue

        # Spaces are not sectioned. A room's FootPrint curve already is its plan
        # outline, and most spaces have no solid to cut anyway - 94 of the example
        # file's 100 carry only FootPrint/GeometricCurveSet, so the mesh path
        # produced nothing for them and the whole storey's rooms came out of the
        # handful that happened to have a Body. Extracting all of them the same
        # way is both more complete and more consistent.
        storey_spaces = [el for el in storey_elements if el.is_a("IfcSpace")]

        # Convert to meshes (only for this storey - MAJOR OPTIMIZATION)
        storey_element_ids = {el.id() for el in storey_elements
                              if not el.is_a("IfcSpace")}

        # With --opening-boxes, doors and windows skip the mesh pass: each is drawn
        # as a box after the section height is known (see opening_box_polygons).
        box_elements = []
        if opening_boxes:
            box_elements = [el for el in storey_elements if is_door_or_window(el)]
            storey_element_ids -= {el.id() for el in box_elements}

        # Create a filter that only includes elements from this storey
        def storey_filter(el):
            return el.id() in storey_element_ids and (not filter_fn or filter_fn(el))

        if storey_element_ids:
            elements, meshes = get_elements_and_shapes(
                model,
                ifc_path,
                filter_fn=storey_filter,
                # False, matching the CLI (--parallel is store_true) and
                # get_elements_and_shapes' own signature. A caller that builds a
                # context without this key - a test, a notebook, a future entry
                # point - must not get a process pool it did not ask for: the pool
                # is sized against memory precisely because every worker holds its
                # own copy of the parsed model, so opting someone in by accident on
                # a large file is how a run starts swapping.
                parallel=context.get("parallel", False),
                slow_seconds=slow_seconds,
                unit_correction=unit_correction,
            )
        else:
            # Nothing but spaces on this storey, so the mesh pass has no work to
            # do. Its outlines are still extracted below.
            elements, meshes = [], []

        print(f"Loaded {len(elements)} elements with valid geometry")

        # A storey's geometry is not always where its datum implies. In the
        # example file '-1 fundering' sits entirely below its own elevation and
        # '04 dak' entirely below elevation + 1.5 m, so the requested plane misses
        # the storey completely and it silently produces nothing. Fall back to a
        # height that actually cuts something, and say so.
        spans = mesh_z_spans(meshes)
        if spans:
            storey_low = min(low for low, _ in spans)
            storey_high = max(high for _, high in spans)
            if not (storey_low <= section_height <= storey_high):
                fallback, crossed = best_covering_height(spans)
                print(f"  ⚠️  Plane at {section_height:.2f}m is outside this storey's "
                      f"geometry ({storey_low:.2f}m..{storey_high:.2f}m)")
                if fallback is None:
                    print(f"      No usable fallback height; storey will be empty")
                else:
                    print(f"      Falling back to {fallback:.2f}m, crossing "
                          f"{crossed} of {len(spans)} elements")
                    section_height = fallback

        level_polygons = []
        missed = Counter()

        processor.engine.reset_stats()

        for element, mesh in zip(elements, meshes):
            room_type = get_room_type(element, naming_conversion=context.get("naming_conversion"))

            # Elements that never reach the plane produce nothing and used to
            # vanish without trace. Record them by type so a thin output is
            # attributable rather than mysterious.
            bounds = getattr(mesh, "bounds", None)
            if bounds is not None and not (bounds[0][2] <= section_height <= bounds[1][2]):
                missed[element.is_a()] += 1
                continue

            polygons = processor.engine.intersect_with_plane(
                mesh,
                plane_origin=(0, 0, section_height),
                plane_normal=(0, 0, 1)
            )

            for poly in polygons:
                level_polygons.append((
                    element.is_a(),
                    element.Name or f"{element.is_a()}_{element.id()}",
                    poly,
                    room_type,
                    get_room_name_original(element)
                ))

        # Doors and windows as boxes: from their opening where they fill one,
        # otherwise from their own cut. Neither is allowed to fail silently.
        box_counts = Counter()
        for element in box_elements:
            polygons, source = opening_box_polygons(
                element, processor, model, section_height)
            box_counts[source] += 1
            if source is None:
                missed[element.is_a()] += 1
                continue
            room_type = get_room_type(
                element, naming_conversion=context.get("naming_conversion"))
            for poly in polygons:
                level_polygons.append((
                    element.is_a(),
                    element.Name or f"{element.is_a()}_{element.id()}",
                    poly,
                    room_type,
                    get_room_name_original(element)
                ))

        if box_elements:
            print(f"  Opening boxes: {len(box_elements)} door/window(s): "
                  f"{box_counts['opening']} from their opening, "
                  f"{box_counts['element']} from the element itself (fallback), "
                  f"{box_counts[None]} not reaching the plane")
            for description, reason in processor.failed_elements:
                print(f"  ⚠️  Could not convert {description}: {reason}")
            del processor.failed_elements[:]

        # Spaces, from their footprint rather than a section
        space_failures = []
        for space in storey_spaces:
            polygon, reason = space_outline_polygon(
                space, space_settings, unit_correction=space_correction)
            if polygon is None:
                space_failures.append((space, reason))
                continue
            level_polygons.append((
                "IfcSpace",
                space.Name or f"Space_{space.id()}",
                polygon,
                get_room_type(space, naming_conversion=context.get("naming_conversion")),
                get_room_name_original(space)
            ))

        if storey_spaces:
            print(f"  Extracted {len(storey_spaces) - len(space_failures)} of "
                  f"{len(storey_spaces)} space outline(s)")
            report_room_names(level_polygons, context.get("naming_conversion"))
        for space, reason in space_failures:
            print(f"  ⚠️  No geometry for IfcSpace {space.id()} "
                  f"{space.Name or '(unnamed)'!r} [{space_representations(space)}]: {reason}")

        if missed:
            total_missed = sum(missed.values())
            breakdown = ", ".join(f"{n} {t}" for t, n in missed.most_common())
            print(f"  ⚠️  {total_missed} of {len(elements) + len(box_elements)} "
                  f"element(s) do not reach "
                  f"the {section_height:.2f}m plane: {breakdown}")

        if level_polygons:
            print(f"  Found {len(level_polygons)} intersections")

            stats = processor.engine.stats
            if stats["open_fragments"] or stats["unusable_rings"]:
                print(f"  ⚠️  Discarded section geometry on "
                      f"{stats['elements_affected']} element(s): "
                      f"{stats['open_fragments']} open fragment(s), "
                      f"{stats['unusable_rings']} unusable ring(s)")

            for formatter in context["formatters"]:
                formatter.process(name, storey_elements, level_polygons)
        else:
            print(f"  ⚠️  No intersections found for storey {name}")


def process_storeys_space_only(context):
    """
    Process floor plans using ONLY IfcSpace elements - OPTIMIZED space-only mode.

    Core workflow:
    1. Extract IfcSpace elements from each storey
    2. Get room types from Pset_SpaceCommon.Reference
    3. Apply naming conversion (if provided)
    4. Extract 2D geometry using optimized method (fast path + graph fallback)
    5. Output to CSV/images
    """

    model = ifcopenshell.open(context["ifc_path"])
    report_true_north(model, context)
    print("Loading IfcSpace elements only...")

    # Get configuration
    naming_conversion = context.get("naming_conversion", {})

    # Process each storey
    storeys = list(model.by_type("IfcBuildingStorey"))

    # A bad selection is a caller error, not an empty result: let it out so the
    # CLI can say so and exit non-zero.
    indices = resolve_storey_selection(storeys, context.get("storey_selection"))

    selected = [(index, storeys[index]) for index in indices]
    if len(selected) == len(storeys):
        print(f"Processing all {len(storeys)} storeys")
    else:
        print(f"Processing {len(selected)} of {len(storeys)} storeys: "
              f"{', '.join(str(index) for index in indices)}")

    # Validated and evaluated once per model, before any storey is cut.
    selection = build_element_selection(
        model, context.get("filter"), context.get("exclude_types"),
        context.get("exclude_names"))

    # Setup geometry settings ONCE (moved outside loop - OPTIMIZATION)
    settings = space_geometry_settings()
    # This path builds no meshes at all, so it is the only place the correction
    # can be applied for --space-only runs (#48).
    unit_correction = measure_unit_correction(model)

    for position, (idx, s0) in enumerate(selected, start=1):
        name = s0.Name or f"Level_{s0.id()}"

        print(f"\n{'─' * 66}")
        print(f"[{position}/{len(selected)}]  storey [{idx}] {name}")
        print(f"{'─' * 66}")

        # Get all spaces in this storey
        storey_elements = storey_decomposition(s0)
        spaces = selection.select([el for el in storey_elements if el.is_a("IfcSpace")])

        print(f"  Found {len(spaces)} IfcSpace elements")

        if not spaces:
            continue

        level_polygons = []
        failures = []

        # Room type no longer decides whether geometry is attempted. It used to:
        # a space with no room type was skipped before create_shape was called,
        # and since get_room_type_from_space needed Pset_SpaceCommon.Reference -
        # which not one space in the example file has - that discarded every
        # space in the model before geometry was ever tried.
        for space in progress(spaces, desc=f"Processing {name}", leave=False):
            polygon, reason = space_outline_polygon(
                space, settings, unit_correction=unit_correction)

            if polygon is None:
                failures.append((space, reason))
                continue

            level_polygons.append((
                "IfcSpace",
                space.Name or f"Space_{space.id()}",
                polygon,
                get_room_type_from_space(space, naming_conversion),
                get_room_name_original(space)
            ))

        print(f"  Extracted {len(level_polygons)} valid space polygons "
              f"({len(failures)} without geometry)")
        report_room_names(level_polygons, naming_conversion)

        # Name every space that produced nothing, with what it actually carries.
        # A bare "skipped" count reads like filtering rather than data loss.
        for space, reason in failures:
            print(f"  ⚠️  No geometry for IfcSpace {space.id()} "
                  f"{space.Name or '(unnamed)'!r} [{space_representations(space)}]: {reason}")

        if level_polygons:
            # Run formatters (CSV, images, etc.)
            for formatter in context["formatters"]:
                formatter.process(name, spaces, level_polygons)
