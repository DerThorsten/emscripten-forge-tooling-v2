"""Update a recipe to the newest released version of its source.

The newest version is looked up where the source comes from (PyPI, or the
tags of its git repository). What a recipe allows is in its `extra` section:

    extra:
      version-updates:
        allow: minor        # major (default), minor, patch, none, or e.g. "<5"
        reason: 5.x needs a new ABI
        repo: https://github.com/madler/zlib   # where the tags are, if the
                                               # source url does not say

`skip-auto-updates: true` (the old way to opt out) is the same as `allow: none`.
Prereleases are never taken. The recipe is edited as text, so comments and
layout stay: the version, the checksum of each source whose url changed, and
the build number (back to 0).
"""

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .config import Config
from .render import Output, render_recipe
from .runner import Runner, open_url

VERSION = r"\d+(?:\.\d+)*"


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def tag_versions(tags: list[str], current: str) -> list[str] | None:
    """The versions in the tags of a repository; None if the current one has no tag.

    A tag is a prefix and a version (v1.2.3, R_2_6_4, llvmorg-23.1.6). Only
    tags with the prefix of the current version's tag count, which leaves out
    prereleases (1.2.3-rc1) and the tags of other things in the repository.
    """
    found = {}
    for tag in tags:
        match = re.fullmatch(r"(.*?)(\d+(?:[._]\d+)*)", tag)
        if match:
            found.setdefault(match[1], []).append(match[2].replace("_", "."))
    versions = [versions for versions in found.values() if current in versions]
    return versions[0] if len(versions) == 1 else None


def released_versions(runner: Runner, url: str, current: str, repo: str | None) -> list[str] | None:
    """The released versions of the project behind a source url; None if we cannot tell.

    `repo`: the git repository to read the tags of, if the recipe names one.
    """
    pypi = re.match(r"https://(?:pypi\.io|pypi\.org|files\.pythonhosted\.org)/packages/source/./([^/]+)/", url)
    if pypi and not repo:
        releases = json.load(open_url(f"https://pypi.org/pypi/{pypi[1]}/json"))["releases"]
        return [v for v, files in releases.items() if re.fullmatch(VERSION, v) and not all(f["yanked"] for f in files)]
    host = re.match(r"https://(?:github\.com|gitlab\.[\w.-]+)/[^/]+/[^/]+?(?=\.git|/)", url)
    repo = repo or (host and host[0])
    if not repo:
        return None
    listing = runner.read(["git", "ls-remote", "--tags", "--refs", repo])
    return tag_versions([line.split("refs/tags/")[1] for line in listing.splitlines()], current)


def allowed(allow: str, current: str, version: str) -> bool:
    """Does the recipe's `allow` let `current` be updated to `version`?"""
    old, new = _key(current), _key(version)
    if allow in ("major", "minor", "patch"):
        same = {"major": 0, "minor": 1, "patch": 2}[allow]
        return old[:same] == new[:same]
    for part in allow.split(","):
        op, limit = re.fullmatch(r"\s*(<=|>=|==|!=|<|>)\s*(" + VERSION + r")\s*", part).groups()
        result = {"<": new < _key(limit), "<=": new <= _key(limit), ">": new > _key(limit), ">=": new >= _key(limit), "==": new == _key(limit), "!=": new != _key(limit)}
        if not result[op]:
            return False
    return True


def _version_line(text: str) -> re.Match | None:
    return re.search(r"^(\s+version:\s*['\"]?)(" + VERSION + r")(['\"]?[ \t]*(?:#.*)?)$", text, re.MULTILINE)


def check(runner: Runner, outputs: list[Output]) -> dict:
    """Is there a newer version for the recipe of `outputs` (all of one recipe)?

    `status` is `outdated` if so (`version`: the one to update to), else it
    says with `reason` why not.
    """
    first = outputs[0]
    entry = {"recipe": str(first.recipe_dir), "packages": sorted({o.name for o in outputs})}

    def done(status, reason=None):
        return entry | {"status": status} | ({"reason": reason} if reason else {})

    settings = first.extra.get("version-updates") or {}
    allow = "none" if first.extra.get("skip-auto-updates") else str(settings.get("allow", "major"))
    if allow == "none":
        return done("skipped", settings.get("reason") or "the recipe opts out of version updates")
    line = _version_line((first.recipe_dir / "recipe.yaml").read_text())
    if not line or line[2] != first.version:
        return done("unknown", "the version is not a plain value in the recipe's context")
    entry["current"] = current = line[2]
    if not first.sources:
        return done("skipped", "the recipe has no source with a url and a checksum")
    try:
        versions = released_versions(runner, first.sources[0]["url"], current, settings.get("repo"))
    except (OSError, subprocess.CalledProcessError) as error:  # one unreachable source must not stop the others
        return done("unknown", f"cannot read the versions of {first.sources[0]['url']}: {error}")
    if versions is None:
        return done("unknown", f"do not know the versions of {first.sources[0]['url']}; name the git repository with its tags in extra: version-updates: repo")
    newer = sorted((v for v in versions if _key(v) > _key(current)), key=_key)
    if not newer:
        return done("up to date")
    entry["latest"] = newer[-1]
    newer = [v for v in newer if allowed(allow, current, v)]
    if not newer:
        return done("skipped", settings.get("reason") or f"the recipe only allows {allow} updates")
    entry["version"] = newer[-1]
    return done("outdated")


def update(config: Config, runner: Runner, outputs: list[Output], entry: dict) -> dict:
    """Update the recipe of `outputs` to the version `check` found; returns `entry` with the new status."""
    first, version = outputs[0], entry["version"]
    path = first.recipe_dir / "recipe.yaml"
    text = path.read_text()

    def done(status, reason=None):
        return entry | {"status": status} | ({"reason": reason} if reason else {})

    # The new checksums: render a copy of the recipe with the new version
    # (the urls are made from it) and download what changed.
    line = _version_line(text)
    text = text[: line.start(2)] + version + text[line.end(2) :]
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(shutil.copytree(first.recipe_dir, Path(folder) / first.recipe_dir.name))
        (copy / "recipe.yaml").write_text(text)
        try:
            sources = render_recipe(config, copy, first.build_for)[0].sources
        except RuntimeError as error:
            return done("unknown", f"the recipe does not render with version {version}: {error}")
    changed = [(old, new) for old, new in zip(first.sources, sources) if old["url"] != new["url"]]
    if not changed or len(sources) != len(first.sources):
        return done("unknown", "the version is not what the source url is made from")
    for old, new in changed:
        try:
            checksum = hashlib.file_digest(open_url(new["url"]), "sha256").hexdigest()
        except OSError as error:
            return done("unknown", f"cannot download {new['url']}: {error}")
        text = text.replace(old["sha256"], checksum)
    text = re.sub(r"^(\s*(?:build_)?number:\s*)\d+(\s*)$", r"\g<1>0\g<2>", text, count=1, flags=re.MULTILINE)
    if not runner.dry_run:
        path.write_text(text)
    return done("would update" if runner.dry_run else "updated")
