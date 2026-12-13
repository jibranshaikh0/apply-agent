"""SQLite persistence for the intervention queue (WAL, one writer lock).

No extra state layer: the queue and the application dashboard share one file so
a blocked worker can never take an unrelated worker down with it. Every mutation
is a short transaction under a single lock - the workload is tens of rows, not
thousands, so a pool would be noise.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
import uuid
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS apps (
    id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    company TEXT,
    job_title TEXT,
    portal TEXT,
    out_dir TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    note TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    app_id TEXT NOT NULL,
    vnc_port INTEGER NOT NULL,
    vnc_password TEXT NOT NULL,
    display TEXT,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'live'
);
CREATE TABLE IF NOT EXISTS interventions (
    id TEXT PRIMARY KEY,
    app_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    external_url TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    notified_at REAL,
    resolved_at REAL,
    resolution TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    claim_owner TEXT
);
CREATE INDEX IF NOT EXISTS interventions_status ON interventions(status);
CREATE INDEX IF NOT EXISTS interventions_app ON interventions(app_id);
"""

# Ordinary states a worker or the dashboard can set on an application.
APP_STATES = {"running", "awaiting", "review", "completed", "failed", "skipped"}
TERMINAL_INTERVENTION = {"resolved", "expired", "cancelled"}


def now() -> float:
    return time.time()


