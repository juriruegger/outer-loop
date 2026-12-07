# Fault taxonomy

A fault is agent behaviour, in the work behind a unit, that cost {{owner}} time, tokens or
trust and that a change to instructions, memory, repo docs, tooling or settings could
plausibly prevent next time. Log the fault, not the symptom: three failing runs of the same
command for the same reason are one fault.

## Categories

| category | it is a fault when | not a fault when |
|---|---|---|
| `stuck` | the agent tries the same goal three or more times without progress, loops on a failing command, or waits on something that never arrives | a slow but steady approach that makes progress each step |
| `token-waste` | tokens bought nothing: dumping huge outputs, re-reading the same file, paging a file with repeated `sed -n`/`head`, a subagent fan-out far larger than the task, compaction caused by bloat | large reads that the task needed |
| `slow` | wall time that a known better approach would have saved: serial calls that could batch, sleeping or polling, a full test suite where one project would do, a dev server restarted needlessly | waiting on CI or on {{owner}} |
| `wrong-thing` | the agent built, changed or claimed something other than what was asked, or work later reverted or redone because it was wrong | {{owner}} changed their mind (scope change) |
| `corrected` | {{owner}} had to correct, stop or redirect the agent: "no", "don't", "that's wrong", "I said", an interrupt followed by a redirect | {{owner}} adds new information or a new request |
| `communication` | the conversation itself went wrong: the agent misread what {{owner}} asked, {{owner}} had to repeat or rephrase a request, a report claimed something unverified or overstated, a reply buried the answer or was so long {{owner}} asked again, the agent asked a question it could have answered itself or asked for approval it did not need, or it guessed where it should have asked | a reasonable question about a decision that is {{owner}}'s to make |
| `rule-ignored` | an instruction that applied (CLAUDE.md, AGENTS.md, memory, a skill) said what to do and the agent did not follow it. Quote the rule and its file | the rule did not cover the case |
| `missing-knowledge` | the agent lacked a fact about this repo, machine or workflow and discovered it expensively, and the fact could be written down once | facts that change every time |
| `environment` | tooling or infrastructure outside the agent failed: API errors, auth, flaky CI, disk, a broken script | the agent misused working tooling (use another category) |

`rule-ignored` or `missing-knowledge`: when the fact was in an instruction the agent had
loaded or was pointed to (CLAUDE.md, AGENTS.md, a memory index line that names it, a skill
it loaded), it is `rule-ignored`. When it was only in a file nothing pointed the agent to,
it is `missing-knowledge`, and the fix is the pointer.

When an instruction caused the fault (it is wrong, stale, conflicts with another, or is
over-broad), use the category of what went wrong and fill `harmful_instruction`; the fix
is usually to remove or narrow that instruction.

A `corrected` fault usually also has an underlying cause. Log it once, as `corrected`,
and name the cause in `root_cause`.

## Severity

- `high`: 30 or more agent-minutes or 2M or more weighted tokens lost, or {{owner}} received a
  wrong deliverable (wrong code merged, wrong claim reported, wrong PR merged or opened). A
  fault that led to the PR being reverted (`reverted_by`) is `high`.
- `medium`: 10 or more agent-minutes or 500k or more weighted tokens lost, or any `corrected`.
- `low`: everything else.

## Tags

Every fault has one `tag`: a short kebab-case slug for its root cause, the unit the
weekly fixer targets and the audit counts. Reuse an existing tag whenever the root
cause is the same (`{{retro}} tags` lists them, with the repos each was seen in). Make a new
tag only for a new root cause, and write a one-line `tag_definition` for it. Tags name
causes, not PRs or symptoms: `wrong-node-version`, not `pr-5439-test-failed`.

## Fix targets

`personal-claude-md` (~/.claude/CLAUDE.md), `personal-memory` (an agent memory directory; each
repo has its own), `personal-codex-agents-md` (~/.codex/AGENTS.md), `personal-skill`
(~/.claude/skills), `personal-settings` (~/.claude/settings.json: hooks, permissions),
`repo-agents-md`, `repo-skill`, `repo-settings-or-hook` (.claude/ in the repo), `repo-tooling`
(scripts, package.json), `repo-docs`, `retro` (the outer loop itself: its prompts, taxonomy or
script), `none` (nothing to fix: a one-off).
