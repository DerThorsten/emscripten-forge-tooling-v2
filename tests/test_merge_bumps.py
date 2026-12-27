"""`merge-bumps` with the real git and the fake `gh` of test_bump_pull_requests.py."""

import json

import pytest
from test_bump import channel, repo  # noqa: F401  (fixtures)
from test_bump_pull_requests import github  # noqa: F401

import emforge
from emforge import Error, cli

BOT = {"login": "the-bot"}


def job(name, conclusion="SUCCESS"):
    return {"name": name, "status": "COMPLETED", "conclusion": conclusion}


@pytest.fixture
def bumps(github, channel, monkeypatch):  # noqa: F811
    """Two green pull requests of the bot, #1 for `up` and #2 for `up2`, as `gh` describes them."""
    monkeypatch.setattr("emforge.github.time.sleep", lambda seconds: None)
    config = github.root / "emforge.toml"
    config.write_text('bot = "the-bot"\n' + config.read_text())
    commit(github, "the bot")
    github.bump("up", "up2")
    found = []
    for number, name in enumerate(("up", "up2"), 1):
        found.append({
            "number": number, "title": f"{name} 1.2.3 -> 2.0.0", "url": f"https://github.com/pull/{number}", "author": BOT,
            "headRefName": f"bump/{name}-2.0.0", "headRefOid": github.git("rev-parse", f"bump/{name}-2.0.0"),
            "isDraft": False, "mergeable": "MERGEABLE", "body": "Updates to the newest release",
            "files": [{"path": f"recipes/recipes_wasm/{name}/recipe.yaml"}],
            "statusCheckRollup": [job("linux (emscripten-wasm32)"), job("linux (emscripten-wasm64)"), job("macos", "SKIPPED")],
        })
    github.commits = {str(p["number"]): [{"author": BOT, "committer": BOT}] for p in found}
    return found


def commit(github, message):  # noqa: F811
    github.git("add", ".")
    github.git("commit", "-q", "-m", message)


def append(github, name, text):  # noqa: F811
    recipe = github.root / f"recipes/recipes_wasm/{name}/recipe.yaml"
    recipe.write_text(recipe.read_text() + text)
    commit(github, name)


def merge(github, bumps, **kwargs):  # noqa: F811
    """The numbers merged, and number -> reason of the others."""
    (github.gh / "existing.json").write_text(json.dumps(bumps))
    (github.gh / "commits.json").write_text(json.dumps(github.commits))
    result = emforge.merge_bumps(config=github.root / "emforge.toml", **kwargs)
    return [p["number"] for p in result["merged"]], {p["number"]: p["reason"] for p in result["waiting"]}


def merge_calls(github):  # noqa: F811
    file = github.gh / "merged"
    return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []


def test_green_ones_are_merged(github, bumps):  # noqa: F811
    other = bumps[0] | {"number": 3, "headRefName": "my-branch"}
    assert merge(github, [*bumps, other], dry_run=True) == ([1, 2], {})
    assert not merge_calls(github)
    assert merge(github, [*bumps, other]) == ([1, 2], {})
    assert merge_calls(github)[0] == ["1", "--rebase", "--match-head-commit", bumps[0]["headRefOid"]]


def test_limit(github, bumps):  # noqa: F811
    assert merge(github, bumps, limit=1) == ([1], {2: "ready, but 1 were merged in this run already"})


@pytest.mark.parametrize(
    "change, reason",
    [
        ({"author": {"login": "somebody"}}, "opened by somebody, not by the-bot"),
        ({"isDraft": True}, "is a draft"),
        ({"mergeable": "CONFLICTING"}, "has a merge conflict"),
        ({"mergeable": "UNKNOWN"}, "GitHub does not say yet whether it has a conflict"),
        ({"body": "**Patches to fix before this can build** (tried on the new source)"}, "its description names patches to fix"),
        ({"statusCheckRollup": []}, "no successful check for emscripten-wasm32"),
        ({"statusCheckRollup": [job("linux (emscripten-wasm32)")]}, "no successful check for emscripten-wasm64"),
        ({"files": [{"path": "recipes/recipes_wasm/up/recipe.yaml"}, {"path": "variant.yaml"}]}, "changes more than recipes: variant.yaml"),
    ],
)
def test_what_waits(github, bumps, change, reason):  # noqa: F811
    assert merge(github, [bumps[0] | change, bumps[1]]) == ([2], {1: reason})


