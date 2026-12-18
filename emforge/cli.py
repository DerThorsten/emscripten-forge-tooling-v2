"""The emforge command line. Run `emforge --help` for the reference."""

import json as jsonlib
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import networkx as nx
from cyclopts import App, Parameter

from . import config as config_module
from . import port
from .lint import lint
from .graph import build_graph, build_order, dependents as graph_dependents
from .render import Output, render_all, render_command
from .runner import Runner, open_url
from .verify import read_package, verify

app = App(name="emforge", help="Tooling for emscripten-forge. Run it inside a recipes repo.")


@Parameter(name="*")
@dataclass
class Common:
    config: Path = Path("emforge.toml")
    "Config file of the recipes repo."

    json: bool = False
    "Print the result as JSON on stdout."

    dry_run: bool = False
    "Do everything except the steps that change something; print those instead."


def _load(common: Common, platform: str | None):
    """Config, rendered outputs and graph. Stops if a recipe does not render."""
    config = config_module.load(common.config)
    outputs, failures = render_all(config, platform)
    if failures:
        for failure in failures:
            print(f"error: cannot render {failure['recipe_dir']} ({failure['platform'] or 'native'}):", file=sys.stderr)
            print(failure["error"], file=sys.stderr)
        raise SystemExit(1)
    return config, outputs, build_graph(outputs)


def _emit(common: Common, data, lines) -> None:
    if common.json:
        print(jsonlib.dumps(data, indent=2))
    else:
        for line in lines:
            print(line)


@app.command(name="list")
def list_(*, platform: str | None = None, common: Common = Common()):
    """List every package the recipes produce.

    Parameters
    ----------
    platform
        Of the wasm packages, list only those for this platform, e.g.
        emscripten-wasm32 (default: wasm32 and wasm64). The native packages
        (compilers and tools) are always listed.
    """
    config, outputs, _ = _load(common, platform)
    outputs.sort(key=lambda o: (o.name, o.platform, o.build_string))
    _emit(
        common,
        [o.to_json() for o in outputs],
        [f"{o.name} {o.version} {o.build_string} {o.platform} {os.path.relpath(o.recipe_dir, config.root)}" for o in outputs],
    )


@app.command
def dependents(*names: str, platform: str | None = None, common: Common = Common()):
    """List every package that directly or indirectly needs NAMES, in build order.

    This is the set to rebuild after NAMES changed in an incompatible way.
    """
    _, _, graph = _load(common, platform)
    ordered = build_order(graph, graph_dependents(graph, list(names)))
    _emit(common, ordered, ordered)


@app.command
def order(*names: str, platform: str | None = None, common: Common = Common()):
    """Print NAMES (default: all packages) in the order they have to be built."""
    _, _, graph = _load(common, platform)
    ordered = build_order(graph, names or None)
    _emit(common, ordered, ordered)


def _changed_names(config, runner: Runner, outputs: list[Output], since: str) -> list[str]:
    """Names of the packages whose recipe folder changed between `since` and HEAD."""
    files = runner.read(["git", "diff", "--name-only", since, "HEAD"], cwd=config.root).split()
    changed = [config.root / f for f in files]
    return sorted({o.name for o in outputs if any(f.is_relative_to(o.recipe_dir) for f in changed)})


def _fetch_built_variants(config, runner: Runner, outputs: list[Output]) -> None:
    """Copy the packages of a recipe that are already on our channel into the output folder.

    Only when the channel has some of them and not all: then the build skips
    those (`--skip-existing`) and builds the rest. The output folder is the
    first channel of a build and priority is strict, so a package that is
    there in some variants only hides the other variants on our channel from
    everything built later (seen: libxml2 with threads built, libarchive
    without threads then found no libxml2).
    The channel is asked for each file, not for its index: prefix.dev writes
    the index up to 30 minutes after an upload (seen: libflang-rt without
    threads was uploaded, not yet in `repodata.json`, and so not fetched).
    """
    present = []
    for output in outputs:
        name = f"{output.name}-{output.version}-{output.build_string}.conda"
        try:
            open_url(f"{config.channels[0]}/{output.platform}/{name}").close()
        except (OSError, ValueError):  # not there, or the channel is only a name
            continue
        present.append((output.platform, name))
    if len(present) == len(outputs):
        return
    for platform, name in present:
        folder = config.output_dir / platform
        if not (folder / name).exists():
            runner.download(f"{config.channels[0]}/{platform}/{name}", folder / name)
            if not runner.dry_run:
                for index in folder.glob("repodata*"):  # stale now; rattler-build writes it again
                    index.unlink()


