#!/usr/bin/env python3
"""Playwright browser layer (see CLAUDE.md, Part 2).

Subcommands:
  extract <url> --out fields.json   dump form fields in the shape fill.py consumes
  fields  <url>                     same, printed to stdout
  fill    <url> --plan fill-plan.json --out review.json
                                    apply the plan, run the second pass, write a review

Local synthetic pages (localhost / 127.0.0.1 / file://) are the default: any
other host is refused and non-local sub-requests are aborted, which is what the
fixtures need. `--remote` runs the same commands against a live ATS page:
sub-requests pass through, the browser is launched through `stealth.py`, and
human-verification widgets go through the ladder in `captcha.py`. `--cdp`
attaches to a Chrome the human already has open instead of launching one, so
the applicant's real profile, logins and fingerprint are used.

Every action is gated through guard.assert_not_submit(). Nothing is ever
submitted: the run ends with the form filled and a human reviews it. Playwright
is imported lazily so the repo stays stdlib-only when this layer is unused.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import captcha  # noqa: E402
import fill  # noqa: E402
import guard  # noqa: E402
import stealth  # noqa: E402

LOCAL_HOSTS = {"localhost", "127.0.0.1"}
# Runs in the page. Tags each control with data-af-id (radios share their
# group's id) so fill can find the same element extract described.
EXTRACT_JS = """() => {
  const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
  const text = el => el ? clean(el.innerText || el.textContent) : '';
  const labelOf = el => {
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) return text(l); }
    const wrap = el.closest('label'); if (wrap) return text(wrap);
    const by = el.getAttribute('aria-labelledby');
    if (by) return clean(by.split(' ').map(i => text(document.getElementById(i))).join(' '));
    return el.getAttribute('aria-label') || el.placeholder || '';
  };
  const nearby = el => {
    const fs = el.closest('fieldset'); const lg = fs && fs.querySelector('legend');
    if (lg) return text(lg);
    let p = el.previousElementSibling;
    if (p) return text(p);
    const parent = el.parentElement; return parent ? text(parent).slice(0, 120) : '';
  };
  const fields = [], groups = {};
  let n = 0;
  document.querySelectorAll('input, select, textarea').forEach(el => {
    const t = (el.type || el.tagName).toLowerCase();
    if (['submit', 'button', 'reset', 'image', 'hidden'].includes(t)) return;
    const base = el.id || el.name || `field-${n++}`;
    // Radios always group; checkboxes group only when a shared name makes them
    // a choice set ("Toppings: Bacon / Cheese") instead of one yes/no box.
    const shared = t === 'checkbox' && el.name &&
      document.querySelectorAll(`input[type=checkbox][name="${CSS.escape(el.name)}"]`).length > 1;
    if (t === 'radio' || shared) {
      const key = el.name || base;
      let g = groups[key];
      if (!g) { g = groups[key] = {id: key, label: nearby(el), type: t, options: []}; fields.push(g); }
      g.options.push(labelOf(el) || el.value);
      el.setAttribute('data-af-id', key);
      return;
    }
    el.setAttribute('data-af-id', base);
    const f = {id: base, label: labelOf(el) || nearby(el), type: t, options: []};
    if (el.tagName === 'SELECT') {
      f.type = 'select';
      f.options = [...el.options].filter(o => o.value !== '').map(o => clean(o.text));
    } else if (el.tagName === 'TEXTAREA' || !['file', 'checkbox'].includes(t)) f.type = 'text';
    fields.push(f);
  });
  return fields;
}"""


def check_local(url: str) -> None:
    u = urlparse(url)
    if u.scheme == "file" or (u.scheme in ("http", "https") and u.hostname in LOCAL_HOSTS):
        return
    sys.exit(f"refused: {url!r} is not local (localhost/127.0.0.1/file:// only)")


def open_page(pw, url: str, opts=None):
    """Open the target page.

    Default: headless Chromium restricted to local requests. With `opts`
    (see `session()`): remote hosts allowed, stealth launch, persistent
    profile or CDP attach, human-verification ladder.
    """
    opts = opts or Options()
    if not opts.remote:
        check_local(url)
    if opts.cdp_port:
        opts.cdp_endpoint = f"http://127.0.0.1:{opts.cdp_port}"
    if opts.cdp_port and not opts.cdp:
        proc, endpoint = stealth.detach(pw.chromium, port=opts.cdp_port, headful=opts.headful,
                                        profile_dir=opts.profile_dir, executable=opts.executable)
        opts.detached_proc = proc
        browser = pw.chromium.connect_over_cdp(endpoint)
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = context.pages[0] if context.pages else context.new_page()
    elif opts.cdp:
        opts.cdp_endpoint = opts.cdp
        browser = pw.chromium.connect_over_cdp(opts.cdp)
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = context.new_page()
    else:
        launched = stealth.launch(pw.chromium, headful=opts.headful, profile_dir=opts.profile_dir,
                                   executable=opts.executable, proxy=opts.proxy,
                                   cdp_port=opts.cdp_port)
        if hasattr(launched, "contexts"):  # a Browser
            browser, page = launched, launched.new_page()
        else:  # a persistent BrowserContext
            browser = launched
            page = launched.pages[0] if launched.pages else launched.new_page()
    page.add_init_script(stealth.INIT_JS)
    if not opts.remote:
        page.route("**/*", lambda r: r.continue_() if _is_local(r.request.url) else r.abort())
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_timeout(1200)  # let client-side rendering and bot checks settle
    return browser, page


def shutdown(browser, opts) -> None:
    """Close the page, and the detached browser process if we spawned one."""
    try:
        browser.close()
    finally:
        proc = getattr(opts, "detached_proc", None)
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except Exception:  # noqa: BLE001
                proc.kill()


def guard_page(page, opts) -> dict:
    """Clear an interstitial/challenge before the form is touched."""
    if not opts.remote:
        return {"mode": opts.handoff, "kinds": [], "solved": True}
    report = captcha.resolve(page, mode=opts.handoff, timeout=opts.captcha_timeout,
                             shot_path=opts.screenshot(), human_timeout=opts.handoff_timeout,
                             cdp=opts.cdp_endpoint)
    page.wait_for_timeout(500)
    return report


class Options:
    """Browser-layer switches; defaults keep the old local-only behaviour."""

    def __init__(self, **kw):
        self.remote = False
        self.headful = False
        self.cdp = None
        self.cdp_port = None  # set when a takeover engine needs a CDP endpoint
        self.cdp_endpoint = None  # http://127.0.0.1:<port>, for CDP-only solvers
        self.detached_proc = None
        self.profile_dir = None
        self.executable = None
        self.proxy = None
        self.handoff = "auto"
        self.captcha_timeout = 30.0
        self.handoff_timeout = 300.0
        self.shot_dir = None
        self.__dict__.update(kw)

    def screenshot(self):
        if not self.shot_dir:
            return None
        os.makedirs(self.shot_dir, exist_ok=True)
        return os.path.join(self.shot_dir, f"captcha-{int(time.time())}.png")


def _is_local(url: str) -> bool:
    u = urlparse(url)
    return u.scheme in ("file", "data", "about", "blob") or u.hostname in LOCAL_HOSTS


# Widget frames are handled by captcha.py, not the field mapper.
CAPTCHA_FRAME_MARKERS = ("recaptcha/", "hcaptcha.com", "challenges.cloudflare.com",
                         "arkoselabs", "captcha-delivery.com", "px-captcha")


def extract_fields(page) -> list[dict]:
    """Fields from the top document and from same-page form iframes.

    ATS forms ship as iframes (Workday does on every step), so a top-document
    scan alone would report "no form". Fields from an iframe carry a `frame`
    key with the frame URL; `_loc` uses it again. Frames that host captcha
    widgets are skipped.
    """
    fields = []
    for frame in page.frames:
        if any(m in frame.url for m in CAPTCHA_FRAME_MARKERS):
            continue
        try:
            found = frame.evaluate(EXTRACT_JS)
        except Exception:  # detached/about:blank frames
            continue
        if not found:
            continue
        if frame is not page.main_frame:
            for f in found:
                f["frame"] = frame.url
        fields.extend(found)
    return fields


def _frame_of(page, field: dict):
    url = field.get("frame")
    if not url:
        return page  # the page itself, not page.main_frame, same locator surface
    for frame in page.frames:
        if frame.url == url:
            return frame
    raise LookupError(f"frame for {field['id']!r} is gone ({url})")


def _loc(page, field_id_or_field):
    field = (field_id_or_field if isinstance(field_id_or_field, dict)
             else {"id": field_id_or_field})
    frame = _frame_of(page, field)
    return frame.locator(f'[data-af-id="{field["id"]}"]')


def _label_text(page, el) -> str:
    """Text the guard should see for an element: label, value and visible text."""
    return " ".join(filter(None, [
        el.get_attribute("aria-label"), el.get_attribute("value"),
        el.get_attribute("name"), (el.inner_text() if el.evaluate("e => e.tagName") != "INPUT" else "")]))


def apply_fill(page, field: dict, value) -> None:
    """Fill one field; every action is gated through the submit guard first."""
    loc = _loc(page, field)
    guard.assert_not_submit(f'{field["label"]} {_label_text(page, loc.first)}')
    kind, value = field["type"], str(value)
    if kind == "select":
        opts = loc.first.evaluate("e => [...e.options].map(o => o.text.trim())")
        match = next((o for o in opts if o.lower() == value.lower()), value)
        loc.select_option(label=match)
    elif kind == "radio":
        for i in range(loc.count()):
            radio = loc.nth(i)
            text = radio.evaluate("e => (e.labels && e.labels[0] ? e.labels[0].innerText : e.value)").strip()
            if value.lower() in (text.lower(), (radio.get_attribute("value") or "").lower()):
                guard.assert_not_submit(text)
                radio.check()
                return
        raise ValueError(f"no radio option {value!r} for {field['label']!r}")
    elif kind == "checkbox" and loc.count() > 1:  # a choice group, not one box
        wanted = {v.strip().lower() for v in re.split(r"[,;]", value) if v.strip()}
        taken = set()
        for i in range(loc.count()):
            box = loc.nth(i)
            text = box.evaluate("e => (e.labels && e.labels[0] ? e.labels[0].innerText : e.value)").strip()
            hit = text.lower() in wanted or (box.get_attribute("value") or "").lower() in wanted
            guard.assert_not_submit(text)
            box.set_checked(hit)
            taken |= {text.lower(), (box.get_attribute("value") or "").lower()}
        if not wanted & taken:
            raise ValueError(f"no checkbox option {value!r} for {field['label']!r}")
    elif kind == "checkbox":
        loc.set_checked(value.lower() in ("yes", "true", "1"))
    elif kind == "file":
        loc.set_input_files(value)
    else:
        loc.fill(value)


def reread(page, fields: list[dict]) -> dict[str, str]:
    """Second pass input: current value of every field as the page holds it."""
    out = {}
    for f in fields:
        loc = _loc(page, f)
        if f["type"] == "select":
            out[f["id"]] = loc.evaluate("e => e.selectedIndex < 0 ? '' : e.options[e.selectedIndex].text.trim()")
        elif f["type"] == "radio":
            out[f["id"]] = loc.evaluate_all(
                "els => { const r = els.find(e => e.checked); "
                "return r ? (r.labels && r.labels[0] ? r.labels[0].innerText.trim() : r.value) : ''; }")
        elif f["type"] == "checkbox" and loc.count() > 1:
            out[f["id"]] = loc.evaluate_all(
                "els => els.filter(e => e.checked).map(e => (e.labels && e.labels[0] "
                "? e.labels[0].innerText : e.value).trim()).join(', ')")
        elif f["type"] == "checkbox":
            out[f["id"]] = "yes" if loc.is_checked() else "no"
        elif f["type"] == "file":
            out[f["id"]] = loc.evaluate("e => e.files.length ? e.files[0].name : ''")
        else:
            out[f["id"]] = loc.input_value()
    return out


def cmd_extract(args) -> int:
    opts = options_from(args)
    if not opts.remote:
        check_local(args.url)
    with stealth.playwright() as pw:
        browser, page = open_page(pw, args.url, opts)
        guard_page(page, opts)
        fields = extract_fields(page)
        browser.close()
    text = json.dumps(fields, indent=2)
    if getattr(args, "out", None):
        with open(args.out, "w") as f:
            f.write(text)
    else:
        print(text)
    return 0


def _next_step(page):
    """The wizard's advance control, or None. Never a submit (guard owns those)."""
    texts = ("next", "continue", "save and continue", "save & continue", "begin",
             "start application", "start", "apply now", "proceed")
    # the form usually lives in an iframe (iCIMS ?in_iframe=1), so search every frame
    for frame in page.frames:
        try:
            els = frame.query_selector_all("button, input[type=submit], input[type=button], a[role=button]")
        except Exception:  # noqa: BLE001 - a frame can detach mid-walk
            continue
        for el in els:
            try:
                if not el.is_visible() or not el.is_enabled():
                    continue
                text = (el.inner_text() or el.get_attribute("value") or "").strip().lower()
                if not text or text not in texts or guard.is_submit(text):
                    continue
                return el
            except Exception:  # noqa: BLE001 - a detached node is just a skip
                continue
    return None


