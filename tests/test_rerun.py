"""`rerun` with a small script for `gh` that answers from JSON files."""

import json
import sys
from pathlib import Path

import pytest

import emforge

CONFIG = Path(__file__).parent / "data/repo/emforge.toml"

GH = """#!{python}
import json, pathlib, sys
folder = pathlib.Path(__file__).parent
args = sys.argv[1:]
if args[:2] == ["pr", "list"]:
    print((folder / "open.json").read_text())
elif args[:2] == ["run", "rerun"]:
    with open(folder / "rerun", "a") as file:
        file.write(" ".join(args[2:]) + "\\n")
elif "/branches/" in args[1]:
    tips = json.loads((folder / "tips.json").read_text())
    branch = args[1].split("/branches/")[1]
    if branch not in tips:
        sys.exit("Branch not found")
    print(tips[branch])
elif args[1].endswith("/jobs?per_page=100"):
    print(json.dumps({{"jobs": json.loads((folder / "jobs.json").read_text())[args[1].split("/")[-2]]}}))
else:
    assert args[:3] == ["api", "--method", "GET"] and args[3].endswith("/actions/workflows/test.yaml/runs"), args
    assert "status=failure" in args and any(a.startswith("created=>=20") for a in args), args
    print(json.dumps({{"workflow_runs": json.loads((folder / "runs.json").read_text())}}))
"""

NO_MACHINE = {"name": "native (macos-latest)", "conclusion": "cancelled", "runner_name": "", "steps": []}
BROKEN = {"name": "linux", "conclusion": "failure", "runner_name": "GitHub Actions 7", "steps": [{"name": "Build"}]}
GREEN = {"name": "plan", "conclusion": "success", "runner_name": "GitHub Actions 8", "steps": [{"name": "Plan"}]}


def run(number, branch, sha, event="pull_request", attempt=1):
    return {"id": number, "head_branch": branch, "head_sha": sha, "event": event, "run_attempt": attempt, "html_url": f"https://github.com/run/{number}"}


@pytest.fixture
def gh(tmp_path, monkeypatch):
    (tmp_path / "gh").write_text(GH.format(python=sys.executable))
    (tmp_path / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    runs = [
        run(1, "bump/a", "aaa"),  # no machine: again
        run(2, "bump/b", "old"),  # the pull request has a newer commit
        run(3, "bump/c", "ccc"),  # its pull request is closed
        run(4, "bump/d", "ddd"),  # another job really failed
        run(5, "bump/e", "eee"),  # a real failure only: not ours
        run(6, "main", "tip", event="push"),  # no machine on main: again
        run(7, "main", "before", event="push"),  # main has moved on
        run(8, "bump/f", "fff", attempt=3),  # tried often enough
        run(9, "gone", "ggg", event="workflow_dispatch"),  # the branch is deleted
    ]
    jobs = {str(r["id"]): [GREEN, NO_MACHINE] for r in runs} | {"4": [NO_MACHINE, BROKEN], "5": [BROKEN]}
    heads = [("bump/a", "aaa"), ("bump/b", "new"), ("bump/d", "ddd"), ("bump/e", "eee"), ("bump/f", "fff")]
    (tmp_path / "runs.json").write_text(json.dumps(runs))
    (tmp_path / "jobs.json").write_text(json.dumps(jobs))
    (tmp_path / "open.json").write_text(json.dumps([{"headRefName": b, "headRefOid": s} for b, s in heads]))
    (tmp_path / "tips.json").write_text(json.dumps({"main": "tip"}))
    return tmp_path


def test_only_jobs_without_a_machine_that_somebody_waits_for(gh):
    result = emforge.rerun("test.yaml", attempts=3, config=CONFIG, dry_run=True)
    assert not (gh / "rerun").exists()
    assert [r["run"] for r in result["rerun"]] == [1, 6]
    assert result["rerun"][0] == {"run": 1, "workflow": "test.yaml", "branch": "bump/a", "url": "https://github.com/run/1", "jobs": ["native (macos-latest)"]}
    stale = "a newer commit, or the pull request is closed"
    assert {r["run"]: r["reason"] for r in result["left"]} == {2: stale, 3: stale, 4: "linux failed too", 7: stale, 8: "tried 3 times", 9: stale}

    emforge.rerun("test.yaml", attempts=3, config=CONFIG)
    assert (gh / "rerun").read_text() == "1 --failed\n6 --failed\n"
