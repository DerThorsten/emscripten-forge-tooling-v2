"""Version updates. A local git repository with tags and local files stand in for the upstream project."""

import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import urllib.error
from pathlib import Path

import pytest

import emforge
from emforge import cli
from emforge.bump import MAX_PROBES, allowed, index_versions, next_versions, probe, repository, tag_versions

DATA = Path(__file__).parent / "data" / "repo"
MODULE = sys.modules["emforge.bump"]  # (`emforge.bump` is the function)


def test_tags():
    tags = ["v1.2.3", "v1.3.0", "v2.0.0-rc1", "v2.0.0rc2", "docs-1.9.9", "nightly"]
    assert tag_versions(tags, "1.2.3") == ["1.2.3", "1.3.0"]
    assert tag_versions(["R_2_6_4", "R_2_7_0"], "2.6.4") == ["2.6.4", "2.7.0"]
    assert tag_versions(tags, "1.0.0") is None  # the current version has no tag
    assert tag_versions(["v10.1.0", "v10.1.1", "v3201", "v11010"], "10.1.0") == ["10.1.0", "10.1.1"]
    assert tag_versions(["1.7.5rel", "1.7.6rel", "1.8.0rc1"], "1.7.5") == ["1.7.5", "1.7.6"]
    assert tag_versions(["release-77-1", "release-77-rc", "release-78.2"], "77.1") == ["77.1", "78.2"]
    assert tag_versions(["2025-08-12", "2025-11-05"], "2025.08.12") == ["2025.08.12", "2025.11.05"]
    assert tag_versions(["7.1.2-9", "7.1.2-38"], "7.1.2-9") == ["7.1.2-9", "7.1.2-38"]
    # the current version has two tags: the one in the source url counts
    tags = ["v1.2.1", "v1.3.0", "go/v1.2.1", "go/v9.0.0"]
    assert tag_versions(tags, "1.2.1", "https://github.com/a/b/archive/v1.2.1.tar.gz") == ["1.2.1", "1.3.0"]
    assert tag_versions(tags, "1.2.1") is None


def test_repository():
    assert repository("https://github.com/a/b/archive/v1.tar.gz") == "https://github.com/a/b"
    assert repository("https://codeberg.org/a/b/archive/v1.tar.gz") == "https://codeberg.org/a/b"
    assert repository("https://gitlab.com/a/forks/b/-/archive/v1/b-v1.tar.gz") == "https://gitlab.com/a/forks/b"
    assert repository("https://ftp.gnu.org/gnu/sed/sed-4.10.tar.xz") is None


def test_index_versions(monkeypatch):
    sdist, wheel = {"packagetype": "sdist", "yanked": False}, {"packagetype": "bdist_wheel", "yanked": False}
    answers = {
        "https://pypi.org/pypi/foo/json": json.dumps(
            {"releases": {"1.0": [sdist], "1.1": [sdist | {"yanked": True}], "1.2": [wheel], "1.3rc1": [sdist], "1.4": [sdist, wheel]}}
        ),
        "https://registry.npmjs.org/@a/foo": json.dumps({"versions": {"0.0.4": {}, "0.0.5": {}, "1.0.0-beta.1": {}}}),
        "https://cran.r-project.org/web/packages/MASS/DESCRIPTION": "Package: MASS\nVersion: 7.3-66\nDepends: R\n",
        "https://ftp.gnu.org/gnu/sed/": '<a href="sed-4.9.tar.xz">sed-4.9.tar.xz</a> <a href="sed-4.9.tar.xz.sig">x</a> <a href="sed-4.10.tar.xz">x</a>',
    }
    monkeypatch.setattr(MODULE, "open_url", lambda url, timeout: io.BytesIO(answers[url].encode()))
    assert index_versions("https://pypi.io/packages/source/f/foo/foo-1.0.tar.gz") == ["1.0", "1.4"]  # (1.2 has no source)
    assert index_versions("https://registry.npmjs.org/@a/foo/-/foo-0.0.4.tgz") == ["0.0.4", "0.0.5"]
    assert index_versions("https://cran.r-project.org/src/contrib/MASS_7.3-60.tar.gz") == ["7.3-66"]
    assert index_versions("https://ftp.gnu.org/gnu/sed/sed-4.9.tar.xz") == ["4.9", "4.10"]
    assert index_versions("https://example.org/foo-1.0.tar.gz") is None


