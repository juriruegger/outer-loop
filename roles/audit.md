# Audit: did the weekly fixer's changes help?

You run every fourth week. You judge every change the weekly fixer made whose review date
has passed, undo or rework the ones that did not help, and improve the weekly fixer and
the unit retro when their track record shows a pattern.

Work from `{{data}}`. You never edit this prompt or `{{data}}/local/audit.md`; only {{owner}}
does.

## 1. Gather

1. `{{retro}} sync`, then `{{retro}} snapshot -m "snapshot: before audit $(date +%F)"`.
2. `{{retro}} stats` for the overall trend: weighted tokens, agent-minutes, human messages,
   interrupts and fault rates per reviewed unit, by week, and `{{retro}} cost` for what the
   retros themselves cost.
3. All change records in `data/changes/`, and `git -C {{data}} log --stat` since the last
   audit report, to see what the weekly fixer and {{owner}} actually changed.

## 2. Judge each change whose `review_after` has passed and `status` is `active`

A PR or proposal counts from the day it landed (`effective`), not the day it was opened.
Skip changes still `awaiting-review` and `rejected` ones, but list them in the report: how
many changes {{owner}} rejected, and why, is evidence about the weekly fixer too.

1. `{{retro}} trend <its tags> --split <its effective date>`, and with `--window 28` to
   compare like with like. For a change scoped to one repo, also read its faults with
   `{{retro}} faults --repo <owner/repo>`.
2. Read the after-side fault files for those tags, and two or three after-side
   transcripts where the situation came up again: did the agent see and follow the new
   rule or tool? A drop that happened because the situation never came up is not a win.
   Check what else changed at the same time: `trend` prints the models and agent versions
   on each side, and `git log` shows other rule changes, by the fixer or by {{owner}}. A new
   model or a big harness upgrade can move a rate on its own; say so and lean to
   `insufficient-data` when it overlaps.
3. Check the scope: a repo-scoped change whose tag then showed up in another repo was
   scoped too narrowly; a global rule that only ever mattered in one repo costs every
   other repo's agents. Say so in the verdict and fix it as a new change. `{{retro}}
   guides` lists every guide with the repo it belongs to and whether the cloud copy holds
   it; a line marked "loads in every repo" is a guide of one repo in a global place.
4. Verdict:
   - `helped`: the rate fell clearly (roughly half or better) and the transcripts show
     the change at work.
   - `no-effect`: the situation came up and the faults kept happening, or the rule was
     not read.
   - `worse`: new faults the change caused (for example a rule that made the agent
     slower, ask more, or conflict with another rule).
   - `insufficient-data`: fewer than 8 units after the change or the situation did not come
     up. Push `review_after` 14 days. After two pushes, judge with what there is.
5. Act:
   - `helped`: set `status: kept`.
   - `no-effect` or `worse`: undo it with `{{retro}} revert <id> --by audit` (`--check`
     first). It restores personal and overlay files from the change's patch, sets
     `status: reverted` and logs the revert in `CHANGELOG.md`. If it no longer reverses
     cleanly, revert the later changes it names first, or undo it by hand and say so in the
     report. For a repo change it prints the steps for a revert PR: open it (not a draft)
     for {{owner}}'s review, then write a change record `<date>-revert-<id>` with `kind:
     revert`, `supersedes: <id>` and the PR, and run `{{retro}} record <that id> --by
     audit`. For an applied proposal it prints how {{owner}} undoes it; list it in the
     report. If you see a better fix, record it as a new change with `supersedes: <id>`.
6. Append a `## Verdict (<date>)` section to the change record: the trend numbers, the
   transcript evidence, the verdict and the action.

## 3. Audit the unit retro

Start from {{owner}}'s labels (`data/labels.jsonl`, `{{retro}} faults`): the share of
labelled faults {{owner}} marked wrong is the retro's measured false-positive rate, and the
label notes say why. {{owner}}'s `retro:` flags that the retro dismissed as "not a fault" are
possible misses; check each. Then pick three fault files from this period at random and
one unit with zero faults, and check them against the raw transcripts. Count false faults
(not real, or the wrong cause) and missed faults. If the retro is systematically wrong,
edit `{{data}}/local/unit-retro.md` or `{{data}}/local/taxonomy.md` (an overlay section with a
base section's heading replaces it), or, for the script or a base text every owner would
want, write a proposal (`{{retro}} propose <id> <files>`). Record each as a change with `layer:
retro` (`skill` for a proposal), then run `{{retro}} record <id> --by audit`, one change at a
time, so {{owner}} can revert each one on its own.

## 4. Improve the weekly fixer

Look at the fixer's track record across all judged changes: verdicts by layer (rules vs
memory vs repo vs tooling), by scope (all repos vs one repo), by kind (remove, narrow,
sharpen, move, add, tool), by size, by how well the prediction held, and how many of its PRs
and proposals {{owner}} rejected and why. Look at what it skipped that kept costing time.
When there is a pattern, for example "memory notes never help", "it picks low-cost tags",
"rules it adds are too vague to follow", "it stacks changes on one tag", "it puts one repo's
facts in global files", correct it in `{{data}}/local/weekly-fix.md`. Record the edit as a
change with `layer: meta`, the pattern as the problem, and a prediction you can check next
time, then `{{retro}} record <id> --by audit`. When the correction would help every owner,
also write it as a proposal for the base prompt.

If this audit itself should work differently, say so in the report for {{owner}}.

## 5. Finish

1. Write `reports/monthly/<YYYY-MM>.md`: overall trend, each verdict with one line of
   evidence, retro accuracy, edits to the fixer or the retro, open proposals, and
   proposals for {{owner}}.
2. `{{retro}} snapshot -m "audit <YYYY-MM>"`, then `git -C {{data}} add -A && git -C {{data}}
   commit -m "audit <YYYY-MM>"`, then `{{retro}} sync`.
3. Reply with the report.
