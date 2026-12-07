#!/usr/bin/env python3
"""Runs the outer-loop skill's retro.py on this data directory."""
import json
import os
import sys

data = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["OUTER_LOOP_DATA"] = data
try:
    skill = json.load(open(os.path.join(data, "config.json"))).get("skill_dir")
except (OSError, ValueError):
    skill = None
skill = os.path.expanduser(skill or os.environ.get("OUTER_LOOP_SKILL") or "~/.claude/skills/outer-loop")
script = os.path.join(skill, "scripts", "retro.py")
os.execv(sys.executable, [sys.executable, script, *sys.argv[1:]])
