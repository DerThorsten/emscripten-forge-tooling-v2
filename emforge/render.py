"""Find recipes and render them with rattler-build.

A recipe is a folder with a `recipe.yaml`, at any depth. What it produces is
only known after rendering: one `Output` per package, variant and platform.
Rendering is done without solving, so it also works while our channel is empty.
"""

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import Error
from .config import Config

# Requirement kinds, in the order they are needed during a build.
KINDS = ("build", "host", "run", "test")

# The ABI flavors of a wasm package, by the compiler that makes them: without
# and with threads.
FLAVORS = ("emscripten", "emscripten-mt")


@dataclass
class Output:
    name: str
    version: str
    build_string: str
    platform: str  # platform of the package, e.g. emscripten-wasm32, osx-arm64 or noarch
    build_for: str | None  # target platform to build the recipe with; None means native
    recipe_dir: Path
    requirements: dict[str, list[str]]  # kind -> package names
    specs: list[str] = field(default_factory=list)  # the requirements of any kind that ask for a version, e.g. "r-base ==4.5.3"
    variant: dict[str, str] = field(default_factory=dict)  # the variant values it is built with, e.g. python -> 3.14.* *_cp314

    sources: list[dict] = field(default_factory=list)  # the downloaded sources: url, urls (with all mirrors), sha256
    all_sources: list[dict] = field(default_factory=list)  # every source, as in the rendered recipe (patches, git, path)
    extra: dict = field(default_factory=dict)  # the recipe's `extra` section
    tests: int = 0  # how many tests the package has (generic-testing counts)
    license: str | None = None  # `about: license`
    license_files: list[str] = field(default_factory=list)  # `about: license_file`
    bounds: dict[str, str] = field(default_factory=dict)  # package -> upper bound (`x.x`) it is pinned with in `pin_compatible` or the run exports

    def to_json(self) -> dict:
        return asdict(self) | {"recipe_dir": str(self.recipe_dir)}


def _list(value) -> list[str]:
    return [value] if isinstance(value, str) else list(value or [])


def _names(items) -> list[str]:
    """Package names of a rendered requirement list."""
    names = []
    for item in items or []:
        if isinstance(item, str):
            names.append(item.split()[0])
        else:  # {"pin_subpackage": {"name": ...}} or {"pin_compatible": {...}}
            names.extend(pin["name"] for pin in item.values())
    return names


def _requirements(recipe: dict) -> dict[str, list]:
    """The requirements of each kind, as in the rendered recipe."""
    reqs = {kind: [] for kind in KINDS}
    # What a staging output needs is needed by every output inheriting from it.
    sections = [recipe.get("requirements", {})]
    sections += [cache.get("requirements", {}) for cache in recipe.get("staging_caches", [])]
    for section in sections:
        for kind in ("build", "host", "run"):
            reqs[kind] += section.get(kind) or []
    for test in recipe.get("tests", []):
        for items in (test.get("requirements") or {}).values():
            reqs["test"] += items or []
    return reqs


def _bounds(recipe: dict) -> dict[str, str]:
    """Package -> how many version parts a `pin_compatible` or a `pin_subpackage` in the run exports keeps (`x.x`)."""
    exports = (recipe.get("requirements") or {}).get("run_exports") or []
    exports = [item for items in exports.values() for item in items or []] if isinstance(exports, dict) else exports
    found = {}
    for item in [i for items in _requirements(recipe).values() for i in items] + exports:
        for kind, pin in item.items() if isinstance(item, dict) else ():
            if not pin.get("exact") and (kind == "pin_compatible" or item in exports):
                found[pin["name"]] = pin.get("upper_bound", "x")  # (rattler-build's default)
    return found


def _all_sources(recipe: dict) -> list[dict]:
    """The sources of the recipe and of its staging outputs."""
    sections = [recipe] + recipe.get("staging_caches", [])
    return [source for section in sections for source in section.get("source") or []]


