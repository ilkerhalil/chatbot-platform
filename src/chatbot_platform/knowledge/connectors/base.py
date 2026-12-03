"""Connector contract.

Four methods, and every source — file share, wiki, ticketing system, SQL — is one
of these. That is what makes "add a new data source" a plugin, not a sprint:

    list()          -> identifiers
    fetch(id)       -> Document (text + metadata)
    acl(id)         -> (groups, data_class)   # authoritative, from the source
    delta(since)    -> ids changed since a timestamp
"""

from __future__ import annotations

import datetime as dt
from abc import ABC, abstractmethod

from ...models import Document


class Connector(ABC):
    name: str = "connector"

    @abstractmethod
    def list(self) -> list[str]:
        """All document identifiers currently present in the source."""

    @abstractmethod
    def fetch(self, doc_id: str) -> Document:
        """Full document text and metadata."""

    @abstractmethod
    def acl(self, doc_id: str) -> tuple[tuple[str, ...], str]:
        """Authoritative (groups, data_class) for a document."""

    @abstractmethod
    def delta(self, since: dt.datetime) -> list[str]:
        """Identifiers modified since `since` (UTC)."""

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<{type(self).__name__} name={self.name!r}>"
