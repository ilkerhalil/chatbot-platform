"""HTTP API (optional extra: `pip install chatbot-platform[api]`)."""

from __future__ import annotations

from .app import app_from_config, create_app

__all__ = ["app_from_config", "create_app"]
