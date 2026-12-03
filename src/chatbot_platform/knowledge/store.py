"""Chunk store with hybrid retrieval and **ACL enforced inside the query**.

The important design property: authorization is a `WHERE` clause, not a
post-filter. Filtering after retrieval leaks (a forbidden chunk influenced the
ranking) and corrupts precision (top-k filled with rows the caller may not see).
Every query below therefore carries the caller's groups and clearance.

Storage: SQLite. Embeddings are stored as JSON and scored in Python — right for a
reference implementation and for corpora up to ~10^5 chunks. A production vector
store must accept the same predicate; see docs/architecture.md.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
import sqlite3
import threading
from collections import Counter
from pathlib import Path

from ..models import DATA_CLASSES, Chunk, Document, Principal, class_rank
from .embeddings import cosine
from .text import tokenize

_SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS documents (
    doc_id     TEXT PRIMARY KEY,
    source_uri TEXT NOT NULL,
    title      TEXT NOT NULL DEFAULT '',
    data_class TEXT NOT NULL DEFAULT 'internal',
    source     TEXT NOT NULL DEFAULT 'filesystem',
    updated_at TEXT NOT NULL DEFAULT '',
    metadata   TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS chunks (
    chunk_id   TEXT PRIMARY KEY,
    doc_id     TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
    ordinal    INTEGER NOT NULL DEFAULT 0,
    text       TEXT NOT NULL,
    embedding  TEXT NOT NULL DEFAULT '[]',
    data_class TEXT NOT NULL DEFAULT 'internal',
    source_uri TEXT NOT NULL DEFAULT '',
    title      TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS chunk_acl (
    chunk_id TEXT NOT NULL,
    grp      TEXT NOT NULL,
    PRIMARY KEY (chunk_id, grp)
);

CREATE INDEX IF NOT EXISTS idx_chunks_doc   ON chunks(doc_id);
CREATE INDEX IF NOT EXISTS idx_acl_group    ON chunk_acl(grp);
CREATE INDEX IF NOT EXISTS idx_docs_source  ON documents(source);
"""

_NO_GROUP = "__no_group__"
_K1, _B = 1.2, 0.75
_LEX_SATURATION = 2.5
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)


