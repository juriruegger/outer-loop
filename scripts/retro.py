#!/usr/bin/env python3
"""The outer loop's tool: find, measure and condense the agent transcripts behind the owner's work,
and keep the loop's data, change records and prompts.

A unit of review is a merged PR, a closed PR, or a T3 worktree thread with no PR that has gone idle.
Its key is the PR number (prefixed with the repo's key_prefix for every repo but the first one) or
t-<thread id prefix>.

The data lives in a separate private git repo: $OUTER_LOOP_DATA, default ~/agent-retro.

Subcommands:
  init                 create the data directory from the templates
  sync                 pull the data repo (and fast-forward the skill), then push the data repo
  prompt ROLE          print a role's prompt: the skill's base with the owner's local overlay applied
  pending              units that have no fault file yet, oldest first
  extract KEY          write data/metrics/KEY.json and cache/KEY/{conversation,condensed,instructions}.md
  validate KEY         check data/faults/KEY.json against the schema
  faults               one line per fault with its id and the owner's label
  label ID wrong|right the owner's verdict on a fault; wrong faults drop out of every count
  tags                 list fault tags with counts and definitions
  stats                weekly table of metrics and fault rates
  trend TAG --split D  rate of one tag before and after a date, with the models on each side
  cost [KEY TOK MS]    record or summarise what the retro agents cost
  snapshot -m MSG      copy personal agent files into mirror/ and commit them with any local loop file edits
  reverts              find merged reverts of the owner's PRs; list units whose retro must explain one
  record ID            after a fixer or audit change: save its revert patch, log it in CHANGELOG.md, commit
  revert ID            undo a recorded change (personal and local loop files); prints the steps for a repo PR
  propose ID FILE...   save the edits to those skill files as proposals/ID.patch and restore the files
  apply-proposal ID    owner only: apply a proposal to the skill checkout and commit it (never pushes)
  check-public         fail when a tracked file of the skill holds a term from the config's public_denylist
  guides               list the personal guides with the repo each belongs to and whether the cloud copy holds it
  cloud-script         write cloud/setup.sh, which installs the guides in a Claude Code cloud environment
"""

import argparse
import base64
import fcntl
import collections
import datetime as dt
import fnmatch
import glob
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tarfile

SKILL =os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = os.path.expanduser("~")
ROOT = os.path.abspath(os.path.expanduser(os.environ.get("OUTER_LOOP_DATA", "~/agent-retro")))
T3_DB = f"{HOME}/.t3/userdata/statev2.sqlite"
CLAUDE_PROJECTS = f"{HOME}/.claude/projects"
CODEX_DIRS = [f"{HOME}/.codex/sessions", f"{HOME}/.codex/archived_sessions"]
CLAIMS = f"{ROOT}/state/claims.json"
LOCK = f"{ROOT}/state/.lock"


def load_config():
    path = f"{ROOT}/config.json"
    if not os.path.exists(path):
        return {}
    cfg = json.load(open(path))
    if "repos" not in cfg and cfg.get("repo"):
        cfg["repos"] = [{"slug": cfg["repo"]}]
    for i, r in enumerate(cfg.get("repos", [])):
        r.setdefault("key_prefix", "" if i == 0 else r["slug"].split("/")[-1])
        r.setdefault("default_branch", "main")
        r.setdefault("issue_key", None)
        r.setdefault("since", cfg.get("since", "2000-01-01"))
        r["checkout"] = os.path.expanduser(r.get("checkout") or "")
    return cfg


CONFIG = load_config()
REPOS = CONFIG.get("repos", [])
OWNER = CONFIG.get("owner", "Owner")
OWNER_TAG = OWNER.upper()


def repo_by_slug(slug):
    """The configured repo for a slug or one of its `aliases` (old names of a renamed repo)."""
    s = (slug or "").lower()
    return next((r for r in REPOS if s in [x.lower() for x in [r["slug"], *r.get("aliases", [])]]), None)


def canonical(slug):
    repo = repo_by_slug(slug)
    return (repo["slug"] if repo else slug or "").lower()


def unit_key(repo, number):
    return f"{repo['key_prefix']}-{number}" if repo["key_prefix"] else str(number)


def parse_pr_key(key):
    """(repo, number) for a PR key, or None for a thread key."""
    m = re.fullmatch(r"(?:([A-Za-z0-9_.]+)-)?(\d+)", key)
    if not m or key.startswith("t-"):
        return None
    prefix = m.group(1) or ""
    repo = next((r for r in REPOS if r["key_prefix"] == prefix), None)
    if repo is None:
        sys.exit(f"{key}: no repo in config.json has key_prefix {prefix!r}")
    return repo, int(m.group(2))


def issue_keys(repo, text):
    return re.findall(repo["issue_key"], text or "") if repo and repo.get("issue_key") else []

# Input-token equivalents: relative price of each token kind, same for every model.
WEIGHTS = {"input": 1.0, "cache_write": 1.25, "cache_read": 0.1, "output": 5.0}
IDLE_CAP_S = 30 * 60
TAIL_CAP = dt.timedelta(hours=2)
THREAD_IDLE_DAYS = 3
FLAG_PREFIX = "retro:"
LOOKBACK_DAYS = 3
COORDINATOR_PRS = 3
CONDENSED_BUDGET = 350_000
DIALOG_TEXT_CAP = 8000
DIALOG_BUDGET = 500_000
DELEGATING_TOOLS = ("Agent", "SendMessage", "delegate_task", "t3_thread_send", "t3_thread_launch")
SYNTHETIC_PREFIXES = (
    "<system-reminder",
    "Base directory for this skill",
    "<command-",
    "<local-command",
    "Caveat:",
    "This session is being continued",
    "[Request interrupted",
    "Continue where you left off.",
)
EVENT_PREFIXES = ("<task-notification", "<ci-monitor-event", "Update on pull request")
PEER_PREFIXES = ("From thread ", "Delegated task ", "Coordinator:")
FAULT_CATEGORIES = {
    "stuck",
    "token-waste",
    "slow",
    "wrong-thing",
    "communication",
    "corrected",
    "rule-ignored",
    "missing-knowledge",
    "environment",
}
FIX_TARGETS = {
    "personal-claude-md",
    "personal-memory",
    "personal-codex-agents-md",
    "personal-skill",
    "personal-settings",
    "repo-agents-md",
    "repo-skill",
    "repo-settings-or-hook",
    "repo-tooling",
    "repo-docs",
    "retro",
    "none",
}


def parse_ts(s):
    if not s:
        return None
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def iso(t):
    return t.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z") if t else None


def clip(s, n):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def gh(*args):
    out = subprocess.run(["gh", *args], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(path + ".tmp", path)


# ---------------------------------------------------------------- discovery


class _NoT3:
    """Stands in for the T3 database on machines without T3: every query is empty."""

    def execute(self, *_):
        return self

    def fetchone(self):
        return None

    def __iter__(self):
        return iter(())


def t3_db():
    if not os.path.exists(T3_DB):
        return _NoT3()
    return sqlite3.connect(f"file:{T3_DB}?mode=ro", uri=True)


def claude_project_dir(worktree):
    return os.path.join(CLAUDE_PROJECTS, re.sub(r"[/.]", "-", worktree))


def codex_rollout(native_id):
    """Codex keeps recent rollouts as .jsonl and compresses older ones to .jsonl.zst."""
    for d in CODEX_DIRS:
        hits = glob.glob(f"{d}/**/rollout-*-{native_id}.jsonl*", recursive=True)
        if hits:
            return sorted(hits)[0]
    return None


def codex_index():
    """First-line metadata of every Codex rollout (cwd, originator, source, start), cached by mtime."""
    path = f"{ROOT}/state/codex-index.json"
    index = load_json(path, {})
    seen = set()
    for d in CODEX_DIRS:
        for f in glob.glob(f"{d}/**/rollout-*.jsonl*", recursive=True):
            seen.add(f)
            mtime = os.path.getmtime(f)
            if f in index and index[f]["mtime"] == mtime:
                continue
            try:
                with open_transcript(f) as fh:
                    meta = (json.loads(fh.readline()).get("payload") or {})
            except Exception:  # noqa: BLE001
                meta = {}
            src = meta.get("source")
            sub = (src or {}).get("subagent") if isinstance(src, dict) else None
            if isinstance(src, str):
                kind = src
            elif isinstance(sub, dict):
                kind = sub.get("other") or next(iter(sub), "subagent")
            else:
                kind = str(sub or "unknown")
            index[f] = {"mtime": mtime, "cwd": meta.get("cwd"), "originator": meta.get("originator"),
                        "kind": kind, "start": meta.get("timestamp")}
    index = {k: v for k, v in index.items() if k in seen}
    write_json(path, index)
    return index


def session_cwd(path):
    with open(path, errors="replace") as f:
        for i, raw in enumerate(f):
            if i > 50:
                break
            m = re.search(r'"cwd":"([^"]+)"', raw)
            if m:
                return m.group(1)
    return None


def grep_any(path, needles):
    if path.endswith(".zst"):
        text = subprocess.run(["zstdcat", path], capture_output=True, text=True, errors="replace").stdout
        return any(n in text for n in needles)
    pats = [x for k in needles for x in ("-e", k)]
    return subprocess.run(["grep", "-qF", *pats, path]).returncode == 0


def open_transcript(path):
    if path.endswith(".zst"):
        out = subprocess.run(["zstdcat", path], capture_output=True, text=True, errors="replace", check=True)
        return io.StringIO(out.stdout)
    return open(path, errors="replace")


def t3_threads():
    db = t3_db()
    threads = {tid: json.loads(p) for tid, p in db.execute(
        "select thread_id, payload_json from orchestration_v2_projection_threads")}
    children = {r[0] for r in db.execute(
        "select child_thread_id from orchestration_v2_projection_subagents where child_thread_id is not null")}
    return threads, children


def thread_prs(t):
    """(repo slug, number) of every PR a T3 thread links."""
    prs = [*(t.get("pullRequests") or []), t.get("linkedPullRequest") or {}]
    out = set()
    for p in prs:
        if isinstance(p, dict) and p.get("number"):
            slug = p.get("repository") or (re.search(r"github\.com/([^/]+/[^/]+)/pull/", p.get("url") or "") or [None, None])[1]
            out.add((canonical(slug or (REPOS[0]["slug"] if REPOS else "")), p["number"]))
    return out


_PROJECT_REPOS = {}


def thread_repo(t):
    """The configured repo a T3 thread worked in: its linked PR's repo, else its project's git remote."""
    for slug, _ in sorted(thread_prs(t)):
        if repo_by_slug(slug):
            return repo_by_slug(slug)
    pid = t.get("projectId")
    if pid not in _PROJECT_REPOS:
        row = t3_db().execute("select workspace_root from projection_projects where project_id=?", (pid,)).fetchone()
        url = ""
        if row and row[0] and os.path.isdir(row[0]):
            url = subprocess.run(["git", "-C", row[0], "remote", "get-url", "origin"],
                                 capture_output=True, text=True).stdout.strip()
        m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$", url)
        _PROJECT_REPOS[pid] = repo_by_slug(m.group(1)) if m else None
    return _PROJECT_REPOS[pid]


def list_units():
    """Everything with a finished agent conversation, oldest first: the owner's merged and closed PRs in
    every configured repo, and T3 worktree threads idle for THREAD_IDLE_DAYS that have no PR of the
    owner's: abandoned work, and threads on other people's PRs (reviews, questions)."""
    units, mine = [], set()
    for repo in REPOS:
        prs = gh("pr", "list", "-R", repo["slug"], "--state", "all", "--author", CONFIG["author"],
                 "--limit", "1000", "--json", "number,title,createdAt,mergedAt,closedAt,state")
        mine |= {(canonical(repo["slug"]), p["number"]) for p in prs}
        for p in prs:
            if p["state"] == "MERGED":
                end, status = p["mergedAt"], "merged"
            elif p["state"] == "CLOSED":
                end, status = p["closedAt"], "closed"
            else:
                continue
            if end >= repo["since"]:
                units.append({"key": unit_key(repo, p["number"]), "kind": "pr", "repo": repo["slug"],
                              "status": status, "title": p["title"], "created_at": p["createdAt"], "ended_at": end})
    threads, children = t3_threads()
    idle = iso(dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=THREAD_IDLE_DAYS))
    since = min([r["since"] for r in REPOS] or [CONFIG.get("since", "2000-01-01")])
    for tid, t in threads.items():
        linked = thread_prs(t)
        if (t.get("deletedAt") or not t.get("worktreePath") or tid in children or tid.startswith("thread:")
                or linked & mine or t.get("createdBy") != "user"
                or (t.get("updatedAt") or "") >= idle or (t.get("createdAt") or "") < since):
            continue
        repo = thread_repo(t)
        units.append({"key": "t-" + tid[:8], "kind": "thread", "repo": repo["slug"] if repo else None,
                      "status": "others-pr" if linked else "abandoned",
                      "title": t.get("title"), "created_at": t["createdAt"], "ended_at": t["updatedAt"]})
    return sorted(units, key=lambda u: u["ended_at"])


