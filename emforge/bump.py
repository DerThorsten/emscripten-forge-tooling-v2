"""Update a recipe to the newest released version of its source.

The newest version is looked up where the source comes from: PyPI, npm, CRAN,
ftp.gnu.org or the tags of its git repository. For any other url the next versions are
tried: is there a file (`probe`)? What a recipe allows is in its `extra`
section:

    extra:
      version-updates:
        allow: minor        # major (default), minor, patch, none, or e.g. "<5"
        reason: 5.x needs a new ABI
        repo: https://github.com/madler/zlib   # where the tags are, if the
                                               # source url does not say
        group: passagemath  # recipes with the same group are updated together
        conda-forge: false  # do (not) stay at the versions conda-forge has;
                            # default: true for r-* packages from CRAN

R packages are cross built against the native ones of conda-forge, which must
have the same version (`native_versions`).
`skip-auto-updates: true` (the old way to opt out) is the same as `allow: none`.
A group is updated if all its members can be (`group_problem`), in waves if it
is large (`_next_wave` in `api.py`).
Prereleases are never taken. The recipe is edited as text, so comments and
layout stay: the version, the checksum of each source whose url changed, and
the build number (back to 0). If the file has a new name at PyPI (foo-bar-1.0
-> foo_bar-2.0), its name in the url is changed too. The recipe's patches are
tried on the new source (`failing_patches`); one that does not apply is
reported, the recipe is updated all the same.
"""

import collections
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .config import Config
from .render import Output, render_recipe
from .runner import Runner, open_url

VERSION = r"\d+(?:[.-]\d+)*"  # (1.8-5: R packages, imagemagick)
PYPI = r"https://(?:pypi\.io|pypi\.org|pypi\.python\.org|files\.pythonhosted\.org)/packages/source/./([^/]+)/"
CRAN = r"https://cran\.r-project\.org/src/contrib/([^/_]+)_"
TIMEOUT = 20  # seconds without an answer
MAX_PROBES = 30  # files asked for per recipe

_host_locks = collections.defaultdict(threading.Lock)  # for one request at a time per server


class CannotUpdate(Exception):
    """A recipe cannot be updated to the version found; says why."""


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.split("[.-]", version))


def _json(url: str) -> dict:
    with open_url(url, timeout=TIMEOUT) as response:
        return json.load(response)


def tag_versions(tags: list[str], current: str, url: str = "") -> list[str] | None:
    """The versions in the tags of a repository; None if the current one has no tag.

    A tag is a version with something before and after it (v1.2.3, R_2_6_4,
    llvmorg-23.1.6, v1.7.6rel). Only tags with the same before and after as
    the current version's tag count, which leaves out prereleases (1.2.3-rc1)
    and the tags of other things in the repository. If the current version has
    several tags (v1.2.1, go/v1.2.1), the one in the source `url` counts. A tag
    without any dot (v3201) is not a version if the current version has one.
    """
    for separators in ("._", "._-"):  # (release-77-1 is 77.1, but foo-3-1.2 is not 3.1.2)
        found = {}
        for tag in tags:
            before, version, after = re.fullmatch(rf"(.*?)(\d+(?:[{separators}]\d+)*)(\D*)|.*", tag).groups()
            if version and "-" not in current:
                version = re.sub("[_-]", ".", version)
            if version and (re.search("[.-]", version) or not re.search("[.-]", current)):
                found.setdefault((before, after), {})[version.replace("_", ".")] = tag
        groups = [versions for versions in found.values() if current in versions]
        if len(groups) > 1:
            groups = sorted((g for g in groups if g[current] in url), key=lambda g: len(g[current]))[-1:]
        if groups:
            return list(groups[0])
    return None


def repository(url: str) -> str | None:
    """The git repository a source url belongs to, if the url says so."""
    match = re.match(r"https://gitlab\.[\w.-]+/.+?(?=/-/)", url) or re.match(
        r"https://(?:github\.com|codeberg\.org|gitlab\.[\w.-]+)/[^/]+/[^/]+?(?=\.git|/)", url
    )
    return match and match[0]


