"""Credential -> Principal resolution.

`StaticTokenAuthenticator` is for development and for service-to-service keys.
Production replaces it with an OIDC/JWT validator that maps claims to the same
Principal — nothing downstream changes.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from typing import Protocol

from ..errors import AuthError
from ..models import Principal


class Authenticator(Protocol):
    def authenticate(self, credential: str | None) -> Principal: ...


def _split(credential: str) -> str:
    parts = credential.strip().split()
    if len(parts) == 2 and parts[0].lower() in {"bearer", "apikey", "token"}:
        return parts[1]
    if len(parts) == 1:
        return parts[0]
    raise AuthError("malformed Authorization header")


@dataclass
class _Entry:
    digest: bytes
    principal: Principal


class StaticTokenAuthenticator:
    """Constant-time comparison over SHA-256 digests of configured tokens."""

    def __init__(self, tokens: dict[str, dict]) -> None:
        self._entries: list[_Entry] = []
        for token, claims in tokens.items():
            if not token:
                raise AuthError("empty token in configuration")
            self._entries.append(
                _Entry(
                    digest=hashlib.sha256(token.encode("utf-8")).digest(),
                    principal=Principal(
                        user_id=str(claims.get("user_id") or "anonymous"),
                        tenant=str(claims.get("tenant") or "default"),
                        roles=tuple(claims.get("roles") or ()),
                        groups=tuple(claims.get("groups") or ()),
                        clearance=str(claims.get("clearance") or "internal"),
                    ),
                )
            )
        if not self._entries:
            raise AuthError("no tokens configured")

    def authenticate(self, credential: str | None) -> Principal:
        if not credential:
            raise AuthError("missing credential")
        digest = hashlib.sha256(_split(credential).encode("utf-8")).digest()
        for entry in self._entries:
            if hmac.compare_digest(entry.digest, digest):
                return entry.principal
        raise AuthError("invalid credential")


class DevAuthenticator:
    """Fixed principal for local runs, tests and the CLI. Never mount in prod."""

    def __init__(self, principal: Principal | None = None) -> None:
        self.principal = principal or Principal(
            user_id="dev", tenant="default", roles=("admin", "user"),
            groups=("hr", "managers"), clearance="restricted",
        )

    def authenticate(self, credential: str | None = None) -> Principal:
        return self.principal
