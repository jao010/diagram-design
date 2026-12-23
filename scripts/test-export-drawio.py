#!/usr/bin/env python3
"""Regression tests for the editable draw.io export.

Covers the packaged helper at skills/diagram-design/scripts/export_drawio.py
and the contract documented in references/export.md (Editable draw.io export).
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import re
import shutil
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / "skills/diagram-design/scripts/export_drawio.py"
ASSETS = ROOT / "skills/diagram-design/assets"


def load_helper():
    spec = importlib.util.spec_from_file_location("diagram_design_export_drawio", HELPER)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {HELPER}")
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolves annotations through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


H = load_helper()


def run(*args: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = H.main(list(args))
    return code, out.getvalue(), err.getvalue()


def page(svg: str, head: str = "") -> str:
    return f"<!doctype html><html><head>{head}</head><body>{svg}</body></html>"


MINIMAL_SVG = '<svg viewBox="0 0 100 50"><rect x="10" y="10" width="40" height="20" fill="#ffffff" stroke="#2d3142"/></svg>'


class TempDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="drawio-export-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name: str, text: str) -> Path:
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return path

    def export(self, html: str, name: str = "diagram.html") -> tuple[int, str, str, Path]:
        source = self.write(name, html)
        out = self.tmp / (Path(name).stem + ".drawio")
        code, stdout, stderr = run(str(source), str(out))
        return code, stdout, stderr, out


class ExportDrawioCliTests(TempDirTestCase):
    def test_missing_source_is_refused(self) -> None:
        code, _, err = run(str(self.tmp / "nope.html"))
        self.assertEqual(code, 2)
        self.assertIn("error: source not found", err)

    def test_gallery_is_refused(self) -> None:
        code, _, err = run(str(ASSETS / "index.html"), str(self.tmp / "x.drawio"))
        self.assertEqual(code, 2)
        self.assertIn("gallery", err)
        self.assertFalse((self.tmp / "x.drawio").exists())

    def test_oversized_input_is_refused(self) -> None:
        html = page(MINIMAL_SVG)
        padding = 8 * 1024 * 1024 + 1 - len(html.encode("utf-8")) - len("<!---->")
        code, _, err, out = self.export(html + "<!--" + "x" * padding + "-->")
        self.assertEqual(code, 2)
        self.assertIn("maximum is 8388608 bytes", err)
        self.assertFalse(out.exists())

    def test_html_without_svg_is_refused(self) -> None:
        code, _, err, _ = self.export(page("<p>no diagram</p>"))
        self.assertEqual(code, 2)
        self.assertIn("error: no <svg> block found in source", err)

    def test_svg_in_comment_script_template_is_not_live(self) -> None:
        html = page(
            "<!-- <svg viewBox='0 0 1 1'></svg> -->"
            "<script>const s = '<svg viewBox=\"0 0 1 1\"></svg>';</script>"
            "<template><svg viewBox='0 0 1 1'></svg></template>"
            + MINIMAL_SVG
        )
        self.assertEqual(H.extract_live_svgs(html), [MINIMAL_SVG])

    def test_dtd_and_entity_are_refused(self) -> None:
        for fragment in (
            '<svg viewBox="0 0 1 1"><!DOCTYPE x></svg>',
            '<svg viewBox="0 0 1 1"><!entity x "y"></svg>',
        ):
            with self.subTest(fragment=fragment):
                with self.assertRaisesRegex(H.DrawioExportError, "DTD and entity declarations are not supported"):
                    H.parse_svg(fragment)

    def test_more_than_100_svgs_is_refused(self) -> None:
        code, _, err, _ = self.export(page(MINIMAL_SVG * 101))
        self.assertEqual(code, 2)
        self.assertIn("source has 101 diagrams; maximum is 100", err)

    def test_element_cap_is_enforced(self) -> None:
        fragment = '<svg viewBox="0 0 1 1">' + '<rect width="1" height="1"/>' * 10_001 + "</svg>"
        with self.assertRaisesRegex(H.DrawioExportError, "diagram has 10001 elements; maximum is 10000"):
            H.parse_svg(fragment)

    def test_duplicate_attribute_keeps_first(self) -> None:
        root = H.parse_svg('<svg viewBox="0 0 10 10"><rect x="1" x="9" width="2" height="2"/></svg>')
        self.assertEqual(root[0].get("x"), "1")

    def test_entities_decode_once(self) -> None:
        root = H.parse_svg('<svg viewBox="0 0 10 10"><text>a&amp;amp;b&nbsp;c</text></svg>')
        self.assertEqual(root[0].text, "a&amp;b c")

    def test_quoted_gt_in_attribute(self) -> None:
        root = H.parse_svg('<svg viewBox="0 0 10 10"><text data-x="a>b">ok</text></svg>')
        self.assertEqual(root[0].text, "ok")
        self.assertEqual(root[0].get("data-x"), "a>b")

    def test_existing_destination_is_refused(self) -> None:
        source = self.write("diagram.html", page(MINIMAL_SVG))
        out = self.write("diagram.drawio", "hand edited")
        code, _, err = run(str(source), str(out))
        self.assertEqual(code, 2)
        self.assertIn("already exists; pass another output path or remove it first", err)
        self.assertEqual(out.read_text(encoding="utf-8"), "hand edited")

    def test_unwritable_destination_is_refused(self) -> None:
        source = self.write("diagram.html", page(MINIMAL_SVG))
        code, _, err = run(str(source), str(self.tmp / "missing" / "out.drawio"))
        self.assertEqual(code, 2)
        self.assertIn("error: cannot write", err)
        self.assertNotIn("Traceback", err)

    def test_default_output_is_next_to_source(self) -> None:
        source = self.write("diagram.html", page(MINIMAL_SVG))
        code, stdout, err = run(str(source))
        expected = self.tmp / "diagram.drawio"
        self.assertEqual(code, 0, err)
        self.assertEqual(stdout.strip(), str(expected))
        document = ET.fromstring(expected.read_text(encoding="utf-8"))
        self.assertEqual(document.tag, "mxfile")
        self.assertEqual(len(document.findall("diagram")), 1)


CSS_REFUSAL = "CSS-styled diagrams are not supported by the draw.io export yet"


class ExportDrawioGateTests(TempDirTestCase):
    def assert_refused(self, html: str, message: str) -> None:
        code, _, err, out = self.export(html)
        self.assertEqual(code, 2, err)
        self.assertIn(message, err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(out.exists())

    def test_class_styled_examples_are_refused(self) -> None:
        for name in ("example-data-flow.html", "example-process.html"):
            with self.subTest(name=name):
                code, _, err = run(str(ASSETS / name), str(self.tmp / f"{name}.drawio"))
                self.assertEqual(code, 2)
                self.assertIn(f"{name}: {CSS_REFUSAL}", err)

    def test_page_rule_targeting_svg_text_is_refused(self) -> None:
        svg = '<svg viewBox="0 0 10 10"><text x="1" y="5">a</text></svg>'
        self.assert_refused(page(svg, "<style>svg text { fill: red; }</style>"), CSS_REFUSAL)

    def test_root_rule_painting_beyond_color_and_font_is_refused(self) -> None:
        self.assert_refused(page(MINIMAL_SVG, "<style>svg { fill: red; }</style>"), CSS_REFUSAL)

    def test_svg_local_style_element_is_refused(self) -> None:
        svg = '<svg viewBox="0 0 10 10"><style>rect { fill: red; }</style><rect width="2" height="2"/></svg>'
        self.assert_refused(page(svg), CSS_REFUSAL)

    def test_inline_paint_style_on_element_is_refused(self) -> None:
        svg = '<svg viewBox="0 0 10 10"><rect width="2" height="2" style="fill: red"/></svg>'
        self.assert_refused(page(svg), CSS_REFUSAL)

    def test_class_on_any_element_is_refused(self) -> None:
        svg = '<svg viewBox="0 0 10 10"><rect class="node" width="2" height="2"/></svg>'
        self.assert_refused(page(svg), CSS_REFUSAL)

    def test_inherited_paint_on_an_ancestor_is_refused(self) -> None:
        html = page(f'<div class="frame">{MINIMAL_SVG}</div>', "<style>.frame { stroke: red; }</style>")
        self.assert_refused(html, CSS_REFUSAL)

    def test_universal_paint_rule_is_refused(self) -> None:
        self.assert_refused(page(MINIMAL_SVG, "<style>* { opacity: 0.5; }</style>"), CSS_REFUSAL)

    def test_root_layout_style_page_chrome_and_tokens_pass(self) -> None:
        svg = MINIMAL_SVG.replace("<svg ", '<svg style="min-width:1280px" ', 1)
        head = (
            "<style>:root { --ink: #2d3142; --font: 'Geist', sans-serif; }"
            " body { color: var(--ink); font-family: var(--font); background: #f5f5f5; }"
            " .header-eyebrow { font-size: 10px; } .container { margin: 0 auto; }"
            " code { font-family: monospace; } svg { width: 100%; display: block; }</style>"
        )
        code, _, err, out = self.export(page(svg, head))
        self.assertEqual(code, 0, err)
        self.assertTrue(out.exists())

    def test_icons_are_refused(self) -> None:
        for inner in (
            '<use href="#i"/>',
            '<image href="x.png" width="1" height="1"/>',
            '<svg viewBox="0 0 1 1"><rect width="1" height="1"/></svg>',
            "<foreignObject width='1' height='1'></foreignObject>",
        ):
            with self.subTest(inner=inner):
                self.assert_refused(
                    page(f'<svg viewBox="0 0 10 10">{inner}</svg>'),
                    "icons (<use>, <image>, nested <svg>, <foreignObject>) are not supported",
                )

    def test_non_translate_transforms_are_refused(self) -> None:
        for transform in ("rotate(10)", "scale(2)", "matrix(1 0 0 1 0 0)", "skewX(5)", "translate(1 2) rotate(3)"):
            with self.subTest(transform=transform):
                svg = f'<svg viewBox="0 0 10 10"><g transform="{transform}"><rect width="1" height="1"/></g></svg>'
                self.assert_refused(page(svg), f"transform '{transform}' is not supported; only translate() is")

    def test_translate_transforms_pass(self) -> None:
        svg = '<svg viewBox="0 0 10 10"><g transform="translate(24 96)"><g transform="translate(1,2)"><rect width="1" height="1"/></g></g></svg>'
        code, _, err, _ = self.export(page(svg))
        self.assertEqual(code, 0, err)

    def test_non_finite_and_huge_numbers_are_refused(self) -> None:
        for value in ("1e400", "nan", "inf", "-inf", "1000001", "abc"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(H.DrawioExportError, "non-finite or out-of-range number"):
                    H.number(value)

    def test_number_accepts_px_and_default(self) -> None:
        self.assertEqual(H.number("12.5px"), 12.5)
        self.assertEqual(H.number(None, 3.0), 3.0)
        self.assertEqual(H.number("-1e6"), -1_000_000)

    def test_css_gate_tracks_export_svg_helpers(self) -> None:
        export_svg = H.load_export_svg()
        for name in ("html_tokens", "_html_css_rules", "selector_list_parts", "_rewrite_start_tags"):
            with self.subTest(name=name):
                self.assertTrue(callable(getattr(export_svg, name, None)))


def scene(svg: str):
    return H.collect(H.parse_svg(svg))


ARROW_DEFS = (
    "<defs>"
    '<marker id="arrow" markerWidth="8" markerHeight="6" refX="7" refY="3" orient="auto"><polygon points="0 0, 8 3, 0 6" fill="#4f5d75"/></marker>'
    '<marker id="dot" markerWidth="6" markerHeight="6" refX="3" refY="3"><circle cx="3" cy="3" r="2" fill="#4f5d75"/></marker>'
    '<marker id="gem" markerWidth="8" markerHeight="8" refX="4" refY="4"><polygon points="0 4, 4 0, 8 4, 4 8" fill="#4f5d75"/></marker>'
    "</defs>"
)


class ExportDrawioCollectTests(unittest.TestCase):
    def test_parse_path_orthogonal_with_rounded_corners(self) -> None:
        g = H.parse_path("M 216,256 H 344 Q 352,256 352,264 V 360")
        self.assertEqual((g.start, g.end, g.corners), ((216, 256), (352, 360), ((352, 256),)))
        self.assertFalse(g.closed)

    def test_parse_path_relative_and_implicit_repeats(self) -> None:
        g = H.parse_path("m10 10 l5 0 5 5")
        self.assertEqual((g.start, g.end), ((10, 10), (20, 15)))
        self.assertEqual(g.corners, ((15, 10),))

    def test_parse_path_implicit_lineto_after_moveto(self) -> None:
        g = H.parse_path("M 588 284 L 624 284 L 624 316 L 588 316")
        self.assertEqual(g.end, (588, 316))
        self.assertEqual(g.corners, ((624, 284), (624, 316)))

    def test_parse_path_arc_hop_sets_flag(self) -> None:
        g = H.parse_path("M 640,296 V 344 Q 640,352 648,352 H 888 a 8,8 0 0,1 16,0 H 1112 Q 1120,352 1120,360 V 400")
        self.assertTrue(g.hop)
        self.assertEqual(g.corners, ((640, 352), (1120, 352)))
        self.assertEqual(g.end, (1120, 400))

    def test_parse_path_step_keeps_the_curve_end_when_it_turns_again(self) -> None:
        g = H.parse_path("M 640,320 H 702 Q 710,320 710,328 H 780")
        self.assertEqual(g.corners, ((710, 320), (710, 328)))

    def test_parse_path_cubic_records_controls(self) -> None:
        g = H.parse_path("M 420 160 C 420 96, 200 96, 200 160")
        self.assertEqual((g.start, g.end), ((420, 160), (200, 160)))
        self.assertEqual(g.curve_controls, ((420, 96), (200, 96)))

    def test_parse_path_closed(self) -> None:
        g = H.parse_path("M 0 0 H 10 V 10 Z")
        self.assertTrue(g.closed)
        self.assertEqual(g.points, ((0, 0), (10, 0), (10, 10)))

    def test_path_token_cap(self) -> None:
        with self.assertRaisesRegex(H.DrawioExportError, "path has 10003 tokens; maximum is 10000"):
            H.parse_path("M 0 0" + " 1" * 10_000)

    def test_malformed_path_is_refused(self) -> None:
        for d in ("L 1 1", "M 0", "M 0 0 X 1", "M 0 0 L 1e400 0"):
            with self.subTest(d=d):
                with self.assertRaises(H.DrawioExportError):
                    H.parse_path(d)

    def test_translate_accumulates_through_nested_groups(self) -> None:
        s = scene('<svg viewBox="0 0 100 100"><g transform="translate(10,0)"><g transform="translate(5 5)">'
                  '<rect x="1" y="0" width="4" height="4" fill="#fff"/></g></g></svg>')
        self.assertEqual((s.shapes[0].x, s.shapes[0].y), (16, 5))

    def test_hidden_elements_are_skipped(self) -> None:
        s = scene('<svg viewBox="0 0 100 100">'
                  '<rect display="none" width="4" height="4" fill="#fff"/>'
                  '<rect visibility="hidden" width="4" height="4" fill="#fff"/>'
                  '<g opacity="0"><rect width="4" height="4" fill="#fff"/></g>'
                  '<rect width="4" height="4" fill="none" stroke="none"/>'
                  '<rect x="9" width="4" height="4" fill="#fff"/></svg>')
        self.assertEqual([shape.x for shape in s.shapes], [9])

    def test_viewbox_origin_is_subtracted(self) -> None:
        s = scene('<svg viewBox="0 48 100 100"><rect x="0" y="58" width="4" height="4" fill="#fff"/></svg>')
        self.assertEqual(s.shapes[0].y, 10)
        self.assertEqual((s.width, s.height), (100, 100))

    def test_full_canvas_percent_rect_resolves_against_viewbox(self) -> None:
        s = scene('<svg viewBox="0 48 1280 680"><rect y="48" width="100%" height="100%" fill="#f5f5f5"/></svg>')
        shape = s.shapes[0]
        self.assertEqual((shape.x, shape.y, shape.w, shape.h), (0, 0, 1280, 680))

    def test_closed_filled_path_is_shape_open_path_is_stroke(self) -> None:
        s = scene('<svg viewBox="0 0 100 100"><path d="M 0 0 H 10 V 10 Z" fill="#fff"/>'
                  '<path d="M 0 50 H 40" fill="none" stroke="#000"/></svg>')
        self.assertEqual([shape.kind for shape in s.shapes], ["path"])
        self.assertEqual(len(s.strokes), 1)
        self.assertEqual(s.strokes[0].end, (40, 50))

    def test_markers_resolve_to_arrow_kinds(self) -> None:
        s = scene(f'<svg viewBox="0 0 100 100">{ARROW_DEFS}'
                  '<line x1="0" y1="0" x2="10" y2="0" stroke="#000" marker-end="url(#arrow)"/>'
                  '<line x1="0" y1="5" x2="10" y2="5" stroke="#000" marker-start="url(#dot)"/>'
                  '<line x1="0" y1="9" x2="10" y2="9" stroke="#000" marker-end="url(&quot;#gem&quot;)"/></svg>')
        self.assertEqual([(t.marker_start, t.marker_end) for t in s.strokes],
                         [(None, "block"), ("oval", None), (None, "diamond")])

    def test_defs_markers_and_patterns_are_not_drawn(self) -> None:
        s = scene(f'<svg viewBox="0 0 100 100">{ARROW_DEFS}<pattern id="p"><circle cx="1" cy="1" r="1" fill="#000"/></pattern></svg>')
        self.assertEqual((s.shapes, s.strokes, s.texts), ([], [], []))

    def test_tspans_become_lines(self) -> None:
        s = scene('<svg viewBox="0 0 100 100"><text x="40" y="108" fill="#4f5d75" font-size="14" font-style="italic" '
                  'font-family="\'Instrument Serif\', serif" text-anchor="end"><tspan x="40" dy="0">One;</tspan>'
                  '<tspan x="40" dy="18">two.</tspan></text></svg>')
        text = s.texts[0]
        self.assertEqual([(line.text, line.x, line.y) for line in text.lines], [("One;", 40, 108), ("two.", 40, 126)])
        self.assertEqual((text.anchor, text.family, text.size, text.italic), ("end", "Instrument Serif, serif", 14, True))

    def test_shape_paint_and_geometry(self) -> None:
        s = scene('<svg viewBox="0 0 100 100"><rect x="1" y="2" width="30" height="20" rx="6" fill="rgba(45,49,66,0.03)" '
                  'stroke="#2d3142" stroke-width="1.2" stroke-dasharray="4,3"/>'
                  '<circle cx="50" cy="50" r="4" fill="#000"/>'
                  '<polygon points="500,192 600,240 500,288 400,240" fill="#fff"/></svg>')
        rect, circle, polygon = s.shapes
        self.assertEqual((rect.kind, rect.x, rect.y, rect.w, rect.h, rect.rx), ("rect", 1, 2, 30, 20, 6))
        self.assertEqual(rect.paint, H.Paint("rgba(45,49,66,0.03)", "#2d3142", 1.2, "4 3", 1.0))
        self.assertEqual((circle.kind, circle.x, circle.y, circle.w, circle.h), ("ellipse", 46, 46, 8, 8))
        self.assertEqual((polygon.kind, polygon.x, polygon.w), ("polygon", 400, 200))
        self.assertEqual(len(polygon.points), 4)


PAPER = '<rect width="100%" height="100%" fill="#f5f5f5"/>'
MONO = "font-family=\"'Geist Mono', monospace\" font-size=\"8\""


def node_svg(x: int, y: int, w: int = 176, h: int = 64, title: str = "Node", tag: str | None = None) -> str:
    cx = x + w // 2
    tag_svg = ""
    if tag:
        tag_svg = (f'<rect x="{x + 8}" y="{y + 8}" width="28" height="12" rx="2" fill="none" stroke="rgba(45,49,66,0.40)" stroke-width="0.8"/>'
                   f'<text x="{x + 22}" y="{y + 17}" fill="#2d3142" {MONO} text-anchor="middle">{tag}</text>')
    return (f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="6" fill="#f5f5f5"/>'
            f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="6" fill="#ffffff" stroke="#2d3142" stroke-width="1"/>'
            + tag_svg +
            f'<text x="{cx}" y="{y + 36}" fill="#2d3142" font-size="12" font-weight="600" text-anchor="middle">{title}</text>'
            f'<text x="{cx}" y="{y + 52}" fill="#4f5d75" {MONO} text-anchor="middle">sub</text>')


def pill_svg(x: int, y: int, w: int, text: str) -> str:
    return (f'<rect x="{x}" y="{y}" width="{w}" height="12" rx="2" fill="#f5f5f5"/>'
            f'<text x="{x + w // 2}" y="{y + 9}" fill="#4f5d75" {MONO} text-anchor="middle">{text}</text>')


def layout(body: str, width: int = 1280, height: int = 720):
    return H.classify(scene(f'<svg viewBox="0 0 {width} {height}">{ARROW_DEFS}{PAPER}{body}</svg>'))


def label_texts(items) -> list[str]:
    return [text.lines[0].text for text in items]


class ExportDrawioClassifyTests(unittest.TestCase):
    def test_paper_is_first_full_canvas_fill(self) -> None:
        source = (ASSETS / "example-architecture-dark.html").read_text(encoding="utf-8")
        expected = re.search(r'<rect[^>]*width="100%"[^>]*fill="([^"]+)"', source).group(1)
        result = H.classify(H.collect(H.parse_svg(H.extract_live_svgs(source)[0])))
        self.assertEqual(result.paper, expected)
        self.assertEqual(result.background[0].paint.fill, expected)

    def test_node_mask_is_dropped_and_pill_becomes_label_background(self) -> None:
        result = layout(node_svg(40, 40) + node_svg(400, 40)
                        + '<line x1="216" y1="72" x2="400" y2="72" stroke="#4f5d75" marker-end="url(#arrow)"/>'
                        + pill_svg(270, 60, 60, "CALL"))
        self.assertEqual(len(result.nodes), 2)
        self.assertEqual([node.shape.paint.fill for node in result.nodes], ["#ffffff", "#ffffff"])
        (connector,) = result.connectors
        ((text, pill),) = connector.labels
        self.assertEqual(text.lines[0].text, "CALL")
        self.assertEqual((pill.x, pill.y, pill.w), (270, 60, 60))

    def test_tag_inside_node_is_not_a_container(self) -> None:
        result = layout(node_svg(40, 40, tag="SYNC"))
        self.assertEqual((len(result.nodes), len(result.containers)), (1, 0))
        ((tag_shape, tag_text),) = result.nodes[0].tags
        self.assertEqual((tag_shape.w, tag_text.lines[0].text), (28, "SYNC"))
        self.assertEqual(label_texts(result.nodes[0].label), ["Node", "sub"])

    def test_unstroked_filler_in_host_colour_is_dropped(self) -> None:
        header = ('<rect x="60" y="160" width="200" height="40" rx="6" fill="rgba(45,49,66,0.04)" stroke="#2d3142"/>'
                  '<rect x="60" y="192" width="200" height="8" fill="rgba(45,49,66,0.04)"/>'
                  f'<text x="76" y="176" fill="#4f5d75" {MONO}>ENTITY</text>'
                  '<text x="76" y="192" fill="#2d3142" font-size="13" font-weight="600">Author</text>')
        result = layout(header)
        self.assertEqual((len(result.nodes), len(result.containers)), (1, 0))
        self.assertEqual(label_texts(result.nodes[0].label), ["ENTITY", "Author"])

    def test_transparent_fill_tag_is_a_tag(self) -> None:
        body = node_svg(40, 40).replace('<text x="128" y="76"', '<rect x="48" y="48" width="28" height="12" rx="2" fill="transparent" '
                                        'stroke="rgba(90,101,128,0.40)" stroke-width="0.8"/>'
                                        f'<text x="62" y="57" fill="#5a6580" {MONO} text-anchor="middle">EXT</text><text x="128" y="76"', 1)
        result = layout(body)
        self.assertEqual((len(result.nodes), len(result.containers)), (1, 0))
        self.assertEqual(label_texts(t for _, t in result.nodes[0].tags), ["EXT"])

    def test_zone_with_nodes_is_container_with_title(self) -> None:
        zone = ('<rect x="20" y="20" width="500" height="140" rx="8" fill="rgba(45,49,66,0.02)" stroke="rgba(45,49,66,0.10)"/>'
                + pill_svg(200, 24, 120, "BACKGROUND THREAD"))
        result = layout(zone + node_svg(40, 60))
        (container,) = result.containers
        self.assertEqual(label_texts(container.texts), ["BACKGROUND THREAD"])
        self.assertEqual(len(result.nodes), 1)
        self.assertEqual(result.pills[container.texts[0].index].w, 120)

    def test_label_inside_zone_is_edge_label_not_title(self) -> None:
        zone = '<rect x="20" y="20" width="700" height="140" rx="8" fill="rgba(45,49,66,0.02)" stroke="rgba(45,49,66,0.10)"/>'
        body = (zone + node_svg(40, 60) + node_svg(400, 60)
                + '<line x1="216" y1="92" x2="400" y2="92" stroke="#4f5d75" marker-end="url(#arrow)"/>'
                + pill_svg(270, 74, 68, "MATERIALIZE"))
        result = layout(body)
        self.assertEqual(result.containers[0].texts, [])
        self.assertEqual(label_texts(t for t, _ in result.connectors[0].labels), ["MATERIALIZE"])

    def test_text_inside_container_but_not_a_node_belongs_to_container(self) -> None:
        table = ('<rect x="60" y="160" width="200" height="160" rx="6" fill="#ffffff" stroke="#2d3142"/>'
                 '<rect x="60" y="160" width="200" height="40" rx="6" fill="rgba(45,49,66,0.04)"/>'
                 f'<text x="76" y="184" fill="#2d3142" {MONO}>customer</text>'
                 f'<text x="76" y="232" fill="#2d3142" {MONO}>id</text>'
                 f'<text x="244" y="232" fill="#4f5d75" {MONO} text-anchor="end">uuid</text>'
                 '<line x1="60" y1="216" x2="260" y2="216" stroke="rgba(45,49,66,0.22)"/>')
        result = layout(table)
        (container,) = result.containers
        self.assertEqual(len(container.child_strokes), 1)
        self.assertEqual(result.connectors, [])
        self.assertEqual(label_texts(result.nodes[0].label), ["customer"])
        self.assertEqual(label_texts(container.texts), ["id", "uuid"])
        self.assertEqual(result.free_texts, [])

    def test_single_column_texts_form_label(self) -> None:
        result = layout(node_svg(40, 40, title="Worker"))
        self.assertEqual(label_texts(result.nodes[0].label), ["Worker", "sub"])
        self.assertEqual(result.nodes[0].child_texts, [])

    def test_multi_column_texts_become_children(self) -> None:
        table = ('<rect x="40" y="40" width="240" height="120" fill="#ffffff" stroke="#2d3142"/>'
                 f'<text x="52" y="80" fill="#2d3142" {MONO}>id</text>'
                 f'<text x="268" y="80" fill="#4f5d75" {MONO} text-anchor="end">uuid</text>'
                 '<line x1="40" y1="88" x2="280" y2="88" stroke="rgba(45,49,66,0.12)"/>')
        result = layout(table)
        (node,) = result.nodes
        self.assertEqual(node.label, [])
        self.assertEqual(label_texts(node.child_texts), ["id", "uuid"])
        self.assertEqual(len(node.child_strokes), 1)
        self.assertEqual(result.connectors, [])

    def test_endpoints_attach_to_touching_nodes(self) -> None:
        body = (node_svg(40, 40) + node_svg(400, 40)
                + '<line x1="218" y1="60" x2="400" y2="60" stroke="#4f5d75" marker-end="url(#arrow)"/>'
                + '<line x1="219" y1="90" x2="400" y2="90" stroke="#4f5d75" marker-end="url(#arrow)"/>')
        result = layout(body)
        self.assertEqual([(c.source, c.target) for c in result.connectors],
                         [(("node", 0), ("node", 1)), (None, ("node", 1))])

    def test_endpoint_attaches_to_innermost_shape(self) -> None:
        zone = '<rect x="20" y="20" width="700" height="200" rx="8" fill="rgba(45,49,66,0.02)" stroke="rgba(45,49,66,0.10)"/>'
        body = zone + node_svg(40, 60) + '<path d="M 128,124 V 220" fill="none" stroke="#4f5d75" marker-end="url(#arrow)"/>'
        result = layout(body)
        self.assertEqual((result.connectors[0].source, result.connectors[0].target), (("node", 0), ("container", 0)))

    def test_masks_and_pills_are_never_attach_targets(self) -> None:
        body = (node_svg(400, 40) + pill_svg(200, 60, 60, "NOTE")
                + '<line x1="260" y1="66" x2="400" y2="66" stroke="#4f5d75" marker-end="url(#arrow)"/>')
        result = layout(body)
        self.assertEqual((result.connectors[0].source, result.connectors[0].target), (None, ("node", 0)))

    def test_label_attaches_by_box_gap_not_centre(self) -> None:
        body = ('<path d="M 896,296 V 400" fill="none" stroke="#4f5d75" marker-end="url(#arrow)"/>'
                '<path d="M 640,296 V 344 Q 640,352 648,352 H 1112 Q 1120,352 1120,360 V 400" fill="none" stroke="#4f5d75" marker-end="url(#arrow)"/>'
                + pill_svg(904, 314, 64, "MARK_DIRTY"))
        result = layout(body)
        self.assertEqual(label_texts(t for t, _ in result.connectors[0].labels), ["MARK_DIRTY"])
        self.assertEqual(result.connectors[1].labels, [])

    def test_equidistant_label_tie_breaks_on_document_order(self) -> None:
        body = ('<line x1="120" y1="100" x2="120" y2="300" stroke="#4f5d75"/>'
                '<line x1="180" y1="100" x2="180" y2="300" stroke="#4f5d75"/>'
                + pill_svg(130, 190, 40, "MID"))
        result = layout(body)
        self.assertEqual([len(c.labels) for c in result.connectors], [1, 0])

    def test_label_beyond_16px_stays_free(self) -> None:
        body = '<line x1="100" y1="100" x2="300" y2="100" stroke="#4f5d75"/>' + pill_svg(150, 117, 40, "FAR")
        result = layout(body)
        self.assertEqual(result.connectors[0].labels, [])
        self.assertEqual(label_texts(result.free_texts), ["FAR"])


def cells(document: str, page: int = 0) -> list[ET.Element]:
    return ET.fromstring(document).findall("diagram")[page].findall("./mxGraphModel/root/mxCell")


def style_of(cell: ET.Element) -> dict[str, str]:
    pairs = (part.split("=", 1) for part in (cell.get("style") or "").split(";") if part)
    return {pair[0]: (pair[1] if len(pair) > 1 else "") for pair in pairs}


def convert_svg(body: str, head: str = "", width: int = 1280, height: int = 720) -> str:
    return H.convert(page(f'<svg viewBox="0 0 {width} {height}">{ARROW_DEFS}{PAPER}{body}</svg>', head), "t.html")


TWO_NODES = (node_svg(40, 40, title="Source", tag="SYNC") + node_svg(400, 40, title="Target")
             + '<line x1="216" y1="72" x2="400" y2="72" stroke="#4f5d75" stroke-width="1.2" marker-end="url(#arrow)"/>'
             + pill_svg(270, 60, 60, "CALL"))


class ExportDrawioEmitTests(unittest.TestCase):
    def test_composite_rgba_over_paper(self) -> None:
        self.assertEqual(H.composite("rgba(191,69,32,0.08)", "#f5f5f5"), "#f1e7e4")  # round(c*a + p*(1-a))
        self.assertEqual(H.composite("#FFF", "#f5f5f5"), "#ffffff")
        self.assertEqual(H.composite("none", "#f5f5f5"), "none")
        self.assertEqual(H.composite(None, "#f5f5f5"), "none")
        self.assertEqual(H.composite("url(#dots)", "#f5f5f5"), "none")

    def test_output_is_deterministic(self) -> None:
        self.assertEqual(convert_svg(TWO_NODES), convert_svg(TWO_NODES))

    def test_no_rgba_and_no_font_source_in_output(self) -> None:
        document = convert_svg(TWO_NODES + '<rect x="600" y="300" width="50" height="50" fill="rgba(191,69,32,0.08)" stroke="rgba(45,49,66,0.3)"/>')
        self.assertNotIn("rgba(", document)
        self.assertNotIn("fontSource", document)

    def test_one_page_per_live_svg_named_from_title(self) -> None:
        html = page('<svg viewBox="0 0 10 10"><title>Alpha &amp; Co</title><rect width="2" height="2" fill="#fff"/></svg>'
                    '<svg viewBox="0 0 10 10"><rect width="2" height="2" fill="#fff"/></svg>')
        diagrams = ET.fromstring(H.convert(html, "t.html")).findall("diagram")
        self.assertEqual([d.get("name") for d in diagrams], ["Alpha & Co", "Page 2"])
        self.assertEqual([d.get("id") for d in diagrams], ["p1", "p2"])

    def test_page_size_and_background(self) -> None:
        model = ET.fromstring(convert_svg(TWO_NODES, width=1000, height=500)).find("diagram/mxGraphModel")
        self.assertEqual((model.get("pageWidth"), model.get("pageHeight"), model.get("background")), ("1000", "500", "#f5f5f5"))

    def test_attached_edge_has_source_target_and_constraints(self) -> None:
        all_cells = cells(convert_svg(TWO_NODES))
        edge = next(c for c in all_cells if c.get("edge") == "1")
        by_id = {c.get("id"): c for c in all_cells}
        self.assertIn("Source", by_id[edge.get("source")].get("value"))
        self.assertIn("Target", by_id[edge.get("target")].get("value"))
        style = style_of(edge)
        self.assertEqual((style["exitX"], style["exitY"], style["entryX"], style["entryY"]), ("1", "0.5", "0", "0.5"))
        self.assertEqual((style["exitPerimeter"], style["endArrow"], style["strokeColor"]), ("0", "block", "#4f5d75"))

    def test_corners_become_waypoints_and_hop_sets_jump(self) -> None:
        body = '<path d="M 640,296 V 344 Q 640,352 648,352 H 888 a 8,8 0 0,1 16,0 H 1112 Q 1120,352 1120,360 V 400" fill="none" stroke="#4f5d75" marker-end="url(#arrow)"/>'
        edge = next(c for c in cells(convert_svg(body)) if c.get("edge") == "1")
        points = [(p.get("x"), p.get("y")) for p in edge.findall("mxGeometry/Array/mxPoint")]
        self.assertEqual(points, [("640", "352"), ("1120", "352")])
        self.assertEqual(style_of(edge)["jumpStyle"], "arc")
        self.assertEqual(style_of(edge)["rounded"], "1")

    def test_edge_label_is_child_of_edge(self) -> None:
        all_cells = cells(convert_svg(TWO_NODES))
        edge = next(c for c in all_cells if c.get("edge") == "1")
        label = next(c for c in all_cells if "CALL" in (c.get("value") or ""))
        self.assertEqual(label.get("parent"), edge.get("id"))
        self.assertIn("edgeLabel", label.get("style"))
        self.assertEqual(label.find("mxGeometry").get("relative"), "1")

    def test_tag_is_child_of_node(self) -> None:
        all_cells = cells(convert_svg(TWO_NODES))
        tag = next(c for c in all_cells if (c.get("value") or "").endswith("SYNC</span>"))
        parent = {c.get("id"): c for c in all_cells}[tag.get("parent")]
        self.assertIn("Source", parent.get("value"))
        self.assertEqual((tag.find("mxGeometry").get("x"), tag.find("mxGeometry").get("y")), ("8", "8"))

    def test_text_without_paint_uses_svg_black_and_body_font(self) -> None:
        head = "<style>:root { --sans: 'Geist', sans-serif; } body { font-family: var(--sans); color: #2d3142; }</style>"
        document = convert_svg('<text x="600" y="600">plain</text>', head)
        text = next(c for c in cells(document) if "plain" in (c.get("value") or ""))
        self.assertEqual((style_of(text)["fontColor"], style_of(text)["fontFamily"]), ("#000000", "Geist, sans-serif"))

    def test_stacked_label_lines_keep_their_baseline_gaps(self) -> None:
        body = ('<rect x="560" y="300" width="160" height="100" rx="8" fill="#ececec" stroke="#4f5d75"/>'
                '<text x="640" y="348" fill="#2d3142" font-size="14" font-weight="600" text-anchor="middle">Archived</text>'
                f'<text x="640" y="364" fill="#4f5d75" {MONO.replace("8", "9")} text-anchor="middle">noindex</text>'
                f'<text x="640" y="382" fill="#4f5d75" {MONO.replace("8", "9")} text-anchor="middle">redirect</text>')
        node = next(c for c in cells(convert_svg(body)) if "Archived" in (c.get("value") or ""))
        # margin = baseline gap - 0.25 * previous size - 0.95 * own size, each block at line-height 1.2
        self.assertEqual(re.findall(r"margin-top:([\d.]+)px", node.get("value")), ["3.95", "7.2"])
        self.assertEqual(node.get("value").count("line-height:1.2"), 3)
        self.assertEqual(style_of(node)["spacingTop"], "34.7")  # 348 - 300 - 0.95 * 14

    def test_font_family_keeps_its_fallback_stack(self) -> None:
        document = convert_svg('<text x="600" y="600" fill="#2d3142" font-family="\'Geist Mono\', ui-monospace, monospace">mono</text>')
        text = next(c for c in cells(document) if "mono" in (c.get("value") or ""))
        self.assertEqual(style_of(text)["fontFamily"], "Geist Mono, ui-monospace, monospace")

    def test_unicode_and_xml_specials_round_trip(self) -> None:
        document = convert_svg('<text x="600" y="600" fill="#2d3142">Ação &amp; &lt;Saída&gt; "漢"</text>')
        text = next(c for c in cells(document) if "漢" in (c.get("value") or ""))
        self.assertIn('Ação &amp; &lt;Saída&gt; "漢"', text.get("value"))

    def test_triangle_diamond_and_generic_polygon_shapes(self) -> None:
        body = ('<polygon points="500,192 600,240 500,288 400,240" fill="#fff" stroke="#2d3142"/>'
                '<polygon points="100,100 140,120 100,140" fill="#fff" stroke="#2d3142"/>'
                '<polygon points="0,4 188,4 200,18 188,32 0,32" fill="#2d3142"/>')
        styles = [style_of(c) for c in cells(convert_svg(body)) if c.get("vertex") == "1"]
        self.assertTrue(any("rhombus" in s for s in styles))
        self.assertTrue(any("triangle" in s and s.get("direction") == "east" for s in styles))
        stencil = next(s["shape"] for s in styles if s.get("shape", "").startswith("stencil("))
        self.assertGreater(len(stencil), len("stencil()"))


EVIL = "evil.example"


class ExportDrawioHardeningTests(TempDirTestCase):
    """Findings from the whole-branch review: injection, ReDoS, quadratic work, fidelity gaps."""

    def assert_clean_or_refused(self, svg: str) -> None:
        code, _, err, out = self.export(page(svg))
        self.assertNotIn("Traceback", err)
        if code == 0:
            document = out.read_text(encoding="utf-8")
            for needle in (EVIL, "javascript", "fontSource", "<img", "image="):
                self.assertNotIn(needle, document)
        else:
            self.assertEqual(code, 2)

    # C1: no attribute value reaches a draw.io style or label unvalidated.
    def test_colour_injection_is_refused(self) -> None:
        for paint in ('fill="red;shape=image;image=https://evil.example/a.png"',
                      'stroke="#000;link=javascript:alert(1)"',
                      'fill="rgba(1,2,3,x)"'):
            with self.subTest(paint=paint):
                code, _, err, _ = self.export(page(f'<svg viewBox="0 0 10 10"><rect width="5" height="5" {paint}/></svg>'))
                self.assertEqual(code, 2)
                self.assertIn("unsupported colour", err)

    def test_dasharray_injection_is_refused(self) -> None:
        svg = ('<svg viewBox="0 0 10 10"><line x1="0" y1="0" x2="9" y2="0" stroke="#000" '
               'stroke-dasharray="4;fontSource=https%3A%2F%2Fevil.example%2Ff.css"/></svg>')
        code, _, err, _ = self.export(page(svg))
        self.assertEqual(code, 2)
        self.assertIn("unsupported stroke-dasharray", err)

    def test_font_values_cannot_inject_markup_or_style_keys(self) -> None:
        for attrs in ('font-family="a&quot;&gt;&lt;img src=&quot;https://evil.example/b.png&quot;&gt;"',
                      'font-family="Geist;fontSource=https://evil.example"',
                      'font-weight="600;image=https://evil.example"',
                      'letter-spacing="1px&quot;&gt;&lt;img src=x&gt;"'):
            with self.subTest(attrs=attrs):
                self.assert_clean_or_refused(f'<svg viewBox="0 0 100 100"><text x="10" y="50" fill="#000" {attrs}>hi</text></svg>')

    def test_current_color_on_shapes_resolves_to_body_color(self) -> None:
        document = convert_svg('<rect x="600" y="300" width="50" height="50" fill="currentColor"/>',
                               "<style>body { color: #2d3142; }</style>")
        rect = next(c for c in cells(document) if style_of(c).get("fillColor") not in (None, "none", "#f5f5f5"))
        self.assertEqual(style_of(rect)["fillColor"], "#2d3142")

    # C2: transform validation is linear.
    def test_transform_validation_is_linear(self) -> None:
        start = time.monotonic()
        with self.assertRaises(H.DrawioExportError):
            H.check_supported("", 0, H.parse_svg(
                '<svg viewBox="0 0 10 10"><g transform="' + "translate(1 1) " * 40 + 'x"/></svg>'), "t.html")
        self.assertLess(time.monotonic() - start, 1.0)

    # C3: hostile but in-cap input never hangs: it converts or is refused quickly.
    def test_dense_diagram_is_refused_quickly(self) -> None:
        body = "".join(f'<rect x="{i % 60 * 20}" y="{i // 60 * 12}" width="18" height="10" fill="#fff" stroke="#000"/>'
                       f'<text x="{i % 60 * 20 + 2}" y="{i // 60 * 12 + 8}" font-size="6">t{i}</text>'
                       f'<line x1="{i % 60 * 20}" y1="0" x2="{i % 60 * 20}" y2="700" stroke="#000"/>' for i in range(3000))
        start = time.monotonic()
        code, _, err, _ = self.export(page(f'<svg viewBox="0 0 1280 720">{body}</svg>'))
        self.assertLess(time.monotonic() - start, 10.0)
        self.assertEqual(code, 2)
        self.assertIn("too complex to convert", err)

    def test_many_long_paths_with_many_labels_are_refused_quickly(self) -> None:
        path = "M 0 0 " + " ".join(f"L {i % 2 * 500} {i}" for i in range(1, 1500))
        body = (f'<path d="{path}" fill="none" stroke="#000"/>' * 40
                + "".join(f'<text x="{i}" y="{i}" font-size="6">x{i}</text>' for i in range(300)))
        start = time.monotonic()
        code, _, err, _ = self.export(page(f'<svg viewBox="0 0 1280 1600">{body}</svg>'))
        self.assertLess(time.monotonic() - start, 10.0)
        self.assertEqual(code, 2)
        self.assertIn("too complex to convert", err)

    def test_css_gate_is_fast_with_many_rules_and_elements(self) -> None:
        rules = "".join(f".c{i} {{ fill: red; }}" for i in range(2000))
        body = '<rect width="1" height="1" fill="#fff"/>' * 2000
        start = time.monotonic()
        code, _, err, _ = self.export(page(f'<svg viewBox="0 0 10 10">{body}</svg>', f"<style>{rules}</style>"))
        self.assertLess(time.monotonic() - start, 5.0, err)

    # I1: white boxes inside a zone are nodes, not tags of the zone.
    def test_white_boxes_in_a_zone_stay_nodes(self) -> None:
        body = ('<rect x="20" y="20" width="560" height="360" rx="8" fill="none" stroke="#000" stroke-dasharray="4,3"/>'
                '<text x="40" y="40" font-size="9">ZONE</text>'
                '<rect x="60" y="100" width="120" height="50" fill="#ffffff" stroke="#000"/><text x="120" y="130">Alpha</text>'
                '<rect x="300" y="100" width="120" height="50" fill="#ffffff" stroke="#000"/><text x="350" y="130">Beta</text>'
                f'<line x1="180" y1="125" x2="300" y2="125" stroke="#000" marker-end="url(#arrow)"/>')
        result = H.classify(scene(f'<svg viewBox="0 0 600 400">{ARROW_DEFS}<rect width="100%" height="100%" fill="#ffffff"/>{body}</svg>'))
        self.assertEqual(len(result.containers), 1)
        self.assertEqual(sorted(label_texts(n.label)[0] for n in result.nodes), ["Alpha", "Beta"])
        self.assertEqual((result.connectors[0].source, result.connectors[0].target), (("node", 0), ("node", 1)))

    # I2: tspans keep their own styling, and inline tspans and tails stay on one line.
    def test_tspan_styling_is_kept(self) -> None:
        s = scene('<svg viewBox="0 0 100 100"><text x="10" y="20" fill="#4f5d75" font-size="8" font-family="Geist Mono">'
                  '<tspan x="10" dy="0" fill="#2d3142" font-size="12" font-family="Geist" font-weight="600">Ledger</tspan></text></svg>')
        (run,) = s.texts[0].lines[0].runs
        self.assertEqual((run.fill, run.size, run.family, run.weight), ("#2d3142", 12, "Geist", "600"))

    def test_inline_tspans_and_tails_join_one_line(self) -> None:
        s = scene('<svg viewBox="0 0 100 100"><text x="10" y="20" fill="#000">Total: <tspan font-weight="bold">42</tspan> items</text></svg>')
        (line,) = s.texts[0].lines
        self.assertEqual(line.text, "Total: 42 items")
        self.assertEqual([(r.text, r.weight) for r in line.runs], [("Total: ", None), ("42", "bold"), (" items", None)])

    def test_unmasked_text_does_not_label_a_loose_divider(self) -> None:
        body = ('<text x="456" y="108" fill="#4f5d75" font-size="8">CHANGED · api'
                '<tspan x="456" y="131" fill="#2d3142" font-size="12">Orders API v1 → v2</tspan></text>'
                '<path d="M 456 148 H 776" stroke="rgba(45,49,66,0.12)" stroke-width="0.8"/>')
        result = layout(body)
        self.assertEqual(result.connectors[0].labels, [])
        self.assertEqual(label_texts(result.free_texts), ["CHANGED · api"])

    # I3: fill-opacity and stroke-opacity are composited like rgba alpha.
    def test_fill_and_stroke_opacity_are_composited(self) -> None:
        document = convert_svg('<line x1="10" y1="600" x2="900" y2="600" stroke="#2d3142" stroke-opacity="0.10"/>'
                               '<rect x="600" y="300" width="50" height="50" fill="#bf4520" fill-opacity="0.5" stroke="#000"/>')
        styles = [style_of(c) for c in cells(document)]
        self.assertTrue(any(s.get("strokeColor") == "#e1e1e3" for s in styles))  # round(c*0.1 + 245*0.9)
        self.assertTrue(any(s.get("fillColor") == "#da9d8b" for s in styles))

    # I4: CSS the gate could not see before.
    def test_ancestor_style_attribute_painting_is_refused(self) -> None:
        html = page(f'<div style="fill:red;stroke:blue">{MINIMAL_SVG}</div>')
        code, _, err, _ = self.export(html)
        self.assertEqual(code, 2)
        self.assertIn(CSS_REFUSAL, err)

    def test_external_stylesheets_are_refused(self) -> None:
        for head in ("<style>@import url(t.css);</style>", '<link rel="stylesheet" href="t.css">'):
            with self.subTest(head=head):
                code, _, err, _ = self.export(page(MINIMAL_SVG, head))
                self.assertEqual(code, 2)
                self.assertIn(CSS_REFUSAL, err)

    def test_google_fonts_stylesheet_link_passes(self) -> None:
        head = '<link href="https://fonts.googleapis.com/css2?family=Geist&amp;display=swap" rel="stylesheet">'
        code, _, err, _ = self.export(page(MINIMAL_SVG, head))
        self.assertEqual(code, 0, err)

    # I5: links are traversed; unknown elements are refused rather than dropped.
    def test_content_inside_links_is_kept(self) -> None:
        s = scene('<svg viewBox="0 0 100 100"><a href="#x"><rect width="5" height="5" fill="#fff"/><text x="1" y="9">Linked</text></a></svg>')
        self.assertEqual((len(s.shapes), [t.lines[0].text for t in s.texts]), (1, ["Linked"]))

    def test_unknown_elements_are_refused(self) -> None:
        for inner in ('<switch><rect width="5" height="5" fill="#fff"/></switch>',
                      '<animate attributeName="fill" to="red"/>'):
            with self.subTest(inner=inner):
                code, _, err, _ = self.export(page(f'<svg viewBox="0 0 10 10">{inner}</svg>'))
                self.assertEqual(code, 2)
                self.assertIn("is not supported by the draw.io export", err)


# The diagram types the export supports, and the class-styled ones it refuses.
# references/export.md (Editable draw.io export) lists the same names.
SUPPORTED_TYPES = ("architecture", "architecture-containment", "architecture-delta", "flowchart",
                   "swimlane", "swimlane-long", "state", "sequence", "deployment", "er")
CSS_STYLED_TYPES = ("data-flow", "process", "medallion", "it-state", "dp-integration", "dp-security-matrix")


def type_examples(name: str) -> list[Path]:
    variants = (f"example-{name}.html", f"example-{name}-dark.html", f"example-{name}-full.html")
    return [ASSETS / variant for variant in variants if (ASSETS / variant).is_file()]


class ExportDrawioExamplesTests(TempDirTestCase):
    def test_every_supported_type_has_an_example(self) -> None:
        for name in SUPPORTED_TYPES + CSS_STYLED_TYPES:
            with self.subTest(name=name):
                self.assertTrue(type_examples(name))

    def test_supported_examples_convert_faithfully(self) -> None:
        for name in SUPPORTED_TYPES:
            for path in type_examples(name):
                with self.subTest(example=path.name):
                    out = self.tmp / (path.stem + ".drawio")
                    code, _, err = run(str(path), str(out))
                    self.assertEqual(code, 0, err)
                    document = out.read_text(encoding="utf-8")
                    self.assertNotIn("rgba(", document)
                    self.assertNotIn("fontSource", document)
                    html = path.read_text(encoding="utf-8")
                    self.assertEqual(len(ET.fromstring(document).findall("diagram")), len(H.extract_live_svgs(html)))

    def test_supported_examples_attach_every_touching_arrow_and_pill(self) -> None:
        for name in SUPPORTED_TYPES:
            for path in type_examples(name):
                html = path.read_text(encoding="utf-8")
                for fragment in H.extract_live_svgs(html):
                    scene_ = H.collect(H.parse_svg(fragment))
                    result = H.classify(scene_)
                    # Every visible shape except paper-coloured masks and pills is a valid target.
                    targets = [s for s in scene_.shapes if s not in result.background and not (
                        s.paint.stroke is None and H._same_color(s.paint.fill, result.paper))]
                    with self.subTest(example=path.name):
                        for connector in result.connectors:
                            stroke = connector.stroke
                            if stroke.marker_start is None and stroke.marker_end is None:
                                continue
                            for end, ref in ((stroke.start, connector.source), (stroke.end, connector.target)):
                                if any(H._touches(end, shape) for shape in targets):
                                    self.assertIsNotNone(ref, f"arrow end {end} touches a shape but is loose")
                        loose_pills = [t.lines[0].text for t in result.free_texts if t.index in result.pills]
                        self.assertEqual(loose_pills, [])

    def test_css_styled_examples_are_refused(self) -> None:
        for name in CSS_STYLED_TYPES:
            for path in type_examples(name):
                with self.subTest(example=path.name):
                    code, _, err = run(str(path), str(self.tmp / (path.stem + ".drawio")))
                    self.assertEqual(code, 2)
                    self.assertIn("CSS-styled diagrams are not supported", err)


if __name__ == "__main__":
    unittest.main()
