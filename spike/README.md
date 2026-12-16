# Spike: what does rattler-build give us for the dependency graph?

Date: 2026-12-16. rattler-build 0.80.1, old recipes repo (branch `funwithforge`,
6x based), channels `emscripten-forge/6x` then `conda-forge`, target
`emscripten-wasm32`, run on osx-arm64.

Command, one recipe at a time:

    rattler-build build --render-only --with-solve --recipe <dir> \
        --target-platform emscripten-wasm32 -m variant.yaml \
        -c https://prefix.dev/emscripten-forge/6x -c conda-forge -q > render.json

`summarize_render.py` prints the interesting part of that JSON.

Recipes tried: `zlib` (plain multi-output), `python` and `numpy` (staging
outputs), `zarr` (noarch python). Nothing was built.

## What works

- stdout is one JSON list, one entry per output and variant. Each entry has
  the package name, version, full build string, target platform, noarch flag
  and the variant that was used.
- For normal outputs the build and host environments are solved. Every
  resolved package carries the channel URL and subdir it came from, so "does
  this dependency come from us or from conda-forge" is answered by the solver
  with the real channel order (e.g. `python_abi` comes from conda-forge noarch,
  `python` from our channel).
- Run dependencies carry their origin: `{"spec": "emscripten-abi ==6.0.8",
  "from": "build", "run_export": "emscripten_emscripten-wasm32"}`. Run exports
  and `pin_subpackage` / `pin_compatible` are already applied.
- A render with solve takes a few seconds per recipe.

## What does not work

1. Staging outputs. For recipes with a `staging:` output (python, numpy) the
   staging requirements only appear as unsolved specs under
   `recipe.staging_caches[].requirements`. The outputs that inherit from it
   have no build environment in the JSON, and run exports inherited from the
   staging build are missing: rendered numpy has no `emscripten-abi` run
   dependency, while the published numpy has two. So for staging recipes the
   render shows less than the real build produces.
2. Run dependencies are not solved at render time (only when tests run). For
   `zarr` the run deps `numpy`, `numcodecs`, ... are bare specs with no channel.
3. Results differ between outputs of the same staging recipe in ways I did not
   investigate (`libpython-static` shows a solved build env, `python` does not).

## Fix for gap 1 (local rattler-build branch `render-solve-staging-caches`)

`Output::resolve_dependencies` now resolves the staging cache requirements
when no build has filled them in. With that, rendered numpy shows
`emscripten-abi >=6,<7.0a0` (from cross-python) and `emscripten-abi ==6.0.8`
(from the compiler), the same two pins as the published package, and the
solved staging build/host environments are in `finalized_cache_dependencies`.
Not upstream yet.

## Consequences for emforge

- Use the CLI JSON. It is enough for names, build strings, variants and, for
  normal outputs, correct edges including run exports and channel origin.
- Gap 1 needs a decision: (a) fix upstream so `--render-only --with-solve`
  also solves staging caches and applies inherited run exports, or (b) emforge
  solves the staging specs itself with py-rattler. (a) is the right fix; (b)
  would duplicate rattler-build logic. Until then, staging recipes get edges
  by name from the unsolved specs (correct package names, no channel check, no
  inherited run exports).
- Gap 2 is solved with a simple rule instead of a solver: with strict channel
  priority, a run dependency name is "ours" exactly when our channel or our
  recipe set has a package of that name for that platform or noarch.
- Rendering needs the dependencies to exist in a channel. On an empty channel
  (`7x-experimental` today) solving fails for everything but the roots, so the
  graph must also work from an unsolved render (names only) to bootstrap. This
  was not tested yet.

## Python bindings (from docs, not tried)

- `py-rattler-build` exists on PyPI (import `rattler_build`), latest 0.73.0
  from 2026-08-13, so behind the 0.80.1 CLI. It parses and renders recipes
  (`Stage0Recipe.render(variant_config, render_config)` giving name, build
  string, requirements, `staging_caches`, `inherits_from`). The pages read do
  not document dependency solving or run exports without running a build.
- It was not found on conda-forge (search for `*rattler*`); `py-rattler`
  0.30.0 is there. py-rattler's API was not checked: its docs page returned an
  empty body.
- Conclusion: no reason to prefer the bindings over the CLI JSON right now.

## Emscripten ABI audit (old repo)

- `emscripten-abi` already exists: it is an output of `recipes_native/emscripten-core`.
- `emscripten_emscripten-wasm32/64` run-export `emscripten-abi == 6.0.8` (strong).
- `cross-python_emscripten-wasm32/64` run-export `emscripten-abi >=6,<7.0a0` (strong).
- Result: the published `numpy 2.5.5` depends on both `emscripten-abi >=6,<7.0a0`
  and `emscripten-abi ==6.0.8`. Packages built only with cross-python get the
  loose pin, packages built with the compiler get the exact one.

## Emscripten version

- Latest release per the upstream ChangeLog: 7.0.5 (2026-12-11). 7.0.2 to
  7.0.4 were released within the week before, 7.0.4 replacing two broken ones.
- The ChangeLog preamble states there is no ABI compatibility guarantee
  between versions and that libraries should be rebuilt after upgrading. This
  speaks against a loose ABI pin unless we verify compatibility ourselves.
