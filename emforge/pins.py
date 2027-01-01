"""The pins of the variant file and the pins file: which there are, and whether a version fits."""

import re

from rattler import Version, VersionSpec

from .config import Config


def key(name: str) -> str:
    """A package name as a variant key (rattler-build takes `-` and `_` as the same)."""
    return name.replace("-", "_")


def file(config: Config):
    """The file the pins are written to: `pins` of emforge.toml, or else the variant file."""
    return config.pins or config.variant_config


def text(config: Config) -> str:
    """The variant file and the pins file, one after the other."""
    return "\n".join(path.read_text() for path in dict.fromkeys([config.variant_config, file(config)]) if path.is_file())


def read(config: Config) -> dict[str, list[str]]:
    """Variant key -> its values, for the keys with a plain list of values (no YAML reader needed for that)."""
    found = {}
    name = None
    for line in text(config).splitlines():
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


def zipped(config: Config) -> list[list[str]]:
    """The groups of `zip_keys` in the variant file: `- [a, b]`, or `-` followed by one `- key` per line."""
    block = re.search(r"^zip_keys:\n((?:[ \t#-].*\n|\n)*)", text(config) + "\n", re.MULTILINE)
    groups = []
    for line in block[1].splitlines() if block else []:
        if inline := re.match(r"\s*-\s*\[(.*)\]", line):
            groups.append(re.findall(r"[\w-]+", inline[1]))
        elif re.fullmatch(r"\s*-\s*", line):
            groups.append([])
        elif groups and (name := re.fullmatch(r"\s*-\s+([\w-]+)\s*", line)):
            groups[-1].append(name[1])
    return [[key(name) for name in group] for group in groups if group]


def width(values: list[str]) -> int | None:
    """How many version parts a pin keeps: 1 for `1.*`, 2 for `1.6.*` and `1.6`. None for a range or `*`."""
    spec = values[0].split()[0] if values else ""
    return len(spec.removesuffix(".*").split(".")) if re.fullmatch(r"[\w!]+(\.\w+)*(\.\*)?", spec) else None


def value(version: str, keeps: int | None = None) -> str:
    """The pin that takes `version` and keeps `keeps` of its parts (default: the major version; of 0.x also the minor).

    `*` if the version is not made of numbers (a commit): nothing to keep.
    """
    # (0.1_3 of an R package: 0.1; not the 31 of the commit 31c1ad3)
    parts = [m[1] if (m := re.fullmatch(r"(\d+)(_.*)?", part)) else "" for part in version.split(".")]
    keeps = keeps or (2 if parts[0] == "0" else 1)
    if not all(parts[:keeps]):
        return "*"
    return ".".join(parts[:keeps]) + ".*"


def write(config: Config, new: dict[str, str]) -> None:
    """Set these pins (package -> value) in the pins file: a one-line pin is replaced, a new one goes to the end."""
    lines = file(config).read_text().splitlines() if file(config).is_file() else []
    for name, pin in sorted(new.items()):
        line = f'{name}: ["{pin}"]' if pin == "*" else f"{name}: [{pin}]"
        at = [i for i, old in enumerate(lines) if (m := re.match(r"([\w.-]+):\s*\[", old)) and key(m[1]) == key(name)]
        if at:
            lines[at[0]] = line
        else:
            lines.append(line)
    file(config).write_text("\n".join(lines) + "\n")


def fits(values: list[str], version: str) -> bool:
    """Is `version` one that a pin with these values takes? `1.3` takes 1.3.2 too."""

    def takes(value):
        spec = value.split()[0]  # (without a build string)
        if re.fullmatch(r"[\w.!]+", spec):
            return version == spec or version.startswith(f"{spec}.")
        return VersionSpec(spec).matches(Version(version))

    return any(takes(value) for value in values)