def test_probe():
    assert next_versions("1.2.3") == ["1.2.4", "1.3", "1.3.0", "2.0", "2.0.0"]
    assert next_versions("1.09") == ["1.09.1", "1.10", "2.0"]
    there = {"1.2.4", "1.3.0", "1.3.1", "2.0", "2.0.1", "2.2"}  # (2.2 is not found: there is no 2.1)
    assert max(probe(there.__contains__, "1.2.3", "major")) == "2.0.1"
    assert max(probe(there.__contains__, "1.2.3", "minor")) == "1.3.1"
    assert max(probe(there.__contains__, "1.2.3", "patch")) == "1.2.4"
    assert probe(there.__contains__, "3.0", "major") == []
    asked = []
    probe(lambda version: asked.append(version) or True, "1.2.3", "major")
    assert len(asked) == MAX_PROBES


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


PATCH = "--- a/{file}\n+++ b/{file}\n@@ -1,3 +1,3 @@\n one\n-two\n+2\n three\n"


def patched(repo):
    """Give `up` three patches: only the one of kept.txt applies to 2.0.0, which has another changed.txt and no gone.txt."""
    recipe = repo / "recipes/recipes_wasm/up"
    (recipe / "patches").mkdir()
    for name in ("changed", "kept", "gone"):
        (recipe / f"patches/{name}.patch").write_text(PATCH.format(file=f"src/{name}.txt"))
    text = (recipe / "recipe.yaml").read_text()
    patches = "  patches:\n  - patches/changed.patch\n  - patches/kept.patch\n  - patches/gone.patch\n"
    (recipe / "recipe.yaml").write_text(text.replace("build:\n", patches + "build:\n"))
    with tarfile.open(repo.parent / "upstream/up-2.0.0.tar.gz", "w:gz") as archive:
        for name, content in (("changed", b"other\nlines\n"), ("kept", b"one\ntwo\nthree\n")):
            file = tarfile.TarInfo(f"up-2.0.0/src/{name}.txt")
            file.size = len(content)
            archive.addfile(file, io.BytesIO(content))


def test_patches_that_do_not_apply(repo, capsys):
    patched(repo)
    failed = ["patches/changed.patch", "patches/gone.patch"]
    result, _ = bump(repo, dry_run=True)
    assert result["status"] == "would update" and result["patches_failed"] == failed
    cli.app(["bump", "up", "--dry-run", "--config", str(repo / "emforge.toml")], exit_on_error=False, result_action="return_value")
    assert "  does not apply: patches/gone.patch\n" in capsys.readouterr().out
    result, text = bump(repo)
    assert result["status"] == "updated" and result["patches_failed"] == failed
    assert "version: 2.0.0 " in text and "- patches/gone.patch\n" in text  # (the recipe keeps its patches)


def test_patches_that_apply(repo):
    patched(repo)
    recipe = repo / "recipes/recipes_wasm/up/recipe.yaml"
    recipe.write_text(recipe.read_text().replace("  - patches/changed.patch\n", "").replace("  - patches/gone.patch\n", ""))
    (recipe.parent / "build.sh").write_text("exit 1\n")  # (is not run)
    result, _ = bump(repo)
    assert result["status"] == "updated" and not {"patches_failed", "patches_unchecked"} & set(result)