def resolve_unit(key):
    pr_key = parse_pr_key(key)
    if pr_key:
        repo, number = pr_key
        p = gh("pr", "view", str(number), "-R", repo["slug"], "--json",
               "number,title,createdAt,mergedAt,closedAt,state,additions,deletions,changedFiles,headRefName")
        if p["state"] == "OPEN":
            sys.exit(f"PR {key} is still open")
        merged = p["state"] == "MERGED"
        return {"key": key, "kind": "pr", "repo": repo["slug"], "number": p["number"], "branch": p["headRefName"],
                "status": "merged" if merged else "closed",
                "title": p["title"], "created_at": p["createdAt"],
                "ended_at": p["mergedAt"] if merged else p["closedAt"],
                "diff": {"additions": p["additions"], "deletions": p["deletions"], "files": p["changedFiles"]}}
    threads, _ = t3_threads()
    hits = [tid for tid in threads if tid.startswith(key.removeprefix("t-"))]
    if len(hits) != 1:
        sys.exit(f"{key}: {len(hits)} T3 threads match")
    t = threads[hits[0]]
    status = "others-pr" if thread_prs(t) else "abandoned"
    repo = thread_repo(t)
    return {"key": key, "kind": "thread", "thread_id": hits[0], "repo": repo["slug"] if repo else None,
            "status": status, "title": t.get("title"),
            "created_at": t["createdAt"], "ended_at": t["updatedAt"], "diff": None}


def t3_codex_owners():
    """Codex session ids T3 links to a thread."""
    rows = t3_db().execute("select payload_json from orchestration_v2_projection_provider_threads")
    refs = (json.loads(p).get("nativeThreadRef") or {} for (p,) in rows)
    return {r["nativeId"] for r in refs if r.get("driver") == "codex" and r.get("nativeId")}


def t3_sources(seeds):
    """The seed threads, the T3 threads they delegated to, their worktrees and Codex runs."""
    db = t3_db()
    threads, _ = t3_threads()
    worktrees, codex, seen = set(), {}, set()
    queue = list(seeds)
    while queue:
        tid = queue.pop()
        if tid in seen:
            continue
        seen.add(tid)
        t = threads.get(tid) or {}
        if t.get("worktreePath"):
            worktrees.add(t["worktreePath"])
        rows = db.execute(
            "select payload_json from orchestration_v2_projection_provider_threads where thread_id=?", (tid,))
        for (p,) in rows:
            ref = (json.loads(p).get("nativeThreadRef") or {})
            if ref.get("driver") == "codex" and ref.get("nativeId"):
                codex.setdefault(ref["nativeId"], "main" if tid in seeds else "delegate")
        rows = db.execute(
            "select child_thread_id, provider_thread_id from orchestration_v2_projection_subagents "
            "where thread_id=?", (tid,))
        for child, ptid in rows:
            if child:
                queue.append(child)
            if ptid:
                r = db.execute(
                    "select payload_json from orchestration_v2_projection_provider_threads where provider_thread_id=?",
                    (ptid,)).fetchone()
                ref = (json.loads(r[0]).get("nativeThreadRef") or {}) if r else {}
                if ref.get("driver") == "codex" and ref.get("nativeId"):
                    codex.setdefault(ref["nativeId"], "delegate")
    titles = {tid: (threads.get(tid) or {}).get("title") for tid in seeds}
    return titles, worktrees, codex


def threads_for_pr(slug, number):
    threads, _ = t3_threads()
    return [tid for tid, t in threads.items() if (canonical(slug), number) in thread_prs(t)]


def pr_link_sessions(slug, pr_number, created_at):
    """Claude sessions that recorded a pr-link to this PR."""
    since = parse_ts(created_at).timestamp() - 86400
    files = [f for f in glob.glob(f"{CLAUDE_PROJECTS}/*/*.jsonl") if os.path.getmtime(f) >= since]
    repo = repo_by_slug(slug) or {"slug": slug}
    pats = [x for s in [repo["slug"], *repo.get("aliases", [])]
            for x in ("-e", f'"prUrl":"https://github.com/{s}/pull/{pr_number}"')]
    hits = set()
    for i in range(0, len(files), 200):
        r = subprocess.run(["grep", "-liF", *pats, *files[i:i + 200]], capture_output=True, text=True)
        hits.update(x for x in r.stdout.splitlines() if x)
    return hits


def linked_prs(path):
    r = subprocess.run(["grep", "-oE", r'"prUrl":"[^"]+"', path], capture_output=True, text=True)
    return set(r.stdout.split())


def subagents_of(main):
    out = []
    for sub in sorted(glob.glob(f"{main[: -len('.jsonl')]}/subagents/*.jsonl")):
        meta = load_json(sub[: -len(".jsonl")] + ".meta.json", {})
        out.append({"file": sub, "provider": "claude", "role": "subagent",
                    "agent_type": meta.get("agentType"), "parent": main})
    return out


def discover(unit):
    """Transcript files for the unit. A session found only through pr-links that links more than
    COORDINATOR_PRS PRs is a coordinator: it is read without its subagents and kept out of the totals,
    except for subagents that name the PR."""
    repo = repo_by_slug(unit.get("repo"))
    checkout = (repo or {}).get("checkout") or ""
    seeds = threads_for_pr(unit["repo"], unit["number"]) if unit["kind"] == "pr" else [unit["thread_id"]]
    titles, worktrees, codex_ids = t3_sources(seeds)
    in_worktrees = set()
    for wt in worktrees:
        in_worktrees.update(glob.glob(f"{claude_project_dir(wt)}/*.jsonl"))
    linked = pr_link_sessions(unit["repo"], unit["number"], unit["created_at"]) if unit["kind"] == "pr" else set()
    files = []
    for m in sorted(in_worktrees | linked):
        if m not in in_worktrees and len(linked_prs(m)) > COORDINATOR_PRS:
            files.append({"file": m, "provider": "claude", "role": "coordinator"})
            created = parse_ts(unit["created_at"]).timestamp() - 86400
            subs = [s for s in subagents_of(m) if os.path.getmtime(s["file"]) >= created]
            n = unit["number"]
            needles = [f"#{n}", f"pull/{n}", f"PR {n}", *issue_keys(repo, unit["title"])]
            if subs:
                pats = [x for k in needles for x in ("-e", k)]
                r = subprocess.run(["grep", "-lF", *pats, *[s["file"] for s in subs]], capture_output=True, text=True)
                named = set(r.stdout.split())
                files += [s for s in subs if s["file"] in named]
            continue
        files.append({"file": m, "provider": "claude", "role": "main"})
        files += subagents_of(m)
    for nid, role in sorted(codex_ids.items()):
        path = codex_rollout(nid)
        if path:
            files.append({"file": path, "provider": "codex", "role": role})

    # Codex sessions T3 does not link: `codex exec` runs, Codex children and approval reviewers. They
    # belong to the unit when they ran in one of its work directories, in a worktree named for its Jira
    # key, or when they name the PR or its branch. A Jira key alone in the text is not enough: git logs
    # quote keys. A session in the main checkout serves many units, so it is read as a coordinator.
    workdirs = set(worktrees) | {session_cwd(f["file"]) for f in files if f["role"] == "main" and f["provider"] == "claude"}
    workdirs.discard(None)
    have = {f["file"] for f in files}
    floor = iso(parse_ts(unit["created_at"]) - dt.timedelta(days=LOOKBACK_DAYS + 1))
    needles, keys = [], []
    if unit["kind"] == "pr":
        n = unit["number"]
        needles = [f"#{n}", f"pull/{n}", f"PR {n}", unit["branch"]]
        keys = [k.lower() for k in issue_keys(repo, unit["title"])]
    others = t3_codex_owners()
    for path, meta in sorted(codex_index().items()):
        cwd, start = meta.get("cwd") or "", meta.get("start") or ""
        if path in have or start < floor or start > unit["ended_at"]:
            continue
        native = re.search(r"([0-9a-f]{8}-[0-9a-f-]{27})\.jsonl", path)
        if native and native.group(1) in others:
            continue  # T3 links it to a thread outside this unit; that thread's unit reviews it
        inside = lambda dirs: any(cwd == d or cwd.startswith(d.rstrip("/") + "/") for d in dirs)  # noqa: E731
        if inside(workdirs) or (keys and any(k in os.path.basename(cwd).lower() for k in keys)):
            role = "delegate"
        elif needles and grep_any(path, needles):
            role = "coordinator" if checkout and cwd.rstrip("/") == checkout.rstrip("/") else "delegate"
        else:
            continue
        files.append({"file": path, "provider": "codex", "role": role, "agent_type": f"codex {meta.get('kind')}"})
    return titles, sorted(worktrees), files


# ---------------------------------------------------------------- parsing


def tool_summary(name, inp):
    if not isinstance(inp, dict):
        return clip(inp, 160)
    if name == "Bash":
        return clip(inp.get("command", ""), 200)
    if name in ("Read", "Write", "Edit", "NotebookEdit"):
        return inp.get("file_path", "")
    if name in ("Grep", "Glob"):
        return clip(f"{inp.get('pattern', '')} {inp.get('path', '')}", 160)
    if name == "Agent":
        return clip(f"[{inp.get('subagent_type', '')} {inp.get('model', '')}] {inp.get('description', '')}", 160)
    if name == "Skill":
        return clip(f"{inp.get('skill', '')} {inp.get('args', '')}", 160)
    return clip(json.dumps(inp, ensure_ascii=False), 160)


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def result_text(block):
    c = block.get("content")
    if isinstance(c, list):
        return " ".join(x.get("text", "") for x in c if isinstance(x, dict))
    return str(c or "")


class Segment:
    """Metrics and condensed lines for one transcript file inside a time window."""

    def __init__(self, src, start, end):
        self.src, self.start, self.end = src, start, end
        self.tokens = collections.Counter()
        self.models = collections.Counter()
        self.lines = []
        self.dialog = []
        self.first = self.last = None
        self.first_line = self.last_line = None
        self.human = self.peer = self.interrupts = self.compactions = self.api_errors = 0
        self.tool_calls = self.tool_errors = 0
        self.errors_by_tool = collections.Counter()
        self.commands = collections.Counter()
        self.command_errors = collections.Counter()
        self.long_tools = []
        self.agent_seconds = 0.0
        self.subagent_spawns = collections.Counter()
        self.prs_in_session = set()
        self.flags = []
        self.versions = collections.Counter()
        self.codex_model = "codex"
        self.final_text = ""
        self.prompt = ""

    def in_window(self, t):
        return t is not None and (self.start is None or t > self.start) and t <= self.end

    def tick(self, t, line_no, human=False):
        if self.last is not None:
            gap = (t - self.last).total_seconds()
            if not human and gap > 0:
                self.agent_seconds += min(gap, IDLE_CAP_S)
        if self.first is None:
            self.first, self.first_line = t, line_no
        self.last, self.last_line = t, line_no

    def add(self, line_no, t, text):
        stamp = t.astimezone(dt.timezone.utc).strftime("%m-%d %H:%MZ") if t else ""
        self.lines.append(f"[L{line_no} {stamp}] {text}")

    def say(self, line_no, t, who, text):
        stamp = t.astimezone(dt.timezone.utc).strftime("%m-%d %H:%MZ") if t else ""
        self.dialog.append(f"[L{line_no} {stamp}] {who}: {text}")

    def usage(self, inp=0, cache_write=0, cache_read=0, out=0, model=None):
        self.tokens.update({"input": inp, "cache_write": cache_write, "cache_read": cache_read, "output": out})
        if model and not model.startswith("<"):
            self.models[model] += inp + cache_write + cache_read + out

    def weighted(self):
        return round(sum(self.tokens[k] * w for k, w in WEIGHTS.items()))

    def summary(self):
        repeated = [
            {"command": c, "runs": n, "errors": self.command_errors[c]}
            for c, n in self.commands.most_common() if n >= 3
        ][:10]
        return {
            "file": self.src["file"],
            "provider": self.src["provider"],
            "role": self.src["role"],
            "agent_type": self.src.get("agent_type"),
            "window": [iso(self.first), iso(self.last)],
            "lines": [self.first_line, self.last_line],
            "prs_in_session": sorted(self.prs_in_session),
            "models": dict(self.models),
            "agent_versions": dict(self.versions),
            "tokens": dict(self.tokens),
            "weighted_tokens": self.weighted(),
            "agent_minutes": round(self.agent_seconds / 60, 1),
            "wall_minutes": round((self.last - self.first).total_seconds() / 60, 1) if self.first else 0,
            "human_messages": self.human,
            "peer_agent_messages": self.peer,
            "interrupts": self.interrupts,
            "tool_calls": self.tool_calls,
            "tool_errors": self.tool_errors,
            "errors_by_tool": dict(self.errors_by_tool.most_common(10)),
            "compactions": self.compactions,
            "api_errors": self.api_errors,
            "subagent_spawns": dict(self.subagent_spawns),
            "repeated_commands": repeated,
            "long_tool_calls": sorted(self.long_tools, key=lambda x: -x["minutes"])[:8],
        }


