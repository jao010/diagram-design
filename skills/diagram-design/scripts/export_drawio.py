#!/usr/bin/env python3
"""Export a diagram-design HTML file to an editable draw.io document.

Each live top-level <svg> becomes one draw.io page: boxes become vertices,
arrows become edges attached to the boxes they touch, and labels stay
editable. The input is untrusted: it is never rendered, fetched or executed,
and every size is bounded. See references/export-drawio.md.
"""

from __future__ import annotations

import argparse
import html as html_lib
import importlib.util
import math
import re
import sys
import types
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

MAX_INPUT_BYTES = 8 * 1024 * 1024
MAX_PAGES = 100
MAX_ELEMENTS = 10_000

TEMPLATE_TAG_RE = re.compile(
    r"<(?P<close>/)?template(?=[\s/>])(?:[^>\"']|\"[^\"]*\"|'[^']*')*>", re.IGNORECASE
)


class DrawioExportError(ValueError):
    """A refusal with a one-line, user-facing reason."""


_EXPORT_SVG: types.ModuleType | None = None


def load_export_svg() -> types.ModuleType:
    """Load the sibling export_svg.py by path, independent of sys.path."""
    global _EXPORT_SVG
    if _EXPORT_SVG is None:
        path = Path(__file__).with_name("export_svg.py")
        spec = importlib.util.spec_from_file_location("diagram_design_export_svg", path)
        if spec is None or spec.loader is None:
            raise DrawioExportError(f"cannot load {path.name}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _EXPORT_SVG = module
    return _EXPORT_SVG


def _mask_templates(masked: str) -> str:
    """Blank <template> contents: the browser parses them as inert fragments."""
    out: list[str] = []
    pos = 0
    depth = 0
    start = 0
    for tag in TEMPLATE_TAG_RE.finditer(masked):
        if tag.group("close"):
            if depth == 0:
                continue
            depth -= 1
            if depth == 0:
                out.append(masked[pos:start])
                out.append(" " * (tag.end() - start))
                pos = tag.end()
        else:
            if depth == 0:
                start = tag.start()
            depth += 1
    if depth:
        out.append(masked[pos:start])
        out.append(" " * (len(masked) - start))
        pos = len(masked)
    out.append(masked[pos:])
    return "".join(out)


def live_svg_spans(html: str) -> list[tuple[int, int]]:
    """Return (start, end) offsets of every live top-level <svg>, in document order."""
    export_svg = load_export_svg()
    masked = _mask_templates(export_svg.mask_opaque_html(html, styles=True))
    found: list[tuple[int, int]] = []
    start = None
    depth = 0
    for tag in export_svg.SVG_TAG_RE.finditer(masked):
        token = tag.group(0)
        if token.startswith("</"):
            if start is None:
                continue
            depth -= 1
            if depth == 0:
                found.append((start, tag.end()))
                start = None
        elif not token.endswith("/>"):
            if start is None:
                start = tag.start()
            depth += 1
    if not found:
        raise DrawioExportError("no <svg> block found in source")
    if len(found) > MAX_PAGES:
        raise DrawioExportError(f"source has {len(found)} diagrams; maximum is {MAX_PAGES}")
    return found


def extract_live_svgs(html: str) -> list[str]:
    """Return every live top-level <svg> element, in document order."""
    return [html[start:end] for start, end in live_svg_spans(html)]


# --- Support gates -----------------------------------------------------------

NUMBER_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
MAX_COORDINATE = 1e6
TRANSFORM_RE = re.compile(
    rf"\s*(?:translate\(\s*{NUMBER_RE.pattern}(?:\s*,?\s*{NUMBER_RE.pattern})?\s*\)\s*,?\s*)+"
)
ICON_TAGS = frozenset({"use", "image", "svg", "foreignobject"})
CSS_REFUSAL = "CSS-styled diagrams are not supported by the draw.io export yet"
ICON_REFUSAL = "icons (<use>, <image>, nested <svg>, <foreignObject>) are not supported by the draw.io export yet"
VOID_HTML_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr",
})
# Properties an SVG descendant inherits from an HTML ancestor and that change
# how a shape or label paints. color and font-family are read as defaults.
INHERITED_PAINT = frozenset({
    "all", "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-dasharray",
    "stroke-dashoffset", "stroke-linecap", "stroke-linejoin", "stroke-miterlimit", "stroke-opacity",
    "font", "font-size", "font-style", "font-variant", "font-weight", "font-stretch", "font-size-adjust",
    "font-feature-settings", "font-variation-settings", "font-kerning", "letter-spacing", "word-spacing",
    "text-anchor", "text-rendering", "text-transform", "text-decoration", "visibility", "dominant-baseline",
    "marker", "marker-start", "marker-mid", "marker-end", "paint-order", "writing-mode", "direction",
    "unicode-bidi", "white-space", "shape-rendering", "color-interpolation", "clip-rule",
})
# Properties that never change how SVG content paints. Anything else that can
# reach an SVG element is treated as paint.
NON_PAINT_RE = re.compile(
    r"(?:margin|padding|background|border|outline|list-style|overflow|scroll|box-sizing|box-shadow"
    r"|cursor|pointer-events|user-select|-webkit-|-moz-|line-height|content)(?:$|-)"
)
ROOT_LAYOUT = frozenset({"width", "height", "min-width", "max-width", "min-height", "max-height", "display", "aspect-ratio"})


