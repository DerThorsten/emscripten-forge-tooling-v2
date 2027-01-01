# emscripten-forge tooling (v2)

The `emforge` Python package and CLI that builds, tests, uploads, ports and
migrates emscripten-forge packages. Recipes live in a different repo.

Status: early rewrite.

## The repos

- `emscripten-forge-tooling-v2` (this one): the `emforge` package. No recipes.
- `emscripten-forge-recipes-v2`: recipes, `emforge.toml` (channels and the
  other config), `variant.yaml`, `pins.yaml`, migration files
  (`migrations/`), `ported/`, `notes/`, CI workflows, the website (`docs/`).

The old monorepo `emscripten-forge/recipes` (tooling in `emci/`) is the thing
being replaced. Fixes are still carried over from it with `emforge port`.

## Design rules

- Keep it simple. Less code is better.
- Logic lives in `emforge`; CI workflows only call `pixi run emforge ...`.
  Nothing may depend on GitHub except `emforge/github.py` and the identity
  in `emforge/prefix.py`.
- Do not reimplement what rattler-build / py-rattler already do (rendering,
  variants, run exports, solving). Call them.
- A recipe is identified by its rendered package name, never by its folder name.
  Recipes may be nested at any depth. Where a command takes package names
  (`list`, `status`, `build`, `order`, `dependents`, `pin`, `licenses`,
  `bump`, `migrate`) it also takes folders: a folder
  stands for the packages of every recipe in it. It is turned into package
  names first; nothing after that knows about folders.
- The dependency graph is built from rendered and solved recipes, with the same
  channel order as the build. Never from parsing raw `recipe.yaml`.
- The channel, the variant file and the pins file are config values passed
  in (`emforge.toml`), never hardcoded.
- No state. emforge keeps no file that says what was built, is in progress or
  is done: such a file can be wrong. What exists is asked from the channel
  (per package file, not its index), what should exist is rendered from the
  recipes, and the difference is what is left to do.
  A migration (`migrate`) is therefore not a thing of its own: it is a change
  to the pins (`pins.yaml`, or `variant.yaml` without a pins file: a library's
  new pin replaces the old one), followed by
  building what is missing; its progress is that same difference. A migration
  file (`migrations/*.yaml`: a package and a date) is not state either: it is
  a rule, "what has this package's code inside and was built before this date
  is missing", and what is left of it is read from the build times on the
  channel. The one thing the
  channel cannot say is that a build was tried and failed; that is to be
  remembered outside the repos (a tracking issue), not in a state file.

## CLI rules (so agents can use it)

- Every command is one plain, non-interactive call.
- Every command has `--json` and `--dry-run`.
- All outside effects (git branch, commit, push, PR, comment, upload) go through
  one adapter. `--dry-run` swaps it for one that only records and prints what
  would happen; all logic before it runs for real. Tests use the same recorder,
  so every change is testable before it is merged.
- Exit code 0 means success; error messages name the next command to run.
- `emforge --help` is the reference. Do not document commands by hand elsewhere.
- Every command is a function in `emforge/api.py` first; the command only
  calls it. A new command starts there.

## Working here

- Build system is pixi. Run everything as `pixi run <task>`.
- CLI framework is cyclopts.
- Update this file in the same commit as the code it describes.

## What exists

Commands: `list`, `status`, `dependents`, `order`, `build`, `verify`, `sizes`, `report`, `upload`, `prune`, `prune-channel`, `delete`, `copy`, `lint`, `licenses`, `pin`, `bump`, `migrate`, `automerge`, `rerun`, `waiting`, `wake`,
`port add`, `port status`, `port update`.

- `pin` writes pins into the pins file (`pins` of emforge.toml; without it
  the variant file). Without names: one for every wasm
  package that has none, for the newest version we build, as wide as the
  major version (`0.3.*` for 0.x, `*` if the version is not a number); a
  stricter width is set by hand. With names: their pins move to the newest
  version we build and keep their width, which starts a migration (what is
  built with them is then missing on the channel). It only changes one-line
  pins (`name: [1.*]`) and only the file in the working tree.

