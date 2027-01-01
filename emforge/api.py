"""The Python API of emforge: one function per command.

Every function takes the config file of a recipes repo, returns plain data
(what the command prints with `--json`) and raises `emforge.Error` when it
cannot do its job. With `dry_run` everything runs except the steps that
change something; those are in the result instead.
"""

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from zipfile import BadZipFile

import networkx as nx
from rattler import BuildString, MatchSpec, PackageRecord, Version, VersionSpec

from . import Error, github, linked, pins, port
from . import bump as bump_rules
from . import config as config_module
from . import migrate as migration
from .graph import build_graph, build_order, installed
from .graph import dependents as graph_dependents
from .lint import lint as lint_rules
from .render import FLAVORS, Output, render_all, render_command, render_recipe
from .runner import Runner, open_url
from .report import warnings as package_warnings
from .sizes import contents as package_contents
from .verify import ABI_PIN, read_package
from .verify import verify as verify_rules

CONFIG = "emforge.toml"
PATCHES_TO_FIX = "**Patches to fix before this can build**"  # start of the text of a version update that needs work


def _load(config, platform: str | None, variant: dict[str, str] = {}):
    """Config, rendered outputs and graph. Fails if a recipe does not render."""
    config = config_module.load(Path(config))
    outputs, failures = render_all(config, platform, variant)
    if failures:
        raise Error("\n".join(f"error: cannot render {f['recipe_dir']} ({f['platform'] or 'native'}):\n{f['error']}" for f in failures))
    return config, outputs, build_graph(outputs)


def _package_names(config, outputs: list[Output], names) -> list[str]:
    """Package names for `names`, each a package name or a folder with recipes.

    A folder (relative to the current folder or to the repo) stands for the
    packages of every recipe in it. A package name wins over a folder of the
    same name, unless it is written as a path (`./numpy`, `recipes/.../numpy`).
    """
    known = {o.name for o in outputs}
    result = []
    for name in names:
        folders = [f.resolve() for f in (Path(name), config.root / name) if f.is_dir()]
        if not folders or (name in known and os.sep not in name):
            result.append(name)  # (an unknown name is reported by the graph)
            continue
        found = sorted({o.name for o in outputs if o.recipe_dir.resolve().is_relative_to(folders[0])})
        if not found:
            raise Error(f"error: no recipe in {name}; run `emforge list` to see all packages and their folders")
        result += found
    return result


def list_packages(*names: str, platform: str | None = None, config=CONFIG) -> list[dict]:
    """Every package the recipes produce, one entry per package, variant and platform.

    `names`: only these packages (package names, or folders with recipes).
    `platform`: of the wasm packages, only those for this platform; the native
    packages are always included. `native`: only the native ones.
    """
    config, outputs, graph = _load(config, platform)
    if names:
        wanted = set(build_order(graph, _package_names(config, outputs, names)))  # (fails on an unknown name)
        outputs = [o for o in outputs if o.name in wanted]
    return [o.to_json() for o in sorted(outputs, key=lambda o: (o.name, o.platform, o.build_string))]


def dependents(*names: str, platform: str | None = None, config=CONFIG) -> list[str]:
    """Every package that directly or indirectly needs `names`, in build order.

    A name is a package name or a folder with recipes.
    """
    config, outputs, graph = _load(config, platform)
    return build_order(graph, graph_dependents(graph, _package_names(config, outputs, names)))


def pin(*names: str, config=CONFIG, dry_run: bool = False) -> list[dict]:
    """Write pins into the variant file: one for every wasm package that has none, or new ones for `names`.

    Without names: each wasm package without a pin gets one for the newest
    version we build, as wide as its major version (`1.*`; `0.3.*` for 0.x).
    With names (packages or folders): their pins move to the newest version we
    build and keep their width (`1.6.*` -> `1.7.*`); what is built with them
    is then missing on the channel (see `migrate`). Only a pin written in one
    line (`name: [1.*]`) is changed. Returns `package`, `old` and `new` of
    each pin that changes; with `dry_run` nothing is written.
    """
    config, outputs, _ = _load(config, None)
    pinned = pins.read(config)
    versions = defaultdict(set)
    for output in outputs:
        if output.build_for:
            versions[output.name].add(output.version)
    wanted = _package_names(config, outputs, names)
    if unknown := sorted(set(wanted) - set(versions)):
        raise Error(f"error: no wasm recipe produces {', '.join(unknown)}; run `emforge list` to see all packages")
    changes = []
    for name in sorted(wanted or (n for n in versions if pins.key(n) not in pinned)):
        old = pinned.get(pins.key(name))
        if old is not None and len(old) != 1:
            raise Error(f"error: {name} has {len(old)} values in {pins.file(config).name} (a build per value); change it there by hand")
        newest = max(versions[name], key=Version)
        new = pins.value(newest, pins.width(old) if old else None)
        if not (old and pins.fits(old, newest)):
            changes.append({"package": name, "old": old[0] if old else None, "new": new})
    if changes and not dry_run:
        pins.write(config, {change["package"]: change["new"] for change in changes})
    return changes


def licenses(*names: str, platform: str | None = None, config=CONFIG) -> list[dict]:
    """The licenses of the code inside `names` (default: every package that has some).

    Per package: its own `license`, `linked` (each static or header-only
    package it is built with, directly or through other such packages, and
    its license) and `flags`: the linked ones with a stronger copyleft license
    (LGPL < GPL < AGPL) than the package names itself. A hint for a person;
    only license names are compared. A name is a package name or a folder.
    """
    config, outputs, _ = _load(config, platform)
    wanted = set(_package_names(config, outputs, names))
    return [entry for entry in linked.licenses(config, outputs) if not wanted or entry["package"] in wanted]


def order(*names: str, platform: str | None = None, config=CONFIG) -> list[str]:
    """`names` (default: all packages) in the order they have to be built.

    A name is a package name or a folder with recipes.
    """
    config, outputs, graph = _load(config, platform)
    return build_order(graph, _package_names(config, outputs, names) or None)


def _changed_names(config, runner: Runner, outputs: list[Output], since: str) -> list[str]:
    """Names of the packages whose recipe folder changed on the way from `since` to HEAD.

    From their merge base (`since...HEAD`): what `since` gained meanwhile (main
    moving under a pull request) is not a change of ours.
    """
    files = runner.read(["git", "diff", "--name-only", f"{since}...HEAD"], cwd=config.root).split()
    changed = [config.root / f for f in files]
    return sorted({o.name for o in outputs if any(f.is_relative_to(o.recipe_dir) for f in changed)})


def _file_name(output: Output) -> str:
    return f"{output.name}-{output.version}-{output.build_string}.conda"


def _on_channel(config, platform: str, name: str) -> bool:
    """Is this package file on our channel (the first in `channels`)?

    The channel is asked for the file, not for its index: prefix.dev writes
    the index up to 30 minutes after an upload.
    """
    try:
        open_url(f"{config.channels[0]}/{platform}/{name}").close()
    except (OSError, ValueError):  # not there, or the channel is only a name
        return False
    return True


def _present(config, files: list[tuple[str, str]]) -> list[bool]:
    """`_on_channel` for many (platform folder, file name) at once."""
    with ThreadPoolExecutor(32) as pool:
        return list(pool.map(lambda f: _on_channel(config, *f), files))


def status(*names: str, platform: str | None = None, config=CONFIG) -> dict:
    """What the recipes produce, and which of it is on our channel.

    Nothing is remembered: the recipes are rendered and the channel is asked
    for every package file. `packages` has one entry per package file, with
    `on_channel`. `summary` counts them (`[on the channel, all]`) per platform
    and per value of every key of the variant file that has more than one
    value: that is the progress of a migration. Native packages are only
    known for the platform this runs on.
    `names`, `platform`: as for `list_packages`.
    """
    packages = list_packages(*names, platform=platform, config=config)
    config = config_module.load(Path(config))
    found = _present(config, [(p["platform"], f"{p['name']}-{p['version']}-{p['build_string']}.conda") for p in packages])
    for package, on_channel in zip(packages, found):
        package["on_channel"] = on_channel
    # (top-level keys of the variant file; no YAML reader needed for that)
    text = config.variant_config.read_text() if config.variant_config.is_file() else ""
    keys = ["platform"] + re.findall(r"^([\w.-]+):", text, re.MULTILINE)
    summary = {}
    for key in keys:
        counts = {}
        for package in packages:
            value = package["platform"] if key == "platform" else package["variant"].get(key)
            # (a value that is not in the file is the pin of one package build, not a variant)
            if value is not None and (key == "platform" or value in text):
                count = counts.setdefault(value, [0, 0])
                count[0] += package["on_channel"]
                count[1] += 1
        if key == "platform" or len(counts) > 1:
            summary[key] = dict(sorted(counts.items()))
    return {"channel": config.channels[0], "packages": packages, "summary": summary}


def bump(*names: str, pull_requests: bool = False, limit: int | None = None, group_wave: int = 10, config=CONFIG, dry_run: bool = False) -> list[dict]:
    """Update recipes to the newest released version of their source.

    `names`: package names or folders with recipes (default: all recipes).
    One entry per recipe: its `status` (updated, up to date, skipped, unknown,
    outdated: not updated because of `limit`, blocked: another member of its
    update group cannot be updated, waiting: in a later wave of its group, or
    an R package whose newer version conda-forge does not have natively yet),
    its `group` if it names one, the `current` version, the
    `latest` one and the `version` it was updated to, and the `reason` when it
    was skipped, the newest version is not known or not the one taken;
    `patches_failed`: the patches of the recipe that do not apply to the new
    source (it is updated all the same), `patches_unchecked`: why they could
    not be tried; `found_by: probing` if the
    source has no list of versions and the next ones were tried. `limit`: update at most so
    many recipes. Only the recipe files are changed; nothing is committed. See
    `emforge/bump.py` for what a recipe can say about its updates.

    The recipes of an update group are updated in waves of at most
    `group_wave` recipes, in build order; the next wave starts when the
    packages of the one before are on the channel. If one member cannot be
    updated, none is. Naming one means all of them, and a wave counts as one
    for `limit`.

    `pull_requests`: instead of changing the working tree, open one pull
    request per recipe or wave (status `opened`, with its `branch` and
    `title`). One whose branch already has one, open, merged or closed, is
    skipped. Stops at the first git or GitHub error (status `failed`).
    """
    if group_wave < 1:
        raise Error("error: --group-wave must be at least 1")
    config, outputs, graph = _load(config, None)
    wanted = set(build_order(graph, _package_names(config, outputs, names) or None))
    groups = {bump_rules.group_of(o) for o in outputs if o.name in wanted} - {None}
    recipes = {}
    for output in sorted(outputs, key=lambda o: o.recipe_dir):
        if output.name in wanted or bump_rules.group_of(output) in groups:
            recipes.setdefault(os.path.relpath(output.recipe_dir, config.root), []).append(output)
    runner = Runner(dry_run)
    existing = {}
    if pull_requests:  # (first: it fails if this cannot work)
        base = github.default_branch(runner, config.root)
        existing = github.pull_requests(runner, config.root)
    with ThreadPoolExecutor() as pool:
        entries = pool.map(lambda recipe: bump_rules.check(config, runner, recipes[recipe]) | {"recipe": recipe}, recipes)
        together = {}  # what is updated together: the recipes of a group, or a single recipe
        for entry in entries:
            together.setdefault(entry.get("group", entry["recipe"]), []).append(entry)
        units = list(together.values())
        for i, unit in enumerate(units):
            if "group" in unit[0] and any(e["status"] == "outdated" for e in unit):
                if problem := bump_rules.group_problem(unit):
                    units[i] = bump_rules.with_status(unit, "blocked", f"group {unit[0]['group']}: {problem}")
                else:
                    units[i] = _next_wave(config, graph, recipes, unit, group_wave, existing)
        outdated = [i for i, unit in enumerate(units) if any(e["status"] == "outdated" for e in unit)]
        if not pull_requests:
            outdated = outdated[:limit]
            updated = pool.map(lambda i: bump_rules.update(config, runner, recipes, units[i]), outdated)
            for i, unit in zip(outdated, updated):
                units[i] = unit
    if pull_requests:
        opened = 0
        for i in outdated:
            units[i] = _bump_pull_request(config, runner, recipes, units[i], base, existing, opened == limit)
            statuses = {e["status"] for e in units[i]}
            opened += bool(statuses & {"opened", "would open"})
            if "failed" in statuses:
                break
    results = {e["recipe"]: e for unit in units for e in unit}
    return [results[recipe] for recipe in recipes]


