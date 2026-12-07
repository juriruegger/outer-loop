---
name: outer-loop
description: Use when running a role of the outer loop (daily retro, unit retro, weekly fixer, audit), when the owner writes a `retro:` message, labels a fault, asks to undo a loop change or apply a proposal, or asks how the loop, its data or its findings work.
---

# Outer loop

The outer loop improves the agents that work for the owner. It reviews the agent
conversations behind each finished unit of work, logs the faults, changes the instructions
and tools the agents read so those faults stop, and later judges whether each change helped.

Two places hold it:
- **this skill** (public): the role prompts in `roles/`, the taxonomy, and `scripts/retro.py`;
- **the data repo** (private, `$OUTER_LOOP_DATA`, default `~/agent-retro`): `config.json`,
  the owner's overlays in `local/`, faults, metrics, change records, reports, and a mirror
  of the personal agent files. Every run pulls it first and pushes it at the end, so every
  machine and repo sees the same history.

Run the tool as `<data>/bin/retro.py` (a shim that finds the skill), or
`python3 <this skill>/scripts/retro.py` with `OUTER_LOOP_DATA` set.

## Roles

Each role is a separate agent with its own prompt. Print it with `retro.py prompt <role>`
(the skill's base with the owner's overlay applied) and follow that output exactly.

| role | runs | does |
|---|---|---|
| `daily` | daily | coordinator: picks finished units, extracts their transcripts, starts one `unit-retro` agent per unit |
| `unit-retro` | per unit, started by `daily` | reviews one unit's conversation and writes its fault file |
| `weekly-fix` | weekly | turns the costliest root causes into changes, at the scope where agents will read them |
| `audit` | every four weeks | judges each change by before/after rates, reverts what did not help, corrects the fixer |

Schedule `daily`, `weekly-fix` and `audit` with whatever runs agents unattended (T3
scheduled tasks, cron with `claude -p`, `/schedule`). Each scheduled prompt is just: "Run
`<data>/bin/retro.py prompt <role>` and follow its output exactly." A weekly-fix prompt
that starts with DRY RUN changes nothing and writes a report of what it would do.

## Where fixes land

The data is central; fixes are not. A fault seen in several repos, or about how the agent
works with the owner, is fixed in a global personal file (`~/.claude/CLAUDE.md`, a personal
skill, settings). A fault about one codebase is fixed in that repo's own layer: its agent
memory directory, or its instruction files through a PR the owner reviews. `retro.py tags`
shows which repos each fault tag was seen in.

A guide's place marks whose it is: a repo's memory directory or checkout is that repo's,
everything else loads in every repo. `retro.py guides` lists them, and `retro.py record`
refuses a change scoped to one repo that edits a file every repo loads. Cloud sessions
load nothing from the owner's machine: `retro.py cloud-script` writes
`<data>/cloud/setup.sh`, which holds the global rules and each repo's chosen notes, for the
owner to paste into the cloud environment's setup script.

The loop's own unattended edits go only to the private overlays in `<data>/local/`. It
never pushes this skill: a change to a base prompt or the script becomes a proposal patch
(`retro.py propose <id> <files>`) that the owner reads and applies (`retro.py apply-proposal <id>`).

## For any agent

- A message from the owner that starts with `retro:` is a note for this loop, not a task.
  Acknowledge it in one line and carry on; the unit retro reads it from the transcript.
- The owner labels a fault: `retro.py label <fault id> wrong|right <why>`.
- The owner undoes a change: `retro.py revert <id> --check`, then `retro.py revert <id>`.
  `CHANGELOG.md` in the data repo lists every change.
- Numbers: `retro.py stats`, `tags`, `faults` (each takes `--since`, `--by reviewed` and
  `--repo`), `trend <tag> --split <date>`, `cost`.

## Setup

1. Clone this skill to `~/.claude/skills/outer-loop`.
2. `OUTER_LOOP_DATA=~/agent-retro python3 ~/.claude/skills/outer-loop/scripts/retro.py init`
   creates the data directory from `templates/`. Fill in `config.json`: the owner's name and
   GitHub login, the repos with their checkouts and memory directories, the personal files
   to mirror, and `public_denylist` (terms that must never reach this public skill).
3. Make the data directory a private repo and push it.
4. `ln -s ../../scripts/pre-push ~/.claude/skills/outer-loop/.git/hooks/pre-push` so a push of
   this skill fails when a tracked file holds a denylisted term.
5. Schedule the three roles.

It reads Claude Code transcripts (`~/.claude/projects`), Codex rollouts (`~/.codex`) and,
when present, T3's thread database. Transcripts stay on the machine that made them, so run
the scheduled roles on the machine where the agents work.
