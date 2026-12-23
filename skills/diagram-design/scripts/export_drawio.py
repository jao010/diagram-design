#!/usr/bin/env python3
"""Export a diagram-design HTML file to an editable draw.io document.

Each live top-level <svg> becomes one draw.io page: boxes become vertices,
arrows become edges attached to the boxes they touch, and labels stay
editable. The input is untrusted: it is never rendered, fetched or executed,
and every size is bounded. See references/export.md (Editable draw.io export).
"""

from __future__ import annotations

import argparse
import base64
import html as html_lib
import importlib.util
import math
import re
import sys
import types
import urllib.parse
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass, replace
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
# One translate() at a time, driven from Python: an unambiguous pattern per call
# keeps a hostile transform list linear instead of backtracking exponentially.
TRANSLATE_RE = re.compile(
    rf"\s*translate\(\s*({NUMBER_RE.pattern})(?:(?:\s*,\s*|\s+)({NUMBER_RE.pattern}))?\s*\)\s*(?:,(?=\s*translate))?"
)
SUPPORTED_ELEMENTS = frozenset({
    "svg", "g", "a", "defs", "title", "desc", "metadata", "marker", "pattern", "lineargradient",
    "radialgradient", "stop", "clippath", "mask", "symbol", "filter", "rect", "circle", "ellipse",
    "polygon", "polyline", "path", "line", "text", "tspan", "script",
})
ICON_TAGS = frozenset({"use", "image", "svg", "foreignobject"})
CSS_REFUSAL = "CSS-styled diagrams are not supported by the draw.io export yet"
ICON_REFUSAL = "icons (<use>, <image>, nested <svg>, <foreignObject>) are not supported by the draw.io export yet"
FONT_STYLESHEET_PREFIX = "https://fonts.googleapis.com/"
MAX_COMPARISONS = 2_000_000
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


class WorkBudget:
    """Bounds the pairwise comparisons one conversion may make, so dense input is refused, not slow."""

    def __init__(self, limit: int = MAX_COMPARISONS) -> None:
        self.left = limit

    def spend(self, comparisons: int) -> None:
        self.left -= comparisons
        if self.left < 0:
            raise DrawioExportError(
                f"diagram is too complex to convert: more than {MAX_COMPARISONS} shape comparisons"
            )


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


def translations(value: str) -> list[tuple[float, float]] | None:
    """The offsets of a transform made only of translate() calls, or None for anything else."""
    offsets: list[tuple[float, float]] = []
    pos = 0
    while pos < len(value):
        if not value[pos:].strip():
            break
        match = TRANSLATE_RE.match(value, pos)
        if match is None:
            return None
        offsets.append((number(match.group(1)), number(match.group(2) or "0")))
        pos = match.end()
    return offsets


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


Element = tuple[str, str, frozenset[str]]  # tag, id, classes


def _may_match(compound: str, element: Element, is_document_root: bool) -> bool:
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


@dataclass
class DocumentCss:
    """Everything the CSS gate needs from the page, read once per file."""

    subjects: list[tuple[str, set[str], set[str]]]  # (subject compound, properties, inherited paint)
    external: bool  # an @import or a stylesheet link other than the font one
    ancestors: dict[int, list[tuple[Element, set[str]]]]  # svg start -> (element, its inline style props)


def read_document_css(html: str, svg_starts: list[int]) -> DocumentCss:
    export_svg = load_export_svg()
    subjects: list[tuple[str, set[str], set[str]]] = []
    external = False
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
            if subject:
                subjects.append((subject, properties, inherited))

    # One pass over the page tracks the open HTML elements at each SVG start.
    ancestors: dict[int, list[tuple[Element, set[str]]]] = {}
    targets = sorted(svg_starts)
    stack: list[tuple[Element, set[str]]] = []
    for token, _, body_end, _ in export_svg.html_tokens(html):
        while targets and token.start() >= targets[0]:
            ancestors[targets.pop(0)] = list(stack)
        name = (token.group("tag") or "").lower()
        # export_svg's rule tree drops brace-less statements, so look for @import directly.
        if name == "style" and not token.group("close") and re.search(
                r"@import\b", export_svg.strip_css_comments(html[token.end():body_end]), re.IGNORECASE):
            external = True
        if not name or token.group("close") and name in VOID_HTML_TAGS:
            continue
        if token.group("close"):
            for index in range(len(stack) - 1, -1, -1):
                if stack[index][0][0] == name:
                    del stack[index:]
                    break
            continue
        attrs = {
            match.group(2).lower(): html_lib.unescape(match.group(4).strip("\"'")) if match.group(4) else ""
            for match in export_svg.TAG_ATTR_RE.finditer(token.group(0)[token.end("tag") - token.start():])
        }
        if name == "link" and "stylesheet" in attrs.get("rel", "").lower().split() \
                and not attrs.get("href", "").startswith(FONT_STYLESHEET_PREFIX):
            external = True
        if name in VOID_HTML_TAGS or token.group(0).endswith("/>"):
            continue
        element: Element = (name, attrs.get("id", ""), frozenset(attrs.get("class", "").split()))
        stack.append((element, _declared_properties(attrs.get("style", ""))))
    for start in targets:
        ancestors[start] = list(stack)
    return DocumentCss(subjects, external, ancestors)


def _css_paints_svg(css: DocumentCss, svg_start: int, root: ET.Element, budget: WorkBudget) -> bool:
    if css.external:
        return True
    ancestors = css.ancestors.get(svg_start, [])
    if any(INHERITED_PAINT & inline for _, inline in ancestors):
        return True
    # Classes are already refused, so SVG elements differ only by tag and id.
    root_element: Element = (local_name(root.tag), root.get("id", ""), frozenset())
    others = sorted({(local_name(e.tag), e.get("id", ""), frozenset()) for e in root.iter() if e is not root})
    budget.spend(len(css.subjects) * (len(others) + len(ancestors) + 1))
    for subject, properties, inherited in css.subjects:
        if _may_match(subject, root_element, False) and _paints(properties, root_layout=True):
            return True
        if any(_may_match(subject, element, False) for element in others) and _paints(properties):
            return True
        if inherited and any(_may_match(subject, element, index == 0) for index, (element, _) in enumerate(ancestors)):
            return True
    return False