def parse_claude(src, start, end):
    seg = Segment(src, start, end)
    seen_msgs, pending = set(), {}
    last_t = None
    with open(src["file"], errors="replace") as f:
        for line_no, raw in enumerate(f, 1):
            try:
                d = json.loads(raw)
            except json.JSONDecodeError:
                continue
            typ = d.get("type")
            if typ == "pr-link":
                seg.prs_in_session.add(d.get("prNumber"))
                continue
            t = parse_ts(d.get("timestamp")) or last_t
            last_t = t
            if typ not in ("assistant", "user", "system") or not seg.in_window(t):
                continue
            if typ == "system":
                if d.get("subtype") == "compact_boundary":
                    seg.compactions += 1
                    meta = d.get("compactMetadata") or {}
                    how = f"manual /compact by {OWNER}" if meta.get("trigger") == "manual" else f"automatic ({meta.get('trigger')})"
                    seg.add(line_no, t, f"--- compaction, {how}, {meta.get('preTokens')} tokens ---")
                    seg.say(line_no, t, "SYSTEM", f"context compacted, {how}")
                continue
            msg = d.get("message") or {}
            content = msg.get("content")
            if typ == "assistant":
                seg.tick(t, line_no)
                if d.get("version"):
                    seg.versions[f"claude-code {d['version']}"] += 1
                mid = msg.get("id")
                if mid and mid not in seen_msgs:
                    seen_msgs.add(mid)
                    u = msg.get("usage") or {}
                    seg.usage(u.get("input_tokens", 0), u.get("cache_creation_input_tokens", 0),
                              u.get("cache_read_input_tokens", 0), u.get("output_tokens", 0), msg.get("model"))
                for b in content if isinstance(content, list) else []:
                    if b.get("type") == "text" and b.get("text", "").strip():
                        txt = b["text"]
                        if txt.startswith(("API Error", "Failed to authenticate")):
                            seg.api_errors += 1
                        seg.final_text = txt
                        seg.add(line_no, t, "A: " + clip(txt, 900))
                        seg.say(line_no, t, "AGENT", txt.strip()[:DIALOG_TEXT_CAP])
                    elif b.get("type") == "tool_use":
                        name, inp = b.get("name", "?"), b.get("input")
                        seg.tool_calls += 1
                        summary = tool_summary(name, inp)
                        pending[b.get("id")] = (name, summary, t, line_no)
                        if name == "Bash":
                            seg.commands[summary] += 1
                        if name == "Agent" and isinstance(inp, dict):
                            seg.subagent_spawns[inp.get("model") or inp.get("subagent_type") or "default"] += 1
                        seg.add(line_no, t, f"{name}: {summary}")
                        if name in DELEGATING_TOOLS or name.endswith(DELEGATING_TOOLS):
                            seg.say(line_no, t, "AGENT → delegates", f"{name}: {summary}")
                continue
            # user
            if isinstance(content, list) and any(b.get("type") == "tool_result" for b in content if isinstance(b, dict)):
                seg.tick(t, line_no)
                for b in content:
                    if not isinstance(b, dict) or b.get("type") != "tool_result":
                        continue
                    name, summary, t0, l0 = pending.pop(b.get("tool_use_id"), ("?", "", None, None))
                    if t0 and t:
                        mins = (t - t0).total_seconds() / 60
                        if mins >= 3:
                            seg.long_tools.append({"tool": name, "call": summary, "minutes": round(mins, 1), "line": l0})
                    if b.get("is_error"):
                        seg.tool_errors += 1
                        seg.errors_by_tool[name] += 1
                        if name == "Bash":
                            seg.command_errors[summary] += 1
                        seg.add(line_no, t, "  ✗ " + clip(result_text(b), 400))
                continue
            text = text_of(content)
            if "[Request interrupted" in text:
                seg.interrupts += 1
                seg.add(line_no, t, "!! INTERRUPTED BY HUMAN")
                seg.say(line_no, t, OWNER_TAG, text.strip()[:DIALOG_TEXT_CAP])
                seg.tick(t, line_no)
                continue
            stripped = text.lstrip()
            if d.get("isMeta") or not stripped or stripped.startswith(SYNTHETIC_PREFIXES):
                seg.tick(t, line_no)
                continue
            if stripped.startswith(EVENT_PREFIXES):
                seg.tick(t, line_no, human=True)
                seg.add(line_no, t, "EVENT: " + clip(stripped, 300))
                seg.say(line_no, t, "EVENT", clip(stripped, 300))
                continue
            if stripped.startswith(PEER_PREFIXES):
                seg.tick(t, line_no, human=True)
                seg.peer += 1
                seg.add(line_no, t, "PEER AGENT: " + clip(stripped, 1500))
                seg.say(line_no, t, "OTHER AGENT", stripped[:DIALOG_TEXT_CAP])
                continue
            if src["role"] not in ("main", "coordinator"):
                seg.tick(t, line_no)
                if not seg.prompt:
                    seg.prompt = text
                    seg.add(line_no, t, "BRIEF: " + clip(text, 1500))
                continue
            seg.tick(t, line_no, human=True)
            seg.human += 1
            if stripped.lower().startswith(FLAG_PREFIX):
                seg.flags.append({"file": src["file"], "line": line_no, "at": iso(t), "text": clip(stripped, 500)})
                seg.add(line_no, t, f"⚑ {OWNER_TAG} RETRO FLAG: " + clip(text, 3000))
                seg.say(line_no, t, f"{OWNER_TAG} ⚑ RETRO FLAG", text.strip()[:DIALOG_TEXT_CAP])
                continue
            seg.add(line_no, t, "HUMAN: " + clip(text, 3000))
            seg.say(line_no, t, OWNER_TAG, text.strip()[:DIALOG_TEXT_CAP])
    return seg


EXIT_RE = re.compile(r'"exit_code"\s*:\s*(-?\d+)')


def parse_codex(src, start, end):
    seg = Segment(src, start, end)
    calls = {}
    codex_version = None
    with open_transcript(src["file"]) as f:
        for line_no, raw in enumerate(f, 1):
            try:
                d = json.loads(raw)
            except json.JSONDecodeError:
                continue
            t = parse_ts(d.get("timestamp"))
            typ, p = d.get("type"), d.get("payload") or {}
            if typ == "session_meta" and p.get("cli_version"):
                codex_version = f"codex {p['cli_version']}"
                continue
            if typ == "event_msg" and p.get("type") == "thread_settings_applied":
                seg.codex_model = (p.get("thread_settings") or {}).get("model") or seg.codex_model
                continue
            if not seg.in_window(t):
                continue
            if typ == "token_usage_record" and codex_version:
                seg.versions[codex_version] += 1
            if typ == "token_usage_record":
                u = p.get("usage") or {}
                cached = u.get("cached_input_tokens", 0)
                seg.usage(u.get("input_tokens", 0) - cached, u.get("cache_write_input_tokens", 0), cached,
                          u.get("output_tokens", 0), seg.codex_model)
                continue
            if typ == "event_msg" and p.get("type") == "task_complete":
                seg.final_text = p.get("last_agent_message") or seg.final_text
                continue
            if typ != "response_item":
                continue
            pt = p.get("type")
            if pt == "message":
                text = text_of([{"type": "text", "text": c.get("text", "")} for c in p.get("content") or []])
                stripped = text.lstrip()
                if p.get("role") == "user" and stripped and not stripped.startswith(("<", "#")):
                    if src["role"] not in ("main", "coordinator"):
                        seg.tick(t, line_no)
                        if not seg.prompt:
                            seg.prompt = text
                            seg.add(line_no, t, "BRIEF: " + clip(text, 1500))
                    elif stripped.startswith(PEER_PREFIXES + EVENT_PREFIXES):
                        seg.tick(t, line_no, human=True)
                        seg.peer += stripped.startswith(PEER_PREFIXES)
                        seg.add(line_no, t, "PEER AGENT: " + clip(stripped, 1500))
                        seg.say(line_no, t, "OTHER AGENT", stripped[:DIALOG_TEXT_CAP])
                    else:
                        seg.tick(t, line_no, human=True)
                        seg.human += 1
                        if stripped.lower().startswith(FLAG_PREFIX):
                            seg.flags.append({"file": src["file"], "line": line_no, "at": iso(t), "text": clip(stripped, 500)})
                            seg.add(line_no, t, f"⚑ {OWNER_TAG} RETRO FLAG: " + clip(text, 3000))
                            seg.say(line_no, t, f"{OWNER_TAG} ⚑ RETRO FLAG", stripped[:DIALOG_TEXT_CAP])
                        else:
                            seg.add(line_no, t, "HUMAN: " + clip(text, 3000))
                            seg.say(line_no, t, OWNER_TAG, stripped[:DIALOG_TEXT_CAP])
                elif p.get("role") == "assistant" and text.strip():
                    seg.tick(t, line_no)
                    seg.final_text = text
                    seg.add(line_no, t, "A: " + clip(text, 900))
                    seg.say(line_no, t, "AGENT", text.strip()[:DIALOG_TEXT_CAP])
            elif pt in ("custom_tool_call", "function_call"):
                seg.tick(t, line_no)
                seg.tool_calls += 1
                summary = clip(p.get("input") or p.get("arguments") or "", 200)
                calls[p.get("call_id")] = (p.get("name", "?"), summary, t, line_no)
                seg.add(line_no, t, f"{p.get('name')}: {summary}")
            elif pt in ("custom_tool_call_output", "function_call_output"):
                seg.tick(t, line_no)
                name, summary, t0, l0 = calls.pop(p.get("call_id"), ("?", "", None, None))
                out = p.get("output")
                out = json.dumps(out, ensure_ascii=False) if not isinstance(out, str) else out
                codes = [int(c) for c in EXIT_RE.findall(out)]
                if t0 and t and (t - t0).total_seconds() >= 180:
                    seg.long_tools.append({"tool": name, "call": summary, "minutes": round((t - t0).total_seconds() / 60, 1), "line": l0})
                if any(c != 0 for c in codes):
                    seg.tool_errors += 1
                    seg.errors_by_tool[name] += 1
                    seg.add(line_no, t, "  ✗ " + clip(out, 400))
    return seg


# ---------------------------------------------------------------- commands


def done_keys():
    return {os.path.basename(f)[:-5] for f in glob.glob(f"{ROOT}/data/faults/*.json")}


REVERTS = f"{ROOT}/data/reverts.json"


def find_reverts():
    """The owner's PRs that a merged PR in the same repo reverted:
    {unit key: {revert_pr, reverted_at, revert_author, revert_title}}."""
    found = {}
    for r in REPOS:
        repo, since = r["slug"], r["since"][:10]
        mine = {p["number"] for p in gh("pr", "list", "-R", repo, "--state", "merged", "--author", CONFIG["author"],
                                         "--limit", "1000", "--json", "number")}
        for p in gh("pr", "list", "-R", repo, "--state", "merged", "--search", f"revert in:title merged:>={since}",
                    "--limit", "500", "--json", "number,title,body,mergedAt,author"):
            text = f"{p['title']}\n{p['body'] or ''}"
            nums = {int(n) for n in re.findall(r"#(\d+)", text)}
            for sha in re.findall(r"reverts commit ([0-9a-f]{7,40})", text, re.I):
                nums |= set(gh("api", f"repos/{repo}/commits/{sha}/pulls", "--jq", "[.[].number]") or [])
            for n in sorted((nums - {p["number"]}) & mine):
                found[unit_key(r, n)] = {"revert_pr": p["number"], "reverted_at": p["mergedAt"],
                                         "revert_author": p["author"]["login"], "revert_title": p["title"]}
    return found