- Licenses of linked code. The code of a static or header-only package (the
  lists `static` and `header_only` of emforge.toml) is inside what is built
  with it, so its license goes along: such a package installs its license
  files into `share/licenses/<name>/` (`verify`: `license-installed`), and a
  package with one of them in `host` has `${{ PREFIX }}/share/licenses/*/*`
  in its `license_file` (`lint`: `license`), which rattler-build copies into
  `info/licenses/<name>/` of the built package. That takes every license in
  the host environment, also of a library that is not linked; and the build
  fails if there is none (a static package built before this rule).
  `licenses` shows, from the rendered recipes, what is linked into each
  package (through any number of listed packages) and flags a linked license
  with a stronger copyleft (LGPL < GPL < AGPL; of `A OR B` the weaker) than
  the package names itself. It compares names only and always exits with 0.

- `port add` applies the ad-hoc fixes in `FIXES` of
  `emforge/port.py` to the copied `recipe.yaml` and reports each one that
  applied (`fixed`, a reason per fix). A fix is a function: recipe.yaml text
  in, (new text, reason) or None out; adding one is that function, its entry
  in the list and a test. The first: `python` is added before a plain
  `- python-dev` in a `host:` list without `python` (the variant file pins
  `python`; without it host gets the newest Python and the build fails with
  "Version mismatch: host=3.15, build=3.14"). The second: a plain
  `- python` in a `build:` list becomes `- python >=3.12` when no host list
  has python or python-dev and cross-python is not used (Python only as a
  build tool; a dependency without a version that is a variant-file key is
  a variant, so the recipe would be built once per Python with py3xx in the
  build string). The third: `- python >=X` in a `host:` list becomes
  `- python` (with a version it is no variant either, so host and build
  Python differ). `port status --easy`: a recipe is also not ready if a
  host or run dependency of a target-platform package that no recipe of
  ours produces does not solve (py-rattler, channel order of the build) for
  that platform and noarch (`unavailable`). `port update` merges 3-way, so
  a fix stays (as a local change).

- `build --missing`: only the recipe builds (recipe and platform) with a
  package that is not on our channel, asked as `status` does; of the named
  packages, or of all without names and `--since`. Each build lists its
  `missing` files. rattler-build builds every variant of a recipe, so it is
  meant to be used with `--extra=--skip-existing=all`. This is how an added
  value (a new Python) is built; for a changed pin see `migrate`.

- `bump` updates recipes to the newest released version of their source
  (version, checksums, build number back to 0), looked up at PyPI (only
  versions with an sdist; its new file name goes into the url), npm, CRAN,
  ftp.gnu.org (the listing of the folder) or in the tags of the source's git repository (read from the url; only tags
  that look like the one of the current version). Any other url: the next
  patch, minor and major versions are rendered into the recipe and asked for
  (at most 30 requests, one at a time per server), going on from the newest that is there. The result
  says `found_by: probing`; `up to date` then only means that none of the
  next versions is there, a skipped number hides what comes after it.
  `--dry-run` shows what is out of
  date. A recipe sets `extra: version-updates: {allow, reason, repo, conda-forge}`
  (`allow`: major (default), minor, patch, none, or a limit such as "<5";
  `repo`: where the tags are); the old `extra: skip-auto-updates: true`
  still opts out. Prereleases are never taken. It only changes files in the
  working tree. It does not change the pins (`migrate` does), and it
  cannot update a recipe whose version is computed or whose url needs more
  than the version (sqlite, python). `--limit N`: at most N recipes, the
  others are reported as `outdated`.
- `bump` tries the recipe's patches on the new source: rattler-build builds a
  recipe with nothing but the sources (in a temporary folder, also with
  `--dry-run`), so all kinds of sources and the strip level are as in the
  real build. `patches_failed` lists those that do not apply (each one is
  left out for the ones after it), `patches_unchecked` says why they could
  not be tried. The recipe is updated all the same; the pull request's text
  starts with these patches. Only the sources of the recipe's first output
  and platform are looked at.
