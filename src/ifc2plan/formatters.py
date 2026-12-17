import math
from functools import lru_cache
from collections import OrderedDict, namedtuple
from typing import List, Tuple

import matplotlib
import numpy as np
import pandas as pd
import shapely
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.patches import PathPatch, Polygon as MplPolygon, Rectangle
from matplotlib.path import Path
from shapely.geometry import Polygon, MultiPolygon, box
from shapely.geometry.polygon import orient
from shapely import to_wkt, from_wkt, set_precision

import ifcopenshell.ifcopenshell_wrapper as ifc_wrapper

from geometry_engine import create_geometry_engine

# WKT is serialised at 6 decimal places - to_wkt's default, and micron
# resolution on a model in metres. Both halves of #43 hang off this one number,
# so it is written once and the grid is derived from it.
WKT_DECIMALS = 6
WKT_GRID = 10 ** -WKT_DECIMALS


class Formatter:
    """Base class for formatters (headless)"""

    def __init__(self, context):
        self.context = context
        self.engine = context.get('engine', create_geometry_engine())

    def process(self, name: str, elements: list, polygons: List[Polygon]):
        """Process a floor level - to be implemented by subclasses"""
        raise NotImplementedError()

    def record_output(self, path, detail=""):
        """
        Note a written file and report it as one short line.

        The run collects these so it can list everything it produced at the
        end; mid-run the absolute path was the longest line on screen and the
        list of them was scattered between storeys.
        """
        self.context.setdefault("written_files", []).append(path)
        print(f"  → {path.name}{detail}")


# ── Drawing styles ───────────────────────────────────────────────────────────
#
# Two styles, both drawn the way architects draw a plan. `architectural` is
# line work only; `presentation` is the same drawing with each room filled by the
# function family of its type.

STYLES = ("architectural", "presentation")

INK = "#1a1a1a"          # cut structure, labels, title, scale bar
ELEMENT_LINE = "#6b6b6b"  # everything that is drawn but not cut
ROOM_LINE = "#c8c8c8"     # room outlines (hairline)
HATCH_LINE = "#9a9a9a"

# A family is how a room is used. The fills were validated as a set (colour-blind
# and normal vision, every pair) - do not add a hue without re-validating.
Family = namedtuple("Family", "label fill hatch")

FAMILIES = OrderedDict([
    ("wet",         Family("Wet rooms", "#5197e6", False)),
    ("day",         Family("Day / living", "#f5b833", False)),
    ("sleeping",    Family("Sleeping", "#f199bd", False)),
    ("outdoor",     Family("Outdoor", "#33a145", False)),
    ("circulation", Family("Circulation", "#e2e2e2", False)),
    ("service",     Family("Service & storage", "#ffffff", True)),
    ("unmapped",    Family("Unclassified", None, False)),  # outline only: never hides a room under it
])


def _family_table(**families):
    return {room_type: family
            for family, room_types in families.items()
            for room_type in room_types.split(",")}


# Room type (as the naming conversion translates it, lower case) -> family.
# The single place that decides which room is drawn in which colour.
ROOM_FAMILY_BY_TYPE = _family_table(
    wet="bathroom,toilet,shower,wc,washroom",
    day="livingroom,living room,kitchen,study,study room,dining,shops,stores,office",
    sleeping="bedroom",
    outdoor="balcony,terrace,patio,outside,inner courtyard,indoor garden",
    circulation="corridor,entrance,entrance hall,hall,traffic room,circulation,"
                "staircase,elevator,elevator hall,gallery,general",
    service="storage,bike storage,bikes,scooters,scootmobiles,service room,serviceroom,"
            "server room,serverroom,shaft,elevator shaft,wtw,esco,"
            "central energy recovery airflow,cera,walk-in",
)


def room_family(room_type):
    """Family key of a room type; anything unknown or untranslated is 'unmapped'."""
    if not room_type:
        return "unmapped"
    return ROOM_FAMILY_BY_TYPE.get(str(room_type).strip().lower(), "unmapped")


