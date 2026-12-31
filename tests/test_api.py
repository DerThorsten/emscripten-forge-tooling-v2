"""The Python API, called directly (the command line tests cover the same functions)."""

import shutil
from pathlib import Path

import pytest

import emforge

DATA = Path(__file__).parent / "data" / "repo"


@pytest.fixture
def config(tmp_path):
    shutil.copytree(DATA, tmp_path / "repo")
    return tmp_path / "repo" / "emforge.toml"


def test_list_and_order(config):
    names = {p["name"] for p in emforge.list_packages(platform="emscripten-wasm32", config=config)}
    assert names == {"liba", "libb", "libb-tests", "mytool", "pkgc"}
    only = emforge.list_packages("recipes/recipes_wasm/pkgc", "liba", platform="emscripten-wasm32", config=config)
    assert [p["name"] for p in only] == ["liba", "pkgc"]
    assert emforge.order("pkgc", "liba", config=config) == ["liba", "pkgc"]
    assert emforge.dependents("liba", config=config) == ["libb", "libb-tests", "pkgc"]


def test_status_asks_the_channel(config, tmp_path):
    config.write_text(config.read_text().replace("https://prefix.dev/emscripten-forge/does-not-exist", (tmp_path / "channel").as_uri()))
    result = emforge.status("liba", platform="emscripten-wasm32", config=config)
    assert result["packages"] and not any(p["on_channel"] for p in result["packages"])
    first = result["packages"][0]
    folder = tmp_path / "channel" / first["platform"]
    folder.mkdir(parents=True)
    (folder / f"{first['name']}-{first['version']}-{first['build_string']}.conda").touch()
    result = emforge.status("liba", platform="emscripten-wasm32", config=config)
    assert [p["on_channel"] for p in result["packages"]] == [True] + [False] * (len(result["packages"]) - 1)
    assert result["summary"]["platform"] == {first["platform"]: [1, len(result["packages"])]}


def test_build_missing(config, tmp_path):
    config.write_text(config.read_text().replace("https://prefix.dev/emscripten-forge/does-not-exist", (tmp_path / "channel").as_uri()))

    def recipes(*names, **kwargs):
        result = emforge.build(*names, missing=True, dry_run=True, config=config, **kwargs)
        return [(Path(b["recipe"]).name, b["platform"]) for b in result["builds"]], result

    everything, _ = recipes()
    assert ("liba", "emscripten-wasm32") in everything and ("liba", "emscripten-wasm64") in everything
    # liba is on the channel for wasm32 (as `status` sees it): only wasm64 is left
    status = emforge.status("liba", platform="emscripten-wasm32", config=config)
    for package in status["packages"]:
        folder = tmp_path / "channel" / package["platform"]
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{package['name']}-{package['version']}-{package['build_string']}.conda").touch()
    found, result = recipes()
    assert ("liba", "emscripten-wasm32") not in found and ("liba", "emscripten-wasm64") in found
    assert all(b["missing"] for b in result["builds"]) and len(found) == len(everything) - 1
    # with names and a platform: only those, and only what is missing
    found, result = recipes("liba", "pkgc", platform="emscripten-wasm32")
    assert found == [("pkgc", "emscripten-wasm32")] and result["packages"] == ["pkgc"]
    assert result["builds"][0]["missing"][0].startswith("emscripten-wasm32/pkgc-")
    assert recipes("liba", platform="emscripten-wasm32")[0] == []


