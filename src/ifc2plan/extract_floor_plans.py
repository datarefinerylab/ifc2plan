import argparse
import difflib
import glob
import sys
from pathlib import Path
import pandas as pd

from geometry_engine import ShapelyTrimeshEngine, SLOW_ELEMENT_SECONDS
from formatters import FloorPlanImageFormatter, FloorWKTFormatter
from ifc_processor import (
    default_filter,
    space_filter,
    process_storeys,
    process_storeys_space_only,
    print_ifc_overview,
    StoreySelectionError,
    ElementSelectionError,
)


def setup_formatters(context, selected_formatters):
    formatters = []

    for formatter_name in selected_formatters:
        if formatter_name == "image":
            formatters.append(FloorPlanImageFormatter(context))
        elif formatter_name == "wkt":
            formatters.append(FloorWKTFormatter(context))

    return formatters


class NamingConversionError(ValueError):
    """The --naming-conversion table cannot be used."""


def load_naming_conversion(csv_path):
    """
    Load the room-name table: first column the original name, second the English one.

    Raises NamingConversionError when it cannot be read. Carrying on without it
    would leave every room untranslated in an otherwise normal-looking run (#60).
    """
    path = Path(csv_path)
    if not path.is_file():
        message = f"--naming-conversion: no such file: {csv_path}"
        nearby = [p.name for p in path.parent.glob("*.csv")]
        close = difflib.get_close_matches(path.name, nearby, n=1)
        if close:
            message += f"\n   Did you mean {path.with_name(close[0])}?"
        raise NamingConversionError(message)

    try:
        df = pd.read_csv(path)
    except (OSError, ValueError) as exc:    # pandas' parser errors are ValueErrors
        raise NamingConversionError(
            f"--naming-conversion: could not read {csv_path}: {exc}") from exc
    if len(df.columns) < 2:
        raise NamingConversionError(
            f"--naming-conversion: {csv_path} needs two comma-separated columns, "
            f"original,english")
    return dict(zip(df.iloc[:, 0], df.iloc[:, 1]))


def print_run_plan(args, ifc_paths, selected_formatters):
    """
    Say what this run is about to do, before it does it.

    This replaces a banner that announced three optimisations that are always
    on and are not options - the most prominent thing on screen carried no
    information. These lines are all things the user chose and can change.
    """
    if len(ifc_paths) == 1:
        model = Path(ifc_paths[0]).name
    else:
        model = f"{len(ifc_paths)} files matching {args.ifc_paths!r}"

    storeys = "all" if args.storey is None else str(args.storey)
    elements = "IfcSpace only (rooms)" if args.space_only else "all element types"
    outputs = ", ".join(selected_formatters)
    if "image" in selected_formatters:
        outputs += f" ({args.style}"
        outputs += ", architectural + presentation)" if args.both else ")"

    print()
    print(f"  model      {model}")
    print(f"  storeys    {storeys}")
    print(f"  elements   {elements}")
    print(f"  writing    {outputs}")
    print(f"  cut at     {args.section_offset:g} m above each storey elevation")
    print(f"  output     {Path(args.output).absolute()}")


def print_written_files(written_files, output_root):
    """List everything the run produced, as paths relative to the output root."""
    print(f"\n{'─' * 66}")

    if not written_files:
        print("Finished, but nothing was written.")
        print("  Check the warnings above: the cutting plane may have missed the")
        print("  geometry, or the storey selection may have matched empty storeys.")
        return

    root = output_root.absolute()
    print(f"Finished - {len(written_files)} file(s) in {root}")
    for path in written_files:
        try:
            display = Path(path).absolute().relative_to(root)
        except ValueError:
            display = Path(path)
        print(f"  {display}")


def process_ifc_file(ifc_path, context):
    """Process a single IFC file"""
    print(f"\n{'═' * 66}")
    print(f"{ifc_path}")
    print(f"{'═' * 66}")

    ifc_path = Path(ifc_path)
    output_dir = Path(context["args"].output) / ifc_path.stem
    output_dir.mkdir(parents=True, exist_ok=True)

    # Update context for this file
    context["output_dir"] = output_dir
    context["ifc_path"] = ifc_path

    try:
        # Choose processing mode
        # Which mode is running is already stated in the run plan above.
        if context["args"].space_only:
            process_storeys_space_only(context)
        else:
            process_storeys(context)
    except (StoreySelectionError, ElementSelectionError):
        # The user asked for storeys that do not exist, or gave a --filter /
        # --exclude-* value that cannot be honoured. That is not a per-file
        # processing failure to log and move past - the whole run is wrong.
        raise
    except Exception as e:
        print(f"Error processing {ifc_path}: {e}")
        import traceback
        traceback.print_exc()


