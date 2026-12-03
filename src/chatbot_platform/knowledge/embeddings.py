"""Embedding providers.

`HashingEmbedder` is the default: no model, no network, deterministic, and good
enough to make hybrid retrieval meaningful in tests and demos. Production swaps
in `ProviderEmbedder`, which points at any OpenAI-compatible /embeddings
endpoint — the store and the retriever do not change.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence
from typing import Protocol

from .text import char_ngrams, tokenize


class Embedder(Protocol):
    dim: int

    def embed(self, texts: Sequence[str]) -> list[tuple[float, ...]]: ...


class HashingEmbedder:
    """Feature-hashing embedder over word tokens + character 4-grams.

    Character n-grams matter for Turkish: agglutinative suffixes mean "izni" and
    "izinler" share no word token, but they share n-grams.
    """

    def __init__(self, dim: int = 512, ngram_weight: float = 0.35) -> None:
        self.dim = dim
        self.ngram_weight = ngram_weight

    def _bucket(self, token: str, salt: str) -> int:
        digest = hashlib.blake2b(f"{salt}:{token}".encode(), digest_size=8).digest()
        return int.from_bytes(digest, "big") % self.dim

    def embed_one(self, text: str) -> tuple[float, ...]:
        vec = [0.0] * self.dim
        for token in tokenize(text):
            vec[self._bucket(token, "w")] += 1.0
            for gram in char_ngrams(token):
                vec[self._bucket(gram, "g")] += self.ngram_weight
        norm = math.sqrt(sum(v * v for v in vec))
        if norm == 0:
            return tuple(vec)
        return tuple(v / norm for v in vec)

    def embed(self, texts: Sequence[str]) -> list[tuple[float, ...]]:
        return [self.embed_one(t) for t in texts]


class ProviderEmbedder:
    """Embeddings from an OpenAI-compatible endpoint (local vLLM/TEI or hosted)."""

    def __init__(self, base_url: str, model: str, api_key: str = "", dim: int = 1024,
                 timeout: float = 60.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.dim = dim
        self.timeout = timeout

    def embed(self, texts: Sequence[str]) -> list[tuple[float, ...]]:
        import json
        import urllib.request

        payload = json.dumps({"model": self.model, "input": list(texts)}).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            f"{self.base_url}/embeddings", data=payload, headers=headers, method="POST"
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        data = sorted(body["data"], key=lambda d: d.get("index", 0))
        vectors = [tuple(float(x) for x in d["embedding"]) for d in data]
        if vectors:
            self.dim = len(vectors[0])
        return vectors


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b:
        return 0.0
    n = min(len(a), len(b))
    dot = sum(a[i] * b[i] for i in range(n))
    na = math.sqrt(sum(x * x for x in a[:n]))
    nb = math.sqrt(sum(x * x for x in b[:n]))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)
