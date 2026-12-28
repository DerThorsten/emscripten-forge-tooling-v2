"""Carry recipes, and later fixes to them, over from the old recipes repo.

`ported/<folder in the old repo>.json` in the recipes repo records for every
ported recipe where it is here and at which commit of the old repo it was
taken (a file each: pull requests do not conflict). An update merges what changed
in the old repo since that commit into the recipe here (3-way, per file), so
changes made here are kept.
"""

import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from . import Error
from .config import Config

PORTED = "ported"


def _config(config: Config):
    if config.port is None:
        raise Error("error: no [port] section in emforge.toml; add source, ref and paths of the old repo")
    return config.port


def _git(config: Config, *args) -> bytes:
    cmd = ["git", "-C", str(_config(config).source), *args]
    return subprocess.run(cmd, check=True, capture_output=True).stdout


def load(config: Config) -> dict:
    """Recipe folder here -> its `source` (folder in the old repo) and `commit`."""
    ported, folder = {}, config.root / PORTED
    for path in sorted(folder.rglob("*.json")):
        entry = json.loads(path.read_text())
        ported[entry["dest"]] = {"source": path.relative_to(folder).as_posix().removesuffix(".json"), "commit": entry["commit"]}
    return ported


def _record(config: Config, source: str, dest: str, commit: str) -> None:
    text = json.dumps({"commit": commit, "dest": dest}, indent=2) + "\n"
    _write(config.root / PORTED / f"{source}.json", text.encode(), False)


def _head(config: Config) -> str:
    return _git(config, "rev-parse", _config(config).ref).decode().strip()


def _files(config: Config, commit: str, source: str) -> dict[str, bool]:
    """Files of a folder at a commit: path relative to the folder -> is executable."""
    listing = _git(config, "ls-tree", "-r", "-z", commit, "--", source + "/").decode()
    files = {}
    for line in filter(None, listing.split("\0")):
        meta, path = line.split("\t", 1)
        files[path[len(source) + 1 :]] = meta.startswith("100755")
    return files


def _show(config: Config, commit: str, path: str) -> bytes:
    return _git(config, "show", f"{commit}:{path}")


