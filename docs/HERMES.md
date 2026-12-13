# Handing a posting to the Hermes agent

This is the section appended to `~/.hermes/skills/job-apply/SKILL.md` on the host,
so the agent already knows the command, the variant rule and the review flow.
Docs only; the live copy is in the skill.

## Live fills: the apply-agent worker (replaces manual Playwright driving)

The repo at `~/apply-agent` is now the fill engine, running as a service on this
box. It fills, verifies, and stops before submit; a CAPTCHA brings a person in on
the phone by itself. Do **not** drive live portals by hand any more, and do not
re-implement the CAPTCHA gate.

```bash
cd ~/apply-agent
docker compose -f docker-compose.interv.yml exec -T \
  -e UNSTUCK_AGENT_NAME=apply-agent worker \
  python src/run.py "<posting-url>" --out out/<company>-<yyyy-mm-dd> \
  --variant <potomac|princeton> --no-model \
  --headful --interv-url http://interv:8080 \
  --company "<Company>" --job-title "<Title>" --portal <Greenhouse|Ashby|Workday|Lever>
```

- **Variant is required, no default:** `potomac` for DMV/East Coast postings,
  `princeton` for Texas/South-West, otherwise ask Jibran before filling. The
  variant supplies address, ZIP and the matching resume PDF.
- `--no-model` keeps label mapping code-only (the 4.5k-entry table); drop it only
  if coverage shows unmapped labels worth a model pass.
- Exit codes: `0` filled and verified, `1` mismatches/errors, `2` a human check is
  still open, `3` no form found, `4` duplicate (already tracked).
- Artefacts in `out/<dir>/`: `review.json` (fills, mismatches, coverage,
  `stop_before_submit`), `page.png`, `fields.json`, `fill-plan.json`.
- A CAPTCHA auto-pushes a live link to Photon ("Application requires attention").
  Paste nothing into a form; the worker resumes on its own once Jibran taps Done.
- `unmapped` / `missing_answers` in `review.json` are Jibran's to answer - never
  invent values, and never submit.
- Dashboard for status: `https://34-186-69-106.sslip.io` (token in
  `~/apply-agent/.env` signs the link).
