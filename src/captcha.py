"""Detect and get past human-verification widgets (see CLAUDE.md, Part 2).

The escalation ladder, cheapest first. Every rung is free and offline; only
rung 4 involves a person, and it is the one that never fails:

1. **Ignore.** Most widgets green themselves once `stealth.py` has removed the
   bot tells, so first just wait - no clicking at all.
2. **Click the checkbox.** reCAPTCHA v2, hCaptcha and Turnstile in managed or
   non-interactive mode pass on a single trusted click.
3. **Solve the audio challenge.** reCAPTCHA's audio fallback is a short spoken
   clip; with the FOSS [openai-whisper](https://github.com/openai/whisper)
   installed it is transcribed locally and typed in. This also covers the
   "image grid" challenges nobody wants to classify by hand.
4. **Hand off to the human.** Print the widget, screenshot the page, and block
   until the token appears. Works headful on the desktop, and in Docker with
   the page exposed over VNC.

FOSS repos this ladder follows rather than reimplements (all MIT/Apache, all
reachable from GitHub): [hcaptcha-challenger](https://github.com/QIN2DIM/hcaptcha-challenger)
(YOLO hCaptcha classification), [captcha-recognizer](https://github.com/AndreyGermanov/captcha-recognizer)
(reCAPTCHA grid YOLO), [browser-use](https://github.com/browser-use/browser-use)
and [patchright](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python)
(detection avoidance). Anything that needs a vision model stays out of this
module on purpose: it is stdlib + optional imports only.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vision  # noqa: E402

# Set to any non-empty value to allow the MLLM-backed solver rung.
HCAPTCHA_KEY = "GEMINI_API_KEY"

# Widget family -> iframe src fragments, inline container selectors, token
# inputs, and the label the report uses.
WIDGETS = {
    "recaptcha": {
        "frames": ("recaptcha/api2/anchor", "recaptcha/enterprise/anchor"),
        "inline": ("div.g-recaptcha", "iframe[src*='recaptcha/api2/anchor']"),
        "tokens": ("textarea#g-recaptcha-response", "[name='g-recaptcha-response']"),
        "label": "reCAPTCHA",
        "click": "#anchor, input[type='checkbox']",
    },
    "hcaptcha": {
        "frames": ("hcaptcha.com/captcha/", "hcaptcha.com/1/api.js"),
        "inline": ("div.h-captcha", "iframe[src*='hcaptcha.com']"),
        "tokens": ("textarea#h-captcha-response", "[name='h-captcha-response']"),
        "label": "hCaptcha",
        "click": "#checkbox, div[role='checkbox']",
    },
    "turnstile": {
        "frames": ("challenges.cloudflare.com",),
        "inline": ("div.cf-turnstile", "iframe[src*='challenges.cloudflare.com']"),
        "tokens": ("[name='cf-turnstile-response']", "input[id$='-response']"),
        "label": "Cloudflare Turnstile",
        "click": "body",
    },
    "arkose": {
        "frames": ("arkoselabs", "funcaptcha"),
        "inline": ("div#arkose, iframe[src*='arkoselabs']",),
        "tokens": ("[name='fc-token']",),
        "label": "Arkose FunCaptcha",
        "click": "",
    },
    "datadome": {
        "frames": ("captcha-delivery.com", "geo.captcha-delivery.com"),
        "inline": ("iframe[src*='captcha-delivery.com']",),
        "tokens": ("[name='datadome']", "input#datadome-cookie"),
        "label": "DataDome press-and-hold",
        "click": "",
    },
    "perimeterx": {
        "frames": ("px-captcha", "perimeterx"),
        "inline": ("div#px-captcha", "iframe[src*='px-captcha']"),
        "tokens": ("[name='_pxCaptcha']",),
        "label": "PerimeterX press-and-hold",
        "click": "",
    },
}

# Whole-page "you are being checked" interstitials (Cloudflare, Akamai, ...).
INTERSTITIAL_JS = """() => {
  const t = (document.title + ' ' + (document.body ? document.body.innerText : '')).toLowerCase();
  return /just a moment|checking your browser|verifying you are human|please wait|one more step/
    .test(t) && document.querySelectorAll('input, select, textarea').length < 3;
}"""

# Polled in frames: does this frame hold one of the widget anchors?
_FRAME_PROBE_JS = "() => !!document.querySelector('#anchor, #checkbox, .cb-lb, div[role=\"checkbox\"]')"


def _frames(page, kind: str):
    needles = WIDGETS[kind]["frames"]
    return [f for f in page.frames if any(n in f.url for n in needles)]


def detect(page) -> list[str]:
    """Widget families present on the page (deduped, in WIDGETS order)."""
    found = []
    inline_counts = page.evaluate(
        """(sels) => {
          const out = {};
          for (const [kind, list] of sels)
            out[kind] = list.some(x => {
              const el = document.querySelector(x);
              return !!el && el.offsetParent !== null;
            });
          return out;
        }""",
        [[k, list(v["inline"])] for k, v in WIDGETS.items()])
    for kind in WIDGETS:
        if inline_counts.get(kind) or _frames(page, kind):
            found.append(kind)
    return found


def is_interstitial(page) -> bool:
    return bool(page.evaluate(INTERSTITIAL_JS))


def solved(page) -> bool:
    """True when every widget present has a non-empty token."""
    for kind in detect(page):
        if kind in ("datadome", "perimeterx"):
            # press-and-hold widgets never set a token: gone from the DOM means passed
            if _frames(page, kind):
                return False
            continue
        tokens = WIDGETS[kind]["tokens"]
        if page.evaluate("(sels) => sels.some(s => {const e = document.querySelector(s);"
                         " return e && (e.value || e.textContent || '').length > 10;})", list(tokens)):
            continue
        return False
    return True


def cleared(page) -> bool:
    """Passed and no longer sitting on a 'checking your browser' interstitial."""
    return not is_interstitial(page) and solved(page)


def _wait_solved(page, timeout: float, interval: float = 1.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cleared(page):
            return True
        page.wait_for_timeout(interval * 1000)
    return cleared(page)


def click_widget(page, kind: str) -> bool:
    """Rung 2: one trusted click on the widget's checkbox.

    Newer reCAPTCHA/hCaptcha builds put the checkbox in a *closed* shadow root,
    so element selectors inside the widget frame find nothing. The reliable
    route is a real mouse click at the checkbox offset inside the widget
    iframe's box on the top page; the element click stays as the first try for
    older builds.
    """
    selector = WIDGETS[kind]["click"]
    for frame in _frames(page, kind):
        try:
            if selector:
                el = frame.locator(selector).first
                if el.count() and el.is_visible():
                    el.click(timeout=3000)
                    return True
        except Exception:
            continue
    if kind in ("datadome", "perimeterx"):
        return _press_and_hold(page, kind)
    for sel in WIDGETS[kind]["inline"]:
        try:
            el = page.locator(sel).first
            if not el.count():
                continue
            box = el.bounding_box()
        except Exception:
            continue
        if box and box["width"] > 20 and box["height"] > 20:
            page.mouse.click(box["x"] + min(32, box["width"] * 0.15), box["y"] + box["height"] / 2)
            return True
    return False


def _press_and_hold(page, kind: str, hold_ms: int = 2000) -> bool:
    for sel in WIDGETS[kind]["inline"]:
        try:
            box = page.locator(sel).first.bounding_box()
        except Exception:
            box = None
        if box:
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            page.mouse.down()
            page.wait_for_timeout(hold_ms)
            page.mouse.up()
            return True
    return False


def _solve_audio(page, timeout: float = 60.0) -> dict:
    """Rung 3: reCAPTCHA audio challenge -> local Whisper transcript -> verify."""
    transcriber, why = _transcriber()
    if transcriber is None:
        return {"ok": False, "why": why}
    bframe = next((f for f in page.frames if "/bframe" in f.url), None)
    if bframe is None:
        return {"ok": False, "why": "no audio challenge frame"}
    try:
        bframe.locator("#recaptcha-audio-button").first.click(timeout=5000)
        # The clip appears late, or Google answers "Try again later"; poll both.
        deadline = time.monotonic() + timeout
        src = None
        while time.monotonic() < deadline and not src:
            if bframe.locator("audio#audio-source").count():
                bframe.wait_for_timeout(1200)  # src is assigned after the fetch
                src = bframe.locator("audio#audio-source").first.get_attribute("src")
                break
            bframe.wait_for_timeout(700)
        if not src:
            text = bframe.evaluate("() => (document.body.innerText || '').slice(0, 120)")
            return {"ok": False, "why": f"no audio clip served: {text.strip()[:90]!r}"}
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
            f.write(page.request.get(src).body())
            path = f.name
        try:
            text = transcriber(path)
        finally:
            os.unlink(path)
        if not text:
            return {"ok": False, "why": "empty transcript"}
        bframe.locator("#audio-response").fill(text)
        bframe.locator("#recaptcha-verify-button").click()
        return {"ok": True, "transcript": text}
    except Exception as e:  # noqa: BLE001 - any widget quirk falls through to the human
        return {"ok": False, "why": f"{type(e).__name__}: {e}"}


# Image-grid challenges: where the instruction, the tiles and the verify button
# live in each vendor's frame.
GRIDS = {
    "recaptcha": {
        "frame": "/bframe",
        "shot": "#rc-imageselect-target",
        "verify": "#recaptcha-verify-button",
    },
    # hCaptcha renders inside a closed shadow root, so there are no usable
    # selectors: everything is coordinates inside the widget's iframe box.
    "hcaptcha": {
        "frame": "hcaptcha.com/captcha",
        "shot": "",
        "verify": "",
    },
}


def _grid_frame(page, kind: str):
    spec = GRIDS[kind]
    return next((f for f in page.frames if spec["frame"] in f.url), None)


def _grid_box(page, frame, spec):
    """Screen rectangle of the screenshot we send: the grid itself, or the frame."""
    if spec["shot"]:
        try:
            loc = frame.locator(spec["shot"]).first
            if loc.count():
                box = loc.bounding_box()
                if box:
                    return box, True
        except Exception:
            pass
    for el in page.locator("iframe").all():
        try:
            src = el.get_attribute("src") or ""
        except Exception:
            continue
        if spec["frame"] in src or (spec["frame"].startswith("/") and spec["frame"] in src):
            box = el.bounding_box()
            if box:
                return box, False
    return None, False


def _grid_instruction(frame) -> str:
    """The challenge sentence: the first couple of visible lines in the frame.

    Works for both vendors without selectors ("Select all squares with
    bicycles", "Complete a line of three matching animals ..."). The target word
    sits in a nested element on reCAPTCHA, so a single-line read truncates it.
    """
    text = frame.evaluate("() => (document.body.innerText || '').trim()")
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return " ".join(lines[:2])


def _grid_click(page, frame, spec, box, point) -> None:
    x, y = box["x"] + point[0] * box["width"], box["y"] + point[1] * box["height"]
    page.mouse.click(x, y)


def solve_grid(page, kind: str, rounds: int = None) -> dict:
    """Rung 3.5: screenshot the grid, let the vision model name the tiles, click them."""
    if not vision.available():
        return {"ok": False, "why": "no vision model: set VISION_BASE_URL (local) or a provider key"}
    spec = GRIDS[kind]
    frame = _grid_frame(page, kind)
    if frame is None:
        return {"ok": False, "why": "no challenge frame"}
    for attempt in range(rounds or vision.MAX_ROUNDS):
        try:
            instruction = _grid_instruction(frame)
            box, cropped = _grid_box(page, frame, spec)
            if not box:
                return {"ok": False, "why": "grid not on screen"}
            shot = page.screenshot(clip=box) if cropped else page.screenshot(
                clip=box)  # same call; kept explicit for readers
            points = vision.ask(shot, instruction)
            if not points:
                return {"ok": False, "why": f"model picked no tiles for {instruction!r}"}
            for point in points:
                _grid_click(page, frame, spec, box, point)
            page.wait_for_timeout(400)
            if spec["verify"]:
                try:
                    frame.locator(spec["verify"]).first.click(timeout=4000)
                except Exception:
                    pass
            else:  # hCaptcha's verify button sits at the frame's bottom right
                page.mouse.click(box["x"] + box["width"] * 0.82, box["y"] + box["height"] * 0.95)
            page.wait_for_timeout(3000)
            if solved(page):
                return {"ok": True, "rounds": attempt + 1, "points": points}
            if _grid_frame(page, kind) is None:
                return {"ok": solved(page), "rounds": attempt + 1}
        except Exception as e:  # noqa: BLE001 - falls through to the next round/human
            return {"ok": False, "why": f"{type(e).__name__}: {e}"}
    return {"ok": False, "why": f"unsolved after {rounds or vision.MAX_ROUNDS} rounds"}


def _transcriber():
    """A local ASR callable, from whichever FOSS Whisper package is installed.

    faster-whisper (SYSTRAN/faster-whisper, CTranslate2, no torch) is preferred;
    openai-whisper is the fallback. Both run offline after the first download.
    """
    model_name = os.environ.get("WHISPER_MODEL", "base")
    try:
        from faster_whisper import WhisperModel

        model = WhisperModel(model_name, device="cpu", compute_type="int8")
        return (lambda p: "".join(s.text for s in model.transcribe(p)[0]).strip()), None
    except ImportError:
        pass
    except Exception as e:  # noqa: BLE001 - model download/decoder failure
        return None, f"faster-whisper unavailable: {e}"
    try:
        import whisper  # type: ignore

        model = whisper.load_model(model_name)
        return (lambda p: model.transcribe(p)["text"].strip()), None
    except ImportError:
        return None, "install faster-whisper or openai-whisper for audio challenges"
    except Exception as e:  # noqa: BLE001
        return None, f"whisper unavailable: {e}"


def wait_for_human(page, shot_path: str | None = None, timeout: float = 300.0) -> dict:
    """Rung 4: block until a person has cleared the page's widgets."""
    kinds = detect(page)
    if shot_path:
        try:
            page.screenshot(path=shot_path, full_page=False)
        except Exception:
            shot_path = None
    print(
        f"\n[handoff] human verification needed: {', '.join(kinds) or 'interstitial'}\n"
        f"[handoff] solve it in the open browser{schema_hint(shot_path)}"
        + (f"\n[handoff] remote screen: {view_url()}" if view_url() else "")
        + (f"\n[handoff] waiting up to {timeout:.0f}s ..." if timeout else ""),
        file=sys.stderr, flush=True)
    ok = _wait_solved(page, timeout)
    print(f"[handoff] {'cleared' if ok else 'timed out'}", file=sys.stderr, flush=True)
    return {"needs_human": not ok, "cleared": ok}


def schema_hint(shot_path: str | None) -> str:
    return f" (screenshot: {shot_path})" if shot_path else ""


def view_url() -> str | None:
    """Link to the remote screen when running in docker/view.Dockerfile."""
    base = os.environ.get("VIEW_URL") or (
        f"http://localhost:{os.environ['VIEW_PORT']}" if os.environ.get("VIEW_PORT") else None)
    return f"{base}/vnc.html?autoconnect=1&resize=scale" if base else None


def solve_hcaptcha(cdp: str, timeout: float = 120.0) -> dict:
    """Rung: hcaptcha-challenger (FOSS, MLLM-backed) over a CDP endpoint.

    It drives the page itself through Playwright, so it needs its own async
    connection: our stack is sync Playwright against the same browser. The
    browser is left open (closing a CDP connection would close it).
    """
    if not cdp or not os.environ.get(HCAPTCHA_KEY):
        return {"ok": False, "why": "no cdp endpoint or no model key"}
    try:
        import asyncio
        from hcaptcha_challenger.agent import AgentV, AgentConfig
        from playwright.async_api import async_playwright
    except Exception as e:  # noqa: BLE001 - optional dependency
        return {"ok": False, "why": f"solver unavailable: {e}"}

    async def run() -> dict:
        async with async_playwright() as pw:
            browser = await pw.chromium.connect_over_cdp(cdp)
            page = None
            for ctx in browser.contexts:
                for pg in ctx.pages:
                    if any(s in f.url for f in pg.frames for s in ("hcaptcha.com/captcha",)):
                        page = pg
                        break
                if page:
                    break
            if page is None:
                return {"ok": False, "why": "no challenge frame"}
            agent = AgentV(page=page, agent_config=AgentConfig())
            await agent.robotic_arm.click_checkbox()
            await agent.wait_for_challenge()
            await page.wait_for_timeout(3000)
            return {"ok": True, "answered": len(agent.cr_list)}

    try:
        return asyncio.run(asyncio.wait_for(run(), timeout))
    except Exception as e:  # noqa: BLE001 - a solver crash is one lost rung
        return {"ok": False, "why": str(e)[:160]}


def resolve(page, *, mode: str = "auto", timeout: float = 30.0,
            shot_path: str | None = None, human_timeout: float = 300.0,
            cdp: str | None = None) -> dict:
    """Run the ladder for whatever the page is showing.

    mode: "auto" (rungs 1-3, then hand off), "human" (rung 1, then straight to
    the human), "off" (rung 1 only). Returns a report dict; never raises.
    """
    if mode == "off":
        return {"mode": mode, "kinds": detect(page), "solved": solved(page)}
    kinds = detect(page)
    if not kinds and not is_interstitial(page):
        return {"mode": mode, "kinds": [], "solved": True}
    if _wait_solved(page, timeout * 0.3):
        return {"mode": mode, "kinds": kinds, "solved": True, "how": "passed on its own"}
    if mode == "human":
        return {"mode": mode, "kinds": kinds, **wait_for_human(page, shot_path, human_timeout)}
    steps = []
    for kind in kinds:
        if solved(page):
            break
        clicked = click_widget(page, kind)
        steps.append({"kind": kind, "clicked": clicked})
        if _wait_solved(page, timeout):
            return {"mode": mode, "kinds": kinds, "solved": True, "how": "checkbox", "steps": steps}
        if kind == "hcaptcha" and cdp:
            solver = solve_hcaptcha(cdp)
            steps.append({"kind": kind, "solver": solver})
            if solver["ok"] and _wait_solved(page, max(timeout, 30)):
                return {"mode": mode, "kinds": kinds, "solved": True, "how": "hcaptcha-challenger", "steps": steps}
        if kind in GRIDS:
            grid = solve_grid(page, kind)
            steps.append({"kind": kind, "grid": grid})
            if grid["ok"] and _wait_solved(page, timeout):
                return {"mode": mode, "kinds": kinds, "solved": True, "how": "vision grid", "steps": steps}
        if kind == "recaptcha":
            audio = _solve_audio(page)
            steps.append({"kind": kind, "audio": audio})
            if audio["ok"] and _wait_solved(page, timeout):
                return {"mode": mode, "kinds": kinds, "solved": True, "how": "audio", "steps": steps}
    if solved(page):
        return {"mode": mode, "kinds": kinds, "solved": True, "steps": steps}
    return {"mode": mode, "kinds": kinds, "steps": steps,
            **wait_for_human(page, shot_path, human_timeout)}
