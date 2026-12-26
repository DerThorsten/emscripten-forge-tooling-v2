"""Package sizes: reading the extracted size, and the tables `emforge sizes` prints."""

import re
import tarfile
import zipfile
from itertools import groupby
from pathlib import Path

MAX_MARKDOWN = 60_000  # characters; a GitHub comment may have 65536


def extracted_size(path: Path) -> int:
    """What a .conda file installs: the sum of the sizes of the regular files in its `pkg-` archive.

    Not counted: the package's metadata (the `info-` archive) and links.
    """
    with zipfile.ZipFile(path) as archive:
        content = next(name for name in archive.namelist() if name.startswith("pkg-"))
        with tarfile.open(fileobj=archive.open(content), mode="r|zst") as tar:
            return sum(m.size for m in tar if m.isfile())


def _code(text) -> str:
    """`text` as Markdown code. It may come from an untrusted pull request (`--from-json`):
    nothing in it can end the code or the table cell, so it is no link, mention or HTML."""
    return "`" + re.sub(r"[^A-Za-z0-9 _.,:;+!=/()'-]", "?", str(text))[:300] + "`"


def _human(size: int | None) -> str:
    if size is None:
        return "not measured"
    return f"{size / 1e6:.1f} MB" if size >= 1e6 else f"{size / 1e3:.1f} KB"


def _change(old: int | None, new: int) -> str:
    if old is None or (old == 0 and new):
        return "?"
    return f"{100 * (new - old) / old if old else 0:+.1f} %"


def _rows(packages, text) -> list[list[str]]:
    rows = [["built here", ".conda", "extracted", "on the channel before", "its .conda", "its extracted", "change of .conda", "change of extracted"]]
    for p in packages:
        name = text(f"{p['name']} {p['version']} {p['build']}") + (" (threads)" if p["flavor"] == "pthreads" else "")
        before = ["new package" if p["new"] else "not compared", "", "", "", ""]
        if old := p["old"]:
            before = [text(old["version"] + " " + old["build"]), _human(old["size"]), _human(old["extracted"])]
            before += [_change(old["size"], p["size"]), _change(old["extracted"], p["extracted"])]
        rows.append([name, _human(p["size"]), _human(p["extracted"])] + before)
    return rows


def _total(packages: list[dict]) -> str:
    size, extracted = (sum(p[key] for p in packages) for key in ("size", "extracted"))
    line = f"Total: {len(packages)} package(s), .conda {_human(size)}, extracted {_human(extracted)}"
    if known := [p for p in packages if p["old"]]:
        old, new = sum(p["old"]["size"] for p in known), sum(p["size"] for p in known)
        line += f"; .conda of the {len(known)} with an older build: {_human(old)} -> {_human(new)} ({_change(old, new)})"
    return line


def table(result: dict, markdown: bool = False) -> list[str]:
    """The lines of a table per platform folder, the notes and the totals."""
    text = _code if markdown else str
    lines = []
    for platform, group in groupby(result["packages"], lambda p: p["platform"]):
        rows = _rows(group, text)
        if markdown:
            rows.insert(1, ["---", "---:", "---:", "---", "---:", "---:", "---:", "---:"])
            lines += [text(platform), "", *(f"| {' | '.join(row)} |" for row in rows), ""]
        else:
            widths = [max(map(len, column)) for column in zip(*rows)]
            lines += [platform, *("  " + "  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip() for row in rows)]
    for note in result["notes"]:
        lines += [text(note), ""] if markdown else [note]
    if markdown and sum(len(line) + 1 for line in lines) > MAX_MARKDOWN:
        lines = ["Too many packages for a table here.", ""]
    return lines + [_total(result["packages"]) if result["packages"] else "No packages were built."]