def main():
    """Main function with modernized argument parsing"""

    # The run log uses emoji and box-drawing characters. A Windows console's
    # code page (cp1252) cannot encode them and the first print would crash the
    # run; UTF-8 output is understood by every terminal this is run in.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(
        description="Extract 2D floor plans (PNG / WKT CSV) from IFC building models.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Start here:
  # 1. See what is in the model - storeys, their indices and elevations
  python src/ifc2plan/extract_floor_plans.py "examples/data/Shependomlaan/IFC Schependomlaan.ifc" --overview

  # 2. Cut one storey and look at it
  python src/ifc2plan/extract_floor_plans.py "examples/data/Shependomlaan/IFC Schependomlaan.ifc" \\
      -s 1 -f image wkt -o output

  # 3. Cut the whole building
  python src/ifc2plan/extract_floor_plans.py "examples/data/Shependomlaan/IFC Schependomlaan.ifc" \\
      -s all -f image wkt -o output

Selecting storeys (-s/--storey):
  -s 1            one storey, by index from --overview
  -s 0,2          several
  -s 1-3          an inclusive range
  -s begane       any storey whose name contains this text
  -s all          every storey (the default)

Rooms only, with English room names, coloured by function:
  python src/ifc2plan/extract_floor_plans.py "examples/data/Shependomlaan/IFC Schependomlaan.ifc" \\
      --space-only --naming-conversion naming_conversion.csv --style presentation -f image

