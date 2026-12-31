"""`bump --pull-requests` with real git: a bare repository stands in for GitHub, a small script for `gh`."""

import json
import re
import subprocess
import sys

import pytest
from test_bump import channel, patched, repo  # noqa: F401  (fixtures: `repo` is a recipes repo with the outdated recipe `up`)

import emforge
from emforge import Error, cli

GH = """#!{python}
import json, pathlib, subprocess, sys
folder = pathlib.Path(__file__).parent
if sys.argv[1:3] == ["repo", "view"]:
    print(json.dumps({{"defaultBranchRef": {{"name": "main"}}}}))
elif sys.argv[1:3] == ["pr", "list"]:
    print((folder / "existing.json").read_text())
elif sys.argv[1:3] == ["pr", "create"]:
    if (folder / "refuse").exists():
        sys.exit("GitHub Actions is not permitted to create or approve pull requests")
    with open(folder / "created", "a") as file:
        file.write(json.dumps(sys.argv[3:]) + "\\n")
    print("https://github.com/the/pull/request")
elif sys.argv[1:3] == ["pr", "merge"]:
    if (folder / "refuse").exists():
        sys.exit("Resource not accessible by personal access token")
    with open(folder / "merged", "a") as file:
        file.write(json.dumps(sys.argv[3:]) + "\\n")
elif sys.argv[1] == "api":
    path, commit = sys.argv[-1].split("/contents/")[1].split("?ref=")
    sys.exit(subprocess.run(["git", "show", f"{{commit}}:{{path}}"]).returncode)
"""


class Repo:
    def __init__(self, root, gh):
        self.root, self.gh = root, gh

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()

    def bump(self, *names, **kwargs):
        results = emforge.bump(*names, pull_requests=True, config=self.root / "emforge.toml", **kwargs)
        return {r["packages"][0]: r for r in results}

    def branches(self):
        return self.git("ls-remote", "--heads", "origin").split()[1::2]

    def created(self):
        file = self.gh / "created"
        return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []

    def assert_back_on_main(self):
        assert self.git("branch", "--show-current") == "main"
        assert self.git("status", "--porcelain") == ""


@pytest.fixture
def github(repo, tmp_path, monkeypatch):  # noqa: F811
    """The recipes repo with a second outdated recipe `up2`, committed on main and pushed."""
    up = repo / "recipes/recipes_wasm/up"
    (repo / "recipes/recipes_wasm/up2").mkdir()
    (repo / "recipes/recipes_wasm/up2/recipe.yaml").write_text((up / "recipe.yaml").read_text().replace("name: up\n", "name: up2\n"))
    gh = tmp_path / "bin"
    gh.mkdir()
    (gh / "gh").write_text(GH.format(python=sys.executable))
    (gh / "gh").chmod(0o755)
    (gh / "existing.json").write_text("[]")
    monkeypatch.setenv("PATH", str(gh), prepend=":")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "test")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "test@example.org")
    result = Repo(repo, gh)
    subprocess.run(["git", "init", "-q", "--bare", str(tmp_path / "origin.git")], check=True)
    result.git("init", "-q", "-b", "main")
    result.git("add", ".")
    result.git("commit", "-q", "-m", "recipes")
    result.git("remote", "add", "origin", str(tmp_path / "origin.git"))
    result.git("push", "-q", "origin", "main")
    return result


def test_one_pull_request_per_recipe(github):
    results = github.bump("up", "up2")
    assert [results[n]["status"] for n in ("up", "up2")] == ["opened", "opened"]
    assert results["up"]["title"] == "up 1.2.3 -> 2.0.0"
    assert github.branches() == ["refs/heads/bump/up-2.0.0", "refs/heads/bump/up2-2.0.0", "refs/heads/main"]
    for name in ("up", "up2"):
        # one commit on top of main, with the recipe's file only
        assert github.git("log", "--format=%s", f"main..bump/{name}-2.0.0") == f"{name} 1.2.3 -> 2.0.0"
        assert github.git("diff", "--name-only", "main", f"bump/{name}-2.0.0") == f"recipes/recipes_wasm/{name}/recipe.yaml"
        assert "version: 2.0.0 " in github.git("show", f"bump/{name}-2.0.0:recipes/recipes_wasm/{name}/recipe.yaml")
    assert [c[:6] for c in github.created()] == [
        ["--base", "main", "--head", f"bump/{name}-2.0.0", "--title", f"{name} 1.2.3 -> 2.0.0"] for name in ("up", "up2")
    ]
    assert all(c[-2:] == ["--label", "automerge"] for c in github.created())
    github.assert_back_on_main()


