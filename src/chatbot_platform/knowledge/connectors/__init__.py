"""Connectors: the only layer that knows where knowledge lives."""

from __future__ import annotations

from .base import Connector
from .filesystem import FilesystemConnector

__all__ = ["Connector", "FilesystemConnector"]