class ChunkStore:
    def __init__(self, db_path: str | Path = "chatbot.db", vector_weight: float = 0.5) -> None:
        self.db_path = str(db_path)
        self.vector_weight = vector_weight
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # ------------------------------------------------------------------ write
    def upsert_document(self, doc: Document, chunks: list[str], embeddings: list[tuple[float, ...]]) -> int:
        """Replace a document and its chunks atomically. Returns chunk count."""
        if len(chunks) != len(embeddings):
            raise ValueError("chunks and embeddings must align")
        updated = doc.updated_at or dt.datetime.now(dt.timezone.utc).isoformat()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO documents (doc_id, source_uri, title, data_class, source, updated_at, metadata)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(doc_id) DO UPDATE SET
                    source_uri=excluded.source_uri, title=excluded.title,
                    data_class=excluded.data_class, source=excluded.source,
                    updated_at=excluded.updated_at, metadata=excluded.metadata
                """,
                (doc.doc_id, doc.source_uri, doc.title, doc.data_class, doc.source,
                 updated, json.dumps(doc.metadata, ensure_ascii=False)),
            )
            cur.execute("DELETE FROM chunk_acl WHERE chunk_id IN "
                        "(SELECT chunk_id FROM chunks WHERE doc_id=?)", (doc.doc_id,))
            cur.execute("DELETE FROM chunks WHERE doc_id=?", (doc.doc_id,))
            for i, (text, emb) in enumerate(zip(chunks, embeddings, strict=True)):
                chunk_id = f"{doc.doc_id}#{i}"
                cur.execute(
                    """INSERT INTO chunks
                       (chunk_id, doc_id, ordinal, text, embedding, data_class, source_uri, title)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (chunk_id, doc.doc_id, i, text, json.dumps(list(emb)), doc.data_class,
                     doc.source_uri, doc.title),
                )
                for grp in doc.acl_groups:
                    cur.execute(
                        "INSERT OR IGNORE INTO chunk_acl (chunk_id, grp) VALUES (?,?)",
                        (chunk_id, grp),
                    )
            self._conn.commit()
        return len(chunks)

    def delete_document(self, doc_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM chunk_acl WHERE chunk_id IN "
                               "(SELECT chunk_id FROM chunks WHERE doc_id=?)", (doc_id,))
            self._conn.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
            self._conn.execute("DELETE FROM documents WHERE doc_id=?", (doc_id,))
            self._conn.commit()

    # ------------------------------------------------------------------- read
    def count(self) -> dict[str, int]:
        docs = self._conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        chunks = self._conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        return {"documents": int(docs), "chunks": int(chunks)}

    def list_documents(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT doc_id, source_uri, title, data_class, source, updated_at FROM documents "
            "ORDER BY doc_id"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_document(self, doc_id: str) -> dict | None:
        row = self._conn.execute("SELECT * FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
        return dict(row) if row else None

    # ----------------------------------------------------------------- search
    def _eligible_classes(self, principal: Principal) -> list[str]:
        limit = class_rank(principal.clearance)
        return [c for c in DATA_CLASSES if class_rank(c) <= limit]

    def search(
        self,
        query: str,
        principal: Principal,
        embedding: tuple[float, ...] | None = None,
        k: int = 5,
        sources: list[str] | None = None,
        min_score: float = 0.0,
    ) -> list[Chunk]:
        classes = self._eligible_classes(principal)
        groups = list(principal.groups) or [_NO_GROUP]
        class_marks = ",".join("?" * len(classes))
        group_marks = ",".join("?" * len(groups))

        sql = [
            "SELECT c.chunk_id, c.doc_id, c.text, c.embedding, c.data_class,",
            "       c.source_uri, c.title, d.source, d.metadata",
            "FROM chunks c JOIN documents d ON d.doc_id = c.doc_id",
            f"WHERE c.data_class IN ({class_marks})",
            # ---- authorization lives HERE, inside the query ----
            "  AND (",
            "        NOT EXISTS (SELECT 1 FROM chunk_acl a WHERE a.chunk_id = c.chunk_id)",
            "        OR EXISTS (SELECT 1 FROM chunk_acl a WHERE a.chunk_id = c.chunk_id",
            f"                   AND a.grp IN ({group_marks}))",
            "      )",
        ]
        params: list[object] = [*classes, *groups]

        if sources:
            source_marks = ",".join("?" * len(sources))
            sql.append(f"  AND d.source IN ({source_marks})")
            params.extend(sources)

        rows = self._conn.execute("\n".join(sql), params).fetchall()
        if not rows:
            return []

        q_tokens = tokenize(query)
        token_lists = [tokenize(r["text"]) for r in rows]
        lexical = _bm25(q_tokens, token_lists)

        scored: list[Chunk] = []
        for row, lex, toks in zip(rows, lexical, token_lists, strict=True):
            vec = tuple(json.loads(row["embedding"]))
            sim = cosine(embedding, vec) if embedding else _jaccard(q_tokens, toks)
            # Saturating lexical score: an absolute scale, not "best of this set".
            # Normalising by the max would make the least-bad document look perfect
            # and quietly break any relevance floor.
            lex_score = lex / (lex + _LEX_SATURATION) if lex > 0 else 0.0
            hybrid = (1 - self.vector_weight) * lex_score + self.vector_weight * max(sim, 0.0)
            if hybrid < min_score:
                continue
            scored.append(
                Chunk(
                    chunk_id=row["chunk_id"],
                    doc_id=row["doc_id"],
                    text=row["text"],
                    source_uri=row["source_uri"],
                    data_class=row["data_class"],
                    title=row["title"],
                    embedding=vec,
                    score=round(hybrid, 6),
                    metadata={"source": row["source"], **json.loads(row["metadata"] or "{}")},
                )
            )

        scored.sort(key=lambda c: c.score, reverse=True)
        return scored[:k]

    def close(self) -> None:
        self._conn.close()


# --------------------------------------------------------------------- scoring
def _bm25(query_tokens: list[str], docs: list[list[str]]) -> list[float]:
    n = len(docs)
    avgdl = (sum(len(d) for d in docs) / n) if n else 1.0
    df: Counter[str] = Counter()
    for toks in docs:
        df.update(set(toks))
    scores: list[float] = []
    for toks in docs:
        tf = Counter(toks)
        dl = len(toks)
        total = 0.0
        for term in query_tokens:
            if term not in tf:
                continue
            idf = math.log(1 + (n - df[term] + 0.5) / (df[term] + 0.5))
            denom = tf[term] + _K1 * (1 - _B + _B * dl / avgdl)
            total += idf * (tf[term] * (_K1 + 1)) / denom
        scores.append(total)
    return scores


def _jaccard(a: list[str], b: list[str]) -> float:
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)