def test_the_pull_request_names_patches_that_do_not_apply(github):
    patched(github.root)
    github.git("add", ".")
    github.git("commit", "-q", "-m", "patches")
    assert github.bump("up")["up"]["status"] == "opened"
    body = github.created()[0][-1]  # (the last argument: no label)
    assert body.startswith("**Patches to fix")
    assert "- `recipes/recipes_wasm/up/patches/changed.patch` does not apply\n" in body and "kept.patch" not in body


def test_a_version_newer_than_the_pin_is_named(github):
    (github.root / "variant.yaml").write_text("up:\n  - 1.2\nup2:\n  - '>=1,<3'\n")
    github.git("add", ".")
    github.git("commit", "-q", "-m", "pin")
    github.bump("up", "up2")
    pinned, other = github.created()
    # (published first: it is merged like any other, the pin follows)
    assert "**Newer than the pin** in variant.yaml: up. " in " ".join(pinned) and pinned[-2:] == other[-2:] == ["--label", "automerge"]
    assert "Newer than the pin" not in " ".join(other)


@pytest.mark.parametrize("state", ["OPEN", "MERGED", "CLOSED"])
def test_an_existing_pull_request_is_skipped(github, state):
    pull_request = {"number": 7, "state": state, "headRefName": "bump/up-2.0.0", "isCrossRepository": False}
    fork = {"number": 8, "state": "OPEN", "headRefName": "bump/up2-2.0.0", "isCrossRepository": True}
    (github.gh / "existing.json").write_text(json.dumps([pull_request, fork]))
    results = github.bump("up", "up2", limit=1)  # (a skipped one does not count)
    assert results["up"]["status"] == "skipped" and f"#7, {state.lower()}" in results["up"]["reason"]
    assert results["up2"]["status"] == "opened"  # a branch of a fork is not ours


def test_limit(github):
    results = github.bump("up", "up2", limit=1)
    assert [results[n]["status"] for n in ("up", "up2")] == ["opened", "outdated"]
    assert len(github.created()) == 1


def group(github, up2=""):
    """Put `up` and `up2` in one group, with other settings for `up2`, committed on main."""
    for name, settings in (("up", ""), ("up2", up2)):
        recipe = github.root / f"recipes/recipes_wasm/{name}/recipe.yaml"
        text = recipe.read_text().replace("version: 1.2.3 ", "version: 1.2.4 ") if settings else recipe.read_text()
        recipe.write_text(text + "    group: g\n" + settings)
    github.git("commit", "-q", "-a", "-m", "a group")


def existing(github, branch, state):
    pull_request = {"number": 7, "state": state, "headRefName": branch, "isCrossRepository": False}
    (github.gh / "existing.json").write_text(json.dumps([pull_request]))


def test_one_pull_request_for_a_small_group(github):
    group(github)
    results = github.bump("up", limit=1)
    assert [(r["status"], r["title"]) for r in results.values()] == [("opened", "g 1.2.3 -> 2.0.0")] * 2
    (branch,) = {r["branch"] for r in results.values()}
    assert re.fullmatch("bump/g-2.0.0-[0-9a-f]{8}", branch)
    assert github.git("log", "--format=%s", f"main..{branch}") == "g 1.2.3 -> 2.0.0"  # one commit
    files = [f"recipes/recipes_wasm/{name}/recipe.yaml" for name in ("up", "up2")]
    assert github.git("diff", "--name-only", "main", branch).split() == files
    (created,) = github.created()
    for name in ("up", "up2"):
        assert f"- `recipes/recipes_wasm/{name}` ({name}) 1.2.3 -> 2.0.0\n" in created[7]
    github.assert_back_on_main()

    existing(github, branch, "CLOSED")
    assert [r["status"] for r in github.bump("up").values()] == ["skipped", "skipped"]


