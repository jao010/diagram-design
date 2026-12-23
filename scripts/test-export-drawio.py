#!/usr/bin/env python3
"""Regression tests for the editable draw.io export.

Covers the packaged helper at skills/diagram-design/scripts/export_drawio.py
and the contract documented in references/export-drawio.md.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import shutil
import sys
import tempfile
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
        self.assertEqual((text.anchor, text.family, text.size, text.italic), ("end", "Instrument Serif", 14, True))

    def test_shape_paint_and_geometry(self) -> None:
        s = scene('<svg viewBox="0 0 100 100"><rect x="1" y="2" width="30" height="20" rx="6" fill="rgba(45,49,66,0.03)" '
                  'stroke="#2d3142" stroke-width="1.2" stroke-dasharray="4,3"/>'
                  '<circle cx="50" cy="50" r="4" fill="#000"/>'
                  '<polygon points="500,192 600,240 500,288 400,240" fill="#fff"/></svg>')
        rect, circle, polygon = s.shapes
        self.assertEqual((rect.kind, rect.x, rect.y, rect.w, rect.h, rect.rx), ("rect", 1, 2, 30, 20, 6))
        self.assertEqual(rect.paint, H.Paint("rgba(45,49,66,0.03)", "#2d3142", 1.2, "4,3", 1.0))
        self.assertEqual((circle.kind, circle.x, circle.y, circle.w, circle.h), ("ellipse", 46, 46, 8, 8))
        self.assertEqual((polygon.kind, polygon.x, polygon.w), ("polygon", 400, 200))
        self.assertEqual(len(polygon.points), 4)


if __name__ == "__main__":
    unittest.main()
