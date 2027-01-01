"""The emforge command line. Run `emforge --help` for the reference.

Every command calls the function of the same name in `emforge.api` and
prints what it returns; nothing else happens here.
"""

import json as jsonlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from cyclopts import App, Parameter

from . import Error, api
from .report import markdown as report_markdown
from .sizes import table

app = App(name="emforge", help="Tooling for emscripten-forge. Run it inside a recipes repo.")


def main():
    try:
        app()
    except Error as error:
        raise SystemExit(str(error))


@Parameter(name="*")
@dataclass
class Common:
    config: Path = Path("emforge.toml")
    "Config file of the recipes repo."

    json: bool = False
    "Print the result as JSON on stdout."

    dry_run: bool = False
    "Do everything except the steps that change something; print those instead."


def _emit(common: Common, data, lines) -> None:
    if common.json:
        print(jsonlib.dumps(data, indent=2))
    else:
        for line in lines:
            print(line)


@app.command(name="list")
def list_(*names: str, platform: str | None = None, common: Common = Common()):
    """List every package the recipes produce.

    Parameters
    ----------
    names
        Only these packages: package names, or folders with recipes.
    platform
        Of the wasm packages, list only those for this platform, e.g.
        emscripten-wasm32 (default: wasm32 and wasm64). The native packages
        (compilers and tools) are always listed.
    """
    outputs = api.list_packages(*names, platform=platform, config=common.config)
    root = common.config.resolve().parent
    _emit(
        common,
        outputs,
        [f"{o['name']} {o['version']} {o['build_string']} {o['platform']} {os.path.relpath(o['recipe_dir'], root)}" for o in outputs],
    )


@app.command
def status(*names: str, platform: str | None = None, common: Common = Common()):
    """Show which of the packages the recipes produce are on the channel.

    Nothing is remembered: the recipes are rendered and the channel is asked
    for every package file. Prints the count per platform and per variant
    value (the progress of a migration), then every missing package file.

    Parameters
    ----------
    names
        Only these packages: package names, or folders with recipes.
    platform
        Of the wasm packages, only those for this platform, e.g.
        emscripten-wasm32 (default: wasm32 and wasm64).
    """
    result = api.status(*names, platform=platform, config=common.config)
    lines = [f"channel: {result['channel']}"]
    for key, counts in result["summary"].items():
        lines += [f"{key}:"] + [f"  {value}: {present} of {total}" for value, (present, total) in counts.items()]
    missing = [p for p in result["packages"] if not p["on_channel"]]
    lines += [f"missing: {len(missing)} of {len(result['packages'])}"]
    lines += [f"  {p['platform']}/{p['name']}-{p['version']}-{p['build_string']}.conda" for p in missing]
    _emit(common, result, lines)


@app.command
def dependents(*names: str, platform: str | None = None, common: Common = Common()):
    """List every package that directly or indirectly needs NAMES, in build order.

    This is the set to rebuild after NAMES changed in an incompatible way.
    A name is a package name or a folder with recipes.
    """
    ordered = api.dependents(*names, platform=platform, config=common.config)
    _emit(common, ordered, ordered)


@app.command
def pin(*names: str, common: Common = Common()):
    """Write pins into the variant file: for every wasm package without one, or new ones for NAMES.

    Without NAMES each wasm package that has no pin gets one for the newest
    version we build, as wide as its major version (`1.*`; `0.3.*` for 0.x;
    `*` if the version is not a number). Make it stricter by hand where a
    minor version breaks compatibility.

    With NAMES (package names, or folders with recipes) their pins move to the
    newest version we build and keep their width (`1.6.*` -> `1.7.*`). What is
    built with them is then missing on the channel: `emforge migrate` rebuilds
    it. Only a pin written in one line (`name: [1.*]`) is changed.

    The pins are written to the pins file (`pins` in emforge.toml), without
    one to the variant file. Only that file is changed; nothing is committed. With --dry-run nothing is
    changed: it shows the pins it would write.
    """
    changes = api.pin(*names, config=common.config, dry_run=common.dry_run)
    lines = [f"{c['package']}: {c['old'] or 'no pin'} -> {c['new']}" for c in changes]
    _emit(common, changes, lines or ["no pin to change"])