def _fill_page(page, plan, fields) -> tuple[list, list]:
    """Apply one page's plan. Returns (applied, errors)."""
    applied, errors = [], []
    for item in plan.get("fills", []):
        field = fields.get(item["field_id"])
        if field is None:
            errors.append({"field_id": item["field_id"], "error": "field not on page"})
            continue
        try:
            apply_fill(page, field, item["value"])
            applied.append({k: item[k] for k in ("field_id", "label", "value", "source") if k in item})
        except guard.SubmitBlocked:
            raise
        except Exception as e:  # leave it for the second pass / human
            errors.append({"field_id": item["field_id"], "error": str(e)})
    return applied, errors


def cmd_fill(args) -> int:
    opts = options_from(args)
    if not opts.remote:
        check_local(args.url)
    with open(args.plan) as f:
        plan = json.load(f)
    applied, errors = [], []
    steps = 0
    profile = fill.load_profile(args.profile) if getattr(args, "profile", None) else None
    with stealth.playwright() as pw:
        browser, page = open_page(pw, args.url, opts)
        pre = guard_page(page, opts)
        fields = {f["id"]: f for f in extract_fields(page)}
        done, errs = _fill_page(page, plan, fields)
        applied += done
        errors += errs
        # Multi-step portals (iCIMS, Workday) gate the real form behind an
        # advance button. Volunteer only when a profile is given, so a
        # single-page run behaves exactly as before.
        stalled = 0
        for _ in range(getattr(args, "steps", 0) or 0):
            if profile is None:
                break
            nxt = None
            for _try in range(6):  # a reload can briefly leave no button at all
                nxt = _next_step(page)
                if nxt is not None:
                    break
                page.wait_for_timeout(500)
            if nxt is None:
                break
            before = set(fields)
            try:
                nxt.click()
                page.wait_for_load_state("domcontentloaded", timeout=30000)
            except Exception as e:  # noqa: BLE001
                errors.append({"field_id": None, "error": f"step {steps + 1}: {e}"})
                break
            # iCIMS arms a challenge on Next, and the step does not advance
            # until it clears: solve it here rather than calling it a stall.
            deadline = time.time() + opts.handoff_timeout
            report = guard_page(page, opts)
            while not report.get("solved") and time.time() < deadline:
                page.wait_for_timeout(2000)
                report = guard_page(page, opts)
            # wait for the step to actually change, then refill it
            for _try in range(10):
                page.wait_for_timeout(500)
                guard_page(page, opts)
                fields = {f["id"]: f for f in extract_fields(page)}
                if set(fields) != before:
                    break
            stalled = stalled + 1 if set(fields) == before else 0
            steps += 1 if set(fields) != before else 0
            step_plan = fill.build_fill_plan(list(fields.values()), profile, use_model=False)
            done, errs = _fill_page(page, step_plan, fields)
            applied += done
            errors += errs
            if stalled >= 3:  # same page, same fields: validation keeps bouncing
                errors.append({"field_id": None, "error": "wizard did not advance"})
                break
        # Filling usually re-arms the human-verification widget, and it can
        # cover the fields underneath, so clear it before the second pass.
        post = guard_page(page, opts)
        # Second pass: re-read what the page holds and compare with the plan.
        # File inputs only expose the file name, so compare against the basename.
        checked = {"fills": [
            {**i, "value": os.path.basename(str(i["value"])) if fields.get(i["field_id"], {}).get("type") == "file"
             else i["value"]}
            for i in plan["fills"] if i["field_id"] in fields]}
        now = reread(page, list(fields.values()))
        # Choice controls are matched case-insensitively when filling ("yes" -> "Yes"),
        # so compare them the same way instead of reporting a false mismatch.
        for i in checked["fills"]:
            if fields[i["field_id"]]["type"] in ("select", "radio", "checkbox") and \
                    now[i["field_id"]].lower() == str(i["value"]).strip().lower():
                now[i["field_id"]] = str(i["value"]).strip()
        mismatches = fill.verify_filled(now, checked)
        browser.close()
    review = {"url": args.url, "fills_applied": applied, "errors": errors,
              "steps": steps, "coverage": plan.get("coverage"),
              "mismatches": mismatches, "unmapped": plan.get("unmapped", []),
              "missing_answers": plan.get("missing_answers", []),
              "captcha": {"before_fill": pre, "after_fill": post},
              "stop_before_submit": True}
    with open(args.out, "w") as f:
        json.dump(review, f, indent=2)
    print(f"filled {len(applied)} over {steps + 1} page(s), {len(errors)} errors, "
          f"{len(mismatches)} mismatches; NOT submitted - review {args.out}", file=sys.stderr)
    if not post.get("solved", True) or post.get("needs_human"):
        print("human verification is still open - the form is filled but unverified", file=sys.stderr)
        return 1
    return 1 if errors or mismatches else 0


