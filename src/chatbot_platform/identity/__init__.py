"""Identity layer: turns a credential into a Principal.

The rest of the platform never sees a token — only a Principal. That boundary is
what lets the same code run behind SSO, an API key or a service mesh identity
without touching orchestration.
"""

from __future__ import annotations

from ..models import Principal
from .auth import Authenticator, DevAuthenticator, StaticTokenAuthenticator

__all__ = ["Authenticator", "DevAuthenticator", "StaticTokenAuthenticator", "Principal"]