def natural(key):
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", key)]


def revert_review_due():
    """Reverted units that already have a fault file without a review of the revert."""
    due = []
    for key, r in load_json(REVERTS, {}).items():
        d = load_json(f"{ROOT}/data/faults/{key}.json", None)
        if d is not None and (d.get("revert_reviewed") or {}).get("revert_pr") != r["revert_pr"]:
            due.append(key)
    return due


def cmd_reverts(args):
    found = find_reverts()
    known = load_json(REVERTS, {})
    for key, r in found.items():
        known.setdefault(key, {**r, "found_at": iso(dt.datetime.now(dt.timezone.utc))})
    with open(REVERTS, "w") as f:
        json.dump(dict(sorted(known.items(), key=lambda kv: natural(kv[0]))), f, indent=2)
    due = revert_review_due()
    done = done_keys()
    for key, r in known.items():
        state = "revert review due" if key in due else "reviewed" if key in done else "unit not reviewed yet"
        print(f"#{key} reverted by #{r['revert_pr']} ({r['revert_author']}, {r['reverted_at'][:10]}): {state}")
    print(json.dumps(due))
    print(f"# {len(known)} reverted PRs, {len(due)} need a revert review", file=sys.stderr)


def cmd_pending(args):
    done = done_keys()
    todo = [u for u in list_units() if u["key"] not in done]
    print(json.dumps(todo[: args.limit or CONFIG["daily_cap"]], indent=2))
    print(f"# {len(todo)} pending in total", file=sys.stderr)


KEY_MARKS = ("HUMAN:", "PEER AGENT:", "INTERRUPTED", "compaction", "✗", "BRIEF:", "RETRO FLAG")


def condense(segments, level):
    """Level 0 keeps every main-session line; 1 drops successful tool calls from main sessions;
    2 also shortens assistant text and coordinator sessions to key lines; 3 keeps only key lines."""
    out = []
    for s in segments:
        sm = s.summary()
        role = s.src["role"]
        head = f"## {role} ({s.src['provider']}{', ' + s.src['agent_type'] if s.src.get('agent_type') else ''})"
        out += [head, f"file: {s.src['file']}",
                f"window {sm['window'][0]} → {sm['window'][1]}, {sm['agent_minutes']} agent-min, "
                f"{sm['weighted_tokens']:,} weighted tokens, {sm['tool_calls']} tools / {sm['tool_errors']} errors, "
                f"PRs in session: {sm['prs_in_session'][:20]}", ""]
        if role in ("main", "coordinator"):
            for ln in s.lines:
                key = any(m in ln for m in KEY_MARKS) or "EVENT:" in ln
                is_text = "] A: " in ln
                if level >= 3 and not key:
                    continue
                if (level >= 1 or role == "coordinator") and not key and not is_text:
                    continue
                if level >= 2 and is_text:
                    ln = clip(ln, 320)
                if level >= 2 and role == "coordinator" and not key:
                    continue
                out.append(ln)
        else:
            if level < 3:
                out += [clip(ln, 600) for ln in s.lines if any(m in ln for m in KEY_MARKS)]
                out.append("FINAL: " + clip(s.final_text, 1500 if level < 2 else 400))
        out.append("")
    return out


def unit_label(unit):
    if unit["kind"] == "pr":
        return f"PR {unit['key']} in {unit['repo']} ({unit['status']})"
    return f"thread {unit['key']} in {unit.get('repo') or 'an unconfigured repo'} (no PR, idle)"


def write_conversation(unit, segments):
    """The dialogue only: the owner, the agent's replies, other agents, events. Untruncated up to the cap."""
    def render(cap):
        out = [f"# Conversation behind {unit_label(unit)}: {unit['title']}", "",
               f"Every message from {OWNER} (labelled {OWNER_TAG}) and other agents, and every text the agent wrote, "
               "in order per session. "
               "Tool calls are left out except delegation; condensed.md has them. [L<n>] is the raw line. Times are UTC.",
               ""]
        for s in segments:
            if s.src["role"] not in ("main", "coordinator") or not s.dialog:
                continue
            sm = s.summary()
            out += [f"## {s.src['role']} session", f"file: {s.src['file']}",
                    f"this review's part: lines {sm['lines'][0]}–{sm['lines'][1]}, {sm['window'][0]} → {sm['window'][1]}. "
                    f"Lines outside it belong to other reviews. PRs in session: {sm['prs_in_session'][:20]}", ""]
            for ln in s.dialog:
                out.append(ln if len(ln) <= cap else ln[:cap] + " …[cut, read the raw line]")
                out.append("")
        return "\n".join(out)
    cap = DIALOG_TEXT_CAP + 40
    text = render(cap)
    while len(text) > DIALOG_BUDGET and cap > 600:
        cap //= 2
        text = render(cap)
    with open(f"{ROOT}/cache/{unit['key']}/conversation.md", "w") as f:
        f.write(text)


def is_human_line(d):
    if d.get("type") != "user" or d.get("isMeta"):
        return False
    c = (d.get("message") or {}).get("content")
    if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
        return False
    text = text_of(c).lstrip()
    return bool(text) and not text.startswith(SYNTHETIC_PREFIXES + EVENT_PREFIXES + PEER_PREFIXES)


def window_end(src, ended):
    """A unit's part of a session runs past the merge to the agent's last reply before the owner's next
    message, so the merge report belongs to the PR it reports on. Capped at TAIL_CAP after the end."""
    if src["provider"] != "claude" or src["role"] == "coordinator":
        return ended
    cap, end = ended + TAIL_CAP, ended
    with open(src["file"], errors="replace") as f:
        for raw in f:
            if '"timestamp"' not in raw:
                continue
            try:
                d = json.loads(raw)
            except json.JSONDecodeError:
                continue
            t = parse_ts(d.get("timestamp"))
            if t is None or t <= ended:
                continue
            if t > cap or is_human_line(d):
                break
            end = t
    return end


def claimed_window(file_claims, key, role, created, end, ignore):
    """Each message of a transcript file belongs to exactly one review. A unit that already claimed a
    range of the file gets the same range again (a retry); otherwise it gets what follows the last claim,
    up to its end, and never more than a few days before it started."""
    for c in file_claims:
        if str(c["pr"]) == key and not ignore:
            return parse_ts(c["from"]), parse_ts(c["to"])
    floor = created - dt.timedelta(days=1 if role == "coordinator" else LOOKBACK_DAYS)
    last = max((parse_ts(c["to"]) for c in file_claims), default=None) if not ignore else None
    return (max(last, floor) if last else floor), end


def git_show_at(repo, when, path, ref):
    commit = subprocess.run(["git", "-C", repo, "rev-list", "-1", f"--before={iso(when)}", ref],
                            capture_output=True, text=True).stdout.strip()
    if not commit:
        return None, None
    out = subprocess.run(["git", "-C", repo, "show", f"{commit}:{path}"], capture_output=True, text=True)
    return commit[:10], (out.stdout if out.returncode == 0 else None)


def write_instructions(unit, segments):
    """The instructions in force when the work started, so a rule-ignored fault cites a rule
    that existed at the time."""
    mains = [s for s in segments if s.src["role"] == "main"] or segments
    lines = [f"# Instructions in force for {unit_label(unit)}", ""]
    if not mains:
        lines.append("No sessions.")
    else:
        when = min(s.first for s in mains)
        lines += [f"Work started {iso(when)}.", ""]
        commit, text = git_show_at(ROOT, when, "mirror/.claude/CLAUDE.md", "HEAD")
        lines.append("## Personal ~/.claude/CLAUDE.md")
        if text is None:
            lines += ["", f"UNKNOWN: no snapshot of {OWNER}'s personal agent files exists from before this work. "
                      "Do not log `rule-ignored` against personal CLAUDE.md, memory or personal skills here; "
                      "the memory index the agent saw is in the raw transcript (search for `# Memory index`).", ""]
        else:
            lines += [f"(data repo snapshot {commit}; memory and personal skills at the same commit under mirror/)",
                      "", text, ""]
        repo = repo_by_slug(unit.get("repo"))
        if not repo or not repo["checkout"]:
            lines += ["## Repo instructions", "", "Unknown: the unit's repo has no checkout in config.json.", ""]
        else:
            ref = f"origin/{repo['default_branch']}"
            for path in repo.get("instructions") or ["AGENTS.md"]:
                commit, text = git_show_at(repo["checkout"], when, path, ref)
                lines.append(f"## {repo['slug']} {path} ({ref} at the time)")
                if text is None:
                    lines += ["", "Not found.", ""]
                else:
                    lines += [f"(commit {commit}; other repo instructions: "
                              f"`git -C {repo['checkout']} show {commit}:<path>`)", "", text, ""]
    with open(f"{ROOT}/cache/{unit['key']}/instructions.md", "w") as f:
        f.write("\n".join(lines))