def _open_wave(group: str, existing: dict) -> str | None:
    """The open pull request of a group (its branch is bump/<group>[-<version>]-<hash>)."""
    branch = re.compile(rf"bump/{re.escape(group)}(-\d[\d.-]*)?-[0-9a-f]{{8}}")
    return next((number for name, number in existing.items() if number.endswith(", open") and branch.fullmatch(name)), None)


def _next_wave(config, graph, recipes: dict, unit: list[dict], size: int, existing: dict) -> list[dict]:
    """The entries of a group, with status `waiting` for the outdated recipes that are not in its next wave.

    A wave is the first `size` outdated recipes in build order: what they need
    of the group (to build, at runtime, for tests) is in the same wave or was
    updated before. It starts when all
    that was updated before is on the channel. Nothing is remembered: this
    follows from the recipes and the channel.
    """
    group = f"group {unit[0]['group']}"
    if number := _open_wave(unit[0]["group"], existing):
        return bump_rules.with_status(unit, "waiting", f"{group}: waits for pull request {number}")
    done = [o for e in unit if e["status"] == "up to date" for o in recipes[e["recipe"]]]
    present = _present(config, [(o.platform, _file_name(o)) for o in done])
    if missing := sorted({f"{o.name} {o.version}" for o, there in zip(done, present) if not there}):
        return bump_rules.with_status(unit, "waiting", f"{group}: not on the channel yet: {', '.join(missing)}")
    outdated = [e["recipe"] for e in unit if e["status"] == "outdated"]
    recipe_of = {o.name: recipe for recipe in outdated for o in recipes[recipe]}
    order = build_order(graph, recipe_of, group={name: name for name in graph} | recipe_of)
    order += [recipe for recipe in outdated if recipe not in order]  # (two recipes may produce the same package name)
    # Recipes that need each other (at runtime or for tests; build_order cut
    # that cycle) are in one wave, even if it gets larger than `size`: the old
    # version of one cannot be installed next to the new version of the other.
    label = {name: name for name in graph} | recipe_of
    needs = nx.DiGraph((label[a], label[b]) for a, b in graph.edges)
    cycle = {recipe: i for i, members in enumerate(nx.strongly_connected_components(needs)) for recipe in members}
    wave, number, taken = {}, 1, 0
    for recipe in order:
        if recipe not in wave:
            together = [r for r in order if cycle.get(r, r) == cycle.get(recipe, recipe)]
            if taken and taken + len(together) > size:
                number, taken = number + 1, 0
            wave |= dict.fromkeys(together, number)
            taken += len(together)
    reason = f"{group}: in wave {{}} of {max(wave.values())}; each starts when the one before is on the channel"
    return [e | {"status": "waiting", "reason": reason.format(wave[e["recipe"]])} if wave.get(e["recipe"], 1) > 1 else e for e in unit]


def _bump_pull_request(config, runner: Runner, recipes: dict, unit: list[dict], base: str, existing: dict, full: bool) -> list[dict]:
    """Open the pull request for one outdated recipe or group, unless there is one or the limit is reached (`full`)."""
    outdated = [e for e in unit if e["status"] == "outdated"]
    waiting = sum(e["status"] == "waiting" for e in unit)
    names = {e["recipe"]: bump_rules.short_name(e) for e in outdated}
    group = unit[0].get("group")
    name = group or names[outdated[0]["recipe"]]
    old, new = {e["current"] for e in outdated}, {e["version"] for e in outdated}
    branch = f"bump/{name}" + (f"-{min(new)}" if len(new) == 1 else "")
    if group:  # (each wave needs its own branch; see _open_wave)
        members = " ".join(sorted(f"{names[e['recipe']]}-{e['version']}" for e in outdated))
        branch += f"-{hashlib.sha256(members.encode()).hexdigest()[:8]}"
    title = f"{name} {min(old)} -> {min(new)}" if len(old) == len(new) == 1 else f"{name}: {len(outdated)} version updates"
    title += f" ({len(outdated)} of {len(unit)} recipes)" if waiting else ""
    if branch in existing:
        return bump_rules.with_status(unit, "skipped", f"has a pull request already ({existing[branch]})")
    if full:
        return unit
    updated = bump_rules.update(config, runner, recipes, unit)
    if any(e["status"] == "unknown" for e in updated):
        return updated
    probed = [names[e["recipe"]] for e in outdated if "found_by" in e]
    problems = [f"- `{e['recipe']}/{patch}` does not apply\n" for e in updated for patch in e.get("patches_failed", [])]
    problems += [f"- the patches of `{e['recipe']}` could not be tried: `{' '.join(e['patches_unchecked'].split())}`\n" for e in updated if "patches_unchecked" in e]
    values = pins.read(config)
    pinned = sorted({p for e in outdated for p in e["packages"] if (pin := values.get(pins.key(p))) and not pins.fits(pin, e["version"])})
    body = (
        (f"{PATCHES_TO_FIX} (tried on the new source):\n\n{''.join(problems)}\n" if problems else "")
        + (
            f"**Newer than the pin** in {pins.file(config).name}: {', '.join(pinned)}. The new version is published next to the old one; "
            "what is built with it keeps the old one until the pin changes.\n\n"
            if pinned
            else ""
        )
        + "Updates to the newest release (version, checksums, build number 0):\n\n"
        + "".join(f"- `{e['recipe']}` ({', '.join(e['packages'])}) {e['current']} -> {e['version']}" + (f" ({e['reason']})" if "reason" in e else "") + "\n" for e in outdated)
        + (f"\n{waiting} more recipes of the group {group} follow when these packages are on the channel; until then it has both versions.\n" if waiting else "")
        + "\nNot done: packages that depend on it are not rebuilt, pins in the variant file are not changed.\n\n"
        + (f"Found by probing (is there a file for the next version?), there may be a newer one: {', '.join(probed)}.\n\n" if probed else "")
        + "Close this pull request to decline this version; it is not proposed again."
    )
    opened = {"branch": branch, "title": title}
    try:
        files = [recipes[e["recipe"]][0].recipe_dir / "recipe.yaml" for e in outdated]
        # (else a person has to look at it, who then sets the label)
        labels = () if problems else (github.AUTOMERGE,)
        github.open_pull_request(runner, config.root, base, branch, files, title, body, labels)
    except Error as error:
        opened |= {"status": "failed", "reason": str(error)}
    else:
        opened["status"] = "would open" if runner.dry_run else "opened"
        existing[branch] = "opened in this run"  # (two recipes may produce the same package name)
    return [e | opened if e["recipe"] in names else e for e in updated]


def _on_linux() -> bool:
    return sys.platform == "linux"