def index_versions(url: str) -> list[str] | None:
    """The released versions at the package index a source url belongs to; None if it is none we know."""
    if match := re.match(PYPI, url):
        releases = _json(f"https://pypi.org/pypi/{match[1]}/json")["releases"]
        versions = [v for v, files in releases.items() if any(f["packagetype"] == "sdist" and not f["yanked"] for f in files)]
    elif match := re.match(r"https://registry\.npmjs\.org/(.+?)/-/", url):
        versions = list(_json(f"https://registry.npmjs.org/{match[1]}")["versions"])
    elif match := re.match(CRAN, url):
        # (only says the newest version)
        with open_url(f"https://cran.r-project.org/web/packages/{match[1]}/DESCRIPTION", timeout=TIMEOUT) as response:
            versions = re.findall(r"^Version:\s*(\S+)", response.read().decode(errors="replace"), re.MULTILINE)
    elif match := re.match(r"(https://ftp\.gnu\.org/.+/)([^/]+?-)" + VERSION + r"(\.tar\.\w+)$", url):
        # (the listing of the folder; probing is too much for this server: it stops answering)
        with _host_locks["ftp.gnu.org"], open_url(match[1], timeout=TIMEOUT) as response:
            versions = re.findall(f'"{re.escape(match[2])}({VERSION}){re.escape(match[3])}"', response.read().decode(errors="replace"))
    else:
        return None
    # (nothing at all: not understood, which is not "nothing newer")
    return [v for v in versions if re.fullmatch(VERSION, v)] or None


def native_versions(name: str) -> list[str]:
    """The versions of a package that conda-forge has for linux-64 or noarch, oldest first, spelled as at CRAN
    (2.10_26 -> 2.10-26); empty if conda-forge does not have the package."""
    try:
        with _host_locks["api.anaconda.org"]:
            files = _json(f"https://api.anaconda.org/package/conda-forge/{name}")["files"]
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return []
        raise
    # (a withdrawn file has the label "broken" instead of "main")
    versions = {f["version"].replace("_", "-") for f in files if f["attrs"].get("subdir") in ("linux-64", "noarch") and "main" in f["labels"]}
    return sorted((v for v in versions if re.fullmatch(VERSION, v)), key=_key)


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


def next_versions(version: str) -> list[str]:
    """What may come after `version`: 1.2.3 -> 1.2.4, 1.3.0, 1.3, 2.0.0, 2.0; 1.2 -> 1.2.1, 1.3, 2.0."""
    parts = version.split(".")
    result = [version + ".1"] if len(parts) == 2 else []
    for i in reversed(range(len(parts))):
        head = parts[:i] + [str(int(parts[i]) + 1).zfill(len(parts[i]))]
        for length in {len(parts), 2} if len(parts) == 3 and i < 2 else {len(parts)}:
            result.append(".".join(head + ["0"] * (length - len(head))))
    return result


def probe(exists, current: str, allow: str) -> list[str]:
    """The versions after `current` that `exists` (a function) finds, going on from the newest one found."""
    found, asked, newest = [], set(), current
    while newest:
        todo = [v for v in next_versions(newest) if v not in asked and allowed(allow, current, v)]
        todo = todo[: MAX_PROBES - len(asked)]
        asked.update(todo)
        hits = [v for v in todo if exists(v)]
        found += hits
        newest = max(hits, key=_key, default=None)
    return found


def _file_exists(url: str) -> bool:
    try:
        with _host_locks[urllib.parse.urlsplit(url).netloc]:
            open_url(url, timeout=TIMEOUT).close()
    except urllib.error.HTTPError as error:
        if error.code in (403, 404, 410):  # (403: S3, for a file that is not there)
            return False
        raise
    return True


def _version_line(text: str) -> re.Match | None:
    return re.search(r"^(\s+version:\s*['\"]?)(" + VERSION + r")(['\"]?[ \t]*(?:#.*)?)$", text, re.MULTILINE)