def check_supported(html: str, svg_start: int, root: ET.Element, source_name: str,
                    css: DocumentCss | None = None, budget: WorkBudget | None = None) -> None:
    """Refuse diagrams this exporter cannot convert faithfully."""
    for element in root.iter():
        name = local_name(element.tag)
        if element is not root and name.lower() in ICON_TAGS:
            raise DrawioExportError(f"{source_name}: {ICON_REFUSAL}")
        if name == "style" or (element.get("class") or "").strip():
            raise DrawioExportError(f"{source_name}: {CSS_REFUSAL}")
        if name.lower() not in SUPPORTED_ELEMENTS:
            raise DrawioExportError(f"{source_name}: <{name}> is not supported by the draw.io export")
        style = element.get("style")
        if style and _paints(_declared_properties(style), root_layout=element is root):
            raise DrawioExportError(f"{source_name}: {CSS_REFUSAL}")
        transform = element.get("transform")
        if transform is not None and translations(transform) is None:
            raise DrawioExportError(f"{source_name}: transform '{transform}' is not supported; only translate() is")
    css = css or read_document_css(html, [svg_start])
    if _css_paints_svg(css, svg_start, root, budget or WorkBudget()):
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
    "font-style", "text-anchor", "letter-spacing", "visibility", "fill-opacity", "stroke-opacity",
)
MARKER_URL_RE = re.compile(r"url\(\s*[\"']?#([^\"')\s]+)[\"']?\s*\)")
# Every attribute value that reaches a draw.io style or HTML label is validated here,
# so nothing in the source can add a style key, a URL or markup to the document.
PAINT_URL_RE = re.compile(r"url\(\s*[\"']?#[\w-]+[\"']?\s*\)")
COLOR_NAME_RE = re.compile(r"[A-Za-z]+")
DASH_RE = re.compile(rf"\s*(?:{NUMBER_RE.pattern})(?:px)?(?:(?:\s*,\s*|\s+)(?:{NUMBER_RE.pattern})(?:px)?)*\s*")
FONT_NAME_RE = re.compile(r"[\w .-]+")
FONT_WEIGHT_RE = re.compile(r"normal|bold|bolder|lighter|[1-9]00")
LETTER_SPACING_RE = re.compile(rf"normal|(?:{NUMBER_RE.pattern})(?:em|px)?")


@dataclass(frozen=True)
class Paint:
    fill: str | None
    stroke: str | None
    stroke_width: float
    dash: str | None  # space-separated numbers, or None for solid
    opacity: float
    fill_opacity: float = 1.0
    stroke_opacity: float = 1.0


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
class Run:
    """A stretch of one line in one style: a <text> body, a <tspan> or a tail after one."""

    text: str
    family: str | None
    size: float
    weight: str | None
    italic: bool
    fill: str | None
    letter_spacing: str | None
    fill_opacity: float = 1.0


@dataclass(frozen=True)
class TextLine:
    text: str
    x: float
    y: float
    runs: tuple[Run, ...] = ()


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
        following = segments[position + 1] if position + 1 < len(segments) else None
        if kind == "corner":
            corners.append(control)
            # A step (H, Q, H) turns again after the curve: its end is a waypoint too.
            if following is not None and following[0] == "line":
                after = following[1]
                turn = (end[0] - control[0]) * (after[1] - end[1]) - (end[1] - control[1]) * (after[0] - end[0])
                if turn != 0:
                    corners.append(end)
        elif kind == "line" and position + 1 < len(segments) and segments[position + 1][0] == "line":
            following = segments[position + 1][1]
            turn = (end[0] - previous[0]) * (following[1] - end[1]) - (end[1] - previous[1]) * (following[0] - end[0])
            if turn != 0:
                corners.append(end)
        previous = end
    return PathGeometry(points[0], cur, tuple(corners), tuple(controls), hop, closed, tuple(points))


def _font_family(value: str | None) -> str | None:
    """The CSS family stack without quotes, so draw.io falls back the way the browser would.

    Names with anything but letters, digits, spaces, dots and hyphens are dropped.
    """
    if not value:
        return None
    names = [name.strip().strip("'\"").strip() for name in value.split(",")]
    return ", ".join(name for name in names if name and FONT_NAME_RE.fullmatch(name)) or None


def paint_value(value: str | None) -> str | None:
    """A validated SVG paint: none, currentcolor, a local url(#id), a colour, or None when unset."""
    if value is None:
        return None
    text = value.strip()
    lowered = text.lower()
    if lowered in ("none", "transparent"):
        return "none"
    if lowered == "currentcolor":
        return "currentcolor"
    if PAINT_URL_RE.fullmatch(text) or _rgb(text) is not None:
        return text
    if COLOR_NAME_RE.fullmatch(text):
        return lowered
    raise DrawioExportError(f"unsupported colour: {text[:80]}")


def dash_value(value: str | None) -> str | None:
    if value is None or value.strip().lower() in ("none", "0", ""):
        return None
    if not DASH_RE.fullmatch(value):
        raise DrawioExportError(f"unsupported stroke-dasharray: {value[:80]}")
    return " ".join(fmt(number(token)) for token in re.split(r"[\s,]+", value.strip()) if token)


def _opacity(value: str | None) -> float:
    return max(0.0, min(1.0, number(value, 1.0)))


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
        for dx, dy in translations(element.get("transform", "")) or []:
            tx += dx
            ty += dy
        if name in ("g", "svg", "a"):
            for child in element:
                walk(child, tx, ty, attrs, opacity)
            return
        if name == "text":
            texts.extend(_text(element, attrs, tx - ox, ty - oy, next(counter)))
            return
        if attrs.get("visibility") in ("hidden", "collapse"):
            return
        fill = paint_value(attrs.get("fill")) or "#000000"
        stroke = paint_value(attrs.get("stroke"))
        stroke = None if stroke == "none" else stroke
        paint = Paint(fill, stroke, number(attrs.get("stroke-width"), 1.0), dash_value(attrs.get("stroke-dasharray")),
                      round(opacity, 4), _opacity(attrs.get("fill-opacity")), _opacity(attrs.get("stroke-opacity")))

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


