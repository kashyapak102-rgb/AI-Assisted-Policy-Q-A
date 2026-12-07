"""Parse PDF (PyMuPDF), DOCX (python-docx) and TXT/MD into heading/paragraph blocks with pages.

Metadata (title, version, effective date) comes from uploader input first, then file properties,
then a front-matter or cover-page line such as "Version: 2.0" / "Effective date: 2025-04-01".
Anything not found is stored as "unknown", never guessed.
"""
from __future__ import annotations

import re
import statistics
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

NUMBERED_HEADING = re.compile(r"^(?:section\s+)?(\d+(?:\.\d+){0,3})[.)]?\s+([A-Z][^\n]{1,90})$", re.IGNORECASE)
VERSION_RE = re.compile(r"\bversion\s*[:\-]?\s*v?(\d+(?:\.\d+)*)\b", re.IGNORECASE)
EFFECTIVE_RE = re.compile(
    r"\beffective(?:\s+date)?\s*[:\-]?\s*(\d{4}-\d{2}-\d{2}|\d{1,2}\s+\w+\s+\d{4}|\w+\s+\d{1,2},\s*\d{4})",
    re.IGNORECASE,
)
TITLE_RE = re.compile(r"^\s*title\s*:\s*(.+)$", re.IGNORECASE | re.MULTILINE)


@dataclass
class Block:
    kind: str  # heading | para
    text: str
    level: int = 0
    page: int | None = None


@dataclass
class ParsedDoc:
    blocks: list[Block] = field(default_factory=list)
    title: str | None = None
    version: str | None = None
    effective_date: str | None = None
    num_pages: int | None = None