def test_one_wave_at_a_time(github, channel):  # noqa: F811
    group(github)
    first = github.bump("up", group_wave=1)
    assert [r["status"] for r in first.values()] == ["opened", "waiting"]
    assert first["up"]["title"] == "g 1.2.3 -> 2.0.0 (1 of 2 recipes)"
    assert "1 more recipes of the group g follow" in github.created()[0][7]

    existing(github, first["up"]["branch"], "OPEN")
    results = github.bump("up", group_wave=1)
    assert {(r["status"], r["reason"]) for r in results.values()} == {("waiting", "group g: waits for pull request #7, open")}

    existing(github, first["up"]["branch"], "MERGED")
    github.git("merge", "-q", first["up"]["branch"])
    assert github.bump("up", group_wave=1)["up2"]["reason"] == "group g: not on the channel yet: up 2.0.0"
    channel.add("up")
    second = github.bump("up", group_wave=1)["up2"]
    assert second["status"] == "opened" and second["branch"] != first["up"]["branch"]


def test_a_group_with_different_versions(github):
    group(github, "    allow: minor\n")
    results = github.bump("up")
    assert {r["title"] for r in results.values()} == {"g: 2 version updates"}
    (branch,) = {r["branch"] for r in results.values()}
    assert len(branch) == len("bump/g-") + 8 and f"refs/heads/{branch}" in github.branches()
    assert [r["version"] for r in results.values()] == ["2.0.0", "1.3.0"]


def test_a_blocked_group_has_no_pull_request(github):
    group(github)
    (github.root.parent / "upstream/up-2.0.0.tar.gz").unlink()
    assert {r["status"] for r in github.bump("up").values()} == {"unknown"}
    assert not github.created()
    github.assert_back_on_main()


def test_dry_run_changes_nothing(github, capfd):
    results = github.bump("up", "up2", dry_run=True, limit=1)
    assert results["up"]["status"] == "would open" and results["up"]["branch"] == "bump/up-2.0.0"
    log = capfd.readouterr().err
    assert "dry-run: git push --quiet --force origin bump/up-2.0.0" in log and "dry-run: gh pr create" in log
    assert github.branches() == ["refs/heads/main"] and not github.created()
    assert github.git("branch", "--format=%(refname:short)") == "main"
    github.assert_back_on_main()


def test_a_refused_pull_request_stops_the_run_and_can_be_tried_again(github, capfd):
    (github.gh / "refuse").touch()
    with pytest.raises(SystemExit):
        cli.app(["bump", "up", "up2", "--pull-requests", "--json", "--config", str(github.root / "emforge.toml")], exit_on_error=False)
    results = json.loads(capfd.readouterr().out)
    assert [r["status"] for r in results] == ["failed", "outdated"]
    github.assert_back_on_main()

    (github.gh / "refuse").unlink()
    github.git("commit", "-q", "--allow-empty", "-m", "main moved on")
    assert github.bump("up")["up"]["status"] == "opened"  # the branch of the failed run is replaced
    assert github.git("rev-parse", "bump/up-2.0.0") == github.git("ls-remote", "origin", "refs/heads/bump/up-2.0.0").split()[0]


def test_needs_the_default_branch_without_changes(github):
    recipe = github.root / "recipes/recipes_wasm/up/recipe.yaml"
    recipe.write_text(recipe.read_text() + "# a change\n")
    with pytest.raises(Error, match="has changes"):
        github.bump("up")
    github.git("checkout", "-q", "-b", "other")
    with pytest.raises(Error, match="git switch main"):
        github.bump("up")