def _with_version(text: str, version: str) -> str:
    line = _version_line(text)
    return text[: line.start(2)] + version + text[line.end(2) :]


def render_text(config: Config, first: Output, text: str) -> list[Output]:
    """The outputs of the recipe of `first` if its recipe.yaml were `text` (rendered in a copy)."""
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(shutil.copytree(first.recipe_dir, Path(folder) / first.recipe_dir.name))
        (copy / "recipe.yaml").write_text(text)
        return render_recipe(config, copy, first.build_for)


def _probe_source(config: Config, first: Output, text: str, current: str, allow: str) -> list[str] | str:
    """The newer versions of the first source found by asking for its file; a string says why this does not work."""
    url = first.sources[0]["url"]

    def url_of(version):
        return render_text(config, first, _with_version(text, version))[0].sources[0]["url"]

    nonsense = url_of(str(_key(current)[0] + 7000) + current[len(current.split(".")[0]) :])
    if nonsense == url:
        return f"the version is not what the source url is made from: {url}"
    if not _file_exists(url) or _file_exists(nonsense):
        return f"{url} does not say which versions exist"
    return probe(lambda version: _file_exists(url_of(version)), current, allow)


def group_of(output: Output) -> str | None:
    """The update group the recipe of `output` names."""
    group = (output.extra.get("version-updates") or {}).get("group")
    return None if group is None else str(group)


def short_name(entry: dict) -> str:
    return min(entry["packages"], key=len)  # (of libtorch and pytorch: pytorch)


def group_problem(entries: list[dict]) -> str | None:
    """Why the recipes of a group (what `check` says of each) cannot be updated together; None if they can.

    Every member must have a newer version or be up to date. Each goes to its
    own newest version, but members that have the same version now must also
    get the same new one.
    """
    for entry in entries:
        if entry["status"] not in ("outdated", "up to date"):
            return f"{short_name(entry)}: {entry['reason']}"
    for current in {e["current"] for e in entries}:
        newest = {short_name(e): e.get("version", current) for e in entries if e["current"] == current}
        top = max(newest.values(), key=_key)
        if behind := [f"{name} ({version})" for name, version in newest.items() if version != top]:
            return f"these have version {current} as others do, but cannot go to {top} with them: {', '.join(behind)}"
    return None


def check(config: Config, runner: Runner, outputs: list[Output]) -> dict:
    """Is there a newer version for the recipe of `outputs` (all of one recipe)?

    `status` is `outdated` if so (`version`: the one to update to), else it
    says with `reason` why not (`waiting`: conda-forge does not have a newer
    native package yet; if it has one, but not the newest, an `outdated` entry
    has that reason). `found_by: probing` if no list of versions was
    found and the next ones were tried: there may be newer ones.
    """
    first = outputs[0]
    entry = {"recipe": str(first.recipe_dir), "packages": sorted({o.name for o in outputs})}
    if group := group_of(first):
        entry["group"] = group

    def done(status, reason=None):
        return entry | {"status": status} | ({"reason": reason} if reason else {})

    settings = first.extra.get("version-updates") or {}
    allow = "none" if first.extra.get("skip-auto-updates") else str(settings.get("allow", "major"))
    if allow == "none":
        return done("skipped", settings.get("reason") or "the recipe opts out of version updates")
    text = (first.recipe_dir / "recipe.yaml").read_text()
    line = _version_line(text)
    # (a package version has no "-": recipes write `version | replace("-", "_")`)
    if not line or line[2].replace("-", "_") != first.version:
        return done("unknown", "the version is not a plain value in the recipe's context")
    entry["current"] = current = line[2]
    if not first.sources:
        return done("skipped", "the recipe has no source with a url and a checksum")
    url = first.sources[0]["url"]
    repo = settings.get("repo")
    try:
        versions = None if repo else index_versions(url)
        if versions is None and (repo := repo or repository(url)):
            listing = runner.read(["git", "ls-remote", "--tags", "--refs", repo])
            versions = tag_versions([line.split("refs/tags/")[1] for line in listing.splitlines()], current, url)
            if versions is None:
                return done("unknown", f"no tag for {current} in {repo}; name the git repository with its tags in extra: version-updates: repo")
        elif versions is None:
            entry["found_by"] = "probing"
            versions = _probe_source(config, first, text, current, allow)
            if isinstance(versions, str):
                return done("unknown", f"{versions}; name the git repository with its tags in extra: version-updates: repo")
    # (one unreachable source must not stop the others)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        return done("unknown", f"cannot read the versions of {url}: {error}")
    newer = sorted((v for v in versions if _key(v) > _key(current)), key=_key)
    if not newer:
        return done("up to date")
    entry["latest"] = latest = newer[-1]
    if settings.get("conda-forge", first.name.startswith("r-") and re.match(CRAN, url)):
        try:
            native = native_versions(first.name)
        except (OSError, ValueError) as error:
            return done("unknown", f"cannot read the versions of {first.name} on conda-forge: {error}")
        if native:  # (else there is no native package it could differ from)
            newer = [v for v in native if _key(v) > _key(current)]
            if _key(native[-1]) < _key(latest):
                entry["reason"] = f"the newest native {first.name} on conda-forge is {native[-1]}, not {latest}"
            if not newer:
                return done("waiting")
    newer = [v for v in newer if allowed(allow, current, v)]
    if not newer:
        return done("skipped", settings.get("reason") or f"the recipe only allows {allow} updates")
    entry["version"] = newer[-1]
    return done("outdated")