def _run(content: str, attrs: dict[str, str]) -> Run:
    weight = (attrs.get("font-weight") or "").strip().lower()
    spacing = (attrs.get("letter-spacing") or "").strip().lower()
    fill = paint_value(attrs.get("fill"))
    return Run(
        content,
        _font_family(attrs.get("font-family")),
        number(attrs.get("font-size"), 16.0),
        weight if FONT_WEIGHT_RE.fullmatch(weight) else None,
        attrs.get("font-style") == "italic",
        None if fill is None or fill.startswith("url(") else fill,
        spacing if spacing and LETTER_SPACING_RE.fullmatch(spacing) else None,
        _opacity(attrs.get("fill-opacity")),
    )


def _collapse(runs: list[Run]) -> list[Run]:
    """SVG's default white-space handling: drop newlines, tabs become spaces, runs of spaces
    collapse, and the line is trimmed at both ends."""
    out: list[Run] = []
    previous_space = True
    for run in runs:
        text = re.sub(r" +", " ", run.text.replace("\n", "").replace("\r", "").replace("\t", " "))
        if previous_space:
            text = text.lstrip(" ")
        if text:
            out.append(replace(run, text=text))
            previous_space = text.endswith(" ")
    while out and out[-1].text.endswith(" "):
        trimmed = out[-1].text.rstrip(" ")
        out[-1:] = [replace(out[-1], text=trimmed)] if trimmed else []
    return out


def _text(element: ET.Element, attrs: dict[str, str], dx: float, dy: float, index: int) -> list[Text]:
    if attrs.get("visibility") in ("hidden", "collapse") or paint_value(attrs.get("fill")) == "none":
        return []
    x, y = number(element.get("x")), number(element.get("y"))
    lines: list[tuple[float, float, list[Run]]] = [(x, y, [])]

    def add(content: str | None, style: dict[str, str]) -> None:
        if content:
            lines[-1][2].append(_run(content, style))

    add(element.text, attrs)
    for child in element:
        if local_name(child.tag) != "tspan":
            add(child.tail, attrs)
            continue
        style = dict(attrs)
        for key in INHERITED_ATTRIBUTES:
            if child.get(key) is not None:
                style[key] = child.get(key).strip()
        # A tspan that sets its own position starts a new line; one that does not continues this one.
        if any(child.get(key) is not None for key in ("x", "y", "dy")):
            x = number(child.get("x"), x) + number(child.get("dx"))
            y = number(child.get("y"), y) + number(child.get("dy"))
            lines.append((x, y, []))
        add("".join(child.itertext()), style)
        add(child.tail, attrs)
    text_lines = tuple(
        TextLine("".join(run.text for run in runs), lx + dx, ly + dy, tuple(runs))
        for lx, ly, runs in ((lx, ly, _collapse(runs)) for lx, ly, runs in lines) if runs
    )
    if not text_lines:
        return []
    first = text_lines[0].runs[0]
    anchor = attrs.get("text-anchor", "start")
    return [Text(
        index,
        text_lines,
        anchor if anchor in ("start", "middle", "end") else "start",
        first.family,
        first.size,
        first.weight,
        first.italic,
        first.fill,
        first.letter_spacing,
    )]


# --- Classification ----------------------------------------------------------

ATTACH_TOLERANCE = 2.0
LABEL_DISTANCE = 16.0
TITLE_BAND = 24.0
TAG_AREA_RATIO = 0.25
Box = tuple[float, float, float, float]  # left, top, right, bottom
Ref = tuple[str, int]  # ("node" | "container", index)


@dataclass
class Container:
    shape: Shape
    texts: list[Text]  # its title band and any other text it holds outside nodes
    child_strokes: list[Stroke]


@dataclass
class Node:
    shape: Shape
    label: list[Text]
    child_texts: list[Text]
    tags: list[tuple[Shape, Text]]
    child_strokes: list[Stroke]


@dataclass
class Connector:
    stroke: Stroke
    source: Ref | None
    target: Ref | None
    labels: list[tuple[Text, Shape | None]]


@dataclass
class Layout:
    paper: str
    background: list[Shape]
    containers: list[Container]
    nodes: list[Node]
    connectors: list[Connector]
    free_texts: list[Text]
    pills: dict[int, Shape]  # text index -> its paper-coloured background


def shape_box(shape: Shape) -> Box:
    return (shape.x, shape.y, shape.x + shape.w, shape.y + shape.h)


def text_anchor(text: Text) -> Point:
    """A point inside the first line's glyphs: the anchor x at mid x-height."""
    line = text.lines[0]
    return (line.x, line.y - text.size * 0.35)


def text_box(text: Text) -> Box:
    spacing = 0.0
    if text.letter_spacing and text.letter_spacing.endswith("em"):
        spacing = number(text.letter_spacing[:-2], 0.0)
    width = max(len(line.text) for line in text.lines) * text.size * (0.6 + spacing)
    first, last = text.lines[0], text.lines[-1]
    left = {"start": first.x, "middle": first.x - width / 2, "end": first.x - width}[text.anchor]
    return (left, first.y - text.size, left + width, last.y + text.size * 0.25)


def _inside(point: Point, box: Box, margin: float = 0.0) -> bool:
    return box[0] - margin <= point[0] <= box[2] + margin and box[1] - margin <= point[1] <= box[3] + margin


def _contains(outer: Box, inner: Box) -> bool:
    return outer[0] <= inner[0] and outer[1] <= inner[1] and inner[2] <= outer[2] and inner[3] <= outer[3] and outer != inner


def _area(box: Box) -> float:
    return (box[2] - box[0]) * (box[3] - box[1])


def _same_color(a: str | None, b: str | None) -> bool:
    return a is not None and b is not None and a.strip().lower() == b.strip().lower()


def _touches(point: Point, shape: Shape) -> bool:
    if shape.kind == "ellipse" and shape.w > 0 and shape.h > 0:
        rx, ry = shape.w / 2, shape.h / 2
        radial = math.hypot((point[0] - shape.x - rx) / rx, (point[1] - shape.y - ry) / ry)
        return abs(radial - 1) * min(rx, ry) <= ATTACH_TOLERANCE
    box = shape_box(shape)
    near = _inside(point, box, ATTACH_TOLERANCE)
    deep = (box[0] + ATTACH_TOLERANCE < point[0] < box[2] - ATTACH_TOLERANCE
            and box[1] + ATTACH_TOLERANCE < point[1] < box[3] - ATTACH_TOLERANCE)
    return near and not deep