def _write(path: Path, content: bytes, executable: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    path.chmod(0o755 if executable else 0o644)


def _blocks(lines: list[str], key: str):
    """(index of the first line, lines) of each block `key:` list in `lines`."""
    for i, line in enumerate(lines):
        found = re.fullmatch(rf"( *){key}:\s*", line)
        if not found:
            continue
        block = []
        for other in lines[i + 1 :]:
            stripped = other.lstrip(" ")
            depth = len(other) - len(stripped)
            content = stripped.strip() and not stripped.startswith("#")
            if content and (depth < len(found[1]) or depth == len(found[1]) and not stripped.startswith("- ")):
                break
            block.append(other)
        yield i + 1, block


_PYTHON = r"(?<![\w-])python(?![\w-])"


def _host_python(text: str):
    """Host requirements with `python-dev` but not `python`: add `python` before it.

    The variant file pins `python`, not `python-dev`: without `python` in
    host, host gets the newest Python, not the variant's, and the build fails
    ("Version mismatch: host=3.15, build=3.14"). Only the plain `- python-dev`
    line of a block `host:` list is handled; anything else is left alone.
    """
    lines = text.splitlines(keepends=True)
    inserts = []
    for start, block in _blocks(lines, "host"):
        dev = next((j for j, other in enumerate(block) if re.fullmatch(r" *- python-dev *(#.*)?\s*", other)), None)
        if dev is not None and not re.search(_PYTHON, "".join(block)):
            inserts.append((start + dev, re.match(r" *- ", block[dev])[0] + "python\n"))
    for at, new in reversed(inserts):
        lines.insert(at, new)
    if inserts:
        return "".join(lines), "python added before python-dev in host (else host gets the newest python, not the variant's)"


def _build_python(text: str):
    """Python only as a build tool: `- python` in build becomes `- python >=3.12`.

    A dependency without a version that is a key of the variant file is a
    variant: the recipe is built once per Python, with py314/py315 in the
    build string, though nothing in it is for Python. With a version it is
    not. Left alone when Python is in a host list or cross-python is used:
    then build and host Python must be the variant's.
    """
    lines = text.splitlines(keepends=True)
    in_host = r"(?<![\w-])python(-dev)?(?![\w-])"
    if "cross-python" in text or any(re.search(in_host, "".join(block)) for _, block in _blocks(lines, "host")):
        return None
    found = [start + j for start, block in _blocks(lines, "build") for j, line in enumerate(block) if re.fullmatch(r" *- python *(#.*)?\s*", line)]
    for at in found:
        lines[at] = re.match(r" *- python", lines[at])[0] + " >=3.12\n"
    if found:
        return "".join(lines), "python in build pinned to >=3.12 (only a build tool: else built once per Python, with py3xx in the build string)"


def _host_python_version(text: str):
    """`- python >=3.8` in a host list becomes `- python`.

    With a version, python in host is no variant: host gets the newest Python
    while build gets the variant's, and the build fails ("Version mismatch:
    host=3.15, build=3.14"). Only a lower bound is changed.
    """
    lines = text.splitlines(keepends=True)
    found = [start + j for start, block in _blocks(lines, "host") for j, line in enumerate(block)
             if re.fullmatch(r" *- python *>=? *[\d.]+ *(#.*)?\s*", line)]
    for at in found:
        lines[at] = re.match(r" *- python", lines[at])[0] + "\n"
    if found:
        return "".join(lines), "version of python in host removed (with one it is no variant: host and build Python differ)"


# Ad-hoc fixes for old recipes, applied by `add`: each takes the text of
# recipe.yaml and returns (new text, reason), or None if it does not apply.
FIXES = [_host_python, _build_python, _host_python_version]


def prefixed(config: Config, source: str) -> Path | None:
    """The folder with our fixed version of the old recipe `source`, if there is one.

    `prefixed` in [port]: a folder here that has, under the path of the old
    repo, whole recipe folders of old recipes that do not work unchanged.
    Such a folder is taken in place of the old repo's.
    """
    base = _config(config).prefixed
    return base / source if base and (base / source / "recipe.yaml").is_file() else None


def add(config: Config, source: str, dest: str | None, dry_run: bool) -> dict:
    """Copy the recipe folder `source` to `dest` here, with the `FIXES`: our prefixed version if there is one, else the old repo's."""
    source = source.strip("/")
    dest = (dest or source).strip("/")
    ported = load(config)
    if dest in ported or (config.root / dest).exists():
        raise Error(f"error: {dest} already exists; use `emforge port update {dest}`")
    commit = _head(config)
    if "recipe.yaml" not in _files(config, commit, source):
        raise Error(f"error: no recipe.yaml in {source} at {_config(config).ref}; see `emforge port status`")
    with tempfile.TemporaryDirectory() as tmp:
        export(config, [source], Path(tmp))
        folder = Path(tmp) / source
        files = {str(f.relative_to(folder)): f for f in sorted(folder.rglob("*")) if f.is_file()}
        recipe = files["recipe.yaml"].read_text()
        ours = prefixed(config, source)
        fixed = [f"our version in {ours.relative_to(config.root)}"] if ours else []
        for fix in FIXES:
            if found := fix(recipe):
                recipe = found[0]
                fixed.append(found[1])
        if not dry_run:
            for rel, file in files.items():
                content = recipe.encode() if rel == "recipe.yaml" else file.read_bytes()
                _write(config.root / dest / rel, content, os.access(file, os.X_OK))
            _record(config, source, dest, commit)
    return {"dest": dest, "source": source, "commit": commit, "files": sorted(files), "fixed": fixed}


def remove(config: Config, dest: str) -> None:
    """Take a ported recipe back out: delete its folder and its file in ported/."""
    shutil.rmtree(config.root / dest)
    if entry := load(config).get(dest):
        (config.root / PORTED / f"{entry['source']}.json").unlink()


def export(config: Config, sources: list[str], folder: Path) -> None:
    """Write the recipe folders `sources` of the old repo (at its ref) into `folder`; our prefixed version where there is one."""
    data = _git(config, "archive", "--format=tar", _head(config), "--", *sources)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(folder, filter="data")
    for source in sources:
        if ours := prefixed(config, source):
            shutil.rmtree(folder / source)
            shutil.copytree(ours, folder / source)


def files_info(folder: Path) -> dict:
    """What the files of a recipe folder say about its build: patches, lines of build scripts."""
    files = [f for f in folder.rglob("*") if f.is_file()]
    scripts = [f for f in files if f.suffix in (".sh", ".bat")]
    return {
        "patches": sum(f.suffix in (".patch", ".diff") for f in files),
        "script_lines": sum(len(f.read_text(errors="replace").splitlines()) for f in scripts),
    }


def status(config: Config) -> dict:
    """Which ported recipes changed in the old repo, and which old recipes are not ported.

    Old recipes in `skip` ([port] in emforge.toml) are not wanted here and not listed.
    """
    ported = load(config)
    head = _head(config)
    changed, unknown = [], []
    for dest, entry in sorted(ported.items()):
        # ported from a commit that is not in the old repo (another branch or fork): cannot compare
        known = subprocess.run(["git", "-C", str(_config(config).source), "cat-file", "-e", entry["commit"] + "^{commit}"], capture_output=True)
        if known.returncode != 0:
            unknown.append(dest)
            continue
        diff = _git(config, "diff", "--name-only", entry["commit"], head, "--", entry["source"] + "/")
        if diff.strip():
            changed.append(dest)
    listing = _git(config, "ls-tree", "-r", "--name-only", head, "--", *_config(config).paths).decode()
    old = {line.removesuffix("/recipe.yaml") for line in listing.splitlines() if line.endswith("/recipe.yaml")}
    unported = sorted(old - {entry["source"] for entry in ported.values()} - set(_config(config).skip))
    up_to_date = len(ported) - len(changed) - len(unknown)
    return {"changed": changed, "unknown": unknown, "up_to_date": up_to_date, "unported": unported}


def _merge(current: bytes, base: bytes, other: bytes) -> tuple[bytes, bool]:
    """3-way merge of one file. Returns the result and whether it has conflicts."""
    with tempfile.TemporaryDirectory() as tmp:
        paths = []
        for name, content in (("ours", current), ("base", base), ("old-repo", other)):
            paths.append(Path(tmp) / name)
            paths[-1].write_bytes(content)
        result = subprocess.run(["git", "merge-file", "-p", *map(str, paths)], capture_output=True)
    if result.returncode < 0 or result.returncode > 127:  # not mergeable, e.g. a binary file
        return current, True
    return result.stdout, result.returncode != 0


def update(config: Config, dest: str, dry_run: bool) -> dict:
    """Merge what changed in the old repo since the last port into `dest`."""
    ported = load(config)
    if dest not in ported:
        raise Error(f"error: {dest} is not a ported recipe; see `emforge port status`")
    source, base_commit = ported[dest]["source"], ported[dest]["commit"]
    head = _head(config)
    base_files, new_files = _files(config, base_commit, source), _files(config, head, source)

    applied, conflicts = [], []
    for rel in sorted(base_files | new_files):
        base = _show(config, base_commit, f"{source}/{rel}") if rel in base_files else None
        other = _show(config, head, f"{source}/{rel}") if rel in new_files else None
        target = config.root / dest / rel
        current = target.read_bytes() if target.is_file() else None
        if base == other and base_files.get(rel) == new_files.get(rel) or current == other:
            continue  # nothing changed in the old repo, or we already have it
        if current == base:  # untouched here: take the old repo's version
            merged, conflict = other, False
        elif None in (base, other, current):  # added or deleted on one side, changed on the other
            merged, conflict = current, True
        else:
            merged, conflict = _merge(current, base, other)
        (conflicts if conflict else applied).append(rel)
        if dry_run or merged == current:
            continue
        if merged is None:
            target.unlink()
        else:  # on a conflict this is the file with conflict markers
            _write(target, merged, new_files.get(rel, False))
    if not dry_run:
        _record(config, source, dest, head)
    return {"dest": dest, "applied": applied, "conflicts": conflicts}