POCHE_TYPES = frozenset({"IfcWall", "IfcWallStandardCase", "IfcColumn", "IfcCurtainWall"})
OPENING_TYPES = frozenset({"IfcDoor", "IfcWindow"})


@lru_cache(maxsize=None)
def _type_and_ancestors(type_name):
    """The entity name plus every supertype, from whichever schema knows it."""
    names = {type_name}
    for schema_name in ("IFC4", "IFC2X3"):
        try:
            declaration = ifc_wrapper.schema_by_name(schema_name).declaration_by_name(type_name)
        except Exception:
            continue
        while declaration is not None:
            names.add(declaration.name())
            declaration = declaration.supertype() if hasattr(declaration, "supertype") else None
        break
    return frozenset(names)


def element_category(type_name):
    """room / poche / opening / other, subtypes included (IfcWallElementedCase is a wall)."""
    ancestors = _type_and_ancestors(type_name)
    if "IfcSpace" in ancestors:
        return "room"
    if ancestors & POCHE_TYPES:
        return "poche"
    if ancestors & OPENING_TYPES:
        return "opening"
    return "other"


def north_angle_degrees(true_north):
    """
    Clockwise angle from the top of the page to north.

    `true_north` is the model's TrueNorth direction (x, y) in plan coordinates,
    or None when the model has none - then +Y is north and the arrow points up.
    """
    if true_north is None:
        return 0.0
    x, y = true_north
    return math.degrees(math.atan2(x, y))


def _nice_length(limit):
    """The largest round length (metres) that is at most `limit`."""
    best = 0.5
    for power in (0.1, 1, 10, 100):
        for step in (1, 2, 5):
            value = step * power
            if value <= limit:
                best = value
    return best


def _flatten(poly):
    if poly is None or poly.is_empty:
        return []
    if isinstance(poly, Polygon):
        return [poly]
    if isinstance(poly, MultiPolygon):
        return [p for p in poly.geoms if not p.is_empty]
    return [p for p in getattr(poly, "geoms", []) if isinstance(p, Polygon) and not p.is_empty]


def _compound_path(polygons):
    """
    One matplotlib Path for many polygons, holes included.

    Rings are oriented (exterior counter-clockwise, holes clockwise) so the
    non-zero fill rule leaves holes empty and merges overlaps.
    """
    vertices, codes = [], []
    for poly in polygons:
        poly = orient(poly, 1.0)
        for ring in [poly.exterior, *poly.interiors]:
            xy = np.asarray(ring.coords)[:, :2]
            vertices.append(xy)
            codes.extend([Path.MOVETO] + [Path.LINETO] * (len(xy) - 2) + [Path.CLOSEPOLY])
    if not vertices:
        return None
    return Path(np.concatenate(vertices), codes)