def test_build_takes_a_noarch_recipe_of_the_other_platform(config, tmp_path):
    config.write_text(config.read_text().replace("https://prefix.dev/emscripten-forge/does-not-exist", (tmp_path / "channel").as_uri()))
    recipes = config.parent / "recipes/recipes_wasm"
    (recipes / "pure").mkdir()
    (recipes / "pure/recipe.yaml").write_text(
        'package:\n  name: pure\n  version: "1.0"\nbuild:\n  noarch: generic\n  skip:\n  - host_platform == "emscripten-wasm64"\n'
    )
    (recipes / "user").mkdir()
    (recipes / "user/recipe.yaml").write_text('package:\n  name: user\n  version: "1.0"\nrequirements:\n  host:\n  - pure\n')

    def builds(*names, platform):
        result = emforge.build(*names, platform=platform, upload=["all"], dry_run=True, config=config)
        return [(Path(b["recipe"]).name, b["platform"], bool(b.get("uploaded"))) for b in result["builds"]]

    # wasm64 builds `pure` as wasm32 does, because `user` needs it, and leaves the upload to wasm32
    assert builds("user", "pure", platform="emscripten-wasm64") == [("pure", "emscripten-wasm32", False), ("user", "emscripten-wasm64", True)]
    assert builds("pure", platform="emscripten-wasm64") == []
    assert builds("user", "pure", platform="emscripten-wasm32") == [("pure", "emscripten-wasm32", True), ("user", "emscripten-wasm32", True)]


