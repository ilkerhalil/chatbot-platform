"""Example: a connector for a system that is not the filesystem.

Copy this file, implement the four methods, and register the connector in your
own bootstrap code. Nothing else in the platform changes — that is the point of
the contract.

The two rules that decide whether this is safe:

  1. `acl()` must return the source system's authoritative groups and data class.
     Deriving access from a path, a folder name or a document title is how a
     platform starts leaking.
  2. `delta()` must be cheap. A full re-ingest of a large source is what turns a
     nightly job into a weekly incident.
"""

from __future__ import annotations

import datetime as dt
import hashlib

from chatbot_platform.knowledge.connectors.base import Connector
from chatbot_platform.models import Document


class HttpApiConnector(Connector):
    """Pseudocode-shaped connector for a wiki or ticketing system.

    The `requests` calls are deliberately not executed here — this file is
    documentation that type-checks, not a client for a specific vendor.
    """

    name = "wiki"

    def __init__(self, base_url: str, api_key: str, space: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.space = space

    # -- internal -------------------------------------------------------
    def _get(self, path: str, **params) -> dict:
        raise NotImplementedError(
            "wire this to the vendor API: requests.get(url, headers=..., params=...)"
        )

    # -- Connector contract ---------------------------------------------
    def list(self) -> list[str]:
        """All page ids in the space. Paginate — never assume one page."""
        payload = self._get(f"/spaces/{self.space}/pages")
        return [str(page["id"]) for page in payload.get("results", [])]

    def fetch(self, doc_id: str) -> Document:
        page = self._get(f"/pages/{doc_id}")
        body = page.get("body", "")
        # A stable id that survives a title change: hash the source + id, not the text.
        stable = hashlib.sha256(f"{self.name}:{doc_id}".encode()).hexdigest()[:16]
        return Document(
            doc_id=stable,
            source_uri=f"{self.name}://{page['space']}/{doc_id}",
            text=body,
            title=page.get("title", ""),
            data_class=page.get("classification", "internal"),
            acl_groups=tuple(page.get("groups", ())),
            source=self.name,
            updated_at=page.get("updated_at", ""),
            metadata={"version": page.get("version", 1)},
        )

    def acl(self, doc_id: str) -> tuple[tuple[str, ...], str]:
        page = self._get(f"/pages/{doc_id}", fields="groups,classification")
        return tuple(page.get("groups", ())), page.get("classification", "internal")

    def delta(self, since: dt.datetime) -> list[str]:
        payload = self._get(
            f"/spaces/{self.space}/pages", updated_since=since.isoformat(timespec="seconds")
        )
        return [str(page["id"]) for page in payload.get("results", [])]


# ---------------------------------------------------------------------------
# Wiring it up (in your own bootstrap module, not in the library):
#
#     from chatbot_platform.knowledge.ingest import Ingestor
#     from chatbot_platform.knowledge.store import ChunkStore
#     from chatbot_platform.knowledge.embeddings import HashingEmbedder
#
#     connector = HttpApiConnector("https://wiki.internal", api_key, "ENG")
#     store = ChunkStore("chatbot.db")
#     ingestor = Ingestor(store, HashingEmbedder())
#
#     changed = ["page-101", "page-207"]        # or connector.delta(last_run)
#     report = ingestor.ingest(connector, only=changed or connector.delta(last_run))
#     print(report.to_dict())
#
# Then add the source name to the assistant config:
#
#     knowledge:
#       sources: [wiki]
#
# ...and to platform.yaml so the retriever can scope to it.