def stroke_polyline(stroke: Stroke) -> list[Point]:
    return [stroke.start, *stroke.corners, *stroke.curve_controls, stroke.end]


def _point_box_gap(point: Point, box: Box) -> float:
    return math.hypot(max(box[0] - point[0], 0.0, point[0] - box[2]), max(box[1] - point[1], 0.0, point[1] - box[3]))


def _point_segment_gap(point: Point, a: Point, b: Point) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = dx * dx + dy * dy
    t = 0.0 if length == 0 else max(0.0, min(1.0, ((point[0] - a[0]) * dx + (point[1] - a[1]) * dy) / length))
    return math.hypot(point[0] - a[0] - t * dx, point[1] - a[1] - t * dy)


def _crosses(a: Point, b: Point, c: Point, d: Point) -> bool:
    def side(p: Point, q: Point, r: Point) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    return side(a, b, c) * side(a, b, d) <= 0 and side(c, d, a) * side(c, d, b) <= 0


def _segment_gap(box: Box, a: Point, b: Point) -> float:
    """Exact distance between a box and a segment; 0 when they touch or cross."""
    corners = [(box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3])]
    if _inside(a, box) or _inside(b, box) or any(
        _crosses(a, b, corners[i], corners[(i + 1) % 4]) for i in range(4)
    ):
        return 0.0
    # Separated convex shapes are closest at an endpoint of one of them.
    return min([_point_box_gap(a, box), _point_box_gap(b, box)] + [_point_segment_gap(c, a, b) for c in corners])


def classify(scene: Scene, budget: WorkBudget | None = None) -> Layout:
    """Decide what every primitive is: page, mask, pill, tag, container, node, connector or free.

    Each pass compares pairs of primitives, so its cost is charged to `budget` before it runs.
    """
    budget = budget or WorkBudget()
    canvas: Box = (0.0, 0.0, scene.width, scene.height)
    background = [s for s in scene.shapes if s.kind == "rect" and _contains_or_equal(shape_box(s), canvas)]
    painted = [s for s in background if s.paint.fill and not s.paint.fill.startswith("url(")]
    paper = painted[0].paint.fill if painted else "#ffffff"
    shapes = [s for s in scene.shapes if s not in background]

    # Paper-filled, unstroked rects directly under an identical shape are node masks.
    masks = {
        id(shape) for shape, following in zip(shapes, shapes[1:])
        if shape.kind == "rect" and _same_color(shape.paint.fill, paper) and shape.paint.stroke is None
        and shape_box(shape) == shape_box(following)
    }
    shapes = [s for s in shapes if id(s) not in masks]

    budget.spend(len(shapes) * (2 * len(shapes) + 3 * len(scene.texts) + 2 * len(scene.strokes)))
    # Unstroked fillers painted in their host's colour (squaring off a header's rounded
    # corners, say) add nothing a draw.io user would edit.
    fillers = {
        id(shape) for shape in shapes
        if shape.paint.stroke is None and any(
            host is not shape and _contains(shape_box(host), shape_box(shape))
            and _same_color(host.paint.fill, shape.paint.fill) for host in shapes)
        and not any(_inside(text_anchor(t), shape_box(shape)) for t in scene.texts)
    }
    shapes = [s for s in shapes if id(s) not in fillers]

    texts = sorted(scene.texts, key=lambda t: t.index)
    pills: dict[int, Shape] = {}
    pill_ids: set[int] = set()
    for shape in shapes:
        if shape.kind != "rect" or not _same_color(shape.paint.fill, paper) or shape.paint.stroke is not None:
            continue
        inside = [t for t in texts if t.index not in pills and _inside(text_anchor(t), shape_box(shape))]
        if inside:
            later = [t for t in inside if t.index > shape.index]
            pills[(later or inside)[0].index] = shape
            pill_ids.add(id(shape))
    shapes = [s for s in shapes if id(s) not in pill_ids]

    claimed: set[int] = set()  # text indexes with an owner
    tags: dict[int, tuple[Shape, Text]] = {}
    endpoints = [point for stroke in scene.strokes for point in (stroke.start, stroke.end)]
    for shape in shapes:
        unfilled = shape.paint.fill == "none" or _same_color(shape.paint.fill, paper)
        if shape.kind != "rect" or not unfilled or shape.paint.stroke is None:
            continue
        # A tag labels a filled box; an outlined box on bare paper or in an empty frame is a node.
        hosts = [o for o in shapes if o is not shape and _contains(shape_box(o), shape_box(shape))
                 and _area(shape_box(shape)) < TAG_AREA_RATIO * _area(shape_box(o))
                 and o.paint.fill != "none" and not _same_color(o.paint.fill, paper)]
        inside = [t for t in texts if _inside(text_anchor(t), shape_box(shape))]
        if hosts and len(inside) == 1 and not any(_touches(point, shape) for point in endpoints):
            tags[id(shape)] = (shape, inside[0])
            claimed.add(inside[0].index)
    tag_shapes = {key: value[0] for key, value in tags.items()}
    body = [s for s in shapes if id(s) not in tag_shapes]

    budget.spend(len(body) * len(body) + len(tags) * len(body)
                 + len(texts) * 2 * len(body) + len(scene.strokes) * 2 * len(body))
    container_shapes = [s for s in body if any(o is not s and _contains(shape_box(s), shape_box(o)) for o in body)]
    node_shapes = [s for s in body if s not in container_shapes]
    containers = [Container(s, [], []) for s in container_shapes]
    nodes = [Node(s, [], [], [], []) for s in node_shapes]
    for shape, text in tags.values():
        host = min((n for n in nodes if _contains(shape_box(n.shape), shape_box(shape))),
                   key=lambda n: _area(shape_box(n.shape)), default=None)
        if host is not None:
            host.tags.append((shape, text))
        else:
            claimed.discard(text.index)

    def innermost(items: list, point: Point):
        holding = [item for item in items if _inside(point, shape_box(item.shape))]
        return min(holding, key=lambda item: _area(shape_box(item.shape)), default=None)

    # Texts belong to the innermost node holding their anchor. A container takes its
    # top-band title now, and other text it holds only if no connector claims it.
    for text in texts:
        if text.index in claimed:
            continue
        anchor = text_anchor(text)
        owner = innermost(nodes, anchor)
        if owner is not None:
            owner.label.append(text)
            claimed.add(text.index)
            continue
        zone = innermost(containers, anchor)
        if zone is not None and anchor[1] - zone.shape.y <= TITLE_BAND:
            zone.texts.append(text)
            claimed.add(text.index)
    for node in nodes:
        columns = {(round(t.lines[0].x, 1), t.anchor) for t in node.label}
        if len(columns) > 1:
            node.child_texts, node.label = node.label, []

    targets: list[tuple[Ref, Shape]] = [(("node", i), n.shape) for i, n in enumerate(nodes)]
    targets += [(("container", i), c.shape) for i, c in enumerate(containers)]

    def attach(point: Point) -> Ref | None:
        touching = [(ref, s) for ref, s in targets if _touches(point, s)]
        if not touching:
            return None
        return min(touching, key=lambda item: (_area(shape_box(item[1])), item[1].index))[0]

    budget.spend(sum(len(stroke_polyline(stroke)) for stroke in scene.strokes) * len(body))
    connectors: list[Connector] = []
    for stroke in sorted(scene.strokes, key=lambda s: s.index):
        if stroke.marker_start is None and stroke.marker_end is None:
            holders = [h for h in [*nodes, *containers]
                       if all(_inside(p, shape_box(h.shape)) for p in stroke_polyline(stroke))]
            host = min(holders, key=lambda h: _area(shape_box(h.shape)), default=None)
            if host is not None:
                host.child_strokes.append(stroke)
                continue
        connectors.append(Connector(stroke, attach(stroke.start), attach(stroke.end), []))

    segments = sum(len(stroke_polyline(c.stroke)) for c in connectors)
    budget.spend(sum(1 for t in texts if t.index not in claimed) * (segments + len(containers)))
    free_texts: list[Text] = []
    for text in texts:
        if text.index in claimed:
            continue
        pill = pills.get(text.index)
        box = shape_box(pill) if pill is not None else text_box(text)
        best: tuple[float, int, Connector] | None = None
        for connector in connectors:
            # A masked label belongs to whatever line it sits on; bare text only labels a real
            # connection, not a loose divider, lane line or lifeline it happens to sit near.
            stroke = connector.stroke
            arrow = stroke.marker_start or stroke.marker_end or (connector.source and connector.target)
            if pill is None and not arrow:
                continue
            points = stroke_polyline(connector.stroke)
            gap = min(_segment_gap(box, a, b) for a, b in zip(points, points[1:]))
            if gap <= LABEL_DISTANCE and (best is None or (gap, connector.stroke.index) < best[:2]):
                best = (gap, connector.stroke.index, connector)
        zone = innermost(containers, text_anchor(text))
        if best is not None:
            best[2].labels.append((text, pill))
        elif zone is not None:
            zone.texts.append(text)
        else:
            free_texts.append(text)

    return Layout(paper, background, containers, nodes, connectors, free_texts, pills)


