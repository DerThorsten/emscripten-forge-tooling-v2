"""Checks on the rendered recipes of a repo. Each problem names its rule."""

from collections import defaultdict

from .config import Config
from .render import Output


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

    unique = {(p["rule"], p["package"], p["recipe_dir"]): p for p in problems}
    return sorted(unique.values(), key=lambda p: (p["recipe_dir"], p["rule"], p["package"]))