def _rename_sdist(text: str, url: str, version: str) -> str:
    """`text` with the file name PyPI has for `version` in the source url, if `url` (rendered) has another one."""
    project = re.match(PYPI, url)
    if not project:
        return text
    files = _json(f"https://pypi.org/pypi/{project[1]}/{version}/json")["urls"]
    names = [f["filename"] for f in files if f["packagetype"] == "sdist"]
    lines = list(re.finditer(r"/packages/source/.*/([^/\n]+?)['\"]?[ \t]*(?:#.*)?$", text, re.MULTILINE))
    if not names or url.endswith("/" + names[0]) or version not in names[0] or len(lines) != 1:
        return text
    return text[: lines[0].start(1)] + names[0].replace(version, "${{ version }}") + text[lines[0].end(1) :]


def _checksum(urls: list[str]) -> str:
    """The sha256 of a source, from the first of its mirrors that has it."""
    for url in urls:
        try:
            with open_url(url, timeout=TIMEOUT) as response:
                return hashlib.file_digest(response, "sha256").hexdigest()
        except OSError as error:
            problem = error
    raise CannotUpdate(f"cannot download {urls[0]}: {problem}")


def failing_patches(config: Config, recipe_dir: Path, sources: list[dict]) -> dict:
    """Which patches of the (rendered) `sources` do not apply: `{"patches_failed": [...]}`, or {} if all do.

    rattler-build applies them, in the build of a recipe that has nothing but
    these sources. It stops at the first patch that fails, so that one is
    taken out and the rest is tried again. If it fails for another reason,
    the result is `{"patches_unchecked": <its error>}`.
    """
    failed = []
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(shutil.copytree(recipe_dir, Path(folder) / "recipe"))
        cmd = [config.rattler_build, "build", "--recipe", str(copy), "--output-dir", f"{folder}/output", "--test", "skip", "--log-style", "plain"]
        while any(source.get("patches") for source in sources):
            # (without a script rattler-build would run the build.sh of the recipe)
            recipe = {"package": {"name": "patches", "version": "0"}, "source": sources, "build": {"script": "exit 0"}}
            (copy / "recipe.yaml").write_text(json.dumps(recipe))
            result = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
            if result.returncode == 0:
                break
            tried = re.findall(r"Applying patch: .*?/recipe/(.+)\n\s*Error:", result.stderr)
            if not tried or tried[0] in failed:
                error = result.stderr[result.stderr.rfind("Error:") :].strip()
                return {"patches_unchecked": error[:500]} | ({"patches_failed": failed} if failed else {})
            failed += tried
            sources = [s | {"patches": [p for p in s.get("patches") or [] if p not in failed]} for s in sources]
    return {"patches_failed": failed} if failed else {}