def _contains_or_equal(outer: Box, inner: Box) -> bool:
    return outer[0] <= inner[0] and outer[1] <= inner[1] and inner[2] <= outer[2] and inner[3] <= outer[3]


# --- draw.io emission --------------------------------------------------------

HEX_RE = re.compile(r"#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})")
RGB_RE = re.compile(r"rgba?\(\s*([^)]*)\)", re.IGNORECASE)
VAR_RE = re.compile(r"var\(\s*(--[\w-]+)\s*(?:,\s*([^)]*))?\)")
MAX_VAR_DEPTH = 4
MAX_VAR_LENGTH = 256


@dataclass(frozen=True)
class TextDefaults:
    color: str   # body color, used for currentColor
    family: str  # body font-family, inherited by text without one


def _rgb(color: str) -> tuple[float, float, float, float] | None:
    color = color.strip()
    match = HEX_RE.fullmatch(color)
    if match:
        digits = match.group(1)
        if len(digits) == 3:
            digits = "".join(c * 2 for c in digits)
        return (int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16), 1.0)
    match = RGB_RE.fullmatch(color)
    if match:
        parts = [p for p in re.split(r"[\s,/]+", match.group(1).strip()) if p]
        if len(parts) in (3, 4) and all(NUMBER_RE.fullmatch(p.rstrip("%")) for p in parts):
            values = [float(p.rstrip("%")) * (2.55 if p.endswith("%") and i < 3 else 0.01 if p.endswith("%") else 1)
                      for i, p in enumerate(parts)]
            alpha = values[3] if len(values) == 4 else 1.0
            return (*(max(0.0, min(255.0, v)) for v in values[:3]), max(0.0, min(1.0, alpha)))
    return None


def composite(color: str | None, paper: str, alpha: float = 1.0) -> str:
    """A solid #rrggbb for draw.io: translucent paint (rgba, fill- or stroke-opacity) is
    composited over the paper. Only validated paint reaches here (see paint_value)."""
    if color is None or color.strip().lower() in ("none", "transparent") or color.strip().startswith("url("):
        return "none"
    rgba = _rgb(color)
    if rgba is None:
        if not COLOR_NAME_RE.fullmatch(color.strip()):
            raise DrawioExportError(f"unsupported colour: {color.strip()[:80]}")
        if alpha >= 1:
            return color.strip().lower()
        rgba = (0.0, 0.0, 0.0, 1.0) if color.strip().lower() == "black" else (255.0, 255.0, 255.0, 1.0)
    base = _rgb(paper) or (255, 255, 255, 1.0)
    r, g, b, a = rgba
    a *= alpha
    mixed = (math.floor(c * a + p * (1 - a) + 0.5) for c, p in zip((r, g, b), base[:3]))
    return "#" + "".join(f"{int(c):02x}" for c in mixed)


