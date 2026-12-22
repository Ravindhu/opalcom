"""Print-ready LMPC India importer retail sticker, 100 mm x 50 mm (CLAUDE.md §3; China import module).

Renders with reportlab when it is installed. When it is not, writes an HTML page at the same size and reports
pdf_produced: false, so nobody mistakes the fallback for a print-ready PDF.
Labels are never rendered as final while a required field is missing or still a placeholder; the caller checks
lmpc_label() status first. Text that does not fit the sticker raises LabelFitError instead of being clipped.
"""
from __future__ import annotations

import html
from pathlib import Path

try:  # reportlab is pinned in requirements.txt; the HTML fallback covers a minimal environment
    from reportlab.lib.units import mm
    from reportlab.lib.utils import simpleSplit
    from reportlab.pdfgen import canvas
    REPORTLAB_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised through the fallback test by patching
    REPORTLAB_AVAILABLE = False
    mm = 2.834645669

WIDTH_MM, HEIGHT_MM = 100, 50
MARGIN_MM = 3
FONT, FONT_SIZE, LEADING = "Helvetica", 6.5, 7.6


class LabelFitError(ValueError):
    pass


def wrapped_lines(text: str, width_pt: float) -> list[str]:
    lines: list[str] = []
    for raw in text.split("\n"):
        lines.extend(simpleSplit(raw, FONT, FONT_SIZE, width_pt) if REPORTLAB_AVAILABLE else [raw])
    return lines


def render(path: Path, label_text: str) -> dict:
    """Write the sticker. Returns {'pdf_produced': bool, 'written_to': str, 'fallback': str|None}."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if REPORTLAB_AVAILABLE:
        width, height = WIDTH_MM * mm, HEIGHT_MM * mm
        text_width = width - 2 * MARGIN_MM * mm
        lines = wrapped_lines(label_text, text_width)
        max_lines = int((height - 2 * MARGIN_MM * mm) // LEADING)
        if len(lines) > max_lines:
            raise LabelFitError(f"label needs {len(lines)} lines but the sticker holds {max_lines}; shorten the fields")
        pdf = canvas.Canvas(str(path), pagesize=(width, height))
        pdf.setTitle("LMPC India importer retail sticker (DRAFT until CA sign-off)")
        pdf.setFont(FONT, FONT_SIZE)
        y = height - MARGIN_MM * mm - FONT_SIZE
        for line in lines:
            pdf.drawString(MARGIN_MM * mm, y, line)
            y -= LEADING
        pdf.showPage()
        pdf.save()
        return {"pdf_produced": True, "written_to": str(path), "fallback": None}
    html_path = path.with_suffix(".html")
    body = html.escape(label_text)
    html_path.write_text(
        "<!doctype html><meta charset='utf-8'><title>LMPC label (fallback)</title>"
        f"<div style='width:{WIDTH_MM}mm;height:{HEIGHT_MM}mm;overflow:hidden;font:6.5pt Helvetica;padding:{MARGIN_MM}mm;box-sizing:border-box'>"
        f"<pre style='margin:0;white-space:pre-wrap'>{body}</pre></div>",
        encoding="utf-8",
    )
    return {"pdf_produced": False, "written_to": str(html_path), "fallback": "HTML (reportlab not installed; no PDF produced)"}
