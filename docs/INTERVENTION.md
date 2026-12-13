# Human intervention over your phone

Applications run unattended. When one hits something only a person can pass —
a CAPTCHA, a login wall, a consent prompt — that one worker stops and asks you,
and everything else keeps running. You get a push, tap it, the **live browser**
opens, you do the one thing, and the worker notices the page itself is clear and
carries on. No terminal, no restart, no desktop.

Nothing here costs money: ntfy, FastAPI, noVNC, Xvfb, SQLite and Tailscale
Personal are all free and open source, and every published component is pinned.
No AI API is needed for the intervention path.

## How a request flows

| Step | Who | Where |
|---|---|---|
| 1 | Worker finishes the captcha ladder without a pass | `src/captcha.py` returns `solved: false` |
| 2 | Worker registers the application and its own display/session | `POST /api/apps`, `POST /api/sessions` |
| 3 | Worker opens an intervention and keeps the browser alive | `POST /api/interventions` |
| 4 | Service messages you through Hermes (photon) | `hermes send` with a deep link |
| 5 | You tap and solve in the live tab | Unstuck viewer over the self-hosted relay |
| 6 | Unstuck reports `resolved`; the worker also re-reads `captcha.cleared(page)` | `unstuck wait` |
| 7 | Worker resumes on page evidence | `POST .../resolve` |
| 8 | Dashboard shows the request resolved, application moves on | `/api/state` |

While a claim is held the worker only polls, so the two sides can never type at
once. If you close the viewer, `pagehide` releases the claim (`sendBeacon`) and
the worker resumes polling for your next tap. `Solved` resolves by hand and is
the fallback if automatic detection fails.

## What is bounded

- `INTERV_SESSION_TTL` (default 1800s) — a session's VNC link stops working and the dashboard offers a retry.
- `INTERV_INTERVENTION_TTL` (default 1800s) — the queue gives up on a request and marks it `expired`.
- `INTERV_REMIND_SECONDS` (default 600) — one reminder per open request, never a stream.
- `NTFY_MAX_PER_MINUTE` (default 20) — hard push ceiling.
- `INTERV_DISPLAYS` / `INTERV_PORTS` (30 by default, and the compose port range must match) — the hard cap on simultaneously suspended browsers. When the range is full, new sessions fail loudly instead of growing forever.
- One open intervention per application, one application per URL (`duplicate: true`), so no double notifications and no duplicate applications.

A crash loses the browser, not the queue: the record survives, the session is
`expired`, and the dashboard offers **Skip**/retry. An interrupted browser is
never assumed to be restorable.

## Deployment

> Runtime today: `hermes-vps` (GCP, `us-east4-a`, 40GB disk) runs this whole stack
> under Docker Compose. `sslip.io` hostnames point at the VM, so no domain is
> needed; 80/443 are the only public ports, everything else is loopback. The
> Anthropic-free/agent-free laptop can be closed.

Prerequisites: Docker + Compose on an always-on host (a spare Linux box or Mac),
and a Tailscale account on the Personal plan (free, up to 3 users / 100 devices).

```bash
# 1. host networking: install Tailscale on the HOST and log in
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up --ssh=false

# 2. project
git clone <this repo> apply-agent && cd apply-agent
cp answers/profile.template.json answers/profile.json   # fill it in
cp .env.interv.example .env
python3 -c "import secrets;print(secrets.token_urlsafe(32))"   # paste into INTERV_TOKEN
# set INTERV_PUBLIC_URL after step 3, e.g. http://box.tailnet-xyz.ts.net:8080

# 3. build and start (--profile worker also brings up the browser worker)
# profile vision: local CPU model for grid CAPTCHAs (one-time ~3GB pull)
docker compose -f docker-compose.interv.yml --profile worker --profile vision up -d --build
# on a host without compose: docker-compose -f docker-compose.interv.yml ...

# 4. verify from the host
curl -s localhost:8080/healthz
```

Then open `http://<host>.<tailnet>.ts.net:8080/?k=<token>` once on the phone. The
link token is signed and expires (`INTERV_LINK_TTL`, 12h default); after the
first tap the page keeps a cookie, so the plain URL works until it lapses.

`docker compose` (v2) or `docker-compose` both work; on a box without the
Compose plugin use `docker-compose`.

Run an application (from the worker container, so it gets a display):

```bash
docker compose -f docker-compose.interv.yml --profile worker exec worker \
  python src/run.py https://boards.greenhouse.io/acme/jobs/123 \
  --profile answers/profile.json --out out/acme \
  --headful --interv-url http://interv:8080 \
  --company Acme --job-title "SWE Intern" --portal Greenhouse
```

Without `--interv-url` (or `INTERV_URL`) everything still works exactly as
before: no service, no queue, the old blocking handoff.

### Ports

