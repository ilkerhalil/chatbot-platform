"""Runtime assembly.

One place wires the layers together; every entry point (HTTP, CLI, eval) uses the
same `Platform.load()`. If wiring lived in two places, the eval would test a
different system from the one users hit — which is the classic way an eval gate
becomes decorative.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .actions.approval import ApprovalStore
from .actions.builtin import default_registry as default_tool_registry
from .actions.registry import ToolRegistry
from .control.models import assert_scope_coverage, load_model_registry
from .control.observability import Tracer
from .control.registry import AssistantRegistry
from .errors import ConfigError
from .gateway.client import EndpointPool, LLMClient
from .gateway.providers.fake import FakeClient
from .gateway.quota import QuotaStore
from .gateway.router import ModelRegistry, Router
from .identity.auth import Authenticator, DevAuthenticator, StaticTokenAuthenticator
from .knowledge.embeddings import Embedder, HashingEmbedder
from .knowledge.ingest import Ingestor, Retriever
from .knowledge.store import ChunkStore
from .orchestration.engine import ChatEngine

_REQUIRED_KEYS = {"models", "assistants_dir"}


@dataclass
class Platform:
    config: dict[str, Any]
    root: Path
    assistants: AssistantRegistry
    models: ModelRegistry
    router: Router
    endpoints: EndpointPool
    authenticator: Authenticator
    store: ChunkStore
    embedder: Embedder
    retriever: Retriever
    tools: ToolRegistry
    approvals: ApprovalStore
    quota: QuotaStore
    tracer: Tracer
    engine: ChatEngine
    db_path: str

    # -- construction ----------------------------------------------------
    @classmethod
    def load(
        cls,
        config_path: str | Path = "platform.yaml",
        *,
        db_path: str | Path | None = None,
        clients: dict[str, LLMClient] | None = None,
        offline: bool = False,
    ) -> Platform:
        path = Path(config_path).expanduser().resolve()
        if not path.is_file():
            raise ConfigError(f"config not found: {path}")
        config = _read_yaml(path)
        missing = _REQUIRED_KEYS - set(config)
        if missing:
            raise ConfigError(f"{path}: missing keys {sorted(missing)}")

        root = path.parent
        resolved_db = str(db_path or config.get("db_path") or root / "var" / "chatbot.db")
        if resolved_db == ":memory:":
            # separate sqlite connections must share one file, not one process memory
            resolved_db = tempfile.mkstemp(prefix="chatbot-test-", suffix=".db")[1]
        Path(resolved_db).parent.mkdir(parents=True, exist_ok=True)

        assistants = AssistantRegistry.from_dir(_resolve(root, config["assistants_dir"]))
        providers = dict(config.get("providers") or {})
        models = load_model_registry(config["models"], providers)
        assert_scope_coverage(models, list(config.get("require_scopes") or []))

        routing = config.get("routing") or {}
        router = Router(
            models,
            fallback=list(routing.get("fallback") or []),
            tenant_overrides=dict(routing.get("tenant_overrides") or {}),
        )

        endpoints = EndpointPool(providers)
        if offline:
            fake = FakeClient()
            for key in {spec.provider for spec in models.specs.values()}:
                endpoints.register(key, fake)
        for key, client in (clients or {}).items():
            endpoints.register(key, client)

        store = ChunkStore(resolved_db)
        embedder: Embedder = HashingEmbedder()
        retriever = Retriever(store, embedder)

        tools = default_tool_registry(resolved_db)
        approvals = ApprovalStore(resolved_db)
        quota_cfg = config.get("quota") or {}
        quota = QuotaStore(
            resolved_db,
            daily_token_budget=int(quota_cfg.get("daily_token_budget", 200_000)),
            request_token_limit=int(quota_cfg.get("request_token_limit", 8_000)),
        )
        tracer = Tracer(
            resolved_db,
            store_questions=bool(config.get("store_questions", True)),
            store_answers=bool(config.get("store_answers", True)),
        )

        engine = ChatEngine(
            assistants=assistants,
            router=router,
            endpoints=endpoints,
            retriever=retriever,
            tools=tools,
            approvals=approvals,
            quota=quota,
            tracer=tracer,
        )

        tokens = config.get("tokens") or {}
        authenticator: Authenticator = (
            StaticTokenAuthenticator(tokens) if tokens else DevAuthenticator()
        )

        return cls(
            config=config,
            root=root,
            assistants=assistants,
            models=models,
            router=router,
            endpoints=endpoints,
            authenticator=authenticator,
            store=store,
            embedder=embedder,
            retriever=retriever,
            tools=tools,
            approvals=approvals,
            quota=quota,
            tracer=tracer,
            engine=engine,
            db_path=resolved_db,
        )

    # -- operations ------------------------------------------------------
    def ingest(self, root: str | Path | None = None):
        from .knowledge.connectors.filesystem import FilesystemConnector

        cfg = self.config.get("knowledge") or {}
        docs_root = _resolve(self.root, root or cfg.get("root") or "knowledge")
        connector = FilesystemConnector(docs_root, name=(cfg.get("source_name") or "filesystem"))
        ingestor = Ingestor(
            self.store,
            self.embedder,
            max_chars=int(cfg.get("max_chars", 900)),
            overlap=int(cfg.get("overlap", 120)),
        )
        return ingestor.ingest(connector)

    def stats(self) -> dict[str, Any]:
        return {
            "assistants": [a.id for a in self.assistants.list()],
            "models": self.models.names(),
            "knowledge": self.store.count(),
            "traces": self.tracer.stats(),
        }

    def close(self) -> None:
        for closer in (self.store, self.tracer, self.quota):
            try:
                closer.close()
            except Exception:  # noqa: BLE001 - shutdown must not raise
                pass


def _resolve(root: Path, value: str | Path) -> Path:
    candidate = Path(value).expanduser()
    return candidate if candidate.is_absolute() else (root / candidate)


def _read_yaml(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if path.suffix in {".json"}:
        import json

        return json.loads(text)
    try:
        import yaml
    except ModuleNotFoundError as exc:  # pragma: no cover
        raise ConfigError("pyyaml is required to read platform.yaml") from exc
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: config must be a mapping")
    return data


def env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}
