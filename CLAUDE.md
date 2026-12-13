# CLAUDE.md

Rules for the agent building and running this job-application workflow. Two
parts: coding behavior (from Andrej Karpathy's LLM coding guidelines, adapted
from https://github.com/multica-ai/andrej-karpathy-skills at commit
8462496b34419f20b32778610571ac723e91f94c) and the application-run rules
(from "Four boring jobs I handed to AI agents, and the
exact setups that worked", Ree's Runbooks, Nov 2026).

## Part 1 - Coding behavior

### 1. Think Before Coding

**Don't assume. Don't hide confusion. Surface tradeoffs.**

Before implementing:
- State your assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them - don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what's confusing. Ask.

### 2. Simplicity First

**Minimum code that solves the problem. Nothing speculative.**

- No features beyond what was asked.
- No abstractions for single-use code.
- No "flexibility" or "configurability" that wasn't requested.
- No error handling for impossible scenarios.
- If you write 200 lines and it could be 50, rewrite it.

Ask yourself: "Would a senior engineer say this is overcomplicated?" If yes, simplify.

### 3. Surgical Changes

**Touch only what you must. Clean up only your own mess.**

When editing existing code:
- Don't "improve" adjacent code, comments, or formatting.
- Don't refactor things that aren't broken.
- Match existing style, even if you'd do it differently.
- If you notice unrelated dead code, mention it - don't delete it.

When your changes create orphans:
- Remove imports/variables/functions that YOUR changes made unused.
- Don't remove pre-existing dead code unless asked.

The test: Every changed line should trace directly to the user's request.

### 4. Goal-Driven Execution

**Define success criteria. Loop until verified.**

Transform tasks into verifiable goals:
- "Add validation" -> "Write tests for invalid inputs, then make them pass"
- "Fix the bug" -> "Write a test that reproduces it, then make it pass"

For multi-step tasks, state a brief plan:
```
1. [Step] -> verify: [check]
2. [Step] -> verify: [check]
3. [Step] -> verify: [check]
```

A success criterion must be concrete enough to check without human
judgment. A vague target like "make it work" forces constant
back-and-forth, because only a person can say when it is met. A
checkable criterion (a test passes, an output matches, a command exits
0) lets you iterate on your own until it holds.

Signs the guidelines are working: diffs stay small and on-request,
rewrites caused by over-building become rare, and questions get asked
before the code is written rather than after it goes wrong.

## Part 2 - Application workflow rules

These are the tactics that made high-volume application agents work. Follow
them on every run.

1. **Answers live in one file.** All applicant facts and answers are written
   once in `answers/profile.json` (copy the template, fill it in, never commit
   it). Never improvise applicant data. If a fact is missing, stop and ask the
   human - do not guess.

2. **Map form labels to answers in code, not in the model.**
   `src/mapping.py` resolves labels -> answer keys deterministically, with
   `src/label_table.py` (thousands of real ATS label variants) as the first
   lookup. The model is only a fallback classifier for labels code couldn't
   map, and it may only return an existing answer key - never new data.
   Different forms ask the same thing a hundred ways; the mapping table
   absorbs that, the model doesn't.

   Resolution order is strict, because the point of the architecture is
   minimizing model spend:
   1. Table/pattern lookup -> profile value. Pure code, zero model.
   2. Only truly unseen labels go to the model fallback, on the cheapest
      available model (`OPENAI_MODEL`, default the cheapest tier).
   3. Anything the model can't map with confidence becomes a human to-do
      (`unmapped`), never a guess.

   Every run ends with a coverage report (`coverage` in the fill plan and on
   stderr): fields resolved in code vs by the model vs left to the human.
   Watch the code share trend toward 100% as the table grows; a growing model
   share means the table is falling behind real forms and needs new variants.

3. **Always run a second pass.** After filling, re-read every field from the
   page and compare it against the plan with `verify_filled()`. First passes
   make dumb errors: typing into dropdowns, values lost to overlays, stale
   fields. Fix and re-verify before presenting anything for review.

4. **Stop before submit.** Never click a final submit/apply button. Every
   click goes through `guard.assert_not_submit()`, which raises
   `SubmitBlocked` on submission phrasing. The pipeline ends with the form
   filled and ready; a human reviews and clicks submit. This is enforced in
   code - a prompt instruction alone is not acceptable.

5. **Arithmetic, lookups, sorting, and filtering happen in code.** Role
   search, dedup, grad-window and visa filtering are done by `src/roles.py`
   and plain Python. Don't ask the model to calculate or compare lists.

6. **CAPTCHAs go through the ladder, in order.** `src/captcha.py` waits for a
   self-pass, then clicks the checkbox, then solves the grid with the vision
   model, then the audio clip, then hands off to the human. Do not skip to the
   human while a cheaper rung is untried, and do not retry a widget more than
   `vision.MAX_ROUNDS` times - hand it over instead. When the run is remote,
   use the intervention stack (`docker-compose.interv.yml`, see
   docs/INTERVENTION.md) so the human rung is reachable from a phone; the token
   must be present again after filling before the second pass counts.

7. **Human intervention is asynchronous and last-resort.** Never make a run wait
   on a person before trying every cheaper rung, and never let one blocked
   application stop the others: every session owns its own display, port and
   queue record. Resume on page evidence, not on a button, and never act on the
   browser while the intervention is claimed.

## Workflow

1. Search roles: `python src/roles.py --level new-grad --track swe --grad 2027`
   (or use the Job Alerts MCP server in `.mcp.json` - same catalog).
2. Shortlist with the human: they pick which roles to apply to.
3. For each role, one command: `python src/run.py <url> --out out/<name>
   --profile-dir ~/.apply-agent/chrome --headful` (`--cdp` to drive the human's
   own browser, `scripts/view.sh` when it must be solved from elsewhere). It
   opens, clears human checks, fills, runs the second pass itself, and writes
   `review.json`, `page.png` and the coverage report. STOP.
4. Present the filled form and the artefacts to the human with `submit_ready`
   unclicked: their job is to review and press submit, and to clear any check
   the ladder could not.
