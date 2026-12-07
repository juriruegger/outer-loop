# outer-loop

A Claude Code skill that makes your coding agents better over time. It reads the
conversations behind your finished work, finds where the agents got stuck, wasted tokens
or had to be corrected, changes the instructions and tools they read so it stops happening,
and later checks whether each change actually helped.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/loop-dark.svg">
    <img src="docs/loop-light.svg" width="860" alt="The outer loop. Inner loop: you send requests to coding agents, which read their instructions every session and finish PRs and threads. Outer loop: their transcripts go to a daily Review that logs faults; a weekly Fix makes the smallest change to the agents' instructions; every four weeks a Judge keeps or reverts each change and corrects the fixer. You steer with retro: flags, fault labels, PR reviews and undo.">
  </picture>
</p>

## The idea

The **inner loop** is the work itself: you ask, an agent builds, a PR ships. You see
every turn of it, but only one at a time. You don't see that the agent paged through
the same file in five reads in a dozen sessions, or that the rule you wrote last month now
makes it ask for approval it doesn't need.

The **outer loop** runs on a schedule, without you, around many turns of the inner one:

1. **Review** (daily). One reviewer agent per finished unit of work (a merged or closed PR,
   or an idle thread) reads the whole conversation and logs each fault: what went wrong,
   the evidence lines, what it cost in agent-minutes and tokens, its root cause, and which
   instruction allowed or caused it.
2. **Fix** (weekly). A fixer ranks root causes by cost, confirms them in the raw transcripts,
   and makes the smallest change that would stop them. Removing or narrowing a wrong, stale
   or over-broad rule comes first; a tool or hook that makes the mistake impossible beats a
   new rule. Every change comes with a prediction ("≤ 0.1 faults per PR, from 0.4").
3. **Judge** (every four weeks). An auditor compares each change's fault rate before and
   after, reads transcripts where the situation came up again, and keeps, reverts or
   reworks it. It also measures how often the reviewer is wrong (from your labels) and
   corrects the fixer when its changes keep missing.