def number(value: str | None, default: float = 0.0) -> float:
    """Parse an SVG number or px length; refuse anything non-finite or out of range."""
    if value is None:
        return default
    text = value.strip()
    if text.endswith("px"):
        text = text[:-2].rstrip()
    result = float(text) if NUMBER_RE.fullmatch(text) else math.nan
    if not math.isfinite(result) or abs(result) > MAX_COORDINATE:
        raise DrawioExportError(f"non-finite or out-of-range number: {value}")
    return result


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _declared_properties(body: str) -> set[str]:
    names = set()
    for declaration in body.split(";"):
        name, colon, _ = declaration.partition(":")
        if colon:
            names.add(name.strip().lower())
    return names


def _paints(properties: set[str], *, root_layout: bool = False) -> bool:
    for name in properties:
        if name.startswith("--") or NON_PAINT_RE.match(name):
            continue
        if root_layout and name in ROOT_LAYOUT:
            continue
        return True
    return False


def _strip_groups(text: str) -> str:
    """Drop [attribute] and (argument) groups so their contents are not read as selectors."""
    out: list[str] = []
    depth = 0
    quote = ""
    for char in text:
        if quote:
            quote = "" if char == quote else quote
        elif char in "\"'" and depth:
            quote = char
        elif char in "([":
            depth += 1
        elif char in ")]":
            depth = max(0, depth - 1)
        elif depth == 0:
            out.append(char)
    return "".join(out)


def _subject_compound(selector: str) -> str:
    """The last compound selector: the element a complex selector styles."""
    depth = 0
    quote = ""
    last = 0
    index = 0
    while index < len(selector):
        char = selector[index]
        if quote:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char in "([":
            depth += 1
        elif char in ")]":
            depth -= 1
        elif depth == 0 and (char.isspace() or char in ">+~"):
            last = index + 1
        index += 1
    return selector[last:].strip()


def _may_match(compound: str, element: tuple[str, str, frozenset[str]], is_document_root: bool) -> bool:
    """Whether a compound selector could style an element; unknown syntax counts as a match."""
    if "\\" in compound:
        return True
    simple = _strip_groups(compound)
    if "::" in simple or re.search(r":(?:before|after|first-line|first-letter|marker|placeholder|selection)\b", simple):
        return False
    tag, element_id, classes = element
    kind = re.match(r"\*|[A-Za-z][\w-]*", simple)
    if kind and kind.group(0) != "*" and kind.group(0).lower() != tag.lower():
        return False
    if any(name not in classes for name in re.findall(r"\.(-?[_A-Za-z][\w-]*)", simple)):
        return False
    if any(name != element_id for name in re.findall(r"#(-?[_A-Za-z][\w-]*)", simple)):
        return False
    return not (":root" in simple and not is_document_root)