@app.command
def licenses(*names: str, platform: str | None = None, common: Common = Common()):
    """Show the licenses of the code inside NAMES (default: every package that has some).

    The code of a static or header-only package (the lists `static` and
    `header_only` of emforge.toml) ends up inside what is built with it,
    directly or through other such packages. Printed are the packages to look
    at: those with a library inside whose copyleft license (LGPL < GPL < AGPL)
    is stronger than what the package names as its own license. `--json` has
    every package with its `license`, what is `linked` into it and the `flags`.
    A hint for a person: only the names of the licenses are compared. A name is
    a package name or a folder with recipes.
    """
    found = api.licenses(*names, platform=platform, config=common.config)
    lines = [f"{e['package']} ({e['license']}): " + ", ".join(f"{n} ({e['linked'][n]})" for n in e["flags"]) for e in found if e["flags"]]
    _emit(common, found, lines + [f"{len(lines)} of {len(found)} package(s) with linked code to look at"])


@app.command
def order(*names: str, platform: str | None = None, common: Common = Common()):
    """Print NAMES (default: all packages) in the order they have to be built.

    A name is a package name or a folder with recipes.
    """
    ordered = api.order(*names, platform=platform, config=common.config)
    _emit(common, ordered, ordered)


@app.command
def build(
    *names: str,
    since: str | None = None,
    with_dependents: bool = False,
    platform: str | None = None,
    flavor: str | None = None,
    variant: list[str] = [],
    missing: bool = False,
    keep_going: bool = False,
    extra: Annotated[list[str], Parameter(name="--extra", allow_leading_hyphen=True)] = [],
    upload: list[str] = [],
    attestation: bool = False,
    reuse: str | None = None,
    common: Common = Common(),
):
    """Build packages in dependency order; exits with code 1 if a build failed.

    Parameters
    ----------
    names
        Packages to build: package names, or folders with recipes (every
        recipe in the folder), e.g. recipes/recipes_wasm/numpy.
    since
        Also build every package whose recipe changed between this git ref and HEAD.
        After those, unless --upload or --missing is given, the recipes of the
        packages that a changed recipe lists in `extra: test-with`: only as a
        test, their packages go to output/test-with.
    with_dependents
        Also build everything that needs the selected packages.
    platform
        Build the wasm packages for this platform only, e.g. emscripten-wasm32
        (default: wasm32 and wasm64). `native`: build no wasm packages, only
        the native ones (compilers and tools).
    flavor
        Build the wasm packages without threads (emscripten) or with threads
        (emscripten-mt) only (default: both). For CI jobs that share the work,
        one per platform and flavor and one with --platform native: a package
        without a flavor, noarch or native, belongs to one of them; the others
        build it only if they need it and do not upload it.
    variant
        Build the wasm packages with this value of a key of the variant file
        only, e.g. python=3.14 or r_base=4.5; repeat for several keys. To try
        one build: --platform emscripten-wasm32 --flavor emscripten-mt
        --variant python=3.14.
    missing
        Only build the recipes with a package that is not on the channel (what
        `emforge status` lists as missing): of NAMES, or of all recipes.
        rattler-build builds every variant of a recipe, so use it with
        --extra=--skip-existing=all to skip the variants that are there.
        With --dry-run: the recipes it would build and their missing packages.
    keep_going
        After a failed build, still build the recipes that do not need it
        (default: stop at the first failure).
    extra
        Extra argument passed to rattler-build; repeat for several.
    upload
        Upload the packages of each recipe as soon as it is built, after the
        checks of `verify`: `all`, or the platform folders to upload, e.g.
        osx-arm64; repeat for several. A package with a problem is not
        uploaded and its build counts as failed.
    attestation
        With --upload: generate a sigstore attestation; only works in CI with
        trusted publishing.
    reuse
        With --since: the file name of the workflow that tests pull requests,
        e.g. test-recipes.yaml. A recipe is not built again if that workflow
        built its packages for a pull request (not from a fork) merged since
        then: they must have the file names the recipe renders to now and
        GitHub's attestation that a run of that workflow in this repo built
        them. They are checked and uploaded like packages built here.
    """
    result = api.build(
        upload=upload,
        attestation=attestation,
        reuse=reuse,
        *names,
        since=since,
        with_dependents=with_dependents,
        platform=platform,
        flavor=flavor,
        variant=variant,
        missing=missing,
        keep_going=keep_going,
        extra=extra,
        config=common.config,
        dry_run=common.dry_run,
    )
    lines = []
    for b in result["builds"]:
        line = f"{b['status']}: {b['where']}"
        if "log" in b:
            line += f", {b['seconds']} s, {len(b['packages'])} package(s), log: {b['log']}"
        if "uploaded" in b:
            line += f", uploaded: {len(b['uploaded'])}"
        lines.append(line)
        lines += [f"  missing: {p}" for p in b.get("missing", [])]
        lines += [f"  {p['package']}: [{p['rule']}] {p['message']}" for p in b.get("problems", [])]
    _emit(common, result, lines or ["nothing to build"])
    if result["failed"]:
        raise SystemExit(1)