class FloorPlanImageFormatter(Formatter):
    """Draw floor plans as PNG images (headless, matplotlib's Agg backend)."""

    DPI = 300
    AUTO_LONG_SIDE = 4000

    def __init__(self, context):
        super().__init__(context)
        style = context.get('style', 'architectural')
        if style not in STYLES:
            raise ValueError(f"unknown style {style!r}; choose from {', '.join(STYLES)}")
        self.style = style
        self.last_render = {}

        if (style == 'presentation' or context.get('both')) and not context.get('naming_conversion'):
            print("  ⚠️  The presentation style colours rooms by function, which needs "
                  "translated room names; without a naming conversion most rooms will "
                  "be unclassified. Try --naming-conversion naming_conversion.csv")

    # ── entry point ──────────────────────────────────────────────────────────

    def process(self, name: str, elements: list, polygons: List[Tuple[str, str, Polygon, str]]):
        """Draw one storey in the chosen style, or in both when --both is given."""
        if not polygons:
            print(f"No polygons for level {name}")
            return

        if self.context.get('both', False):
            for style in STYLES:
                self._render(name, polygons, style, f"_floor_plan_{style}", self.context)
        else:
            self._render(name, polygons, self.style, "_floor_plan", self.context)

    # ── layout ───────────────────────────────────────────────────────────────
    #
    # Everything is laid out in pixels of the final image, in units of u = 1% of
    # its long side, so the same drawing scales to any --width/--height.

    @staticmethod
    def _plan_extent(polygons):
        bounds = [row[2].bounds for row in polygons if row[2] is not None and not row[2].is_empty]
        if not bounds:
            return 0.0, 0.0, 1.0, 1.0
        arr = np.array(bounds)
        return arr[:, 0].min(), arr[:, 1].min(), arr[:, 2].max(), arr[:, 3].max()

    @staticmethod
    def _frame(width, height, legend):
        """Pixel rectangle available to the plan, and the unit u."""
        u = max(width, height) / 100.0
        left = 4 * u
        right = width - 4 * u - (26 * u if legend else 0)
        top = 9 * u
        bottom = height - 12 * u
        return u, left, top, right, bottom

    def _canvas_size(self, dx, dy, legend):
        """(width, height) in pixels: as requested, else from the plan's aspect."""
        want_w = self.context.get('width')
        want_h = self.context.get('height')
        if want_w and want_h:
            return int(want_w), int(want_h)

        long_side = self.AUTO_LONG_SIDE
        u = long_side / 100.0
        extra_w = 8 * u + (26 * u if legend else 0)
        extra_h = 21 * u
        k = min((long_side - extra_w) / dx, (long_side - extra_h) / dy)
        width = int(round(dx * k + extra_w))
        height = int(round(dy * k + extra_h))

        # One side given: keep the plan's aspect for the other.
        if want_w:
            return int(want_w), max(1, int(round(height * want_w / width)))
        if want_h:
            return max(1, int(round(width * want_h / height))), int(want_h)
        return width, height

    # ── rendering ────────────────────────────────────────────────────────────

    def _render(self, name, polygons, style, file_stem, context):
        presentation = style == 'presentation'
        min_x, min_y, max_x, max_y = self._plan_extent(polygons)
        dx, dy = max(max_x - min_x, 1e-6), max(max_y - min_y, 1e-6)

        groups = {"room": [], "poche": [], "opening": [], "other": []}
        for row in polygons:
            elem_type, poly = row[0], row[2]
            parts = _flatten(poly)
            if parts:
                groups[element_category(elem_type)].append((row, parts))

        families_present = []
        if presentation:
            seen = {room_family(row[3]) for row, _ in groups["room"]}
            families_present = [key for key in FAMILIES if key in seen]
        legend = bool(families_present)

        width, height = self._canvas_size(dx, dy, legend)
        u, left, top, right, bottom = self._frame(width, height, legend)
        k = min((right - left) / dx, (bottom - top) / dy)      # pixels per metre
        pcx, pcy = (left + right) / 2, (top + bottom) / 2         # plan centre, pixels
        xc, yc = (min_x + max_x) / 2, (min_y + max_y) / 2

        dpi = self.DPI
        pt = lambda px: px * 72.0 / dpi                           # noqa: E731
        line_scale = min(1.5, max(0.4, max(width, height) / 4000.0))

        # Older matplotlib (3.9.4, the Python 3.9 pin) truncates inches * dpi where newer
        # rounds, and 1001 / 300 * 300 is 1000.999…; a sliver of a pixel suits both.
        figsize = ((width + 1e-6) / dpi, (height + 1e-6) / dpi)
        fig = Figure(figsize=figsize, dpi=dpi, facecolor='white')
        canvas = FigureCanvasAgg(fig)

        # Data axes: fills the whole image, so data -> pixel is a plain scale.
        ax = fig.add_axes([0, 0, 1, 1])
        ax.set_axis_off()
        ax.set_xlim(xc - pcx / k, xc + (width - pcx) / k)
        ax.set_ylim(yc - (height - pcy) / k, yc + pcy / k)
        # Overlay axes in pixel coordinates (y down) for title, scale bar, legend.
        ov = fig.add_axes([0, 0, 1, 1], facecolor='none')
        ov.set_axis_off()
        ov.set_xlim(0, width)
        ov.set_ylim(height, 0)
        ov.set_zorder(10)

        def patch(path, **kw):
            if path is not None:
                ax.add_patch(PathPatch(path, **kw))

        def path_of(entries):
            return _compound_path([p for _, parts in entries for p in parts])

        hair = 0.3 * line_scale  # hairline, in points
        # Rooms: white (architectural) or family fill (presentation), under all else.
        # Rooms nest (a dwelling's outline contains its bedrooms), so the largest
        # are laid down first and the smaller ones drawn over them.
        hatch_style = {"hatch.linewidth": 0.6 * line_scale}
        for row, parts in sorted(groups["room"], key=lambda e: -sum(p.area for p in e[1])):
            family = FAMILIES[room_family(row[3]) if presentation else "unmapped"]
            path = _compound_path(parts)
            if family.hatch:
                patch(path, facecolor='white', edgecolor=HATCH_LINE, linewidth=0,
                      hatch='////', zorder=1)
            elif family.fill is not None:
                patch(path, facecolor=family.fill, edgecolor='none', linewidth=0, zorder=1)
            patch(path, facecolor='none', edgecolor=ROOM_LINE, linewidth=hair, zorder=1)

        patch(path_of(groups["other"]), facecolor='none', edgecolor=ELEMENT_LINE,
              linewidth=0.5 * line_scale, zorder=2)
        patch(path_of(groups["poche"]), facecolor=INK, edgecolor=INK,
              linewidth=0.3 * line_scale, zorder=3)
        patch(path_of(groups["opening"]), facecolor='white', edgecolor=INK,
              linewidth=0.6 * line_scale, zorder=4)

        # Room labels
        # Walls and doors block a label as areas; other linework (furniture, stairs,
        # railings) as lines - a slab's area would otherwise block every label.
        obstacles = [p for key in ("poche", "opening") for _, parts in groups[key] for p in parts]
        obstacles += [p.boundary for _, parts in groups["other"] for p in parts]
        self._draw_labels(fig, canvas, ax, groups["room"], obstacles, k, u, pt)

        # Title, scale bar, north arrow, legend
        ov.text(left, 4 * u, name, fontsize=pt(1.6 * u), color=INK, ha='left', va='top')
        self._draw_scale_bar(ov, left, height - 4 * u - 5 * u, k, dx, u, pt, line_scale)
        angle = north_angle_degrees(context.get('true_north'))
        self._draw_north_arrow(ov, right - 4 * u, height - 8 * u, u, pt, angle)
        if legend:
            self._draw_legend(ov, width - 4 * u - 22 * u, top, families_present, u, pt, line_scale)

        self.last_render.update(style=style, families=families_present,
                                north_angle=angle, size=(width, height))

        output_path = context["output_dir"] / f"{name}{file_stem}.png"
        with matplotlib.rc_context(hatch_style):
            fig.savefig(output_path, dpi=dpi, facecolor='white', edgecolor='none')
        self.record_output(output_path, f"   ({style} floor plan, {width}x{height} px)")

    # ── labels ───────────────────────────────────────────────────────────────

    @staticmethod
    def _label_text(row):
        """The room's translated type, or its original name when untranslated."""
        room_type = (row[3] or "").strip()
        original = (row[4] if len(row) > 4 else "") or ""
        if not room_type or room_type.lower() == "not defined" or room_type.startswith("remaining_"):
            room_type = original.strip()
        return room_type[:1].upper() + room_type[1:]

    def _draw_labels(self, fig, canvas, ax, rooms, obstacles, k, u, pt):
        """
        Name each room at its representative point - and only where the name fits.

        The text is measured as rendered, converted to plan coordinates and has to
        lie wholly inside its room, clear of walls and doors and of every label
        already placed. A name that does not fit is left off, never squeezed in.

        Spaces with no function family may be area zones lying over the real rooms
        (VG, GBO), so they go last and never print over a classified room (#62).
        """
        self.last_render = {"labelled": [], "skipped": []}
        renderer = canvas.get_renderer()
        to_data = ax.transData.inverted()
        tree = shapely.STRtree(obstacles) if obstacles else None
        font_px = min(1.1 * u, max(0.55 * u, 0.28 * k))
        pad = 0.15 * font_px / k
        placed = []

        entries = [(row, parts) for row, parts in rooms if self._label_text(row)]
        def unclassified(row):
            return room_family(row[3]) == "unmapped"

        classified = [p for row, parts in rooms if not unclassified(row) for p in parts]
        room_tree = shapely.STRtree(classified) if classified else None
        # Classified rooms first, and big ones before small.
        entries.sort(key=lambda e: (unclassified(e[0]), -sum(p.area for p in e[1])))
        for row, parts in entries:
            text = self._label_text(row)
            poly = max(parts, key=lambda p: p.area)
            anchor = poly.representative_point()
            blockers = [t for t in (tree, room_tree if unclassified(row) else None)
                        if t is not None]
            candidates = [text]
            if " " in text.strip():
                words = text.split()
                half = max(range(1, len(words)),
                           key=lambda i: -abs(len(" ".join(words[:i])) - len(" ".join(words[i:]))))
                candidates.append(" ".join(words[:half]) + "\n" + " ".join(words[half:]))
            for candidate in candidates:
                artist = ax.text(anchor.x, anchor.y, candidate, fontsize=pt(font_px), color=INK,
                                 ha='center', va='center', multialignment='center',
                                 linespacing=1.1, zorder=6)
                bb = artist.get_window_extent(renderer)
                (x0, y0), (x1, y1) = to_data.transform([(bb.x0, bb.y0), (bb.x1, bb.y1)])
                label_box = box(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
                padded = label_box.buffer(pad, join_style=2)
                fits = (poly.contains(padded)
                        and not any(padded.intersects(other) for other in placed)
                        and not any(len(t.query(padded, predicate='intersects')) for t in blockers))
                if fits:
                    placed.append(padded)
                    self.last_render["labelled"].append((text, label_box))
                    break
                artist.remove()
            else:
                self.last_render["skipped"].append(text)

    # ── annotations ──────────────────────────────────────────────────────────

    def _draw_scale_bar(self, ov, x0, y0, k, plan_width, u, pt, line_scale):
        length = _nice_length(plan_width / 4.0)
        segments, seg_px, bar_h = 4, length * k / 4.0, 1.0 * u
        for i in range(segments):
            ov.add_patch(Rectangle((x0 + i * seg_px, y0), seg_px, bar_h,
                                   facecolor=INK if i % 2 == 0 else 'white',
                                   edgecolor=INK, linewidth=0.6 * line_scale))
        for fraction, label in ((0, "0"), (0.5, f"{length / 2:g}"), (1, f"{length:g} m")):
            ov.text(x0 + fraction * length * k, y0 + bar_h + 0.5 * u, label, fontsize=pt(1.1 * u),
                    color=INK, ha='center', va='top')

    @staticmethod
    def _north_arrow_points(cx, cy, length, angle_degrees):
        """
        Corner points of the north arrow, in pixel coordinates (y down).

        Returns (tip, left, notch, right, direction): a kite whose tip lies
        `length / 2` from the centre along the north direction, which is the
        page's up direction turned `angle_degrees` clockwise.
        """
        a = math.radians(angle_degrees)
        d = np.array([math.sin(a), -math.cos(a)])      # north, in pixels
        n = np.array([-d[1], d[0]])                    # across the arrow
        c = np.array([cx, cy], dtype=float)
        tip = c + d * length / 2
        tail = c - d * length / 2
        left = tail + n * length * 0.22
        right = tail - n * length * 0.22
        notch = c - d * length * 0.22
        return tip, left, notch, right, d

    def _draw_north_arrow(self, ov, cx, cy, u, pt, angle_degrees):
        tip, left, notch, right, d = self._north_arrow_points(cx, cy, 5 * u, angle_degrees)
        ov.add_patch(MplPolygon([tip, left, notch], closed=True, facecolor=INK,
                                edgecolor=INK, linewidth=0.6))
        ov.add_patch(MplPolygon([tip, notch, right], closed=True, facecolor='white',
                                edgecolor=INK, linewidth=0.6))
        label = tip + d * 1.5 * u
        ov.text(label[0], label[1], "N", fontsize=pt(1.4 * u), color=INK, ha='center', va='center')

    def _draw_legend(self, ov, x, y, families, u, pt, line_scale):
        for row, key in enumerate(families):
            family = FAMILIES[key]
            top = y + row * 2.6 * u
            swatch = Rectangle((x, top), 3.2 * u, 1.9 * u, facecolor=family.fill or "white",
                               edgecolor=ROOM_LINE if not family.hatch else HATCH_LINE,
                               linewidth=0.5 * line_scale)
            ov.add_patch(swatch)
            if family.hatch:
                ov.add_patch(Rectangle((x, top), 3.2 * u, 1.9 * u, facecolor='none',
                                       edgecolor=HATCH_LINE, linewidth=0, hatch='////'))
            ov.text(x + 4.4 * u, top + 0.95 * u, family.label, fontsize=pt(1.3 * u),
                    color=INK, ha='left', va='center')



def wkt_for_output(poly):
    """
    Serialise a polygon to WKT, checking the text we are about to write (#43).

    `to_wkt` rounds coordinates to WKT_DECIMALS as it writes. That rounding used
    to happen after every validity check in the pipeline, on a geometry nothing
    had looked at: a polygon with detail finer than the grid could pass
    `space_outline_polygon`'s is_valid check, then have rounding fold its ring
    through itself on the way to disk. The run log said "100% valid" and the CSV
    held a self-intersecting polygon - 1 row in ~214,000 on real client data.

    So the rounded text is parsed back and checked here, and only a polygon that
    rounding actually breaks is repaired - with GEOS's precision reducer, which
    fixes the topology it disturbs instead of emitting the damage. Rewriting
    every row through the reducer would work too, but it renumbers rings that
    were fine (a wall at `((0 0, 6 0, ...))` comes back as `((0 0.3, 6 0.3,
    ...))`), and churning 200,000 correct rows to fix one is not a trade this
    output should make: consumers diff these files.

    A polygon the reducer empties is below output resolution entirely. Its
    original rounding is kept rather than dropping the row, since losing
    geometry outright is worse than writing a degenerate ring downstream can
    still see.
    """
    wkt = to_wkt(poly, rounding_precision=WKT_DECIMALS)
    if from_wkt(wkt).is_valid:
        return wkt

    snapped = set_precision(poly, grid_size=WKT_GRID)
    if snapped.is_empty or not snapped.is_valid:
        return wkt
    return to_wkt(snapped, rounding_precision=WKT_DECIMALS)


class FloorWKTFormatter(Formatter):
    """Export floor plans as WKT (Well-Known Text) CSV files"""

    def process(self, name: str, elements: list, polygons: List[Tuple[str, str, Polygon, str]]):
        """Export polygons as WKT with room type information"""

        data = {"type": [], "name": [], "room_type": [],
                "room_type_original": [], "geometry": []}

        for row in polygons:
            # room_type_original is optional so older callers passing a 4-tuple
            # still work; it carries the untranslated room name, which is the only
            # record of rooms missing from the naming conversion.
            elem_type, elem_name, poly, room_type = row[:4]
            room_type_original = row[4] if len(row) > 4 else ""

            if poly is None or poly.is_empty:
                continue

            wkt = wkt_for_output(poly)
            data["geometry"].append(wkt)
            data["type"].append(elem_type)
            data["name"].append(elem_name)
            data["room_type"].append(room_type)
            data["room_type_original"].append(room_type_original)

        if data["type"]:
            df = pd.DataFrame(data)
            output_path = self.context["output_dir"] / f"{name}_floor_plan.csv"
            df.to_csv(output_path, index=False)
            self.record_output(output_path, f"   ({len(data['type'])} geometries)")