def migrate(*names: str, pull_requests: bool = False, limit: int = 10, max_missing: int = 200, config=CONFIG, dry_run: bool = False) -> dict:
    """Find the recipes whose packages are not on our channel, and open pull requests that rebuild them.

    After a pin in the variant file changed, these are the recipes built with
    it; a migration file adds what was built with its package before its
    date. Nothing is remembered: the recipes are rendered and the channel is
    asked for every file, as `status` does.

    `recipes` has one entry per such recipe, in build order: its `packages`,
    the `missing` files and a `status`: ready, waiting (what it needs is not on
    the channel, or a version update of it is open) or, with `pull_requests`,
    opened, skipped (its branch has a pull request already, open, merged or
    closed), unknown (no single build number to raise) or failed (git or
    GitHub; stops the run), with the `reason`. `names`: only these packages or
    folders. More than `max_missing` recipes are an error: then the channel
    may not have answered.

    `pull_requests`: open at most `limit`, one per ready recipe; recipes that
    need each other share one. It raises the build number, on the branch
    migrate/<package>-<`migrate.key`>. `closed`: open ones of the bot that are
    not needed any more (the packages are there, or the pin or version
    changed), which are closed. Native packages are only known for the platform
    this runs on; their pull requests are only opened and closed on Linux.

    `pins`: the pins that do not take the newest version we build (`package`,
    `old`, `new`, `recipe`); `waiting` until that version is on the channel.
    With `pull_requests` each recipe gets one pull request (branch
    pin/<package>-<hash>) that moves its pins and adds a migration file per
    package, for a person to merge; it has the label `automerge` only if
    nothing else is built with the packages. A closed one declines that pin.

    `migrations`: one entry per migration file (see `_stale`), with the
    recipes left (`stale`), the `blocked` ones and `status` running or
    finished. With `pull_requests` one is opened that deletes a finished file.
    """
    config, outputs, graph = _load(config, None)
    wanted = set(_package_names(config, outputs, names) or graph)
    if unknown := sorted(wanted - set(graph)):
        raise Error(f"error: unknown package(s): {', '.join(unknown)}; run `emforge list` to see all packages")
    runner = Runner(dry_run)
    existing, open_ones = {}, []
    if pull_requests:  # (first: it fails if this cannot work)
        base = github.default_branch(runner, config.root)
        existing = github.pull_requests(runner, config.root)
        open_ones = github.open_bumps(runner, config.root, base)

    files = {(o.platform, _file_name(o)) for o in outputs}
    for _ in range(2):  # (again for those not found: one lost answer must not start a rebuild)
        asked = sorted(files)
        files = {file for file, there in zip(asked, _present(config, asked)) if not there}
    behind = _behind(config, outputs, files)
    # What a migration file asks to rebuild is treated as if it was not there.
    migrations, stale = _stale(config, outputs, files)
    files |= set(stale)
    absent ={o.name for o in outputs if (o.platform, _file_name(o)) in files}
    dirs = {}
    for output in outputs:
        dirs.setdefault(output.name, set()).add(output.recipe_dir)
    order = build_order(graph, absent, group={name: tuple(sorted(found)) for name, found in dirs.items()})
    # Native packages differ per machine, so would the branch names: only the one the workflow runs on opens and closes these.
    native = not pull_requests or _on_linux()
    recipes = {}  # recipe folder -> its outputs, if one of them is missing
    for recipe_dir in dict.fromkeys(d for together in order for d in together):
        mine = [o for o in outputs if o.recipe_dir == recipe_dir and (o.build_for or native)]
        if any((o.platform, _file_name(o)) in files for o in mine):
            recipes[recipe_dir] = mine
    if len(recipes) > max_missing:
        raise Error(f"error: packages of {len(recipes)} recipes are not on {config.channels[0]}; if that is right, allow it with --max-missing")

    # Recipes that need each other are rebuilt together.
    waits = {d: installed(graph, {o.name for o in mine}) & absent for d, mine in recipes.items()}
    needs = nx.DiGraph()
    needs.add_nodes_from(recipes)
    needs.add_edges_from((d, other) for d in recipes for name in waits[d] for other in dirs[name] if other in recipes)
    unit_of = {d: unit for unit in nx.strongly_connected_components(needs) for d in unit}
    units = []
    for recipe_dir in recipes:
        if recipe_dir in unit_of:
            unit = [d for d in recipes if d in unit_of[recipe_dir]]
            for member in unit:
                del unit_of[member]
            units.append(unit)

    def updates(pull_request, unit):
        return any((config.root / f["path"]).is_relative_to(d) for f in pull_request["files"] for d in unit)

    entries, needed, opened = [], set(), 0
    for unit in units:
        mine = [o for d in unit for o in recipes[d]]
        own = {o.name for o in mine}
        name = min(sorted(own), key=len)
        reasons = {m.file: m for o in mine for m in stale.get((o.platform, _file_name(o)), ())}
        branch = f"migrate/{name}-{migration.key(mine, list(reasons.values()))}"
        version_update = next((p for p in open_ones if p["headRefName"].startswith("bump/") and updates(p, unit)), None)
        # (also with a version update open: that may be declined. Once merged, the branch has another name.)
        needed.add(branch)
        if not own & wanted:
            continue
        found = [
            {
                "recipe": os.path.relpath(d, config.root),
                "packages": sorted({o.name for o in recipes[d]}),
                "missing": sorted({f"{o.platform}/{_file_name(o)}" for o in recipes[d]} & {"/".join(f) for f in files}),
            }
            | ({"migrations": sorted(m.package for m in reasons.values())} if reasons else {})
            for d in unit
        ]
        blockers = sorted(set().union(*(waits[d] for d in unit)) - own)
        result = {"status": "ready"}
        if version_update:
            result = {"status": "waiting", "reason": f"#{version_update['number']} updates it to a new version"}
        elif branch in existing:
            reason = f"has a pull request already ({existing[branch]})"
            if existing[branch].endswith(", merged"):
                reason += ", but its packages are not on the channel: look at the publish run"
            result = {"status": "skipped", "reason": reason}
        elif blockers:
            result = {"status": "waiting", "reason": f"needs packages that are not on the channel yet: {', '.join(blockers)}"}
        elif pull_requests and opened < limit:
            result = _migration_pull_request(config, runner, recipes, unit, found, base, branch, name)
            opened += result["status"] in ("opened", "would open")
        entries += [entry | result for entry in found]
        if result["status"] == "failed":
            return {"recipes": entries, "closed": [], "migrations": migrations, "pins": behind}

    # A pin that is behind: one pull request per recipe moves its pins and adds the migration files.
    for recipe in dict.fromkeys(e["recipe"] for e in behind) if pull_requests else []:
        group = [e for e in behind if e["recipe"] == recipe and "status" not in e]
        if group:
            result = _pin_pull_request(config, runner, graph, outputs, group, base, existing)
            for entry in group:
                entry |= result

    # A finished migration file is deleted, by a pull request of its own.
    for entry in migrations if pull_requests else []:
        file = config.root / entry["file"]
        branch = f"migrate/done-{file.stem}-{hashlib.sha256((entry['package'] + entry['date']).encode()).hexdigest()[:8]}"
        if entry["status"] == "finished":
            needed.add(branch)
        if entry["status"] == "finished" and branch not in existing:
            title = f"migration of {entry['package']} is finished"
            body = f"Everything built with {entry['package']} is newer than {entry['date']}. Deletes `{entry['file']}`."
            try:
                if not runner.dry_run:
                    file.unlink()
                github.open_pull_request(runner, config.root, base, branch, [file], title, body, labels=("migration", github.AUTOMERGE))
            except Error as error:
                entry |= {"status": "failed", "reason": str(error)}
                break
            entry["status"] = "would delete" if runner.dry_run else "deleted"

    closed = []
    native_dirs = {o.recipe_dir for o in outputs if not o.build_for}
    for old in open_ones:
        if updates(old, native_dirs) and not native:
            continue
        if old["headRefName"].startswith("migrate/") and old["headRefName"] not in needed and old["author"]["login"] == config.bot:
            github.close(runner, config.root, old["number"], "Not needed any more: the packages are on the channel, or the pin or the version changed.")
            closed.append({key: old[key] for key in ("number", "title", "url")})
    return {"recipes": entries, "closed": closed, "migrations": migrations, "pins": behind}


def _behind(config, outputs: list[Output], missing: set) -> list[dict]:
    """The pins (one value) that do not take the newest version we build: `package`, `old`, `new`, `recipe`.

    `waiting` while that version is not on the channel: it is published first.
    """
    pinned = pins.read(config)
    found = []
    for name in sorted({o.name for o in outputs if o.build_for}):
        old = pinned.get(pins.key(name), [])
        mine = [o for o in outputs if o.name == name and o.build_for]
        newest = max((o.version for o in mine), key=Version)
        if len(old) != 1 or pins.fits(old, newest):
            continue
        new = [o for o in mine if o.version == newest]
        entry = {"package": name, "old": old[0], "new": pins.value(newest, pins.width(old)), "recipe": os.path.relpath(new[0].recipe_dir, config.root)}
        if any((o.platform, _file_name(o)) in missing for o in new):
            entry |= {"status": "waiting", "reason": f"{newest} is not on the channel yet"}
        found.append(entry)
    return found


def _pin_pull_request(config, runner: Runner, graph, outputs: list[Output], group: list[dict], base: str, existing: dict) -> dict:
    """Move the pins of `group` (those of one recipe) and add their migration files, in one pull request; returns the status.

    It gets the label `automerge` only if nothing else is built with these packages.
    """
    names = [e["package"] for e in group]
    new = {e["package"]: e["new"] for e in group}
    branch = f"pin/{min(names, key=len)}-{hashlib.sha256(repr(sorted(new.items())).encode()).hexdigest()[:8]}"
    if branch in existing:
        return {"status": "skipped", "reason": f"has a pull request already ({existing[branch]})"}
    own = {o.name for o in outputs if os.path.relpath(o.recipe_dir, config.root) == group[0]["recipe"]}
    rebuilt = sorted(graph_dependents(graph, names) - own)
    title = "pin: " + ", ".join(f"{e['package']} {e['old']} -> {e['new']}" for e in group)
    body = (
        "A newer version than the pin is on the channel. This moves the pin and adds the migration file; after the merge, "
        '"Migrate" rebuilds what is built with it.\n\n'
        + (f"{len(rebuilt)} package(s) need it, directly or not: {', '.join(rebuilt[:30])}{' ...' if len(rebuilt) > 30 else ''}\n\n" if rebuilt else "Nothing else is built with it.\n\n")
        + "Close this pull request to stay with the old version. If it waits for more than a day, set `date` in the migration file to the day of the merge.\n"
    )
    files = [config.root / "migrations" / f"{name}.yaml" for name in names]
    result = {"branch": branch, "title": title}
    try:
        if not runner.dry_run:
            pins.write(config, new)
            for name, file in zip(names, files):
                file.parent.mkdir(exist_ok=True)
                file.write_text(f"package: {name}\ndate: {datetime.now(timezone.utc).isoformat(timespec='seconds')}\n")
        labels = ("migration",) if rebuilt else ("migration", github.AUTOMERGE)
        github.open_pull_request(runner, config.root, base, branch, [pins.file(config), *files], title, body, labels=labels)
    except Error as error:
        return result | {"status": "failed", "reason": str(error)}
    return result | {"status": "would open" if runner.dry_run else "opened"}


def _stale(config, outputs: list[Output], missing: set) -> tuple[list[dict], dict]:
    """What the migration files of the repo ask to rebuild.

    Returns one entry per migration file, and the files on the channel that are
    older than a migration they are part of (file -> its migrations). A
    migration is `finished` when none is older and none is `missing`.
    `blocked`: recipes whose own requirement does not take the newest version
    of the package (`lua-static <=5.4.9`); a rebuild would change nothing.
    """
    migrations = migration.read(config)
    indexes = {}
    entries, stale = [], {}
    for found in migrations:
        versions = [Version(o.version) for o in outputs if o.name == found.package]
        if not versions:
            raise Error(f"error: {found.file} names {found.package}, which no recipe produces; delete the file or correct the name")
        names = linked.consumers(config, outputs, found.package)
        blocked, old, open_ones = {}, set(), set()
        for output in outputs:
            if output.name not in names:
                continue
            specs = [s for s in output.specs if s.split()[0] == found.package and not VersionSpec(s.split()[1]).matches(max(versions))]
            file = (output.platform, _file_name(output))
            if specs:
                blocked[os.path.relpath(output.recipe_dir, config.root)] = specs[0]
            elif file in missing:
                open_ones.add(output.recipe_dir)
            else:
                if output.platform not in indexes:
                    indexes[output.platform] = _index_files(_channel_index(config, output.platform))
                # (not in the index yet: just uploaded)
                built = indexes[output.platform].get(file[1], {}).get("timestamp")
                if built is not None and built / 1000 < found.date.timestamp():
                    old.add(output.recipe_dir)
                    stale.setdefault(file, []).append(found)
        entries.append(
            {
                "file": os.path.relpath(found.file, config.root),
                "package": found.package,
                "date": found.date.isoformat(),
                "stale": sorted(os.path.relpath(d, config.root) for d in old | open_ones),
                "blocked": [{"recipe": recipe, "requires": spec} for recipe, spec in sorted(blocked.items())],
                "status": "running" if old | open_ones else "finished",
            }
        )
    return entries, stale


def _migration_pull_request(config, runner: Runner, recipes: dict, unit: list[Path], entries: list[dict], base: str, branch: str, name: str) -> dict:
    """Raise the build numbers of the recipes of `unit` in one pull request; returns the status."""
    texts = {d / "recipe.yaml": migration.raise_number((d / "recipe.yaml").read_text()) for d in unit}
    if odd := [os.path.relpath(path, config.root) for path, text in texts.items() if text is None]:
        return {"status": "unknown", "reason": f"does not have exactly one build number to raise: {', '.join(odd)}"}
    pins = {}
    for recipe_dir in unit:
        pins |= migration.changed_pins(config, runner, recipes[recipe_dir])
    migrations = sorted({name for e in entries for name in e.get("migrations", ())})
    why = migration.pins_text(pins) or (f"migration of {', '.join(migrations)}" if migrations else "not on the channel")
    title = f"migrate: {name}" + (f" and {len(unit) - 1} more" if len(unit) > 1 else "") + f" ({why})"
    data = {"recipes": [e["recipe"] for e in entries], "pins": pins, "migrations": migrations, "missing": [f for e in entries for f in e["missing"]]}
    body = (
        "Rebuilds packages that are not on the channel, or older than a migration file (build number raised by 1):\n\n"
        + "".join(f"- `{e['recipe']}`: {len(e['missing'])} missing\n" for e in entries)
        + "\nClose this pull request to leave them out until the pin or the version changes again.\n\n"
        + f"<details><summary>Details</summary>\n\n```json\n{json.dumps(data, indent=2)}\n```\n\n</details>\n"
    )
    result = {"branch": branch, "title": title}
    try:
        if not runner.dry_run:
            for path, text in texts.items():
                path.write_text(text)
        github.open_pull_request(runner, config.root, base, branch, list(texts), title, body, labels=("migration", github.AUTOMERGE))
    except Error as error:
        return result | {"status": "failed", "reason": str(error)}
    return result | {"status": "would open" if runner.dry_run else "opened"}