def _html_ancestors(html: str, svg_start: int) -> list[tuple[str, str, frozenset[str]]]:
    """Open HTML elements enclosing the SVG that starts at svg_start."""
    export_svg = load_export_svg()
    stack: list[tuple[str, str, frozenset[str]]] = []
    for token, _, _, _ in export_svg.html_tokens(html):
        if token.start() >= svg_start:
            break
        name = (token.group("tag") or "").lower()
        if not name or name in VOID_HTML_TAGS or token.group(0).endswith("/>"):
            continue
        if token.group("close"):
            for index in range(len(stack) - 1, -1, -1):
                if stack[index][0] == name:
                    del stack[index:]
                    break
            continue
        attrs = {
            match.group(2).lower(): html_lib.unescape(match.group(4).strip("\"'")) if match.group(4) else ""
            for match in export_svg.TAG_ATTR_RE.finditer(token.group(0)[token.end("tag") - token.start():])
        }
        stack.append((name, attrs.get("id", ""), frozenset(attrs.get("class", "").split())))
    return stack


def _css_paints_svg(html: str, svg_start: int, root: ET.Element) -> bool:
    export_svg = load_export_svg()
    svg_elements = [
        (local_name(element.tag), element.get("id", ""), frozenset()) for element in root.iter()
    ]
    ancestors = _html_ancestors(html, svg_start)
    pending = list(export_svg._html_css_rules(html))
    while pending:
        rule = pending.pop()
        if rule.group:
            pending.extend(rule.children)
            continue
        if rule.statement or rule.selector.startswith("@"):
            continue
        properties = _declared_properties(rule.css[rule.start:rule.end])
        inherited = {name for name in properties if name in INHERITED_PAINT}
        for part in export_svg.selector_list_parts(rule.selector):
            subject = _subject_compound(part.strip())
            if not subject:
                continue
            for index, element in enumerate(svg_elements):
                if _may_match(subject, element, False) and _paints(properties, root_layout=index == 0):
                    return True
            if inherited and any(
                _may_match(subject, element, index == 0) for index, element in enumerate(ancestors)
            ):
                return True
    return False


def check_supported(html: str, svg_start: int, root: ET.Element, source_name: str) -> None:
    """Refuse diagrams this exporter cannot convert faithfully."""
    for element in root.iter():
        name = local_name(element.tag)
        if element is not root and name.lower() in ICON_TAGS:
            raise DrawioExportError(f"{source_name}: {ICON_REFUSAL}")
        if name == "style" or (element.get("class") or "").strip():
            raise DrawioExportError(f"{source_name}: {CSS_REFUSAL}")
        style = element.get("style")
        if style and _paints(_declared_properties(style), root_layout=element is root):
            raise DrawioExportError(f"{source_name}: {CSS_REFUSAL}")
        transform = element.get("transform")
        if transform is not None and not TRANSFORM_RE.fullmatch(transform):
            raise DrawioExportError(f"{source_name}: transform '{transform}' is not supported; only translate() is")
    if _css_paints_svg(html, svg_start, root):
        raise DrawioExportError(f"{source_name}: {CSS_REFUSAL}")


def _first_attribute_wins(match: re.Match[str]) -> str:
    export_svg = load_export_svg()
    seen: set[str] = set()
    kept: list[str] = []
    for attribute in export_svg.TAG_ATTR_RE.finditer(match.group(2)):
        name = attribute.group(2).lower()
        if name in seen:
            continue
        seen.add(name)
        kept.append(attribute.group(0))
    return f"<{match.group(1)}{''.join(kept)}{match.group(3)}>"


