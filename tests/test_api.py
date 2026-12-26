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
