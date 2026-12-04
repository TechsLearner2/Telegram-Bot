"""Generate real documents (.docx / .xlsx) from structured specs.

The model supplies a JSON spec; we build the file and the bot sends it in chat.
"""
from __future__ import annotations

import tempfile
from typing import Any


def build_docx(spec: dict[str, Any]) -> str:
    """Create a Word document. Returns the file path.

    spec = {
      "title": "Q4 Report",
      "sections": [
        {"heading": "Overview", "paragraphs": ["...", "..."]},
        {"heading": "Details", "bullets": ["...", "..."]}
      ]
    }
    """
    from docx import Document
    from docx.shared import Pt

    doc = Document()
    style = doc.styles["Normal"]
    style.font.name = "Calibri"
    style.font.size = Pt(11)

    title = str(spec.get("title") or "Document").strip()
    doc.add_heading(title, level=0)

    for section in spec.get("sections") or []:
        heading = str(section.get("heading") or "").strip()
        if heading:
            doc.add_heading(heading, level=1)
        for para in section.get("paragraphs") or []:
            doc.add_paragraph(str(para))
        for bullet in section.get("bullets") or []:
            doc.add_paragraph(str(bullet), style="List Bullet")
        for row in section.get("table") or []:
            if isinstance(row, list) and row:
                doc.add_paragraph(" | ".join(str(cell) for cell in row))

    path = tempfile.mktemp(suffix=".docx")
    doc.save(path)
    return path


def build_xlsx(spec: dict[str, Any]) -> str:
    """Create an Excel workbook. Returns the file path.

    spec = {
      "title": "Sales",
      "sheets": [
        {"name": "January", "headers": ["Date", "Item", "Amount"],
         "rows": [["2026-01-01", "Cables", 120.50], ...]}
      ]
    }
    """
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    wb.remove(wb.active)

    sheets = spec.get("sheets") or [
        {"name": "Sheet1", "headers": spec.get("headers") or [], "rows": spec.get("rows") or []}
    ]
    for sheet_spec in sheets:
        name = str(sheet_spec.get("name") or "Sheet")[:31] or "Sheet"
        ws = wb.create_sheet(title=name)
        headers = [str(h) for h in (sheet_spec.get("headers") or [])]
        if headers:
            ws.append(headers)
            for cell in ws[1]:
                cell.font = Font(bold=True)
        for row in sheet_spec.get("rows") or []:
            if isinstance(row, (list, tuple)):
                ws.append([_xlsx_value(cell) for cell in row])
        # Column widths from content
        for col_cells in ws.columns:
            width = max((len(str(c.value or "")) for c in col_cells), default=8)
            ws.column_dimensions[col_cells[0].column_letter].width = min(max(10, width + 2), 40)

    path = tempfile.mktemp(suffix=".xlsx")
    wb.save(path)
    return path


def _xlsx_value(value: Any) -> Any:
    if isinstance(value, (int, float, str)) or value is None:
        return value
    if isinstance(value, bool):
        return str(value)
    return str(value)
