#!/usr/bin/env python3
"""Export a diagram-design HTML file to an editable draw.io document.

Each live top-level <svg> becomes one draw.io page: boxes become vertices,
arrows become edges attached to the boxes they touch, and labels stay
editable. The input is untrusted: it is never rendered, fetched or executed,
and every size is bounded. See references/export-drawio.md.
"""

from __future__ import annotations

import argparse
import importlib.util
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


def extract_live_svgs(html: str) -> list[str]:
    """Return every live top-level <svg> element, in document order."""
    export_svg = load_export_svg()
    masked = _mask_templates(export_svg.mask_opaque_html(html, styles=True))
    found: list[str] = []
    start = None
    depth = 0
    for tag in export_svg.SVG_TAG_RE.finditer(masked):
        token = tag.group(0)
        if token.startswith("</"):
            if start is None:
                continue
            depth -= 1
            if depth == 0:
                found.append(html[start:tag.end()])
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
    for number, fragment in enumerate(extract_live_svgs(html), start=1):
        parse_svg(fragment)
        pages.append(f'<diagram id="p{number}" name="Page {number}"><mxGraphModel><root>'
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
