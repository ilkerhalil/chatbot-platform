"""Knowledge layer: connectors, chunking, embeddings, hybrid retrieval."""

from __future__ import annotations

from .chunking import chunk_text
from .embeddings import Embedder, HashingEmbedder
from .store import ChunkStore

__all__ = ["chunk_text", "Embedder", "HashingEmbedder", "ChunkStore"]