def options_from(args) -> Options:
    """Build the browser Options from CLI switches (shared by every subcommand)."""
    return Options(remote=getattr(args, "remote", False), headful=getattr(args, "headful", False),
                   cdp=getattr(args, "cdp", None), profile_dir=getattr(args, "profile_dir", None),
                   executable=getattr(args, "executable", None), proxy=getattr(args, "proxy", None),
                   handoff=getattr(args, "handoff", "auto"),
                   captcha_timeout=getattr(args, "captcha_timeout", 30.0),
                   handoff_timeout=getattr(args, "handoff_timeout", 300.0),
                   shot_dir=getattr(args, "shots", None))


def add_browser_flags(p: argparse.ArgumentParser) -> None:
    """Switches shared by every subcommand (see Options)."""
    p.add_argument("--remote", action="store_true",
                   help="allow live (non-local) URLs and pass sub-requests through")
    p.add_argument("--headful", action="store_true", help="show a real window (needed for handoff)")
    p.add_argument("--cdp", help="attach to an already-running Chrome, e.g. http://localhost:9222")
    p.add_argument("--profile-dir", help="persistent Chrome profile (keeps cookies/logins)")
    p.add_argument("--executable", help="browser binary, e.g. Camoufox or system Chrome")
    p.add_argument("--proxy", help="proxy server URL")
    p.add_argument("--handoff", choices=("auto", "human", "off"), default="auto",
                   help="human-verification ladder: auto (default), human, off")
    p.add_argument("--captcha-timeout", type=float, default=30.0,
                   help="seconds to wait per ladder rung (default 30)")
    p.add_argument("--handoff-timeout", type=float, default=300.0,
                   help="seconds to wait for the human (default 300)")
    p.add_argument("--shots", help="directory for handoff screenshots")


def main() -> int:
    p = argparse.ArgumentParser(description="Browser layer: extract fields, fill a plan, never submit.")
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("extract", help="write form fields JSON for fill.py")
    e.add_argument("url")
    e.add_argument("--out", required=True)
    e.set_defaults(func=cmd_extract)
    s = sub.add_parser("fields", help="print form fields JSON to stdout")
    s.add_argument("url")
    s.set_defaults(func=cmd_extract)
    f = sub.add_parser("fill", help="apply a fill plan, run the second pass, write a review")
    f.add_argument("url")
    f.add_argument("--plan", required=True)
    f.add_argument("--out", required=True)
    f.add_argument("--profile", help="profile JSON: enables multi-step forms")
    f.add_argument("--steps", type=int, default=0,
                   help="advance at most N wizard pages after the first (needs --profile)")
    f.set_defaults(func=cmd_fill)
    for parser in (e, s, f):
        add_browser_flags(parser)
    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
