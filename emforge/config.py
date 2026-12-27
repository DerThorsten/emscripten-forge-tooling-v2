"""The `emforge.toml` file of a recipes repo."""

import tomllib
from dataclasses import dataclass
from pathlib import Path

from . import Error


@dataclass
class RecipeDir:
    path: Path
    # Target platforms the recipes are built for. Empty means "native":
    # the recipes are built for the machine that runs the build.
    platforms: list[str]


@dataclass
class Port:
    """Where `emforge port` takes recipes from: a local checkout of the old repo."""

    source: Path
    ref: str  # git ref in that checkout, e.g. upstream/emscripten-6x
    paths: list[str]  # folders in the old repo that contain recipes
    prefixed: Path | None = None  # folder here with our fixed versions of old recipes not ported yet
    skip: tuple[str, ...] = ()  # old recipes (their paths in the old repo) that are not to be ported


@dataclass
class Config:
    root: Path
    channels: list[str]  # in priority order, our own channel first
    upload_channel: str
    variant_config: Path
    output_dir: Path
    recipe_dirs: list[RecipeDir]
    rattler_build: str
    port: Port | None
    noarch_allowed: list[str]  # packages in wasm folders that may be noarch
    bot: str | None = None  # login of the account whose version updates `merge-bumps` merges


def load(path: Path) -> Config:
    path = Path(path).resolve()
    if not path.is_file():
        raise Error(f"error: no config file at {path}; run emforge in a recipes repo or pass --config")
    data = tomllib.loads(path.read_text())
    root = path.parent
    port = data.get("port")
    return Config(
        noarch_allowed=data.get("noarch_allowed", []),
        bot=data.get("bot"),
        port=port
        and Port(
            (root / port["source"]).resolve(),
            port.get("ref", "HEAD"),
            port["paths"],
            (root / port["prefixed"]).resolve() if "prefixed" in port else None,
            tuple(port.get("skip", [])),
        ),
        root=root,
        channels=data["channels"],
        upload_channel=data["upload_channel"],
        variant_config=root / data.get("variant_config", "variant.yaml"),
        output_dir=root / data.get("output_dir", "output"),
        recipe_dirs=[RecipeDir(root / d["path"], d.get("platforms", [])) for d in data["recipe_dirs"]],
        rattler_build=data.get("rattler_build", "rattler-build"),
    )
