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
    # Packages whose code ends up inside the packages built with them. A rebuild
    # and the licenses follow them; `verify` checks both lists against the files.
    static: tuple[str, ...] = ()  # static libraries (and packages that only require some)
    header_only: tuple[str, ...] = ()
    bot: str | None = None  # login of the account that opens version updates and migrations
    # A second variant file with the pins of our wasm packages, used for wasm
    # recipes only: a native recipe that needs a `zlib` or `sed` is not built
    # with ours. Without it the pins are in `variant_config`, for all recipes.
    pins: Path | None = None


def load(path: Path) -> Config:
    path = Path(path).resolve()
    if not path.is_file():
        raise Error(f"error: no config file at {path}; run emforge in a recipes repo or pass --config")
    data = tomllib.loads(path.read_text())
    root = path.parent
    port = data.get("port")
    return Config(
        noarch_allowed=data.get("noarch_allowed", []),
        static=tuple(data.get("static", [])),
        header_only=tuple(data.get("header_only", [])),
        bot=data.get("bot"),
        pins=root / data["pins"] if "pins" in data else None,
        port=port
        and Port(
            (root / port["source"]).resolve(),
            port.get("ref", "HEAD"),
            port["paths"],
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