@app.command
def bump(*names: str, pull_requests: bool = False, limit: int | None = None, group_wave: int = 10, common: Common = Common()):
    """Update recipes to the newest released version of their source.

    Looks the version up at PyPI, npm, CRAN, ftp.gnu.org or in the tags of the
    source's git repository (else it asks for the file of the next versions), then
    changes version, checksum and build number in the recipe. Only the files are changed; nothing is committed or built.
    With --dry-run nothing is changed: it shows what is out of date.

    A recipe says what it allows in its `extra` section:
    `version-updates: {allow: minor, reason: ...}` with major (default),
    minor, patch, none, or a limit such as "<5". Prereleases are never taken.
    An R package from CRAN only goes to versions conda-forge has natively
    (`waiting` if there is no newer one); `conda-forge: false` turns this off,
    `true` turns it on for any other package.

    The recipe's patches are tried on the new source; those that do not apply
    are listed (and named in the pull request), the recipe is updated anyway.

    Recipes with the same `version-updates: {group: <name>}` belong together:
    if one cannot be updated, none is (`blocked`, with the reason), and those
    that have the same version now must also get the same new one. A large
    group is updated in waves, in build order: the next wave starts when the
    packages of the one before are on the channel, the rest is `waiting`.
    Until the last wave is published the channel has the group in both
    versions.

    Parameters
    ----------
    names
        Only these: package names, or folders with recipes (default: all).
        One recipe of a group stands for the whole group.
    pull_requests
        Open one pull request per recipe, from a branch
        bump/<package>-<version>, instead of changing the files here. It gets
        the label `automerge` (the repo must have it; see `emforge automerge`)
        unless a patch does not apply or could not be tried. A version newer
        than the package's pin in the variant file is named in the text. Needs
        `gh` and the default branch checked out without changes. A version
        that has a pull request already, also a merged or closed one, is
        skipped. Exits with code 1 if one cannot be opened. A group gets one
        per wave (bump/<group>-<version>-<hash of the wave>), one at a time.
    limit
        Update (or open pull requests for) at most this many recipes; a
        wave of a group counts as one.
    group_wave
        At most this many recipes of a group in one wave.
    """
    results = api.bump(*names, pull_requests=pull_requests, limit=limit, group_wave=group_wave, config=common.config, dry_run=common.dry_run)
    lines = []
    for r in results:
        if r["status"] != "up to date":
            versions = f" {r['current']} -> {r.get('version') or r['latest']}" if "latest" in r else ""
            versions += " (found by probing)" if versions and "found_by" in r else ""
            lines.append(f"{r['status']}: {r['recipe']}{versions}" + (f" ({r['reason']})" if "reason" in r else ""))
            lines += [f"  does not apply: {patch}" for patch in r.get("patches_failed", [])]
            lines += [f"  patches not tried: {r['patches_unchecked']}"] if "patches_unchecked" in r else []
    _emit(common, results, lines + [f"{sum(r['status'] == 'up to date' for r in results)} recipe(s) are up to date"])
    if any(r["status"] == "failed" for r in results):
        raise SystemExit(1)


