"""Carry recipes, and later fixes to them, over from the old recipes repo.

`ported.json` in the recipes repo records for every ported recipe where it
came from and at which commit of the old repo. An update merges what changed
in the old repo since that commit into the recipe here (3-way, per file), so
changes made here are kept.
"""

import io
import json
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from . import Error
from .config import Config

PORTED = "ported.json"


def _config(config: Config):
    if config.port is None:
        raise Error("error: no [port] section in emforge.toml; add source, ref and paths of the old repo")
    return config.port


def _git(config: Config, *args) -> bytes:
    cmd = ["git", "-C", str(_config(config).source), *args]
    return subprocess.run(cmd, check=True, capture_output=True).stdout


def load(config: Config) -> dict:
    path = config.root / PORTED
    return json.loads(path.read_text()) if path.is_file() else {}


def _save(config: Config, ported: dict) -> None:
    (config.root / PORTED).write_text(json.dumps(ported, indent=2, sort_keys=True) + "\n")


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


def add(config: Config, source: str, dest: str | None, dry_run: bool) -> dict:
    """Copy the recipe folder `source` of the old repo to `dest` here."""
    source = source.strip("/")
    dest = (dest or source).strip("/")
    ported = load(config)
    if dest in ported or (config.root / dest).exists():
        raise Error(f"error: {dest} already exists; use `emforge port update {dest}`")
    commit = _head(config)
    files = _files(config, commit, source)
    if "recipe.yaml" not in files:
        raise Error(f"error: no recipe.yaml in {source} at {_config(config).ref}; see `emforge port status`")
    if not dry_run:
        for rel, executable in files.items():
            _write(config.root / dest / rel, _show(config, commit, f"{source}/{rel}"), executable)
        _save(config, ported | {dest: {"source": source, "commit": commit}})
    return {"dest": dest, "source": source, "commit": commit, "files": sorted(files)}


def remove(config: Config, dest: str) -> None:
    """Take a ported recipe back out: delete its folder and its entry in ported.json."""
    shutil.rmtree(config.root / dest)
    ported = load(config)
    ported.pop(dest, None)
    _save(config, ported)


def export(config: Config, sources: list[str], folder: Path) -> None:
    """Write the recipe folders `sources` of the old repo (at its ref) into `folder`."""
    data = _git(config, "archive", "--format=tar", _head(config), "--", *sources)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(folder, filter="data")


def files_info(folder: Path) -> dict:
    """What the files of a recipe folder say about its build: patches, lines of build scripts."""
    files = [f for f in folder.rglob("*") if f.is_file()]
    scripts = [f for f in files if f.suffix in (".sh", ".bat")]
    return {
        "patches": sum(f.suffix in (".patch", ".diff") for f in files),
        "script_lines": sum(len(f.read_text(errors="replace").splitlines()) for f in scripts),
    }


def status(config: Config) -> dict:
    """Which ported recipes changed in the old repo, and which old recipes are not ported."""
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
    unported = sorted(old - {entry["source"] for entry in ported.values()})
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
        ported[dest]["commit"] = head
        _save(config, ported)
    return {"dest": dest, "applied": applied, "conflicts": conflicts}