def _resolve_vars(value: str, tokens: dict[str, str], depth: int = 0) -> str:
    if depth >= MAX_VAR_DEPTH or len(value) > MAX_VAR_LENGTH:
        return value

    def substitute(match: re.Match[str]) -> str:
        found = tokens.get(match.group(1), match.group(2) or "")
        return _resolve_vars(found, tokens, depth + 1)[:MAX_VAR_LENGTH]

    return VAR_RE.sub(substitute, value)[:MAX_VAR_LENGTH]


def text_defaults(html: str) -> TextDefaults:
    """Read the page's body color and font-family, resolving :root custom properties."""
    export_svg = load_export_svg()
    tokens: dict[str, str] = {}
    values: dict[str, str] = {}
    pending = list(export_svg._html_css_rules(html))
    ordered = []
    while pending:
        rule = pending.pop(0)
        if rule.group:
            pending[0:0] = rule.children
        elif not rule.statement and not rule.selector.startswith("@"):
            ordered.append(rule)
    for rule in ordered:
        parts = [p.strip().lower() for p in export_svg.selector_list_parts(rule.selector)]
        if not any(p in (":root", "html", "body") for p in parts):
            continue
        for declaration in rule.css[rule.start:rule.end].split(";"):
            name, colon, value = declaration.partition(":")
            name = name.strip()
            if not colon:
                continue
            if name.startswith("--"):
                tokens[name] = value.strip()
            elif name.lower() in ("color", "font-family"):
                values[name.lower()] = value.strip()
    color = _resolve_vars(values.get("color", "#000000"), tokens)
    try:
        color = paint_value(color) or "#000000"
    except DrawioExportError:
        color = "#000000"  # inherit, initial and the like: SVG falls back to black too
    if color in ("none", "currentcolor") or color.startswith("url("):
        color = "#000000"
    family = _font_family(_resolve_vars(values.get("font-family", ""), tokens)) or "Helvetica"
    return TextDefaults(color, family)


def fmt(value: float) -> str:
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def style(*flags: str, **pairs: object) -> str:
    items = list(flags) + [f"{key.replace('_', '-') if key.startswith('_') else key}={value}"
                           for key, value in pairs.items() if value is not None]
    return ";".join(items) + ";"


def _escape(text: str) -> str:
    return html_lib.escape(text, quote=False)


def _span(text: str, family: str, size: float, color: str, weight: str | None, spacing: str | None) -> str:
    css = [f"font-family:{family}", f"font-size:{fmt(size)}px", f"color:{color}"]
    if weight:
        css.append(f"font-weight:{weight}")
    if spacing:
        css.append(f"letter-spacing:{spacing}")
    return f'<span style="{";".join(css)}">{_escape(text)}</span>'


