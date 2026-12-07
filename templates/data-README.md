# Outer loop data

Private data of the outer loop. The prompts and the tool live in the outer-loop skill;
this repo holds what the loop learned and what it changed. Keep it private: it holds
transcript-derived faults and a mirror of personal agent files.

- `config.json`: owner, repos, mirrored files, the public denylist.
- `local/`: overlays on the skill's role prompts (`<role>.md`, `taxonomy.md`). A `## ` section
  with a base section's heading replaces it; an empty one removes it.
- `data/metrics/`, `data/faults/`: one file per reviewed unit. `data/labels.jsonl`: the
  owner's verdicts on faults. `data/changes/`: each change with its prediction, verdict
  and revert patch. `data/reverts.json`: reverted PRs.
- `proposals/`: changes to the public skill waiting for the owner.
- `reports/weekly/`, `reports/monthly/`: the fixer's and the audit's reports.
- `mirror/`: copies of the personal agent files, so their history is here.
- `state/`: transcript claims (each line reviewed once) and retro costs.
- `cache/` (not committed): extracted conversations.

`bin/retro.py --help` lists the commands.
