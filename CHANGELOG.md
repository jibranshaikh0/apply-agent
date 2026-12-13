# Changelog

## 2026-12-13 - unattended operation, phone intervention, real profile

### Added
- `src/interv/` intervention service: FastAPI queue on SQLite (WAL), sessions,
  signed expiring links, mobile dashboard, `/api` worker contract.
- Unstuck takeover engine (`src/interv/unstuck.py`) as the human rung, over a
  self-hosted relay, replacing our noVNC hand-off as the default path.
- Per-session Xvfb + x11vnc + websockify (`src/interv/display.py`) kept as fallback.
- `src/vision.py` grid solving: local Ollama by default, no API key; optional
  hosted providers. Free, on the host, off the laptop.
- Hermes/Photon notifications (`src/interv/ntfy.py`, `src/interv/hermes.py`),
  ntfy as an optional fallback, dedupe + rate limit + reminder interval.
- `docker-compose.interv.yml` stack (relay, caddy TLS, interv, worker, vision)
  plus Dockerfiles, entrypoint, Caddyfile, `.env.interv.example`.
- `src/profile.py`: materialise one address/resume variant into a flat profile.
- `--variant` on `src/run.py`; duplicate-URL guard; `--interv-url` orchestration.
- `docs/INTERVENTION.md`: deployment, phone setup, security, costs, limits.
- Tests: intervention queue/auth/expiry/resume, unstuck loop, profile variants,
  captcha ladder, stealth defaults (68 total).

### Changed
- `src/browser.py`: `--remote`, stealth launch, CDP detach, iframe form support,
  checkbox groups, captcha wired into fill and the second pass.
- Push delivery moved off-request so a slow ssh notify cannot time out a worker.
- CI: intervention tests, compose validation, service image + healthcheck.

### Fixed
- Xvfb startup race and stale X socket on a cold container.
- Chromium sandbox failure in containers (`APPLY_AGENT_NO_SANDBOX`).
- ssh argv quoting for notification titles.

### CI (follow-up)
- Base image installs the pinned service deps so `unittest discover` can import
  the intervention tests.
- Compose validation seeds the now-required relay/dashboard hostnames.
- View job checks the display stack directly (per-session Xvfb + noVNC 200)
  instead of the removed entrypoint banner.
