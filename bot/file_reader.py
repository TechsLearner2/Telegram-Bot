"""Universal file extractor for Telegram uploads.

Extracts structured, LLM-ready text (or routes image/audio payloads) from:
* PDFs (.pdf) — page-numbered text via pypdf
* Word documents (.docx) — paragraphs + Markdown tables
* Excel workbooks (.xlsx, .xlsm) — per-sheet headers & rows
* PowerPoint presentations (.pptx) — per-slide text, tables & speaker notes
* Jupyter notebooks (.ipynb) — markdown + code cells + text outputs
* HTML / XML / SVG (.html, .htm, .xml, .svg) — source + readable text
* CSV / TSV / JSON / YAML / SQL / Markdown / Logs / ALL source code
* Archives (.zip, .tar, .tar.gz, .tgz) — file manifest + extracted contents
* SQLite databases (.db, .sqlite, .sqlite3) — schema + sample rows
* Images (.png, .jpg, .jpeg, .webp, .gif) — base64 data URL for Vision
* Audio (.mp3, .wav, .m4a, .ogg, .flac, .aac, .webm) — flagged for STT
"""
from __future__ import annotations

import base64
import csv
import io
import json
import logging
import mimetypes
import sqlite3
import tarfile
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".ogg", ".opus", ".flac", ".aac", ".webm"}
ARCHIVE_EXTS = {".zip", ".tar", ".tgz", ".gz"}
SQLITE_EXTS = {".sqlite", ".sqlite3", ".db"}

MAX_ARCHIVE_MEMBER_BYTES = 2_500_000
MAX_ARCHIVE_TOTAL_BYTES = 12_000_000
MAX_ARCHIVE_MEMBERS = 80
MAX_ARCHIVE_DEPTH = 2


@dataclass
class ExtractedFile:
    kind: str  # "text" | "image" | "audio" | "binary"
    filename: str
    summary: str
    full_text: str = ""
    image_data_url: str | None = None


