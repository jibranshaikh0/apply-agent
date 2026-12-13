"""ntfy push notifications (self-hosted, free, iOS + Android).

A notification is a `POST` of the message body to `<NTFY_URL>/<topic>` with the
title in `Title`, the deep link in `Click`, and a priority. No account, no key.

Android needs nothing else. **iOS needs an upstream**: the ntfy iOS app receives
pushes through Apple's APNs via a relay, so a self-hosted server must set
`upstream-base-url: https://ntfy.sh` and `upstream-access-token` (see
docs/INTERVENTION.md). Without it the app only sees messages when opened.

Delivery never blocks the queue: a failed push is logged and retried by
`remind()` on the interval, and the dashboard is always the source of truth.
"""
from __future__ import annotations

import os
import urllib.error
import urllib.request
from typing import Callable

REASONS = {"recaptcha": "CAPTCHA verification", "hcaptcha": "CAPTCHA verification",
           "turnstile": "Cloudflare check", "arkose": "FunCaptcha check",
           "datadome": "DataDome check", "perimeterx": "PerimeterX check",
           "login": "Sign-in required", "other": "Needs a look"}

MAX_PER_MINUTE = int(os.environ.get("NTFY_MAX_PER_MINUTE", "20"))


class Notifier:
    def __init__(self, base_url: str | None = None, topic: str | None = None,
                 click_base: str | None = None, clock: Callable[[], float] | None = None):
        self.base_url = (base_url or "").rstrip("/")
        self.topic = topic
        self.click_base = (click_base or "").rstrip("/")
        self.sent: list[float] = []
        self.clock = clock or (lambda: __import__("time").time())

    @property
    def enabled(self) -> bool:
        return bool(self.base_url and self.topic)

    def _rate_limited(self) -> bool:
        now = self.clock()
        self.sent = [t for t in self.sent if now - t < 60]
        if len(self.sent) >= MAX_PER_MINUTE:
            return True
        self.sent.append(now)
        return False

    def send(self, title: str, message: str, click: str | None = None,
             priority: str = "high", tags: str = "rotating_light") -> bool:
        """True when the notification left the process (or was deliberately skipped)."""
        if not self.enabled or self._rate_limited():
            return False
        return self._deliver(title, message, click, priority, tags)

    def _deliver(self, title: str, message: str, click: str | None,
                 priority: str, tags: str) -> bool:
        headers = {"Title": title.encode("ascii", "replace").decode(), "Priority": priority,
                   "Tags": tags}
        if click:
            headers["Click"] = click
        token = os.environ.get("NTFY_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(f"{self.base_url}/{self.topic}",
                                     data=message.encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return 200 <= resp.status < 300
        except (urllib.error.URLError, OSError):
            return False

    def intervention(self, company: str, job_title: str, portal: str,
                    reason: str, age_seconds: float, session_url: str) -> bool:
        minutes = int(age_seconds // 60)
        portal_bit = f" ({portal})" if portal else ""
        label = REASONS.get(reason.split(",")[0], reason or "Needs a look")
        return self.send(
            title="Application requires attention",
            message=(f"{company or 'Unknown company'} - {job_title or 'role'}{portal_bit}\n"
                     f"Reason: {label}\nWaiting {minutes}m. Tap to open the live session."),
            click=session_url,
            tags="warning,computer")
