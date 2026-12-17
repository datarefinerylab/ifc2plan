# ifc2plan

[![tests](https://github.com/datarefinerylab/ifc2plan/actions/workflows/tests.yml/badge.svg)](https://github.com/datarefinerylab/ifc2plan/actions/workflows/tests.yml)
[![Python 3.9+](https://img.shields.io/badge/python-3.9+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

**Turn an IFC building model into 2D floor plans — as images you can look at, or as data
you can analyze.**

For each storey of a model, ifc2plan cuts a horizontal section through the building and
writes:

- a **floor plan image** (PNG), in one of two drawing styles (architectural, or presentation with rooms colored by function)
- a **CSV table**, one row per wall, door, room and so on, with its outline as geometry you can measure, count, or load into other tools

<p align="center">
  <a href="assets/presentation.png">
    <img src="assets/presentation.png" width="620"
         alt="Floor plan of the ground floor of the bundled example model, with rooms colored by type">
  </a>
</p>

<p align="center"><em>The ground floor of the example building included in this
repository — produced by step 4 below, unedited. Click it for full size.</em></p>

## Contents

- [Install](#install)
- [Run it](#run-it)
- [Options](#options)
- [What you get](#what-you-get)
- [Room names](#room-names)
- [Drawing styles](#drawing-styles)
- [Troubleshooting](#troubleshooting)
- [If a run is slow](#if-a-run-is-slow)
- [License](#license)
- [Origin](#origin)

## Install

You need **Python 3.9 or newer**.

```bash
git clone https://github.com/datarefinerylab/ifc2plan.git
cd ifc2plan
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

On Windows, use `.venv\Scripts\activate` instead of `source .venv/bin/activate`.

## Run it

Run the commands below from the `ifc2plan` folder, keeping the script's path —
`src/ifc2plan/extract_floor_plans.py` — exactly as written. An example building is
included, so you can copy these lines as they are.

**1. Look inside the file first.** This takes a second and costs nothing: it lists the
storeys and how many elements each one has, and tells you the storey numbers you'll need.

```bash
python src/ifc2plan/extract_floor_plans.py "examples/data/Shependomlaan/IFC Schependomlaan.ifc" --overview
```

**2. Export the table, no image.** CSV is the default output, so this is the shortest
useful command there is — just a storey and a file to translate room names with. Every
wall, door, and room comes out as one row, with its outline as WKT geometry.

```bash
python src/ifc2plan/extract_floor_plans.py "examples/data/Shependomlaan/IFC Schependomlaan.ifc" \
  --storey 1 --naming-conversion naming_conversion.csv
```

**3. Draw one floor plan.** Storey `1` is the ground floor of this building — step 1 told
you that.

```bash
python src/ifc2plan/extract_floor_plans.py "examples/data/Shependomlaan/IFC Schependomlaan.ifc" \
  --storey 1 --formatter image
```

**4. Draw it with rooms colored by function, and get the data too.** This is the drawing at
the top of this page — image and CSV together, in one run.

```bash
python src/ifc2plan/extract_floor_plans.py "examples/data/Shependomlaan/IFC Schependomlaan.ifc" \
  --storey 1 --formatter image wkt --style presentation \
  --naming-conversion naming_conversion.csv
```

Results appear in `output/IFC Schependomlaan/`.

To use your own model, put its path in place of the example. **Start with `--overview`,
then one storey** — a whole building takes a while, and there is no point waiting for it
until you know the settings are right. Leave `--storey` off to do every storey.

`--storey` takes more than one value, so you rarely have to run the command twice:

| Value | Selects |
|-------|---------|
| `1` | just that storey |
| `0,2` | those two |
| `1-3` | storeys 1, 2 and 3 |
| `begane` | every storey whose name contains "begane" — copy it off the `--overview` list |
| `all` | the whole building (same as leaving it off) |

If you mistype it, the command stops and prints the storeys the model actually has, so
you can fix the line without going back to `--overview`.

> **Why the long path?** Imports inside the script are written to work only when it runs
> as `src/ifc2plan/extract_floor_plans.py`. Shortening it to `python extract_floor_plans.py`
> fails with `can't open file` or `ModuleNotFoundError` unless you first move into that
> folder yourself.

## Options

The four most useful ones, up top; everything else follows.

| Option | What it does | Default |
|--------|--------------|---------|
| `--overview` | List storeys and element counts, then stop | off |
| `--storey` | Which storeys to draw — see the table above | all storeys |
| `--formatter` | What to write: `image`, `wkt`, or both (`--formatter image wkt`) | `wkt` |
| `--output` | Folder to write into | `output` |

<details>
<summary>What to extract</summary>

| Option | What it does | Default |
|--------|--------------|---------|
| `--space-only` | Draw only the rooms, leaving out walls, doors, and everything else | off |
| `--section-offset` | How high above each floor to cut, in meters | `1.5` |
| `--naming-conversion` | CSV that translates room names — see [Room names](#room-names) | none |
| `--filter` | An IfcOpenShell filter expression; only matching elements are read, rooms included. For example `--filter "IfcProduct, ! IfcBuildingElementProxy"`. An expression that matches nothing stops the run | none |
| `--exclude-types` | Leave out these IFC classes and their subtypes, e.g. `--exclude-types IfcBuildingElementProxy IfcFurnishingElement`. A class the model's schema doesn't have stops the run | none |
| `--exclude-names` | Leave out elements whose name contains any of these words (case-insensitive), e.g. `--exclude-names clash`. Also checks the element's `ObjectType` | none |
| `--opening-boxes` | Draw every door and window as a simple box, taken from the wall opening it fills (fast), or from a box around its own cut if it fills none. See [If a run is slow](#if-a-run-is-slow) | off |

</details>

<details>
<summary>How the image looks (ignored unless <code>--formatter</code> includes <code>image</code>)</summary>

| Option | What it does | Default |
|--------|--------------|---------|
| `--style` | Look of the drawing: `architectural` or `presentation` (rooms colored by function, with a legend; needs `--naming-conversion`) | `architectural` |
| `--both` | Write both styles for each storey, suffixed `_architectural` and `_presentation` | off |
| `--width`, `--height` | Exact image size in pixels (give both). Without them the size follows the plan's shape, long side 4000 px | automatic |

</details>

<details>
<summary>Speed and troubleshooting, for large models</summary>

| Option | What it does | Default |
|--------|--------------|---------|
| `--parallel` | Use several processor cores at once | off |
| `--slow-element-seconds` | Report any element that takes longer than this to convert | `5.0` |

</details>

## What you get

Files are named after the storey as the model names it, inside a folder named after the
model. Running example 4 above gives you:

```
output/
└── IFC Schependomlaan/
    ├── 00 begane grond_floor_plan.png   # the drawing
    └── 00 begane grond_floor_plan.csv   # the data
```

With `--both` you get two drawings per storey instead of one, marked `_architectural` and `_presentation`:

```
    ├── 00 begane grond_floor_plan_architectural.png
    └── 00 begane grond_floor_plan_presentation.png
```

Each row of the CSV is one element, with these columns:

| Column | Meaning |
|--------|---------|
| `type` | What it is in the model — `IfcWall`, `IfcSpace`, `IfcDoor`, … |
| `name` | The element's name from the model |
| `room_type` | The tidied, translated room type |
| `room_type_original` | The room name exactly as the model spells it, so rooms you haven't translated are still identifiable |
| `geometry` | The outline itself, as WKT — a text format that QGIS, PostGIS, Shapely, and R can all read directly |

## Room names

Models often name rooms in the local language. Give ifc2plan a two-column CSV and it will
translate them, which is also what lets it color rooms by type. `naming_conversion.csv`
in this repository is a Dutch → English starting point — a few rows from it:

```csv
original,english
badkamer,bathroom
slaapkamer,bedroom
woonkamer,livingroom
gang,corridor
berging,storage
balkon,balcony
trappenhuis,staircase
```

Add your own rows in the same format. Matching ignores capitals. Rooms with no matching
row still appear in the output: their `room_type` starts with `remaining_`, and their name as
the model spells it is in `room_type_original`. Each storey reports which names are missing:

```
  Room names: 25 of 29 recognised; not in the naming conversion: mk (3), overloop (1)
```

One table can serve several projects, so add the missing rows to it rather than starting a new one.

## Drawing styles

Plans are drawn the way architects draw them: white paper, no axes or grid, cut walls and
columns as solid black *poché*, doors and windows as framed gaps in it, and each room named
in place. Names that do not fit inside their room are left off rather than squeezed in.
Every drawing carries the storey name, a scale bar and a north arrow that follows the
model's `TrueNorth` (so it points up only when the plan's +Y really is north).

| `--style` | Looks like |
|-----------|------------|
| `architectural` *(default)* | Line work only: poché walls, framed doors and windows, thin grey outlines for furniture, stairs and railings, room names |
| `presentation` | The same drawing with rooms filled by function — wet, day / living, sleeping, outdoor, circulation, service (hatched) — and a legend. Needs `--naming-conversion` to know what each room is |

Use `--both` to write both styles for every storey.

**Architectural** — the default.
![Architectural floor plan example](assets/architectural.png)

**Presentation** — rooms filled by function, with a legend.
![Presentation floor plan example](assets/presentation.png)

Both are the ground floor of the bundled model:
`--storey 1 --naming-conversion naming_conversion.csv`, with `--style presentation` for the second.

## Troubleshooting

**`can't open file 'extract_floor_plans.py'` or `ModuleNotFoundError`**
Keep the script's path exactly as shown: `python src/ifc2plan/extract_floor_plans.py`, run from the `ifc2plan` folder.

**No images came out**
Add `--formatter image`. On its own, the tool writes CSV only.

**No floor plans at all**
The model needs `IfcBuildingStorey` elements — `--overview` will show you whether it has any.

**Rooms aren't colored**
You need `--style presentation` *and* `--naming-conversion`, and the room names in the model
have to match rows in your CSV (the `Room names:` line lists those that don't).
Rooms whose type is not in a function family stay white and are listed as "Unclassified" in the legend.

**Grey squares or quarter-circles that aren't part of the building**
Some models contain coordination volumes (clash volumes, door-swing objects) stored as
`IfcBuildingElementProxy`. Nothing but their name tells them apart from real objects, so
exclude them by name: `--exclude-names clash`. To drop every proxy instead, use
`--exclude-types IfcBuildingElementProxy`. Each storey reports what was removed:

```
  excluded 97 element(s): 88 name~'clash', 9 IfcBuildingElementProxy
```

If a term matches nothing anywhere in the model the run warns you, so a misspelt word
doesn't pass for a filter that worked.

**It says some conversions failed**
The run keeps going regardless — a failed element is left out of that floor plan and the
rest are still drawn. It also tells you what it dropped and why:

```
   ❌ Why 4 conversion(s) failed:
          4  no Body representation (Axis only)
             e.g. IfcWall #1001928 'dakopstand'
```

`no Body representation` is the usual answer, and it is a property of the model rather
than a problem with the tool: the element was drawn as a centerline only, with no solid
shape attached, so there is nothing for a floor plan to cut through.

**It ran out of memory**
A model takes roughly six times its file size in memory, so a 200 MB file wants about
1.2 GB. Do one storey at a time with `--storey`. `--parallel` is
faster but holds one copy of the model per core, so it needs more memory, not less.

**It's taking forever** — see below.

## If a run is slow

Almost always, a handful of elements are responsible. On one real storey, **4 elements out
of 669 took 99% of the time** — over half an hour between them.

ifc2plan names them as it goes and lists them at the end of each storey:

```
   ⏱  4 slow element(s), 309s total:
        157.8s  IfcCovering #462475 '47_GM_waterslag' (26,011 faces)
         86.5s  IfcCovering #504259 '47_GM_waterslag' (26,011 faces)
```

Skip them with `--exclude-names` (a piece of the name, e.g. `--exclude-names waterslag`) or
`--exclude-types` (an IFC class, e.g. `--exclude-types IfcCovering`). On the storey above,
leaving out those four cut the drawing step from **162 seconds to 5.6**. Read the report
first: face counts only roughly predict cost, so the elements to drop are the ones it names.

Doors and windows are often the detailed ones (leaf, frame, glazing, hardware). If a plan
only needs where they are, `--opening-boxes` draws each as a plain box: a door that fills a
wall opening is drawn from that opening and its own geometry is never converted, and any
other is cut and replaced by the rectangle around its cut. Every box has four corners, in the
image and the CSV alike; a corner window becomes one box per leg, so it has two rows.
The rows keep the door's own type and name, and each storey reports how many boxes came from openings and how many from
the element itself.

Before a long run, try one storey with `--storey` to see what is slow. The one-off unit
check at the start of a run (`Unit check: ... (N s)`) is reported separately and is never
counted as a slow element.

## License

MIT — see [LICENSE](LICENSE) for the full text and both copyright notices. `ifc2plan` is
a derivative work of a fork; see [Origin](#origin) below for how it got here.

## Origin

`ifc2plan` began as a fork of [byildiz/BatchPlan](https://github.com/byildiz/BatchPlan)
(MIT licensed) and was renamed after diverging substantially. It is a derivative work and
the original copyright is retained — see [LICENSE](LICENSE).

<details>
<summary>What changed since the fork</summary>

- Derived from [`byildiz/BatchPlan@4958a6f`](https://github.com/byildiz/BatchPlan/commit/4958a6f).
  This repository's history was truncated to its own work, so the original commits are
  **not** in this history — they remain in `byildiz/BatchPlan`. The root commit here
  records the derivation.
- The OpenCASCADE/SWIG geometry pipeline was replaced with a [Trimesh](https://trimsh.org/)
  + [Shapely](https://shapely.readthedocs.io/) engine.
- The original's material/LCA database tooling was removed; this repository is scoped to
  floor plan and geometry extraction.
- The former repository, `datarefinerylab/BatchPlan`, is archived and read-only.

</details>

---

**Built with:** [IfcOpenShell](https://ifcopenshell.org/) • [Trimesh](https://trimsh.org/) • [Shapely](https://shapely.readthedocs.io/)

Found a bug or have a feature idea? [Open an issue](https://github.com/datarefinerylab/ifc2plan/issues).