- `bump` takes an R package (`r-*` with a CRAN source) only to a version that
  conda-forge has natively (linux-64 or noarch, asked per package at
  api.anaconda.org): it is cross built against that package and must have
  the same version. `waiting`: there is no newer one, the reason names both
  versions; if there is one but not CRAN's newest, that one is taken with the
  same reason. No limit if conda-forge does not have the package at all.
  `extra: version-updates: conda-forge: false` turns this off, `true` turns it
  on for another package. It does not look at which R versions the native
  package is built for.
- `extra: version-updates: group: <name>`: recipes that belong together
  (passagemath). Naming one in `bump` means all of them. If a member is
  neither outdated nor up to date (also with `allow: none`), the outdated ones
  are `blocked`; the reason names that member. Each member goes to its own
  newest version, but members that have the same version now must also get the
  same new one, else the group is blocked and the reason lists those that lag.
  A group whose members all have `allow: none` is never proposed; the group
  then only says what belongs together.
  A group is updated in waves (one pull request with 40 recipes does not build
  within the 6 hours of a CI job): the first `--group-wave N` (10) outdated
  recipes in build order, the others are `waiting`. What a wave needs of the
  group, for its tests too, is so in the same wave or in one before; recipes
  that need each other are in one wave, even if it gets larger. The next
  wave starts when every package of the members that are up to date is on the
  channel (asked per file, as `status` does) and no pull request of the group
  is open; nothing else is remembered. If a new source of a wave cannot be
  downloaded, the wave is `blocked`. A wave counts as one for `--limit`.
  While a group is being updated, the channel has its members in both
  versions: packages that pin each other exactly cannot all be installed
  together in the new version until the last wave is published.
- `bump --pull-requests` leaves the working tree alone and opens one pull
  request per outdated recipe instead: branch `bump/<name>-<version>` from
  the default branch (which must be checked out, without changes), one
  commit, `<name> <old> -> <new>`. `<name>` is the shortest package name of
  the recipe. Nothing is remembered: GitHub is asked for all pull requests,
  and a version whose branch has one, open, merged or closed (declined), is
  skipped with that reason; it does not count for `--limit`. The first git
  or GitHub error stops the run (status `failed`, exit code 1). A wave of a
  group gets one pull request with one commit: branch
  `bump/<group>-<version>-<hash of its members>` (without the version if they
  have several), `<group> <old> -> <new> (10 of 37 recipes)`. Closing it
  declines the wave, so the group stops there until a newer version.
  It gets the label `automerge`, unless a patch does not apply or could not
  be tried (its description then starts with `PATCHES_TO_FIX` of `api.py`):
  then a person looks at it and sets the label. A version newer than the
  package's pin is named in the description; the pin follows with `migrate`.
  Not done: rebuilding dependents, closing the
  pull request of a version when a newer one is proposed.