def test_build_flavor(config, tmp_path):
    """The jobs of a CI run (platform x flavor, and native) upload every package once."""
    channel = tmp_path / "channel"
    config.write_text(config.read_text().replace("https://prefix.dev/emscripten-forge/does-not-exist", channel.as_uri()))
    (config.parent / "variant.yaml").write_text(
        "c_compiler:\n- if: emscripten\n  then: [emscripten, emscripten-mt]\n  else: [gcc]\n"
        "cxx_compiler:\n- if: emscripten\n  then: [emscripten, emscripten-mt]\n  else: [gxx]\n"
        "zip_keys:\n- [c_compiler, cxx_compiler]\n-\n  - python\n  - python_dev\n"
        "python:\n- 3.14.* *_cp314\n- 3.15.* *_cp315\n"
        "python_dev:\n- 3.14.*\n- 3.15.*\n"
    )
    config.write_text('variant_config = "variant.yaml"\n' + config.read_text())
    compiler = "  requirements:\n    build:\n    - mytool\n    - ${{ compiler('c') }}\n"
    recipes = {
        "native/ntool": "package:\n  name: ntool\n  version: '1.0'\nrequirements:\n  build:\n  - ${{ compiler('c') }}\n",
        "wasm/pure": "package:\n  name: pure\n  version: '1.0'\nbuild:\n  noarch: generic\n",
        "wasm/py": "package:\n  name: py\n  version: '1.0'\nrequirements:\n  build:\n  - ${{ compiler('c') }}\n  host:\n  - python\n",
        # like jax: a package per flavor, a noarch one for both; and one that pins a flavor exactly
        "wasm/mixed": "recipe:\n  name: mixed\n  version: '1.0'\noutputs:\n"
        "- package:\n    name: mixedlib\n" + compiler + "- package:\n    name: mixed\n  build:\n    noarch: generic\n"
        "- package:\n    name: mixed-exact\n  requirements:\n    run:\n    - ${{ pin_subpackage('mixedlib', exact=True) }}\n",
        "wasm/user": "package:\n  name: user\n  version: '1.0'\nrequirements:\n  build:\n  - ${{ compiler('c') }}\n  host:\n  - pure\n",
    }
    for folder, text in recipes.items():
        path = config.parent / f"recipes/recipes_{folder}/recipe.yaml"
        path.parent.mkdir()
        path.write_text(text)

    def build(*names, **kwargs):
        return emforge.build(*names, upload=["all"], dry_run=True, config=config, **kwargs)

    def built(result):
        return [Path(b["recipe"]).name for b in result["builds"]]

    def uploaded(result):
        return [file for b in result["builds"] for file in b.get("uploaded", [])]

    names = ["mytool", "ntool", "pure", "mixed", "mixedlib", "mixed-exact", "user", "liba", "py"]
    jobs = {(p, f): build(*names, platform=p, flavor=f) for p in ("emscripten-wasm32", "emscripten-wasm64") for f in ("emscripten", "emscripten-mt")}
    native = build("mytool", "ntool", platform="native")
    files = uploaded(native) + [file for job in jobs.values() for file in uploaded(job)]
    assert len(files) == len(set(files))
    assert set(files) == set(uploaded(build(*names)))  # what one job for everything uploads

    # the first job has what has no flavor; the others build only what they need of it
    first, last = jobs["emscripten-wasm32", "emscripten"], jobs["emscripten-wasm64", "emscripten-mt"]
    assert {"pure", "liba"} <= {Path(file).name.split("-")[0] for file in uploaded(first)}
    assert "liba" not in built(last) and "ntool" not in built(last)
    assert {"mytool", "pure", "mixed", "user", "py"} == set(built(last))
    assert {Path(file).name.rsplit("-", 2)[0] for file in uploaded(last)} == {"mixedlib", "mixed-exact", "user", "py"}
    assert built(build("pure", "ntool", platform="emscripten-wasm64", flavor="emscripten-mt")) == []

    # the compiler is set for wasm recipes only
    for command in last["commands"]:
        if command[1] == "build":
            assert ("c_compiler=emscripten-mt" in command) == ("--target-platform" in command)

    # --missing: the same split
    missing = [build(missing=True, platform=p, flavor=f) for p, f in jobs]
    files = [file for job in missing for file in uploaded(job)]
    assert files and len(files) == len(set(files))
    assert "ntool" not in built(missing[0])

    # --variant: one value of another key, also for what is missing and uploaded
    one = {"platform": "emscripten-wasm32", "flavor": "emscripten-mt", "variant": ["python=3.14"]}
    result = build("py", **one)
    (file,) = uploaded(result)
    assert file in uploaded(jobs["emscripten-wasm32", "emscripten-mt"])
    assert "python=3.14.* *_cp314" in result["commands"][0]
    assert "python_dev=3.14.*" in result["commands"][0]  # (tied to python with zip_keys)
    assert result["builds"][0]["uploaded"] == build("py", missing=True, **one)["builds"][0]["missing"]
    assert len(uploaded(build("py", platform="emscripten-wasm32", variant=["python=3.14"]))) == 2  # both flavors

    # only packages of the same flavor are copied from the channel: a test must not find the other one
    for file in uploaded(first) + uploaded(jobs["emscripten-wasm32", "emscripten-mt"]):
        if Path(file).name.startswith(("mixed-1.0", "mixedlib")):
            (channel / file).parent.mkdir(parents=True, exist_ok=True)
            (channel / file).touch()

    def copied(result):
        return {Path(c[1]).name for c in result["commands"] if c[0] == "download"}

    names = {Path(file).name for file in uploaded(first) if Path(file).name.startswith(("mixed-1.0", "mixedlib"))}
    assert len(names) == 2 and copied(build("mixedlib", platform="emscripten-wasm32", flavor="emscripten")) == names
    assert len(copied(build("mixedlib", platform="emscripten-wasm32"))) == 3

    for arguments, message in (
        ({"flavor": "threads"}, "--flavor is emscripten or emscripten-mt"),
        ({"flavor": "emscripten", "platform": "native"}, "not for --platform native"),
        ({"variant": ["python=3.1"]}, "not one value of `python`.*3.14.* .*, 3.15"),
        ({"variant": ["python=3"]}, "not one value"),
        ({"variant": ["mixedlib=1.0"]}, "the wasm recipes use: none"),  # an exact pin, not a key of the file
        ({"variant": ["c_compiler=emscripten"]}, "use --flavor"),
    ):
        with pytest.raises(emforge.Error, match=message):
            build("liba", **arguments)