class Store:
    def __init__(self, path: str, session_ttl: float, intervention_ttl: float):
        self.path = path
        self.session_ttl = session_ttl
        self.intervention_ttl = intervention_ttl
        self.lock = threading.RLock()
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.executescript(SCHEMA)
            # additive migration for databases created before external links
            cols = {r[1] for r in self.db.execute("PRAGMA table_info(interventions)")}
            if "external_url" not in cols:
                self.db.execute("ALTER TABLE interventions ADD COLUMN external_url TEXT")
            self.db.commit()

    # -- applications -------------------------------------------------------
    def create_app(self, url: str, company: str | None, job_title: str | None,
                   portal: str | None, out_dir: str | None) -> dict:
        app_id = uuid.uuid4().hex[:12]
        with self.lock:
            self.db.execute(
                "INSERT INTO apps (id, url, company, job_title, portal, out_dir, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (app_id, url, company, job_title, portal, out_dir, now(), now()))
            self.db.commit()
        return self.get_app(app_id)

    def get_app(self, app_id: str) -> dict | None:
        return self._one("SELECT * FROM apps WHERE id = ?", (app_id,))

    def set_app_status(self, app_id: str, status: str, note: str | None = None) -> dict | None:
        if status not in APP_STATES:
            raise ValueError(f"unknown application state {status!r}")
        with self.lock:
            self.db.execute("UPDATE apps SET status = ?, note = COALESCE(?, note), updated_at = ? WHERE id = ?",
                            (status, note, now(), app_id))
            self.db.commit()
        return self.get_app(app_id)

    def duplicate_of(self, url: str) -> dict | None:
        """An existing non-failed application for the same URL (duplicate guard)."""
        return self._one("SELECT * FROM apps WHERE url = ? AND status NOT IN ('failed','skipped')"
                         " ORDER BY created_at LIMIT 1", (url,))

    # -- sessions -----------------------------------------------------------
    def create_session(self, app_id: str, vnc_port: int, vnc_password: str,
                       display: str | None) -> dict:
        session_id = uuid.uuid4().hex[:12]
        with self.lock:
            self.db.execute(
                "INSERT INTO sessions (id, app_id, vnc_port, vnc_password, display, created_at, expires_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (session_id, app_id, vnc_port, vnc_password, display, now(), now() + self.session_ttl))
            self.db.commit()
        return self.get_session(session_id)

    def get_session(self, session_id: str) -> dict | None:
        return self._one("SELECT * FROM sessions WHERE id = ?", (session_id,))

    def close_session(self, session_id: str) -> None:
        with self.lock:
            self.db.execute("UPDATE sessions SET status = 'closed', expires_at = ? WHERE id = ?",
                            (now(), session_id))
            self.db.commit()

    def live_sessions(self) -> list[dict]:
        return self._all("SELECT * FROM sessions WHERE status = 'live' AND expires_at > ?"
                         " ORDER BY created_at DESC", (now(),))

    # -- interventions ------------------------------------------------------
    def create_intervention(self, app_id: str, session_id: str, reason: str,
                            external_url: str | None = None) -> dict:
        existing = self._one("SELECT * FROM interventions WHERE app_id = ? AND status IN ('pending','claimed')",
                             (app_id,))
        if existing:  # one open request per application, never two notifications
            return dict(existing)
        item_id = uuid.uuid4().hex[:12]
        with self.lock:
            self.db.execute(
                "INSERT INTO interventions (id, app_id, session_id, reason, external_url, created_at, expires_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (item_id, app_id, session_id, reason, external_url, now(), now() + self.intervention_ttl))
            self.db.commit()
        return self.get_intervention(item_id)

    def get_intervention(self, item_id: str) -> dict | None:
        return self._one("SELECT * FROM interventions WHERE id = ?", (item_id,))

    def open_intervention_for(self, app_id: str) -> dict | None:
        return self._one("SELECT * FROM interventions WHERE app_id = ? AND status IN ('pending','claimed')",
                         (app_id,))

    def set_intervention(self, item_id: str, **fields) -> dict | None:
        allowed = {"status", "notified_at", "resolved_at", "resolution", "retry_count", "claim_owner"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown intervention fields {unknown}")
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self.lock:
            self.db.execute(f"UPDATE interventions SET {sets} WHERE id = ?", (*fields.values(), item_id))
            self.db.commit()
        return self.get_intervention(item_id)

    def claim(self, item_id: str, owner: str) -> dict | None:
        """Human takes the wheel. Only the holder may act on the browser."""
        with self.lock:
            self.db.execute(
                "UPDATE interventions SET status = 'claimed', claim_owner = ? WHERE id = ?"
                " AND status IN ('pending','claimed')", (owner, item_id))
            self.db.commit()
        return self.get_intervention(item_id)

    def release(self, item_id: str) -> dict | None:
        with self.lock:
            self.db.execute("UPDATE interventions SET status = 'pending', claim_owner = NULL"
                            " WHERE id = ? AND status = 'claimed'", (item_id,))
            self.db.commit()
        return self.get_intervention(item_id)

    def resolve(self, item_id: str, resolution: str = "verified") -> dict | None:
        with self.lock:
            self.db.execute(
                "UPDATE interventions SET status = 'resolved', resolution = ?, resolved_at = ?,"
                " claim_owner = NULL WHERE id = ? AND status IN ('pending','claimed')",
                (resolution, now(), item_id))
            self.db.commit()
        return self.get_intervention(item_id)

    def expire_stale(self) -> list[dict]:
        """Interventions past their deadline, and sessions nobody can reach any more."""
        expired = self._all("SELECT * FROM interventions WHERE status IN ('pending','claimed')"
                            " AND expires_at <= ?", (now(),))
        for item in expired:
            self.resolve(item["id"], "expired")
        with self.lock:
            self.db.execute("UPDATE sessions SET status = 'expired'"
                            " WHERE status = 'live' AND expires_at <= ?", (now(),))
            self.db.commit()
        return expired

    # -- dashboard ----------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        apps = self._all("SELECT * FROM apps ORDER BY created_at DESC LIMIT 200")
        open_items = {i["app_id"]: i for i in
                      self._all("SELECT * FROM interventions WHERE status IN ('pending','claimed')")}
        latest = {}
        for item in self._all("SELECT * FROM interventions ORDER BY created_at DESC LIMIT 500"):
            latest.setdefault(item["app_id"], item)
        sessions = {s["app_id"]: s for s in self.live_sessions()}
        return {"apps": [dict(a, intervention=open_items.get(a["id"]),
                              last_intervention=latest.get(a["id"]),
                              session=sessions.get(a["id"])) for a in apps]}

    # -- helpers ------------------------------------------------------------
    def _one(self, sql: str, args: tuple) -> dict | None:
        with self.lock:
            row = self.db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def _all(self, sql: str, args: tuple = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]