def _normalise_date(s: str | None) -> str | None:
    if not s:
        return None
    s = s.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    from datetime import datetime

    for fmt in ("%d %B %Y", "%d %b %Y", "%B %d, %Y", "%b %d, %Y", "%B %d,%Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _meta_from_text(head: str, doc: ParsedDoc) -> None:
    if not doc.version:
        m = VERSION_RE.search(head)
        if m:
            doc.version = m.group(1)
    if not doc.effective_date:
        m = EFFECTIVE_RE.search(head)
        if m:
            doc.effective_date = _normalise_date(m.group(1))
    if not doc.title:
        m = TITLE_RE.search(head)
        if m:
            doc.title = m.group(1).strip().strip('"')


# ---------------------------------------------------------------- PDF
def parse_pdf(path: Path) -> ParsedDoc:
    import pymupdf

    doc = ParsedDoc()
    pdf = pymupdf.open(path)
    doc.num_pages = pdf.page_count
    meta = pdf.metadata or {}
    if meta.get("title"):
        doc.title = meta["title"].strip()
    lines: list[tuple[str, float, bool, int]] = []
    for pno, page in enumerate(pdf, start=1):
        d = page.get_text("dict")
        for b in d["blocks"]:
            if b.get("type") != 0:
                continue
            for ln in b["lines"]:
                spans = [s for s in ln["spans"] if s["text"].strip()]
                if not spans:
                    continue
                text = unicodedata.normalize("NFKC", "".join(s["text"] for s in spans)).strip()
                size = max(s["size"] for s in spans)
                bold = all(("bold" in s["font"].lower()) or (s["flags"] & 16) for s in spans)
                lines.append((text, size, bold, pno))
    pdf.close()
    if not lines:
        return doc
    body = statistics.median([sz for _, sz, _, _ in lines])
    _meta_from_text("\n".join(t for t, *_ in lines[:25]), doc)
    para: list[str] = []
    para_page = None

    def flush() -> None:
        nonlocal para, para_page
        if para:
            doc.blocks.append(Block("para", " ".join(para).strip(), page=para_page))
        para, para_page = [], None

    for text, size, bold, pno in lines:
        is_heading = False
        level = 2
        if len(text) <= 100 and not text.endswith((".", ",", ";")):
            if size >= body * 1.35:
                is_heading, level = True, 1
            elif size >= body * 1.12 or (bold and len(text.split()) <= 12):
                is_heading, level = True, 2
            m = NUMBERED_HEADING.match(text)
            if m and (bold or size > body * 1.05):
                is_heading, level = True, m.group(1).count(".") + 2
        if is_heading:
            flush()
            doc.blocks.append(Block("heading", text, level=level, page=pno))
        else:
            if para_page is None:
                para_page = pno
            if para and para_page != pno:
                flush()
                para_page = pno
            para.append(text)
            if text.endswith((".", ":", ";")) and len(" ".join(para)) > 200:
                flush()
    flush()
    return doc


# ---------------------------------------------------------------- DOCX
def parse_docx(path: Path) -> ParsedDoc:
    import docx

    doc = ParsedDoc()
    d = docx.Document(str(path))
    cp = d.core_properties
    if cp.title:
        doc.title = cp.title.strip()
    if cp.version:
        doc.version = cp.version.strip().lstrip("vV")
    page = 1
    has_breaks = False
    head_text = []
    for p in d.paragraphs:
        xml = p._p.xml
        breaks = xml.count('w:type="page"') + xml.count("lastRenderedPageBreak")
        if breaks:
            has_breaks = True
            page += breaks
        text = p.text.strip()
        if not text:
            continue
        if len(head_text) < 25:
            head_text.append(text)
        style = (p.style.name or "").lower() if p.style is not None else ""
        if style == "title":
            doc.title = doc.title or text
            doc.blocks.append(Block("heading", text, level=1, page=page))
        elif style.startswith("heading"):
            try:
                lvl = int(style.split()[-1])
            except ValueError:
                lvl = 2
            doc.blocks.append(Block("heading", text, level=lvl + 1, page=page))
        else:
            m = NUMBERED_HEADING.match(text)
            if m and len(text) < 80 and not text.endswith("."):
                doc.blocks.append(Block("heading", text, level=m.group(1).count(".") + 2, page=page))
            else:
                doc.blocks.append(Block("para", text, page=page))
    for t in d.tables:
        for row in t.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                doc.blocks.append(Block("para", " | ".join(cells), page=page))
    if not has_breaks:
        for b in doc.blocks:
            b.page = None  # DOCX without rendered page breaks: no reliable page numbers
    doc.num_pages = page if has_breaks else None
    _meta_from_text("\n".join(head_text), doc)
    return doc


# ---------------------------------------------------------------- TXT / MD
def parse_text(path: Path) -> ParsedDoc:
    raw = path.read_text(encoding="utf-8", errors="replace")
    doc = ParsedDoc()
    # YAML-ish front matter
    fm = re.match(r"^---\n(.*?)\n---\n", raw, re.DOTALL)
    if fm:
        _meta_from_text(fm.group(1), doc)
        raw = raw[fm.end():]
    _meta_from_text("\n".join(raw.splitlines()[:25]), doc)
    para: list[str] = []

    def flush() -> None:
        nonlocal para
        if para:
            doc.blocks.append(Block("para", " ".join(para).strip()))
        para = []

    for line in raw.splitlines():
        s = line.strip()
        if not s:
            flush()
            continue
        md = re.match(r"^(#{1,6})\s+(.*)$", s)
        num = NUMBERED_HEADING.match(s)
        if md:
            flush()
            lvl = len(md.group(1))
            doc.blocks.append(Block("heading", md.group(2).strip(), level=lvl))
            if lvl == 1 and not doc.title:
                doc.title = md.group(2).strip()
        elif num and len(s) < 80 and not s.endswith("."):
            flush()
            doc.blocks.append(Block("heading", s, level=num.group(1).count(".") + 2))
        elif s.startswith(("- ", "* ", "• ")) or re.match(r"^\d+\.\s", s):
            flush()
            para.append(s)
            flush()
        else:
            para.append(s)
    flush()
    return doc


def parse_file(path: Path) -> ParsedDoc:
    ext = path.suffix.lower()
    if ext == ".pdf":
        return parse_pdf(path)
    if ext == ".docx":
        return parse_docx(path)
    if ext in (".txt", ".md", ".markdown"):
        return parse_text(path)
    raise ValueError(f"Unsupported file type {ext}. Use PDF, DOCX, TXT or MD.")


ALLOWED_EXT = {".pdf", ".docx", ".txt", ".md", ".markdown"}
MAGIC = {".pdf": b"%PDF", ".docx": b"PK\x03\x04"}


def check_file_type(name: str, data: bytes) -> str:
    ext = Path(name).suffix.lower()
    if ext not in ALLOWED_EXT:
        raise ValueError(f"File type {ext or '(none)'} is not allowed. Use PDF, DOCX, TXT or MD.")
    magic = MAGIC.get(ext)
    if magic and not data.startswith(magic):
        raise ValueError(f"File content does not look like a real {ext} file.")
    if ext in (".txt", ".md", ".markdown"):
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("Text files must be UTF-8.")
    return ext
