"""Intervention service: queue, pushes, mobile viewer, dashboard.

One process, SQLite, no broker. The worker (src/run.py) registers each browser
session and asks for help when a challenge will not clear; this service holds
the browser alive, pushes a phone notification, and serves the live session over
noVNC. The worker polls one record and resumes the moment the page itself says
the check is gone - no confirmation button, and no browser action while a human
holds the claim.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from . import auth as auth_mod
from . import hermes
from .db import Store
from .ntfy import Notifier

STATIC = Path(__file__).with_name("static")
DASH_TTL = float(os.environ.get("INTERV_LINK_TTL", "43200"))
REMIND_AFTER = float(os.environ.get("INTERV_REMIND_SECONDS", "600"))



class AppIn(BaseModel):
    url: str
    company: str | None = None
    job_title: str | None = None
    portal: str | None = None
    out_dir: str | None = None


class SessionIn(BaseModel):
    app_id: str
    vnc_port: int = Field(ge=1, le=65535)
    vnc_password: str
    display: str | None = None


class InterventionIn(BaseModel):
    app_id: str
    session_id: str
    reason: str = "human verification"
    # set when an external engine (Unstuck) owns the screen; the dashboard and
    # the push then deep-link to it instead of our own noVNC viewer
    external_url: str | None = None


def public_base(request: Request) -> str:
    """Where the phone should reach this service (tailnet host, no public DNS)."""
    configured = os.environ.get("INTERV_PUBLIC_URL")
    return configured.rstrip("/") if configured else str(request.base_url).rstrip("/")


def create_app(store: Store | None = None, notifier: Notifier | None = None) -> FastAPI:
    secret = os.environ.get("INTERV_TOKEN") or "dev-token"
    auth = auth_mod.Auth(secret, DASH_TTL)
    store = store or Store(os.environ.get("INTERV_DB", "data/interv.db"),
                           float(os.environ.get("INTERV_SESSION_TTL", "1800")),
                           float(os.environ.get("INTERV_INTERVENTION_TTL", "1800")))
    # Hermes first (the channel you already read), ntfy as the fallback, and
    # silence if neither is configured - the dashboard is always the truth.
    if notifier is None:
        notifier = hermes.build() or Notifier(os.environ.get("NTFY_URL"), os.environ.get("NTFY_TOPIC"))

    app = FastAPI(title="apply-agent intervention", docs_url="/api/docs", openapi_url="/api/openapi.json")
    app.state.store, app.state.auth, app.state.notifier = store, auth, notifier
    worker = Depends(auth.require_bearer)

    # -- worker API ---------------------------------------------------------
    @app.post("/api/apps", dependencies=[worker])
    def create_app_record(body: AppIn):
        dup = store.duplicate_of(body.url)
        if dup:
            return {"app": dup, "duplicate": True}
        return {"app": store.create_app(body.url, body.company, body.job_title,
                                        body.portal, body.out_dir), "duplicate": False}

    @app.patch("/api/apps/{app_id}", dependencies=[worker])
    def set_status(app_id: str, status: str, note: str | None = None):
        app = store.set_app_status(app_id, status, note)
        if not app:
            raise HTTPException(404, "no such application")
        return app

    @app.post("/api/sessions", dependencies=[worker])
    def register_session(body: SessionIn):
        return store.create_session(body.app_id, body.vnc_port, body.vnc_password, body.display)

    @app.delete("/api/sessions/{session_id}", dependencies=[worker])
    def close_session(session_id: str):
        store.close_session(session_id)
        return {"closed": session_id}

    def push(item: dict, base: str) -> None:
        """Delivered off-request: an ssh push takes seconds, the worker should not wait."""
        app_row = store.get_app(item["app_id"]) or {}
        notifier.intervention(
            app_row.get("company", ""), app_row.get("job_title", ""), app_row.get("portal", ""),
            item["reason"], time.time() - item["created_at"],
            item.get("external_url") or f"{base}/s/{item['session_id']}")
        store.set_intervention(item["id"], notified_at=time.time())  # attempt time, sent or not

    @app.post("/api/interventions", dependencies=[worker])
    def create_intervention(body: InterventionIn, request: Request, tasks: BackgroundTasks):
        item = store.create_intervention(body.app_id, body.session_id, body.reason, body.external_url)
        store.set_app_status(body.app_id, "awaiting")
        if not item.get("notified_at"):
            tasks.add_task(push, item, public_base(request))
        return item

    @app.get("/api/interventions/{item_id}", dependencies=[worker])
    def get_intervention(item_id: str, request: Request):
        item = store.get_intervention(item_id)
        if not item:
            raise HTTPException(404, "no such intervention")
        if item["status"] == "pending" and notifier.enabled:
            if time.time() - (item["notified_at"] or 0) > REMIND_AFTER:
                app_row = store.get_app(item["app_id"]) or {}
                notifier.intervention(app_row.get("company", ""), app_row.get("job_title", ""),
                                      app_row.get("portal", ""), item["reason"],
                                      time.time() - item["created_at"],
                item.get("external_url") or session_link(request, item))
                store.set_intervention(item_id, notified_at=time.time())
        return item

    # -- human API ----------------------------------------------------------
    def guard_human(request: Request) -> None:
        if not auth.view(request, auth_mod.DASHBOARD):
            raise HTTPException(401, "open the dashboard link (k=...) first")

    def guard_any(request: Request) -> None:
        """Both sides may close a request: the worker on evidence, the human by hand."""
        header = request.headers.get("authorization", "")
        if header.lower().startswith("bearer ") and \
                header[7:] == auth.secret.decode():
            return
        guard_human(request)

    @app.post("/api/interventions/{item_id}/claim")
    def claim(item_id: str, request: Request, owner: str = "phone", _=Depends(guard_human)):
        return store.claim(item_id, owner) or {}

    @app.post("/api/interventions/{item_id}/release")
    def release(item_id: str, _=Depends(guard_human)):
        return store.release(item_id) or {}

    @app.post("/api/interventions/{item_id}/resolve")
    def resolve(item_id: str, resolution: str = "manual", _=Depends(guard_any)):
        return store.resolve(item_id, resolution) or {}

    @app.get("/api/state")
    def state(_=Depends(guard_human)):
        store.expire_stale()
        return store.snapshot()

    @app.post("/api/apps/{app_id}/skip")
    def skip(app_id: str, _=Depends(guard_human)):
        return store.set_app_status(app_id, "skipped", "skipped from dashboard") or {}

    @app.post("/api/apps/{app_id}/cancel")
    def cancel(app_id: str, _=Depends(guard_human)):
        return store.set_app_status(app_id, "failed", "cancelled from dashboard") or {}

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "notify": notifier.enabled,
                "via": type(notifier).__name__, "now": time.time()}

    # -- pages --------------------------------------------------------------
    def hand_back_cookie(request: Request, response: Response) -> Response:
        """A tapped link is a one-time credential; swap it for a cookie."""
        if auth.from_query(request, auth_mod.DASHBOARD):
            response.set_cookie(auth_mod.COOKIE, auth.sign(auth_mod.DASHBOARD), httponly=True,
                                samesite="lax", max_age=int(DASH_TTL))
        return response

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        if not auth.view(request, auth_mod.DASHBOARD):
            return HTMLResponse(LOCKED_HTML.replace("{why}", "This dashboard link expired or is missing."),
                                status_code=401)
        store.expire_stale()
        return hand_back_cookie(request, HTMLResponse((STATIC / "index.html").read_text()))

    @app.get("/s/{session_id}", response_class=HTMLResponse)
    def viewer(session_id: str, request: Request):
        session = store.get_session(session_id)
        if not session:
            raise HTTPException(404, "no such session")
        if session["expires_at"] <= time.time() or session["status"] != "live":
            return HTMLResponse(LOCKED_HTML.replace("{why}", "This browser session expired. Retry it from the dashboard."),
                                status_code=410)
        if not auth.view(request, auth_mod.DASHBOARD):
            return HTMLResponse(LOCKED_HTML.replace("{why}", "Open the dashboard link first."), status_code=401)
        item = store.open_intervention_for(session["app_id"])
        return hand_back_cookie(request, HTMLResponse(render_viewer(request, session, item)))

    @app.exception_handler(404)
    def not_found(_request: Request, exc: HTTPException):
        return JSONResponse({"error": exc.detail}, status_code=404)

    return app


def session_link(request: Request, item: dict) -> str:
    """Deep link for the push. Signed with the dashboard scope and short-lived:
    the path picks the session, the signature and expiry are the access control."""
    token = request.app.state.auth.sign(auth_mod.DASHBOARD)
    return f"{public_base(request)}/s/{item['session_id']}?t={token}"


def render_viewer(request: Request, session: dict, item: dict | None) -> str:
    """Full-bleed noVNC frame pointing straight at the worker's websockify port."""
    host = request.headers.get("x-forwarded-host") or request.url.hostname
    ws_port = session["vnc_port"]
    # websockify serves plain HTTP on its own port and Caddy only terminates TLS
    # on 443, so the frame must be http even behind an https dashboard.
    url = (f"http://{host}:{ws_port}/vnc.html?autoconnect=1&resize=scale&reconnect=1"
           f"&reconnect_delay=2000&password={session['vnc_password']}&view_only=0")
    return VIEWER_HTML.replace("{url}", url).replace("{app_id}", session["app_id"]) \
        .replace("{item_id}", (item or {}).get("id", ""))