- `8080` — dashboard/API. Published on the host; reachable over the tailnet, not the internet.
- `6100-6129` — one noVNC bridge per live session.

Tailscale puts the host on your private network and nothing on the public
internet. Want TLS and identity headers too? `tailscale serve --bg 8080` and set
`INTERV_BIND=127.0.0.1`.

### Optional tailscale sidecar

`.env.interv.example` has `TS_AUTHKEY` for hosts where you cannot install
Tailscale directly. The sidecar is not in the compose file by default because
it cannot see the host's published ports; with it, use
`--network host` or publish through the sidecar. A host install is simpler and is
the recommended path.

### Headscale (fully open source, self-hosted control plane)

Tailscale Personal is free but the control plane is proprietary. For a fully
FOSS stack, replace `tailscale up` with:

```bash
headscale users create home
headscale preauthkeys create --user home --expiration 1h
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up --login-server https://headscale.example --authkey <key>
```

Point clients at the Headscale server too (`tailscale up --login-server ...` on
the phone via the Tailscale app's alternate server setting). Everything else in
this repo is unchanged.

### Why not keep the Cloudflare tunnel?

`scripts/view.sh` still exists and still builds the worker image. Quick tunnels are
random URLs with no auth: fine for development, fragile as a default. They now
refuse to be the only gate — use them only with `INTERV_TOKEN` and session
TTLs, and prefer Tailscale for daily use.

## The takeover engine and its relay

The human path is [Unstuck](https://github.com/velmlabs/unstuck) (Apache-2.0 SDK,
AGPL relay): it attaches to the agent's tab over CDP, hands it to you behind a
single-use end-to-end-encrypted link, locks the page to its own site, and reports
`resolved` / `cancelled` / `timed_out`. `src/interv/unstuck.py` drives its bundled
engine; the ladder calls it before falling back to our own noVNC session.

The relay is self-hosted in this compose file (`relay`, `ghcr.io/velmlabs/unstuck-relay`,
loopback only) behind Caddy with automatic Let's Encrypt TLS, because Unstuck's
viewer needs `https://`. Two hostnames are involved, both set in `.env`:

- `RELAY_HOST` — the viewer, e.g. `relay-34-186-69-106.sslip.io` (`sslip.io` maps the
  embedded IP, so no domain purchase is needed; use your own DNS if you have it).
- `DASH_HOST` — the dashboard.

`UNSTUCK_RELAY_URL` (wss://) and `UNSTUCK_AGENT_KEY` point the engine at your relay.
Agent keys are comma-separated in `UNSTUCK_AGENT_KEYS`; add one per agent, rotate by
replacing it. `UNSTUCK_API_KEY` (Unstuck Cloud) is unnecessary with a relay and is
ignored when `UNSTUCK_RELAY_URL` is set.

Only 80/443 are open on the host; the relay is the only thing a phone talks to
besides the dashboard. Both are reachable from the internet by design — the relay
forwards bytes it cannot read, and the dashboard needs the signed link.

## Grid CAPTCHA vision (free, on the host)

The `vision` profile runs Ollama on the always-on box with `qwen2.5vl:3b` and the
`vision-model` one-shot pulls it. The worker is pointed at it by default
(`VISION_BASE_URL=http://vision:11434/v1`), so nothing depends on your laptop.

- No key, no quota, no external API. Roughly 4GB RAM while a grid is being
  solved; it idles out after 10 minutes (`OLLAMA_KEEP_ALIVE`).
- No GPU needed. If the host has one, add `--gpus all` to the `vision` service.
- Point `VISION_BASE_URL` elsewhere (another Ollama box, LM Studio, a hosted
  endpoint with `VISION_API_KEY`) and leave the profile off.
- A wrong answer costs one retry round (`vision.MAX_ROUNDS`), then the human.
  If the model is missing or slow, the ladder simply skips to the human.

## Notifications through Hermes

Hermes already talks to you on Photon, so it sends the link — no app, no relay,
no account. Delivery is the `hermes send` CLI, which reuses your gateway
credentials and needs no LLM, no loop and no running gateway:

```bash
hermes send -t photon -s "Application requires attention" --quiet <<'MSG'
Contoso - SWE Intern (Workday)
Reason: CAPTCHA verification
Waiting 4m. Tap to open the live session.
http://box.tailnet.ts.net:8080/s/<session>?t=<signed>
MSG
```

Configuration (`.env`):

- `HERMES_TARGET=photon` — channel to deliver to (`telegram`, `signal`, `matrix` also work).
- `HERMES_SSH=me@vps` — when Hermes lives on the VPS instead of the worker host. Compose mounts `$HOME/.ssh` read-only for this; `BatchMode` means a passphrase-less key is required.
- `HERMES_CMD=...` — full override, body on stdin (e.g. `docker exec hermes hermes send -t photon`).

The container therefore needs either the `hermes` CLI on its PATH or the SSH key
to the box that has it. Confirm the channel once before relying on it:

```bash
HERMES_SSH=me@vps ./scripts/notify-test.sh
```

Photon is configured on the VPS, not in the container or this checkout, so the
SSH form is the one to use unless you also wire the channel into the worker host. A failed send is logged and retried by the reminder
interval; it never blocks the queue, and the dashboard always shows the truth.

### ntfy fallback (optional)

`--profile ntfy` starts a local ntfy container and `NTFY_URL`/`NTFY_TOPIC` turn
it on — used only when `HERMES_*` is unset. **iOS needs an upstream relay** for
ntfy (`NTFY_UPSTREAM_BASE_URL=https://ntfy.sh` plus an ntfy.sh token), which is
why it is no longer the default.

## Phone setup

**iPhone**

1. Install Tailscale, log in to the same tailnet, leave the VPN on.
2. Hermes notifications arrive in Photon as usual — tap the link.
3. Optionally open the dashboard link once and add it to the Home Screen.

**Android** — identical; Chrome → menu → *Add to Home screen* for the dashboard.

In the viewer: pinch to zoom, drag to scroll, tap the field to raise the
keyboard, rotate for landscape, `Reconnect` if the socket drops (it also
auto-reconnects). The viewer is full-bleed with a three-button bar so a captcha
takes seconds.

## Security

- Nothing is published to the internet; the tailnet is the boundary. LAN exposure exists only if a host firewall is off.
- `/api/*` worker calls need `Authorization: Bearer $INTERV_TOKEN`; `/api/state` and the human actions need a signed dashboard link or the cookie it sets.
- Link tokens are HMAC-SHA256 over `scope|expiry`, constant-time compared, and die on their own. Session viewers additionally require a live session.
- VNC itself is password protected per session (`x11vnc -rfbauth`) and bound to `localhost` inside the container; only websockify is exposed.
- Cookies and credentials live in the `chrome-profile` volume, never in the image or in notifications. `.env` and `answers/profile.json` stay gitignored.
- No debugging port is published (Chrome runs without `--remote-debugging-port`).
- Gaps: no per-user accounts (one shared secret, one human), no TLS unless you add `tailscale serve`, and the dashboard is not CSRF-tokenprotected beyond the SameSite=Lax cookie.

## Cost

Zero mandatory recurring cost self-hosted: ntfy, FastAPI, noVNC, Xvfb, SQLite,
Docker are all free; Tailscale Personal is free for this use. The only optional external service
is the free `ntfy.sh` relay, and only if you choose the ntfy fallback. Grid-CAPTCHA vision runs
locally in the compose stack (profile `vision`, Ollama + `qwen2.5vl:3b`), so no
API key and no laptop are needed.

## Troubleshooting

- `no free display/port` — 30 sessions are suspended; close some, raise `INTERV_DISPLAYS`/`INTERV_PORTS` and publish the matching range, or lower concurrency.
- Viewer shows a black screen — check `docker compose logs worker`; Xvfb/x11vnc push their logs to `/tmp/apply-agent-*` inside the container.
- `Refused to connect` in noVNC — the port is not published or the phone is not on the tailnet.
- No notification — `HERMES_TARGET` unset, `hermes` not on the container PATH, or the SSH key/known_hosts is missing. Test with `docker compose exec interv hermes send -t photon "test"`.
- ntfy fallback silent on iOS — `NTFY_UPSTREAM_*` unset or the ntfy.sh token expired.
- Requests pile up as `expired` — session TTL is shorter than you need; raise `INTERV_SESSION_TTL`.
- `duplicate: already tracked` — that URL is already open or awaiting review; retry only after a `failed`/`skipped` state.

## Verified vs unverified

Verified by tests (`tests/test_interv.py`, 21 cases): queue dedupe, claim/release, resolution, expiry sweep, duplicate application detection, state validation, auth scoping/expiry, worker bearer enforcement, human endpoints locked, cookie hand-back, viewer auth and 410 on expired sessions, push content, no double push, automatic resume on page evidence, and no resume while the page is still blocked. Also verified live: remote form fill and second pass, captcha detection/click, iframe forms (see the main README), and the Hermes transport (real `hermes send` invocation with body + link, plus ssh/override forms).

Unverified here: delivery to a live Photon channel from the VPS, a real Tailscale or Headscale tailnet, and grid accuracy of
`qwen2.5vl:3b` on live challenges (wiring verified only), an actual iPhone/Android
push, noVNC touch behaviour on a physical phone, and the Xvfb/x11vnc/websockify
trio under load — all need the host, so they are exercised by the compose smoke
test and by you on first deploy. `docker` is not installed on this machine, so
the images were built only in CI.