class PageWriter:
    """Emit one draw.io page; ids are p<page>-<seq> in emission order."""

    def __init__(self, layout: Layout, page: int, defaults: TextDefaults) -> None:
        self.layout = layout
        self.page = page
        self.defaults = defaults
        self.sequence = 0
        self.cells: list[str] = []
        self.ids: dict[Ref, str] = {}

    def next_id(self) -> str:
        self.sequence += 1
        return f"p{self.page}-{self.sequence}"

    def color(self, value: str | None, alpha: float = 1.0) -> str:
        if value is not None and value.strip().lower() == "currentcolor":
            value = self.defaults.color
        return composite(value, self.layout.paper, alpha)

    def run_color(self, run: Run) -> str:
        return "#000000" if run.fill is None and run.fill_opacity >= 1 else self.color(run.fill or "#000000", run.fill_opacity)

    def text_color(self, text: Text) -> str:
        return self.run_color(text.lines[0].runs[0]) if text.lines[0].runs else "#000000"

    def family(self, item: Text | Run) -> str:
        return item.family or self.defaults.family

    def vertex(self, value: str, cell_style: str, box: Box, parent: str = "1", origin: Point = (0.0, 0.0),
               cell_id: str | None = None, connectable: bool = True) -> str:
        cell_id = cell_id or self.next_id()
        extra = "" if connectable else ' connectable="0"'
        self.cells.append(
            f'<mxCell id="{cell_id}" value="{html_lib.escape(value)}" style="{html_lib.escape(cell_style)}" '
            f'vertex="1"{extra} parent="{parent}"><mxGeometry x="{fmt(box[0] - origin[0])}" y="{fmt(box[1] - origin[1])}" '
            f'width="{fmt(box[2] - box[0])}" height="{fmt(box[3] - box[1])}" as="geometry"/></mxCell>'
        )
        return cell_id

    def paint_style(self, paint: Paint) -> dict[str, object]:
        pairs: dict[str, object] = {
            "fillColor": self.color(paint.fill, paint.fill_opacity),
            "strokeColor": self.color(paint.stroke, paint.stroke_opacity),
            "strokeWidth": fmt(paint.stroke_width) if paint.stroke else None,
        }
        if paint.dash:
            pairs.update(dashed=1, dashPattern=paint.dash, fixDash=1)
        if paint.opacity < 1:
            pairs["opacity"] = round(paint.opacity * 100)
        return pairs

    def shape_style(self, shape: Shape) -> str:
        paint = self.paint_style(shape.paint)
        if shape.kind == "rect":
            if shape.rx > 0:
                return style("rounded=1", "absoluteArcSize=1", f"arcSize={fmt(2 * shape.rx)}", "html=1", **paint)
            return style("rounded=0", "html=1", **paint)
        if shape.kind == "ellipse":
            return style("ellipse", "html=1", **paint)
        kind = _polygon_kind(shape)
        if kind == "rhombus":
            return style("rhombus", "html=1", **paint)
        if kind in ("east", "west", "north", "south"):
            return style("triangle", f"direction={kind}", "html=1", **paint)
        return style(f"shape={_stencil(shape)}", "html=1", **paint)

    def text_value(self, text: Text) -> str:
        return "<br>".join(
            "".join(_span(run.text, self.family(run), run.size, self.run_color(run), run.weight, run.letter_spacing)
                    for run in line.runs)
            for line in text.lines)

    def text_style(self, text: Text, background: str | None) -> str:
        align = {"start": "left", "middle": "center", "end": "right"}[text.anchor]
        return style("text", "html=1", "whiteSpace=nowrap", "spacing=0", "strokeColor=none",
                     f"fillColor={background or 'none'}", f"align={align}", "verticalAlign=top",
                     fontSize=fmt(text.size), fontColor=self.text_color(text), fontFamily=self.family(text),
                     fontStyle=2 if text.italic else None)

    def text_cell(self, text: Text, parent: str = "1", origin: Point = (0.0, 0.0)) -> None:
        pill = self.layout.pills.get(text.index)
        box = shape_box(pill) if pill is not None else _glyph_box(text)
        background = self.color(pill.paint.fill) if pill is not None else None
        self.vertex(self.text_value(text), self.text_style(text, background), _glyph_box(text) if pill is None else box,
                    parent, origin, connectable=False)

    def stroke_cell(self, stroke: Stroke, parent: str = "1", origin: Point = (0.0, 0.0),
                    source: Ref | None = None, target: Ref | None = None) -> str:
        pairs = self.paint_style(stroke.paint)
        pairs.pop("fillColor", None)
        pairs.update(
            endArrow=stroke.marker_end or "none", startArrow=stroke.marker_start or "none",
            endFill=1, startFill=1, endSize=5, startSize=5,
        )
        flags = ["edgeStyle=none", "html=1"]
        if stroke.corners:
            flags += ["rounded=1", "arcSize=16"]
        if stroke.curve_controls:
            flags.append("curved=1")
        if stroke.hop:
            flags += ["jumpStyle=arc", "jumpSize=16"]
        attrs = ""
        for end, ref, prefix in ((stroke.start, source, "exit"), (stroke.end, target, "entry")):
            if ref is None:
                continue
            shape = (self.layout.nodes[ref[1]].shape if ref[0] == "node" else self.layout.containers[ref[1]].shape)
            pairs[f"{prefix}X"] = fmt((end[0] - shape.x) / shape.w) if shape.w else "0"
            pairs[f"{prefix}Y"] = fmt((end[1] - shape.y) / shape.h) if shape.h else "0"
            pairs[f"{prefix}Dx"] = 0
            pairs[f"{prefix}Dy"] = 0
            pairs[f"{prefix}Perimeter"] = 0
            attrs += f' {"source" if prefix == "exit" else "target"}="{self.ids[ref]}"'
        cell_id = self.next_id()
        waypoints = [*stroke.corners, *stroke.curve_controls]
        points = "".join(f'<mxPoint x="{fmt(p[0] - origin[0])}" y="{fmt(p[1] - origin[1])}"/>' for p in waypoints)
        self.cells.append(
            f'<mxCell id="{cell_id}" style="{html_lib.escape(style(*flags, **pairs))}" edge="1" parent="{parent}"{attrs}>'
            f'<mxGeometry relative="1" as="geometry">'
            f'<mxPoint x="{fmt(stroke.start[0] - origin[0])}" y="{fmt(stroke.start[1] - origin[1])}" as="sourcePoint"/>'
            f'<mxPoint x="{fmt(stroke.end[0] - origin[0])}" y="{fmt(stroke.end[1] - origin[1])}" as="targetPoint"/>'
            + (f'<Array as="points">{points}</Array>' if points else "")
            + "</mxGeometry></mxCell>"
        )
        return cell_id

    def edge_label(self, connector: Connector, edge_id: str, text: Text, pill: Shape | None) -> None:
        box = shape_box(pill) if pill is not None else _glyph_box(text)
        centre = ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)
        polyline = [connector.stroke.start, *connector.stroke.corners, *connector.stroke.curve_controls,
                    connector.stroke.end]
        along, nearest, total = _project(polyline, centre)
        relative = 0.0 if total == 0 else 2 * along / total - 1
        background = self.color(pill.paint.fill) if pill is not None else "none"
        label_style = style("edgeLabel", "html=1", "align=center", "verticalAlign=middle", "resizable=0", "points=[]",
                            labelBackgroundColor=background, fontSize=fmt(text.size),
                            fontColor=self.text_color(text), fontFamily=self.family(text))
        self.cells.append(
            f'<mxCell id="{self.next_id()}" value="{html_lib.escape(self.text_value(text))}" '
            f'style="{html_lib.escape(label_style)}" vertex="1" connectable="0" parent="{edge_id}">'
            f'<mxGeometry x="{fmt(relative)}" relative="1" as="geometry">'
            f'<mxPoint x="{fmt(centre[0] - nearest[0])}" y="{fmt(centre[1] - nearest[1])}" as="offset"/>'
            f"</mxGeometry></mxCell>"
        )

    def node_cell(self, ref: Ref, node: Node) -> None:
        shape = node.shape
        cell_style = self.shape_style(shape)
        value = ""
        if node.label:
            ordered = sorted(node.label, key=lambda t: (t.lines[0].y, t.index))
            first = ordered[0]
            blocks = []
            previous: Text | None = None
            for text in ordered:
                # Each block is one line box of its own size at line-height 1.2: its baseline sits
                # 0.95 * size below its top and 0.25 * size above its bottom.
                css = f"font-size:{fmt(text.size)}px;line-height:1.2"
                if previous is not None:
                    gap = text.lines[0].y - previous.lines[-1].y - 0.25 * previous.size - 0.95 * text.size
                    css = f"margin-top:{fmt(max(0.0, gap))}px;" + css
                blocks.append(f'<div style="{css}">{self.text_value(text)}</div>')
                previous = text
            value = "".join(blocks)
            align = {"start": "left", "middle": "center", "end": "right"}[first.anchor]
            top = max(0.0, first.lines[0].y - shape.y - first.size * 0.95)
            cell_style += style("whiteSpace=wrap", f"align={align}", "verticalAlign=top", "spacing=0",
                                f"spacingTop={fmt(top)}", fontFamily=self.family(first), fontSize=fmt(first.size),
                                fontColor=self.text_color(first))
            if align == "left":
                cell_style += style(f"spacingLeft={fmt(first.lines[0].x - shape.x)}")
            elif align == "right":
                cell_style += style(f"spacingRight={fmt(shape.x + shape.w - first.lines[0].x)}")
        cell_id = self.vertex(value, cell_style, shape_box(shape), cell_id=self.ids[ref])
        origin = (shape.x, shape.y)
        for tag_shape, tag_text in node.tags:
            tag_style = self.shape_style(tag_shape) + style(
                "spacing=0", "whiteSpace=nowrap", fontSize=fmt(tag_text.size), fontColor=self.text_color(tag_text),
                fontFamily=self.family(tag_text))
            self.vertex(self.text_value(tag_text), tag_style, shape_box(tag_shape), cell_id, origin, connectable=False)
        for text in node.child_texts:
            self.text_cell(text, cell_id, origin)
        for stroke in node.child_strokes:
            self.stroke_cell(stroke, cell_id, origin)

    def write(self) -> list[str]:
        layout = self.layout
        for index, _ in enumerate(layout.containers):
            self.ids[("container", index)] = self.next_id()
        for index, _ in enumerate(layout.nodes):
            self.ids[("node", index)] = self.next_id()
        for index, container in enumerate(layout.containers):
            shape = container.shape
            cell_id = self.vertex("", self.shape_style(shape), shape_box(shape), cell_id=self.ids[("container", index)])
            for text in container.texts:
                self.text_cell(text, cell_id, (shape.x, shape.y))
            for stroke in container.child_strokes:
                self.stroke_cell(stroke, cell_id, (shape.x, shape.y))
        for connector in layout.connectors:
            edge_id = self.stroke_cell(connector.stroke, source=connector.source, target=connector.target)
            for text, pill in connector.labels:
                self.edge_label(connector, edge_id, text, pill)
        for index, node in enumerate(layout.nodes):
            self.node_cell(("node", index), node)
        for text in layout.free_texts:
            self.text_cell(text)
        return self.cells