@app.command
def migrate(*names: str, pull_requests: bool = False, limit: int = 10, max_missing: int = 200, common: Common = Common()):
    """Rebuild what the channel is missing after a pin in the variant file changed.

    Renders all recipes and asks the channel for every package file. Lists the
    recipes with missing packages, in build order: `ready`, or `waiting`
    for packages that are not on the channel or for an open version update of
    the recipe. Of the native packages it only knows those for the platform it
    runs on. Run it again after each publish until nothing is missing.

    A migration file rebuilds what a pin does not reach: `migrations/<any
    name>.yaml` with the lines `package: <name>` and `date: <YYYY-MM-DD, or
    with a time; UTC>`. A package on the channel counts as missing if it was
    built before that date and has the code of the named package inside: it
    needs it (build, host or run), or needs a static or header-only package
    (the lists of emforge.toml) that does, through any number of those. Add
    one after changing a package without a new version (a patch, other
    flags), or after a new pin, which alone only reaches what names the
    package. `blocked` recipes require a version the package no longer has;
    they are not rebuilt. When nothing is left the file is `finished`.

    Also lists the pins that are behind: a newer version of the package is
    built than its pin takes (`waiting` until it is on the channel).

    Parameters
    ----------
    names
        Only these: package names, or folders with recipes (default: all).
    pull_requests
        Open one pull request per ready recipe that raises its build number,
        with the labels `migration` and `automerge` (the repo must have them), from a branch
        migrate/<package>-<hash of version and variants>. A branch that has
        one already, also a merged or closed one, is skipped. Closes the ones of `bot`
        (emforge.toml) that are not needed any more. Needs `gh` and the
        default branch checked out without changes, with its history.
        `emforge automerge` merges them when they are green. Those of native recipes
        are only opened and closed on Linux.
        Also open one that deletes each finished migration file, and one
        per recipe with pins that are behind (branch pin/<package>-<hash>):
        it moves the pins and adds the migration files, and a person merges
        it (label `automerge` only if nothing else is built with the
        package; closing it declines that pin).
    limit
        Open at most this many pull requests.
    max_missing
        Stop with an error if more recipes than this have missing packages.
    """
    result = api.migrate(*names, pull_requests=pull_requests, limit=limit, max_missing=max_missing, config=common.config, dry_run=common.dry_run)
    lines = [f"{r['status']}: {r['recipe']}, {len(r['missing'])} missing" + (f" ({r.get('reason') or r.get('title')})" if r.keys() & {"reason", "title"} else "") for r in result["recipes"]]
    lines += [f"{'would close' if common.dry_run else 'closed'}: #{p['number']} {p['title']}" for p in result["closed"]]
    for m in result["migrations"]:
        lines.append(f"migration {m['file']} ({m['package']}, {m['date']}): {m['status']}, {len(m['stale'])} recipe(s) left" + (f" ({m['reason']})" if "reason" in m else ""))
        lines += [f"  blocked: {b['recipe']} requires {b['requires']}" for b in m["blocked"]]
    for p in result["pins"]:
        lines.append(f"pin {p['package']} {p['old']} -> {p['new']}: {p.get('status', 'behind')}" + (f" ({p['reason']})" if "reason" in p else ""))
    _emit(common, result, lines or ["nothing is missing"])
    if any(r["status"] == "failed" for r in result["recipes"] + result["migrations"]):
        raise SystemExit(1)


