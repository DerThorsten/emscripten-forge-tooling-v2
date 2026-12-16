"""The emforge command line. Run `emforge --help` for the reference."""

import json as jsonlib
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from cyclopts import App, Parameter

from . import config as config_module
from .graph import build_graph, build_order, dependents as graph_dependents
from .render import Output, render_all, render_command
from .runner import Runner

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
        Only render wasm recipes for this platform (native recipes are always included).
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


@app.command
def build(
    *names: str,
    since: str | None = None,
    with_dependents: bool = False,
    platform: str | None = None,
    extra: Annotated[list[str], Parameter(name="--extra", allow_leading_hyphen=True)] = [],
    common: Common = Common(),
):
    """Build packages in dependency order.

    Parameters
    ----------
    names
        Packages to build.
    since
        Also build every package whose recipe changed between this git ref and HEAD.
    with_dependents
        Also build everything that needs the selected packages.
    platform
        Only build wasm recipes for this platform.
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

    # A recipe is built once per platform, at the position of its first package.
    recipes = []
    for name in ordered:
        for output in outputs:
            key = (output.recipe_dir, output.build_for)
            if output.name == name and key not in recipes:
                recipes.append(key)
    for recipe_dir, build_for in recipes:
        runner.run(render_command(config, recipe_dir, build_for) + extra)

    _emit(
        common,
        {"packages": ordered, "commands": runner.recorded},
        [f"{'would run' if common.dry_run else 'ran'} {len(recipes)} recipe build(s) for: {' '.join(ordered) or 'nothing'}"],
    )


@app.command
def upload(*, attestation: bool = False, common: Common = Common()):
    """Upload every package in the output folder to the channel.

    Parameters
    ----------
    attestation
        Generate a sigstore attestation; only works in CI with trusted publishing.
    """
    config = config_module.load(common.config)
    runner = Runner(common.dry_run)
    packages = sorted(config.output_dir.glob("*/*.conda")) + sorted(config.output_dir.glob("*/*.tar.bz2"))
    for package in packages:
        cmd = [config.rattler_build, "upload", "prefix", "--channel", config.upload_channel]
        runner.run(cmd + (["--generate-attestation"] if attestation else []) + [str(package)])
    _emit(
        common,
        {"channel": config.upload_channel, "packages": [str(p) for p in packages]},
        [f"{'would upload' if common.dry_run else 'uploaded'} {len(packages)} package(s) to {config.upload_channel}"],
    )