def _glyph_box(text: Text) -> Box:
    """Geometry for a text cell: top-aligned so the first baseline lands where the SVG put it."""
    left, _, right, _ = text_box(text)
    first, last = text.lines[0], text.lines[-1]
    return (left, first.y - text.size * 0.95, right, last.y + text.size * 0.3)


def _project(polyline: list[Point], point: Point) -> tuple[float, Point, float]:
    """Distance along the polyline of its point nearest to `point`, that point, and the total length."""
    best: tuple[float, float, Point] | None = None
    total = 0.0
    for a, b in zip(polyline, polyline[1:]):
        dx, dy = b[0] - a[0], b[1] - a[1]
        length = math.hypot(dx, dy)
        t = 0.0 if length == 0 else max(0.0, min(1.0, ((point[0] - a[0]) * dx + (point[1] - a[1]) * dy) / length ** 2))
        nearest = (a[0] + t * dx, a[1] + t * dy)
        gap = math.hypot(point[0] - nearest[0], point[1] - nearest[1])
        if best is None or gap < best[0]:
            best = (gap, total + t * length, nearest)
        total += length
    assert best is not None
    return best[1], best[2], total


def _polygon_kind(shape: Shape) -> str | None:
    points = shape.points
    x0, y0, x1, y1 = shape.x, shape.y, shape.x + shape.w, shape.y + shape.h
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2

    def near(a: float, b: float) -> bool:
        return abs(a - b) <= 0.5

    if shape.kind == "polygon" and len(points) == 4:
        expected = [(cx, y0), (x1, cy), (cx, y1), (x0, cy)]
        if all(any(near(p[0], e[0]) and near(p[1], e[1]) for p in points) for e in expected):
            return "rhombus"
    if shape.kind == "polygon" and len(points) == 3:
        xs = sorted(p[0] for p in points)
        ys = sorted(p[1] for p in points)
        if near(xs[0], xs[1]) and not near(xs[1], xs[2]):
            return "east"
        if near(xs[1], xs[2]) and not near(xs[0], xs[1]):
            return "west"
        if near(ys[0], ys[1]) and not near(ys[1], ys[2]):
            return "south"
        if near(ys[1], ys[2]) and not near(ys[0], ys[1]):
            return "north"
    return None


def _stencil(shape: Shape) -> str:
    """draw.io stencil(...) for an arbitrary outline: deflate-raw + base64 of URI-encoded stencil XML."""
    steps = []
    for position, (px, py) in enumerate(shape.points):
        tag = "move" if position == 0 else "line"
        steps.append(f'<{tag} x="{fmt(px - shape.x)}" y="{fmt(py - shape.y)}"/>')
    xml = (f'<shape w="{fmt(shape.w)}" h="{fmt(shape.h)}" aspect="variable" strokewidth="inherit">'
           f'<foreground><path>{"".join(steps)}<close/></path><fillstroke/></foreground></shape>')
    compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
    packed = compressor.compress(urllib.parse.quote(xml, safe="~()*!.'").encode("ascii")) + compressor.flush()
    return f"stencil({base64.b64encode(packed).decode('ascii')})"


def page_xml(layout: Layout, name: str, page: int, width: float, height: float, defaults: TextDefaults) -> str:
    cells = PageWriter(layout, page, defaults).write()
    return (
        f'<diagram id="p{page}" name="{html_lib.escape(name)}">'
        f'<mxGraphModel dx="0" dy="0" grid="0" gridSize="8" guides="1" tooltips="1" connect="1" arrows="1" '
        f'fold="1" page="1" pageScale="1" pageWidth="{fmt(width)}" pageHeight="{fmt(height)}" '
        f'background="{html_lib.escape(composite(layout.paper, "#ffffff"))}" math="0" shadow="0">'
        '<root><mxCell id="0"/><mxCell id="1" parent="0"/>' + "".join(cells) + "</root></mxGraphModel></diagram>"
    )


def convert(html: str, source_name: str) -> str:
    """Convert source HTML to a draw.io document string."""
    defaults = text_defaults(html)
    spans = live_svg_spans(html)
    css = read_document_css(html, [start for start, _ in spans])
    budget = WorkBudget()
    pages = []
    for index, (start, end) in enumerate(spans, start=1):
        root = parse_svg(html[start:end])
        check_supported(html, start, root, source_name, css, budget)
        scene = collect(root)
        name = (scene.title or "").strip() or f"Page {index}"
        pages.append(page_xml(classify(scene, budget), name, index, scene.width, scene.height, defaults))
    document = '<mxfile host="diagram-design">' + "".join(pages) + "</mxfile>\n"
    try:
        ET.fromstring(document)
    except ET.ParseError as exc:
        raise DrawioExportError(f"generated draw.io document is not well-formed XML: {exc}") from exc
    return document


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
