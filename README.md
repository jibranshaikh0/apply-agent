# apply-agent

An agentic workflow for applying to US new-grad / intern software roles at
volume, with a human clicking the final submit button.

- **Roles source:** [Job Alerts by Herakraft](https://recruiting.herakraft.co) -
  open intern/new-grad roles polled from employers' own career sites
  (Workday, Greenhouse, Ashby, Lever, ...). Keyless free REST API plus an MCP
  server.
- **Filling:** applicant facts are written once in `answers/profile.json`;
  form labels are mapped to answers **in code**; an OpenAI model is only the
  fallback classifier for unmapped labels and can never invent data.
- **Safety:** a mandatory second pass re-reads every filled field, and a
  code-enforced guard stops the agent before any final submit.

## Setup

Requires Python 3.10+ (stdlib only for search and fill; the intervention
service adds `fastapi` and `uvicorn`, see `requirements-interv.txt`).

```bash
cp answers/profile.template.json answers/profile.json
# fill in answers/profile.json - it is gitignored and must never be committed
export OPENAI_API_KEY=...   # only used for unmapped-label classification
```

Optional, for Claude Code: the repo ships `.mcp.json` pointing at the Job
Alerts MCP server (`https://recruiting.herakraft.co/mcp`), so role search is
also available as MCP tools (`search_roles`, `get_role`, `list_tracks`, ...).

## Docker

Everything runs in one image (stdlib app plus Playwright/Chromium for the browser layer); no secrets or applicant data are
baked in. Build once:

```bash
docker build -t apply-agent .
```

Search roles (writes into a mounted `./out`):

```bash
mkdir -p out
docker run --rm -v "$PWD/out:/app/out" apply-agent \
  src/roles.py --level new-grad --track swe --grad 2027 --limit 60 --out out/shortlist.json
```

Build a fill plan. `answers/profile.json` (gitignored) is bind-mounted at
runtime and the OpenAI key passes through the environment - neither is in
the image:

```bash
docker run --rm \
  -v "$PWD/answers/profile.json:/app/answers/profile.json:ro" \
  -v "$PWD/fields.json:/app/fields.json:ro" \
  -v "$PWD/out:/app/out" \
  -e OPENAI_API_KEY \
  apply-agent src/fill.py fields.json \
    --profile answers/profile.json --out out/fill-plan.json
```

With no key mounted, run `--no-model` for code-only mapping. The
stop-before-submit guard and the second-pass verify behave exactly as
outside the container. CI (`.github/workflows/docker.yml`) rebuilds the
image on every push and runs the unit tests plus guard and fill smoke
checks inside it.

## Usage

Search roles (2027 new-grad SWE example):

```bash
python src/roles.py --level new-grad --track swe --grad 2027 --limit 60 --out shortlist.json
```

A second, keyless source is the public Jobright category pages (no login,
no cookies; reads the server-rendered listings, throttled, newest first):

```bash
python src/jobright_public.py --days 14 --pages 8 --out jobright_public.json
```

Fill an application form: the agent dumps the page's form fields to JSON, then

```bash
python src/fill.py fields.json --profile answers/profile.json --out fill-plan.json
```

`fill.py` resolves every field to a value (code mapping first, OpenAI
fallback second), and lists fields it could not map so a human can answer
them. After filling, the agent re-reads the page and calls
`verify_filled()` for the mandatory second pass.

## Browser layer

`src/browser.py` drives Chromium via Playwright (`pip install playwright &&
playwright install chromium`; the Docker image already has both). By default it
opens `localhost`, `127.0.0.1` or `file://` pages only and aborts every
non-local sub-request, which is what the synthetic fixtures in
`tests/fixtures/` need. `--remote` drops that restriction and turns on the
stealth launch and the human-verification ladder.

```bash
python src/browser.py extract file://$PWD/tests/fixtures/greenhouse.html --out fields.json
python src/fill.py fields.json --profile answers/profile.json --no-model --out fill-plan.json
python src/browser.py fill https://boards.greenhouse.io/acme/jobs/123 \
  --remote --headful --plan fill-plan.json --out review.json
```

`fill` applies the plan, re-reads every field for the second pass, and
writes `review.json` with `stop_before_submit: true`. Every action goes
through `guard.assert_not_submit()`, so the run ends with the form filled
and never submitted. CI runs this end to end inside the image.

## One command per application

`src/run.py` is the whole pipeline - open, clear any human check, extract,
plan, fill, verify, stop - and writes everything into one directory for review.
Fields inside form iframes (Workday) are picked up too.

```bash
python src/run.py https://boards.greenhouse.io/acme/jobs/123 \
  --out out/acme --variant potomac \
  --headful --profile-dir ~/.apply-agent/chrome --keep-open 900
```

`--variant potomac|princeton` picks one address/resume pair from the reviewed
profile source (`answers/profile.source.json`, gitignored) and materialises a flat
profile for that application only; `src/profile.py` does the same on its own.
Without a variant, `--profile answers/profile.json` is used as before.

Exit codes: `0` filled and verified, `1` problems to fix, `2` human check still
open, `3` no form found. `--profile-dir` keeps cookies and logins between runs;
`--cdp http://localhost:9222` attaches to a Chrome you already have open
instead of launching one.

## Getting past CAPTCHA and bot checks

Two halves, both free and offline.

**Not being challenged.** `src/stealth.py` launches through
[patchright](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python) when it
is installed, otherwise Playwright with a stealth init script (webdriver,
plugins, mimeTypes, permissions, WebGL vendor, the CDP `srcdoc` leak), with the
automation flag off and a persistent profile. Best raw browser:
[Camoufox](https://github.com/daijro/camoufox) via `--executable`.

**Clearing a check that still appears.** `src/captcha.py` walks a ladder,
cheapest first, and stops at the first rung that works:

1. wait - most widgets green themselves once the bot tells are gone;
2. one trusted click on the checkbox (reCAPTCHA v2, hCaptcha, Turnstile,
   press-and-hold on DataDome/PerimeterX), including inside closed shadow roots;
3. the image grid, solved by a local vision model in the compose stack
   (`--profile vision`: Ollama + `qwen2.5vl:3b`, no key, no quota, runs on the
   always-on host; any OpenAI-compatible server via `VISION_BASE_URL`) -
   [hcaptcha-challenger](https://github.com/QIN2DIM/hcaptcha-challenger) and
   [captcha-recognizer](https://github.com/AndreyGermanov/captcha-recognizer)
   are the same idea with local YOLO models;
4. reCAPTCHA's audio clip, transcribed locally with
   [faster-whisper](https://github.com/SYSTRAN/faster-whisper) or
   [openai-whisper](https://github.com/openai/whisper) (`pip install
   faster-whisper`, or build the view image with `--build-arg WITH_AUDIO=1`);
5. a human, through a self-hosted [Unstuck](https://github.com/velmlabs/unstuck)
   takeover: the live tab, over an encrypted single-use link, delivered to your
   phone. Never fails.

### Intervention when the ladder runs out

Unattended runs still need a way out, so step 5 is asynchronous: the worker
registers itself, asks an intervention service for help, pushes a notification
to the phone, and polls until the page itself reads as clear. Every other
application keeps running. Nothing public is exposed — access is tailnet-only.

```bash
docker compose -f docker-compose.interv.yml --profile worker --profile vision up -d --build
docker compose -f docker-compose.interv.yml --profile worker exec worker \
  python src/run.py <application-url> --out out/<name> --headful \
  --interv-url http://interv:8080 --company Acme --job-title "SWE Intern"
```

The stack runs on an always-on host (`hermes-vps` today), so the laptop can be
closed. Notifications go out through Hermes (`hermes send` to Photon), so a request lands
on the channel you already read. Per session: its own Xvfb display, its own x11vnc password, its own websockify
port, a noVNC mobile viewer, a signed expiring link, and an SQLite queue that
survives a crash. Dashboard at `/` on port 8080; `--interv-url` absent keeps the
old blocking behaviour. Setup, phone instructions, security and limits:
[docs/INTERVENTION.md](docs/INTERVENTION.md).

### Known limits

- Sites behind an unfinished ATS login wall need `--profile-dir` plus one manual
  login, or `--cdp` against your own browser.
- Arkose FunCaptcha and the rare reCAPTCHA "liveness" check go straight to the
  human rung; nothing local classifies them well.
- Grid accuracy depends on the vision model; a wrong answer costs one retry
  round (`vision.MAX_ROUNDS`), then the human.
- An intervention cannot resurrect a dead browser: if Chrome dies while you are
  away the session expires and the application is retried, not resumed.

## The stop-before-submit guarantee

`src/guard.py` pattern-matches final-submission phrasing ("submit", "send
application", "confirm and apply", ...) and raises `SubmitBlocked` on any
action targeting such an element. The workflow ends with the form **filled
and not submitted**. A human reviews and clicks the button. This is enforced
in code, not just in the prompt.

## Layout

```
CLAUDE.md                     agent rules: karpathy guidelines + workflow tactics
.mcp.json                     Job Alerts MCP server for Claude Code
answers/profile.template.json copy to answers/profile.json (gitignored)
src/roles.py                  search the Herakraft Job Alerts API
src/jobright_public.py        scrape public Jobright category pages (no login)
src/mapping.py                form-label -> answer-key mapping, pure code
src/guard.py                  stop-before-submit enforcement
src/fill.py                   fill plan + OpenAI fallback + second-pass verify
src/run.py                    one-command application run, all artefacts in one dir
src/stealth.py                launch flags + webdriver/plugin/WebGL patches
src/captcha.py                detect widgets, click, grid, audio, hand off
src/vision.py                 optional vision model for image-grid challenges
src/interv/api.py             intervention service: queue, push, viewer, dashboard
src/interv/db.py              SQLite (WAL) queue, sessions, application states
src/interv/display.py         per-session Xvfb + x11vnc + websockify
src/interv/ntfy.py            push notifications, dedupe, rate limit
src/interv/auth.py            bearer + signed expiring link tokens
docker/view.Dockerfile        worker image: headful Chrome + noVNC + X stack
docker-compose.interv.yml     deployable stack (worker, service, ntfy)
docs/INTERVENTION.md          deployment, phone setup, security, troubleshooting
docs/HERMES.md                skill text so the Hermes agent can run postings itself
scripts/view.sh               quick local run with an ad-hoc tunnel (dev only)
scripts/notify-test.sh        one-shot check that the Hermes channel delivers
```

## Form-label coverage

`src/label_table.py` holds 4,500+ real ATS form-label variants (Workday,
Greenhouse, Ashby, Lever, SmartRecruiters, Oracle/Taleo, iCIMS, Jibe) mapped
to profile keys. It is generated systematically: per-question base phrases
crossed with realistic phrasing patterns, all verified unique and mapping to
valid profile keys by `tests/test_label_table.py`. Seed phrases adapted from
the MIT-licensed [FormFilla](https://github.com/AhmadHassan-BTed/FormFilla)
dictionary (`src/shared/dictionary/rules.json`).

Resolution order on every form: (1) label table / code patterns - zero model
spend, (2) OpenAI fallback on the cheapest model for unseen labels only,
(3) human to-do for anything still unmapped. Each run prints a coverage
report (code vs model vs human) so model usage can be watched trending to
zero as the table grows.