def parse_svg(fragment: str) -> ET.Element:
    """Normalize one HTML <svg> fragment to XML and parse it safely."""
    export_svg = load_export_svg()
    svg = export_svg.xmlify_attributes(fragment)
    svg = export_svg._rewrite_start_tags(svg, _first_attribute_wins)
    svg = export_svg.normalize_html_entities(svg)
    svg = export_svg.ensure_viewbox(svg)
    svg = export_svg.ensure_xmlns(svg)
    svg = export_svg.xml_safe_comments(svg)
    upper = svg.upper()
    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
        raise DrawioExportError("DTD and entity declarations are not supported")
    try:
        root = ET.fromstring(svg)
    except ET.ParseError as exc:
        raise DrawioExportError(f"diagram is not well-formed XML: {exc}") from exc
    count = sum(1 for _ in root.iter()) - 1
    if count > MAX_ELEMENTS:
        raise DrawioExportError(f"diagram has {count} elements; maximum is {MAX_ELEMENTS}")
    return root


# --- Primitive collection ----------------------------------------------------

MAX_PATH_TOKENS = 10_000
Point = tuple[float, float]
PATH_TOKEN_RE = re.compile(rf"([MmLlHhVvQqCcAaZz])|({NUMBER_RE.pattern})|([\s,]+)|(.)")
PATH_ARITY = {"M": 2, "L": 2, "H": 1, "V": 1, "Q": 4, "C": 6, "A": 7, "Z": 0}
SKIPPED_SUBTREES = frozenset({
    "defs", "marker", "pattern", "title", "desc", "clippath", "mask", "symbol", "lineargradient",
    "radialgradient", "filter", "metadata", "style", "script",
})
INHERITED_ATTRIBUTES = (
    "fill", "stroke", "stroke-width", "stroke-dasharray", "font-family", "font-size", "font-weight",
    "font-style", "text-anchor", "letter-spacing", "visibility",
)
MARKER_URL_RE = re.compile(r"url\(\s*[\"']?#([^\"')\s]+)[\"']?\s*\)")


@dataclass(frozen=True)
class Paint:
    fill: str | None
    stroke: str | None
    stroke_width: float
    dash: str | None
    opacity: float


@dataclass(frozen=True)
class Shape:
    index: int
    kind: str  # "rect" | "ellipse" | "polygon" | "path"
    x: float
    y: float
    w: float
    h: float
    rx: float
    points: tuple[Point, ...]
    paint: Paint


@dataclass(frozen=True)
class TextLine:
    text: str
    x: float
    y: float


@dataclass(frozen=True)
class Text:
    index: int
    lines: tuple[TextLine, ...]
    anchor: str  # "start" | "middle" | "end"
    family: str | None
    size: float
    weight: str | None
    italic: bool
    fill: str | None
    letter_spacing: str | None


@dataclass(frozen=True)
class Stroke:
    index: int
    start: Point
    end: Point
    corners: tuple[Point, ...]
    curve_controls: tuple[Point, ...]
    hop: bool
    paint: Paint
    marker_start: str | None
    marker_end: str | None


@dataclass(frozen=True)
class Scene:
    width: float
    height: float
    title: str | None
    shapes: list[Shape]
    texts: list[Text]
    strokes: list[Stroke]


@dataclass(frozen=True)
class PathGeometry:
    start: Point
    end: Point
    corners: tuple[Point, ...]
    curve_controls: tuple[Point, ...]
    hop: bool
    closed: bool
    points: tuple[Point, ...]


def _path_commands(d: str) -> list[tuple[str, list[float]]]:
    tokens: list[str | float] = []
    for command, value, separator, other in PATH_TOKEN_RE.findall(d):
        if other:
            raise DrawioExportError(f"malformed path data: unexpected {other!r}")
        if command:
            tokens.append(command)
        elif value:
            tokens.append(value)
    if len(tokens) > MAX_PATH_TOKENS:
        raise DrawioExportError(f"path has {len(tokens)} tokens; maximum is {MAX_PATH_TOKENS}")
    commands: list[tuple[str, list[float]]] = []
    index = 0
    while index < len(tokens):
        command = tokens[index]
        if command not in PATH_ARITY and command.upper() not in PATH_ARITY:
            raise DrawioExportError("malformed path data: expected a command")
        index += 1
        arity = PATH_ARITY[command.upper()]
        if arity == 0:
            commands.append((command, []))
            continue
        first = True
        while first or (index < len(tokens) and tokens[index] not in PATH_ARITY and tokens[index].upper() not in PATH_ARITY):
            args = tokens[index:index + arity]
            if len(args) < arity or any(arg.upper() in PATH_ARITY for arg in args):
                raise DrawioExportError("malformed path data: missing coordinates")
            commands.append((command, [number(arg) for arg in args]))
            index += arity
            # A moveto's extra coordinate pairs are implicit linetos.
            command = {"M": "L", "m": "l"}.get(command, command)
            first = False
    if not commands or commands[0][0] not in "Mm":
        raise DrawioExportError("malformed path data: must start with a moveto")
    return commands