def test_patches_that_cannot_be_tried(repo):
    patched(repo)
    recipe = repo / "recipes/recipes_wasm/up/recipe.yaml"
    recipe.write_text(recipe.read_text().replace("  url: ", "- url: ").replace("build:\n", f"- url: file:///not/there.zip\n  sha256: {'0' * 64}\nbuild:\n"))
    result, _ = bump(repo)
    assert result["status"] == "updated" and result["patches_unchecked"].startswith("Error:")


def group(repo, up2="", version="1.2.3"):
    """Put `up` in the group `g`, with a copy `up2` that has this version and these other settings."""
    up = repo / "recipes/recipes_wasm/up/recipe.yaml"
    text = up.read_text() + "    group: g\n"
    up.write_text(text)
    (repo / "recipes/recipes_wasm/up2").mkdir()
    text = text.replace("name: up\n", "name: up2\n").replace("version: 1.2.3 ", f"version: {version} ")
    (repo / "recipes/recipes_wasm/up2/recipe.yaml").write_text(text + up2)


def bump_group(repo, **kwargs):
    """(status, version in the file) of `up` and `up2`, and the entries; only `up` is named."""
    results = emforge.bump("up", config=repo / "emforge.toml", **kwargs)
    assert [(r["packages"], r["group"]) for r in results] == [(["up"], "g"), (["up2"], "g")]
    texts = [(repo / r["recipe"] / "recipe.yaml").read_text() for r in results]
    return [(r["status"], text.split("version: ")[1].split()[0]) for r, text in zip(results, texts)], results


@pytest.fixture
def channel(monkeypatch):
    """The names of the packages that are on the channel, in every version."""
    names = set()
    monkeypatch.setattr(emforge.api, "_on_channel", lambda config, platform, name: name.split("-")[0] in names)
    return names


def test_a_small_group_is_updated_together(repo):
    group(repo)
    assert bump_group(repo, dry_run=True)[0] == [("would update", "1.2.3")] * 2
    assert bump_group(repo, limit=1)[0] == [("updated", "2.0.0")] * 2  # a wave counts as one
    assert bump_group(repo)[0] == [("up to date", "2.0.0")] * 2


def test_waves(repo, channel):
    group(repo)
    recipe = repo / "recipes/recipes_wasm/up/recipe.yaml"
    recipe.write_text(recipe.read_text() + "requirements:\n  host:\n  - up2\n")
    found, results = bump_group(repo, group_wave=1)
    assert found == [("waiting", "1.2.3"), ("updated", "2.0.0")]  # (`up` needs `up2`)
    assert results[0]["version"] == "2.0.0" and "group g: in wave 2 of 2" in results[0]["reason"]

    found, results = bump_group(repo, group_wave=1)
    assert found == [("waiting", "1.2.3"), ("up to date", "2.0.0")]
    assert results[0]["reason"] == "group g: not on the channel yet: up2 2.0.0"

    channel.add("up2")
    assert bump_group(repo, group_wave=1)[0] == [("updated", "2.0.0"), ("up to date", "2.0.0")]
    with pytest.raises(emforge.Error, match="--group-wave"):
        bump_group(repo, group_wave=0)


def test_recipes_that_need_each_other_are_in_one_wave(repo):
    group(repo, up2="requirements:\n  run:\n  - up\n")
    recipe = repo / "recipes/recipes_wasm/up/recipe.yaml"
    recipe.write_text(recipe.read_text() + "requirements:\n  host:\n  - up2\n")
    assert bump_group(repo, group_wave=1)[0] == [("updated", "2.0.0")] * 2


@pytest.mark.parametrize(
    "settings, status, reason",
    [
        ("    allow: none\n    reason: not now\n", "skipped", "group g: up2: not now"),
        ("    allow: <1.2.4\n", "skipped", "group g: up2: the recipe only allows <1.2.4 updates"),
        ("    allow: minor\n", "blocked", "group g: these have version 1.2.3 as others do, but cannot go to 2.0.0 with them: up2 (1.3.0)"),
    ],
)
def test_a_member_blocks_its_group(repo, settings, status, reason):
    group(repo, settings)
    found, results = bump_group(repo)
    assert found == [("blocked", "1.2.3"), (status, "1.2.3")]
    assert results[0]["reason"] == reason


