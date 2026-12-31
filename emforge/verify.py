"""Checks on built packages, run after the build and before the upload: do the
build string and the dependencies say what a package was built against?

Only the metadata and the file list of a package are read. What is inside its
binaries is checked by `generic-testing` in the recipes repo.
"""

import json
import re
import tarfile
import zipfile
from collections import defaultdict
from pathlib import Path


def read_package(path: Path) -> dict:
    """The metadata of a built .conda file: its index.json plus `files`."""
    with zipfile.ZipFile(path) as archive:
        info = next(name for name in archive.namelist() if name.startswith("info-"))
        with tarfile.open(fileobj=archive.open(info), mode="r|zst") as tar:
            found = {m.name: json.load(tar.extractfile(m)) for m in tar if m.name in ("info/index.json", "info/paths.json")}
    return found["info/index.json"] | {"files": [p["_path"] for p in found["info/paths.json"]["paths"]]}


COMPILED = (".so", ".a", ".o", ".wasm")  # endings of compiled files
ABI_PIN = re.compile(r"emscripten-abi ==(\S+) (nothreads|pthreads)_\*")


def kind(files: list[str]) -> str | None:
    """Does the code of a package end up inside what is built with it? `static`, `header_only` or None."""
    # (any .a in lib/, and a lib*.a anywhere: share/ has other files that end in .a.
    # Not one inside a Python package, like numpy's libnpymath.a: hardly anything links those.)
    if any(re.search(r"^lib/.*\.a$|(^|/)lib[^/]*\.a$", f) and "/site-packages/" not in f for f in files):
        return "static"
    own = any(f.endswith((".so", ".wasm")) or "/site-packages/" in f or f.startswith("lib/R/") for f in files)
    return "header_only" if not own and any(f.startswith("include/") for f in files) else None


def verify(packages: dict[str, dict], static: tuple[str, ...] = (), header_only: tuple[str, ...] = ()) -> list[dict]:
    """The problems of built packages (file name -> `read_package`); each names its rule.

    `static`, `header_only`: the lists of emforge.toml.
    """
    problems = []
    listed = dict.fromkeys(header_only, "header_only") | dict.fromkeys(static, "static")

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
        compiled = [f for f in files if f.endswith(COMPILED)]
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
        # python_abi itself). What makes a package a Python package is where
        # it installs, not what its requirements say.
        if not wasm and package["subdir"] != "noarch":
            continue

        # A static library is copied into what is linked with it, a header-only
        # package compiled into it. emforge.toml lists both, for rebuilds and
        # licenses. The name `-static` leaves the plain name to a shared build.
        # (A package without files only requires others: it may be listed.
        # Native packages are not looked at: compilers have their own.)
        is_kind, is_listed = kind(files), listed.get(name)
        archives = [f for f in files if re.match(r"lib/(?!python|R/).*\.a$", f)]  # (not those inside a Python or R package)
        if archives and not name.endswith("-static"):
            problem("static-name", file, f"has static libraries (e.g. {archives[0]}) but is not named {name}-static; rename it, or split them off into an output of that name")
        if is_kind and is_kind != is_listed:
            problem("code-list", file, f"is {is_kind.replace('_', '-')} by its files; add {name} to `{is_kind}` in emforge.toml")
        elif is_listed and not is_kind and files:
            problem("code-list", file, f"is in `{is_listed}` in emforge.toml but its files do not say so; take {name} out of the list")
        # What is built with such a package takes its license along, from here.
        if is_kind and not any(f.startswith(f"share/licenses/{name}/") for f in files):
            problem("license-installed", file, f"is {is_kind.replace('_', '-')} but installs no license; copy its license files into $PREFIX/share/licenses/{name}/ in the build script")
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
        # (a package tied to a Python without installing into it, like a
        # runtime that links libpython, says so with a dependency or constraint)
        tied = {d.split()[0] for d in package.get("depends", []) + package.get("constrains", [])}
        for version in sorted(named - installed_for):
            if not tied & {"python", "python_abi", "libpython-static"} and not name.startswith(("python", "libpython")):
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