def test_build_uploads_after_each_recipe(config, tmp_path):
    config.write_text(config.read_text().replace("https://prefix.dev/emscripten-forge/does-not-exist", (tmp_path / "channel").as_uri()))

    def uploads(*platforms):
        result = emforge.build("liba", "pkgc", platform="emscripten-wasm32", upload=platforms, dry_run=True, config=config)
        return [Path(c[-1]).parent.name for c in result["commands"] if c[1] == "upload"], result

    assert uploads()[0] == []
    assert uploads("noarch")[0] == []
    platforms, result = uploads("all")
    assert platforms and set(platforms) == {"emscripten-wasm32"}
    # each upload comes right after its build, not at the end
    kinds = [c[1] for c in result["commands"]]
    assert kinds[0] == "build" and kinds.index("upload") < len(kinds) - 1 - kinds[::-1].index("build")
    assert all(b["uploaded"] for b in result["builds"])


def test_build_reuses_what_a_pull_request_built(config, tmp_path, monkeypatch):
    """`--reuse`: no build of a recipe whose packages the test workflow built and signed; they are still uploaded."""
    config.write_text(config.read_text().replace("https://prefix.dev/emscripten-forge/does-not-exist", (tmp_path / "channel").as_uri()))
    signed = set()

    def tested_packages(runner, root, workflow, since, folder):  # the test run built `liba` only
        assert (workflow, since) == ("test.yaml", "HEAD~1")
        path = folder / "1" / "packages-x" / "emscripten-wasm32" / "liba-1.0-h0_0.conda"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    monkeypatch.setattr(emforge.github, "tested_packages", tested_packages)
    monkeypatch.setattr(emforge.github, "signed_by", lambda runner, root, file, workflow: file.name in signed)
    monkeypatch.setattr(emforge.api, "_file_name", lambda output: f"{output.name}-1.0-h0_0.conda")
    monkeypatch.setattr(emforge.api, "_changed_names", lambda config, runner, outputs, since: [])

    def statuses():
        result = emforge.build("liba", "pkgc", since="HEAD~1", platform="emscripten-wasm32", upload=["all"], reuse="test.yaml", dry_run=True, config=config)
        return {Path(b["recipe"]).name: (b["status"], bool(b["uploaded"])) for b in result["builds"]}

    # not signed by the workflow: built
    assert set(statuses().values()) == {("would build", True)}
    signed.add("liba-1.0-h0_0.conda")
    found = statuses()
    assert found.pop("liba") == ("reused", True)
    assert set(found.values()) == {("would build", True)}


def test_a_folder_stands_for_its_recipes(config):
    # one recipe, by its folder (the folder name is not the package name)
    folder = "recipes/recipes_wasm/group/nested/folder-name-is-not-the-package-name"
    assert emforge.order(folder, config=config) == ["libb", "libb-tests"]
    assert emforge.order(str(config.parent / folder), config=config) == ["libb", "libb-tests"]
    # a folder with several recipes, mixed with a package name
    assert emforge.order("recipes/recipes_wasm/group", "liba", config=config) == ["liba", "libb", "libb-tests"]
    result = emforge.build(folder, platform="emscripten-wasm32", dry_run=True, config=config)
    assert result["packages"] == ["libb", "libb-tests"] and len(result["commands"]) == 1
    (config.parent / "empty").mkdir()
    with pytest.raises(emforge.Error, match="no recipe in empty"):
        emforge.order("empty", config=config)


def test_errors_are_exceptions(config):
    with pytest.raises(emforge.Error, match="unknown package"):
        emforge.order("nope", config=config)
    with pytest.raises(emforge.Error, match="no config file"):
        emforge.order(config=config.parent / "missing.toml")


def test_dry_run_returns_what_would_run(config):
    result = emforge.build("liba", platform="emscripten-wasm32", dry_run=True, config=config)
    assert result["packages"] == ["liba"] and result["failed"] == []
    (command,) = result["commands"]
    assert command[0] == "rattler-build" and "emscripten-wasm32" in command
    assert not (config.parent / "output").exists()  # nothing was built