def cmd_extract(args):
    unit = resolve_unit(args.key)
    key = unit["key"]
    lock = open(LOCK, "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    ended = parse_ts(unit["ended_at"])
    titles, worktrees, files = discover(unit)
    claims = load_json(CLAIMS, {})
    created = parse_ts(unit["created_at"])
    segments = []
    covered_by = set()
    for src in files:
        covered_by.update(str(c["pr"]) for c in claims.get(src["file"], []) if str(c["pr"]) != key)
        start, end = claimed_window(claims.get(src["file"], []), key, src["role"], created,
                                    window_end(src, ended), args.ignore_cursor)
        if start is not None and start >= end:
            continue
        seg = (parse_claude if src["provider"] == "claude" else parse_codex)(src, start, end)
        if seg.first is not None:
            seg.claim = {"pr": key, "from": iso(start), "to": iso(end)}
            segments.append(seg)
    order = {"main": 0, "coordinator": 1, "subagent": 2, "delegate": 3}
    segments.sort(key=lambda s: (order[s.src["role"]], s.first))

    keys = ("weighted_tokens", "agent_minutes", "human_messages", "peer_agent_messages", "interrupts",
            "tool_calls", "tool_errors", "compactions", "api_errors")
    totals = collections.Counter({k: 0 for k in keys})
    errors_by_tool, models, versions = collections.Counter(), collections.Counter(), collections.Counter()
    flags = []
    for s in segments:
        flags += s.flags
        if s.src["role"] == "coordinator":
            continue
        sm = s.summary()
        for k in keys:
            totals[k] += sm[k]
        errors_by_tool.update(sm["errors_by_tool"])
        models.update(sm["models"])
        versions.update(sm["agent_versions"])
    mains = [s for s in segments if s.src["role"] == "main"]
    metrics = {
        "key": key,
        "kind": unit["kind"],
        "repo": unit.get("repo"),
        "status": unit["status"],
        "pr": unit.get("number"),
        "title": unit["title"],
        "created_at": unit["created_at"],
        "ended_at": unit["ended_at"],
        "diff": unit.get("diff"),
        "t3_threads": titles,
        "worktrees": worktrees,
        "has_transcript": bool(segments),
        "covered_by": sorted(covered_by) if not segments else [],
        "models": dict(models.most_common()),
        "agent_versions": dict(versions.most_common()),
        "owner_flags": flags,
        "reverted": load_json(REVERTS, {}).get(unit["key"]),
        "totals": {
            **{k: round(v, 1) for k, v in totals.items()},
            "agent_minutes_main": round(sum(s.agent_seconds for s in mains) / 60, 1),
            "subagent_runs": sum(1 for s in segments if s.src["role"] == "subagent"),
            "codex_delegates": sum(1 for s in segments if s.src["role"] == "delegate"),
            "errors_by_tool": dict(errors_by_tool.most_common(10)),
            "coordinator_sessions": sum(1 for s in segments if s.src["role"] == "coordinator"),
        },
        "sessions": [s.summary() for s in segments],
    }
    write_json(f"{ROOT}/data/metrics/{key}.json", metrics)

    diff = unit.get("diff")
    out = [f"# {unit_label(unit)}: {unit['title']}",
           f"created {unit['created_at']}, ended {unit['ended_at']}"
           + (f", +{diff['additions']}/-{diff['deletions']} in {diff['files']} files" if diff else ""),
           f"Totals: {json.dumps(metrics['totals'])}", "",
           "Line refs [L<n>] are line numbers in the raw file named in each section header. Times are UTC. "
           "Successful tool results are omitted; failures are marked ✗. Coordinator sessions are shared "
           "with other reviews and are not in the totals.", ""]
    body = condense(segments, level=0)
    level = 0
    while len("\n".join(body)) > CONDENSED_BUDGET and level < 3:
        level += 1
        body = condense(segments, level)
    if level:
        out.append(f"NOTE: shortened at level {level} to fit the budget; read the raw files for the omitted lines.\n")
    os.makedirs(f"{ROOT}/cache/{key}", exist_ok=True)
    with open(f"{ROOT}/cache/{key}/condensed.md", "w") as f:
        f.write("\n".join(out + body))

    write_conversation(unit, segments)
    write_instructions(unit, segments)

    if not args.no_cursor:
        for s in segments:
            if not any(str(c["pr"]) == key for c in claims.setdefault(s.src["file"], [])):
                claims[s.src["file"]].append(s.claim)
        write_json(CLAIMS, claims)
    fcntl.flock(lock, fcntl.LOCK_UN)
    print(json.dumps({"key": key, "kind": unit["kind"], "status": unit["status"], "segments": len(segments),
                      "condensed_kb": os.path.getsize(f"{ROOT}/cache/{key}/condensed.md") // 1024,
                      "conversation_kb": os.path.getsize(f"{ROOT}/cache/{key}/conversation.md") // 1024,
                      "owner_flags": len(flags), "covered_by": metrics["covered_by"],
                      "totals": metrics["totals"]}, indent=2))


def cmd_validate(args):
    key = args.key
    path = f"{ROOT}/data/faults/{key}.json"
    problems = []
    try:
        d = json.load(open(path))
    except Exception as e:  # noqa: BLE001
        sys.exit(f"INVALID {path}: {e}")
    for k in ("key", "title", "ended_at", "analyzed_at", "analyzer", "summary", "faults", "flags_reviewed"):
        if k not in d:
            problems.append(f"missing {k}")
    m = load_json(f"{ROOT}/data/metrics/{key}.json", {})
    for k in ("key", "title", "ended_at"):
        if m and d.get(k) != m.get(k):
            problems.append(f"{k} must match data/metrics/{key}.json")
    ids = set()
    for i, flt in enumerate(d.get("faults", [])):
        for k in ("id", "category", "tag", "tag_definition", "title", "what_happened", "evidence",
                  "cost", "severity", "root_cause", "existing_rule", "harmful_instruction", "fix_target", "fix_idea"):
            if k not in flt:
                problems.append(f"fault {i} missing {k}")
        if not str(flt.get("id", "")).startswith(f"{key}-"):
            problems.append(f"fault {i} id must start with '{key}-'")
        ids.add(flt.get("id"))
        if flt.get("category") not in FAULT_CATEGORIES:
            problems.append(f"fault {i} category {flt.get('category')!r} not in {sorted(FAULT_CATEGORIES)}")
        if flt.get("fix_target") not in FIX_TARGETS:
            problems.append(f"fault {i} fix_target {flt.get('fix_target')!r} not in {sorted(FIX_TARGETS)}")
        if flt.get("severity") not in ("low", "medium", "high"):
            problems.append(f"fault {i} severity must be low|medium|high")
        if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", str(flt.get("tag", ""))):
            problems.append(f"fault {i} tag must be a kebab-case slug")
        if not flt.get("evidence") or not all("file" in e and "line" in e for e in flt.get("evidence", [])):
            problems.append(f"fault {i} needs evidence entries with file and line")
    ranges = collections.defaultdict(list)
    revert = load_json(REVERTS, {}).get(key)
    sources = [m] + ([load_json(f"{ROOT}/data/metrics/{k}.json", {}) for k in m.get("covered_by", [])] if revert else [])
    for src in sources:
        for sess in src.get("sessions", []):
            if sess.get("lines") and sess["lines"][0] is not None:
                ranges[sess["file"]].append(sess["lines"])
    for i, flt in enumerate(d.get("faults", [])):
        for e in flt.get("evidence", []):
            f, line = str(e.get("file", "")), e.get("line")
            if not f.endswith(".jsonl"):
                continue
            if f not in ranges:
                problems.append(f"fault {i} cites {f}, which is not part of this review")
            elif not isinstance(line, int) or not any(a - 3 <= line <= b + 3 for a, b in ranges[f]):
                problems.append(f"fault {i} cites {os.path.basename(f)}:{line}, outside this review's lines {ranges[f]}")
    reviewed = {(r.get("file"), r.get("line")) for r in d.get("flags_reviewed", [])}
    for fl in m.get("owner_flags", m.get("juri_flags", [])):
        if (fl["file"], fl["line"]) not in reviewed:
            problems.append(f"{OWNER}'s retro flag at {os.path.basename(fl['file'])}:{fl['line']} has no flags_reviewed entry")
    for r in d.get("flags_reviewed", []):
        if not r.get("outcome"):
            problems.append(f"flags_reviewed entry at line {r.get('line')} needs an outcome")
    if revert:
        rr = d.get("revert_reviewed") or {}
        outcome = str(rr.get("outcome", ""))
        if rr.get("revert_pr") != revert["revert_pr"] or not outcome:
            problems.append(f"reverted by #{revert['revert_pr']}: needs revert_reviewed with that revert_pr and an outcome")
        elif outcome.startswith("fault "):
            fid = outcome.split()[1]
            hit = [f for f in d.get("faults", []) if f.get("id") == fid]
            if not hit or hit[0].get("reverted_by") != revert["revert_pr"]:
                problems.append(f"revert_reviewed names {fid}, which needs \"reverted_by\": {revert['revert_pr']}")
        elif not outcome.startswith("not an agent fault: "):
            problems.append("revert_reviewed outcome must be 'fault <id>' or 'not an agent fault: <reason>'")
    if problems:
        sys.exit("INVALID\n" + "\n".join(problems))
    print(f"OK {path}: {len(d['faults'])} faults, {len(d.get('flags_reviewed', []))} flags reviewed")


def labels():
    out = {}
    path = f"{ROOT}/data/labels.jsonl"
    if os.path.exists(path):
        for line in open(path):
            if line.strip():
                r = json.loads(line)
                out[r["id"]] = r
    return out


def all_faults(include_wrong=False):
    """Fault files with their metrics. Faults the owner labelled wrong are dropped unless asked for."""
    wrong = {i for i, r in labels().items() if r["label"] == "wrong"}
    for path in sorted(glob.glob(f"{ROOT}/data/faults/*.json")):
        d = json.load(open(path))
        if not include_wrong:
            d["faults"] = [f for f in d.get("faults", []) if f.get("id") not in wrong]
        m = load_json(f"{ROOT}/data/metrics/{os.path.basename(path)[:-5]}.json", {})
        yield d, m


def metrics_repo(m):
    """The repo a unit worked in. Units reviewed before the loop knew several repos belong to the first."""
    if "repo" in m:
        return m["repo"]
    return REPOS[0]["slug"] if REPOS else None


def in_range(m, since, until, d=None, by="ended", repo=None):
    """by="ended" dates a unit by when its work ended; by="reviewed" by when its retro ran."""
    when = (d or {}).get("analyzed_at", "") if by == "reviewed" else m.get("ended_at", "")
    if repo and (metrics_repo(m) or "").lower() != repo.lower():
        return False
    return (not since or when >= since) and (not until or when < until)


def cmd_tags(args):
    count, cost, defs, cats, last = collections.Counter(), collections.Counter(), {}, {}, {}
    repos = collections.defaultdict(collections.Counter)
    for d, m in all_faults():
        if not in_range(m, args.since, args.until, d, args.by, args.repo):
            continue
        for flt in d.get("faults", []):
            tag = flt["tag"]
            count[tag] += 1
            cost[tag] += (flt.get("cost") or {}).get("agent_minutes") or 0
            defs.setdefault(tag, flt.get("tag_definition", ""))
            cats.setdefault(tag, flt.get("category"))
            last[tag] = max(last.get(tag, ""), m.get("ended_at", ""))
            repos[tag][(metrics_repo(m) or "?").split("/")[-1]] += 1
    print("| tag | category | faults | repos | est. agent-min lost | last seen | definition |")
    print("|---|---|---|---|---|---|---|")
    for tag, n in count.most_common():
        where = ", ".join(f"{r} {c}" for r, c in repos[tag].most_common())
        print(f"| {tag} | {cats[tag]} | {n} | {where} | {round(cost[tag])} | {last[tag][:10]} | {defs[tag]} |")


def cmd_faults(args):
    """One line per fault, with its id and the owner's label, for labelling."""
    lab = labels()
    for d, m in all_faults(include_wrong=True):
        if not in_range(m, args.since, args.until, d, args.by, args.repo):
            continue
        for flt in d.get("faults", []):
            mark = lab.get(flt["id"], {}).get("label", "-")
            print(f"{flt['id']:<14} {mark:<6} {flt['severity']:<7} {flt['category']:<18} {flt['tag']:<34} {flt['title']}")


def cmd_label(args):
    known = {f["id"] for d, _ in all_faults(include_wrong=True) for f in d.get("faults", [])}
    if args.id not in known:
        sys.exit(f"no fault with id {args.id}")
    with open(f"{ROOT}/data/labels.jsonl", "a") as f:
        f.write(json.dumps({"id": args.id, "label": args.label, "note": " ".join(args.note),
                            "at": iso(dt.datetime.now(dt.timezone.utc))}) + "\n")
    print(f"{args.id}: {args.label}")


def week_of(ts):
    d = parse_ts(ts).date()
    return (d - dt.timedelta(days=d.weekday())).isoformat()


def cmd_stats(args):
    weeks = collections.defaultdict(lambda: {"units": 0, "tok": [], "min": [], "human": 0, "intr": 0,
                                             "faults": collections.Counter(), "no_tx": 0, "reverted": 0})
    reverted = load_json(REVERTS, {})
    for d, m in all_faults():
        if not in_range(m, args.since, args.until, d, args.by, args.repo):
            continue
        w = weeks[week_of(m["ended_at"])]
        w["units"] += 1
        w["reverted"] += m["key"] in reverted
        if not m.get("has_transcript"):
            w["no_tx"] += 1
            continue
        t = m["totals"]
        w["tok"].append(t.get("weighted_tokens", 0))
        w["min"].append(t.get("agent_minutes_main", 0))
        w["human"] += t.get("human_messages", 0)
        w["intr"] += t.get("interrupts", 0)
        for flt in d.get("faults", []):
            w["faults"][flt["category"]] += 1
    cats = sorted(FAULT_CATEGORIES)
    print("Per reviewed unit (merged PR, closed PR or abandoned thread) with a transcript; "
          f"faults {OWNER} labelled wrong are left out.")
    print("| week | units | reverted | no transcript | median Mtok (weighted) | median agent-min | human msgs | interrupts | "
          + " | ".join(cats) + " |")
    print("|" + "---|" * (8 + len(cats)))
    for wk in sorted(weeks):
        w = weeks[wk]
        n = max(len(w["tok"]), 1)
        med_t = statistics.median(w["tok"]) / 1e6 if w["tok"] else 0
        med_m = statistics.median(w["min"]) if w["min"] else 0
        print(f"| {wk} | {w['units']} | {w['reverted']} | {w['no_tx']} | {med_t:.1f} | {med_m:.0f} | {w['human'] / n:.1f} | {w['intr'] / n:.1f} | "
              + " | ".join(f"{w['faults'][c] / n:.2f}" for c in cats) + " |")


def cmd_trend(args):
    split = args.split
    buckets = {name: {"units": 0, "hits": 0, "minutes": 0.0, "lost": 0.0, "examples": [],
                      "models": collections.Counter(), "versions": collections.Counter()}
               for name in ("before", "after")}
    lo = (parse_ts(split) - dt.timedelta(days=args.window)).isoformat() if args.window else None
    hi = (parse_ts(split) + dt.timedelta(days=args.window)).isoformat() if args.window else None
    for d, m in all_faults():
        if not m.get("has_transcript"):
            continue
        when = m["ended_at"]
        if (lo and when < lo) or (hi and when >= hi):
            continue
        b = buckets["before" if when < split else "after"]
        b["units"] += 1
        b["minutes"] += m["totals"].get("agent_minutes_main", 0)
        b["models"].update(m.get("models", {}))
        b["versions"].update(m.get("agent_versions", {}))
        for flt in d.get("faults", []):
            if flt["tag"] in args.tag:
                b["hits"] += 1
                b["lost"] += (flt.get("cost") or {}).get("agent_minutes") or 0
                b["examples"].append(f"{d['key']}: {flt['title']}")
    for name, b in buckets.items():
        per_unit = b["hits"] / b["units"] if b["units"] else 0
        per_hour = b["hits"] / (b["minutes"] / 60) if b["minutes"] else 0
        print(f"{name}: {b['units']} units, {b['hits']} faults, {per_unit:.2f}/unit, {per_hour:.2f}/agent-hour, "
              f"{b['lost']:.0f} agent-min lost")
        total = sum(b["models"].values()) or 1
        print("    models (share of tokens): " + ", ".join(
            f"{k} {v / total:.0%}" for k, v in b["models"].most_common(4)))
        print("    agent versions: " + ", ".join(f"{k}" for k, _ in b["versions"].most_common(4)))
        for e in b["examples"][-5:]:
            print(f"    {e}")
    if min(buckets["before"]["units"], buckets["after"]["units"]) < 8:
        print("NOTE: fewer than 8 units on one side; treat the comparison as insufficient data.")
    if set(buckets["before"]["models"]) != set(buckets["after"]["models"]):
        print("NOTE: the models differ between the two sides; a change in rate may come from the model, not the change.")


def cmd_cost(args):
    """Record or summarise what the per-unit retro agents cost."""
    path = f"{ROOT}/state/retro-costs.jsonl"
    if args.key:
        with open(path, "a") as f:
            f.write(json.dumps({"key": args.key, "tokens": args.tokens, "duration_ms": args.duration_ms,
                                "at": iso(dt.datetime.now(dt.timezone.utc))}) + "\n")
        return
    rows = [json.loads(x) for x in open(path)] if os.path.exists(path) else []
    if not rows:
        print("no costs recorded")
        return
    toks = [r["tokens"] for r in rows if r.get("tokens")]
    print(f"{len(rows)} retros, tokens: total {sum(toks):,}, median {statistics.median(toks):,.0f}, "
          f"max {max(toks):,}; median minutes {statistics.median(r['duration_ms'] for r in rows) / 60000:.1f}")
    for r in sorted(rows, key=lambda r: -(r.get("tokens") or 0))[:5]:
        print(f"    {r['key']}: {r['tokens']:,} tokens, {r['duration_ms'] / 60000:.1f} min")


def copy_mirror():
    mirror = f"{ROOT}/mirror"
    for p in CONFIG["snapshot_paths"]:
        src = os.path.expanduser(p)
        rel = os.path.relpath(src, HOME)
        dst = os.path.join(mirror, rel)
        if os.path.isdir(dst):
            shutil.rmtree(dst)
        elif os.path.exists(dst):
            os.remove(dst)
        if os.path.isdir(src):
            # The skill's own checkout has its own git history; mirroring it would only duplicate that.
            shutil.copytree(src, dst, symlinks=True, ignore=shutil.ignore_patterns(
                ".git", "node_modules", "synced", ".staging", os.path.basename(SKILL)))
        elif os.path.isfile(src):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)


