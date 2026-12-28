"""Exit 0 if the staged docs/ change is worth a commit, 1 if not.

Every run rewrites last_check for the 'fast' sources (they run every time and
never read it), which alone made a commit every run. A change that is only
that is skipped; anything else (a notice, a file, a slow/daily timestamp that
the schedule needs) is committed.
"""
import json, subprocess, sys
import sources as S

files = subprocess.run(["git", "diff", "--cached", "--name-only"],
                       capture_output=True, text=True).stdout.split()
if not files:
    sys.exit(1)
if files != ["docs/notices.json"]:
    sys.exit(0)

fast = {s for s, (_, sched, _, _) in S.SOURCES.items() if sched == "fast"}

def load(rev):
    out = subprocess.run(["git", "show", f"{rev}:docs/notices.json"],
                         capture_output=True, text=True, encoding="utf-8")
    if out.returncode:
        return None
    data = json.loads(out.stdout)
    for s in fast:
        data.get("last_check", {}).pop(s, None)
    return data

sys.exit(0 if load("HEAD") != load("") else 1)