@app.command
def automerge(*, limit: int = 10, common: Common = Common()):
    """Merge the open pull requests with the label `automerge` that are green.

    `bump` and `migrate --pull-requests` set the label (`bump` not if a person
    has to look at it); set it by hand on any other. Oldest first, each becomes one
    commit. One is merged if it is no draft, not from a fork and has no
    conflict; all its checks succeeded, with one for each wasm platform; and
    what it needs is on the channel and not changed by another one with the
    label. One that the account `bot` in emforge.toml opened also waits if
    another recipe does not allow the new version. Those that wait are listed
    with the reason. Remove the label to keep one from being merged. Needs
    `gh` and the default branch checked out without changes. Exits with code
    1 if GitHub refused a merge.

    Parameters
    ----------
    limit
        Merge at most this many.
    """
    result = api.automerge(limit=limit, config=common.config, dry_run=common.dry_run)
    lines = [f"{'would merge' if common.dry_run else 'merged'}: #{p['number']} {p['title']}" for p in result["merged"]]
    lines += [f"{'failed' if 'failed' in p else 'waiting'}: #{p['number']} {p['title']} ({p['reason']})" for p in result["waiting"]]
    _emit(common, result, lines or ["no open pull request has the label automerge"])
    if any("failed" in p for p in result["waiting"]):
        raise SystemExit(1)


@app.command
def rerun(*workflows: str, hours: int = 24, attempts: int = 10, common: Common = Common()):
    """Run again the jobs that failed only because GitHub had no machine for them.

    GitHub drops a job that waited 15 minutes for a Mac runner. Of the failed
    runs of the given workflows, those are started again whose failed jobs
    all never got a machine. A run is left alone if nobody waits for it any
    more (its pull request is closed or has a newer commit; for other runs:
    its branch has a newer commit), if another of its jobs really failed, or
    after `--attempts` tries. Needs `gh`.

    Parameters
    ----------
    workflows
        File names of workflows, e.g. test-recipes.yaml.
    hours
        Only runs started in the last this many hours.
    attempts
        Give up on a run after this many tries.
    """
    result = api.rerun(*workflows, hours=hours, attempts=attempts, config=common.config, dry_run=common.dry_run)
    lines = [f"{'would run again' if common.dry_run else 'running again'}: {r['workflow']} {r['run']} on {r['branch']} ({', '.join(r['jobs'])})" for r in result["rerun"]]
    lines += [f"left: {r['workflow']} {r['run']} on {r['branch']} ({r['reason']})" for r in result["left"]]
    _emit(common, result, lines or ["no run has a job that got no machine"])


@app.command
def waiting(number: int, common: Common = Common()):
    """Say whether a pull request waits for another one.

    A pull request waits if a line of its description or of a comment says
    `@<bot> wait for #85` (several numbers are possible; `bot` is the account
    in emforge.toml). Only lines of people with write access and of the bot
    count; delete the line to end the wait. #85 is ready when it is merged.
    With `@<bot> wait for publish of #85` also the packages of the recipes
    it changed must be in the index of the channel (needed if this pull
    request is built with them). Exits with code 1 while something is not ready: the job `wait`
    of the test workflow runs this, so a waiting pull request builds nothing
    and is not merged. It also sets the label `waiting-for-pr` on the pull
    request while it waits and takes it off when it does not (the label must
    exist). Run it on the default branch. Needs `gh`.

    Parameters
    ----------
    number
        The number of the pull request.
    """
    result = api.waiting(number, config=common.config, dry_run=common.dry_run)
    _emit(common, result, [f"waits: {reason}" for reason in result["reasons"]] or ["nothing to wait for"])
    if result["reasons"]:
        raise SystemExit(1)


@app.command
def wake(common: Common = Common()):
    """Start the checks of the pull requests that need not wait any more.

    Looks at the open pull requests whose newest commit has the failed check
    `wait` (see `emforge waiting --help`). If all that one waits for is ready,
    or the line is gone, the default branch is merged into its branch, which
    starts its checks; the others are listed with the reasons. Needs `gh`
    with a token whose pushes start workflows, and the default branch checked
    out without changes.
    """
    result = api.wake(config=common.config, dry_run=common.dry_run)
    lines = [f"{'would start' if common.dry_run else 'started'}: #{p['number']} {p['title']}" for p in result["started"]]
    lines += [f"waiting: #{p['number']} {p['title']} ({'; '.join(p['reasons'])})" for p in result["waiting"]]
    _emit(common, result, lines or ["no pull request waits"])


