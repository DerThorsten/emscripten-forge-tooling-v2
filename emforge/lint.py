"""Checks on the rendered recipes of a repo and on built packages. Each problem names its rule."""

import json
import re
import tarfile
import zipfile
from collections import defaultdict
from pathlib import Path

from .config import Config
from .render import Output


def lint(config: Config, outputs: list[Output]) -> list[dict]:
    problems = []

    def problem(rule, output, message):
        problems.append({"rule": rule, "package": output.name, "recipe_dir": str(output.recipe_dir), "message": message})

    # Several recipes may produce the same package name (python 3.14 and 3.15,
    # a native and a wasm build), but not the same version for the same platform.
    recipes = defaultdict(set)
    for output in outputs:
        recipes[output.name, output.version, output.platform].add(output.recipe_dir)
    for output in outputs:
        others = recipes[output.name, output.version, output.platform] - {output.recipe_dir}
        if others:
            where = ", ".join(sorted(str(d) for d in others))
            problem("duplicate-package", output, f"{output.name} {output.version} ({output.platform}) is also produced by {where}")

    # A noarch package claims to work on every platform. Recipes in a wasm
    # folder usually only work on wasm, so they must be built per platform
    # unless they are explicitly listed as portable.
    for output in outputs:
        if output.build_for and output.platform == "noarch" and output.name not in config.noarch_allowed:
            problem(
                "noarch-in-wasm",
                output,
                f"{output.name} is noarch but lives in a wasm recipe folder; remove `noarch` from the recipe, "
                "or add the name to `noarch_allowed` in emforge.toml if it works on every platform",
            )

    unique = {(p["rule"], p["package"], p["recipe_dir"]): p for p in problems}
    return sorted(unique.values(), key=lambda p: (p["recipe_dir"], p["rule"], p["package"]))


def read_package(path: Path) -> dict:
    """The metadata of a built .conda file: its index.json plus `files`."""
    with zipfile.ZipFile(path) as archive:
        info = next(name for name in archive.namelist() if name.startswith("info-"))
        with tarfile.open(fileobj=archive.open(info), mode="r|zst") as tar:
            found = {m.name: json.load(tar.extractfile(m)) for m in tar if m.name in ("info/index.json", "info/paths.json")}
    return found["info/index.json"] | {"files": [p["_path"] for p in found["info/paths.json"]["paths"]]}


ABI_PIN = re.compile(r"emscripten-abi ==(\S+) (nothreads|pthreads)_\*")


def lint_packages(packages: dict[str, dict]) -> list[dict]:
    """Checks on built packages (file name -> `read_package`): do the build
    string and the dependencies say what the package was built against?"""
    problems = []

    def problem(rule, file, message):
        problems.append({"rule": rule, "package": file, "message": message})

    abi_versions = defaultdict(list)
    for file, package in sorted(packages.items()):
        name, build, files = package["name"], package["build"], package["files"]
        depends = {d.split()[0]: d for d in package.get("depends", [])}
        abi_pin = depends.get("emscripten-abi")
        wasm = package["subdir"].startswith("emscripten-")

        # The emscripten-abi package: the build string is the flavor, and the
        # solver avoids the threaded flavor unless asked for it.
        if name == "emscripten-abi":
            flavor = re.fullmatch(r"(nothreads|pthreads)_\d+", build)
            if not flavor:
                problem("abi-flavor", file, f"build string {build} is not <nothreads|pthreads>_<build number>")
            elif (flavor[1] == "pthreads") != bool(package.get("track_features")):
                problem("abi-flavor", file, "only the pthreads build may have track_features (it makes no-threads the default)")
            continue

        # Compiled code only works with one emscripten ABI and one flavor.
        compiled = [f for f in files if f.endswith((".so", ".a", ".o", ".wasm"))]
        if abi_pin and not ABI_PIN.fullmatch(abi_pin):
            problem("abi-pin", file, f"`{abi_pin}` is not `emscripten-abi ==<abi> <nothreads|pthreads>_*`; never pin it by hand")
        elif abi_pin and not wasm:
            problem("abi-pin", file, f"is {package['subdir']} but depends on `{abi_pin}`")
        elif wasm and compiled and not abi_pin:
            problem(
                "abi-pin",
                file,
                f"has compiled files (e.g. {compiled[0]}) but no emscripten-abi dependency; "
                "use ${{ compiler('c') }} in the build requirements of the output",
            )
        if abi_pin and ABI_PIN.fullmatch(abi_pin):
            abi_versions[ABI_PIN.fullmatch(abi_pin)[1]].append(file)

        # A package for one Python version says so in its build string and is
        # pinned to it. Otherwise the solver may install it for another Python
        # (run exports are not transitive: `python-dev` in host must export
        # python_abi itself).
        if not wasm:
            continue
        installed_for = {m[1] for f in files if (m := re.match(r"lib/python(\d\.\d+)/site-packages/", f))}
        named = {f"{m[1]}.{m[2]}" for m in re.finditer(r"(?:py|cp)(\d)(\d+)", build)}
        for version in sorted(installed_for):
            tag = "cp" + version.replace(".", "")
            if tag not in depends.get("python_abi", ""):
                problem("python-abi", file, f"installs into lib/python{version} but does not depend on `python_abi {version}.* *_{tag}`")
            if version not in named:
                problem("python-build-string", file, f"installs into lib/python{version} but its build string {build} does not name that Python")
        for version in sorted(named - installed_for):
            if not any(f.startswith(f"lib/python{version}/") for f in files) and not name.startswith(("python", "libpython")):
                problem(
                    "python-build-string",
                    file,
                    f"build string {build} names Python {version} but nothing is installed for it: "
                    "python is only a build tool here, so the package is built once per Python for nothing",
                )

    if len(abi_versions) > 1:
        for version, files in sorted(abi_versions.items()):
            problem("abi-version", files[0], f"pinned to emscripten-abi {version} while other packages use {sorted(set(abi_versions) - {version})}")
    return problems