def parse_path(d: str) -> PathGeometry:
    """Reduce SVG path data to endpoints, corner waypoints and curve controls."""
    cur: Point = (0.0, 0.0)
    subpath: Point = (0.0, 0.0)
    points: list[Point] = []
    segments: list[tuple[str, Point, Point | None]] = []  # (kind, end, control)
    controls: list[Point] = []
    hop = closed = False
    for command, args in _path_commands(d):
        upper = command.upper()
        relative = command.islower()
        ox, oy = cur if relative else (0.0, 0.0)
        if upper == "M":
            cur = subpath = (ox + args[0], oy + args[1])
            points.append(cur)
            continue
        if upper == "Z":
            closed = True
            cur = subpath
            continue
        if upper == "H":
            cur = (ox + args[0] if relative else args[0], cur[1])
            segments.append(("line", cur, None))
        elif upper == "V":
            cur = (cur[0], oy + args[0] if relative else args[0])
            segments.append(("line", cur, None))
        elif upper == "L":
            cur = (ox + args[0], oy + args[1])
            segments.append(("line", cur, None))
        elif upper == "Q":
            control = (ox + args[0], oy + args[1])
            cur = (ox + args[2], oy + args[3])
            segments.append(("corner", cur, control))
        elif upper == "C":
            controls.extend([(ox + args[0], oy + args[1]), (ox + args[2], oy + args[3])])
            cur = (ox + args[4], oy + args[5])
            segments.append(("curve", cur, None))
        else:  # A: an arc hop over a crossing connector keeps the line straight
            hop = True
            cur = (ox + args[5], oy + args[6])
            segments.append(("arc", cur, None))
        points.append(cur)
    corners: list[Point] = []
    previous = points[0]
    for position, (kind, end, control) in enumerate(segments):
        if kind == "corner":
            corners.append(control)
        elif kind == "line" and position + 1 < len(segments) and segments[position + 1][0] == "line":
            following = segments[position + 1][1]
            turn = (end[0] - previous[0]) * (following[1] - end[1]) - (end[1] - previous[1]) * (following[0] - end[0])
            if turn != 0:
                corners.append(end)
        previous = end
    return PathGeometry(points[0], cur, tuple(corners), tuple(controls), hop, closed, tuple(points))


def _font_family(value: str | None) -> str | None:
    if not value:
        return None
    first = value.split(",")[0].strip().strip("'\"").strip()
    return first or None


def _marker_kinds(root: ET.Element) -> dict[str, str | None]:
    kinds: dict[str, str | None] = {}
    for marker in root.iter():
        if local_name(marker.tag) != "marker" or not marker.get("id"):
            continue
        kind = None
        for child in marker:
            name = local_name(child.tag)
            if name in ("circle", "ellipse"):
                kind = "oval"
            elif name == "polygon":
                count = len(_point_list(child.get("points", "")))
                kind = {3: "block", 4: "diamond"}.get(count)
            elif name == "path":
                count = len(parse_path(child.get("d", "M 0 0")).points)
                kind = {3: "block", 4: "diamond"}.get(count)
            else:
                continue
            break
        kinds[marker.get("id")] = kind
    return kinds


def _point_list(value: str) -> list[Point]:
    numbers = [number(token) for token in re.split(r"[\s,]+", value.strip()) if token]
    if len(numbers) % 2:
        raise DrawioExportError("malformed points list")
    return [(numbers[i], numbers[i + 1]) for i in range(0, len(numbers), 2)]