@app.command
def build(
    *names: str,
    since: str | None = None,
    with_dependents: bool = False,
    platform: str | None = None,
    keep_going: bool = False,
    extra: Annotated[list[str], Parameter(name="--extra", allow_leading_hyphen=True)] = [],
    common: Common = Common(),
):
    """Build packages in dependency order; exits with code 1 if a build failed.

    Parameters
    ----------
    names
        Packages to build.
    since
        Also build every package whose recipe changed between this git ref and HEAD.
    with_dependents
        Also build everything that needs the selected packages.
    platform
        Build the wasm packages for this platform only, e.g. emscripten-wasm32
        (default: wasm32 and wasm64). `native`: build no wasm packages, only
        the native ones (compilers and tools).
    keep_going
        After a failed build, still build the recipes that do not need it
        (default: stop at the first failure).
    extra
        Extra argument passed to rattler-build; repeat for several.
    """
    config, outputs, graph = _load(common, platform)
    runner = Runner(common.dry_run)
    selected = set(names)
    if since:
        selected |= set(_changed_names(config, runner, outputs, since))
    if with_dependents:
        selected |= graph_dependents(graph, list(selected))
    ordered = build_order(graph, selected)

    # A recipe builds all its packages at once, once per platform: recipes are
    # ordered so that each comes after everything any of its packages needs.
    recipe_of = {output.name: output.recipe_dir for output in outputs}
    recipes = []
    for recipe_dir in build_order(graph, selected, group=recipe_of):
        for output in outputs:
            key = (output.recipe_dir, output.build_for)
            if output.recipe_dir == recipe_dir and output.name in selected and key not in recipes:
                recipes.append(key)
    # After a failure (--keep-going) nothing that needs a failed package is
    # built, for tests included. A failed wasm build only stops builds for
    # the same platform; a failed native one (None) stops all.
    failed, skipped, broken = [], [], {}
    for recipe_dir, build_for in recipes:
        names = {o.name for o in outputs if o.recipe_dir == recipe_dir}
        where = f"{os.path.relpath(recipe_dir, config.root)} ({build_for or 'native'})"
        if names & (broken.get(None, set()) | broken.get(build_for, set())):
            skipped.append(where)
            continue
        _fetch_built_variants(config, runner, [o for o in outputs if (o.recipe_dir, o.build_for) == (recipe_dir, build_for)])
        try:
            runner.run(render_command(config, recipe_dir, build_for) + extra)
        except SystemExit as error:
            if not keep_going:
                raise
            print(error, file=sys.stderr)
            failed.append(where)
            needs = set().union(names, *(nx.descendants(graph, name) for name in names))
            broken.setdefault(build_for, set()).update(needs)

    _emit(
        common,
        {
            "packages": ordered,
            # CI uses this to decide which machines are needed at all.
            "platforms": sorted({o.platform for o in outputs if o.name in ordered}),
            "commands": runner.recorded,
            "failed": failed,
            "skipped": skipped,
        },
        [f"{'would run' if common.dry_run else 'ran'} {len(recipes)} recipe build(s) for: {' '.join(ordered) or 'nothing'}"]
        + [f"failed: {where}" for where in failed]
        + [f"not built, needs a failed package: {where}" for where in skipped],
    )
    if failed:
        raise SystemExit(1)


@app.command(name="lint")
def lint_(*, platform: str | None = None, common: Common = Common()):
    """Check all recipes against the repo rules; exits with code 1 if a rule is broken."""
    config, outputs, _ = _load(common, platform)
    problems = lint(config, outputs)
    lines = [f"{os.path.relpath(p['recipe_dir'], config.root)}: [{p['rule']}] {p['message']}" for p in problems]
    _emit(common, problems, lines or ["no problems found"])
    if problems:
        raise SystemExit(1)


@app.command(name="verify")
def verify_(common: Common = Common()):
    """Check the built packages in the output folder; exits with code 1 if a rule is broken.

    Do build string and dependencies say what a package was built against
    (emscripten ABI and flavor, Python version)? Run it after `build` and
    before `upload`.
    """
    config = config_module.load(common.config)
    files = [p for p in sorted(config.output_dir.glob("*/*.conda")) if p.parent.name != "broken"]
    problems = verify({f"{p.parent.name}/{p.name}": read_package(p) for p in files})
    lines = [f"{p['package']}: [{p['rule']}] {p['message']}" for p in problems]
    _emit(common, problems, lines or [f"no problems found in {len(files)} package(s)"])
    if problems:
        raise SystemExit(1)


port_app = App(name="port", help="Carry recipes and later fixes over from the old recipes repo.")
app.command(port_app)


