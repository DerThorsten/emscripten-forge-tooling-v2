"""Version updates. A local git repository with tags and local files stand in for the upstream project."""

import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest

import emforge
from emforge.bump import allowed, tag_versions

DATA = Path(__file__).parent / "data" / "repo"


def test_tags():
    tags = ["v1.2.3", "v1.3.0", "v2.0.0-rc1", "v2.0.0rc2", "docs-1.9.9", "nightly"]
    assert tag_versions(tags, "1.2.3") == ["1.2.3", "1.3.0"]
    assert tag_versions(["R_2_6_4", "R_2_7_0"], "2.6.4") == ["2.6.4", "2.7.0"]
    assert tag_versions(tags, "1.0.0") is None  # the current version has no tag


def test_allowed():
    assert allowed("major", "1.2.3", "2.0.0")
    assert allowed("minor", "1.2.3", "1.9.0") and not allowed("minor", "1.2.3", "2.0.0")
    assert allowed("patch", "1.2.3", "1.2.9") and not allowed("patch", "1.2.3", "1.3.0")
    assert allowed("<5", "4.1.0", "4.9.0") and not allowed("<5", "4.1.0", "5.0.0")
    assert allowed(">=4,<4.5", "4.1.0", "4.4.0") and not allowed(">=4,<4.5", "4.1.0", "4.5.0")


@pytest.fixture
def repo(tmp_path):
    """A recipes repo with one more recipe, `up`, at 1.2.3; upstream has 1.2.4, 1.3.0, 2.0.0 and 3.0.0-rc1."""
    shutil.copytree(DATA, tmp_path / "repo")
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git = ["git", "-C", str(upstream), "-c", "user.name=test", "-c", "user.email=test@example.org"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    for version in ("1.2.3", "1.2.4", "1.3.0", "2.0.0", "3.0.0-rc1"):
        subprocess.run([*git, "tag", f"v{version}"], check=True)
        (upstream / f"up-{version}.tar.gz").write_text(f"source of {version}")
    recipe = tmp_path / "repo/recipes/recipes_wasm/up"
    recipe.mkdir()
    (recipe / "recipe.yaml").write_text(
        "context:\n"
        "  version: 1.2.3  # a comment that stays\n"
        "package:\n"
        "  name: up\n"
        "  version: ${{ version }}\n"
        "source:\n"
        f"  url: {upstream.as_uri()}/up-${{{{ version }}}}.tar.gz\n"
        f"  sha256: {hashlib.sha256(b'source of 1.2.3').hexdigest()}\n"
        "build:\n"
        "  number: 4\n"
        "extra:\n"
        "  version-updates:\n"
        f"    repo: {upstream}\n"
    )
    return tmp_path / "repo"


def bump(repo, **kwargs):
    (result,) = emforge.bump("up", config=repo / "emforge.toml", **kwargs)
    return result, (repo / "recipes/recipes_wasm/up/recipe.yaml").read_text()


def test_bump(repo):
    result, text = bump(repo, dry_run=True)
    assert (result["status"], result["current"], result["version"]) == ("would update", "1.2.3", "2.0.0")
    assert "version: 1.2.3" in text  # nothing changed

    result, text = bump(repo)
    assert result["status"] == "updated"
    assert "  version: 2.0.0  # a comment that stays\n" in text
    assert f"sha256: {hashlib.sha256(b'source of 2.0.0').hexdigest()}\n" in text
    assert "  number: 0\n" in text
    assert bump(repo)[0]["status"] == "up to date"


@pytest.mark.parametrize(
    "settings, status, version",
    [
        ("    allow: minor\n", "updated", "1.3.0"),
        ("    allow: patch\n", "updated", "1.2.4"),
        ("    allow: '<2'\n", "updated", "1.3.0"),
        ("    allow: none\n    reason: not now\n", "skipped", None),
        ("  skip-auto-updates: true\n", "skipped", None),  # the old way to opt out
    ],
)
def test_what_a_recipe_allows(repo, settings, status, version):
    recipe = repo / "recipes/recipes_wasm/up/recipe.yaml"
    recipe.write_text(recipe.read_text() + settings)
    result, text = bump(repo)
    assert result["status"] == status and result.get("version") == version
    assert f"version: {version or '1.2.3'} " in text


def test_a_source_that_is_not_there_changes_nothing(repo):
    (repo.parent / "upstream/up-2.0.0.tar.gz").unlink()
    result, text = bump(repo)
    assert result["status"] == "unknown" and "cannot download" in result["reason"]
    assert "version: 1.2.3" in text