def _sources(recipe: dict) -> list[dict]:
    """The sources with a url (of several mirrors: the first) and a checksum."""
    found = []
    for source in _all_sources(recipe):
        if source.get("url") and source.get("sha256"):
            urls = [source["url"]] if isinstance(source["url"], str) else source["url"]
            found.append({"url": urls[0], "urls": urls, "sha256": source["sha256"]})
    return found


def find_recipes(config: Config) -> list[tuple[Path, str | None]]:
    """All (recipe dir, target platform) pairs. Platform None means native."""
    found = []
    for recipe_dir in config.recipe_dirs:
        for recipe in sorted(recipe_dir.path.rglob("recipe.yaml")):
            for platform in recipe_dir.platforms or [None]:
                found.append((recipe.parent, platform))
    return found


def render_command(config: Config, recipe_dir: Path, platform: str | None, variant: dict[str, str] = {}) -> list[str]:
    """The rattler-build arguments shared by rendering and building.

    `variant`: the only value to use for these keys of the variant file. Not
    for native recipes: the same keys are their gcc or clang and their Python.
    """
    cmd = [config.rattler_build, "build", "--recipe", str(recipe_dir)]
    if platform:
        cmd += ["--target-platform", platform]
        for key, value in variant.items():
            cmd += ["--variant", f"{key}={value}"]
    if config.variant_config.is_file():
        cmd += ["--variant-config", str(config.variant_config)]
    if platform and config.pins and config.pins.is_file():  # (not for native recipes)
        cmd += ["--variant-config", str(config.pins)]
    for channel in config.channels:
        cmd += ["--channel", channel]
    return cmd + ["--output-dir", str(config.output_dir)]


def render_recipe(config: Config, recipe_dir: Path, platform: str | None, variant: dict[str, str] = {}) -> list[Output]:
    cmd = render_command(config, recipe_dir, platform, variant) + ["--render-only", "--quiet"]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip())
    outputs = json.loads(result.stdout)
    requirements = [_requirements(o["recipe"]) for o in outputs]
    return [
        Output(
            name=o["recipe"]["package"]["name"],
            version=o["recipe"]["package"]["version"],
            build_string=o["recipe"]["build"]["string"],
            platform=o["build_configuration"]["target_platform"],
            build_for=platform,
            recipe_dir=recipe_dir,
            requirements={kind: sorted(set(_names(items))) for kind, items in reqs.items()},
            specs=sorted({i for items in reqs.values() for i in items if isinstance(i, str) and " " in i}),
            variant={key: str(value) for key, value in o["build_configuration"]["variant"].items()},
            sources=_sources(o["recipe"]),
            all_sources=_all_sources(o["recipe"]),
            extra=o["recipe"].get("extra") or {},
            tests=len(o["recipe"].get("tests") or []),
            license=(o["recipe"].get("about") or {}).get("license"),
            license_files=_list((o["recipe"].get("about") or {}).get("license_file")),
            bounds=_bounds(o["recipe"]),
        )
        for o, reqs in zip(outputs, requirements)
    ]


def render_all(config: Config, platform: str | None = None, variant: dict[str, str] = {}) -> tuple[list[Output], list[dict]]:
    """Render every recipe. Returns the outputs and the recipes that failed.

    With `platform`, wasm recipes are rendered for that platform only; native
    recipes are always included because wasm builds need them. The platform
    `native` selects the native recipes alone. `variant`: as for
    `render_command`.
    """
    jobs = [(d, p) for d, p in find_recipes(config) if platform in (None, p) or p is None]
    if platform not in (None, "native") and not any(p == platform for _, p in jobs):
        raise Error(f"error: no recipe folder in emforge.toml is built for platform {platform}")

    def job(args):
        try:
            return render_recipe(config, *args, variant), None
        except RuntimeError as error:
            return [], {"recipe_dir": str(args[0]), "platform": args[1], "error": str(error)}

    outputs, failures = [], []
    with ThreadPoolExecutor() as pool:
        for rendered, failure in pool.map(job, jobs):
            outputs += rendered
            if failure:
                failures.append(failure)
    return outputs, failures
