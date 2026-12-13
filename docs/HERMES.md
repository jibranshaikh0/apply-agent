# Handing a posting to the Hermes agent

This is the section appended to `~/.hermes/skills/job-apply/SKILL.md` on the host,
so the agent already knows the command, the variant rule and the review flow.
Docs only; the live copy is in the skill.

## Model routing (cost first)

- Default, main session, scraping, form filling: `gpt-6-luna`.
- Essay and free-text drafts only: `gpt-6.2-astra`.
- Escalation for verification and eligibility edge cases: `gpt-6.2-sol`.
- ATS tailoring, and only that: uncensored Venice.

A bare posting URL is an apply order. The agent fetches the JD, runs the ATS
optimizer, records the score, fills, verifies, and stops before submit. It asks
only for a missing essay answer, an ambiguous variant, or a login wall.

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

## Scoring gate and the ATS record

Tailoring is for coverage, not literalism. A JD term goes on the resume even
when `facts.md` does not spell it out, as long as it is plausible from the stack
already claimed - adjacent tooling and same-family frameworks unconditionally,
same-discipline gaps at lower priority, a different discipline left out. ATS
matches strings; interviews are where he defends them. Every JD term must be
present before the score is reported.

The score is a filter, not a verdict. Rules the skill enforces:

- One missing keyword never auto-skips, and nothing skips at `total <= 4` - a
  single miss in a three-term JD is 33 points for nothing.
- A JD-stated alternative (`Kotlin or Java`, `GCP or AWS`) is satisfied by the
  option already on the resume. Fill, log `ATS 67% (Kotlin~Java, JD allows
  either)`, and move on.
- 75-84 fills and flags; only essays, waivers and AI attestations hold a form.
- Under 85 with real misses gets exactly one more uncensored pass on those
  terms, never a third.
- No permission stops: decide, fill, report the score with the review.

Every scored application is recorded before the gate, never after:

```bash
python3 ~/jobs/bin/note_ats.py --company "<Company>" --role "<Role>" --ats <n> \
  --note "<reason>"
```

It appends `ATS match: X%` to that row's Notes/Link (col H) in the Applications
tab and dedupes. Exit 1 means no row yet, so create it first. The tracker site
renders Notes, so the score is visible there; `job-tracker-site/sync.sh` republishes
from the Sheet hourly.

