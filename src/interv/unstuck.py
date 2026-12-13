"""Human takeover through Unstuck (https://github.com/velmlabs/unstuck).

Unstuck is the same idea as the noVNC path, done properly: it hands the live tab
to a person behind an end-to-end-encrypted, single-use link, locks the page to
the site it was on, and returns a status. Adopt it instead of maintaining our own
screen transport.

We drive the CLI that ships inside the `unstuck` wheel, over CDP, so the sync
Playwright code stays sync:

    unstuck rescue --cdp <url> --url <page>   -> {"id", "url"}, exit 10
    unstuck wait <id>                          -> exit 0 resolved, 11 still waiting

Links open on the machine itself unless `UNSTUCK_API_KEY` (Unstuck Cloud, free
key) or `UNSTUCK_RELAY` + `UNSTUCK_AGENT_KEY` (self-hosted relay) is set. We
notify the link ourselves through Hermes either way, so the phone never depends
on Unstuck's own alerts.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

CLEAR, HUMAN_NEEDED, WAITING, CHECK_FOUND, FAILED = 0, 10, 11, 20, 30
MAX_WAIT = 110  # seconds per `wait` call; Unstuck caps this at 120


def engine() -> str | None:
    """Path to the bundled engine binary, or None when unstuck isn't installed."""
    override = os.environ.get("UNSTUCK_ENGINE")
    if override:
        return override if Path(override).is_file() else None
    try:
        import unstuck  # noqa: PLC0415 - optional dependency
    except ImportError:
        return None
    candidate = Path(unstuck.__file__).parent / "_bin" / "unstuck-engine"
    return str(candidate) if candidate.is_file() else None


def available() -> bool:
    return engine() is not None


def _relay_args() -> list[str]:
    relay, key = os.environ.get("UNSTUCK_RELAY"), os.environ.get("UNSTUCK_AGENT_KEY")
    return ["--relay", relay, "--agent-key", key] if relay and key else []


def _run(args: list[str], timeout: float) -> tuple[int, dict]:
    exe = engine()
    if exe is None:
        return FAILED, {"error": "unstuck engine not installed"}
    try:
        done = subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout,
                              env={**os.environ, "NO_COLOR": "1"})
    except (OSError, subprocess.SubprocessError) as e:
        return FAILED, {"error": f"{type(e).__name__}: {e}"}
    line = next((ln for ln in reversed(done.stdout.splitlines()) if ln.strip().startswith("{")), "")
    try:
        return done.returncode, json.loads(line) if line else {}
    except json.JSONDecodeError:
        return done.returncode, {"raw": line}


def check(cdp: str, url: str) -> int:
    return _run(["check", "--cdp", cdp, "--url", url], 30)[0]


def rescue(cdp: str, url: str, reason: str, timeout: int = 600) -> tuple[int, dict]:
    return _run(["rescue", "--cdp", cdp, "--url", url, "--reason", reason,
                 "--timeout", str(timeout), *_relay_args()], 60)


def wait(request_id: str, max_wait: int = MAX_WAIT) -> tuple[int, dict]:
    return _run(["wait", request_id, "--max-wait", str(max_wait)], max_wait + 30)


def cancel(request_id: str) -> None:
    _run(["cancel", request_id], 20)


def takeover(cdp: str, url: str, reason: str, on_link, deadline_s: int = 900) -> dict:
    """Hand the tab over and block until resolved/cancelled/timed out.

    `on_link(url)` is called once, as soon as the link exists. Returns
    {"status": "resolved"|"cancelled"|"timed_out"|"failed", ...}.
    """
    code, data = rescue(cdp, url, reason, timeout=deadline_s)
    if code not in (HUMAN_NEEDED, WAITING) or not data.get("id"):
        return {"status": "failed", "detail": data.get("error") or data.get("status") or f"exit {code}"}
    request_id = data["id"]
    if data.get("link") and on_link:
        on_link(data["link"])
    while True:
        code, data = wait(request_id)
        status = data.get("status")
        if code == CLEAR or status == "resolved":
            return {"status": "resolved", "id": request_id}
        if code == WAITING or status == "waiting":
            continue
        return {"status": status or "failed", "id": request_id, "detail": data.get("detail")}
