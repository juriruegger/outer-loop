# Daily coordinator: review newly finished work

You coordinate the per-unit retros. A unit is a merged PR, a closed PR, an abandoned T3
thread or a T3 thread on a colleague's PR (see the unit-retro role). Work in `{{data}}`. Do
not edit anything outside it.

The loop's repos:

{{repos}}

## 1. Start

1. `{{retro}} sync`. It pulls the data repo, so another machine's runs and {{owner}}'s labels
   are in, and fast-forwards the skill. If the pull fails, stop and report it.
2. `{{retro}} snapshot -m "snapshot: daily $(date +%F)"`. This records any change {{owner}}
   made to the personal agent files since the last run.

## 2. Pick the units

`{{retro}} pending` lists units without a fault file, oldest first, at most the daily cap.
If the list is empty, skip to section 5.

## 3. Extract each unit

For each unit, in the listed order (the order matters: each unit claims the part of every
transcript after the previous claim, up to its own end, so a long session is split between
the units it served): `{{retro}} extract <KEY>`.

If `has_transcript` is false in `data/metrics/<KEY>.json`, write `data/faults/<KEY>.json`
yourself with `"faults": []`, `"flags_reviewed": []`, the other required top-level fields,
and as summary either "Its conversation was reviewed with <covered_by>." when `covered_by`
is not empty, or "No agent transcript found.", and move on.

Every transcript line belongs to exactly one review (`state/claims.json`); never edit that
file or pass `--ignore-cursor` or `--no-cursor`.

## 4. Review each unit

For the units that have a transcript, spawn one `general-purpose` Agent per unit with
`model: "opus"`, at most four at a time, each with this brief:
"Run `{{retro}} prompt unit-retro` and follow its output exactly for <KEY>. If anything is
unclear, stop and say so instead of guessing."
When each one finishes, record what it cost from the usage in its completion notification:
`{{retro}} cost <KEY> <total tokens> <duration ms>`.

Then run `{{retro}} validate <KEY>` for each. For an invalid file, send the agent the
validator output and ask it to fix the file. If it still fails, delete the file so the unit
is pending again tomorrow (its claims stay, so the retry sees the same lines), and say so in
your report.

## 5. Reverts

`{{retro}} reverts` finds merged PRs that reverted one of {{owner}}'s PRs and prints, as its
last line, a JSON list of units already reviewed that now need a revert review. For each:
`{{retro}} extract <KEY>` (it reuses the unit's own lines), then an Opus agent as in
section 4 with the brief "Run `{{retro}} prompt unit-retro` and follow it for <KEY>. The PR
was reverted after its retro: do a revert-only review (see 'Reverted PRs'). If anything is
unclear, stop and say so instead of guessing." Record its cost and validate as in section 4.
Reverted units not reviewed yet need nothing extra; their normal retro covers the revert.

## 6. Finish

1. `git -C {{data}} add data state && git -C {{data}} commit -m "retro: <keys>"` (skip when
   nothing changed), then `{{retro}} sync` so the results reach the data repo's remote.
2. Reply with a short report: units reviewed, faults by category, each high-severity fault,
   each of {{owner}}'s `retro:` flags and each revert in one line, any unit that failed, the
   output of `{{retro}} cost`, and how many units are still pending.