def updated_text(config: Config, outputs: list[Output], version: str) -> tuple[str, dict]:
    """The recipe.yaml of `outputs` updated to `version`, and what `failing_patches` says of it.

    Raises `CannotUpdate`. Nothing is written.
    """
    first = outputs[0]
    # The new checksums: render the recipe with the new version (the urls are
    # made from it) and download what changed.
    text = _with_version((first.recipe_dir / "recipe.yaml").read_text(), version)
    try:
        output = render_text(config, first, text)[0]
        renamed = _rename_sdist(text, output.sources[0]["url"], version) if output.sources else text
        if renamed != text:
            text = renamed
            output = render_text(config, first, text)[0]
    except RuntimeError as error:
        raise CannotUpdate(f"the recipe does not render with version {version}: {error}")
    except (OSError, ValueError) as error:
        raise CannotUpdate(f"cannot read the files of version {version} at PyPI: {error}")
    if "-" in output.version:
        raise CannotUpdate(f'a package version cannot be {version}; use version: ${{{{ version | replace("-", "_") }}}} in the package section')
    changed = [(old, new) for old, new in zip(first.sources, output.sources) if old["url"] != new["url"]]
    if not changed or len(output.sources) != len(first.sources):
        raise CannotUpdate("the version is not what the source url is made from")
    checksums = {old["sha256"]: _checksum(new["urls"]) for old, new in changed}
    for old, new in checksums.items():
        text = text.replace(old, new)
    text = re.sub(r"^(\s*(?:build_)?number:\s*)\d+(\s*)$", r"\g<1>0\g<2>", text, count=1, flags=re.MULTILINE)
    sources = [s | {"sha256": checksums.get(s["sha256"], s["sha256"])} if s.get("sha256") else s for s in output.all_sources]
    return text, failing_patches(config, first.recipe_dir, sources)


def update(config: Config, runner: Runner, recipes: dict[str, list[Output]], unit: list[dict]) -> list[dict]:
    """Update the outdated recipes of a `unit` (the entries of a group, or of one recipe): all or none.

    `recipes`: the outputs of each recipe. Returns the entries with their new
    status: `unknown` for a recipe that cannot be updated, the other outdated
    ones are then `blocked`. An updated one has `patches_failed` if patches do
    not apply to the new source, `patches_unchecked` if they could not be tried.
    """
    outdated = [e for e in unit if e["status"] == "outdated"]

    def text_of(entry):
        try:
            return updated_text(config, recipes[entry["recipe"]], entry["version"])
        except CannotUpdate as error:
            return error

    with ThreadPoolExecutor() as pool:
        texts = {e["recipe"]: text for e, text in zip(outdated, pool.map(text_of, outdated))}
    failed = [e for e in outdated if isinstance(texts[e["recipe"]], CannotUpdate)]
    if failed:
        problem = f"group {unit[0].get('group')}: {short_name(failed[0])}: {texts[failed[0]['recipe']]}"
        unit = [e | {"status": "unknown", "reason": str(texts[e["recipe"]])} if e in failed else e for e in unit]
        return with_status(unit, "blocked", problem)
    if not runner.dry_run:
        for recipe, (text, _) in texts.items():
            (recipes[recipe][0].recipe_dir / "recipe.yaml").write_text(text)
    unit = [e | texts[e["recipe"]][1] if e["recipe"] in texts else e for e in unit]
    return with_status(unit, "would update" if runner.dry_run else "updated")


def with_status(unit: list[dict], status: str, reason: str | None = None) -> list[dict]:
    """`unit` with this status for its outdated recipes."""
    new = {"status": status} | ({"reason": reason} if reason else {})
    return [e | new if e["status"] == "outdated" else e for e in unit]
