"""Per-session virtual display + VNC + websockify.

One Xvfb display and one noVNC bridge per application, so two workers never
share a screen and a blocked worker cannot freeze anyone else. Displays and
ports come from a bounded range (`INTERV_DISPLAYS`, `INTERV_PORTS`); when the
range is exhausted the oldest session is expected to have been closed by the
service's session TTL, so allocation fails loudly instead of growing forever.
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time

DISPLAY_RANGE = os.environ.get("INTERV_DISPLAYS", "90-119")
PORT_RANGE = os.environ.get("INTERV_PORTS", "6100-6129")
NOVNC_WEB = os.environ.get("NOVNC_WEB", "/usr/share/novnc/")


def _range(spec: str) -> range:
    lo, _, hi = spec.partition("-")
    return range(int(lo), int(hi) + 1)


def _free_port(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


class Session:
    """A live display. `password` gates the VNC endpoint itself."""

    def __init__(self, display: str, port: int, password: str):
        self.display, self.port, self.password = display, port, password
        self.procs: list[subprocess.Popen] = []

    def stop(self) -> None:
        for proc in reversed(self.procs):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        self.procs.clear()
        for path in self._files():
            try:
                os.unlink(path)
            except OSError:
                pass

    def _files(self) -> list[str]:
        num = self.display.lstrip(":")
        return [f"/tmp/apply-agent-x-{num}.log", f"/tmp/apply-agent-vnc-{num}.log",
                f"/tmp/apply-agent-ws-{num}.log", f"/tmp/apply-agent-{num}.pass"]

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.stop()


def start() -> Session:
    """Bring up display + VNC + websockify for one browser. Raises when the
    host lacks the binaries or the port range is full."""
    for binary in ("Xvfb", "x11vnc", "websockify"):
        if not shutil.which(binary):
            raise RuntimeError(f"{binary} missing - use docker/view.Dockerfile")
    used = {s.lstrip(":") for s in _used_displays() if _display_alive(int(s.lstrip(":") or 0))}
    port = next((p for p in _range(PORT_RANGE) if _free_port(p)), None)
    number = next((n for n in _range(DISPLAY_RANGE) if str(n) not in used), None)
    if port is None or number is None:
        raise RuntimeError("no free display/port - lower worker concurrency or session TTL")
    display = f":{number}"
    password = os.urandom(4).hex()[:8]
    passfile = f"/tmp/apply-agent-{number}.pass"
    subprocess.run(["x11vnc", "-storepasswd", password, passfile], check=True,
                   capture_output=True, timeout=10)
    rfb_port = 5900 + (number - _range(DISPLAY_RANGE).start)

    session = Session(display, port, password)
    try:
        _clear_stale_socket(number)
        session.procs.append(subprocess.Popen(
            ["Xvfb", display, "-screen", "0", "1440x900x24", "-nolisten", "tcp"],
            stdout=open(f"/tmp/apply-agent-x-{number}.log", "w"), stderr=subprocess.STDOUT))
        _await_display(number)
        session.procs.append(subprocess.Popen(
            ["x11vnc", "-display", display, "-rfbauth", passfile, "-rfbport", str(rfb_port),
             "-forever", "-shared", "-localhost", "-quiet", "-noxdamage"],
            stdout=open(f"/tmp/apply-agent-vnc-{number}.log", "w"), stderr=subprocess.STDOUT))
        session.procs.append(subprocess.Popen(
            ["websockify", "--web", NOVNC_WEB, f"0.0.0.0:{port}", f"localhost:{rfb_port}"],
            stdout=open(f"/tmp/apply-agent-ws-{number}.log", "w"), stderr=subprocess.STDOUT))
        time.sleep(0.7)
        for proc, label in zip(session.procs, ("Xvfb", "x11vnc", "websockify")):
            if proc.poll() is not None:
                raise RuntimeError(f"{label} exited immediately on {display}")
    except Exception:
        session.stop()
        raise
    return session


def _clear_stale_socket(number: int) -> None:
    """A killed run leaves /tmp/.X11-unix/X<n> behind and Xvfb then refuses."""
    sock = f"/tmp/.X11-unix/X{number}"
    if os.path.exists(sock) and not _display_alive(number):
        try:
            os.unlink(sock)
        except OSError:
            pass


def _display_alive(number: int) -> bool:
    try:
        out = subprocess.run(["pgrep", "-f", f"Xvfb :{number}"], capture_output=True, text=True,
                             timeout=5)
        return out.returncode == 0 and bool(out.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


def _await_display(number: int, timeout: float = 15.0) -> None:
    """Xvfb needs a moment on a cold container; the socket is the readiness signal."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.path.exists(f"/tmp/.X11-unix/X{number}"):
            time.sleep(0.3)
            return
        time.sleep(0.2)
    raise RuntimeError(f"Xvfb :{number} did not come up")


def _used_displays() -> list[str]:
    """Displays that already have a live X socket (ours or anyone else's)."""
    try:
        return [name for name in os.listdir("/tmp/.X11-unix") if name.startswith("X")]
    except OSError:
        return []
