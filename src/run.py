#!/usr/bin/env python3
"""One-command application run: open -> verify human -> extract -> plan -> fill
-> verify -> stop before submit.

`browser.py` is the layer; this is the orchestration the agent calls per
application. It chains the same functions and writes every artefact into one
output directory so the agent has a single thing to read and present:

  <out>/fields.json      what the page actually offered
  <out>/fill-plan.json   label -> answer resolution (with coverage report)
  <out>/review.json      what was typed vs what the page kept, stop_before_submit
  <out>/page.png         screenshot of the filled form for the human

Human-verification widgets are handled by `captcha.py`'s ladder. When the ladder
runs out, the run does not die and does not stall the machine: with
`--interv-url` it registers the session, asks the intervention service for help,
and polls until the page itself says the check is gone, then resumes on its own.
Every other worker keeps going meanwhile, because each session owns its own
display, browser and port.

Usage:
    python src/run.py <url> --profile answers/profile.json --out out/acme \
        --headful --interv-url http://127.0.0.1:8080 --company Acme --job-title SWE

Exit codes: 0 filled and verified, 1 mismatches/errors, 2 human verification
still open, 3 no form found, 4 duplicate application.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import browser  # noqa: E402
import captcha  # noqa: E402
import fill  # noqa: E402
import profile as profile_mod  # noqa: E402
import stealth  # noqa: E402
from interv import client, display, unstuck  # noqa: E402

POLL_SECONDS = 2.0
UNSTUCK_WAIT = 45  # seconds per poll; `wait` caps at 120


class Run:
    """Everything the service needs to know about this application."""

    def __init__(self, args, opts):
        self.args, self.opts = args, opts
        self.service = client.Service(args.interv_url) if args.interv_url else None
        self.app_id = None
        self.session = None
        self.session_id = None
        self.item_id = None  # the open request, while one exists
        # A takeover engine needs a CDP endpoint on the page it will hand over.
        if unstuck.available() and not opts.cdp:
            opts.cdp_port = _free_port()

    def start(self) -> int | None:
        """Register the application and its own display. Returns an exit code to
        stop early, or None to carry on."""
        if not self.service:
            return None
        registered = self.service.register_app(self.args.url, self.args.company,
                                               self.args.job_title, self.args.portal, self.args.out)
        if registered is None:
            print("intervention service unreachable - continuing without it", file=sys.stderr)
            self.service = None
            return None
        self.app_id = registered["app"]["id"]
        if registered.get("duplicate") and not self.args.refill:
            print(f"duplicate: already tracked as {self.app_id}", file=sys.stderr)
            return 4
        if self.opts.headful:
            try:
                self.session = display.start()
            except RuntimeError as e:
                print(f"no virtual display ({e}) - falling back to headless", file=sys.stderr)
                self.opts.headful = False
        if self.session:
            os.environ["DISPLAY"] = self.session.display
            opened = self.service.open_session(self.app_id, self.session.port,
                                               self.session.password, self.session.display)
            if opened:
                self.session_id = opened["id"]
        return None

    def finish(self, status: str, note: str | None = None) -> None:
        if not self.service or not self.app_id:
            return
        # A run that ends with nobody having answered must not leave a dead
        # request pointing at a closed session.
        if self.item_id and status != "awaiting":
            self.service.resolve(self.item_id, f"closed:{status}")
            self.item_id = None
        self.service.set_status(self.app_id, status, note)
        if self.session_id:
            self.service.close_session(self.session_id)

    def stop_display(self) -> None:
        if self.session:
            self.session.stop()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def ensure_cleared(page, opts, run: Run) -> dict:
    """Clear a challenge, escalating to a human through the service if needed.

    Never touches the page while somebody holds the intervention, and resumes on
    its own as soon as the page itself reads as cleared.
    """
    report = captcha.resolve(page, mode=opts.handoff, timeout=opts.captcha_timeout,
                             shot_path=opts.screenshot(), human_timeout=0)
    if report.get("solved"):
        return report
    external = takeover(page, opts, run, report)
    if external is not None:
        return external
    if not run.service or not run.session_id:
        return report
    item = run.service.ask(run.app_id, run.session_id, ",".join(report.get("kinds") or []) or "other")
    if not item:
        return report
    run.item_id = item["id"]
    deadline = time.monotonic() + opts.handoff_timeout
    print(f"[interv] waiting on a human for {item['id']} "
          f"(reason: {item['reason']}); page stays live", file=sys.stderr, flush=True)
    while time.monotonic() < deadline:
        page.wait_for_timeout(POLL_SECONDS * 1000)
        state = run.service.poll(item["id"]) or {}
        if captcha.cleared(page):
            run.service.resolve(item["id"], "auto")
            run.item_id = None
            print("[interv] cleared - resuming", file=sys.stderr, flush=True)
            report["solved"] = True
            report["how"] = "human"
            return report
        if state.get("status") in ("expired", "cancelled"):
            print(f"[interv] intervention {state['status']}", file=sys.stderr, flush=True)
            return report
    print("[interv] timed out waiting for the human", file=sys.stderr, flush=True)
    return report


def takeover(page, opts, run: Run, report: dict) -> dict | None:
    """Hand the tab to a person through Unstuck. None when it is not usable."""
    if not opts.cdp_port or not unstuck.available():
        return None
    cdp = f"http://127.0.0.1:{opts.cdp_port}"
    reason = ",".join(report.get("kinds") or []) or "human verification"
    page_url = getattr(page, "url", "") or ""
    if unstuck.check(cdp, page_url) != unstuck.CHECK_FOUND:
        return None
    code, data = unstuck.rescue(cdp, page_url, reason, int(opts.handoff_timeout))
    request_id, link = data.get("id"), data.get("link")
    if code not in (unstuck.HUMAN_NEEDED, unstuck.WAITING) or not request_id:
        print(f"[unstuck] rescue failed: {data.get('error') or data.get('status') or code}", file=sys.stderr)
        return None
    if link:
        print(f"[unstuck] open to solve: {link}", file=sys.stderr, flush=True)
    if run.service and run.session_id:
        item = run.service.ask(run.app_id, run.session_id, reason, external_url=link)
        if item:
            run.item_id = item["id"]
    deadline = time.monotonic() + opts.handoff_timeout
    while time.monotonic() < deadline:
        code, data = unstuck.wait(request_id, min(UNSTUCK_WAIT, int(max(5, deadline - time.monotonic()))))
        status = data.get("status")
        if code == unstuck.CLEAR or status == "resolved":
            if run.service and run.item_id:
                run.service.resolve(run.item_id, "unstuck")
                run.item_id = None
            print("[unstuck] resolved - resuming", file=sys.stderr, flush=True)
            report.update(solved=True, how="unstuck")
            return report
        if code != unstuck.WAITING and status != "waiting":
            print(f"[unstuck] {status or 'failed'} - falling back", file=sys.stderr, flush=True)
            break
    unstuck.cancel(request_id)
    if run.service and run.item_id:
        run.service.resolve(run.item_id, "unstuck_timeout")
        run.item_id = None
    report.update(solved=bool(captcha.cleared(page)), how="unstuck")
    return report


def run(args) -> int:
    opts = browser.options_from(args)
    opts.remote = True  # an application run is always against a live form
    os.makedirs(args.out, exist_ok=True)
    shot = os.path.join(args.out, "page.png")
    if args.variant:
        # the source profile carries address/resume pairs; pick one per posting
        source = os.environ.get("APPLY_PROFILE_SOURCE", args.profile_source)
        with open(source) as f:
            resolved = profile_mod.materialize(json.load(f), args.variant,
                                               os.path.dirname(os.path.abspath(source)))
        args.profile = os.path.join(args.out, "profile.json")
        write(args.profile, resolved)
        print(f"variant {args.variant} -> {args.profile}", file=sys.stderr)
        profile = fill.load_profile(args.profile)
    else:
        profile = fill.load_profile(args.profile)
    job = Run(args, opts)
    early = job.start()
    if early is not None:
        return early
    result = {"url": args.url, "stop_before_submit": True, "variant": args.variant,
              "app_id": job.app_id, "company": args.company, "job_title": args.job_title}

    with stealth.playwright() as pw:
        b, page = browser.open_page(pw, args.url, opts)
        try:
            result["captcha"] = {"before_fill": ensure_cleared(page, opts, job)}
            fields = browser.extract_fields(page)
            result["fields"] = len(fields)
            if not fields:
                page.screenshot(path=shot)
                print("no form fields found (login wall, framing, or wrong URL?)", file=sys.stderr)
                job.finish("failed", "no form found")
                return exit_with(result, args, 3)

            plan = fill.build_fill_plan(fields, profile, use_model=not args.no_model)
            write(os.path.join(args.out, "fields.json"), fields)
            write(os.path.join(args.out, "fill-plan.json"), plan)
            result["coverage"] = plan["coverage"]

            by_id = {f["id"]: f for f in fields}
            applied, errors = [], []
            for item in plan["fills"]:
                field = by_id.get(item["field_id"])
                if field is None:
                    continue
                try:
                    browser.apply_fill(page, field, item["value"])
                    applied.append(item)
                except browser.guard.SubmitBlocked:
                    raise
                except Exception as e:  # noqa: BLE001 - second pass reports it
                    errors.append({"field_id": item["field_id"], "error": str(e)})

            # Multi-step portals (iCIMS, Workday) hide the real form behind an
            # advance button and re-arm a challenge on each step.
            steps = 0
            stalled = 0
            for _ in range(args.steps):
                nxt = None
                for _try in range(6):
                    nxt = browser._next_step(page)
                    if nxt is not None:
                        break
                    page.wait_for_timeout(500)
                if nxt is None:
                    break
                before = set(by_id)
                try:
                    nxt.click()
                    page.wait_for_load_state("domcontentloaded", timeout=30000)
                except Exception as e:  # noqa: BLE001
                    errors.append({"field_id": None, "error": f"step {steps + 1}: {e}"})
                    break
                deadline = time.time() + opts.handoff_timeout
                report = ensure_cleared(page, opts, job)
                while not report.get("solved") and time.time() < deadline:
                    page.wait_for_timeout(2000)
                    report = ensure_cleared(page, opts, job)
                for _try in range(10):
                    page.wait_for_timeout(500)
                    fields = browser.extract_fields(page)
                    by_id = {f["id"]: f for f in fields}
                    if set(by_id) != before:
                        break
                stalled = stalled + 1 if set(by_id) == before else 0
                steps += 1 if set(by_id) != before else 0
                step_plan = fill.build_fill_plan(fields, profile, use_model=not args.no_model)
                for item in step_plan["fills"]:
                    field = by_id.get(item["field_id"])
                    if field is None:
                        continue
                    try:
                        browser.apply_fill(page, field, item["value"])
                        applied.append(item)
                    except browser.guard.SubmitBlocked:
                        raise
                    except Exception as e:  # noqa: BLE001
                        errors.append({"field_id": item["field_id"], "error": str(e)})
                result["coverage"] = step_plan["coverage"]
                result["unmapped"] = step_plan["unmapped"]
                result["missing_answers"] = step_plan["missing_answers"]
                write(os.path.join(args.out, "fill-plan.json"), step_plan)
                if stalled >= 3:
                    errors.append({"field_id": None, "error": "wizard did not advance"})
                    break
            result["steps"] = steps

            # Filling re-arms the widget; clear it before re-reading.
            result["captcha"]["after_fill"] = ensure_cleared(page, opts, job)

            now = browser.reread(page, list(by_id.values()))
            checked = {"fills": [{**i, "value": os.path.basename(str(i["value"])) if by_id[i["field_id"]]["type"] == "file"
                                  else i["value"]} for i in plan["fills"]]}
            for i in checked["fills"]:
                fid = i["field_id"]
                if by_id[fid]["type"] in ("select", "radio", "checkbox") and now[fid].lower() == str(i["value"]).strip().lower():
                    now[fid] = str(i["value"]).strip()

            result["fills_applied"] = applied
            result["errors"] = errors
            result["mismatches"] = fill.verify_filled(now, checked)
            result["unmapped"] = plan["unmapped"]
            result["missing_answers"] = plan["missing_answers"]
            page.screenshot(path=shot, full_page=True)
            code = 1 if errors or result["mismatches"] else 0
            if not result["captcha"]["after_fill"].get("solved", True):
                code = 2
            job.finish({0: "review", 1: "review", 2: "awaiting"}[code],
                       "filled" if code == 0 else "filled with warnings")
            return exit_with(result, args, code)
        finally:
            if args.keep_open:
                print(f"leaving the browser open {args.keep_open:.0f}s so the form can be "
                      f"reviewed and submitted", file=sys.stderr, flush=True)
                page.wait_for_timeout(args.keep_open * 1000)
            browser.shutdown(b, opts)
            job.stop_display()
            job.finish("failed", "run crashed") if sys.exc_info()[0] else None


def exit_with(result: dict, args, code: int) -> int:
    write(os.path.join(args.out, "review.json"), result)
    c, cap = result.get("coverage") or {}, result.get("captcha") or {}
    if c:
        print(f"coverage: {c['resolved_in_code']}/{c['total_fields']} in code, "
              f"{c['resolved_by_model']} by model, {c['needs_human_answer']} missing answers, "
              f"{c['needs_human_mapping']} unmapped (human to-do)", file=sys.stderr)
    print(f"applied {len(result.get('fills_applied', []))}, {len(result.get('errors', []))} errors, "
          f"{len(result.get('mismatches', []))} mismatches; "
          f"captcha before={cap.get('before_fill', {}).get('solved')} "
          f"after={cap.get('after_fill', {}).get('solved')}", file=sys.stderr)
    verdict = {0: "READY for review (NOT submitted)",
               1: "filled with problems - fix and re-verify",
               2: "human verification still open",
               3: "no form found",
               4: "already applied"}[code]
    print(f"{verdict} - artefacts in {args.out}", file=sys.stderr)
    return code


def write(path: str, data) -> None:
    with open(path, "w") as f:
        json.dump(data, f, indent=2)


def main() -> int:
    p = argparse.ArgumentParser(description="Run one application end to end; never submit.")
    p.add_argument("url")
    p.add_argument("--out", required=True, help="artefact directory for this application")
    p.add_argument("--profile", default="answers/profile.json")
    p.add_argument("--profile-source", default="answers/profile.source.json",
                   help="kit-style profile with address/resume variants")
    p.add_argument("--variant", help="which address/resume pair to use, e.g. potomac or princeton")
    p.add_argument("--captcha-timeout", type=float, default=240.0,
                   help="seconds per automated captcha rung (CPU vision is slow)")
    p.add_argument("--refill", action="store_true",
                   help="fill again even when the service already tracks this posting")
    p.add_argument("--steps", type=int, default=3,
                   help="advance at most N wizard pages (0 = single page)")
    p.add_argument("--no-model", action="store_true", help="code mapping only, no OpenAI fallback")
    p.add_argument("--keep-open", type=float, default=0.0,
                   help="seconds to leave the window open for human review")
    p.add_argument("--interv-url", default=os.environ.get("INTERV_URL"),
                   help="intervention service base URL (default $INTERV_URL)")
    p.add_argument("--company", help="company name for the dashboard and notification")
    p.add_argument("--job-title", help="job title for the dashboard and notification")
    p.add_argument("--portal", help="application portal, e.g. Greenhouse/Workday")
    browser.add_browser_flags(p)
    args = p.parse_args()
    try:
        return run(args)
    except browser.guard.SubmitBlocked as e:
        print(f"SubmitBlocked: {e}", file=sys.stderr)
        return 1
    except ImportError:
        print("playwright not installed: pip install playwright && playwright install chromium",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