def cmd_snapshot(args):
    # Local loop files go in too: a later `record` must hold only the change it records, not edits made by hand.
    copy_mirror()
    paths = ["mirror", *loop_files()]
    subprocess.run(["git", "-C", ROOT, "add", "-A", *paths], check=True)
    changed = subprocess.run(["git", "-C", ROOT, "diff", "--cached", "--quiet", "--", *paths]).returncode != 0
    if changed:
        subprocess.run(["git", "-C", ROOT, "commit", "-q", "-m", args.message, "--", *paths], check=True)
        print("snapshot committed")
    else:
        print("no changes")


# The owner's local loop files: overlays on the skill's prompts, the config, the shim. The loop's own
# unattended edits land here; the skill's base files change only through proposals (`propose`).
LOOP_FILES = ["local", "config.json", "README.md", "bin"]
CHANGELOG = f"{ROOT}/CHANGELOG.md"
CHANGELOG_HEAD = """# Changes made by the outer loop

Every change the weekly fixer or the audit made, and every revert, oldest first.
Undo one with `bin/retro.py revert <id>` (`--check` first shows whether it still
applies). That restores personal and local loop files from `data/changes/<id>.patch`; for a change made
in a repo PR it prints how to close or revert the PR. Details of each change: `data/changes/<id>.md`.

| date | action | id | kind | layer | files | PR |
|---|---|---|---|---|---|---|
"""


def git(*a, check=True):
    return subprocess.run(["git", "-C", ROOT, *a], check=check, capture_output=True, text=True).stdout


def present(paths):
    """Paths git can match: tracked now or at HEAD, or holding at least one file on disk. Git refuses a
    pathspec that matches nothing, such as an empty directory."""
    def has_files(p):
        full = f"{ROOT}/{p}"
        return os.path.isfile(full) or any(files for _, _, files in os.walk(full))

    def known(p):
        return (git("ls-files", "--", p, check=False).strip()
                or git("ls-tree", "-r", "--name-only", "HEAD", "--", p, check=False).strip())

    return [p for p in paths if has_files(p) or known(p)]


def loop_files():
    return present(LOOP_FILES)


def commit_paths():
    return present(["mirror", *LOOP_FILES, "data/changes", "proposals", "CHANGELOG.md"])


def front_matter(path):
    text = open(path).read()
    m = re.match(r"---\n(.*?)\n---", text, re.S)
    return dict(re.findall(r"^(\w+):[ \t]*(.*?)[ \t]*(?:#.*)?$", m.group(1), re.M)) if m else {}


def changelog_row(action, cid, meta, files):
    if not os.path.exists(CHANGELOG):
        open(CHANGELOG, "w").write(CHANGELOG_HEAD)
    pr = meta.get("pr", "")
    pr = "" if pr in ("", "null", "~") else pr
    cells = [dt.date.today().isoformat(), action, f"`{cid}`", meta.get("kind", ""), meta.get("layer", ""),
             "<br>".join(f"`{f}`" for f in files), pr]
    with open(CHANGELOG, "a") as f:
        f.write("| " + " | ".join(c.replace("|", "\\|") for c in cells) + " |\n")


def staged_patch():
    """The staged change to personal files (paths relative to ~) and local loop files (under the data dir)."""
    data_dir = os.path.relpath(ROOT, HOME)
    files = loop_files()
    personal = git("diff", "--cached", "--relative=mirror", "--", "mirror")
    local = git("diff", "--cached", f"--src-prefix=a/{data_dir}/", f"--dst-prefix=b/{data_dir}/", "--", *files) if files else ""
    names = [f"~/{n}" for n in git("diff", "--cached", "--name-only", "--relative=mirror", "--", "mirror").split()]
    names += [f"~/{data_dir}/{n}" for n in git("diff", "--cached", "--name-only", "--", *files).split()] if files else []
    return personal + local, names


def unset(v):
    return v in (None, "", "null", "~")


def cmd_record(args):
    cid = args.id
    rec = f"{ROOT}/data/changes/{cid}.md"
    if not os.path.exists(rec):
        sys.exit(f"write {rec} first")
    meta = front_matter(rec)
    pr = "" if unset(meta.get("pr")) else meta["pr"]
    proposal = "" if unset(meta.get("proposal")) else meta["proposal"]
    if proposal and not os.path.exists(f"{ROOT}/{proposal}"):
        sys.exit(f"the record names {proposal}, which does not exist; run `propose {cid}` first")
    check_scope(meta)
    copy_mirror()
    git("add", "-A", "mirror", *loop_files())
    patch, files = staged_patch()
    if patch:
        open(f"{ROOT}/data/changes/{cid}.patch", "w").write(patch)
    if pr:
        diff = subprocess.run(["gh", "pr", "diff", pr], capture_output=True, text=True)
        if diff.returncode == 0:
            open(f"{ROOT}/data/changes/{cid}.repo.patch", "w").write(diff.stdout)
        files += [f"PR: {n}" for n in subprocess.run(["gh", "pr", "diff", pr, "--name-only"], capture_output=True,
                                                    text=True).stdout.split()]
    if proposal:
        files += [f"proposal: {n}" for n in re.findall(r"^\+\+\+ b/(\S+)", open(f"{ROOT}/{proposal}").read(), re.M)]
    if not patch and not pr and not proposal:
        sys.exit("nothing changed since the last snapshot or record, and the record names no PR or proposal")
    changelog_row(args.by, cid, meta, files)
    paths = commit_paths()
    git("add", "-A", *paths)
    git("commit", "-q", "-m", f"change {cid}", "--", *paths)
    print(f"recorded {cid}: {len(files)} files" + (f", PR {pr}" if pr else "") + (f", {proposal}" if proposal else ""))


def pr_repo(url):
    m = re.search(r"github\.com/([^/]+/[^/]+)/pull/\d+", url or "")
    return repo_by_slug(m.group(1)) if m else None


def cmd_revert(args):
    cid = args.id
    rec = f"{ROOT}/data/changes/{cid}.md"
    if not os.path.exists(rec):
        sys.exit(f"no change record {rec}")
    meta = front_matter(rec)
    patch_path = f"{ROOT}/data/changes/{cid}.patch"
    files = []
    if os.path.exists(patch_path):
        dry = subprocess.run(["patch", "-d", HOME, "-p1", "-R", "--dry-run", "-f", "-i", patch_path],
                             capture_output=True, text=True)
        if dry.returncode != 0:
            sys.exit(f"{cid} no longer reverses cleanly; a later edit touched the same lines. Revert later "
                     f"changes first (see CHANGELOG.md) or undo it by hand from {patch_path}.\n{dry.stdout}{dry.stderr}")
        if args.check:
            print(f"{cid} reverses cleanly:\n{dry.stdout}")
        else:
            subprocess.run(["patch", "-d", HOME, "-p1", "-R", "-f", "-s", "-i", patch_path], check=True)
            files = re.findall(r"^diff --git a/(\S+) b/", open(patch_path).read(), re.M)
            print(f"reverted {len(files)} files: " + ", ".join(f"~/{f}" for f in files))
    pr = meta.get("pr", "")
    if not unset(pr):
        view = subprocess.run(["gh", "pr", "view", pr, "--json", "state,mergeCommit,headRefName"],
                              capture_output=True, text=True)
        info = json.loads(view.stdout) if view.returncode == 0 else {}
        repo = pr_repo(pr) or {}
        checkout, base = repo.get("checkout") or "<checkout>", repo.get("default_branch", "main")
        branch = f"{CONFIG.get('branch_prefix', 'outer-loop/')}revert-{cid}"
        if info.get("state") == "OPEN":
            print(f"repo PR still open: close it with `gh pr close {pr} --delete-branch`")
        elif info.get("state") == "MERGED":
            sha = (info.get("mergeCommit") or {}).get("oid", "<merge commit>")
            work = f"{ROOT}/work/revert-{cid}"
            print("repo PR is merged; to revert it:\n"
                  f"  git -C {checkout} fetch -q origin {base}\n"
                  f"  git -C {checkout} worktree add {work} -b {branch} origin/{base}\n"
                  f"  git -C {work} revert --no-edit {sha}\n"
                  f"  git -C {work} push -u origin {branch}\n"
                  f"  gh pr create --repo {repo.get('slug', '<repo>')} --head {branch} --fill")
        else:
            print(f"repo PR {pr}: {info.get('state', 'unknown state')}, nothing to revert in the repo")
    proposal = meta.get("proposal", "")
    if not unset(proposal):
        if meta.get("status") == "awaiting-review":
            print(f"{proposal} was never applied to the skill; reverting only marks it reverted")
        else:
            print(f"the owner applied {proposal} to the skill; undo it with "
                  f"`git -C {SKILL} revert <the 'proposal {cid}' commit>` and push")
    if args.check or (not files and not os.path.exists(patch_path) and unset(proposal)):
        return
    text = open(rec).read()
    open(rec, "w").write(re.sub(r"^status:.*$", "status: reverted", text, count=1, flags=re.M))
    changelog_row(f"reverted by {args.by}", cid, meta, [f"~/{f}" for f in files])
    copy_mirror()
    paths = commit_paths()
    git("add", "-A", *paths)
    git("commit", "-q", "-m", f"revert {cid}", "--", *paths)


