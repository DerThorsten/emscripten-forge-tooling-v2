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
