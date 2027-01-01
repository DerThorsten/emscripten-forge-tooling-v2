"""What a migration changes in a recipe: its build number, and why.

A migration is a change of a pin in the variant file. The packages built with
it then have other file names, which are not on the channel (`migrate` in
`api.py` finds them). A raised build number is what makes CI build them.
A migration file (`Migration`) asks for the same where no file name changes.
"""

import hashlib
import re
import tempfile
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from . import Error
from .config import Config
from .render import Output, render_recipe
from .runner import Runner


@dataclass
class Migration:
    """A file in `migrations/`: what is built with `package` before `date` has to be built again."""

    file: Path
    package: str
    date: datetime


def read(config: Config) -> list[Migration]:
    """The migration files of the repo: `migrations/<any name>.yaml` with the lines `package: <name>` and `date: <ISO date or time, UTC>`."""
    found = []
    for file in sorted((config.root / "migrations").glob("*.yaml")):
        fields = {key: value.strip("'\"") for key, value in re.findall(r"^(\w+):\s*(\S+)\s*(?:#.*)?$", file.read_text(), re.MULTILINE)}
        try:
            date = datetime.fromisoformat(fields["date"])
            found.append(Migration(file, fields["package"], date if date.tzinfo else date.replace(tzinfo=timezone.utc)))
        except (KeyError, ValueError):
            raise Error(f"error: {file} needs the lines `package: <name>` and `date: <YYYY-MM-DD>`") from None
    return found


def raise_number(text: str) -> str | None:
    """`text` of a recipe.yaml with its build number raised by 1; None if there is not exactly one."""
    number = r"^(\s*(?:build_)?number:\s*)(\d+)(?=\s*(?:#.*)?$)"
    text, found = re.subn(number, lambda m: f"{m[1]}{int(m[2]) + 1}", text, flags=re.MULTILINE)
    return text if found == 1 else None


def _variants(outputs: list[Output]) -> dict[str, set[str]]:
    """Variant key -> its values in `outputs`, without the packages of the recipe itself (exact pins have a build number)."""
    own = {o.name.replace("-", "_") for o in outputs}
    values = {}
    for output in outputs:
        for key, value in output.variant.items():
            if key.replace("-", "_") not in own:
                values.setdefault(key, set()).add(value)
    return values


def key(outputs: list[Output], migrations: list[Migration] = ()) -> str:
    """A hash of what the recipes of `outputs` are built with (versions and variants, not the build number).

    It stays the same when only some of the packages get published, or when
    the build number is raised, and changes with a pin or a version, and with
    the `migrations` they are rebuilt for.
    """
    lines = {f"migration {m.package} {m.date.isoformat()}" for m in migrations}
    for recipe_dir in {o.recipe_dir for o in outputs}:
        mine = [o for o in outputs if o.recipe_dir == recipe_dir]
        for output in mine:
            shared = _variants(mine).keys()
            variant = sorted((k, v) for k, v in output.variant.items() if k in shared)
            lines.add(f"{output.platform} {output.name} {output.version} {variant}")
    return hashlib.sha256("\n".join(sorted(lines)).encode()).hexdigest()[:8]


def changed_pins(config: Config, runner: Runner, outputs: list[Output]) -> dict[str, list[list[str]]]:
    """Variant key -> [old values, new values], of what changed for a recipe since its last commit.

    The recipe is rendered with the variant file of that commit. Only says why
    a rebuild is needed: empty if that cannot be told (a shallow clone).
    """
    first = outputs[0]
    commit = runner.read(["git", "log", "-1", "--format=%H", "--", str(first.recipe_dir)], cwd=config.root).strip()
    def old(file, folder):
        """The file as it was in that commit, in `folder`; None if it was not there."""
        path = file.relative_to(config.root).as_posix()
        if not runner.read(["git", "ls-tree", "--name-only", commit, "--", path], cwd=config.root):
            return None
        (Path(folder) / file.name).write_text(runner.read(["git", "show", f"{commit}:{path}"], cwd=config.root))
        return Path(folder) / file.name

    with tempfile.TemporaryDirectory() as folder:
        if not commit or not (old_file := old(config.variant_config, folder)):
            return {}
        old_pins = config.pins and old(config.pins, folder)
        try:
            before = render_recipe(replace(config, variant_config=old_file, pins=old_pins), first.recipe_dir, first.build_for)
        except RuntimeError:
            return {}
    old, new = _variants(before), _variants([o for o in outputs if o.build_for == first.build_for])
    return {k: [sorted(old.get(k, ())), sorted(new.get(k, ()))] for k in sorted(old | new) if old.get(k) != new.get(k)}


def pins_text(pins: dict[str, list[list[str]]]) -> str:
    return ", ".join(f"{k} {' and '.join(old) or 'unpinned'} -> {' and '.join(new) or 'unpinned'}" for k, (old, new) in pins.items())
