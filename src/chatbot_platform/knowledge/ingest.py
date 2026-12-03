"""Ingestion: connector -> chunker -> embedder -> store.

Idempotent by design. Re-running it replaces a document's chunks, so a re-ingest
after a chunking change is the normal way to roll one out — and the eval gate is
what tells you whether that change was an improvement.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..models import Principal
from .chunking import chunk_text
from .connectors.base import Connector
from .embeddings import Embedder
from .store import ChunkStore


@dataclass
class IngestReport:
    documents: int = 0
    chunks: int = 0
    unrestricted: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "documents": self.documents,
            "chunks": self.chunks,
            "unrestricted": self.unrestricted,
            "skipped": self.skipped,
        }


class Ingestor:
    def __init__(
        self,
        store: ChunkStore,
        embedder: Embedder,
        max_chars: int = 900,
        overlap: int = 120,
    ) -> None:
        self.store = store
        self.embedder = embedder
        self.max_chars = max_chars
        self.overlap = overlap

    def ingest(self, connector: Connector, only: list[str] | None = None) -> IngestReport:
        report = IngestReport()
        targets = only if only is not None else connector.list()
        for doc_id in targets:
            try:
                doc = connector.fetch(doc_id)
            except Exception as exc:  # noqa: BLE001 - one bad file must not stop a run
                report.skipped.append(f"{doc_id}: {exc}")
                continue
            pieces = chunk_text(doc.text, max_chars=self.max_chars, overlap=self.overlap)
            if not pieces:
                report.skipped.append(f"{doc_id}: empty")
                continue
            vectors = self.embedder.embed(pieces)
            report.chunks += self.store.upsert_document(doc, pieces, vectors)
            report.documents += 1
            if not doc.acl_groups and doc.data_class == "public":
                report.unrestricted.append(doc_id)
        return report


class Retriever:
    """Query-side facade. The only thing orchestration talks to."""

    def __init__(self, store: ChunkStore, embedder: Embedder) -> None:
        self.store = store
        self.embedder = embedder

    def query(
        self,
        text: str,
        principal: Principal,
        k: int = 5,
        sources: list[str] | None = None,
        min_score: float = 0.0,
    ):
        vector = self.embedder.embed([text])[0]
        return self.store.search(
            text, principal, embedding=vector, k=k, sources=sources, min_score=min_score
        )
