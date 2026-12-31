"""Checks on the rendered recipes of a repo. Each problem names its rule."""

import re
from collections import defaultdict

from . import pins
from .config import Config
from .render import Output


LICENSES = "${{PREFIX}}/share/licenses/"  # where static and header-only packages install their license


def lint(config: Config, outputs: list[Output], all_platforms: bool = True) -> list[dict]:
    """`all_platforms`: `outputs` are those of every platform, so a package that is not there does not exist."""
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

    # `extra: test-with` names packages of other recipes. Every native recipe
    # needs it: its own test does not show whether the wasm builds still work.
    producers = defaultdict(set)
    for output in outputs:
        producers[output.name].add(output.recipe_dir)
    for output in outputs:
        names = output.extra.get("test-with") or []
        unknown = [name for name in names if name not in producers]
        own = [name for name in names if output.recipe_dir in producers.get(name, ())]
        if not names and not output.build_for:
            problem(
                "test-with",
                output,
                f"{output.name} is native and lists no package to test it with; add `extra: test-with: [<package>]` to the recipe, "
                "a small package that needs it (see `emforge dependents`)",
            )
        elif unknown and all_platforms:
            problem("test-with", output, f"`test-with` lists {', '.join(unknown)}, which no recipe produces; run `emforge list` to see all packages")
        elif own:
            problem("test-with", output, f"`test-with` lists {', '.join(own)}, which this recipe itself produces")

    # A migration starts from a pin in the variant file, so every wasm package
    # has one. The pin may be behind the version we build: a new version is
    # published first, and what uses it follows when the pin changes.
    pinned = pins.read(config)
    for output in outputs if pinned else []:
        if output.build_for and pins.key(output.name) not in pinned:
            problem(
                "pin",
                output,
                f"{output.name} {output.version} has no pin in {config.variant_config.name}; run `emforge pin`, and make the pin stricter by hand (1.2.*) if a minor version breaks compatibility",
            )

    # One strictness per package: what is built against 1.4 with a pin of 1.*
    # must not ask for 1.4.* at runtime, or old and new builds cannot be
    # installed together once 1.5 is there. So `pin_compatible` and the run
    # exports keep as many version parts as the pin.
    for output in outputs:
        for name, bound in sorted(output.bounds.items()) if output.build_for else ():
            values = pinned.get(pins.key(name), [])
            keeps = pins.width(values)
            # (several values are a build per value, like r-base: each is one exact version)
            if len(values) == 1 and keeps and re.fullmatch(r"x(\.x)*", bound or "") and len(bound.split(".")) != keeps:
                problem(
                    "pin-width",
                    output,
                    f"{output.name} pins {name} with upper_bound='{bound}', but {config.variant_config.name} pins it to {pinned[pins.key(name)][0]}; "
                    f"use upper_bound='{'.'.join('x' * keeps)}', or change the pin",
                )

    # The lists of packages whose code ends up in others only name packages
    # that exist (`verify` checks them against the files of each built one).
    for name in sorted({*config.static, *config.header_only} - set(producers)) if all_platforms else []:
        problems.append({"rule": "code-list", "package": name, "recipe_dir": str(config.root), "message": f"{name} is in `static` or `header_only` in emforge.toml, but no recipe produces it"})

    # The code of a static or header-only package is inside what is built with
    # it, so its license has to be in there too: it installs its license into
    # share/licenses/<name> (`verify` checks that), and what is built with it
    # takes all of them along.
    listed = {*config.static, *config.header_only}
    for output in outputs:
        inside = sorted(listed & set(output.requirements["host"]))
        if output.build_for and inside and output.name not in listed and not any(LICENSES in f.replace(" ", "") for f in output.license_files):
            problem(
                "license",
                output,
                f"{output.name} is built with {', '.join(inside)}, whose code ends up in it; "
                "add `- ${{ PREFIX }}/share/licenses/*/*` to `license_file` in `about`",
            )

    unique = {(p["rule"], p["package"], p["recipe_dir"]): p for p in problems}
    return sorted(unique.values(), key=lambda p: (p["recipe_dir"], p["rule"], p["package"]))
