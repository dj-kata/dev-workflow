"""CI evidence only. The isolated owner verifies merged history independently."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

try:
    from .project_individual_control import (PATH, NEW, initial, rows, transition,
                                             require, canonical, decode)
except ImportError:
    from project_individual_control import (PATH, NEW, initial, rows, transition,
                                            require, canonical, decode)


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True,
                          timeout=30).stdout


def blob(commit):
    path = commit + ":" + PATH
    if subprocess.run(["git", "cat-file", "-e", path], capture_output=True,
                      timeout=30).returncode != 0:
        return None
    return git("show", path)


def check(base, head, pr):
    require(all(type(v) is str and re.fullmatch(r"[a-f0-9]{40}", v)
                for v in (base, head)))
    require(type(pr) is int and pr > 0)
    before, after = blob(base), blob(head)
    if before == after:
        return
    require(after is not None)
    mode = git("ls-tree", head, "--", PATH).split()[0]
    require(mode == b"100644")
    new = rows(after)
    # Initial shipping is not activation.
    if before is None:
        require(new == {repo: initial(repo) for repo in NEW})
        return
    require(git("rev-list", "-1", "--parents", head).decode().split() == [head, base])
    require(after == canonical(decode(after)) + b"\n")
    require(git("diff", "--name-only", "-z", base, head) == PATH.encode()+b"\0")
    transition(rows(before), new, pr)


if __name__ == "__main__":
    try:
        payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf8"))
        pr = payload["pull_request"]
        check(pr["base"]["sha"], pr["head"]["sha"], pr["number"])
    except Exception:
        print("B1_CONTROL_DIFF_RECHECK")
        sys.exit(1)
    print("B1 control change shape verified; owner post-merge review still required.")
