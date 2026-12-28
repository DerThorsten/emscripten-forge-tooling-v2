"""Tests for `emforge port`: a fake old repo in git, ported into an empty new repo."""

import json
import os
import shutil
import subprocess
import sys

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
    assert not (new / "recipes").exists() and not (new / "ported").exists()

    emforge(new, "add", "recipes/recipes_wasm/foo", "--to", "recipes/recipes_wasm/group/foo")
    dest = new / "recipes/recipes_wasm/group/foo"
    assert (dest / "recipe.yaml").read_text() == RECIPE
    assert (dest / "build.sh").stat().st_mode & 0o111  # still executable

    status, _ = emforge(new, "status")
    assert status == {"changed": [], "unknown": [], "up_to_date": 1, "unported": ["recipes/recipes_wasm/bar"]}

    # an old recipe in `skip` is not wanted here: not listed as unported
    config = new / "emforge.toml"
    before = config.read_text()
    config.write_text(before.replace("[port]\n", '[port]\nskip = ["recipes/recipes_wasm/bar"]\n'))
    assert emforge(new, "status")[0]["unported"] == []
    config.write_text(before)

    # ported from a commit the old repo does not have (another branch or fork): listed, not compared
    ported = new / "ported/recipes/recipes_wasm/foo.json"  # (named after the folder in the old repo)
    entry = json.loads(ported.read_text())
    assert entry["dest"] == "recipes/recipes_wasm/group/foo"
    ported.write_text(json.dumps(entry | {"commit": "0" * 40}))
    status, _ = emforge(new, "status")
    assert status["unknown"] == ["recipes/recipes_wasm/group/foo"] and status["up_to_date"] == 0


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


PYTHON_DEV = (
    "requirements:\n  build:\n  - python\n  host:\n  - python-dev\n  - numpy\n  run:\n  - python\n"
    "outputs:\n  - package:\n      name: x\n    requirements:\n      host:\n        - python-dev  # headers\n"
)


def test_add_fixes_host_python(repos):
    old, new = repos
    dest = "recipes/recipes_wasm/foo"
    commit(old, {f"{dest}/recipe.yaml": RECIPE + PYTHON_DEV})
    result, _ = emforge(new, "add", dest)
    assert len(result["fixed"]) == 1 and "python-dev" in result["fixed"][0]
    recipe = new / dest / "recipe.yaml"
    assert recipe.read_text() == RECIPE + PYTHON_DEV.replace("  - python-dev\n", "  - python\n  - python-dev\n").replace(
        "        - python-dev", "        - python\n        - python-dev")
    # update merges later old-repo changes and keeps the fix
    commit(old, {f"{dest}/recipe.yaml": (RECIPE + PYTHON_DEV).replace("number: 0", "number: 1")})
    emforge(new, "update", dest)
    assert "number: 1" in recipe.read_text() and recipe.read_text().count("- python\n") == 4


def test_host_python_fix_leaves_the_rest_alone():
    from emforge.port import _host_python

    for text in (
        "requirements:\n  host:\n  - python >=3.10\n  - python-dev\n",  # has python
        "requirements:\n  host: [python-dev]\n",  # flow form
        "requirements:\n  host:\n  - numpy\n  run:\n  - python-dev\n",  # not in host
        "requirements:\n  host:\n    - python-dev >=3.10\n",  # not plain
    ):
        assert _host_python(text) is None, text
    fixed, _ = _host_python("requirements:\n  host:\n\n    # c\n    - python-dev\n  build:\n    - python\n")
    assert fixed == "requirements:\n  host:\n\n    # c\n    - python\n    - python-dev\n  build:\n    - python\n"


def test_build_python_fix():
    from emforge.port import _build_python

    fixed, _ = _build_python("requirements:\n  build:\n  - cmake\n  - python\n  host:\n  - zlib\n")
    assert fixed == "requirements:\n  build:\n  - cmake\n  - python >=3.12\n  host:\n  - zlib\n"
    for text in (
        "requirements:\n  build:\n  - python\n  host:\n  - python-dev\n",  # python in host: the variant's
        "requirements:\n  build:\n  - cross-python_${{ target_platform }}\n  - python\n",  # a Python package
        "requirements:\n  build:\n  - python >=3.10\n",  # has a version
    ):
        assert _build_python(text) is None, text