# ---------------------------------------------------------------- guides: whose they are, and the cloud copy

GUIDES = CONFIG.get("guides") or {}
CLOUD = GUIDES.get("cloud")
CLOUD_SCRIPT = f"{ROOT}/cloud/setup.sh"
CLOUD_LIMIT = 64 * 1024
ALL_REPOS = "all-repos"
BLOCK_START, BLOCK_END = "<!-- outer-loop:start", "<!-- outer-loop:end -->"


def tilde(path):
    full = os.path.abspath(os.path.expanduser(path))
    return "~/" + os.path.relpath(full, HOME) if full.startswith(HOME + os.sep) else full


def under(path, parent):
    path, parent = (os.path.abspath(os.path.expanduser(p)) for p in (path, parent))
    return path == parent or path.startswith(parent + os.sep)


def marked_repo(path):
    """The repo that `guides.scopes` in the config gives a path that sits in a place every repo loads."""
    marks = sorted((GUIDES.get("scopes") or {}).items(), key=lambda kv: -len(kv[0]))
    slug = next((slug for marked, slug in marks if under(path, marked)), None)
    return (repo_by_slug(slug) or {"slug": slug})["slug"] if slug else None


def guide_scope(path):
    """The repo a guide belongs to, or all-repos. Its place decides: a repo's memory directory or checkout is
    that repo's, everything else loads in every repo unless `guides.scopes` marks it as one repo's."""
    for r in REPOS:
        if any(p and under(path, p) for p in (r.get("memory"), r.get("checkout"))):
            return r["slug"]
    return marked_repo(path) or ALL_REPOS


def note_patterns(repo):
    notes = (CLOUD or {}).get("notes") or {}
    return next((pats for slug, pats in notes.items() if canonical(slug) == repo["slug"].lower()), [])


def cloud_note(path):
    """Whether a file is a memory note that the cloud copy holds."""
    repo = next((r for r in REPOS if r.get("memory") and under(path, r["memory"])), None)
    return bool(repo) and any(fnmatch.fnmatch(os.path.basename(path), p) for p in note_patterns(repo))


def check_scope(meta):
    """Refuse a change record whose scope is missing, or that names one repo and edits a file every repo
    loads. With a cloud copy configured, the record must also say whether the change belongs in it."""
    scope = meta.get("scope", "")
    if unset(scope) or "|" in scope:
        sys.exit(f"the record has no `scope:`; write {ALL_REPOS} or the slug of the one repo the change is for")
    repo = None if scope == ALL_REPOS else repo_by_slug(scope)
    if scope != ALL_REPOS and not repo:
        sys.exit(f"scope `{scope}` is neither {ALL_REPOS} nor a repo in config.json")
    files = [f.strip() for f in meta.get("files", "").strip("[]").split(",")]
    files = [f for f in files if f.startswith(("~", "/")) and not under(f, ROOT) and not under(f, SKILL)]
    for f in files:
        owner = guide_scope(f)
        if repo and owner == ALL_REPOS:
            sys.exit(f"{f} loads in every repo, but the record's scope is {repo['slug']}. Put the guide in that "
                     "repo's memory directory or a PR to the repo. When it has to stay where it is, add its "
                     "path under `guides.scopes` in config.json and say so in the report.")
        if repo and owner != repo["slug"]:
            sys.exit(f"{f} belongs to {owner}, but the record's scope is {repo['slug']}")
        if not repo and owner != ALL_REPOS:
            print(f"note: {f} loads only in {owner}, and the record's scope is {ALL_REPOS}")
    if CLOUD is None:
        return
    cloud = meta.get("cloud", "")
    if cloud not in ("yes", "no"):
        sys.exit("the record has no `cloud: yes` or `cloud: no`: does the change also apply in a cloud session?")
    for f in files:
        if repo and under(f, repo.get("memory") or os.devnull) and (cloud == "yes") != cloud_note(f):
            sys.exit(f"the record says cloud: {cloud}, but `guides.cloud.notes` in config.json "
                     f"{'holds' if cloud == 'no' else 'does not hold'} {os.path.basename(f)}")


def cloud_instructions():
    """(text, kept headings, skipped headings) of the global instruction file without its local-only sections."""
    src = os.path.expanduser(CLOUD.get("instructions", "~/.claude/CLAUDE.md"))
    if not os.path.isfile(src):
        return "", [], []
    pre, secs = sections(open(src).read())
    skip = {s.strip().lower() for s in CLOUD.get("skip_sections", [])}
    names = [h[3:].strip() for h, _ in secs]
    kept = [n for n in names if n.lower() not in skip]
    text = pre + "".join(h + b for h, b in secs if h[3:].strip().lower() not in skip)
    return text, kept, [n for n in names if n not in kept]


def cloud_notes(repo):
    """{file name: text} of the repo's memory notes the config sends to the cloud, with an INDEX.md that
    keeps each note's pointer line from MEMORY.md."""
    mem, pats = repo.get("memory"), note_patterns(repo)
    if not mem or not pats or not os.path.isdir(os.path.expanduser(mem)):
        return {}
    mem = os.path.expanduser(mem)
    names = sorted(n for n in os.listdir(mem) if n.endswith(".md") and n != "MEMORY.md"
                   and any(fnmatch.fnmatch(n, p) for p in pats))
    index = open(f"{mem}/MEMORY.md").read().splitlines() if os.path.exists(f"{mem}/MEMORY.md") else []
    lines = []
    for n in names:
        pointer = next((line for line in index if f"]({n})" in line), None)
        lines.append(pointer or f"- [{n[:-3]}]({n}) — {front_matter(f'{mem}/{n}').get('description', '')}")
    files = {n: open(f"{mem}/{n}").read() for n in names}
    if files:
        files["INDEX.md"] = (f"# Notes for {repo['slug']}\n\nOne line per note. The files are in this directory; "
                             "read the ones that match your task.\n\n" + "\n".join(lines) + "\n")
    return files


def cloud_payload():
    """({path: text} to install under ~/.claude/outer-loop, version, summary)."""
    text, kept, skipped = cloud_instructions()
    files, pointers, count = {}, [], 0
    for r in REPOS:
        notes = cloud_notes(r)
        if not notes:
            continue
        count += len(notes) - 1
        files.update({f"repos/{r['slug']}/{n}": t for n, t in notes.items()})
        also = ", ".join(f"`{a}`" for a in r.get("aliases", []))
        pointers.append(f"- `{r['slug']}`" + (f" (also named {also})" if also else "")
                        + f": `~/.claude/outer-loop/repos/{r['slug']}/INDEX.md`")
    if pointers:
        text = text.rstrip("\n") + (
            "\n\n## Notes for one repository\n\nThese notes each apply in one repository only. Before you start "
            "work, find the repository you are in (`git remote get-url origin`) and read its index below, then "
            "the notes it lists that match your task. Never read another repository's notes.\n\n"
            + "\n".join(pointers) + "\n")
    digest = hashlib.sha256()
    for name in sorted(files) + ["guides.md"]:
        digest.update(f"{name}\0{files.get(name, text)}\0".encode())
    version = digest.hexdigest()[:12]
    files["guides.md"] = f"{BLOCK_START} {version} -->\n{text.rstrip()}\n{BLOCK_END}\n"
    files["VERSION"] = version + "\n"
    return files, version, f"{len(kept)} sections ({len(skipped)} left out as local), {count} repo notes"


CLOUD_TEMPLATE = """#!/bin/bash
# Personal agent guides for Claude Code cloud sessions, version {version}.
# Generated by the outer-loop skill (`retro.py cloud-script`). Never edit it: regenerate it.
# Paste it into the cloud environment's setup script, after anything that script already holds.
outer_loop_guides() {{
  local home="${{HOME:-/root}}"
  local dir="$home/.claude/outer-loop" file="$home/.claude/CLAUDE.md"
  rm -rf "$dir" && mkdir -p "$dir" || return 1
  base64 -d <<'OUTER_LOOP_PAYLOAD' | tar -xzf - -C "$dir" || return 1
{payload}
OUTER_LOOP_PAYLOAD
  if [ -f "$file" ]; then
    awk '/^{start}/{{skip=1}} !skip{{print}} /^{end}$/{{skip=0}}' "$file" >"$file.new" || return 1
  else
    : >"$file.new"
  fi
  cat "$dir/guides.md" >>"$file.new" && mv "$file.new" "$file" || return 1
  echo "outer-loop guides {version} installed in $file"
}}
outer_loop_guides || echo "outer-loop guides: install failed, the session starts without them" >&2
"""


def cloud_script():
    files, version, summary = cloud_payload()
    raw = io.BytesIO()
    with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz, tarfile.open(fileobj=gz, mode="w") as tar:
        for name in sorted(files):
            data = files[name].encode()
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o644
            tar.addfile(info, io.BytesIO(data))
    payload = base64.encodebytes(raw.getvalue()).decode().rstrip("\n")
    return CLOUD_TEMPLATE.format(version=version, payload=payload, start=BLOCK_START, end=BLOCK_END), version, summary


def cmd_cloud_script(args):
    """Write cloud/setup.sh from the live guides. With --check, only say whether the saved one is current."""
    if CLOUD is None:
        print("no `guides.cloud` in config.json: no cloud copy is kept")
        return
    script, version, summary = cloud_script()
    size = len(script.encode())
    if size > CLOUD_LIMIT:
        sys.exit(f"the cloud script would be {size:,} bytes; a cloud setup script holds at most {CLOUD_LIMIT:,}. "
                 "Send fewer notes (`guides.cloud.notes`) or leave out more sections (`guides.cloud.skip_sections`).")
    saved = open(CLOUD_SCRIPT).read() if os.path.exists(CLOUD_SCRIPT) else None
    if saved == script:
        print(f"cloud/setup.sh is current: version {version}, {summary}, {size:,} bytes")
        return
    if args.check:
        sys.exit(f"cloud/setup.sh is out of date: the guides are now version {version} ({summary})")
    os.makedirs(os.path.dirname(CLOUD_SCRIPT), exist_ok=True)
    open(CLOUD_SCRIPT, "w").write(script)
    print(f"wrote cloud/setup.sh: version {version}, {summary}, {size:,} bytes.\n"
          f"{OWNER} has to paste it into the cloud environment's setup script; until then cloud sessions keep "
          "the old guides. `cat ~/.claude/outer-loop/VERSION` in a cloud session shows what it runs with.")


def cmd_guides(args):
    """One line per personal guide: the repo it belongs to, whether the cloud copy holds it, and a mark on
    a guide of one repo that sits where every repo loads it."""
    rows = []

    def row(path, cloud, label=None):
        scope = guide_scope(path)
        misplaced = scope != ALL_REPOS and marked_repo(path) == scope
        rows.append((scope, cloud, label or tilde(path), "loads in every repo" if misplaced else ""))

    instructions = os.path.expanduser((CLOUD or {}).get("instructions", "~/.claude/CLAUDE.md"))
    paths = [os.path.expanduser(p) for p in CONFIG.get("snapshot_paths", [])]
    paths += [os.path.expanduser(r["memory"]) for r in REPOS if r.get("memory")]
    for p in dict.fromkeys(paths):
        repo = next((r for r in REPOS if r.get("memory") and under(p, r["memory"])), None)
        if repo:
            notes = [n for n in os.listdir(p) if n.endswith(".md") and n != "MEMORY.md"] if os.path.isdir(p) else []
            sent = sum(cloud_note(f"{p}/{n}") for n in notes) if CLOUD is not None else 0
            row(p, f"{sent} of {len(notes)}", f"{tilde(p)}/ ({len(notes)} notes)")
        elif p == instructions and CLOUD is not None and os.path.isfile(p):
            _, kept, skipped = cloud_instructions()
            for h in kept + skipped:
                row(p, "yes" if h in kept else "no", f"{tilde(p)} § {h}")
        elif os.path.isdir(p):
            for n in sorted(os.listdir(p)):
                if not n.startswith(".") and os.path.abspath(f"{p}/{n}") != SKILL:
                    row(f"{p}/{n}", "no")
        elif os.path.exists(p):
            row(p, "no")
    width = [max([len(r[i]) for r in rows] + [len(h)]) for i, h in enumerate(("belongs to", "cloud"))]
    print(f"{'belongs to':<{width[0]}}  {'cloud':<{width[1]}}  guide")
    for scope, cloud, label, flag in rows:
        print(f"{scope:<{width[0]}}  {cloud:<{width[1]}}  {label}" + (f"   ! {flag}" if flag else ""))


