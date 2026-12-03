"""Paragraph-aware chunking with overlap.

Deliberately simple and deterministic: an eval number is only comparable across
runs if the chunker is reproducible. Change it, re-run the eval gate.
"""

from __future__ import annotations


def chunk_text(text: str, max_chars: int = 900, overlap: int = 120) -> list[str]:
    """Split on paragraph boundaries, then hard-wrap oversized paragraphs."""
    if not text.strip():
        return []

    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    chunks: list[str] = []
    buf = ""

    def flush() -> None:
        nonlocal buf
        if buf.strip():
            chunks.append(buf.strip())
        buf = ""

    for para in paragraphs:
        if len(para) > max_chars:
            flush()
            start = 0
            while start < len(para):
                end = start + max_chars
                piece = para[start:end]
                chunks.append(piece.strip())
                if end >= len(para):
                    break
                start = end - overlap
            continue

        candidate = f"{buf}\n\n{para}".strip() if buf else para
        if len(candidate) <= max_chars:
            buf = candidate
        else:
            flush()
            tail = chunks[-1][-overlap:] if chunks and overlap else ""
            buf = f"{tail}\n\n{para}".strip() if tail else para

    flush()
    return [c for c in chunks if c]