- `migrate` lists the recipes with packages that are not on the channel
  (asked per file, as `status` does; twice, so that a lost answer does not
  start a rebuild), in build order: `ready` or `waiting`. `--pull-requests` opens one pull request per ready recipe (at
  most `--limit`, 10; recipes that need each other share one) that raises the
  build number by 1: a file change, so CI builds and publishes it like any
  other, and the solver prefers the new build. All variants are rebuilt.
  - Migration files: `migrations/<any name>.yaml` with `package: <name>` and
    `date: <ISO date or time, UTC>` (read with a regular expression). A file
    on the channel that was built before the date (the `timestamp` in the
    channel's index; a file not in the index yet is new) counts as missing if
    its package is a consumer of the named one: `linked.consumers`, what needs
    it in build, host or run, and on through the consumers that are in
    `static` or `header_only` of emforge.toml, stopping at the first that is
    not (zlib-static -> libpng-static -> pillow, not matplotlib). The rest is
    as for a pin: build order, waiting, pull requests. The result has
    `migrations`: per file the recipes left (`stale`), the `blocked` ones
    (their own requirement does not take the newest version of the package;
    not rebuilt) and `status` running or finished. `--pull-requests` opens
    one that deletes a finished file (branch `migrate/done-<file>-<hash>`).
    The package of the file itself is not rebuilt: whoever changed it did.
  - Pins that are behind (`pins` in the result): a pin with one value that
    does not take the newest version we build. `waiting` until that version
    is on the channel (publish first). `--pull-requests` opens one pull
    request per recipe (branch `pin/<package>-<hash of the new pins>`) that
    moves its pins (as `pin` does) and adds `migrations/<package>.yaml` with
    the time of the run. A person merges it; it has the label `automerge`
    only if nothing else needs the packages. A closed one declines that pin.
    These are not counted in `--limit`, and not closed by the bot.
  - Branch `migrate/<name>-<hash>`. The hash is of versions, variants and the
    migration files it is rebuilt for, not
    of build numbers or of what is missing: one that was merged but not
    (fully) published is `skipped` with that reason, not opened again.
  - Native packages are only known for the platform it runs on, and render
    differently on each, so their pull requests are only opened and closed on
    Linux. It does not see that only an osx-arm64 package is missing. The
    raised number rebuilds both platforms.
  - The title names the pins that changed: the recipe is rendered with the
    variant file of the recipe's last commit (needs the git history). The
    JSON in the description is only information, nothing reads it.
  - A version update of the recipe wins: while one is open the recipe waits
    (and `automerge` takes the newer of two for one recipe).
  - Open migrations of `bot` that are not needed any more are closed: the
    packages are there, or the pin or version changed. Not because a version
    update is open: if that is declined, a closed migration would count as
    declined too.
- `rerun <workflow files>` starts again (`gh run rerun --failed`) the runs of
  the last `--hours` (24) whose failed jobs all never got a machine (no
  runner, no step: GitHub drops a job that waited 15 minutes for a Mac
  runner). Not if nobody waits for the run any more (pull request closed or
  with a newer commit; other events: the branch has a newer commit), if
  another job really failed, or after `--attempts` (10) tries.
- A pull request waits for another one if a line of its description or of
  a comment says `@<bot> wait for #85` (several numbers possible; only
  lines of people with write access and of the bot count; deleting the line
  ends the wait). #85 is ready when it is merged. With `wait for publish of
  #85` also the packages of the recipes it changed, as the default branch
  renders them, must be in the channel's index (the index, which lags: a
  build solves with it).
  - `waiting <number>` exits with 1 while something is not ready. The job
    `wait` of the test workflow runs it on the default branch, and the build
    jobs need that job: a waiting pull request builds nothing, and
    `automerge` does not merge it (the check failed). It also sets the
    label `waiting-for-pr` while the pull request waits and takes it off
    when it does not (so the waiting ones can be listed; the label is not
    read by anything).
  - `wake` merges the default branch into the branch of every open pull
    request whose newest commit has the failed check `wait` and that need
    not wait any more (`gh pr update-branch`; if the branch has all of it
    already, the run is started again). The new commit has no failed check,
    so nothing is kept to know what was started.
- `automerge` merges (squashed to one commit, at most `--limit`, 10) the
  open pull requests with the label `automerge` that are ready, and lists the
  others with the label as `waiting` with the first reason found. `bump` and
  `migrate` set the label; people set it on any other pull request, also on
  one of the bot they fixed.
  The rules (`_not_ready` in `api.py`):
  - no draft, no conflict, not from a fork (its owner could push after the
    label was set; to a branch here only people with write access can).
  - every check of the newest commit succeeded (or was skipped), and one
    succeeded per wasm platform (the platform is in its name). So a pull
    request that builds nothing is merged by hand.
  - what is installed to build and use it (`installed` in `graph.py`: direct
    needs and what those need at runtime, not for tests) is not changed by
    another open one with the label, and is on the channel in the
    version of the recipes here. Of two that need each other the older goes
    first. Its checks are not run again after that (they saw the old
    dependency): the publish run builds and tests it before the upload.
    A recipe that is not here yet is not in the graph: one that needs a new
    recipe of another pull request gets the label when that is published.
  - only if `bot` (emforge.toml) opened it: no recipe outside the pull
    request and its update group
    asks for a version (`specs` of an output) that the version now has and
    the new one has not; of two for the same recipe only the newer one.
  The commit that was looked at is the one merged (`--match-head-commit`).

