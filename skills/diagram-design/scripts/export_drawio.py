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
