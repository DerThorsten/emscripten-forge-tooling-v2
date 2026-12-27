"""The report on the builds of a pull request (`emforge report`): warnings and Markdown.

Everything here may come from the code of an untrusted pull request. Its texts
only get into the Markdown through `_code` (in a code span) or `_log` (in a
code block), which leave nothing in them that could end the code.
"""

import re

from .sizes import MAX_MARKDOWN, _code, _human, table

SIZE_CHANGE = 0.2  # of the .conda file; smaller changes are not worth a warning
SIZE_MIN = 100_000  # bytes; nor are changes of less than this
MAX_WARNINGS, MAX_LOGS, MAX_LOG_LINES, MAX_BUILDS = 30, 5, 30, 20  # shown in the Markdown


def _depends(package: dict) -> dict[str, str]:
    return {d.split()[0]: d for d in package.get("depends") or []}


def _of_package(package: dict, built: set[str]) -> list[tuple[str, str]]:
    """The warnings (rule, message) about one package file."""
    found = []
    old = package["old"] or {}
    compiled, before = package.get("compiled"), old.get("compiled")
    if compiled is not None and before is not None and compiled < before:
        found.append(("compiled-lost", f"compiled files: {before} -> {compiled}"))
    elif compiled == 0 and package["flavor"]:
        found.append(("not-compiled", "the recipe uses a compiler, but the package has no compiled file"))
    if old.get("depends") is not None and "depends" in package:
        now, then = _depends(package), _depends(old)
        for name in sorted(now.keys() | then.keys()):
            if name not in then:
                found.append(("depends", f"new dependency: {now[name]}"))
            elif name not in now:
                found.append(("depends", f"dependency gone: {then[name]}"))
            elif now[name] != then[name] and name not in built:  # (a pin on a package built with it follows its version)
                found.append(("depends", f"dependency changed: {then[name]} -> {now[name]}"))
    if old.get("size") and abs(package["size"] - old["size"]) > max(SIZE_CHANGE * old["size"], SIZE_MIN):
        found.append(("size", ".conda file much " + ("larger" if package["size"] > old["size"] else "smaller")))
    return found


def warnings(packages: list[dict]) -> list[dict]:
    """What to look at in the built packages (`packages` of `sizes`); the same in several variants is one entry."""
    built = {p["name"] for p in packages}
    found = {}
    for package in packages:
        for rule, message in _of_package(package, built):
            entry = found.setdefault((package["name"], rule, message), {"package": package["name"], "rule": rule, "message": message, "builds": []})
            entry["builds"].append(f"{package['platform']}/{package['version']} {package['build']}")
    return sorted(found.values(), key=lambda w: (w["package"], w["rule"], w["message"]))


def _log(lines: list[str]) -> list[str]:
    """Log lines as a Markdown code block."""
    plain = (re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", str(line)).replace("`", "'") for line in lines[-MAX_LOG_LINES:])
    return ["```text", *("".join(c if c.isprintable() else " " for c in line)[:200] for line in plain), "```"]


def _where(build: dict) -> str:
    return _code(", ".join(filter(None, [build["where"], build.get("flavor"), build.get("machine")])))


def _more(shown: int, count: int) -> list[str]:
    return [f"- and {count - shown} more"] if count > shown else []


def markdown(result: dict) -> list[str]:
    """The report (what `api.report` returns) as Markdown, the important things first."""
    builds, packages = result["builds"], result["packages"]
    if not builds and not packages:
        return ["No packages were built."]
    failed = [b for b in builds if b["status"] == "failed"]
    skipped = [b for b in builds if b["status"] in ("skipped", "not run")]
    done = len(builds) - len(failed) - len(skipped)
    lines = []
    if builds:
        lines += [f"**{done} recipe build(s) passed, {len(failed)} failed, {len(skipped)} not run; {len(result['warnings'])} warning(s)**", ""]
    if failed:
        lines += ["#### Failed", ""]
        # A recipe mostly fails in every job for the same reason: one log for all of them.
        recipes = {}
        for build in failed:
            recipes.setdefault(build["recipe"], []).append(build)
        for i, same in enumerate(list(recipes.values())[:MAX_BUILDS]):
            lines += [f"- {_where(b)}" for b in same[:MAX_LOGS]] + _more(MAX_LOGS, len(same))
            if i < MAX_LOGS:
                problems = [f"- {_code(p['package'])}: {_code(p['message'])}" for p in same[0].get("problems") or []]
                lines += problems[:MAX_LOGS] + [""]
                if same[0].get("log_tail"):
                    lines += ["<details><summary>End of the first log</summary>", "", *_log(same[0]["log_tail"]), "", "</details>", ""]
        lines += _more(MAX_BUILDS, len(recipes)) + [""]
    if skipped:
        lines += ["#### Not run, because another build failed", ""]
        lines += [f"- {_where(b)}" for b in skipped[:MAX_BUILDS]] + _more(MAX_BUILDS, len(skipped)) + [""]
    if result["warnings"]:
        lines += ["#### Worth a look", ""]
        for w in result["warnings"][:MAX_WARNINGS]:
            lines.append(f"- {_code(w['package'])}: {_code(w['message'], more='<>*|~^')} ({len(w['builds'])} package file(s))")
        lines += _more(MAX_WARNINGS, len(result["warnings"])) + [""]
    if timed := sorted((b for b in builds if b.get("seconds") is not None), key=lambda b: -b["seconds"]):
        lines += ["<details><summary>Build times</summary>", ""]
        lines += [f"- {b['seconds'] / 60:.1f} min: {_where(b)}" for b in timed[:MAX_BUILDS]] + _more(MAX_BUILDS, len(timed)) + ["", "</details>", ""]
    if packages:
        total = sum(p["size"] for p in packages)
        lines += [f"<details><summary>Package sizes ({len(packages)} package file(s), {_human(total)})</summary>", ""]
        room = MAX_MARKDOWN - sum(len(line) + 1 for line in lines)
        lines += table(result, markdown=True, limit=room) + ["", "</details>"]
    return lines