- `[port] skip = ["recipes/recipes_wasm/foo"]` in emforge.toml: old recipes
  (their paths in the old repo) that are not wanted here. They are not
  listed as unported, so `port status` and the website leave them out.

- `port status --easy` renders the recipes here and the unported old ones
  (from an export of the old repo) and ranks the old ones: ready first (every package
  of ours it needs is produced by a recipe here; else `needs` names what
  only old recipes produce; one that does not render is blocked), then
  those whose packages all have tests (`own_tests`, generic-testing
  counts; reason "no tests" otherwise; these are often the easy ones, so
  they stay in), then by a score with one reason per rule (`_ease` in
  `api.py`): compiled code +3, Fortran +10, Rust +10, 2 per patch, 1 per 20 lines of
  `*.sh`/`*.bat`, 1 per extra output. Nothing is stored. "Ready" only
  looks at the recipes, not at whether their packages are on the channel.

- `status` renders the recipes, asks the channel for every package file and
  reports what is missing; it also counts per platform and per value of each
  variant-file key with more than one value (the progress of a migration).
  It only sees native packages for the platform it runs on (a Mac does not
  say whether the linux-64 compilers are there). It does not know about
  failed or running builds.

- `build` stops at the first failed recipe (what a merge should do). With
  `--keep-going` it still builds every recipe that does not need a failed
  package and exits with code 1 at the end (for pushes to a branch).
- `build`, before each recipe: if our channel (the first in `channels`)
  already has some of the recipe's packages but not all, those are copied
  into the output folder. Otherwise the output folder, first channel of a
  build with strict priority, would have the package in the newly built
  variants only and hide the others. `upload` therefore skips what the
  channel already has.
- `build --platform <wasm platform>`: a recipe with noarch packages only is
  built for one wasm platform and skips the others. A build for another
  platform still builds it (as the first platform does) when a selected
  package needs it, so both platforms of one change work alone; it does not
  upload it, the first platform's build does.
- `build --flavor emscripten` (no threads) or `emscripten-mt` (threads) sets
  `c_compiler` and `cxx_compiler` for the wasm recipes; native ones keep gcc
  or clang. It is for CI: one job per platform and flavor plus one with
  `--platform native`, at the same time. Each package file belongs to one
  job: native ones to the native job; others to the first job that makes the
  file (platforms as in `emforge.toml`, `emscripten` before `emscripten-mt`),
  so a package without a compiler goes with `emscripten`. A job builds a
  recipe that belongs to others only if a selected package needs it, and
  never uploads another job's file (also not one of a recipe it builds, such
  as the noarch `jax` next to the `jaxlib` of each flavor). A job has only its
  own flavor of what it built (what it copies from the channel is limited the
  same way), and that hides the other one on the channel: a test of a package
  that is built in both jobs must not name a flavor, then it runs with the one
  just built.
- `build --variant python=3.14` (repeatable) uses only this value of a key of
  the variant file for the wasm recipes; the beginning of the value is enough.
  `--flavor` is the same for the two compiler keys. Both are render arguments,
  so the plan, `--missing`, the copies from the channel and the uploads all
  see the same builds. For experiments: `build <recipe folder> --platform
  emscripten-wasm32 --flavor emscripten-mt --variant python=3.14`.
- `extra: test-with: [pyscipopt]` in a recipe: packages of other recipes that
  are built and tested when this recipe changes. `build --since` builds them
  after the changed recipes, against the packages just built; a failed one
  fails the build and its entry names who lists it (`test_with`). Not with
  `--upload` or `--missing`: a run that uploads (publish) builds what changed,
  one that does not is a check. So neither an option nor a workflow is needed
  for it. Their packages go to `output/test-with/`, a folder that `verify`,
  `sizes`, `upload` and the next build do not read. Lists are not followed
  further. A listed recipe is built in the variants of the job, by the job it
  belongs to (`--platform`, `--flavor`): a native recipe may list a wasm one,
  because the wasm jobs see changed native recipes too and build those that
  the listed one needs; `--platform native` leaves wasm ones out.