@app.command
def lint(*, platform: str | None = None, common: Common = Common()):
    """Check all recipes against the repo rules; exits with code 1 if a rule is broken."""
    problems = api.lint(platform, config=common.config)
    lines = [f"{p['recipe_dir']}: [{p['rule']}] {p['message']}" for p in problems]
    _emit(common, problems, lines or ["no problems found"])
    if problems:
        raise SystemExit(1)


@app.command
def verify(common: Common = Common()):
    """Check the built packages in the output folder; exits with code 1 if a rule is broken.

    Do build string and dependencies say what a package was built against
    (emscripten ABI and flavor, Python version)? Is a package with static
    libraries named `-static`, and are it and the header-only packages in
    the lists `static` and `header_only` of emforge.toml, with their license
    in share/licenses/<name>? Run it after `build` and before `upload`.
    """
    result = api.verify(config=common.config)
    lines = [f"{p['package']}: [{p['rule']}] {p['message']}" for p in result["problems"]]
    _emit(common, result["problems"], lines or [f"no problems found in {result['packages']} package(s)"])
    if result["problems"]:
        raise SystemExit(1)


port_app = App(name="port", help="Carry recipes and later fixes over from the old recipes repo.")
app.command(port_app)


@port_app.command(name="add")
def port_add(source: str, *, to: str | None = None, ref: str | None = None, common: Common = Common()):
    """Copy a recipe folder from the old repo and record where it came from.

    Ad-hoc fixes for old recipes are applied to the copy (e.g. `python` is
    added next to `python-dev` in host); each one that applied is printed.

    Parameters
    ----------
    source
        Recipe folder in the old repo, e.g. recipes/recipes_wasm/numpy.
    to
        Folder in this repo; default is the same path as in the old repo.
    ref
        Git ref of the old repo to copy from, e.g. the branch of an open pull
        request; default is the ref in emforge.toml.
    """
    result = api.port_add(source, to, ref=ref, config=common.config, dry_run=common.dry_run)
    verb = "would copy" if common.dry_run else "copied"
    lines = [f"{verb} {len(result['files'])} file(s) from {result['source']} to {result['dest']}"]
    _emit(common, result, lines + [f"  fixed: {reason}" for reason in result["fixed"]])


@port_app.command(name="status")
def port_status(*, easy: bool = False, common: Common = Common()):
    """Show ported recipes that changed in the old repo, and old recipes not ported yet.

    Parameters
    ----------
    easy
        Also rank the old recipes not ported yet, each with its reasons:
        ready ones (everything of ours it needs is ported; else what it
        needs) first, then those with tests (generic-testing counts), then
        easiest first by compiled code, Fortran, Rust, patches,
        length of the build scripts, number of outputs. Renders all recipes.
    """
    result = api.port_status(easy=easy, config=common.config)
    lines = []
    for r in result.get("easy", []):
        why = ", ".join(r["reasons"]) if r["ready"] else "needs " + ", ".join(r["needs"]) if r["needs"] else r["reasons"][0]
        lines.append(f"{'ready' if r['ready'] else 'blocked':7} {r['score']:4} {r['recipe']}: {why}")
    if "easy" in result:
        ready = sum(r["ready"] for r in result["easy"])
        lines.append(f"{ready} ready, {len(result['easy']) - ready} blocked")
    lines += [f"changed in the old repo: {dest}" for dest in result["changed"]]
    lines += [f"ported from a commit the old repo does not have (not compared): {dest}" for dest in result["unknown"]]
    lines.append(f"{result['up_to_date']} ported recipe(s) up to date, {len(result['unported'])} not ported yet")
    if result["changed"]:
        lines.append("next: emforge port update --all")
    _emit(common, result, lines)