def automerge(*, limit: int = 10, config=CONFIG, dry_run: bool = False) -> dict:
    """Merge (each as one commit) the open pull requests with the label `automerge` that are green.

    Oldest first, at most `limit`. `merged` lists them, `waiting` the others
    with the label, each with the `reason` (see `_not_ready`; `failed`: GitHub
    refused the merge).
    """
    config, outputs, graph = _load(config, None)
    runner = Runner(dry_run)
    base = github.default_branch(runner, config.root)
    bumps = []
    for bump in github.open_automerges(runner, config.root, base):
        files = [config.root / f["path"] for f in bump["files"]]
        mine = [o for o in outputs if any(f.is_relative_to(o.recipe_dir) for f in files)]
        bumps.append(bump | {"outputs": mine, "names": {o.name for o in mine}})
    result = {"merged": [], "waiting": []}
    for bump in bumps:
        entry = {key: bump[key] for key in ("number", "title", "url")}
        reason = _not_ready(config, runner, outputs, graph, bump, bumps)
        if not reason and len(result["merged"]) >= limit:
            reason = f"ready, but {limit} were merged in this run already"
        if not reason:
            try:
                github.merge(runner, config.root, bump)
            except Error as error:
                reason = str(error)
                entry["failed"] = True
        if reason:
            result["waiting"].append(entry | {"reason": reason})
        else:
            result["merged"].append(entry)
    return result