- `build` reports one entry per recipe build (`builds` in `--json`): status
  (built, reused, failed, skipped, not run), seconds, the packages it wrote, and its
  log file `output/logs/<recipe folder>-<platform>.log`; a failed one also
  has the last 50 lines of the log (`log_tail`). It names the `flavor` if one
  was given, a native one the `machine` (Linux, Darwin), so that `report` can tell
  jobs apart. The log is still shown, on stderr.
- `build --upload <platform folder or all>` checks (as `verify` does) and
  uploads the packages of each recipe as soon as it is built, so a long or
  failing build later in the run does not hold them back. A package with a
  problem is not uploaded and its build counts as failed.
- `build --since <ref> --reuse <workflow file>` does not build a recipe again
  (status `reused`) whose packages that workflow built when it tested a pull
  request merged since the ref. It downloads the artifacts `packages-*` of
  the last finished run on each such pull request (not from a fork; the run
  may have failed, e.g. a Mac job that got no machine: a job signs only when
  all it built passed, and only signed packages are taken) into
  `output/reuse` and takes a recipe's packages from there only if all that
  the channel lacks are there under the file names the recipe renders to
  now, each with GitHub's attestation that a run of that workflow in this
  repo built it (`gh attestation verify`; the workflow signs with
  `actions/attest-build-provenance`). They are then checked and uploaded
  like packages built here. prefix.dev only takes an attestation signed by
  the run that uploads, so `--attestation` makes that one as before: it says
  who published the file; who built it is what GitHub's attestation says.
  If nothing can be downloaded everything is built.
- `sizes` reports the size of each built package (not of those that a native
  recipe produces, also if they are noarch) and its extracted size: the
  regular files in the `pkg-` archive, so what it installs; not the metadata
  in `info-`. `old` is the build it replaces on our channel: same platform
  folder, name, tag (as `prune-channel` defines it, below) and ABI flavor
  (from the `emscripten-abi` pin: the build string has the flavor only in its
  hash); of those the highest version that is not above the package's own (so
  python 3.14 is not compared with 3.15), then the highest build number. A
  file with the same name but another content is an old build too (rebuilt
  without a new build number); the very same file (copied by `build`) is left
  out (`existing`). The extracted size of `old` needs a download, not done
  above `--max-download` MB. An unreadable index or a failed download is a
  note, not an error. Each package also has its 10 largest files (`largest`)
  and the summed size per file ending (`endings`); the tables show them for
  one build per package name (its variants differ little), in Markdown folded
  and only if the comment stays short enough.
  `--from-json a.json b.json` merges results of several
  machines. `--markdown` prints tables. The JSON may come from a pull request's
  own code (see `report`), so it is untrusted: every text in the Markdown
  goes through `_code` in `sizes.py`.
- `report a.json b.json` merges results of `build --json` and `sizes --json`
  of several jobs and prints one Markdown text: failed builds with the end of
  the log (one per recipe, it mostly fails everywhere for one reason), builds that were not run, warnings, build times, and the tables
  of `sizes`. The recipes repo posts it as a comment on a pull request
  (posting is done there, with `gh`, by a workflow with write access), so it
  must stay short: every list has a limit in `report.py`. The texts are
  untrusted: they go through `_code` or, for logs, `_log`. With `--json` the
  merged data, which it can read again. The warnings (same message for
  several variants: one entry) are information, nothing fails because of
  them: `not-compiled` (the package has the ABI pin of a compiler but no
  compiled file: an extension that was silently left out), `compiled-lost`
  (fewer compiled files than the build it replaces), `depends` (a dependency
  new, gone or changed, compared with the channel's index; not the changed pin
  on a package built with it), `size` (.conda file more than 20 % and 100 KB
  larger or smaller).
- `upload` asks the channel for each file first and uploads only what is
  not there; it reports both lists (`packages`, `existing`).
- `prune` deletes package files from the output folder when our channel has
  the same file, a newer build of the same variant (same hash), or a newer
  version of the package (compared with py-rattler). It reads the channel's
  index (a lagging index only keeps a file longer) and asks for each file.
  What is only local stays. Do not run it on a folder a build is using.