Run this script by its path, as above - it is not installed as a command.
        """
    )

    parser.add_argument("ifc_paths", metavar="IFC_PATH",
                        help="IFC file, or a glob pattern matching several")

    common = parser.add_argument_group(
        "common options",
        "The four you normally touch.")
    common.add_argument("-o", "--output", default="output", metavar="DIR",
                        help="Where to write results (default: output). Each model "
                             "gets its own subdirectory.")
    common.add_argument("-s", "--storey", default=None, metavar="SPEC",
                        help="Which storeys to cut: an index (1), a list (0,2), a "
                             "range (1-3), part of a storey name (begane), or 'all'. "
                             "Default: all. Run --overview to see the choices.")
    common.add_argument("-f", "--formatter", nargs='+', default=["wkt"],
                        choices=["image", "wkt"], metavar="{image,wkt}",
                        help="What to write: 'image' for a PNG plan, 'wkt' for a CSV "
                             "of geometries, or both (default: wkt)")
    common.add_argument("--overview", action="store_true",
                        help="Print the model's storeys and element counts, then exit "
                             "without cutting anything")

    what = parser.add_argument_group(
        "what to extract",
        "Which elements end up in the plan, and where the cut is taken.")
    what.add_argument("--space-only", action="store_true",
                      help="Extract only IfcSpace elements - rooms, no walls")
    what.add_argument("--section-offset", type=float, default=1.5, metavar="METRES",
                      help="Height of the cutting plane above each storey's elevation, "
                           "in metres (default: 1.5, the conventional plan cut height). "
                           "Storeys whose geometry does not reach this plane fall back "
                           "to a height that does; the run reports when that happens.")
    what.add_argument("--naming-conversion", type=str, default=None, metavar="CSV",
                      help="CSV mapping room names to English. Format: original,english")
    what.add_argument("--filter", metavar="EXPR",
                      help="IfcOpenShell selector expression; only matching elements are "
                           "read, rooms included. Example: --filter \"IfcProduct, ! "
                           "IfcBuildingElementProxy\". An expression matching nothing is "
                           "an error.")
    what.add_argument("--exclude-types", nargs='+', default=None, metavar="TYPE",
                      help="Leave out these IFC classes, subtypes included "
                           "(e.g. IfcBuildingElementProxy). Applies to images and CSV")
    what.add_argument("--exclude-names", nargs='+', default=None, metavar="TEXT",
                      help="Leave out elements whose Name or ObjectType contains any of "
                           "these (case-insensitive), e.g. --exclude-names clash")

    what.add_argument("--opening-boxes", action="store_true",
                      help="Draw every door and window as a four-cornered box (a corner window as "
                           "one box per leg). Where one fills an "
                           "opening, the opening is cut and the door's own geometry is never "
                           "converted, which is much faster on detailed models; otherwise the "
                           "element is cut and boxed. Rows keep the door/window's type and name")

    look = parser.add_argument_group(
        "how the image looks",
        "Ignored unless -f includes 'image'.")
    look.add_argument("--style", choices=["architectural", "presentation"],
                      default="architectural",
                      help="architectural: how architects draw a plan - solid walls, framed "
                           "doors, room names (default). presentation: the same drawing with "
                           "rooms filled by function and a legend; wants --naming-conversion")
    look.add_argument("--both", action="store_true",
                      help="Write both styles for each storey, as <storey>_floor_plan_"
                           "architectural.png and <storey>_floor_plan_presentation.png")
    look.add_argument("--width", type=int, default=None, metavar="PX",
                      help="Image width in pixels. Give --width and --height for an exact "
                           "size (default: sized from the plan, long side 4000 px)")
    look.add_argument("--height", type=int, default=None, metavar="PX",
                      help="Image height in pixels (see --width)")

    speed = parser.add_argument_group(
        "speed and troubleshooting",
        "Reach for these on large models or when a run misbehaves.")
    speed.add_argument("--parallel", action="store_true",
                       help="Convert element geometry across multiple cores. Each worker "
                            "holds its own copy of the model, so the pool is sized against "
                            "available memory as well as core count")
    speed.add_argument("--slow-element-seconds", type=float, default=SLOW_ELEMENT_SECONDS,
                       help=f"Report any element taking longer than this to convert "
                            f"(default: {SLOW_ELEMENT_SECONDS})")

    args = parser.parse_args()
    for flag in ("width", "height"):
        if getattr(args, flag) is not None and getattr(args, flag) < 1:
            parser.error(f"--{flag} must be a positive number of pixels")

    # Handle overview mode - just show file info and exit
    if args.overview:
        ifc_paths = glob.glob(args.ifc_paths)
        if not ifc_paths:
            print(f"No IFC files found matching: {args.ifc_paths}")
            return 1

        for ifc_path in ifc_paths:
            print_ifc_overview(ifc_path)

        return 0  # Exit after showing overview

    # Load naming conversion if provided
    naming_conversion = {}
    if args.naming_conversion:
        try:
            naming_conversion = load_naming_conversion(args.naming_conversion)
        except NamingConversionError as exc:
            print(f"\n❌ {exc}")
            return 2
        print(f"Loaded {len(naming_conversion)} naming conversions")

    # Setup context
    context = {
        "args": args,
        "engine": ShapelyTrimeshEngine(),
        "filter_fn": space_filter() if args.space_only else default_filter(),
        "filter": args.filter,
        "exclude_types": args.exclude_types,
        "exclude_names": args.exclude_names,
        "style": args.style,
        "naming_conversion": naming_conversion,
        "both": args.both,
        "width": args.width,
        "height": args.height,
        "parallel": args.parallel,  # Opt-in parallel processing
        "storey_selection": args.storey,  # index / list / range / name / all
        "written_files": [],
        "section_offset": args.section_offset,
        "slow_seconds": args.slow_element_seconds,
        "opening_boxes": args.opening_boxes,
    }

    # Setup formatters
    if not args.formatter:
        selected_formatters = ["image", "wkt"]
    else:
        selected_formatters = args.formatter

    context["formatters"] = setup_formatters(context, selected_formatters)

    # Process IFC files
    ifc_paths = glob.glob(args.ifc_paths)
    if not ifc_paths:
        print(f"No IFC files found matching: {args.ifc_paths}")
        return 1

    print_run_plan(args, ifc_paths, selected_formatters)

    for ifc_path in ifc_paths:
        try:
            process_ifc_file(ifc_path, context)
        except (StoreySelectionError, ElementSelectionError) as exc:
            print(f"\n❌ {exc}")
            return 2

    print_written_files(context["written_files"], Path(args.output))
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