You take part when you want to. Start any message with `retro:` ("retro: it said done
without running the tests") and the next review must examine that moment. Label a fault
wrong and it drops out of every count. Every change can be undone with one command.

## Public skill, private data

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/layout-dark.svg">
    <img src="docs/layout-light.svg" width="860" alt="Each role's run reads the public skill's base prompts and the private data repo's overlays, then pushes its results to the data repo. Skill changes are proposal patches only you apply. Fixes land in global files when a fault shows up in several repos, and in that repo's own layer when it is about one codebase.">
  </picture>
</p>

- **This skill** holds what is the same for everyone: the four role prompts, the fault
  taxonomy, and `retro.py`, which finds transcripts, measures them, and keeps the records.
- **Your data repo** (private) holds the rest: your config, your **overlays** on the
  prompts (patterns you want watched, your repos' rules), every fault, change record,
  report, and a mirror of your agent instruction files so their history is versioned. Each
  run pulls it first and pushes it at the end, so several repos and machines share one
  history.
- `retro.py prompt <role>` prints a role's prompt: the base with your overlay applied. An
  overlay section with the same `## ` heading replaces the base section; an empty one
  removes it.
- The loop edits your overlays on its own, but **never this skill**. A change to a base
  prompt or the script is saved as a patch in your data repo; you read it and apply it
  with `retro.py apply-proposal <id>`. A pre-push hook refuses any skill file that holds a
  term from your private denylist.

## Where fixes land

Fault data is central, fixes are not: a rule helps only where the agent reads it. A fault
seen in several repos, or about how the agent works with you, is fixed in your global files
(`~/.claude/CLAUDE.md`, personal skills, settings, `~/.codex/AGENTS.md`). A fault about one
codebase is fixed in that repo's own layer: its agent memory directory, or a PR to its
instructions that you review. The fixer never merges. `retro.py tags` shows which repos each
fault was seen in.

A guide's place is its mark. What sits in a repo's memory directory or checkout belongs to
that repo and loads only there; everything else loads in every repo. `retro.py guides`
lists every guide with the repo it belongs to, and `retro.py record` refuses a change that
is scoped to one repo but edits a file every repo loads. A guide for one repo that has to
live in a global place (a personal skill, say) is named under `guides.scopes` in your
config, so the listing and the weekly report keep showing it as "loads in every repo".

### Cloud sessions

A Claude Code cloud session starts from a fresh clone. It loads what is committed to the
repo and nothing from your machine: no `~/.claude/CLAUDE.md`, no memory. Repo PRs reach it
by themselves. For the rest, `retro.py cloud-script` writes `cloud/setup.sh` in your data
repo, and you paste that into the cloud environment's setup script. It installs:

- your global instruction file, without the sections you list in
  `guides.cloud.skip_sections` (rules about your machine and its tools);
- for each repo, the memory notes you name in `guides.cloud.notes`, kept outside the
  loaded file. The loaded file holds one pointer line per repo, so an agent reads only the
  notes of the repo it is in.

The weekly fixer regenerates the script and tells you when it changed. Until you paste it,
cloud sessions keep the old copy; `cat ~/.claude/outer-loop/VERSION` in a session shows
which one it has. Tools, hooks and personal skills do not travel this way.

## Setup

Needs Python 3.10+, `git`, the GitHub CLI (`gh`), and Claude Code. It reads Claude Code
transcripts (`~/.claude/projects`), Codex sessions (`~/.codex`) and, when present, the
[T3 Code](https://t3.codes) thread database.

```sh
git clone https://github.com/juriruegger/outer-loop ~/.claude/skills/outer-loop
ln -s ../../scripts/pre-push ~/.claude/skills/outer-loop/.git/hooks/pre-push

export OUTER_LOOP_DATA=~/agent-retro
python3 ~/.claude/skills/outer-loop/scripts/retro.py init
```

Then fill in `~/agent-retro/config.json`: your name and GitHub login, your repos (slug,
checkout, agent memory directory, instruction files), the personal files to mirror, and
`public_denylist`. Make `~/agent-retro` a **private** repo and push it.

Schedule the three roles with whatever runs agents unattended (cron with `claude -p`,
Claude Code's `/schedule`, T3 scheduled tasks):

| role | when | prompt |
|---|---|---|
| daily review | every day | ``Run `~/agent-retro/bin/retro.py prompt daily` and follow its output exactly.`` |
| weekly fix | once a week | ``Run `~/agent-retro/bin/retro.py prompt weekly-fix` and follow its output exactly.`` |
| audit | every four weeks | ``Run `~/agent-retro/bin/retro.py prompt audit` and follow its output exactly.`` |

Start the weekly fixer's prompt with `DRY RUN` the first time: it writes what it would
change and changes nothing.

## Day to day

```sh
R=~/agent-retro/bin/retro.py
$R faults --since 2026-12-01          # faults with ids and your labels
$R label 5439-2 wrong not a fault     # wrong faults drop out of every count
$R stats                              # weekly tokens, agent-minutes, fault rates
$R tags --repo you/project            # root causes, cost, and where they were seen
$R trend <tag> --split 2026-12-01     # a tag's rate before and after a date
$R revert <change id> --check         # then without --check to undo a change
$R apply-proposal <id>                # take a skill change the loop proposed
$R guides                             # every guide, the repo it belongs to, and whether the cloud gets it
$R cloud-script                       # rewrite cloud/setup.sh for your cloud environment
```

`CHANGELOG.md` in your data repo lists every change the loop made, with its files, so you
can find what to undo.

## Limits

- Transcripts stay on the machine that wrote them; run the scheduled roles where your
  agents work. Cloud sessions get your guides but are not reviewed: their transcripts never
  reach the loop.
- The cloud copy is one-way and manual: it is as old as your last paste, and a setup script
  holds at most 64 KB, so only chosen notes fit.
- Token cost is compared in input-token equivalents (cache read 0.1, cache write 1.25,
  output 5), the same for every model. That compares effort, not dollars.
- A before/after drop is only evidence when the situation came up again on the after
  side; the audit says "insufficient data" until it has eight units.
- The reviewers are agents and can be wrong. Your labels are how the audit measures that.
