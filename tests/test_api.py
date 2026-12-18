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
    names = {p["name"] for p in emforge.list_packages("emscripten-wasm32", config=config)}
    assert names == {"liba", "libb", "libb-tests", "mytool", "pkgc"}
    assert emforge.order("pkgc", "liba", config=config) == ["liba", "pkgc"]
    assert emforge.dependents("liba", config=config) == ["libb", "libb-tests", "pkgc"]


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
