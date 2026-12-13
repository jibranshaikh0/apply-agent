"""Bearer/HMAC auth for the worker API and the human-facing links.

Two credentials, both free:

* `INTERV_TOKEN` - shared secret the worker presents as `Authorization: Bearer`.
  It never travels in a URL.
* signed, expiring link tokens for humans (`auth.sign("dashboard")`,
  `auth.sign(session_id)`), verified in the query string or a cookie and then
  swapped for the cookie so a phone does not need the token after the first tap.

Signed with HMAC-SHA256 over `scope|expiry`, so a link leaks nothing and dies on
its own. Nothing here is a substitute for the tailnet boundary (see
docs/INTERVENTION.md); it is defence in depth.
"""
from __future__ import annotations

import hashlib
import hmac
import time

from fastapi import HTTPException, Request

DASHBOARD = "dashboard"
COOKIE = "interv"


class Auth:
    def __init__(self, secret: str, link_ttl: float = 12 * 3600):
        self.secret = secret.encode()
        self.link_ttl = link_ttl

    def _mac(self, scope: str, exp: int) -> str:
        return hmac.new(self.secret, f"{scope}|{exp}".encode(), hashlib.sha256).hexdigest()[:32]

    def sign(self, scope: str, ttl: float | None = None) -> str:
        exp = int(time.time() + (ttl if ttl is not None else self.link_ttl))
        return f"{exp}.{self._mac(scope, exp)}"

    def verify(self, token: str, scope: str) -> bool:
        try:
            exp_s, mac = token.split(".", 1)
            exp = int(exp_s)
        except (ValueError, AttributeError):
            return False
        return exp >= time.time() and hmac.compare_digest(mac, self._mac(scope, exp))

    # -- FastAPI dependencies ---------------------------------------------
    def require_bearer(self, request: Request) -> None:
        header = request.headers.get("authorization", "")
        token = header[7:] if header.lower().startswith("bearer ") else ""
        if not hmac.compare_digest(token, self.secret.decode()):
            raise HTTPException(401, "worker token required")

    def from_query(self, request: Request, scope: str) -> bool:
        token = request.query_params.get("k") or request.query_params.get("t") or ""
        return bool(token) and self.verify(token, scope)

    def view(self, request: Request, scope: str) -> bool:
        """Authorized by a link token or by the cookie issued from one."""
        return self.from_query(request, scope) or self.verify(request.cookies.get(COOKIE, ""), scope)

    def link_query(self, scope: str) -> str:
        return f"k={self.sign(scope)}"