- `prune-channel` deletes old builds from the channel (through `delete`, one
  call per file). Builds are grouped by platform folder, name, version and
  tag: the build string without its hash (`h` + 7 hex digits) and build
  number token (`py314h233c046_13` -> `py314`, `h_3dee405_9_cp314` ->
  `cp314`); the hash is left out because a recipe that pins a sibling output
  exactly (pyjs-dev) gets a new hash with every build. The highest build
  number N stays in all its variants (hashes). A lower build number goes only
  if N exists in at least as many variants; otherwise it stays (`partial`:
  the new build is not done for every variant yet). An older build also
  stays if a staying package pins it: a `depends` entry matches it but no
  build N (py-rattler `MatchSpec`), repeated until nothing changes. It reads the indexes of the
  wasm platforms in the config, `noarch` and the usual native folders. It is
  a command of its own, not an option of `prune`: it deletes on the channel
  (cannot be undone), has other arguments (`--name`) and another result
  (`deleted`, `required` with the package that requires each).
- `copy` (`copy_packages` in the API) copies package files from one
  prefix.dev channel to another, e.g. to move the native packages to their
  own channel. What to copy comes from the source's index (names) or is
  given as files; what the target has is asked per file, as `upload` does.
  A file is downloaded, checked against the index's sha256 and uploaded as
  `upload` does it, without attestation (this run did not build it). A failed
  file does not stop the others. Nothing is deleted from the source.
  Folders are an option (`--recipes`), not positional, because only then the
  recipes have to be rendered; a name is then only taken from the platform
  folders those recipes build for (r-httpuv has a native and a wasm recipe).
  Native recipes are only rendered for the machine this runs on, so packages
  that only another platform has must be named. A channel that does not exist cannot be told from an empty one
  (both 404), so `copy` only prints a note.
- `build` does not pass `--skip-existing` on its own; the workflows do, with
  `--extra=--skip-existing=all`.
- rattler-build runs with `RATTLER_BUILD_LOG_STYLE=plain` (no boxes around
  the log) unless that variable is set.
- `pixi run test`: the tests. They run the real `emforge` and the real
  rattler-build render on the tiny recipes repo in `tests/data/repo`; nothing
  is built or uploaded.
- `pixi run emforge --config <path to a recipes repo>/emforge.toml <command>`:
  try a command against a real recipes repo.
- `pixi run -e docs docs`: the documentation in `docs/` (Sphinx, Markdown
  pages, furo theme in monokai colours), built into `docs/_build`.
  `pixi run -e docs docs-watch` serves it locally and rebuilds on every
  change. The workflow `publish-docs.yaml` publishes it to GitHub Pages on
  every push to main. `docs/commands.md` is written by `docs/conf.py` from
  `--help` of every command on each build; it is not in git.

## Layout

- `emforge/config.py`: reads `emforge.toml` (channels, upload channel, variant
  file, pins file, recipe dirs and their platforms, `noarch_allowed`,
  `static`, `header_only`, `bot`, `[port]`). `tests/data/repo/emforge.toml`
  is the smallest example, the one of the recipes repo has everything.
- `emforge/render.py`: finds `recipe.yaml` files and renders each with
  `rattler-build --render-only` (no solve, so it works on an empty channel).
- `emforge/graph.py`: dependency graph by package name, dependents, build order.
- `emforge/port.py`: copies recipes from a local checkout of the old repo and
  later merges old-repo changes into them (3-way per file, local changes are
  kept). State is `ported/<folder
  in the old repo>.json` in the recipes repo: one file per recipe, so that
  pull requests do not conflict. It only changes files in
  the working tree; it does not commit or open pull requests.