def _port_config(common: Common, ref: str | None):
    config = config_module.load(common.config)
    if ref and config.port:
        config.port.ref = ref
    return config


@port_app.command(name="add")
def port_add(source: str, *, to: str | None = None, ref: str | None = None, common: Common = Common()):
    """Copy a recipe folder from the old repo and record where it came from.

    Parameters
    ----------
    source
        Recipe folder in the old repo, e.g. recipes/recipes_wasm/numpy.
    to
        Folder in this repo; default is the same path as in the old repo.
    ref
        Git ref of the old repo to copy from, e.g. the branch of an open pull
        request; default is the ref in emforge.toml.
    """
    result = port.add(_port_config(common, ref), source, to, common.dry_run)
    verb = "would copy" if common.dry_run else "copied"
    _emit(common, result, [f"{verb} {len(result['files'])} file(s) from {result['source']} to {result['dest']}"])


@port_app.command(name="status")
def port_status(*, common: Common = Common()):
    """Show ported recipes that changed in the old repo, and old recipes not ported yet."""
    result = port.status(config_module.load(common.config))
    lines = [f"changed in the old repo: {dest}" for dest in result["changed"]]
    lines.append(f"{result['up_to_date']} ported recipe(s) up to date, {len(result['unported'])} not ported yet")
    if result["changed"]:
        lines.append("next: emforge port update --all")
    _emit(common, result, lines)


@port_app.command(name="update")
def port_update(*recipes: str, all: bool = False, ref: str | None = None, common: Common = Common()):
    """Merge what changed in the old repo into ported recipes; changes made here are kept.

    Files that cannot be merged cleanly get conflict markers and are reported;
    the command then exits with code 1.

    Parameters
    ----------
    recipes
        Ported recipe folders in this repo.
    all
        Update every ported recipe that changed in the old repo.
    ref
        Git ref of the old repo to merge from, e.g. the branch of an open pull
        request; default is the ref in emforge.toml.
    """
    config = _port_config(common, ref)
    results = [port.update(config, dest, common.dry_run) for dest in (port.status(config)["changed"] if all else recipes)]
    lines = []
    for result in results:
        lines.append(f"{result['dest']}: {len(result['applied'])} file(s) merged, {len(result['conflicts'])} conflict(s)")
        lines += [f"  conflict: {result['dest']}/{rel}" for rel in result["conflicts"]]
    _emit(common, results, lines or ["nothing to update"])
    if any(result["conflicts"] for result in results):
        raise SystemExit(1)


@app.command
def delete(*packages: str, common: Common = Common()):
    """Delete package files from the channel. This cannot be undone.

    Parameters
    ----------
    packages
        Files as <platform folder>/<file name>, e.g. noarch/foo-1.0-h123_0.conda.
    """
    config = config_module.load(common.config)
    runner = Runner(common.dry_run)
    for package in packages:
        if package.count("/") != 1 or not package.endswith((".conda", ".tar.bz2")):
            raise SystemExit(f"error: {package} is not <platform folder>/<file name>, e.g. noarch/foo-1.0-h123_0.conda")
    for package in packages:
        runner.run([sys.executable, "-m", "emforge.prefix", config.upload_channel, package])
    _emit(
        common,
        {"channel": config.upload_channel, "packages": list(packages)},
        [f"{'would delete' if common.dry_run else 'deleted'} {len(packages)} package(s) from {config.upload_channel}"],
    )


@app.command
def upload(*subdirs: str, attestation: bool = False, common: Common = Common()):
    """Upload the packages in the output folder to the channel.

    Parameters
    ----------
    subdirs
        Only upload these platform folders, e.g. osx-arm64; default is all.
    attestation
        Generate a sigstore attestation; only works in CI with trusted publishing.
    """
    config = config_module.load(common.config)
    runner = Runner(common.dry_run)
    # (only .conda: output/src_cache holds downloaded sources named *.tar.bz2.
    # output/broken: where rattler-build moves a package whose test failed)
    packages = sorted(config.output_dir.glob("*/*.conda"))
    packages = [p for p in packages if p.parent.name != "broken" and (not subdirs or p.parent.name in subdirs)]
    for package in packages:
        # (--skip-existing: `build` copies packages from the channel into the output folder)
        cmd = [config.rattler_build, "upload", "prefix", "--skip-existing", "--channel", config.upload_channel]
        runner.run(cmd + (["--generate-attestation"] if attestation else []) + [str(package)])
    _emit(
        common,
        {"channel": config.upload_channel, "packages": [str(p) for p in packages]},
        [f"{'would upload' if common.dry_run else 'uploaded'} {len(packages)} package(s) to {config.upload_channel}"],
    )