def _length(value: str | None, axis: float, default: float = 0.0) -> float:
    if value is not None and value.strip().endswith("%"):
        return number(value.strip()[:-1]) * axis / 100
    return number(value, default)


def collect(root: ET.Element) -> Scene:
    """Flatten the drawn SVG primitives into absolute, viewBox-relative coordinates."""
    ox, oy, width, height = (number(token) for token in re.split(r"[\s,]+", root.get("viewBox", "").strip()))
    title = next((child.text for child in root if local_name(child.tag) == "title"), None)
    markers = _marker_kinds(root)
    shapes: list[Shape] = []
    texts: list[Text] = []
    strokes: list[Stroke] = []
    counter = iter(range(1_000_000))

    def marker(value: str | None) -> str | None:
        match = MARKER_URL_RE.search(value or "")
        return markers.get(match.group(1)) if match else None

    def walk(element: ET.Element, tx: float, ty: float, inherited: dict[str, str], opacity: float) -> None:
        name = local_name(element.tag).lower()
        if name in SKIPPED_SUBTREES or element.get("display", "").strip() == "none":
            return
        element_opacity = number(element.get("opacity"), 1.0)
        if element_opacity <= 0:
            return
        opacity *= element_opacity
        attrs = dict(inherited)
        for key in INHERITED_ATTRIBUTES:
            if element.get(key) is not None:
                attrs[key] = element.get(key).strip()
        for dx, dy in re.findall(rf"translate\(\s*({NUMBER_RE.pattern})(?:\s*,?\s*({NUMBER_RE.pattern}))?\s*\)",
                                 element.get("transform", "")):
            tx += number(dx)
            ty += number(dy or "0")
        if name in ("g", "svg"):
            for child in element:
                walk(child, tx, ty, attrs, opacity)
            return
        if name == "text":
            texts.extend(_text(element, attrs, tx - ox, ty - oy, next(counter)))
            return
        if attrs.get("visibility") in ("hidden", "collapse"):
            return
        fill = attrs.get("fill", "#000000")
        stroke = attrs.get("stroke")
        stroke = None if stroke in (None, "none") else stroke
        paint = Paint(fill, stroke, number(attrs.get("stroke-width"), 1.0), attrs.get("stroke-dasharray"), round(opacity, 4))

        def shape(kind: str, x: float, y: float, w: float, h: float, rx: float = 0.0, points: tuple[Point, ...] = ()) -> None:
            if fill == "none" and stroke is None:
                return
            moved = tuple((px + tx - ox, py + ty - oy) for px, py in points)
            shapes.append(Shape(next(counter), kind, x + tx - ox, y + ty - oy, w, h, rx, moved, paint))

        def line(start: Point, end: Point, corners=(), controls=(), hop: bool = False) -> None:
            if stroke is None:
                return

            def move(point: Point) -> Point:
                return (point[0] + tx - ox, point[1] + ty - oy)

            strokes.append(Stroke(next(counter), move(start), move(end), tuple(map(move, corners)),
                                  tuple(map(move, controls)), hop, paint,
                                  marker(element.get("marker-start")), marker(element.get("marker-end"))))

        if name == "rect":
            rx = element.get("rx") or element.get("ry")
            shape("rect", _length(element.get("x"), width), _length(element.get("y"), height),
                  _length(element.get("width"), width), _length(element.get("height"), height), number(rx))
        elif name in ("circle", "ellipse"):
            cx, cy = number(element.get("cx")), number(element.get("cy"))
            rx = number(element.get("r") if name == "circle" else element.get("rx"))
            ry = number(element.get("r") if name == "circle" else element.get("ry"))
            shape("ellipse", cx - rx, cy - ry, 2 * rx, 2 * ry)
        elif name == "polygon":
            points = _point_list(element.get("points", ""))
            if points:
                xs, ys = [p[0] for p in points], [p[1] for p in points]
                shape("polygon", min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys), points=tuple(points))
        elif name == "line":
            line((number(element.get("x1")), number(element.get("y1"))),
                 (number(element.get("x2")), number(element.get("y2"))))
        elif name in ("polyline", "path"):
            if name == "path":
                geometry = parse_path(element.get("d", ""))
            else:
                points = tuple(_point_list(element.get("points", "")))
                if len(points) < 2:
                    return
                geometry = PathGeometry(points[0], points[-1], points[1:-1], (), False, points[0] == points[-1], points)
            if geometry.closed and fill != "none":
                xs, ys = [p[0] for p in geometry.points], [p[1] for p in geometry.points]
                shape("path", min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys), points=geometry.points)
            else:
                line(geometry.start, geometry.end, geometry.corners, geometry.curve_controls, geometry.hop)

    walk(root, 0.0, 0.0, {}, 1.0)
    return Scene(width, height, title, shapes, texts, strokes)