@port_app.command(name="update")
def port_update(*recipes: str, all: bool = False, ref: str | None = None, common: Common = Common()):
    """Merge what changed in the old repo into ported recipes; changes made here are kept.

    Files that cannot be merged cleanly get conflict markers and are reported;
    the command then exits with code 1.

    Parameters
    ----------
    recipes
        Ported recipe folders in this repo.
    all
        Update every ported recipe that changed in the old repo.
    ref
        Git ref of the old repo to merge from, e.g. the branch of an open pull
        request; default is the ref in emforge.toml.
    """
    results = api.port_update(*recipes, all=all, ref=ref, config=common.config, dry_run=common.dry_run)
    lines = []
    for result in results:
        lines.append(f"{result['dest']}: {len(result['applied'])} file(s) merged, {len(result['conflicts'])} conflict(s)")
        lines += [f"  conflict: {result['dest']}/{rel}" for rel in result["conflicts"]]
    _emit(common, results, lines or ["nothing to update"])
    if any(result["conflicts"] for result in results):
        raise SystemExit(1)


@app.command(name="copy")
def copy_(
    *what: str,
    to: str,
    from_: Annotated[str | None, Parameter(name="--from")] = None,
    recipes: list[str] = [],
    platform: list[str] = [],
    common: Common = Common(),
):
    """Copy package files from one prefix.dev channel to another, without building them again.

    Each file the target does not have yet is downloaded, checked against the
    sha256 in the index of the source, and uploaded with the credentials
    `emforge upload` uses (they must be valid for the target channel). A file
    that fails does not stop the others. Exits with code 1 if a file failed or
    something asked for is not in the source.

    The copies have no attestation: this run did not build them. Nothing is
    deleted from the source; to do that afterwards use `emforge delete` (these
    files) or `emforge prune-channel` (only replaced builds).

    Parameters
    ----------
    what
        Package names (all their builds), or files as
        <platform folder>/<file name>, e.g. noarch/foo-1.0-h123_0.conda.
    to
        Channel to copy to, e.g. emscripten-forge/my-channel. It has to exist.
    from_
        Channel to copy from; default is the upload channel in emforge.toml.
    recipes
        Also copy the packages of every recipe in this folder, e.g.
        recipes/recipes_native; repeat for several. Native packages are copied
        for every native platform and noarch, wasm packages of the same name
        are not. Of the native recipes only what they produce on the machine
        this runs on is known: a package that exists on another platform only
        has to be named.
    platform
        Look for package names only in this platform folder, e.g. linux-64;
        repeat for several (default: noarch and all wasm and native ones).
    """
    result = api.copy_packages(*what, to=to, source=from_, recipes=recipes, platforms=platform, config=common.config, dry_run=common.dry_run)
    verb = "would copy" if common.dry_run else "copied"
    lines = [f"{verb} {len(result['copied'])} package(s) from {result['from']} to {result['to']}; {len(result['existing'])} were already there"]
    lines += [f"  {p}" for p in result["copied"]]
    lines += [f"failed: {f['package']}: {f['error']}" for f in result["failed"]]
    lines += [f"missing: {w} is not in the index of {result['from']} (a new upload can take 30 minutes to get there)" for w in result["missing"]]
    _emit(common, result, lines)
    if result["failed"] or result["missing"]:
        raise SystemExit(1)


@app.command
def delete(*packages: str, common: Common = Common()):
    """Delete package files from the channel. This cannot be undone.

    Parameters
    ----------
    packages
        Files as <platform folder>/<file name>, e.g. noarch/foo-1.0-h123_0.conda.
    """
    result = api.delete(*packages, config=common.config, dry_run=common.dry_run)
    _emit(common, result, [f"{'would delete' if common.dry_run else 'deleted'} {len(packages)} package(s) from {result['channel']}"])


@app.command
def prune(*subdirs: str, common: Common = Common()):
    """Delete local packages the channel makes unneeded.

    A package file in the output folder goes when our channel has the same
    file, a newer build of the same variant, or a newer version. What is only
    local stays.

    Parameters
    ----------
    subdirs
        Only these platform folders, e.g. emscripten-wasm32; default is all.
    """
    result = api.prune(*subdirs, config=common.config, dry_run=common.dry_run)
    verb = "would delete" if common.dry_run else "deleted"
    lines = [f"{verb} {len(result['removed'])} local package(s); {result['kept']} kept"]
    _emit(common, result, lines + [f"  {Path(p).parent.name}/{Path(p).name}" for p in result["removed"]])