def rerun(*workflows: str, hours: int = 24, attempts: int = 10, config=CONFIG, dry_run: bool = False) -> dict:
    """Run again the jobs that failed only because GitHub had no machine for them (Mac runners).

    Of the runs of `workflows` (file names) that failed in the last `hours`:
    `rerun` lists those whose failed jobs all never got a machine, `left`
    the others with such a job, each with the `reason`. A run is left if it
    is not current (see `github.failed_runs`: nobody waits for it any more),
    if another job of it really failed, or after `attempts` tries.
    """
    config = config_module.load(Path(config))
    runner = Runner(dry_run)
    since = datetime.fromtimestamp(time.time() - hours * 3600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    result = {"rerun": [], "left": []}
    for workflow in workflows:
        for run in github.failed_runs(runner, config.root, workflow, since):
            if not run["stranded"]:
                continue
            entry = {"run": run["id"], "workflow": workflow, "branch": run["head_branch"], "url": run["html_url"], "jobs": run["stranded"]}
            if not run["current"]:
                reason = "a newer commit, or the pull request is closed"
            elif run["other"]:
                reason = f"{', '.join(run['other'])} failed too"
            elif run["run_attempt"] >= attempts:
                reason = f"tried {run['run_attempt']} times"
            else:
                github.rerun_failed(runner, config.root, run["id"])
                result["rerun"].append(entry)
                continue
            result["left"].append(entry | {"reason": reason})
    return result


WAIT = "wait"  # the check (a job of the test workflow) that fails while a pull request waits
WAITING_LABEL = "waiting-for-pr"  # the label it has meanwhile


def _wait_reasons(config, runner: Runner, number: int, path, known: dict) -> tuple[list[int], list[str]]:
    """What pull request `number` waits for (`github.waits`), and why each of those is not ready.

    Ready: merged. With "publish of" also: the packages of the recipes it
    changed (as they are here now) are in the index of our channel. The
    index, not the files: a build solves with the index, which prefix.dev
    writes some time after an upload.
    `path`: the config file (the recipes are only rendered if needed).
    `known`: an empty dict that keeps what was found, for the next pull request.
    """
    others = github.waits(runner, config.root, number, config.bot)
    reasons = [_not_ready_yet(config, runner, other, published, path, known) for other, published in others.items()]
    return list(others), [reason for reason in reasons if reason]


def _not_ready_yet(config, runner: Runner, other: int, published: bool, path, known: dict) -> str | None:
    """Why a pull request still has to wait for `other`; see `_wait_reasons`."""
    if other not in known:
        known[other] = github.merge_state(runner, config.root, other)
    found = known[other]
    if found["state"] != "merged":
        return f"#{other} is not merged" if found["state"] == "open" else f"#{other} was closed without a merge; delete the line"
    if not published:
        return None
    if "missing" not in found:
        if "outputs" not in known:
            known["outputs"] = _load(path, None)[1]
        files = [config.root / f for f in found["files"]]
        found["missing"] = set()
        for output in known["outputs"]:
            if any(f.is_relative_to(output.recipe_dir) for f in files):
                if output.platform not in known:
                    known[output.platform] = _index_files(_channel_index(config, output.platform))
                if _file_name(output) not in known[output.platform]:
                    found["missing"].add(_file_name(output))
    if missing := found["missing"]:
        shown = ", ".join(sorted(missing)[:3]) + (", ..." if len(missing) > 3 else "")
        return f"#{other} is merged, but {len(missing)} of its packages are not in the channel's index yet ({shown})"
    return None


def waiting(number: int, *, config=CONFIG, dry_run: bool = False) -> dict:
    """Does pull request `number` wait for another one?

    `waits_for`: the numbers its lines `@<bot> wait for #...` name; `reasons`:
    one for each that is not ready (empty: nothing to wait for any more).
    The pull request gets the label `WAITING_LABEL` while it waits and loses
    it when it does not (`label`: True if that worked).
    Run it on the default branch: the recipes there say which packages a
    merged pull request should have published.
    """
    path, config = config, config_module.load(Path(config))
    runner = Runner(dry_run)
    others, reasons = _wait_reasons(config, runner, number, path, {})
    try:
        github.set_label(runner, config.root, number, WAITING_LABEL, bool(reasons))
        label = True
    except Error:  # (a pull request from a fork may not change labels; the check says the same)
        label = False
    return {"number": number, "waits_for": others, "reasons": reasons, "label": label}


def wake(*, config=CONFIG, dry_run: bool = False) -> dict:
    """Start the checks of the pull requests that waited and need not wait any more.

    Of the open pull requests whose newest commit has the failed check `wait`:
    `started` lists those whose checks were started again (`main` is merged
    into the branch), `waiting` the others with their `reasons`.
    """
    path, config = config, config_module.load(Path(config))
    runner = Runner(dry_run)
    base = github.default_branch(runner, config.root)
    result, known = {"started": [], "waiting": []}, {}
    for pull_request in github.waiting_ones(runner, config.root, base, WAIT):
        entry = {key: pull_request[key] for key in ("number", "title", "url")}
        others, reasons = _wait_reasons(config, runner, pull_request["number"], path, known)
        if not reasons and pull_request["isCrossRepository"]:
            reasons = ["is from a fork: its owner has to update the branch"]
        if reasons:
            result["waiting"].append(entry | {"reasons": reasons})
        else:
            github.start_checks(runner, config.root, pull_request)
            result["started"].append(entry | {"waited_for": others})
    return result


def _not_ready(config, runner: Runner, outputs: list[Output], graph, bump: dict, bumps: list[dict]) -> str | None:
    """Why this pull request must not be merged now; None if it can be. `bumps`: all open ones with the label."""
    if bump["isCrossRepository"]:
        return "is from a fork, whose owner can change it after it got the label; merge it by hand"
    if bump["isDraft"]:
        return "is a draft"
    if bump["mergeable"] != "MERGEABLE":
        return "has a merge conflict" if bump["mergeable"] == "CONFLICTING" else "GitHub does not say yet whether it has a conflict"
    if reason := _checks_problem(config, bump):
        return reason

    recipes = {o.recipe_dir: o for o in bump["outputs"]}  # (one output of each)
    by_bot = bump["author"]["login"] == config.bot
    needs = installed(graph, bump["names"])
    for other in bumps:
        if other["number"] == bump["number"]:
            continue
        same_author = by_bot and other["author"]["login"] == config.bot
        if same_author and other["number"] > bump["number"] and recipes.keys() & {o.recipe_dir for o in other["outputs"]}:
            return f"#{other['number']} updates the same recipe"
        # (if both need each other the older one goes first)
        if needs & other["names"] and not (bump["number"] < other["number"] and installed(graph, other["names"]) & bump["names"]):
            return f"needs {', '.join(sorted(needs & other['names']))}, which #{other['number']} updates"
    needed = [o for o in outputs if o.name in needs]
    present = _present(config, [(o.platform, _file_name(o)) for o in needed])
    if missing := sorted({f"{o.name} {o.version}" for o, there in zip(needed, present) if not there}):
        return f"needs packages that are not on the channel yet: {', '.join(missing)}"
    return _pin_problem(config, runner, outputs, recipes, bump["headRefOid"]) if by_bot else None


def _checks_problem(config, bump: dict) -> str | None:
    """Why the checks of a pull request's newest commit do not say that it works; None if they do.

    All must have succeeded or be skipped, and there must be a successful one
    per wasm platform (its name contains the platform, as "linux
    (emscripten-wasm32)"): no checks at all are not green.
    """
    succeeded = []
    for check in bump["statusCheckRollup"]:
        # (a commit status has `context` and `state`, a job `name`, `status` and `conclusion`)
        name = check.get("name") or check.get("context")
        state = check.get("conclusion") or check.get("status") or check.get("state")
        if state == "SUCCESS":
            succeeded.append(name)
        elif state not in ("SKIPPED", "NEUTRAL"):
            if name == WAIT:
                return "waits for another pull request (see its check `wait`)"
            return f"check {name}: {state.lower()}"
    for platform in sorted({p for d in config.recipe_dirs for p in d.platforms}):
        if not any(platform in name for name in succeeded):
            return f"no successful check for {platform}"
    return None


def _pin_problem(config, runner: Runner, outputs: list[Output], recipes: dict, commit: str) -> str | None:
    """The other recipe that asks for the version we have now and does not allow the one in `commit`, if any.

    `recipes`: recipe folder -> one of its outputs, of those that `commit`
    updates. Recipes of the same update group do not count: they follow in a
    later wave.
    """
    groups = {bump_rules.group_of(o) for o in recipes.values()} - {None}
    others = [o for o in outputs if o.recipe_dir not in recipes and bump_rules.group_of(o) not in groups]
    pins = {(spec, o.name) for o in others for spec in o.specs}
    for recipe_dir, first in recipes.items():
        path = f"{recipe_dir.relative_to(config.root).as_posix()}/recipe.yaml"
        try:
            updated = bump_rules.render_text(config, first, github.file_at(runner, config.root, path, commit))
        except RuntimeError as error:
            return f"{path} does not render: {error}"
        # (a recipe may have a package in several versions: python 3.14 and 3.15)
        new = defaultdict(set)
        for o in updated:
            new[o.name].add(Version(o.version))
        old = {(o.name, o.version) for o in outputs if o.recipe_dir == recipe_dir}
        for spec, needed_by in sorted(pins):
            for name, version in old:
                if spec.split()[0] == name and name in new and (wanted := MatchSpec(spec).version):
                    wanted = VersionSpec(wanted)
                    if wanted.matches(Version(version)) and not any(wanted.matches(v) for v in new[name]):
                        return f"{needed_by} needs {spec}, the new version is {', '.join(sorted(map(str, new[name])))}"
    return None


def _fetch_built_variants(config, runner: Runner, outputs: list[Output]) -> None:
    """Copy the packages of a recipe that are already on our channel into the output folder.

    Only when the channel has some of them and not all: then the build skips
    those (`--skip-existing`) and builds the rest. The output folder is the
    first channel of a build and priority is strict, so a package that is
    there in some variants only hides the other variants on our channel from
    everything built later (seen: libxml2 with threads built, libarchive
    without threads then found no libxml2; and libflang-rt without threads,
    uploaded but not yet in the channel's index, when that was still read).
    `outputs` are those of the build: with `--flavor` or `--variant` the
    other variants are not copied, so a test cannot pick one of them.
    """
    names = [(o.platform, _file_name(o)) for o in outputs]
    present = [(platform, name) for platform, name in names if _on_channel(config, platform, name)]
    if len(present) == len(outputs):
        return
    for platform, name in present:
        folder = config.output_dir / platform
        if not (folder / name).exists():
            runner.download(f"{config.channels[0]}/{platform}/{name}", folder / name)
            if not runner.dry_run:
                for index in folder.glob("repodata*"):  # stale now; rattler-build writes it again
                    index.unlink()


def _tested_packages(config, runner: Runner, workflow: str, since: str) -> Path | None:
    """The folder with the packages the pull requests since `since` were tested with (`build --reuse`), if there are any."""
    folder = config.output_dir / "reuse"
    try:
        github.tested_packages(runner, config.root, workflow, since, folder)
    except Error as error:  # (then everything is built)
        print(f"nothing to reuse: {error}", file=sys.stderr)
    return folder if folder.is_dir() else None


def _reuse(config, runner: Runner, folder: Path, outputs: list[Output], workflow: str) -> bool:
    """Take the packages of a recipe build from `folder` instead of building them.

    Only if every package the channel does not have is there under the file
    name the recipe renders to now, and was built by a run of `workflow` in
    this repo. They are copied into the output folder.
    """
    absent = [(o.platform, _file_name(o)) for o in outputs if not _on_channel(config, o.platform, _file_name(o))]
    found = [next(iter(sorted(folder.glob(f"*/*/{platform}/{name}"))), None) for platform, name in absent]
    if not absent or None in found or not all(github.signed_by(runner, config.root, file, workflow) for file in found):
        return False
    for (platform, name), file in zip([] if runner.dry_run else absent, found):
        target = config.output_dir / platform
        target.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(file, target / name)
        for index in target.glob("repodata*"):  # stale now; rattler-build writes it again
            index.unlink()
    return True


def _upload_files(config, runner: Runner, packages: list[Path], attestation: bool) -> tuple[list[Path], list[Path]]:
    """Upload the package files the channel does not have: (uploaded, already there)."""
    # (`build` copies packages from the channel into the output folder)
    with ThreadPoolExecutor() as pool:
        there = list(pool.map(lambda p: _on_channel(config, p.parent.name, p.name), packages))
    existing = [p for p, on_channel in zip(packages, there) if on_channel]
    packages = [p for p, on_channel in zip(packages, there) if not on_channel]
    for package in packages:
        _upload_file(config, runner, package, attestation)
    return packages, existing


def _upload_file(config, runner: Runner, package: Path, attestation: bool = False) -> None:
    cmd = [config.rattler_build, "upload", "prefix", "--skip-existing", "--channel", config.upload_channel]
    cmd += (["--generate-attestation"] if attestation else []) + [str(package)]
    # 3 tries: the services (prefix.dev, Sigstore's log for the attestation)
    # fail now and then for a moment (seen: Rekor HTTP error)
    for attempt in range(3):
        try:
            runner.run(cmd)
            break
        except Error:
            if attempt == 2:
                raise
            print(f"upload of {package.name} failed, trying again in 30 s", file=sys.stderr)
            time.sleep(30)


def _compilers(flavor: str | None) -> dict[str, str]:
    return {"c_compiler": flavor, "cxx_compiler": flavor} if flavor else {}


def _one_value(config, wanted: list[str]) -> dict[str, str]:
    """The full value of each `key=value`, which may be its beginning: python=3.14 -> 3.14.* *_cp314."""
    if not wanted:
        return {}
    config, outputs, _ = _load(config, None)
    text = pins.text(config)
    result = {}
    for item in wanted:
        key, _, value = item.partition("=")
        if key in _compilers(FLAVORS[0]):
            raise Error(f"error: --variant {item}: use --flavor, it sets both compilers")
        # (a value that is not in the file is the exact pin of one package build)
        values = sorted({o.variant[key] for o in outputs if o.build_for and o.variant.get(key, "\0") in text})
        found = [v for v in values if v == value] or [v for v in values if value and v.startswith((f"{value}.", f"{value} "))]
        if len(found) != 1:
            raise Error(f"error: --variant {item}: not one value of `{key}` in {config.variant_config.name}; the wasm recipes use: {', '.join(values) or 'none'}")
        result[key] = found[0]
    # The keys tied to one of these (zip_keys) take the value at the same place: python_dev with python.
    pinned = pins.read(config)
    for group in pins.zipped(config):
        for key in [k for k in group if k in result and result[k] in pinned.get(k, [])]:
            at = pinned[key].index(result[key])
            for other in group:
                if len(pinned.get(other, [])) == len(pinned[key]):
                    result.setdefault(other, pinned[other][at])
    return result


def _files_of_other_jobs(config, renders: dict[str, list[Output]], platform: str | None, flavor: str) -> set[tuple[str, str]]:
    """The package files (platform folder, file name) a `build --flavor` leaves to another job.

    Every native package (`--platform native` builds those), and what an
    earlier job makes too, in the order of the platforms in the config and of
    `FLAVORS`: a package that uses no compiler has the same file name in both
    flavors, a noarch one also on both platforms. `renders`: all outputs, per flavor.
    """
    platforms = [p for recipe_dir in config.recipe_dirs for p in recipe_dir.platforms or []]

    def turn(build_for, of):
        return platforms.index(build_for) if platform else 0, FLAVORS.index(of)

    return {
        (o.platform, _file_name(o))
        for of, outputs in renders.items()
        for o in outputs
        if not o.build_for or turn(o.build_for, of) < turn(platform, flavor)
    }


def build(
    *names: str,
    since: str | None = None,
    with_dependents: bool = False,
    platform: str | None = None,
    flavor: str | None = None,
    variant: list[str] = (),
    missing: bool = False,
    keep_going: bool = False,
    extra: list[str] = (),
    upload: list[str] = (),
    attestation: bool = False,
    reuse: str | None = None,
    config=CONFIG,
    dry_run: bool = False,
) -> dict:
    """Build packages in dependency order.

    `reuse` (with `since`): the file name of the workflow that tests pull
    requests. A recipe build is not run (status `reused`) if that workflow
    built its packages for a pull request merged since `since`: under the same
    file names, in this repo and not for a fork. Everything else, the check
    and the upload included, is as for a package built here.

    `upload`: platform folders (or `all`); the packages of each recipe build
    for them are checked (as `verify` does) and uploaded as soon as that build
    is done, with `attestation` as for `upload`. A package with a problem is
    not uploaded and its build counts as failed.

    `names`: package names, or folders with recipes. `since`: also every package whose recipe changed between this git ref and
    HEAD, and without `upload` (or `missing`) after them the recipes of the
    packages these list in `extra: test-with`, as a test of the change: such a
    build names the recipes that list it in `test_with`, and its packages are
    written to `test-with` in the output folder. The lists of those recipes
    are not followed. `with_dependents`: also everything that needs the selected packages.
    `extra`: more arguments for rattler-build.
    `flavor`: build the wasm packages with this compiler only (`emscripten`,
    or `emscripten-mt` for threads). The builds for every platform and flavor
    plus one for `native` can run at the same time and upload each package
    once: a package that belongs to another of them (see
    `_files_of_other_jobs`) is built only if a selected package needs it or
    comes from the same recipe, and never uploaded.
    `variant`: `key=value`, use only this value of a key in the variant file
    for the wasm packages (`python=3.14`; the beginning of a value is enough).
    `missing`: only the recipe builds with a package that is not on our
    channel (what `status` reports as missing), of the selected packages or,
    without names and `since`, of all; each such build lists them in
    `missing`. rattler-build builds every variant of a recipe, so pass
    `--skip-existing=all` in `extra` to skip the variants that are there.
    The result has one entry per recipe build in `builds`: its `status`
    (built, reused, failed, skipped, not run), the `seconds` it took, its `log` file,
    the `packages` it wrote and, if it failed, the last lines of the log
    (`log_tail`). `failed` and `skipped` name those builds again. The first
    failure stops the rest; with `keep_going` the recipes that do not need the
    failed package are still built.
    """
    config_path = config
    if (flavor or variant) and platform == "native":
        raise Error("error: --flavor and --variant are for wasm packages, not for --platform native")
    if flavor and flavor not in FLAVORS:
        raise Error(f"error: --flavor is {' or '.join(FLAVORS)}")
    chosen = _one_value(config, variant)
    only = chosen | _compilers(flavor)
    config, outputs, graph = _load(config, platform, only)
    # A recipe with noarch packages only is built for one wasm platform and
    # skips the others. A build for another platform takes such recipes too
    # (`borrowed`), builds them as that one platform does if a selected
    # package needs them, and does not upload them: the other build does.
    # With `flavor` the same goes for every recipe of which another job
    # uploads all packages (`others`).
    borrowed, others = set(), set()
    if platform not in (None, "native"):
        here = {o.recipe_dir for o in outputs}
        more = [o for o in _load(config_path, None, only)[1] if o.platform == "noarch" and o.recipe_dir not in here]
        borrowed = {(o.recipe_dir, o.build_for) for o in more}
        outputs, graph = outputs + more, build_graph(outputs + more)
    if flavor:
        renders = {f: _load(config_path, None, chosen | _compilers(f))[1] for f in FLAVORS}
        others = _files_of_other_jobs(config, renders, platform, flavor)
        ours = {(o.recipe_dir, o.build_for) for o in outputs if (o.platform, _file_name(o)) not in others}
        borrowed |= {(o.recipe_dir, o.build_for) for o in outputs} - ours
    runner = Runner(dry_run)
    selected = set(_package_names(config, outputs, names))
    changed = set(_changed_names(config, runner, outputs, since)) if since else set()
    selected |= changed
    if with_dependents:
        selected |= graph_dependents(graph, list(selected))
    # `extra: test-with` of the changed recipes: package -> the recipes that
    # list it. (a name this job has no recipe for, e.g. a wasm one with
    # `--platform native`, is for another job)
    listed = {}
    if not upload and not missing:
        for output in [o for o in outputs if o.name in changed]:
            for name in output.extra.get("test-with") or []:
                if name in graph and name not in selected:
                    listed.setdefault(name, set()).add(os.path.relpath(output.recipe_dir, config.root))
    absent = None
    if missing:
        candidates = [o for o in outputs if o.name in selected or not (names or since)]
        files = [(o.platform, _file_name(o)) for o in candidates]
        absent = {f for f, there in zip(files, _present(config, files)) if not there}
        selected = {o.name for o in candidates if (o.platform, _file_name(o)) in absent}
    if borrowed:
        # (a name can have a borrowed native recipe and a wasm one of ours)
        lent = {o.name for o in outputs} - {o.name for o in outputs if (o.recipe_dir, o.build_for) not in borrowed}
        listed = {name: by for name, by in listed.items() if name not in lent}
        selected -= lent - set().union(*(nx.ancestors(graph, name) for name in (selected | set(listed)) - lent))
    ordered = build_order(graph, selected)

    # A recipe builds all its packages at once, once per platform: recipes are
    # ordered so that each comes after everything any of its packages needs.
    # Several recipes may produce one name (r-base 4.5 and 4.6): they are
    # ordered together.
    dirs = {}
    for output in outputs:
        dirs.setdefault(output.name, set()).add(output.recipe_dir)
    recipes_of = {name: tuple(sorted(found)) for name, found in dirs.items()}

    def recipe_builds(wanted):
        keys = [
            (output.recipe_dir, output.build_for)
            for recipe_dirs in build_order(graph, wanted, group=recipes_of)
            for output in outputs
            if output.recipe_dir in recipe_dirs and output.name in wanted
        ]
        return list(dict.fromkeys(keys))

    recipes = recipe_builds(selected)
    # The builds for `test-with` come last. Their packages go to a folder of
    # their own, where `verify`, `sizes` and `upload` do not see them.
    tests = [key for key in recipe_builds(set(listed)) if key not in recipes]
    # After a failure (keep_going) nothing that needs a failed package is
    # built, for tests included. A failed wasm build only stops builds for
    # the same platform; a failed native one (None) stops all.
    builds, broken, stopped = [], {}, False
    tested = _tested_packages(config, runner, reuse, since) if reuse and since and recipes else None
    for recipe_dir, build_for in recipes + tests:
        is_test = (recipe_dir, build_for) in tests
        recipe_names = {o.name for o in outputs if o.recipe_dir == recipe_dir}
        mine = [o for o in outputs if (o.recipe_dir, o.build_for) == (recipe_dir, build_for)]
        folder = os.path.relpath(recipe_dir, config.root)
        entry = {"recipe": folder, "platform": build_for or "native", "where": f"{folder} ({build_for or 'native'})"}
        # (which job it was, for `report`)
        if not build_for:
            entry["machine"] = os.uname().sysname
        elif flavor:
            entry["flavor"] = flavor
        if is_test:
            entry["test_with"] = sorted(set().union(*(listed.get(name, ()) for name in recipe_names)))
            entry["where"] += f", test-with of {', '.join(entry['test_with'])}"
        if absent is not None:
            entry["missing"] = sorted(f"{o.platform}/{_file_name(o)}" for o in mine if (o.platform, _file_name(o)) in absent)
            if not entry["missing"]:  # this platform has all of it
                continue
        builds.append(entry)
        if stopped:
            entry["status"] = "not run"  # an earlier build failed
            continue
        lent = (recipe_dir, build_for) in borrowed
        # what a failure of this build stops (a borrowed noarch one: this platform)
        stops = build_for and (platform if lent and platform else build_for)
        if recipe_names & (broken.get(None, set()) | broken.get(stops, set())):
            entry["status"] = "skipped"  # needs a failed package
            continue
        if is_test:
            # (without an index, because nothing was built, the output folder is no channel)
            is_channel = dry_run or (config.output_dir / "noarch" / "repodata.json").exists()
            channels = [str(config.output_dir)] * is_channel + config.channels
            build_config = replace(config, output_dir=config.output_dir / "test-with", channels=channels)
        else:
            build_config = config
            _fetch_built_variants(config, runner, mine)
        log = config.output_dir / "logs" / f"{folder.replace(os.sep, '_')}-{build_for or 'native'}.log"
        start = time.time()
        try:
            if tested and not is_test and _reuse(config, runner, tested, mine, reuse):
                entry["status"] = "reused"
            else:
                runner.run(render_command(build_config, recipe_dir, build_for, only) + list(extra), log=log)
                entry["status"] = "would build" if dry_run else "built"
        except Error as error:
            print(error, file=sys.stderr)
            entry["status"] = "failed"
            # the last lines before rattler-build's own closing words (how to
            # run the script by hand, twice): those say what went wrong
            lines = log.read_text().splitlines()
            end = next((i for i, line in enumerate(lines) if "Script failed with status" in line), len(lines))
            entry["log_tail"] = lines[max(0, end - 50) : end]
            stopped = not keep_going
            needs = set().union(recipe_names, *(nx.descendants(graph, name) for name in recipe_names))
            broken.setdefault(stops, set()).update(needs)
        files = [build_config.output_dir / o.platform / _file_name(o) for o in mine]
        if not dry_run:
            entry["seconds"] = round(time.time() - start)
            entry["log"] = str(log)
            # what this build wrote; the rest was there already (--skip-existing) or failed
            files = [f for f in files if f.exists() and f.stat().st_mtime >= start]
            entry["packages"] = sorted(f"{f.parent.name}/{f.name}" for f in files)
        if upload and entry["status"] != "failed" and not lent:
            # right away, so that a later failure or a long build does not hold it back
            files = [f for f in files if ("all" in upload or f.parent.name in upload) and (f.parent.name, f.name) not in others]
            problems = [] if dry_run else verify_rules({f"{f.parent.name}/{f.name}": read_package(f) for f in files}, config.static, config.header_only)
            if problems:
                print("\n".join(f"error: {p['package']}: [{p['rule']}] {p['message']}" for p in problems), file=sys.stderr)
                entry["status"], entry["problems"] = "failed", problems
                stopped = not keep_going
                broken.setdefault(stops, set()).update(recipe_names, *(nx.descendants(graph, name) for name in recipe_names))
            else:
                uploaded, _ = _upload_files(config, runner, files, attestation)
                entry["uploaded"] = [f"{f.parent.name}/{f.name}" for f in uploaded]
    return {
        "packages": ordered,
        # CI uses this to decide which machines are needed at all.
        "platforms": sorted({o.platform for o in outputs if o.name in ordered and (absent is None or (o.platform, _file_name(o)) in absent)}),
        "builds": builds,
        "commands": runner.recorded,
        "failed": [b["where"] for b in builds if b["status"] == "failed"],
        "skipped": [b["where"] for b in builds if b["status"] in ("skipped", "not run")],
    }


def lint(platform: str | None = None, *, config=CONFIG) -> list[dict]:
    """The recipes that break a repo rule; empty if all is well."""
    config, outputs, _ = _load(config, platform)
    problems = lint_rules(config, outputs, all_platforms=platform is None)
    return [p | {"recipe_dir": os.path.relpath(p["recipe_dir"], config.root)} for p in problems]


def verify(*, config=CONFIG) -> dict:
    """Check the built packages in the output folder: `packages` checked and `problems` found.

    Do build string and dependencies say what a package was built against
    (emscripten ABI and flavor, Python version)? Is a package with static
    libraries named `-static`, and are it and the header-only packages in
    the lists `static` and `header_only` of emforge.toml?
    """
    config = config_module.load(Path(config))
    files = [p for p in sorted(config.output_dir.glob("*/*.conda")) if p.parent.name != "broken"]
    problems = verify_rules({f"{p.parent.name}/{p.name}": read_package(p) for p in files}, config.static, config.header_only)
    return {"packages": len(files), "problems": problems}


def _port_config(config, ref: str | None):
    config = config_module.load(Path(config))
    if ref and config.port:
        config.port.ref = ref
    return config


def port_add(source: str, to: str | None = None, *, ref: str | None = None, config=CONFIG, dry_run: bool = False) -> dict:
    """Copy a recipe folder from the old repo and record where it came from.

    `source`: recipe folder in the old repo. `to`: folder in this repo
    (default: the same path). `ref`: git ref of the old repo to copy from
    (default: the one in emforge.toml). The ad-hoc fixes of `port.FIXES` are
    applied to the copied recipe.yaml; `fixed` has a reason per fix applied.
    """
    return port.add(_port_config(config, ref), source, to, dry_run)


def port_status(*, easy: bool = False, config=CONFIG) -> dict:
    """Ported recipes that changed in the old repo, and old recipes not ported yet.

    `easy`: also rank the old recipes that `build` would build (below a recipe
    folder of emforge.toml), easiest first, in `easy`: one entry per recipe
    with its `packages`, `ready` (everything of ours it needs is ported; else
    `needs` names what only old recipes produce, `unavailable` what no recipe
    produces and the channels do not have), `own_tests`, `score` (lower is
    easier) and the `reasons` for it. See `_rank` and `_ease` for the rules.
    """
    if not easy:
        return port.status(config_module.load(Path(config)))
    config, outputs, _ = _load(config, None)
    return port.status(config) | {"easy": _rank(config, outputs, *_old_recipes(config, outputs))}


def _old_recipes(config, outputs: list[Output]):
    """Render the old recipes not ported yet that `build` would build.

    They are rendered where they are not yet: in a copy of the old repo; each
    output's `recipe_dir` is where the recipe would go here. Returns the
    outputs per recipe (old repo folder), the recipes that do not render
    (with the error), their recipe folder files (`port.files_info`) and the
    graph of all outputs, ported and old.
    """
    jobs = []
    for source in port.status(config)["unported"]:
        target = config.root / source
        for recipe_dir in config.recipe_dirs:
            if target.is_relative_to(recipe_dir.path) and not target.exists():
                jobs += [(source, p) for p in recipe_dir.platforms or [None]]
    by_source, errors, files = {}, {}, {}
    if not jobs:
        return by_source, errors, files, build_graph(outputs)
    with tempfile.TemporaryDirectory() as tmp:
        port.export(config, sorted({s for s, _ in jobs}), Path(tmp))
        files = {s: port.files_info(Path(tmp) / s) for s, _ in jobs}

        def job(args):
            try:
                return args[0], render_recipe(config, Path(tmp) / args[0], args[1]), None
            except RuntimeError as error:
                return args[0], [], str(error)

        with ThreadPoolExecutor() as pool:
            for source, found, error in pool.map(job, jobs):
                for output in found:
                    output.recipe_dir = config.root / source
                by_source.setdefault(source, []).extend(found)
                if error:
                    errors[source] = error
    new = [o for found in by_source.values() for o in found]
    return by_source, errors, files, build_graph(outputs + new)


def _ease(found: list[Output], files: dict) -> list[tuple[int, str]]:
    """How hard an old recipe is to port: (points, reason) per rule; fewer points is easier."""
    names = {o.name for o in found}
    build = {n for o in found for n in o.requirements["build"]}
    host = {n for o in found for n in o.requirements["host"]}
    keys = {k for o in found for k in o.variant}
    fortran = "fortran_compiler" in keys or any("flang" in n for n in build)
    rust = "rust_compiler" in keys or any("rust" in n or n.startswith("cargo") or n == "maturin" for n in build)
    compiled = fortran or rust or bool(keys & {"c_compiler", "cxx_compiler"})
    rules = [
        (0, "has tests") if all(o.tests for o in found) else (0, "no tests"),
        (0, "R package") if "r-base" in host else (0, "Python package") if "python" in host | build else None,
        (0, "noarch") if all(o.platform == "noarch" for o in found) else (3, "compiled") if compiled else (0, "no compiled code"),
        (10, "Fortran") if fortran else None,
        (10, "Rust") if rust else None,
        (2 * files["patches"], f"{files['patches']} patch(es)") if files["patches"] else (0, "no patches"),
        (files["script_lines"] // 20, f"build scripts {files['script_lines']} lines") if files["script_lines"] else None,
        (len(names) - 1, f"{len(names)} outputs") if len(names) > 1 else None,
    ]
    return [rule for rule in rules if rule]


def _unavailable(config, wanted: dict[str, set]) -> dict[str, set]:
    """Per target platform, the package names of `wanted` that do not install from the channels.

    Each name is solved alone (with its dependencies) for the platform and
    noarch, in the channel order of the build, by py-rattler. A package that
    is only on a later channel, or needs one that is not there (a conda-forge
    R package that needs a compiled one), does not solve.
    """
    import asyncio

    from rattler import Gateway, solve

    gateway = Gateway()

    async def works(platform, name):
        try:
            await solve(config.channels, [name], gateway=gateway, platforms=[platform, "noarch"])
            return True
        except Exception:
            return False

    async def run():
        jobs = [(p, n) for p, names in wanted.items() for n in sorted(names)]
        results = await asyncio.gather(*(works(p, n) for p, n in jobs))
        return {(p, n) for (p, n), ok in zip(jobs, results) if not ok}

    failed = asyncio.run(run()) if wanted else set()
    return {p: {n for q, n in failed if q == p} for p in wanted}


def _rank(config, outputs: list[Output], by_source: dict, errors: dict, files: dict, graph) -> list[dict]:
    """The old recipes: ready ones first, then those with own tests, then easiest first (see `_ease`).

    A recipe is not ready if it needs a package that only an old recipe
    produces (`needs`), or one no recipe of ours produces that does not
    install from the channels for its target platform (`unavailable`).
    """
    old_only = {o.name for found in by_source.values() for o in found} - {o.name for o in outputs}
    ours = {o.name for o in outputs} | old_only
    needs = {}
    for source, found in by_source.items():
        mine = {o.name for o in found}
        needs[source] = set().union(*(graph.predecessors(name) for name in mine)) & old_only - mine
    # what a target platform's package installs from elsewhere (host, run)
    external = {}
    for source, found in by_source.items():
        if needs[source] or source in errors:
            continue
        for o in found:
            if o.build_for:
                names = {n for n in o.requirements["host"] + o.requirements["run"] if not n.startswith("__")} - ours
                external.setdefault(source, set()).update((o.build_for, n) for n in names)
    wanted = {}
    for pairs in external.values():
        for platform, name in pairs:
            wanted.setdefault(platform, set()).add(name)
    missing = _unavailable(config, wanted)
    ranked = []
    for source, found in by_source.items():
        mine = {o.name for o in found}
        unavailable = sorted({n for p, n in external.get(source, ()) if n in missing[p]})
        rules = [(1000, "does not render")] if source in errors else _ease(found, files[source])
        ranked.append({
            "recipe": source,
            "packages": sorted(mine),
            "ready": not needs[source] and not unavailable and source not in errors,
            "needs": sorted(needs[source]),
            "unavailable": unavailable,
            "own_tests": all(o.tests for o in found) and source not in errors,
            "score": sum(points for points, _ in rules),
            "reasons": [reason for _, reason in rules],
        })
    return sorted(ranked, key=lambda r: (not r["ready"], not r["own_tests"], r["score"], r["recipe"]))


def port_update(*recipes: str, all: bool = False, ref: str | None = None, config=CONFIG, dry_run: bool = False) -> list[dict]:
    """Merge what changed in the old repo into ported recipes; changes made here are kept.

    One result per recipe; files that cannot be merged cleanly get conflict
    markers and are listed in `conflicts`. `all`: every ported recipe that
    changed in the old repo.
    """
    config = _port_config(config, ref)
    return [port.update(config, dest, dry_run) for dest in (port.status(config)["changed"] if all else recipes)]


def delete(*packages: str, config=CONFIG, dry_run: bool = False) -> dict:
    """Delete package files from the channel. This cannot be undone.

    `packages`: files as <platform folder>/<file name>, e.g. noarch/foo-1.0-h123_0.conda.
    """
    config = config_module.load(Path(config))
    runner = Runner(dry_run)
    for package in packages:
        if package.count("/") != 1 or not package.endswith((".conda", ".tar.bz2")):
            raise Error(f"error: {package} is not <platform folder>/<file name>, e.g. noarch/foo-1.0-h123_0.conda")
    for package in packages:
        _delete(config, runner, package)
    return {"channel": config.upload_channel, "packages": list(packages)}


def _delete(config, runner: Runner, package: str) -> None:
    runner.run([sys.executable, "-m", "emforge.prefix", config.upload_channel, package])


def _channel_index(config, subdir: str) -> dict:
    """The index (repodata.json) of one platform folder of our channel; {} if there is none."""
    url = f"{config.channels[0]}/{subdir}/repodata.json"
    try:
        with open_url(url) as response:
            return json.load(response)
    except ValueError:  # the channel is only a name
        return {}
    except OSError as error:
        if getattr(error, "code", None) == 404 or isinstance(getattr(error, "reason", None), FileNotFoundError):
            return {}
        # (not "no packages": prune-channel would miss the pins of this folder)
        raise Error(f"error: cannot read {url}: {error}; run the command again") from None


def _local_packages(config, subdirs) -> list[Path]:
    # (only .conda: output/src_cache holds downloaded sources named *.tar.bz2.
    # output/broken: where rattler-build moves a package whose test failed)
    packages = sorted(config.output_dir.glob("*/*.conda"))
    return [p for p in packages if p.parent.name != "broken" and (not subdirs or p.parent.name in subdirs)]


def _split(file_name: str) -> tuple[str, str, str, int]:
    """name, version, variant hash and build number of a package file name."""
    name, version, build = file_name.removesuffix(".conda").rsplit("-", 2)
    variant, _, number = build.rpartition("_")
    return name, version, variant, int(number) if number.isdigit() else 0


def _superseded(local: str, channel_files: list[str]) -> bool:
    """Has the channel this package file, a newer build of it, or a newer version?"""
    name, version, variant, number = _split(local)
    for other in channel_files:
        other_name, other_version, other_variant, other_number = _split(other)
        if other_name != name:
            continue
        if Version(other_version) > Version(version):
            return True
        if other_version == version and other_variant == variant and other_number >= number:
            return True
    return False


def prune(*subdirs: str, config=CONFIG, dry_run: bool = False) -> dict:
    """Delete local packages the channel makes unneeded.

    A package file in the output folder is deleted when our channel has the
    same file, a newer build of the same variant, or a newer version of the
    package. What is only local stays. `subdirs`: only these platform folders
    (default: all). The result lists the `removed` files and how many were
    `kept`.
    """
    config = config_module.load(Path(config))
    runner = Runner(dry_run)
    packages = _local_packages(config, subdirs)
    removed = []
    for subdir in sorted({p.parent.name for p in packages}):
        # (the index lags behind uploads: that only keeps a file longer)
        channel_files = list(_channel_index(config, subdir).get("packages.conda", {}))
        local = [p for p in packages if p.parent.name == subdir]
        with ThreadPoolExecutor() as pool:
            gone = list(pool.map(
                lambda p: _superseded(p.name, channel_files) or _on_channel(config, subdir, p.name), local))
        doomed = [p for p, g in zip(local, gone) if g]
        for package in doomed:
            runner.remove(package)
        if doomed:  # the folder's index names deleted files now
            for index_file in sorted(config.output_dir.joinpath(subdir).glob("repodata*")):
                runner.remove(index_file)
        removed += doomed
    return {"removed": [str(p) for p in removed], "kept": len(packages) - len(removed)}


NATIVE_SUBDIRS = ["linux-64", "linux-aarch64", "osx-64", "osx-arm64", "win-64"]


def _all_subdirs(config) -> list[str]:
    """Every platform folder our channel may have."""
    return sorted({p for d in config.recipe_dirs for p in d.platforms} | {"noarch", *NATIVE_SUBDIRS})


def _index_files(index: dict) -> dict[str, dict]:
    """File name -> record, for every package in an index."""
    return {**index.get("packages", {}), **index.get("packages.conda", {})}


def _with_channel(config, channel: str):
    """The config with `channel` as our channel: a name at prefix.dev (owner/channel) or a url."""
    channel = channel.rstrip("/")
    url = channel if "://" in channel else f"https://prefix.dev/{channel}"
    return replace(config, channels=[url, *config.channels[1:]], upload_channel=channel.removeprefix("https://prefix.dev/"))


def copy_packages(
    *what: str,
    to: str,
    source: str | None = None,
    recipes: list[str] = [],
    platforms: list[str] = [],
    config=CONFIG,
    dry_run: bool = False,
) -> dict:
    """Copy package files from one prefix.dev channel to another; nothing is built or deleted.

    `what`: package names (all their builds) or files as <platform folder>/<file name>.
    `recipes`: also the packages of every recipe in these folders. `source`,
    `to`: channels (owner/channel, or a url); default source: the upload
    channel. `platforms`: look for package names only in these platform
    folders. The result lists the files `copied`, those left out because `to`
    has them (`existing`), those that `failed` (with the `error`; the rest is
    still copied) and what of the request is not in the source (`missing`).
    """
    # Package name -> the platform folders it is taken from, for `recipes`: a
    # native and a wasm recipe may produce the same name (r-httpuv). A native
    # package is taken for every native platform, not only for this machine.
    built: dict[str, set] = {}
    if recipes:
        config, outputs, _ = _load(config, None)
        for recipe in recipes:
            folder = next((f.resolve() for f in (Path(recipe), config.root / recipe) if f.is_dir()), None)
            here = [o for o in outputs if folder and o.recipe_dir.resolve().is_relative_to(folder)]
            if not here:
                raise Error(f"error: no recipe in {recipe}; run `emforge list` to see all packages and their folders")
            for o in here:
                built.setdefault(o.name, {"noarch"}).update(NATIVE_SUBDIRS if o.platform in NATIVE_SUBDIRS else [o.platform])
        built = {name: subdirs for name, subdirs in built.items() if name not in what}
        what += tuple(built)
    else:
        config = config_module.load(Path(config))
    if not what:
        raise Error("error: nothing to copy; name packages or files, or pass --recipes <folder>")
    origin = _with_channel(config, source) if source else config
    target = _with_channel(config, to)
    runner = Runner(dry_run)

    # (a file is looked up in its own folder, whatever `platforms` says)
    platforms = platforms or _all_subdirs(config)
    subdirs = {w.split("/")[0] for w in what if "/" in w} | (set(platforms) if any("/" not in w for w in what) else set())
    records = {f"{subdir}/{name}": record for subdir in sorted(subdirs)
               for name, record in _index_files(_channel_index(origin, subdir)).items()}
    if not records:
        raise Error(f"error: no packages in {', '.join(sorted(subdirs))} of {origin.channels[0]}; check --from and --platform")
    by_name: dict[str, list[str]] = {}
    for file, record in records.items():
        if file.split("/")[0] in built.get(record["name"], platforms) and file.split("/")[0] in platforms:
            by_name.setdefault(record["name"], []).append(file)
    found = {w: [w] if w in records else by_name.get(w, []) for w in dict.fromkeys(what)}
    files = sorted({file for matches in found.values() for file in matches})

    if not _channel_index(target, "noarch"):
        print(f"note: {target.channels[0]} has no index: it is new and empty, or does not exist "
              "(emforge does not create channels)", file=sys.stderr)
    existing = [file for file, there in zip(files, _present(target, [tuple(f.split("/")) for f in files])) if there]
    copied, failed = [], []
    for file in sorted(set(files) - set(existing)):
        with tempfile.TemporaryDirectory() as folder:
            package = Path(folder) / file
            try:
                runner.download(f"{origin.channels[0]}/{file}", package)
                if not dry_run:
                    with open(package, "rb") as content:
                        sha256 = hashlib.file_digest(content, "sha256").hexdigest()
                    if sha256 != records[file].get("sha256"):
                        raise Error(f"error: the downloaded file has sha256 {sha256}, the index says {records[file].get('sha256')}")
                _upload_file(target, runner, package)
                copied.append(file)
            except (Error, OSError, HTTPException) as error:
                failed.append({"package": file, "error": f"{error}; run the same `emforge copy` again, it skips what is copied"})
    return {
        "from": origin.upload_channel,
        "to": target.upload_channel,
        "copied": copied,
        "existing": existing,
        "failed": failed,
        "missing": [w for w, matches in found.items() if not matches],
    }


def _tag(record: dict) -> tuple[str, str]:
    """The build string without its hash and build number, and the hash ("" if it has none)."""
    build = record["build"].split("_")  # the build number is one token of it, mostly the last
    if str(record["build_number"]) in build:
        build.pop(len(build) - 1 - build[::-1].index(str(record["build_number"])))
    build = "_".join(build)
    variant = re.search(r"h_?[0-9a-f]{7}(?![0-9a-f])", build)
    tag = re.sub(r"_+", "_", build.replace(variant[0], "") if variant else build).strip("_")
    return tag, variant[0] if variant else ""


def _flavor(record: dict) -> str | None:
    """The ABI flavor (nothreads, pthreads) a package is pinned to; its build string only has it in the hash."""
    return next((pin[2] for d in record.get("depends", []) if (pin := ABI_PIN.fullmatch(d))), None)


def _replaced(package: dict, records: list[dict]) -> dict | None:
    """The record of the build that `package` replaces: same name, tag and ABI flavor, the newest of them.

    One that is not newer than `package` goes first (the channel may have
    python 3.15 when 3.14 is rebuilt), and of equal ones the same hash.
    """
    version, (tag, variant) = Version(package["version"]), _tag(package)
    same = [r for r in records if r["name"] == package["name"] and _tag(r)[0] == tag and _flavor(r) == _flavor(package)]
    return max(
        same,
        key=lambda r: (Version(r["version"]) <= version, Version(r["version"]), r["build_number"], _tag(r)[1] == variant),
        default=None,
    )


def _merge_sizes(results: list[dict]) -> dict:
    """Several results of `sizes` as one; a package that is in several is taken once."""
    packages, existing, notes = ([entry for result in results for entry in result[key]] for key in ("packages", "existing", "notes"))
    by_file = {(p["platform"], p["name"], p["build"], p["version"]): p for p in reversed(packages)}
    return {"packages": [by_file[key] for key in sorted(by_file)], "existing": sorted(set(existing)), "notes": list(dict.fromkeys(notes))}


def sizes(*subdirs: str, max_download: int = 300, from_json: list[Path] = [], config=CONFIG, dry_run: bool = False) -> dict:
    """The sizes of the built packages, and of the builds on our channel they replace.

    `packages` has one entry per package file in the output folder (`subdirs`:
    only in these platform folders), without the packages of native recipes
    (compilers, testers; also the noarch ones): `size` is that of the .conda file,
    `extracted` the sum of the files it installs (without the package's
    metadata), `largest` its 10 largest files as (path, size) and `endings`
    the summed size per file ending, `compiled` the number of compiled files,
    `depends` its dependencies. `old` is the newest build of the same variant on the channel
    (same name, build string tag as in `prune_channel` and ABI flavor), also
    one with the same file name but another content; None if there is none
    (`new`) or the channel's index cannot be read (see `notes`). To
    measure its `extracted` size it is downloaded, unless it is larger than
    `max_download` MB (then None). Files that are the channel's own (`build`
    copies some into the output folder) are only listed in `existing`.

    `from_json`: read nothing else, merge these results of this function
    (files); a package that is in several is taken once.
    """
    if from_json:
        return _merge_sizes([json.loads(Path(file).read_text()) for file in from_json])
    result = {"packages": [], "existing": [], "notes": []}
    config = config_module.load(Path(config))
    runner = Runner(dry_run)
    indexes = {}
    native = {output.name for output in render_all(config, "native")[0]}
    for file in _local_packages(config, subdirs):
        subdir = file.parent.name
        if _split(file.name)[0] in native:
            continue
        if subdir not in indexes:
            try:
                indexes[subdir] = _index_files(_channel_index(config, subdir))
            except (Error, HTTPException) as error:
                indexes[subdir] = None
                result["notes"].append(f"{subdir}: not compared with the channel, its index cannot be read ({error})")
        index = indexes[subdir]
        if index and file.name in index:
            with open(file, "rb") as content:
                if hashlib.file_digest(content, "sha256").hexdigest() == index[file.name].get("sha256"):
                    result["existing"].append(f"{subdir}/{file.name}")
                    continue
        package = read_package(file)
        old = _replaced(package, list(index.values())) if index else None
        entry = {"platform": subdir, **{key: package[key] for key in ("name", "version", "build")}, "flavor": _flavor(package)}
        entry |= {"depends": package.get("depends", []), "size": file.stat().st_size, **package_contents(file)}
        entry |= {"new": index is not None and not old, "old": None}
        if old:
            entry["old"] = {key: old[key] for key in ("version", "build", "size")}
            entry["old"] |= {"depends": old.get("depends", []), "extracted": None, "compiled": None}
            if old["size"] <= max_download * 1e6:
                name = f"{old['name']}-{old['version']}-{old['build']}.conda"
                with tempfile.TemporaryDirectory() as folder:
                    try:
                        runner.download(f"{config.channels[0]}/{subdir}/{name}", Path(folder) / name)
                        if not dry_run:
                            found = package_contents(Path(folder) / name)
                            entry["old"] |= {key: found[key] for key in ("extracted", "compiled")}
                    except (OSError, HTTPException, BadZipFile) as error:
                        result["notes"].append(f"{subdir}/{name}: not measured, cannot be downloaded ({error})")
        result["packages"].append(entry)
    result["packages"].sort(key=lambda p: (p["platform"], p["name"], p["build"]))
    return result


def report(*files: str) -> dict:
    """One report on the builds of several jobs.

    `files`: results of `build` and `sizes` (and of this function) as JSON.
    The result has the `builds` of all, `packages`, `existing` and `notes` as
    `sizes` merges them, and `warnings`: what to look at in the packages, each
    with its `rule` (not-compiled, compiled-lost, depends, size), a `message`
    and the package files (`builds`) it is about. Reads nothing but the files.
    """
    contents = [json.loads(Path(file).read_text()) for file in files]
    # (`packages` of a build result is a list of names, that of `sizes` is the one meant)
    result = _merge_sizes([content for content in contents if "existing" in content])
    result["builds"] = [entry for content in contents for entry in content.get("builds", [])]
    return result | {"warnings": package_warnings(result["packages"])}


def prune_channel(*subdirs: str, names: list[str] | None = None, config=CONFIG, dry_run: bool = False) -> dict:
    """Delete the builds on our channel that a newer build of them replaces. This cannot be undone.

    Packages are grouped per platform folder, name, version and tag (the build
    string without its hash and build number: `py314h233c046_13` -> `py314`).
    In a group the highest build number N stays, in every variant (hash). A
    lower build number goes only if N exists in at least as many variants;
    otherwise it stays (`partial`: the new build is not done for all
    variants). An older build stays too if a package that stays requires it:
    one of its `depends` matches the older build but no build N of its group
    (an exact pin). `subdirs`, `names`: only delete in these platform folders
    and of these packages (default: all). The result lists what is `deleted`,
    what stays as `partial`, and what stays because it is `required` (and by
    which package).
    """
    config = config_module.load(Path(config))
    runner = Runner(dry_run)
    records = []  # every folder: a pin may cross folders
    for subdir in _all_subdirs(config):
        for file_name, r in _index_files(_channel_index(config, subdir)).items():
            tag, variant = _tag(r)
            record = PackageRecord(r["name"], r["version"], BuildString(r["build"]), r["build_number"], subdir)
            records.append((f"{subdir}/{file_name}", record, r.get("depends", []),
                            (subdir, r["name"], r["version"], tag), variant))

    variants: dict[tuple, dict[int, set]] = {}  # group -> build number -> hashes
    for _, record, _, group, variant in records:
        variants.setdefault(group, {}).setdefault(record.build_number, set()).add(variant)
    newest = {group: max(numbers) for group, numbers in variants.items()}
    newest_records: dict[tuple, list] = {}
    old, partial = {}, []
    for file, record, depends, group, _ in records:
        n, m = newest[group], record.build_number
        if m == n:
            newest_records.setdefault(group, []).append(record)
        elif len(variants[group][n]) < len(variants[group][m]):
            partial.append(file)
        else:
            old[file] = (record, depends, group)
    old_by_name: dict[str, list[str]] = {}
    for file, (record, _, _) in old.items():
        old_by_name.setdefault(record.name.normalized, []).append(file)

    required = {}  # old file -> the file that requires it
    todo = [(file, depends) for file, _, depends, _, _ in records if file not in old]
    while todo:
        file, depends = todo.pop()
        for spec in map(MatchSpec, depends):
            for other in old_by_name.get(spec.name.normalized, []):
                record, other_depends, group = old[other]
                if other in required or group[0] not in (file.split("/")[0], "noarch"):
                    continue
                if spec.matches(record) and not any(spec.matches(n) for n in newest_records[group]):
                    required[other] = file
                    todo.append((other, other_depends))

    def wanted(file):
        subdir, file_name = file.split("/")
        return (not subdirs or subdir in subdirs) and (not names or file_name.rsplit("-", 2)[0] in names)

    deleted = sorted(f for f in old if f not in required and wanted(f))
    for file in deleted:
        _delete(config, runner, file)
    return {
        "channel": config.upload_channel,
        "deleted": deleted,
        "partial": sorted(f for f in partial if wanted(f)),
        "required": [{"package": f, "by": required[f]} for f in sorted(required) if wanted(f)],
    }


def upload(*subdirs: str, attestation: bool = False, config=CONFIG, dry_run: bool = False) -> dict:
    """Upload the packages in the output folder to the channel.

    `subdirs`: only these platform folders, e.g. osx-arm64 (default: all).
    `attestation`: generate a sigstore attestation; only works in CI with
    trusted publishing. The result lists the `packages` uploaded and the ones
    left out because the channel has them (`existing`).
    """
    config = config_module.load(Path(config))
    runner = Runner(dry_run)
    packages, existing = _upload_files(config, runner, _local_packages(config, subdirs), attestation)
    return {"channel": config.upload_channel, "packages": [str(p) for p in packages], "existing": [str(p) for p in existing]}
