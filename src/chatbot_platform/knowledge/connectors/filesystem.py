"""Filesystem connector.

Documents are Markdown/text files with optional YAML front matter:

    ---
    title: İzin Politikası
    acl: [hr, managers]
    data_class: internal
    ---
    Metin...

No front matter -> `data_class: internal` and no group restriction. That default
is deliberate: it fails *closed* on sensitivity (internal, not public) and open on
group membership, which is why the ingest report prints every doc that ends up
unrestricted so it can be reviewed.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from ...errors import ConfigError
from ...models import Document
from .base import Connector

_TEXT_SUFFIXES = {".md", ".txt", ".markdown"}


def _split_front_matter(raw: str) -> tuple[dict, str]:
    if not raw.startswith("---"):
        return {}, raw
    end = raw.find("\n---", 3)
    if end == -1:
        return {}, raw
    header = raw[3:end].strip()
    body = raw[end + 4 :].lstrip("\n")
    try:
        import yaml
    except ModuleNotFoundError as exc:  # pragma: no cover
        raise ConfigError("pyyaml is required to read front matter") from exc
    data = yaml.safe_load(header) or {}
    if not isinstance(data, dict):
        raise ConfigError("front matter must be a mapping")
    return data, body


class FilesystemConnector(Connector):
    def __init__(self, root: str | Path, name: str = "filesystem", default_class: str = "internal"):
        self.root = Path(root).expanduser().resolve()
        if not self.root.is_dir():
            raise ConfigError(f"knowledge root not found: {self.root}")
        self.name = name
        self.default_class = default_class
        self._cache: dict[str, Document] = {}

    # -- discovery ------------------------------------------------------
    def _path_for(self, doc_id: str) -> Path:
        candidate = (self.root / doc_id).resolve()
        if not str(candidate).startswith(str(self.root)):
            raise ConfigError(f"path escapes root: {doc_id!r}")
        return candidate

    def _doc_id(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def list(self) -> list[str]:
        ids = []
        for path in sorted(self.root.rglob("*")):
            if path.is_file() and path.suffix.lower() in _TEXT_SUFFIXES:
                ids.append(self._doc_id(path))
        return ids

    # -- read -----------------------------------------------------------
    def fetch(self, doc_id: str) -> Document:
        path = self._path_for(doc_id)
        if not path.is_file():
            raise ConfigError(f"no such document: {doc_id!r}")
        raw = path.read_text(encoding="utf-8")
        meta, body = _split_front_matter(raw)
        mtime = dt.datetime.fromtimestamp(path.stat().st_mtime, tz=dt.timezone.utc).isoformat()
        doc = Document(
            doc_id=doc_id,
            source_uri=f"{self.name}://{doc_id}",
            text=body,
            title=str(meta.get("title") or path.stem.replace("-", " ").title()),
            data_class=str(meta.get("data_class") or self.default_class),
            acl_groups=tuple(str(g) for g in (meta.get("acl") or ())),
            source=self.name,
            updated_at=mtime,
            metadata={k: v for k, v in meta.items() if k not in {"title", "acl", "data_class"}},
        )
        self._cache[doc_id] = doc
        return doc

    def acl(self, doc_id: str) -> tuple[tuple[str, ...], str]:
        doc = self._cache.get(doc_id) or self.fetch(doc_id)
        return doc.acl_groups, doc.data_class

    def delta(self, since: dt.datetime) -> list[str]:
        changed = []
        for doc_id in self.list():
            path = self._path_for(doc_id)
            mtime = dt.datetime.fromtimestamp(path.stat().st_mtime, tz=dt.timezone.utc)
            if mtime >= since:
                changed.append(doc_id)
        return changed