@pytest.mark.parametrize(
    "check, reason",
    [
        (job("linux (emscripten-wasm32, pthreads)", "FAILURE"), "check linux (emscripten-wasm32, pthreads): failure"),
        ({"name": "x", "status": "IN_PROGRESS", "conclusion": ""}, "check x: in_progress"),
        ({"context": "status", "state": "PENDING"}, "check status: pending"),
        (job("plan", "CANCELLED"), "check plan: cancelled"),
        (job("macos", "CANCELLED"), None),  # (no native recipe is changed)
    ],
)
def test_every_check_counts(github, bumps, check, reason):  # noqa: F811
    bumps[0]["statusCheckRollup"].append(check)
    assert merge(github, bumps[:1]) == (([], {1: reason}) if reason else ([1], {}))


def test_a_native_recipe_needs_the_macos_job(github, bumps):  # noqa: F811
    native = next((github.root / "recipes/recipes_native").rglob("recipe.yaml"))
    bumps[0]["files"] = [{"path": native.relative_to(github.root).as_posix()}]
    bumps[0]["statusCheckRollup"][2] = job("macos", "CANCELLED")
    assert merge(github, bumps[:1]) == ([], {1: "check macos: cancelled"})


@pytest.mark.parametrize("role", ["author", "committer"])
@pytest.mark.parametrize("who, name", [({"login": "somebody"}, "somebody"), (None, "unknown")])
def test_a_commit_by_somebody_else_blocks(github, bumps, role, who, name):  # noqa: F811
    github.commits["1"].append({"author": BOT, "committer": BOT} | {role: who})
    assert merge(github, bumps) == ([2], {1: f"has commits by {name}, not only by the-bot; merge it by hand"})


def test_a_dependency_first(github, bumps, channel):  # noqa: F811
    append(github, "up", "requirements:\n  host:\n  - up2\n")
    assert merge(github, bumps) == ([2], {1: "needs up2, which #2 updates"})
    # #2 is merged now, its packages are not built yet
    assert merge(github, bumps[:1]) == ([], {1: "needs packages that are not on the channel yet: up2 1.2.3"})
    channel.add("up2")
    assert merge(github, bumps[:1]) == ([1], {})
    # one of somebody else does not hold it back
    assert merge(github, [bumps[0], bumps[1] | {"author": {"login": "somebody"}}])[0] == [1]


def test_recipes_that_need_each_other(github, bumps, channel):  # noqa: F811
    channel.update({"up", "up2"})
    append(github, "up", "requirements:\n  run:\n  - up2\n")
    append(github, "up2", "requirements:\n  run:\n  - up\n")
    assert merge(github, bumps) == ([1], {2: "needs up, which #1 updates"})


def test_the_newer_update_of_a_recipe(github, bumps):  # noqa: F811
    github.commits["3"] = github.commits["1"]
    assert merge(github, [bumps[0], bumps[0] | {"number": 3}]) == ([3], {1: "#3 updates the same recipe"})


def test_pins(github, bumps, channel):  # noqa: F811
    append(github, "up2", "requirements:\n  run:\n  - up >=1,<2\n")
    channel.add("up")
    assert merge(github, bumps[:1]) == ([], {1: "up2 needs up >=1,<2, the new version is 2.0.0"})


def test_the_rest_of_a_group_may_pin_the_old_version(github, bumps):  # noqa: F811
    append(github, "up", "    group: g\n")  # (up2 follows in a later wave)
    append(github, "up2", "    group: g\nrequirements:\n  run:\n  - up ==1.2.3\n")
    assert merge(github, bumps[:1]) == ([1], {})


def test_a_wider_pin(github, bumps):  # noqa: F811
    append(github, "up2", "requirements:\n  run:\n  - up >=1,<3\n")
    assert merge(github, bumps[:1]) == ([1], {})


def test_pinned_in_the_variant_file(github, bumps):  # noqa: F811
    variants = github.root / "variant.yaml"
    variants.write_text((variants.read_text() if variants.exists() else "") + "\nup:\n  - 1.2\n")
    commit(github, "pin")
    assert merge(github, bumps) == ([2], {1: "pinned in variant.yaml: up"})


def test_a_refused_merge(github, bumps, capfd):  # noqa: F811
    merge(github, bumps, dry_run=True)
    (github.gh / "refuse").touch()
    with pytest.raises(SystemExit):
        cli.app(["merge-bumps", "--json", "--config", str(github.root / "emforge.toml")], exit_on_error=False)
    result = json.loads(capfd.readouterr().out)
    assert result["merged"] == [] and [p["failed"] for p in result["waiting"]] == [True, True]


def test_needs_the_name_of_the_bot(github):  # noqa: F811
    with pytest.raises(Error, match="add bot = "):
        emforge.merge_bumps(config=github.root / "emforge.toml")