def _text(element: ET.Element, attrs: dict[str, str], dx: float, dy: float, index: int) -> list[Text]:
    if attrs.get("visibility") in ("hidden", "collapse") or attrs.get("fill") == "none":
        return []
    x, y = number(element.get("x")), number(element.get("y"))
    lines: list[TextLine] = []
    if element.text and element.text.strip():
        lines.append(TextLine(element.text, x + dx, y + dy))
    for child in element:
        if local_name(child.tag) != "tspan":
            continue
        x = number(child.get("x"), x) + number(child.get("dx"))
        y = number(child.get("y"), y) + number(child.get("dy"))
        content = "".join(child.itertext())
        if content.strip():
            lines.append(TextLine(content, x + dx, y + dy))
    if not lines:
        return []
    anchor = attrs.get("text-anchor", "start")
    return [Text(
        index,
        tuple(lines),
        anchor if anchor in ("start", "middle", "end") else "start",
        _font_family(attrs.get("font-family")),
        number(attrs.get("font-size"), 16.0),
        attrs.get("font-weight"),
        attrs.get("font-style") == "italic",
        attrs.get("fill"),
        attrs.get("letter-spacing"),
    )]


def convert(html: str, source_name: str) -> str:
    """Convert source HTML to a draw.io document string."""
    pages = []
    for index, (start, end) in enumerate(live_svg_spans(html), start=1):
        root = parse_svg(html[start:end])
        check_supported(html, start, root, source_name)
        pages.append(f'<diagram id="p{index}" name="Page {index}"><mxGraphModel><root>'
                     f'<mxCell id="0"/><mxCell id="1" parent="0"/></root></mxGraphModel></diagram>')
    return '<mxfile host="diagram-design">' + "".join(pages) + "</mxfile>\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export a diagram-design HTML file to an editable draw.io document."
    )
    parser.add_argument("source", type=Path, help="Source .html diagram file")
    parser.add_argument(
        "output",
        type=Path,
        nargs="?",
        help="Output .drawio path (default: <source-stem>.drawio next to the source)",
    )
    args = parser.parse_args(argv)

    source: Path = args.source
    if not source.is_file():
        print(f"error: source not found: {source}", file=sys.stderr)
        return 2
    if source.name == "index.html" and source.parent.name == "assets":
        print(
            "error: refuse to export the gallery (assets/index.html); "
            "pick a specific diagram file",
            file=sys.stderr,
        )
        return 2

    try:
        size = source.stat().st_size
        if size > MAX_INPUT_BYTES:
            raise DrawioExportError(f"{source.name}: input is {size} bytes; maximum is {MAX_INPUT_BYTES} bytes")
        document = convert(source.read_text(encoding="utf-8"), source.name)
    except RecursionError:
        print("error: diagram nesting exceeds the supported export depth", file=sys.stderr)
        return 2
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    output = args.output if args.output is not None else source.with_suffix(".drawio")
    try:
        with open(output, "x", encoding="utf-8") as handle:
            handle.write(document)
    except FileExistsError:
        print(f"error: {output} already exists; pass another output path or remove it first", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"error: cannot write {output}: {exc.strerror or exc}", file=sys.stderr)
        return 2
    print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