def test_host_python_version_fix():
    from emforge.port import _host_python_version

    fixed, _ = _host_python_version("requirements:\n  host:\n  - python >=3.8\n  run:\n  - python >=3.8\n")
    assert fixed == "requirements:\n  host:\n  - python\n  run:\n  - python >=3.8\n"  # run keeps it
    for text in (
        "requirements:\n  host:\n  - python\n",  # no version
        "requirements:\n  host:\n  - python 3.14.*\n",  # not a lower bound
        "requirements:\n  build:\n  - python >=3.12\n",  # not host
    ):
        assert _host_python_version(text) is None, text


@pytest.fixture
def try_repos(repos, tmp_path, monkeypatch):
    """Old recipes to try: foo (tested), bar (no tests), far (generic-testing
    only, which counts), bad (its build fails), needsbad (needs bad), needsfar
    (needs far, which is not in the run)."""
    old, new = repos
    tested = "\ntests:\n  - script: echo ok\n  - script: generic-testing\n"
    commit(
        old,
        {
            "recipes/recipes_wasm/bar/recipe.yaml": RECIPE.replace("foo", "bar"),
            "recipes/recipes_wasm/foo/recipe.yaml": RECIPE + tested,
            "recipes/recipes_wasm/bad/recipe.yaml": RECIPE.replace("foo", "bad") + tested,
            "recipes/recipes_wasm/far/recipe.yaml": RECIPE.replace("foo", "far") + "\ntests:\n  - script: target_platform=emscripten-wasm32 generic-testing\n",
            "recipes/recipes_wasm/needsbad/recipe.yaml": RECIPE.replace("foo", "needsbad") + "requirements:\n  host: [bad]\n" + tested,
            "recipes/recipes_wasm/needsfar/recipe.yaml": RECIPE.replace("foo", "needsfar") + "requirements:\n  run: [far]\n" + tested,
        },
    )
    config = new / "emforge.toml"
    config.write_text(config.read_text().replace("recipe_dirs = []", "") + '[[recipe_dirs]]\npath = "recipes/recipes_wasm"\nplatforms = ["emscripten-wasm32"]\n')
    # a rattler-build that renders for real, "builds" nothing and fails for bad
    real = shutil.which("rattler-build")
    fake = tmp_path / "bin" / "rattler-build"
    fake.parent.mkdir()
    fake.write_text(
        f"#!{sys.executable}\nimport os, sys\n"
        f"if '--render-only' in sys.argv:\n    os.execv({real!r}, sys.argv)\n"
        "print('the fake build of', sys.argv[sys.argv.index('--recipe') + 1])\n"
        "sys.exit(sys.argv[sys.argv.index('--recipe') + 1].endswith('/bad'))\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    return old, new


NAMES = ["recipes/recipes_wasm/foo", "bar", "bad", "needsbad", "needsfar"]


def test_try_dry_run_lists_in_build_order(try_repos):
    _, new = try_repos
    result, code = emforge(new, "try", *NAMES, "--dry-run")
    assert code == 0 and result["removed"] == []
    status = [(r["recipe"].split("/")[-1], r["status"], r.get("needs")) for r in result["recipes"]]
    assert status == [
        ("bad", "would try", None),
        ("bar", "would try", None),
        ("foo", "would try", None),
        ("needsbad", "would try", None),
        ("needsfar", "not run", ["far"]),  # far is an old recipe outside this run
    ]
    assert not (new / "ported").exists() and not (new / "recipes").exists()
    # --limit: the first ones in build order
    result, _ = emforge(new, "try", "--limit", "2", "--dry-run")
    assert [r["recipe"].split("/")[-1] for r in result["recipes"]] == ["bad", "bar"]


def test_try_keeps_what_passes(try_repos):
    _, new = try_repos
    result, code = emforge(new, "try", *NAMES, check=False)
    assert code == 1
    status = {r["recipe"].split("/")[-1]: (r["status"], r.get("needs")) for r in result["recipes"]}
    assert status == {
        "bad": ("failed", None),
        "bar": ("untested", None),
        "foo": ("passed", None),
        "needsbad": ("not run", ["bad"]),
        "needsfar": ("not run", ["far"]),
    }
    assert result["untested"] == ["recipes/recipes_wasm/bar"]
    (bad,) = [r for r in result["recipes"] if r["status"] == "failed"]
    assert "the fake build of" in bad["builds"][0]["log_tail"][0]
    # only what passed stays
    assert sorted(result["removed"]) == ["recipes/recipes_wasm/" + n for n in ("bad", "bar", "needsbad")]
    assert [p.name for p in (new / "ported/recipes/recipes_wasm").iterdir()] == ["foo.json"]
    assert sorted(p.name for p in (new / "recipes/recipes_wasm").iterdir()) == ["foo"]
    # foo is ported now; --keep keeps what did not pass
    result, _ = emforge(new, "try", "bar", "--keep", check=False)
    assert [r["status"] for r in result["recipes"]] == ["untested"] and result["removed"] == []
    assert (new / "recipes/recipes_wasm/bar/recipe.yaml").exists()


def test_try_takes_our_prefixed_version(try_repos):
    """bad fails as it is in the old repo; our fixed version of it (another name: the fake build passes it) is taken."""
    _, new = try_repos
    config = new / "emforge.toml"
    config.write_text(config.read_text().replace('paths = ["recipes/recipes_wasm"]\n', 'paths = ["recipes/recipes_wasm"]\nprefixed = "prefixed"\n'))
    ours = new / "prefixed/recipes/recipes_wasm/bad"
    ours.mkdir(parents=True)
    (ours / "recipe.yaml").write_text(RECIPE + "\ntests:\n  - script: echo ok\n")
    (ours / "fix.patch").write_text("a patch\n")
    result, code = emforge(new, "try", "recipes/recipes_wasm/bad", "--dry-run")
    assert result["recipes"][0]["fixed"] == ["our version in prefixed/recipes/recipes_wasm/bad"] and ours.exists()

    # the fake build fails for a folder named bad: it stays prefixed, nothing is ported
    result, code = emforge(new, "try", "recipes/recipes_wasm/bad", check=False)
    assert code == 1 and result["recipes"][0]["status"] == "failed" and ours.exists()
    assert not (new / "recipes/recipes_wasm/bad").exists()

    # foo passes: with a prefixed version, that one is ported and its folder is gone
    ours = ours.rename(ours.parent / "foo")
    result, code = emforge(new, "try", "recipes/recipes_wasm/foo")
    assert code == 0 and result["recipes"][0]["status"] == "passed"
    dest = new / "recipes/recipes_wasm/foo"
    assert (dest / "fix.patch").read_text() == "a patch\n" and not (dest / "build.sh").exists()
    assert "echo ok" in (dest / "recipe.yaml").read_text() and not ours.exists()
    assert "commit" in json.loads((new / "ported/recipes/recipes_wasm/foo.json").read_text())


def test_easy_ranks_ready_and_simple_first(try_repos):
    old, new = try_repos
    commit(old, {"recipes/recipes_wasm/foo/fix.patch": "a patch\n"})
    status, _ = emforge(new, "status", "--easy")
    ranked = [(r["recipe"].split("/")[-1], r["ready"], r["needs"], r["own_tests"], r["score"]) for r in status["easy"]]
    assert ranked == [
        ("bad", True, [], True, 0),
        ("far", True, [], True, 0),  # generic-testing only counts as tests
        ("foo", True, [], True, 2),  # one patch
        ("bar", True, [], False, 0),  # no tests: after those with tests
        ("needsbad", False, ["bad"], True, 0),  # bad is not ported
        ("needsfar", False, ["far"], True, 0),
    ]
    reasons = {r["recipe"].split("/")[-1]: r["reasons"] for r in status["easy"]}
    assert reasons["foo"] == ["has tests", "no compiled code", "1 patch(es)", "build scripts 1 lines"]
    assert reasons["bar"][0] == "no tests"
    # --easy: only what is ready, own tests first, easiest first
    result, _ = emforge(new, "try", "--easy", "--dry-run")
    assert [r["recipe"].split("/")[-1] for r in result["recipes"]] == ["bad", "far", "foo", "bar"]
    result, _ = emforge(new, "try", "--easy", "--limit", "1", "--dry-run")
    assert [r["recipe"].split("/")[-1] for r in result["recipes"]] == ["bad"]
    # --offset: skip the first ones, wrapping around (4 candidates: 7 is 3)
    result, _ = emforge(new, "try", "--easy", "--offset", "7", "--limit", "2", "--dry-run")
    assert [r["recipe"].split("/")[-1] for r in result["recipes"]] == ["bar", "bad"]
    result, _ = emforge(new, "try", "--offset", "1", "--limit", "2", "--dry-run")  # build order: bad, bar, far, ...
    assert [r["recipe"].split("/")[-1] for r in result["recipes"]] == ["bar", "far"]
    assert not (new / "ported").exists() and not (new / "recipes").exists()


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
