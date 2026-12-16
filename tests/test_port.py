"""Tests for `emforge port`: a fake old repo in git, ported into an empty new repo."""

import json
import subprocess

import pytest


def git(repo, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True, capture_output=True)


def commit(repo, files: dict):
    """Write (or with None: delete) files in the old repo and commit."""
    for rel, content in files.items():
        path = repo / rel
        if content is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "change")


RECIPE = "package:\n  name: foo\n  version: '1'\n\nbuild:\n  number: 0\n\nabout:\n  license: MIT\n"


@pytest.fixture
def repos(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    git(old, "init", "-q")
    commit(
        old,
        {
            "recipes/recipes_wasm/foo/recipe.yaml": RECIPE,
            "recipes/recipes_wasm/foo/build.sh": "make\n",
            "recipes/recipes_wasm/bar/recipe.yaml": RECIPE.replace("foo", "bar"),
        },
    )
    (old / "recipes/recipes_wasm/foo/build.sh").chmod(0o755)
    commit(old, {})
    (new / "emforge.toml").write_text(
        'channels = ["conda-forge"]\nupload_channel = "x"\nrecipe_dirs = []\n'
        '[port]\nsource = "../old"\npaths = ["recipes/recipes_wasm"]\n'
    )
    return old, new


def emforge(new, *args, check=True):
    cmd = ["emforge", "port", *args, "--json", "--config", str(new / "emforge.toml")]
    result = subprocess.run(cmd, capture_output=True, text=True)
    assert not check or result.returncode == 0, result.stderr
    return json.loads(result.stdout), result.returncode


def test_add_copies_into_a_nested_folder(repos):
    old, new = repos
    emforge(new, "add", "recipes/recipes_wasm/foo", "--dry-run")
    assert not (new / "recipes").exists() and not (new / "ported.json").exists()

    emforge(new, "add", "recipes/recipes_wasm/foo", "--to", "recipes/recipes_wasm/group/foo")
    dest = new / "recipes/recipes_wasm/group/foo"
    assert (dest / "recipe.yaml").read_text() == RECIPE
    assert (dest / "build.sh").stat().st_mode & 0o111  # still executable

    status, _ = emforge(new, "status")
    assert status == {"changed": [], "up_to_date": 1, "unported": ["recipes/recipes_wasm/bar"]}


def test_update_keeps_local_changes(repos):
    old, new = repos
    dest = "recipes/recipes_wasm/foo"
    emforge(new, "add", dest)
    # a change made in the new repo ...
    recipe = new / dest / "recipe.yaml"
    recipe.write_text(recipe.read_text().replace("license: MIT", "license: BSD"))
    # ... and fixes made in the old repo afterwards
    commit(
        old,
        {
            f"{dest}/recipe.yaml": RECIPE.replace("number: 0", "number: 1"),
            f"{dest}/build.sh": None,
            f"{dest}/patches/fix.patch": "a patch\n",
        },
    )
    assert emforge(new, "status")[0]["changed"] == [dest]

    results, _ = emforge(new, "update", "--all", "--dry-run")
    assert results == [{"dest": dest, "applied": ["build.sh", "patches/fix.patch", "recipe.yaml"], "conflicts": []}]
    assert "number: 0" in recipe.read_text()  # dry-run changed nothing

    emforge(new, "update", "--all")
    assert "number: 1" in recipe.read_text() and "license: BSD" in recipe.read_text()
    assert not (new / dest / "build.sh").exists()
    assert (new / dest / "patches/fix.patch").read_text() == "a patch\n"
    assert emforge(new, "status")[0]["changed"] == []


def test_update_reports_conflicts(repos):
    old, new = repos
    dest = "recipes/recipes_wasm/foo"
    emforge(new, "add", dest)
    recipe = new / dest / "recipe.yaml"
    recipe.write_text(recipe.read_text().replace("number: 0", "number: 7"))
    commit(old, {f"{dest}/recipe.yaml": RECIPE.replace("number: 0", "number: 1")})

    results, code = emforge(new, "update", dest, check=False)
    assert code == 1
    assert results == [{"dest": dest, "applied": [], "conflicts": ["recipe.yaml"]}]
    assert "<<<<<<<" in recipe.read_text()