- `emforge/bump.py`: version updates of one recipe or update group (what `bump` does).
- `emforge/migrate.py`: reads the migration files, raises a recipe's build number and says which pins changed (for `migrate`).
- `emforge/lint.py`: rules checked on the rendered recipes.
- `emforge/linked.py`: which static and header-only packages end up in a package, and their licenses (for `licenses`).
- `emforge/pins.py`: reads the pins of the variant file; does a version fit one, how many version parts does one keep.
  With `pins = "pins.yaml"` in `emforge.toml` the pins of our wasm packages
  are in that second variant file, which rattler-build only gets for wasm
  recipes: a native recipe that needs `zlib` or `sed` is not built with ours,
  and such a pin is not part of its hash. `pin`, `lint` and `migrate` read
  both files and write that one. Build tools of a wasm recipe still get the
  pins (rattler-build applies a key to `build` and `host`).
- `emforge/verify.py`: rules checked on built packages.
- `emforge/sizes.py`: extracted size of a package, and the tables of `sizes`.
- `emforge/report.py`: the warnings and the Markdown of `report`.
- `emforge/prefix.py`: deletes a package file from the prefix.dev channel, with
  an API key or the trusted-publishing identity of the GitHub workflow.
- `emforge/github.py`: pull requests, workflow runs, their artifacts and
  attestations, with `git` and the `gh` command. This and
  the identity in `prefix.py` are the only GitHub-specific code.
- `emforge/runner.py`: the only place with outside effects; implements `--dry-run`.
- `emforge/api.py`: the Python API, one function per command (also importable
  as `emforge.<name>`). Takes the config path, returns plain data (what
  `--json` prints), raises `emforge.Error`. All command logic is here.
- `emforge/cli.py`: the commands. Each parses its arguments, calls the
  function in `api.py`, prints the result and sets the exit code. No logic.
- `spike/`: throwaway experiments that informed the design; not part of the package.

## Known limits

- Several recipes may produce the same package name in different versions
  (python 3.14 and 3.15). The graph has one node per name, so `dependents` and
  `build` treat all versions of a name together. `bump --pull-requests` names
  the branch after the package, so if two such recipes go to the same version
  only the first gets a pull request.
- `lint` works on recipes, before a build; it has seven rules (`license`: above;
  `pin-width`: a `pin_compatible`, and a `pin_subpackage` in the run exports,
  keeps as many version parts (`upper_bound='x.x'`) as the package's pin in
  the variant file (`1.6.*`), unless it is exact; otherwise old and new builds
  of what uses the package cannot be installed together once a version inside
  the pin but outside the bound is there;
  `duplicate-package`, `noarch-in-wasm`, `test-with`: every name is a package
  of another recipe, and every native recipe lists at least one; `pin`: every
  wasm package has a pin in the variant file, which may be behind the version
  we build (a new version is published first, what uses it follows when the
  pin changes); `code-list`: the lists `static` and `header_only` of
  emforge.toml only name packages that a recipe produces).
- emforge.toml lists the packages whose code ends up inside what is built
  with them: `static` (static libraries, and packages without files that only
  require some) and `header_only`. Licenses and the rebuilds of a migration
  file follow these lists. `verify` keeps them true.
- `verify` works on the built packages in the output folder, after the build
  and before the upload (`abi-pin`, `abi-flavor`, `abi-version`, `python-abi`,
  `python-build-string`; `static-name`: a wasm or noarch package with `.a` files in
  `lib/`, outside a Python or R package, is named `-static`, so the plain name
  is left to a shared build; `code-list`: a wasm or noarch package with a `.a` file in `lib/` or a
  `lib*.a` anywhere, outside a Python package (numpy's `libnpymath.a`),
  is in `static`, one with headers and no `.so`, `.wasm`, Python or R files is
  in `header_only`, and a listed package has such files or none;
  `license-installed`: above): it reads
  each `.conda` with the standard library
  (zstd: Python >= 3.14). A package counts as a Python package when it
  installs into `lib/pythonX.Y/site-packages`. It cannot see inside the
  binaries; that is what `generic-testing` in the recipes repo does.
- The graph uses package names from unsolved renders. A name is ours only if
  we build it for the platform it is installed on (build requirements: native;
  host and run: the target; noarch: everywhere). Solved information (run
  exports, which channel a dependency comes from) is not used yet; see
  `spike/README.md`.
- No render cache: every command that looks at the recipes renders all of
  them (about 2 s for the old repo's 720 recipes on one platform).
