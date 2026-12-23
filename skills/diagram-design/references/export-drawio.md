# Editable draw.io export (`--drawio`)

Convert a box-and-arrow diagram into a `.drawio` document that opens in draw.io / diagrams.net as editable shapes, not as a picture. **Manual only — never run unprompted, and only on `--drawio`.**

## Trigger

Load this file when:

- The user invokes `/diagram-design:export-diagram <html-file> --drawio` (alone or combined with `--svg-only`, `--png-only`, `--pdf`, `--pdf-only` or `--output`).
- The user asks in natural language to open, edit, or keep working on a generated diagram in draw.io or diagrams.net.

SVG, PNG and PDF export follow [`export.md`](export.md). This procedure shares no output with them: a draw.io document is never a rasterization.

## Usage

From the installed skill directory:

```
python3 scripts/export_drawio.py <src.html> [<out.drawio>]
```

Without `<out.drawio>` the helper writes `<src-stem>.drawio` next to the source. It prints the written path and exits `0`, or prints one `error:` line and exits `2` without writing anything. It uses only the Python standard library: no browser, no network, no Playwright.

The helper **never replaces an existing file**: a `.drawio` may carry edits made by hand in draw.io. Pass another output path, or remove the old file first when the user confirms they want it replaced.

## What carries over

Each live top-level `<svg>` in the page becomes one draw.io page, named from the SVG's `<title>` (`Page N` when it has none). Page size and background come from the `viewBox` and the paper colour.

| In the diagram | In draw.io |
|---|---|
| Box (rect, circle, ellipse, diamond, triangle, other polygon or closed path) | Vertex with the same geometry, fill, stroke, dash and corner radius; other polygons become an exact outline shape |
| Title, subtitle and other texts stacked in one column inside a box | The box's own editable label, line by line with each line's font, size, weight, colour and letter-spacing |
| Texts in several columns inside a box (table rows) | Text cells that are children of the box, at their exact positions |
| Type tag inside a box (`WRITE`, `SYNC`, …) | A child cell of the box, so it moves with it |
| Zone, lane frame or table that holds other boxes | A background vertex; its title and any other text it holds become its children |
| Arrow (`line`, `polyline`, open `path`) | An edge attached to the box or zone each end touches (within 2px), with its corners as waypoints, rounded elbows, curves, dashes and arrowheads |
| Arc hop where two arrows cross | `jumpStyle=arc` on that edge |
| Arrow label, with or without its paper-coloured mask | A label that is a child of the edge it sits next to (within 16px), so it moves with the edge |
| Annotations and legend | Free text and shape cells |

Translucent paint (`rgba(...)`) is composited onto the paper colour, because draw.io styles take solid colours. Fonts are referenced by family name with their full fallback list and are never downloaded: draw.io uses Geist, Geist Mono and Instrument Serif when they are installed, and the listed fallbacks otherwise. Text without its own `fill` paints black, as in SVG; text without its own `font-family` takes the page's `body` font.

## Supported types

The export covers diagrams painted entirely with SVG presentation attributes: architecture, architecture-containment, architecture-delta, flowchart, swimlane, swimlane-long, state, sequence, deployment and er, in their light, dark and full variants.

## Refusals

Each refusal writes nothing and names the reason. Pass it on to the user as-is.

| Message | Why |
|---|---|
| `source not found: <path>` | No such file |
| `refuse to export the gallery (assets/index.html); pick a specific diagram file` | The gallery holds every type |
| `no <svg> block found in source` | Nothing to convert |
| `<name>: CSS-styled diagrams are not supported by the draw.io export yet` | A `class`, an inline paint `style`, an SVG `<style>`, or a page rule that can paint the diagram. Data flow, process, medallion, IT state and the data-platform types are styled this way |
| `<name>: icons (<use>, <image>, nested <svg>, <foreignObject>) are not supported by the draw.io export yet` | Embedded icons, as in high-level diagrams |
| `<name>: transform '<value>' is not supported; only translate() is` | Rotated, scaled or skewed content |
| `non-finite or out-of-range number: <value>` | A coordinate that is not a finite number within ±1,000,000 |
| `malformed path data: …` | Path data outside `M L H V Q C A Z` |
| `DTD and entity declarations are not supported` | Untrusted XML features |
| `<out> already exists; pass another output path or remove it first` | Protects hand edits |
| `cannot write <out>: <reason>` | The destination is not writable |

## Limits

| Input | Limit |
|---|---|
| Source file | 8 MiB (8,388,608 bytes) |
| Diagrams (live top-level `<svg>`) per file | 100 |
| Elements per diagram | 10,000 |
| Tokens in one path `d` | 10,000 |
| Any number | finite, within ±1,000,000 |

## What this command never does

- Render, fetch or execute anything from the source.
- Add a font URL or any other network reference to the `.drawio`.
- Overwrite an existing `.drawio`.