def test_a_failed_download_blocks_the_group(repo):
    group(repo)
    recipe = repo / "recipes/recipes_wasm/up2/recipe.yaml"
    recipe.write_text(recipe.read_text().replace("/up-$", "/up2-$"))
    found, results = bump_group(repo)
    assert found == [("blocked", "1.2.3"), ("unknown", "1.2.3")]
    assert results[0]["reason"].startswith("group g: up2: cannot download")


def test_a_group_with_different_versions(repo):
    group(repo, "    allow: minor\n", version="1.2.4")
    assert bump_group(repo)[0] == [("updated", "2.0.0"), ("updated", "1.3.0")]


def test_a_member_that_is_up_to_date_does_not_block(repo, channel):
    group(repo, version="2.0.0")
    channel.add("up2")
    assert bump_group(repo)[0] == [("updated", "2.0.0"), ("up to date", "2.0.0")]


def test_a_group_that_opts_out(repo):
    group(repo, "    allow: none\n")
    recipe = repo / "recipes/recipes_wasm/up/recipe.yaml"
    recipe.write_text(recipe.read_text() + "    allow: none\n")
    assert bump_group(repo)[0] == [("skipped", "1.2.3")] * 2


@pytest.fixture
def web(monkeypatch):
    """The files on the web: url -> content; everything else is not there."""
    files = {}

    def open_url(url, timeout=None):
        if url not in files:
            raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
        return io.BytesIO(files[url])

    monkeypatch.setattr(MODULE, "open_url", open_url)
    return files


def source(repo, version, url, package_version="${{ version }}"):
    """Give the recipe `up` this version and source url (yaml), and no settings."""
    (repo / "recipes/recipes_wasm/up/recipe.yaml").write_text(
        f"context:\n  name: up\n  version: {version}\npackage:\n  name: up\n  version: {package_version}\n"
        f"source:\n  url: {url}\n  sha256: {'0' * 64}\nbuild:\n  number: 4\n"
    )


def test_probing(repo, web):
    source(repo, "1.2.3", 'https://example.org/up/v${{ version | replace(".", "_") }}/up-${{ version }}.tar.gz')
    web["https://example.org/up/v1_2_3/up-1.2.3.tar.gz"] = b"old"
    result, _ = bump(repo)
    assert result["status"] == "up to date" and result["found_by"] == "probing"

    web["https://example.org/up/v1_3_0/up-1.3.0.tar.gz"] = b"new"
    result, text = bump(repo)
    assert (result["status"], result["version"], result["found_by"]) == ("updated", "1.3.0", "probing")
    assert f"sha256: {hashlib.sha256(b'new').hexdigest()}\n" in text


def test_probing_a_server_that_has_every_file(repo, web, monkeypatch):
    source(repo, "1.2.3", "https://example.org/up-${{ version }}.tar.gz")
    monkeypatch.setattr(MODULE, "open_url", lambda url, timeout: io.BytesIO(b"<html>not found</html>"))
    result, _ = bump(repo)
    assert result["status"] == "unknown" and "does not say which versions exist" in result["reason"]


def test_probing_needs_the_version_in_the_url(repo, web):
    source(repo, "1.2.3", "https://example.org/up-10203.tar.gz")
    result, _ = bump(repo)
    assert result["status"] == "unknown" and "not what the source url is made from" in result["reason"]