VIEWER_HTML = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover,user-scalable=no">
<meta name="theme-color" content="#111">
<title>Live session</title>
<style>
  html,body{margin:0;height:100%;background:#111;overflow:hidden}
  iframe{border:0;width:100%;height:100%;display:block}
  #bar{position:fixed;bottom:0;left:0;right:0;display:flex;gap:8px;padding:8px;
       background:rgba(17,17,17,.92);font:14px system-ui;z-index:9}
  #bar a,#bar button{flex:1;padding:10px;border:1px solid #444;border-radius:8px;background:#1c1c1c;
       color:#eee;text-align:center;text-decoration:none;font:inherit}
  #bar button.done{background:#17401f;border-color:#2c6b39}
</style></head><body>
<iframe id="vnc" src="{url}" allow="clipboard-read;clipboard-write"></iframe>
<div id="bar">
  <button class="done" onclick="done()">Solved</button>
  <a href="/">Dashboard</a>
  <button onclick="document.getElementById('vnc').contentWindow.location.reload()">Reconnect</button>
</div>
<script>
  fetch('/api/interventions/{item_id}/claim', {{method: 'POST'}}).catch(() => {{}});
  async function done() {{
    await fetch('/api/interventions/{item_id}/resolve', {{method: 'POST'}});
    location.href = '/';
  }}
  window.addEventListener('pagehide', () =>
    navigator.sendBeacon('/api/interventions/{item_id}/release'));
</script></body></html>"""

LOCKED_HTML = """<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">
<body style="font:16px system-ui;background:#111;color:#eee;padding:2rem">
<h1 style="font-size:1.2rem">Locked</h1><p>{why}</p></body>"""