def extract_file(
    data: bytes,
    filename: str,
    mime_type: str | None = None,
    *,
    _depth: int = 0,
) -> ExtractedFile:
    """Parse `data` according to extension/MIME/magic bytes and return ExtractedFile."""
    safe_name = Path(filename or "upload.bin").name
    lower_name = safe_name.lower()
    ext = Path(lower_name).suffix
    mime = (mime_type or mimetypes.guess_type(safe_name)[0] or "").lower()

    # 1. Images (sent uncompressed as Document)
    if ext in IMAGE_EXTS or mime.startswith("image/") and ext not in {".svg"}:
        img_mime = mime if mime.startswith("image/") else f"image/{ext.lstrip('.') or 'jpeg'}"
        if img_mime == "image/jpg":
            img_mime = "image/jpeg"
        if len(data) <= 6_000_000:
            b64 = base64.b64encode(data).decode("ascii")
            return ExtractedFile(
                kind="image",
                filename=safe_name,
                summary=f"Image file '{safe_name}' ({len(data):,} bytes, {img_mime})",
                image_data_url=f"data:{img_mime};base64,{b64}",
            )

    # 2. Audio files (sent as Document)
    if ext in AUDIO_EXTS or mime.startswith("audio/"):
        return ExtractedFile(
            kind="audio",
            filename=safe_name,
            summary=f"Audio file '{safe_name}' ({len(data):,} bytes)",
        )

    # 3. PDF
    if ext == ".pdf" or mime == "application/pdf" or data[:4] == b"%PDF":
        text, pages = _extract_pdf(data)
        return ExtractedFile(
            kind="text",
            filename=safe_name,
            summary=f"PDF '{safe_name}' ({pages} pages, {len(text):,} extracted chars)",
            full_text=text,
        )

    # 4. Word (.docx)
    if ext == ".docx" or "wordprocessingml.document" in mime:
        text = _extract_docx(data)
        return ExtractedFile(
            kind="text",
            filename=safe_name,
            summary=f"Word document '{safe_name}' ({len(text):,} chars)",
            full_text=text,
        )

    # 5. Excel (.xlsx / .xlsm)
    if ext in {".xlsx", ".xlsm"} or "spreadsheetml.sheet" in mime:
        text, sheets = _extract_xlsx(data)
        return ExtractedFile(
            kind="text",
            filename=safe_name,
            summary=f"Excel workbook '{safe_name}' ({sheets} sheet(s), {len(text):,} chars)",
            full_text=text,
        )

    # 6. PowerPoint (.pptx)
    if ext == ".pptx" or "presentationml.presentation" in mime:
        text, slides = _extract_pptx(data)
        return ExtractedFile(
            kind="text",
            filename=safe_name,
            summary=f"PowerPoint '{safe_name}' ({slides} slide(s), {len(text):,} chars)",
            full_text=text,
        )

    # 7. Jupyter Notebook (.ipynb)
    if ext == ".ipynb":
        text = _extract_ipynb(data)
        return ExtractedFile(
            kind="text",
            filename=safe_name,
            summary=f"Jupyter notebook '{safe_name}' ({len(text):,} chars)",
            full_text=text,
        )

    # 8. Archives (.zip, .tar, .tar.gz, .tgz)
    if (
        ext in {".zip", ".tar", ".tgz"}
        or lower_name.endswith((".tar.gz", ".tar.bz2", ".tar.xz"))
        or zipfile.is_zipfile(io.BytesIO(data))
    ):
        if _depth >= MAX_ARCHIVE_DEPTH:
            return ExtractedFile(
                kind="text",
                filename=safe_name,
                summary=f"Nested archive '{safe_name}' (skipped beyond depth {MAX_ARCHIVE_DEPTH})",
                full_text=f"[Nested archive '{safe_name}' not expanded beyond depth {MAX_ARCHIVE_DEPTH}]",
            )
        text, count = _extract_archive(data, safe_name, _depth=_depth)
        return ExtractedFile(
            kind="text",
            filename=safe_name,
            summary=f"Archive '{safe_name}' ({count} entries, {len(text):,} extracted chars)",
            full_text=text,
        )

    # 9. SQLite databases
    if ext in SQLITE_EXTS or data[:16] == b"SQLite format 3\x00":
        text = _extract_sqlite(data)
        return ExtractedFile(
            kind="text",
            filename=safe_name,
            summary=f"SQLite database '{safe_name}' ({len(data):,} bytes)",
            full_text=text,
        )

    # 10. CSV / TSV
    if ext in {".csv", ".tsv"}:
        text = _extract_csv(data, delimiter="\t" if ext == ".tsv" else ",")
        return ExtractedFile(
            kind="text",
            filename=safe_name,
            summary=f"Tabular file '{safe_name}' ({len(text):,} chars)",
            full_text=text,
        )

    # 11. HTML / HTM
    if ext in {".html", ".htm"} or mime == "text/html":
        text = _extract_html(data)
        return ExtractedFile(
            kind="text",
            filename=safe_name,
            summary=f"HTML file '{safe_name}' ({len(data):,} bytes, {len(text):,} extracted chars)",
            full_text=text,
        )

    # 12. Any text / code / config / JSON / Markdown / unknown UTF-8 file
    if not _looks_binary(data):
        decoded = _decode_text(data)
        lines = decoded.count("\n") + 1
        return ExtractedFile(
            kind="text",
            filename=safe_name,
            summary=f"Text/code file '{safe_name}' ({lines:,} lines, {len(decoded):,} chars)",
            full_text=decoded,
        )

    return ExtractedFile(
        kind="binary",
        filename=safe_name,
        summary=(
            f"Binary file '{safe_name}' ({len(data):,} bytes, type: {mime or 'unknown'}). "
            "Saved in uploads/ — can be inspected with the run_python tool."
        ),
        full_text="",
    )


