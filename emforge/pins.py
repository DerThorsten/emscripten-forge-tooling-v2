"""The pins of the variant file: which there are, and whether a version fits."""

import re

from rattler import Version, VersionSpec

from .config import Config


def key(name: str) -> str:
    """A package name as a variant key (rattler-build takes `-` and `_` as the same)."""
    return name.replace("-", "_")


def read(config: Config) -> dict[str, list[str]]:
    """Variant key -> its values, for the keys with a plain list of values (no YAML reader needed for that)."""
    text = config.variant_config.read_text() if config.variant_config.is_file() else ""
    found = {}
    name = None
    for line in text.splitlines():
        if start := re.match(r"([\w.-]+):", line):
            name = key(start[1])
            found[name] = []
        if one_line := re.match(r"[\w.-]+:\s*\[(.*)\]", line):  # name: [1.*]
            values = re.findall(r"'[^']*'|\"[^\"]*\"|[^,\s][^,]*", one_line[1])
        else:  # - 1.*
            values = re.findall(r"^\s*- +([^\s#][^#]*)", line)
        if name:
            found[name] += [value.strip().strip("'\"") for value in values]
    return found


def width(values: list[str]) -> int | None:
    """How many version parts a pin keeps: 1 for `1.*`, 2 for `1.6.*` and `1.6`. None for a range or `*`."""
    spec = values[0].split()[0] if values else ""
    return len(spec.removesuffix(".*").split(".")) if re.fullmatch(r"[\w!]+(\.\w+)*(\.\*)?", spec) else None


def fits(values: list[str], version: str) -> bool:
    """Is `version` one that a pin with these values takes? `1.3` takes 1.3.2 too."""

    def takes(value):
        spec = value.split()[0]  # (without a build string)
        if re.fullmatch(r"[\w.!]+", spec):
            return version == spec or version.startswith(f"{spec}.")
        return VersionSpec(spec).matches(Version(version))

    return any(takes(value) for value in values)
