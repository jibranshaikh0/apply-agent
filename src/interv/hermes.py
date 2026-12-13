"""Deliver interventions through Hermes, on the channel you already read.

`hermes send` is a first-class CLI: it needs no LLM, no loop, no token, and it
already knows your Photon (or Telegram/Signal/Matrix) credentials. Run it
locally, or over SSH when Hermes lives on a VPS - which is the point, since the
worker may sit on a different machine than the one you chat with.

    HERMES_SSH=me@vps            # remote: `ssh me@vps hermes send ...`
    HERMES_TARGET=photon         # or telegram / signal / matrix / ...
    HERMES_BIN=/path/to/hermes   # when it is not on PATH over ssh
    HERMES_CMD=...               # full override, receives the body on stdin

Anything else (missing binary, ssh failure) returns False so the caller can fall
back to ntfy or the dashboard; a notification is never allowed to break a run.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys

from .ntfy import Notifier

TIMEOUT = 20


def command() -> list[str] | None:
    """The argv prefix, or None when Hermes is not configured."""
    override = os.environ.get("HERMES_CMD")
    if override:
        return shlex.split(override)
    target = os.environ.get("HERMES_TARGET")
    if not target:
        return None
    # remote homes often keep the CLI off a non-login PATH, so the binary is configurable
    base = [os.environ.get("HERMES_BIN", "hermes"), "send", "-t", target]
    host = os.environ.get("HERMES_SSH")
    if host:
        args = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                "-o", "StrictHostKeyChecking=accept-new",
                "-o", "UserKnownHostsFile=/tmp/ssh/known_hosts"]
        key = os.environ.get("HERMES_SSH_KEY")
        if key:
            args += ["-i", key]
        return args + [host] + base
    return base


class HermesNotifier(Notifier):
    """Same interface as the ntfy notifier; delivery is a CLI invocation."""

    def __init__(self, argv: list[str]):
        super().__init__()
        self.argv = argv
        self._warned = False

    @property
    def enabled(self) -> bool:
        return bool(self.argv)

    def _deliver(self, title: str, message: str, click: str | None,
                 priority: str, tags: str) -> bool:
        # ssh joins argv without quoting, so the title goes in the body rather
        # than through `-s "two words"`.
        body = f"{title}\n{message}" + (f"\n\n{click}" if click else "")
        try:
            argv = self.argv + ["--quiet"]
            done = subprocess.run(argv, input=body, text=True, timeout=TIMEOUT,
                                  capture_output=True, check=False)
        except (OSError, subprocess.SubprocessError) as e:
            self._warn(e)
            return False
        if done.returncode != 0:
            self._warn((done.stderr or "").strip() or f"exit {done.returncode}")
            return False
        return True

    def _warn(self, detail) -> None:
        """One loud line per process: a broken channel must not be invisible."""
        if not self._warned:
            self._warned = True
            print(f"[interv] hermes send failed ({' '.join(self.argv[:2])}): {detail}",
                  file=sys.stderr, flush=True)


def build() -> Notifier | None:
    argv = command()
    return HermesNotifier(argv) if argv else None
