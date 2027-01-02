"""`waiting` and `wake`: pull requests that wait for another one. Real git, a small script for `gh`."""

import json
import sys

import pytest
from test_bump import repo  # noqa: F401  (fixture)
from test_bump_pull_requests import github  # noqa: F401

import emforge

GH = """#!{python}
import json, pathlib, sys
folder = pathlib.Path(__file__).parent
args = sys.argv[1:]
data = json.loads((folder / "data.json").read_text())
if args[:2] == ["repo", "view"]:
    print(json.dumps({{"defaultBranchRef": {{"name": "main"}}}}))
elif args[:2] == ["pr", "list"]:
    print(json.dumps(data["open"]))
elif args[:2] == ["pr", "edit"]:
    (folder / "labels").write_text(" ".join(args[2:]))
elif args[:2] in (["pr", "update-branch"], ["run", "rerun"]):
    with open(folder / "started", "a") as file:
        file.write(" ".join(args[1:]) + "\\n")
else:
    assert args[0] == "api", args
    if "/compare/main..." in args[1]:  # (how many commits of main the branch does not have)
        print(0 if (folder / "up-to-date").exists() else 2)
        sys.exit()
    path = [a for a in args if a.startswith("repos/")][0].split("/pulls/")[-1].split("/issues/")[-1]
    number = path.split("/")[0].split("?")[0]
    if "/comments" in path:
        print(json.dumps(data["comments"].get(number, [])))
    elif "/files" in path:
        print("\\n".join(data["pulls"][number]["files"]))
    else:
        print(json.dumps(data["pulls"][number]))
"""

WAIT_FAILED = {"name": "wait", "status": "COMPLETED", "conclusion": "FAILURE", "detailsUrl": "https://github.com/o/r/actions/runs/77/job/1"}


def text(body, who="OWNER", login="somebody"):
    return {"body": body, "author_association": who, "user": {"login": login}}


@pytest.fixture
def waiters(github, monkeypatch):  # noqa: F811
    """Open pull requests 10 to 14 that have the failed check `wait`; 1 is open, 2 closed, 3 merged (it changed `up`)."""
    monkeypatch.setattr("emforge.github.time.sleep", lambda seconds: None)
    config = github.root / "emforge.toml"
    config.write_text('bot = "the-bot"\n' + config.read_text())
    github.git("add", ".")
    github.git("commit", "-q", "-m", "the bot")
    (github.gh / "gh").write_text(GH.format(python=sys.executable))
    index = set()
    monkeypatch.setattr(emforge.api, "_file_name", lambda output: f"{output.name}.conda")
    monkeypatch.setattr(emforge.api, "_channel_index", lambda config, subdir: {"packages.conda": dict.fromkeys(index, {})})
    pulls = {
        "1": text("") | {"state": "open", "merged": False, "files": []},
        "2": text("") | {"state": "closed", "merged": False, "files": []},
        "3": text("") | {"state": "closed", "merged": True, "files": ["recipes/recipes_wasm/up/recipe.yaml", "notes/up.md"]},
        "10": text("First line.\n@the-bot wait for #1\n"),
        "11": text("@The-Bot wait for #2"),
        "12": text("Nothing here."),
        "13": text("@the-bot wait for #1", who="NONE"),  # (no write access: does not count)
        "14": text("@the-bot wait for #3"),  # (merged is enough: its packages need not be there)
    }
    comments = {"12": [text("fine"), text("@the-bot wait for #3\n@the-bot wait for publish of #3, #3", who="NONE", login="the-bot")]}
    open_ones = [
        {
            "number": n, "title": f"pr {n}", "url": f"https://github.com/pull/{n}", "author": {"login": "somebody"}, "headRefName": f"b{n}",
            "headRefOid": "abc", "isDraft": False, "isCrossRepository": False, "labels": [], "mergeable": "MERGEABLE", "files": [],
            "statusCheckRollup": [WAIT_FAILED],
        }
        for n in (10, 11, 12, 13, 14)
    ]
    open_ones.append(open_ones[0] | {"number": 15, "statusCheckRollup": [WAIT_FAILED | {"conclusion": "SUCCESS"}]})  # (does not wait)
    (github.gh / "data.json").write_text(json.dumps({"pulls": pulls, "comments": comments, "open": open_ones}))
    github.index = index
    return github


def wake(github, **kwargs):  # noqa: F811
    result = emforge.wake(config=github.root / "emforge.toml", **kwargs)
    started = github.gh / "started"
    calls = started.read_text().splitlines() if started.exists() else []
    started.unlink(missing_ok=True)
    return [p["number"] for p in result["started"]], {p["number"]: p["reasons"] for p in result["waiting"]}, calls


def test_waiting(waiters):
    config = waiters.root / "emforge.toml"
    assert emforge.waiting(10, config=config) == {"number": 10, "waits_for": [1], "reasons": ["#1 is not merged"], "label": True}
    assert (waiters.gh / "labels").read_text() == "10 --add-label waiting-for-pr"
    assert emforge.waiting(13, config=config) == {"number": 13, "waits_for": [], "reasons": [], "label": True}
    assert (waiters.gh / "labels").read_text() == "13 --remove-label waiting-for-pr"
    assert emforge.waiting(12, config=config)["waits_for"] == [3]


def test_wake_starts_what_need_not_wait_any_more(waiters):
    not_there = "#3 is merged, but 1 of its packages are not in the channel's index yet (up.conda)"
    waits = {10: ["#1 is not merged"], 11: ["#2 was closed without a merge; delete the line"], 12: [not_there]}
    # (13 names nothing that counts: as if the line was deleted)
    assert wake(waiters, dry_run=True) == ([13, 14], waits, [])
    assert wake(waiters) == ([13, 14], waits, ["update-branch 13", "update-branch 14"])

    waiters.index.add("up.conda")
    started, waits, calls = wake(waiters)
    assert started == [12, 13, 14] and 12 not in waits and calls[0] == "update-branch 12"

    # the branch has all of main already: the run is started again
    (waiters.gh / "up-to-date").touch()
    assert wake(waiters)[2] == ["rerun 77"] * 3