@app.command(name="prune-channel")
def prune_channel(*subdirs: str, name: list[str] | None = None, common: Common = Common()):
    """Delete the builds on the channel that a newer build replaces. This cannot be undone.

    Of each package, version and tag (the build string without hash and build
    number, e.g. py314) in a platform folder the highest build number stays. An
    older build stays if the highest exists in fewer variants (hashes) than it,
    or if a staying package pins it exactly. Try it with --dry-run first.

    Parameters
    ----------
    subdirs
        Only delete in these platform folders, e.g. emscripten-wasm32; default is all.
    name
        Only delete builds of this package; may be given more than once.
    """
    result = api.prune_channel(*subdirs, names=name, config=common.config, dry_run=common.dry_run)
    verb = "would delete" if common.dry_run else "deleted"
    lines = [f"{verb} {len(result['deleted'])} package(s) from {result['channel']}; older builds kept: "
             f"{len(result['partial'])} because the newest is not built for all variants, "
             f"{len(result['required'])} because a package requires them"]
    lines += [f"  {p}" for p in result["deleted"]]
    lines += [f"  kept {p} (newest build not in all variants)" for p in result["partial"]]
    lines += [f"  kept {r['package']} (required by {r['by']})" for r in result["required"]]
    _emit(common, result, lines)


@app.command
def sizes(
    *subdirs: str,
    markdown: bool = False,
    max_download: int = 300,
    from_json: Annotated[list[Path], Parameter(consume_multiple=True)] = [],
    common: Common = Common(),
):
    """Show the sizes of the built packages, next to the builds on the channel they replace.

    For each package file in the output folder: the size of the .conda file
    and the extracted size (the files it installs, without the package's
    metadata), and both of the newest build of the same variant on the
    channel. If the channel cannot be read the sizes are shown without
    comparison. Run it after `build`.

    Parameters
    ----------
    subdirs
        Only these platform folders, e.g. emscripten-wasm32; default is all.
    markdown
        Print Markdown tables, e.g. for a comment on a pull request.
    max_download
        The old build is downloaded to measure its extracted size, unless its
        .conda file is larger than this many MB.
    from_json
        Look at no packages; merge these files, results of
        `emforge sizes --json` (one per machine), into one result.
    """
    result = api.sizes(*subdirs, max_download=max_download, from_json=from_json, config=common.config, dry_run=common.dry_run)
    _emit(common, result, table(result, markdown))


@app.command
def report(*files: str, common: Common = Common()):
    """Print a report on builds as Markdown, e.g. for a comment on a pull request.

    What failed (with the end of its log), what to look at in the packages
    (no or fewer compiled files, changed dependencies, a much larger or
    smaller file), build times and package sizes.

    Parameters
    ----------
    files
        Results of `emforge build --json` and `emforge sizes --json`, of any
        number of jobs, or of `emforge report --json`.
    """
    result = api.report(*files)
    _emit(common, result, report_markdown(result))


@app.command
def upload(*subdirs: str, attestation: bool = False, common: Common = Common()):
    """Upload the packages in the output folder to the channel.

    Parameters
    ----------
    subdirs
        Only upload these platform folders, e.g. osx-arm64; default is all.
    attestation
        Generate a sigstore attestation; only works in CI with trusted publishing.
    """
    result = api.upload(*subdirs, attestation=attestation, config=common.config, dry_run=common.dry_run)
    verb = "would upload" if common.dry_run else "uploaded"
    lines = [f"{verb} {len(result['packages'])} package(s) to {result['channel']}; {len(result['existing'])} were already there"]
    _emit(common, result, lines + [f"  {Path(p).parent.name}/{Path(p).name}" for p in result["packages"]])
