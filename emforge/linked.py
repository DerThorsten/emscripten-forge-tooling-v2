"""Whose code is inside a package: the static and header-only packages it is built with."""

import re
from collections import defaultdict

from .config import Config
from .render import Output

COPYLEFT = ("LGPL", "GPL", "AGPL")  # weakest first
# a license with an exception that lets any program be linked with the library
LINKING_EXCEPTION = re.compile(r"\S+\s+WITH\s+(GCC-exception|Classpath-exception|LLVM-exception|WxWindows-exception|FLTK-exception|\S*linking-exception)\S*")


def linked(config: Config, outputs: list[Output]) -> dict[str, set[str]]:
    """Package name -> the packages of the lists `static` and `header_only` that end up in it.

    Those in its `host`, and those they need themselves (`host` and `run`),
    through any number of listed packages. From the rendered recipes.
    """
    listed = {*config.static, *config.header_only}
    host, needs = defaultdict(set), defaultdict(set)
    for output in outputs:
        host[output.name] |= listed & set(output.requirements["host"])
        needs[output.name] |= listed & {*output.requirements["host"], *output.requirements["run"]}
    result = {}
    for name, found in host.items():
        todo = list(found)
        while todo:
            new = needs[todo.pop()] - found - {name}
            found |= new
            todo += new
        result[name] = found
    return result


def consumers(config: Config, outputs: list[Output], name: str) -> set[str]:
    """The packages to rebuild when `name` changed.

    What needs it (build, host or run), and what needs one of those that is
    static or header-only, and so on: a rebuild goes through the packages
    whose code is passed on and stops at the first that keeps it. For
    zlib-static -> libpng-static -> pillow -> matplotlib that is libpng-static
    and pillow.
    """
    listed = {*config.static, *config.header_only}
    found, todo = set(), [name]
    while todo:
        needed = todo.pop()
        for output in outputs:
            if output.name not in found and output.name != name and needed in {n for kind in ("build", "host", "run") for n in output.requirements[kind]}:
                found.add(output.name)
                if output.name in listed:
                    todo.append(output.name)
    return found


def _copyleft(license: str) -> int:
    """The strongest copyleft family an SPDX expression asks for: 0 none, 1 LGPL, 2 GPL, 3 AGPL.

    Of alternatives (`FTL OR GPL-2.0-only`) the weakest counts: one may choose.
    """
    choices = re.split(r"\s+OR\s+", license or "")
    return min(max((COPYLEFT.index(family) + 1 for family in re.findall(r"\b(AGPL|LGPL|GPL)\b", choice)), default=0) for choice in choices)


def licenses(config: Config, outputs: list[Output]) -> list[dict]:
    """For every package with linked code: its license, the licenses linked into it, and which of them to look at.

    `flags`: linked packages with a stronger copyleft license than the package
    names itself (it says MIT, but has an LGPL or GPL library inside). Not a
    linked `GPL-2.0-only WITH GCC-exception-2.0`: it permits linking. A hint
    for a person: only the names of the licenses are compared.
    """
    license = {}
    for output in outputs:
        license.setdefault(output.name, output.license)
    found = []
    for name, names in sorted(linked(config, outputs).items()):
        if names and name not in {*config.static, *config.header_only}:
            inside = {other: license.get(other) for other in sorted(names)}
            flags = [other for other, value in inside.items() if _copyleft(LINKING_EXCEPTION.sub("", value or "")) > _copyleft(license[name])]
            found.append({"package": name, "license": license[name], "linked": inside, "flags": flags})
    return found
