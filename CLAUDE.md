# AI-SDLC learning build

A lab build of an AI-driven software development lifecycle. Features are in `specs/`.
This file points to the sources of truth. Keep it short and do not copy them into it.

## Read first

1. `.specify/memory/constitution.md`: binding rules; it overrides specs, plans and tasks.
2. `specs/README.md`: feature order and exit gates.
3. `.specify/feature.json` names the current feature folder. It is local and not committed. If
   it is missing, ask the owner which feature is current. Read the folder's `tasks.md` and the
   branch's commit messages for progress, then `plan.md`, `data-model.md`, `lifecycle.md` and
   `contracts/` as the work needs.
4. `docs/deferred.md`: postponed work. Check it when a phase ends and before an exit gate.

## Commands

```bash
uv sync --python 3.13
for r in admin owner host; do [ -f .env.$r ] || cp .env.$r.example .env.$r; done   # lab-only values
docker compose up -d --wait db
uv run aisdlc db init
uv run pytest          # needs the database; tests marked `live` are off by default
uv run ruff check
```

Tests read your `.env.<role>` files, or the `.example` files where those are missing. They use
their own database, but setting it up resets the `aisdlc_owner` and `aisdlc_host` passwords for
the whole database server. Run them only against the lab server.

Tests marked `live` call a real model and spend money. Run them only when the owner asks.
Your own `-m` replaces the default filter, so add `and not live` to it, for example
`-m "not drill and not live"`.

## How to work

- Write the test first and see it fail for the expected reason. A missing module proves little,
  so also disable each new safeguard and check that a test fails.
- Build tasks in the dependency order in `tasks.md`. Mark a task `[X]` only when all of it is
  done and tested, and record partial work in the commit message.
- A feature does not start until the previous exit gate passes.
- Commit or push only when the owner asks. Never commit directly to `main`.
- When the owner postpones something, add it to `docs/deferred.md`.
- Only the owner amends the constitution.
- When a repository's documentation and its existing code disagree, follow the conventions used
  in the existing code, and in your final reply point out each inconsistency you found between
  the documentation and the code. This covers coding conventions only. It does not override the
  constitution, the safety rules or required behavior in specs; report those conflicts to the
  owner.
- from now on, in this project:
- keep a STATE.md of at most 40 lines per task, with what has already been approved, what's left and the decisions. update it at every milestone.
- when a milestone is approved or the context passes 200 thousand tokens, tell me it's time to switch chats and hand me the summary to paste into the new session.
- every image analysis runs in a subagent, which gives me back only text.
- no forking to continue. a new session starts from zero, reading the STATE.md.

## Safety rules

- Only `src/aisdlc/core/commit.py` updates an existing run. Intake and owner retry create new
  runs. All three commit paths share one transition check and one audit append.
- Lock order: kill switch, run, action or job, audit. A job claim takes the repository lock
  after the kill switch and before the job.
- An applied migration is never edited. Add a new numbered file in
  `src/aisdlc/db/migrations/`.
- Lease expiry uses the database clock. Business timers use the injected clock.
- Each command loads only its own role's settings file. Never commit `.env.*` files other
  than the `.example` ones, and never print a credential.
- No real secrets or personal data. Spending caps are set in the constitution.
- Label every requirement [Build], [Simplify] or [Study]. Never describe a simplified control
  as production-grade.

## Writing specs

Keep each spec, constitution and design file under 200 lines. `spec.md` avoids technology
choices; those belong in `plan.md`.

Writing rules, from Orwell, 1946. These govern prose: docs, PR text, messages. Never touch code or technical terms; swap in everyday words only where precision survives.
- Never use a metaphor, simile or other figure of speech which you are used to seeing in print.
- Never use a long word where a short one will do.
- If it is possible to cut a word out, always cut it out.
- Never use the passive where you can use the active.
- Never use a foreign phrase, a scientific word or a jargon word if you can think of an everyday English equivalent.
- Break any of these rules sooner than say anything outright barbarous.
Review every prose output against these rules before delivering.


