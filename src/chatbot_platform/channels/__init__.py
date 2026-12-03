"""Channel adapters. HTTP is implemented; Telegram/Teams follow the same contract."""

from __future__ import annotations

from .base import Channel, CliChannel, Inbound, Outbound

__all__ = ["Channel", "CliChannel", "Inbound", "Outbound"]
