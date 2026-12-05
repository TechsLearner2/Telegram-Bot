"""Generate real documents (.pdf / .docx / .xlsx) from structured specs.

The model supplies a JSON spec; we build the file and the bot sends it in chat.
"""
from __future__ import annotations

import html
import os
import tempfile
from typing import Any


def _mkstemp_path(suffix: str) -> str:
    fd, path = tempfile.mkstemp(prefix="adh_doc_", suffix=suffix)
    os.close(fd)
    return path


def build_pdf(spec: dict[str, Any]) -> str:
    """Create a clean multi-page PDF document using reportlab. Returns file path."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        ListFlowable,
        ListItem,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    path = _mkstemp_path(".pdf")
    doc = SimpleDocTemplate(
        path,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title=str(spec.get("title") or "Document"),
    )
    styles = getSampleStyleSheet()
    title_style = styles["Title"]
    h1_style = styles["Heading2"]
    body_style = ParagraphStyle(
        "BodyClean",
        parent=styles["BodyText"],
        fontSize=10.5,
        leading=14.5,
        spaceAfter=6,
    )

    story: list[Any] = []
    title = str(spec.get("title") or "Document").strip()
    story.append(Paragraph(html.escape(title), title_style))
    story.append(Spacer(1, 6 * mm))

    for section in spec.get("sections") or []:
        heading = str(section.get("heading") or "").strip()
        if heading:
            story.append(Spacer(1, 3 * mm))
            story.append(Paragraph(html.escape(heading), h1_style))
        for para in section.get("paragraphs") or []:
            story.append(
                Paragraph(html.escape(str(para)).replace("\n", "<br/>"), body_style)
            )
        bullets = section.get("bullets") or []
        if bullets:
            items = [
                ListItem(Paragraph(html.escape(str(b)), body_style)) for b in bullets
            ]
            story.append(ListFlowable(items, bulletType="bullet"))
            story.append(Spacer(1, 2 * mm))
        table_rows = section.get("table") or []
        if table_rows and isinstance(table_rows, list):
            safe_rows = [
                [Paragraph(html.escape(str(c)), body_style) for c in row]
                for row in table_rows
                if isinstance(row, (list, tuple)) and row
            ]
            if safe_rows:
                tbl = Table(safe_rows, repeatRows=1)
                tbl.setStyle(
                    TableStyle(
                        [
                            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef2f7")),
                            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                            ("VALIGN", (0, 0), (-1, -1), "TOP"),
                            ("PADDING", (0, 0), (-1, -1), 5),
                        ]
                    )
                )
                story.append(tbl)
                story.append(Spacer(1, 3 * mm))

    if len(story) <= 2 and spec.get("content"):
        story.append(
            Paragraph(
                html.escape(str(spec["content"])).replace("\n", "<br/>"), body_style
            )
        )

    doc.build(story)
    return path


def build_docx(spec: dict[str, Any]) -> str:
    """Create a Word document. Returns the file path."""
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

    path = _mkstemp_path(".docx")
    doc.save(path)
    return path


def build_xlsx(spec: dict[str, Any]) -> str:
    """Create an Excel workbook. Returns the file path."""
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
        headers = [_xlsx_value(str(h)) for h in (sheet_spec.get("headers") or [])]
        if headers:
            ws.append(headers)
            for cell in ws[1]:
                cell.font = Font(bold=True)
        for row in sheet_spec.get("rows") or []:
            if isinstance(row, (list, tuple)):
                ws.append([_xlsx_value(cell) for cell in row])
        for col_cells in ws.columns:
            width = max((len(str(c.value or "")) for c in col_cells), default=8)
            ws.column_dimensions[col_cells[0].column_letter].width = min(max(10, width + 2), 40)

    path = _mkstemp_path(".xlsx")
    wb.save(path)
    return path


def _xlsx_value(value: Any) -> Any:
    if value is None or isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    if isinstance(value, bool):
        return str(value)
    text = str(value)
    stripped = text.lstrip()
    if stripped.startswith(("=", "@")):
        return "'" + text
    if stripped.startswith(("+", "-")):
        try:
            float(stripped)
        except ValueError:
            return "'" + text
    return text
