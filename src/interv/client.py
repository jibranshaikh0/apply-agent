"""Worker-side client for the intervention service (stdlib only).

The worker never blocks a thread on a notification: it polls one record and
decides from the page itself. Every call is short-timeout and failure-tolerant,
because the whole run must still finish when the service is down.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request


class Service:
    def __init__(self, base_url: str, token: str | None = None, timeout: float = 15.0):
        self.base = base_url.rstrip("/")
        self.token = token or os.environ.get("INTERV_TOKEN", "")
        self.timeout = timeout

    # -- plumbing -----------------------------------------------------------
    def _call(self, method: str, path: str, body: dict | None = None, quiet: bool = False):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read() or b"{}")
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
            if not quiet:
                print(f"[interv] {method} {path} failed: {e}", flush=True)
            return None

    # -- worker API ---------------------------------------------------------
    def register_app(self, url: str, company: str | None, job_title: str | None,
                     portal: str | None, out_dir: str | None) -> dict | None:
        return self._call("POST", "/api/apps", {"url": url, "company": company,
                                                "job_title": job_title, "portal": portal,
                                                "out_dir": out_dir})

    def set_status(self, app_id: str, status: str, note: str | None = None):
        return self._call("PATCH", f"/api/apps/{app_id}?status={status}"
                          + (f"&note={urllib.parse.quote(note)}" if note else ""), quiet=True)

    def open_session(self, app_id: str, port: int, password: str, display: str) -> dict | None:
        return self._call("POST", "/api/sessions", {"app_id": app_id, "vnc_port": port,
                                                    "vnc_password": password, "display": display})

    def close_session(self, session_id: str):
        return self._call("DELETE", f"/api/sessions/{session_id}", quiet=True)

    def ask(self, app_id: str, session_id: str, reason: str,
            external_url: str | None = None) -> dict | None:
        return self._call("POST", "/api/interventions",
                          {"app_id": app_id, "session_id": session_id, "reason": reason,
                           "external_url": external_url})

    def poll(self, item_id: str) -> dict | None:
        return self._call("GET", f"/api/interventions/{item_id}", quiet=True)

    def resolve(self, item_id: str, resolution: str = "auto") -> dict | None:
        return self._call("POST", f"/api/interventions/{item_id}/resolve?resolution={resolution}", quiet=True)


import urllib.parse  # noqa: E402  (used in set_status, kept last to keep the header tight)