# ---------------------------------------------------------------- prompts, sync, proposals

ROLES =("daily", "unit-retro", "weekly-fix", "audit", "taxonomy")


def sections(text):
    """(preamble, [(heading line, body)]) split on level-2 headings outside code fences."""
    pre, out, cur, fence = [], [], None, False
    for line in text.splitlines(keepends=True):
        if line.startswith("```"):
            fence = not fence
        if not fence and line.startswith("## "):
            cur = [line, []]
            out.append(cur)
        elif cur is None:
            pre.append(line)
        else:
            cur[1].append(line)
    return "".join(pre), [(h, "".join(b)) for h, b in out]


def merge_overlay(base, overlay):
    """The overlay's preamble is added after the base's. An overlay section whose heading matches a base
    section replaces it; an empty one removes it. Other overlay sections are appended."""
    bpre, bsec = sections(base)
    opre, osec = sections(overlay)
    over = {h.strip().lower(): body for h, body in osec}
    out = [bpre.rstrip("\n") + "\n\n" + opre.strip() + "\n\n" if opre.strip() else bpre]
    used = set()
    for h, body in bsec:
        key = h.strip().lower()
        if key in over:
            used.add(key)
            if over[key].strip():
                out.append(h + over[key])
            continue
        out.append(h + body)
    out += [h + body for h, body in osec if h.strip().lower() not in used and body.strip()]
    return "".join(out)


def fill(text):
    retro = f"{ROOT}/bin/retro.py" if os.path.exists(f"{ROOT}/bin/retro.py") else f"python3 {SKILL}/scripts/retro.py"
    repos = "\n".join(
        f"- `{r['slug']}`: keys `{r['key_prefix'] + '-' if r['key_prefix'] else ''}<n>`, checkout `{r['checkout'] or 'none'}`"
        + (f", agent memory `{r['memory']}`" if r.get("memory") else "")
        + f", instructions {', '.join('`' + p + '`' for p in r.get('instructions') or ['AGENTS.md'])}"
        for r in REPOS) or "- none configured"
    for k, v in {"owner": OWNER, "data": ROOT, "skill": SKILL, "retro": retro, "repos": repos}.items():
        text = text.replace("{{" + k + "}}", v)
    return text


def cmd_prompt(args):
    base_path = f"{SKILL}/taxonomy.md" if args.role == "taxonomy" else f"{SKILL}/roles/{args.role}.md"
    base = open(base_path).read()
    local = f"{ROOT}/local/{args.role}.md"
    text = merge_overlay(base, open(local).read()) if os.path.exists(local) else base
    print(fill(text))


def run(*a, cwd=None):
    return subprocess.run(list(a), cwd=cwd, capture_output=True, text=True)


def cmd_sync(args):
    """Pull the data repo, fast-forward the skill when its checkout is clean, push the data repo."""
    if run("git", "-C", SKILL, "rev-parse", "--abbrev-ref", "@{u}").returncode == 0:
        if run("git", "-C", SKILL, "status", "--porcelain").stdout.strip():
            print("skill: local edits, not updated (turn them into a proposal or discard them)")
        else:
            r = run("git", "-C", SKILL, "pull", "--ff-only", "-q")
            print("skill: up to date" if r.returncode == 0 else f"skill: pull failed: {r.stderr.strip()}")
    if not run("git", "-C", ROOT, "remote").stdout.strip():
        print("data: no remote, nothing to sync")
        return
    r = run("git", "-C", ROOT, "pull", "--rebase", "--autostash", "-q")
    if r.returncode != 0:
        sys.exit(f"data: pull failed, resolve it before the run goes on:\n{r.stdout}{r.stderr}")
    r = run("git", "-C", ROOT, "push", "-q")
    if r.returncode != 0:
        sys.exit(f"data: push failed:\n{r.stderr}")
    print("data: pulled and pushed")


def cmd_propose(args):
    """Save the edits to the named files of the skill checkout as proposals/<id>.patch, then restore those
    files. The loop never pushes the skill: the owner reads the patch and applies it with `apply-proposal`."""
    files = [os.path.relpath(os.path.abspath(f), SKILL) if os.path.isabs(f) else f for f in args.files]
    if any(f.startswith("..") for f in files):
        sys.exit("name files inside the skill checkout")
    run("git", "-C", SKILL, "add", "-N", "--", *files)
    patch = run("git", "-C", SKILL, "diff", "--", *files).stdout
    if not patch:
        sys.exit("those files have no edits in the skill checkout")
    os.makedirs(f"{ROOT}/proposals", exist_ok=True)
    path = f"{ROOT}/proposals/{args.id}.patch"
    open(path, "w").write(patch)
    tracked = set(run("git", "-C", SKILL, "ls-tree", "-r", "--name-only", "HEAD", "--", *files).stdout.split())
    for f in files:
        if f in tracked:
            run("git", "-C", SKILL, "checkout", "HEAD", "--", f)
        else:
            run("git", "-C", SKILL, "rm", "-q", "--cached", "--", f)
            os.remove(os.path.join(SKILL, f))
    print(f"saved {path} and restored {', '.join(files)}; name it as `proposal: proposals/{args.id}.patch` "
          f"in data/changes/{args.id}.md with `status: awaiting-review`")


def public_hits(paths=None):
    terms = [t for t in CONFIG.get("public_denylist", []) if t]
    if not terms:
        return []
    files = paths or run("git", "-C", SKILL, "ls-files").stdout.split()
    hits = []
    for f in files:
        try:
            text = open(os.path.join(SKILL, f), errors="replace").read().lower()
        except (IsADirectoryError, FileNotFoundError):
            continue
        hits += [f"{f}: {t}" for t in terms if t.lower() in text]
    return hits


def cmd_check_public(args):
    hits = public_hits()
    if hits:
        sys.exit("private terms in the public skill:\n" + "\n".join(hits))
    print(f"OK: no term from public_denylist ({len(CONFIG.get('public_denylist', []))} terms) in the skill")


def cmd_apply_proposal(args):
    cid = args.id
    patch = f"{ROOT}/proposals/{cid}.patch"
    rec = f"{ROOT}/data/changes/{cid}.md"
    if not os.path.exists(patch):
        sys.exit(f"no proposal {patch}")
    if run("git", "-C", SKILL, "status", "--porcelain").stdout.strip():
        sys.exit("the skill checkout has uncommitted edits; commit or discard them first")
    r = run("git", "-C", SKILL, "apply", "--index", patch)
    if r.returncode != 0:
        sys.exit(f"{cid} does not apply to the skill any more:\n{r.stderr}")
    touched = run("git", "-C", SKILL, "diff", "--cached", "--name-only").stdout.split()
    hits = public_hits(touched)
    if hits:
        run("git", "-C", SKILL, "reset", "-q", "--hard", "HEAD")
        sys.exit("not applied: private terms in the proposal:\n" + "\n".join(hits))
    run("git", "-C", SKILL, "commit", "-q", "-m", f"proposal {cid}")
    if os.path.exists(rec):
        today = dt.date.today()
        text = open(rec).read()
        for k, v in (("status", "active"), ("effective", today.isoformat()),
                     ("review_after", (today + dt.timedelta(days=14)).isoformat())):
            text = re.sub(rf"^{k}:.*$", f"{k}: {v}", text, count=1, flags=re.M)
        open(rec, "w").write(text)
        git("add", rec)
        git("commit", "-q", "-m", f"apply proposal {cid}", "--", rec)
    print(f"committed proposal {cid} to the skill; push it yourself: git -C {SKILL} push")


def cmd_init(args):
    """Create the data directory from the templates; never overwrites a file."""
    for d in ("data/faults", "data/metrics", "data/changes", "reports/weekly", "reports/monthly", "state",
              "mirror", "local", "proposals", "cache", "bin"):
        os.makedirs(f"{ROOT}/{d}", exist_ok=True)
    for src in glob.glob(f"{SKILL}/templates/**/*", recursive=True):
        if os.path.isfile(src):
            rel = os.path.relpath(src, f"{SKILL}/templates")
            names = {"retro-shim.py": "bin/retro.py", "data-README.md": "README.md", "gitignore": ".gitignore"}
            dst = f"{ROOT}/{names.get(rel, rel)}"
            if not os.path.exists(dst):
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(src, dst)
    os.chmod(f"{ROOT}/bin/retro.py", 0o755)
    if not os.path.isdir(f"{ROOT}/.git"):
        run("git", "init", "-q", "-b", "main", ROOT)
    print(f"data directory ready at {ROOT}; fill in config.json, then commit and add a private remote")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init").set_defaults(fn=cmd_init)
    sub.add_parser("sync").set_defaults(fn=cmd_sync)
    p = sub.add_parser("prompt")
    p.add_argument("role", choices=ROLES)
    p.set_defaults(fn=cmd_prompt)
    p = sub.add_parser("propose")
    p.add_argument("id", help="change id, the name of data/changes/<id>.md")
    p.add_argument("files", nargs="+", help="the skill files the proposal changes, relative to the skill")
    p.set_defaults(fn=cmd_propose)
    p = sub.add_parser("apply-proposal")
    p.add_argument("id")
    p.set_defaults(fn=cmd_apply_proposal)
    sub.add_parser("check-public").set_defaults(fn=cmd_check_public)
    sub.add_parser("guides").set_defaults(fn=cmd_guides)
    p = sub.add_parser("cloud-script")
    p.add_argument("--check", action="store_true", help="only report whether cloud/setup.sh is current")
    p.set_defaults(fn=cmd_cloud_script)
    p = sub.add_parser("pending")
    p.add_argument("--limit", type=int)
    p.set_defaults(fn=cmd_pending)
    p = sub.add_parser("extract")
    p.add_argument("key", help="PR key (number, or <key_prefix>-<number>), or t-<thread id prefix>")
    p.add_argument("--ignore-cursor", action="store_true", help="ignore earlier claims (testing only)")
    p.add_argument("--no-cursor", action="store_true", help="do not record claims (testing only)")
    p.set_defaults(fn=cmd_extract)
    p = sub.add_parser("validate")
    p.add_argument("key")
    p.set_defaults(fn=cmd_validate)
    for name, fn in (("tags", cmd_tags), ("stats", cmd_stats), ("faults", cmd_faults)):
        p = sub.add_parser(name)
        p.add_argument("--since")
        p.add_argument("--until")
        p.add_argument("--by", choices=["ended", "reviewed"], default="ended",
                       help="date units by when the work ended (default) or when the retro reviewed it")
        p.add_argument("--repo", help="only units in this repo (owner/name)")
        p.set_defaults(fn=fn)
    p = sub.add_parser("label")
    p.add_argument("id", help="fault id, e.g. 5439-1")
    p.add_argument("label", choices=["wrong", "right"])
    p.add_argument("note", nargs="*")
    p.set_defaults(fn=cmd_label)
    p = sub.add_parser("trend")
    p.add_argument("tag", nargs="+")
    p.add_argument("--split", required=True, help="ISO date the change took effect")
    p.add_argument("--window", type=int, help="days on each side; default all data")
    p.set_defaults(fn=cmd_trend)
    p = sub.add_parser("cost")
    p.add_argument("key", nargs="?")
    p.add_argument("tokens", nargs="?", type=int)
    p.add_argument("duration_ms", nargs="?", type=int)
    p.set_defaults(fn=cmd_cost)
    p = sub.add_parser("snapshot")
    p.add_argument("-m", "--message", required=True)
    p.set_defaults(fn=cmd_snapshot)
    p = sub.add_parser("reverts")
    p.set_defaults(fn=cmd_reverts)
    p = sub.add_parser("record")
    p.add_argument("id", help="change id, the name of data/changes/<id>.md")
    p.add_argument("--by", choices=["weekly fix", "audit"], required=True)
    p.set_defaults(fn=cmd_record)
    p = sub.add_parser("revert")
    p.add_argument("id")
    p.add_argument("--check", action="store_true", help="only report whether it still reverses cleanly")
    p.add_argument("--by", default=OWNER)
    p.set_defaults(fn=cmd_revert)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