def _decode_text(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "utf-16", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _looks_binary(data: bytes) -> bool:
    if not data:
        return False
    sample = data[:8192]
    if b"\x00" in sample:
        # Allow UTF-16 BOM
        if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
            return False
        return True
    non_text = sum(1 for b in sample if b < 9 or (13 < b < 32 and b != 27))
    return (non_text / len(sample)) > 0.15


def _extract_pdf(data: bytes) -> tuple[str, int]:
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        parts: list[str] = []
        total = len(reader.pages)
        for idx, page in enumerate(reader.pages, 1):
            try:
                txt = (page.extract_text() or "").strip()
            except Exception:  # noqa: BLE001
                txt = ""
            parts.append(f"=== [Page {idx} of {total}] ===\n{txt or '(no selectable text on this page — scanned image page)'}")
        return "\n\n".join(parts), total
    except Exception as exc:  # noqa: BLE001
        log.exception("PDF extraction failed")
        return f"(Could not parse PDF text: {exc})", 0


def _extract_docx(data: bytes) -> str:
    try:
        from docx import Document

        doc = Document(io.BytesIO(data))
        out: list[str] = []
        for p in doc.paragraphs:
            if p.text.strip():
                out.append(p.text)
        for t_idx, table in enumerate(doc.tables, 1):
            rows_txt: list[str] = [f"\n--- [Table {t_idx}] ---"]
            for row in table.rows:
                cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                rows_txt.append(" | ".join(cells))
            out.extend(rows_txt)
        return "\n".join(out).strip() or "(Empty Word document)"
    except Exception as exc:  # noqa: BLE001
        log.exception("DOCX extraction failed")
        return f"(Could not parse Word document: {exc})"


def _extract_xlsx(data: bytes) -> tuple[str, int]:
    try:
        from openpyxl import load_workbook

        wb = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
        out: list[str] = []
        sheets = wb.sheetnames
        for name in sheets:
            ws = wb[name]
            out.append(f"=== [Sheet: {name}] ===")
            row_count = 0
            for row in ws.iter_rows(values_only=True):
                if any(cell is not None and str(cell).strip() != "" for cell in row):
                    vals = ["" if c is None else str(c).strip() for c in row]
                    out.append(" | ".join(vals))
                    row_count += 1
                    if row_count >= 1500:
                        out.append("… [sheet truncated at 1,500 non-empty rows; use run_python on uploads/ for full analysis]")
                        break
            if row_count == 0:
                out.append("(empty sheet)")
        wb.close()
        return "\n".join(out), len(sheets)
    except Exception as exc:  # noqa: BLE001
        log.exception("XLSX extraction failed")
        return f"(Could not parse Excel workbook: {exc})", 0


def _extract_pptx(data: bytes) -> tuple[str, int]:
    try:
        from pptx import Presentation

        prs = Presentation(io.BytesIO(data))
        out: list[str] = []
        total = len(prs.slides)
        for idx, slide in enumerate(prs.slides, 1):
            lines: list[str] = [f"=== [Slide {idx} of {total}] ==="]
            for shape in slide.shapes:
                if getattr(shape, "has_text_frame", False):
                    for para in shape.text_frame.paragraphs:
                        txt = para.text.strip()
                        if txt:
                            lines.append(txt)
                if getattr(shape, "has_table", False):
                    for row in shape.table.rows:
                        lines.append(" | ".join(c.text.strip().replace("\n", " ") for c in row.cells))
            if getattr(slide, "has_notes_slide", False) and slide.notes_slide.notes_text_frame:
                notes = slide.notes_slide.notes_text_frame.text.strip()
                if notes:
                    lines.append(f"[Speaker Notes]: {notes}")
            out.append("\n".join(lines))
        return "\n\n".join(out) or "(Empty presentation)", total
    except Exception as exc:  # noqa: BLE001
        log.exception("PPTX extraction failed")
        return f"(Could not parse PowerPoint: {exc})", 0


def _extract_ipynb(data: bytes) -> str:
    try:
        nb = json.loads(_decode_text(data))
        cells = nb.get("cells") or []
        parts: list[str] = []
        for idx, cell in enumerate(cells, 1):
            ctype = cell.get("cell_type", "cell")
            src = "".join(cell.get("source") or [])
            parts.append(f"--- [Cell {idx} ({ctype})] ---\n{src}")
            for out in cell.get("outputs") or []:
                txt = "".join(out.get("text") or out.get("data", {}).get("text/plain") or [])
                if txt.strip():
                    parts.append(f"[Output]:\n{txt.strip()[:1500]}")
        return "\n\n".join(parts) or "(Empty notebook)"
    except Exception as exc:  # noqa: BLE001
        return f"(Invalid .ipynb JSON: {exc})"


def _extract_csv(data: bytes, delimiter: str = ",") -> str:
    text = _decode_text(data)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows: list[list[str]] = []
    total_rows = 0
    for r in reader:
        total_rows += 1
        if len(rows) < 500:
            rows.append(r)
    header_info = f"Total rows: {total_rows:,} | Columns: {len(rows[0]) if rows else 0}\n"
    formatted = "\n".join(" | ".join(r) for r in rows)
    if total_rows > 500:
        formatted += f"\n… [showing first 500 of {total_rows:,} rows; full CSV saved in uploads/ for run_python]"
    return header_info + formatted


def _extract_html(data: bytes) -> str:
    raw = _decode_text(data)
    if len(raw) <= 30_000:
        # Small enough to include full HTML source directly!
        return raw
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(raw, "html.parser")
        title = soup.title.string.strip() if (soup.title and soup.title.string) else "(no title)"
        scripts = len(soup.find_all("script"))
        styles = len(soup.find_all("style"))
        for tag in soup(["script", "style", "svg", "noscript"]):
            tag.decompose()
        visible = "\n".join(line.strip() for line in soup.get_text("\n").splitlines() if line.strip())
        return (
            f"[HTML Summary: title={title!r}, raw_size={len(raw):,} chars, "
            f"<script> tags={scripts}, <style> tags={styles}. "
            f"Raw HTML is saved in uploads/ and searchable via workspace_search / workspace_read_chunk.]\n\n"
            f"=== Visible Text ===\n{visible}\n\n"
            f"=== Raw HTML Head Preview (first 8,000 chars) ===\n{raw[:8000]}"
        )
    except Exception:  # noqa: BLE001
        return raw


def _extract_sqlite(data: bytes) -> str:
    tmp = tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False)
    try:
        tmp.write(data)
        tmp.close()
        conn = sqlite3.connect(f"file:{tmp.name}?mode=ro", uri=True)
        try:
            conn.execute("PRAGMA trusted_schema = OFF")
            conn.execute("PRAGMA query_only = ON")
            cur = conn.cursor()
            tables = [
                r[0]
                for r in cur.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                ).fetchall()
            ]
            lines = [f"Tables ({len(tables)}): {', '.join(tables) or 'none'}"]
            for tbl in tables[:20]:
                # SQLite identifiers cannot be bound via `?`; double-quote escaping (`""`) +
                # `mode=ro` + `trusted_schema=OFF` prevents identifier breakout & trigger execution.
                safe_tbl = str(tbl).replace('"', '""')
                cnt = cur.execute(f'SELECT COUNT(*) FROM "{safe_tbl}"').fetchone()[0]  # nosec B608
                cols = [c[1] for c in cur.execute(f'PRAGMA table_info("{safe_tbl}")').fetchall()]
                lines.append(f"\n=== Table: {tbl} ({cnt:,} rows) ===\nColumns: {', '.join(cols)}")
                sample = cur.execute(f'SELECT * FROM "{safe_tbl}" LIMIT 10').fetchall()  # nosec B608
                for row in sample:
                    lines.append("  " + " | ".join(repr(v) for v in row))
            return "\n".join(lines)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        return f"(Could not inspect SQLite DB: {exc})"
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _extract_archive(data: bytes, filename: str, *, _depth: int = 0) -> tuple[str, int]:
    manifest: list[str] = ["=== Archive File Tree ==="]
    extracted_parts: list[str] = []
    total_bytes = 0
    count = 0

    try:
        if zipfile.is_zipfile(io.BytesIO(data)):
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                infos = zf.infolist()
                count = len(infos)
                for info in infos[:MAX_ARCHIVE_MEMBERS]:
                    if info.is_dir():
                        continue
                    manifest.append(f"- {info.filename} ({info.file_size:,} bytes)")
                    if (
                        info.file_size <= MAX_ARCHIVE_MEMBER_BYTES
                        and total_bytes < MAX_ARCHIVE_TOTAL_BYTES
                        and not info.filename.startswith("__MACOSX/")
                    ):
                        budget = min(MAX_ARCHIVE_MEMBER_BYTES, MAX_ARCHIVE_TOTAL_BYTES - total_bytes)
                        try:
                            with zf.open(info) as member_stream:
                                raw = member_stream.read(budget + 1)
                        except zipfile.BadZipFile:
                            extracted_parts.append(
                                f"=== [Archive Member: {info.filename}] ===\n[skipped: corrupted or spoofed zip header]"
                            )
                            continue
                        if len(raw) > budget:
                            extracted_parts.append(
                                f"=== [Archive Member: {info.filename}] ===\n[skipped: exceeds safe decompression limit]"
                            )
                            continue
                        total_bytes += len(raw)
                        sub = extract_file(raw, Path(info.filename).name, _depth=_depth + 1)
                        if sub.kind == "text" and sub.full_text.strip():
                            snippet = sub.full_text[:6000]
                            if len(sub.full_text) > 6000:
                                snippet += f"\n… [truncated member, {len(sub.full_text):,} chars total]"
                            extracted_parts.append(f"=== [Archive Member: {info.filename}] ===\n{snippet}")
        else:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
                members = tf.getmembers()
                count = len(members)
                for m in members[:MAX_ARCHIVE_MEMBERS]:
                    if not m.isfile():
                        continue
                    manifest.append(f"- {m.name} ({m.size:,} bytes)")
                    if m.size <= MAX_ARCHIVE_MEMBER_BYTES and total_bytes < MAX_ARCHIVE_TOTAL_BYTES:
                        fobj = tf.extractfile(m)
                        if fobj:
                            budget = min(MAX_ARCHIVE_MEMBER_BYTES, MAX_ARCHIVE_TOTAL_BYTES - total_bytes)
                            raw = fobj.read(budget + 1)
                            if len(raw) > budget:
                                extracted_parts.append(
                                    f"=== [Archive Member: {m.name}] ===\n[skipped: exceeds safe decompression limit]"
                                )
                                continue
                            total_bytes += len(raw)
                            sub = extract_file(raw, Path(m.name).name, _depth=_depth + 1)
                            if sub.kind == "text" and sub.full_text.strip():
                                snippet = sub.full_text[:6000]
                                extracted_parts.append(f"=== [Archive Member: {m.name}] ===\n{snippet}")
    except Exception as exc:  # noqa: BLE001
        return f"(Could not unpack archive '{filename}': {exc})", 0

    full = "\n".join(manifest)
    if extracted_parts:
        full += "\n\n" + "\n\n".join(extracted_parts)
    return full, count
