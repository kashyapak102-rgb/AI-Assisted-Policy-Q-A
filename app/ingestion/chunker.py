"""Section-aware chunking.

Chunks follow the heading tree. A section becomes one chunk; a section longer than
CHUNK_MAX_TOKENS is split at paragraph boundaries into 400-800 token pieces with a
one-paragraph overlap. Short sections stay separate so every citation points to one section.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.config import settings
from app.ingestion.parser import Block


def approx_tokens(text: str) -> int:
    return int(len(text.split()) * 1.3) + 1


@dataclass
class Chunk:
    ord: int
    section_path: str
    section_title: str
    page_start: int | None
    page_end: int | None
    text: str


def chunk_blocks(blocks: list[Block], doc_title: str) -> list[Chunk]:
    sections: list[tuple[list[str], list[Block]]] = []
    stack: list[tuple[int, str]] = []
    current: list[Block] = []

    def close() -> None:
        if current:
            sections.append(([h for _, h in stack], list(current)))

    for b in blocks:
        if b.kind == "heading":
            close()
            current = []
            if b.level <= 1 and b.text.strip().lower() == doc_title.strip().lower():
                stack = []
                continue
            while stack and stack[-1][0] >= b.level:
                stack.pop()
            stack.append((b.level, b.text.strip()))
            # remember heading page for page_start of an empty-so-far section
            current = [Block("marker", "", page=b.page)]
        else:
            current.append(b)
    close()

    chunks: list[Chunk] = []
    max_t, min_t = settings.chunk_max_tokens, settings.chunk_min_tokens
    for path, items in sections:
        paras = [b for b in items if b.kind == "para" and b.text.strip()]
        if not paras:
            continue
        heading_page = items[0].page if items and items[0].kind == "marker" else None
        section_path = " > ".join(path) if path else "(preamble)"
        section_title = path[-1] if path else "(preamble)"
        pieces: list[list[Block]] = []
        cur: list[Block] = []
        cur_tok = 0
        for p in paras:
            t = approx_tokens(p.text)
            if cur and cur_tok + t > max_t and cur_tok >= min_t // 2:
                pieces.append(cur)
                cur = [cur[-1]]  # one-paragraph overlap
                cur_tok = approx_tokens(cur[0].text)
            cur.append(p)
            cur_tok += t
        if cur:
            pieces.append(cur)
        for piece in pieces:
            pages = [b.page for b in piece if b.page is not None]
            if heading_page is not None:
                pages.append(heading_page) if piece is pieces[0] else None
            chunks.append(
                Chunk(
                    ord=len(chunks),
                    section_path=section_path,
                    section_title=section_title,
                    page_start=min(pages) if pages else None,
                    page_end=max(pages) if pages else None,
                    text="\n".join(b.text for b in piece),
                )
            )
    return chunks
