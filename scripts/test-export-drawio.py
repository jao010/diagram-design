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


if __name__ == "__main__":
    unittest.main()