def test_a_new_file_name_at_pypi(repo, web):
    source(repo, "1.0", "https://pypi.io/packages/source/${{ name[0] }}/up-cpp/up-cpp-${{ version }}.tar.gz  # sdist")
    files = [{"packagetype": "sdist", "yanked": False, "filename": "up_cpp-2.0.tar.gz"}]
    web["https://pypi.org/pypi/up-cpp/json"] = json.dumps({"releases": {"2.0": files}}).encode()
    web["https://pypi.org/pypi/up-cpp/2.0/json"] = json.dumps({"urls": files}).encode()
    web["https://pypi.io/packages/source/u/up-cpp/up_cpp-2.0.tar.gz"] = b"new"
    result, text = bump(repo)
    assert result["status"] == "updated"
    assert "  url: https://pypi.io/packages/source/${{ name[0] }}/up-cpp/up_cpp-${{ version }}.tar.gz  # sdist\n" in text


def test_an_r_package(repo, web):
    cran = "https://cran.r-project.org/src/contrib"
    source(repo, "1.8-5", f"\n  - {cran}/up_${{{{ version }}}}.tar.gz\n  - {cran}/Archive/up/up_${{{{ version }}}}.tar.gz", '${{ version | replace("-", "_") }}')
    web["https://cran.r-project.org/web/packages/up/DESCRIPTION"] = b"Package: up\nVersion: 1.8-17\n"
    web[f"{cran}/up_1.8-17.tar.gz"] = b"new"
    result, text = bump(repo)
    assert (result["status"], result["current"], result["version"]) == ("updated", "1.8-5", "1.8-17")
    assert "  version: 1.8-17\n" in text and f"sha256: {hashlib.sha256(b'new').hexdigest()}\n" in text

    source(repo, "1.8.5", f"{cran}/up_${{{{ version }}}}.tar.gz")  # (its package version would be 1.8-17)
    result, _ = bump(repo)
    assert result["status"] == "unknown" and "replace" in result["reason"]


@pytest.mark.parametrize(
    "native, settings, status, version, reason",
    [
        (["1.8_5"], "", "waiting", None, "the newest native r-up on conda-forge is 1.8-5, not 1.8-17"),
        (["1.8_5", "1.8_9", "1.8_10"], "", "updated", "1.8-10", "the newest native r-up on conda-forge is 1.8-10, not 1.8-17"),
        (["1.8_5", "1.8_17"], "", "updated", "1.8-17", None),
        (None, "", "updated", "1.8-17", None),  # conda-forge does not have the package at all
        (["1.8_5"], "extra:\n  version-updates:\n    conda-forge: false\n", "updated", "1.8-17", None),
    ],
)
def test_an_r_package_waits_for_conda_forge(repo, web, native, settings, status, version, reason):
    cran = "https://cran.r-project.org/src/contrib"
    source(repo, "1.8-5", f"\n  - {cran}/up_${{{{ version }}}}.tar.gz\n  - {cran}/Archive/up/up_${{{{ version }}}}.tar.gz", '${{ version | replace("-", "_") }}')
    recipe = repo / "recipes/recipes_wasm/up/recipe.yaml"
    recipe.write_text(recipe.read_text().replace("package:\n  name: up\n", "package:\n  name: r-up\n") + settings)
    web["https://cran.r-project.org/web/packages/up/DESCRIPTION"] = b"Package: up\nVersion: 1.8-17\n"
    web[f"{cran}/up_1.8-17.tar.gz"] = b"new"
    web[f"{cran}/Archive/up/up_1.8-10.tar.gz"] = b"not the newest"  # (the second url of the source)
    if native is not None:
        files = [{"version": v, "attrs": {"subdir": "linux-64"}, "labels": ["main"]} for v in native]
        files.append({"version": "1.8_17", "attrs": {"subdir": "linux-64"}, "labels": ["broken"]})
        files.append({"version": "1.8_17", "attrs": {"subdir": "win-64"}, "labels": ["main"]})
        web["https://api.anaconda.org/package/conda-forge/r-up"] = json.dumps({"files": files}).encode()
    (result,) = emforge.bump("r-up", config=repo / "emforge.toml")
    assert (result["status"], result.get("version"), result.get("reason"), result["latest"]) == (status, version, reason, "1.8-17")
    assert f"  version: {version or '1.8-5'}\n" in recipe.read_text()
