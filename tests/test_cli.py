"""End-to-end tests: run the real `emforge` on a tiny recipes repo.

Nothing is built or uploaded; rendering is real, everything with an effect
runs with --dry-run.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from emforge import linked

DATA = Path(__file__).parent / "data" / "repo"


@pytest.fixture
def repo(tmp_path):
    shutil.copytree(DATA, tmp_path / "repo")
    return tmp_path / "repo"


def emforge(repo, *args):
    cmd = ["emforge", *args, "--json", "--config", str(repo / "emforge.toml")]
    return json.loads(subprocess.run(cmd, check=True, capture_output=True, text=True).stdout)


def git(repo, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True, capture_output=True)


def test_list_finds_nested_recipes_by_package_name(repo):
    outputs = emforge(repo, "list", "--platform", "emscripten-wasm32")
    assert [o["name"] for o in outputs] == ["liba", "libb", "libb-tests", "mytool", "pkgc"]
    libb = outputs[1]
    assert libb["platform"] == "emscripten-wasm32"
    assert libb["recipe_dir"].endswith("folder-name-is-not-the-package-name")
    # requirements of the staging output count for the packages inheriting from it
    assert libb["requirements"]["host"] == ["liba"]


def test_list_all_platforms(repo):
    outputs = emforge(repo, "list")
    platforms = {o["platform"] for o in outputs if o["name"] == "liba"}
    assert platforms == {"emscripten-wasm32", "emscripten-wasm64"}
    # the native recipe is rendered once, for the machine running the test
    assert len([o for o in outputs if o["name"] == "mytool"]) == 1


def test_dependents(repo):
    assert emforge(repo, "dependents", "liba") == ["libb", "libb-tests", "pkgc"]
    # liba is only tested with pkgc, so it is not a dependent of pkgc
    assert emforge(repo, "dependents", "pkgc") == []
    assert emforge(repo, "dependents", "libb-tests") == []


def test_order_breaks_test_cycle(repo):
    assert emforge(repo, "order") == ["mytool", "liba", "libb", "libb-tests", "pkgc"]
    assert emforge(repo, "order", "pkgc", "liba") == ["liba", "pkgc"]


def test_unknown_package_fails(repo):
    result = subprocess.run(
        ["emforge", "order", "nope", "--config", str(repo / "emforge.toml")], capture_output=True, text=True
    )
    assert result.returncode != 0
    assert "unknown package(s): nope" in result.stderr


def test_build_dry_run(repo):
    result = emforge(repo, "build", "libb", "--with-dependents", "--platform", "emscripten-wasm32", "--dry-run")
    assert result["packages"] == ["libb", "libb-tests", "pkgc"]
    assert result["platforms"] == ["emscripten-wasm32"]
    # libb and libb-tests come from one recipe: two builds, not three
    recipes = [cmd[cmd.index("--recipe") + 1] for cmd in result["commands"]]
    assert [Path(r).name for r in recipes] == ["folder-name-is-not-the-package-name", "pkgc"]
    for cmd in result["commands"]:
        assert cmd[cmd.index("--target-platform") + 1] == "emscripten-wasm32"
    assert not (repo / "output").exists()


def test_build_native_has_no_target_platform(repo):
    result = emforge(repo, "build", "mytool", "--dry-run")
    assert len(result["commands"]) == 1
    assert "--target-platform" not in result["commands"][0]


def fake_rattler_build(tmp_path, monkeypatch):
    """A rattler-build that renders for real, "builds" nothing and fails for
    the recipe of libb on wasm32."""
    real = shutil.which("rattler-build")
    fake = tmp_path / "bin" / "rattler-build"
    fake.parent.mkdir()
    fake.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "if '--render-only' in sys.argv:\n"
        f"    os.execv({real!r}, sys.argv)\n"
        "print('this is the fake rattler-build')\n"
        "args = ' '.join(sys.argv)\n"
        "sys.exit('folder-name-is-not' in args and 'emscripten-wasm32' in args)\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")


def test_build_keep_going(repo, tmp_path, monkeypatch):
    fake_rattler_build(tmp_path, monkeypatch)
    cmd = ["emforge", "build", "liba", "libb", "pkgc", "mytool", "--json", "--config", str(repo / "emforge.toml")]

    # default: stop at the first failure
    assert subprocess.run(cmd, capture_output=True, text=True).returncode != 0

    run = subprocess.run([*cmd, "--keep-going"], capture_output=True, text=True)
    assert run.returncode == 1
    result = json.loads(run.stdout)
    assert result["failed"] == ["recipes/recipes_wasm/group/nested/folder-name-is-not-the-package-name (emscripten-wasm32)"]
    # pkgc needs libb: not built for wasm32, built for wasm64
    assert result["skipped"] == ["recipes/recipes_wasm/pkgc (emscripten-wasm32)"]
    built = [(Path(c[c.index("--recipe") + 1]).name, c[c.index("--target-platform") + 1] if "--target-platform" in c else None) for c in result["commands"]]
    assert ("pkgc", "emscripten-wasm64") in built and ("pkgc", "emscripten-wasm32") not in built
    assert ("mytool", None) in built
    # one entry per recipe build, with its log; a failed one has the end of the log
    status = {b["where"]: b["status"] for b in result["builds"]}
    assert status["recipes/recipes_wasm/pkgc (emscripten-wasm32)"] == "skipped"
    assert status["recipes/recipes_wasm/pkgc (emscripten-wasm64)"] == "built"
    (failed,) = [b for b in result["builds"] if b["status"] == "failed"]
    assert failed["log_tail"] == ["this is the fake rattler-build"]
    assert Path(failed["log"]).read_text() == "this is the fake rattler-build\n"

    # default: the builds after the failure are not run
    result = json.loads(subprocess.run(cmd, capture_output=True, text=True).stdout)
    assert [b["status"] for b in result["builds"]][-1] == "not run" and len(result["failed"]) == 1


def test_build_fetches_the_variants_already_on_the_channel(repo, tmp_path, monkeypatch):
    fake_rattler_build(tmp_path, monkeypatch)
    # our channel has libb for wasm64, but not libb-tests of the same recipe
    libb = next(o for o in emforge(repo, "list", "--platform", "emscripten-wasm64") if o["name"] == "libb")
    name = f"libb-{libb['version']}-{libb['build_string']}.conda"
    channel = tmp_path / "channel" / "emscripten-wasm64"
    channel.mkdir(parents=True)
    (channel / name).write_text("libb")  # and no index: it is written later than the file
    config = repo / "emforge.toml"
    config.write_text(config.read_text().replace("https://prefix.dev/emscripten-forge/does-not-exist", (tmp_path / "channel").as_uri()))

    emforge(repo, "build", "libb", "--platform", "emscripten-wasm64")
    assert (repo / "output/emscripten-wasm64" / name).read_text() == "libb"
    # liba: nothing of it is on the channel, nothing to fetch
    result = emforge(repo, "build", "liba", "--platform", "emscripten-wasm64", "--dry-run")
    assert [c[0] for c in result["commands"]] == ["rattler-build"]


def test_build_since(repo):
    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "first")
    (repo / "recipes/recipes_wasm/pkgc/build.sh").write_text("echo changed\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "second")
    result = emforge(repo, "build", "--since", "HEAD~1", "--platform", "emscripten-wasm64", "--dry-run")
    assert result["packages"] == ["pkgc"]

    # a pull request while main moves on: what main gained is not our change
    git(repo, "checkout", "-q", "-b", "pr", "HEAD~1")
    (repo / "recipes/recipes_wasm/liba/build.sh").write_text("echo ours\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "ours")
    result = emforge(repo, "build", "--since", "@{-1}", "--platform", "emscripten-wasm64", "--dry-run")
    assert result["packages"] == ["liba"]


def test_build_test_with(repo, tmp_path, monkeypatch):
    """A pull request check also builds what a changed recipe lists in `extra: test-with`."""
    recipes = repo / "recipes"

    def add(folder, name, *listed, text=""):
        (recipes / folder).mkdir()
        extra = f"extra: {{test-with: [{', '.join(listed)}]}}\n" if listed else ""
        (recipes / folder / "recipe.yaml").write_text(f"package: {{name: {name}, version: '1'}}\n{text}{extra}")

    # (libb fails for wasm32 with the fake rattler-build)
    add("recipes_native/ntool", "ntool", "user", "libb")
    add("recipes_wasm/user", "user", "pkgc", text="requirements: {build: [ntool]}\n")
    # `wlib` lists a noarch recipe, which only wasm32 builds
    add("recipes_wasm/pure", "pure", text="build: {noarch: generic, skip: [host_platform == 'emscripten-wasm64']}\n")
    add("recipes_wasm/wlib", "wlib", "pure", "user")
    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "first")

    def commit(*folders):
        for folder in folders:
            (recipes / folder / "build.sh").write_text("echo changed\n")
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "change")

    def plan(*args):
        result = emforge(repo, "build", "--since", "HEAD~1", *args, "--dry-run")
        return [(Path(b["recipe"]).name, b["platform"], [Path(r).name for r in b.get("test_with", [])]) for b in result["builds"]], result

    commit("recipes_native/ntool")
    libb = "folder-name-is-not-the-package-name"
    # a native recipe lists wasm ones: the jobs of the wasm platforms build them;
    # what `user` lists itself (pkgc) is not built
    for platform in ("emscripten-wasm32", "emscripten-wasm64"):
        builds, result = plan("--platform", platform)
        assert builds == [("ntool", "native", []), (libb, platform, ["ntool"]), ("user", platform, ["ntool"])]
        assert result["packages"] == ["ntool"]
        # into a folder of their own, with what was just built as the first channel
        output = str(repo / "output")
        assert [c[c.index("--output-dir") + 1] for c in result["commands"]] == [output, f"{output}/test-with", f"{output}/test-with"]
        assert [c[c.index("--channel") + 1] == output for c in result["commands"]] == [False, True, True]
    assert plan("--platform", "native")[0] == [("ntool", "native", [])]
    # (these recipes use no compiler: the job without threads builds them)
    assert len(plan("--platform", "emscripten-wasm32", "--flavor", "emscripten")[0]) == 3
    assert plan("--platform", "emscripten-wasm32", "--flavor", "emscripten-mt")[0] == []
    # not in the publish run, nor for a package that is only named
    builds, result = plan("--platform", "emscripten-wasm32", "--upload", "all")
    assert builds == [("ntool", "native", [])] and len(result["builds"][0]["uploaded"]) == 1
    assert len(emforge(repo, "build", "ntool", "--dry-run")["builds"]) == 1

    # a failed one fails the build, and is named with the recipe that lists it
    with monkeypatch.context() as patch:
        fake_rattler_build(tmp_path, patch)
        cmd = ["emforge", "build", "--since", "HEAD~1", "--platform", "emscripten-wasm32", "--keep-going", "--json"]
        run = subprocess.run([*cmd, "--config", str(repo / "emforge.toml")], capture_output=True, text=True)
    assert run.returncode == 1
    result = json.loads(run.stdout)
    assert [b["status"] for b in result["builds"]] == ["built", "failed", "built"]
    (failed,) = result["failed"]
    assert failed.endswith(f"{libb} (emscripten-wasm32), test-with of recipes/recipes_native/ntool")

    # a listed recipe that changed too is built as any changed one
    commit("recipes_wasm/wlib", "recipes_wasm/user")
    assert plan("--platform", "emscripten-wasm32")[0] == [
        ("user", "emscripten-wasm32", []), ("wlib", "emscripten-wasm32", []),
        ("pkgc", "emscripten-wasm32", ["user"]), ("pure", "emscripten-wasm32", ["wlib"]),
    ]
    assert "pure" not in [name for name, *_ in plan("--platform", "emscripten-wasm64")[0]]

    # their packages are not seen by the commands that read the output folder
    package = repo / "output" / "test-with" / "emscripten-wasm32" / "user-1-h1234567_0.conda"
    package.parent.mkdir(parents=True)
    package.write_text("not a package: reading it would fail")
    assert emforge(repo, "sizes")["packages"] == []
    assert emforge(repo, "verify") == []
    assert emforge(repo, "upload", "--dry-run")["packages"] == []


def test_lint(repo):
    assert emforge(repo, "lint") == []

    def add(folder, text):
        (repo / folder).mkdir(parents=True)
        (repo / folder / "recipe.yaml").write_text(text)

    add("recipes/recipes_wasm/purepy", "package: {name: purepy, version: '1'}\nbuild: {noarch: generic}\n")
    add("recipes/recipes_wasm/portable", "package: {name: portable, version: '1'}\nbuild: {noarch: generic}\n")
    add("recipes/recipes_wasm/other/liba-again", "package: {name: liba, version: '1.0'}\n")
    # the same name in another version is fine (python 3.14 next to python 3.15)
    add("recipes/recipes_wasm/other/liba2", "package: {name: liba, version: '2.0'}\n")
    listing = "package: {{name: {0}, version: '1'}}\nextra: {{test-with: [{1}]}}\n"
    add("recipes/recipes_native/good", listing.format("good", "liba, pkgc"))  # (a native one may list wasm ones)
    config = repo / "emforge.toml"
    config.write_text('noarch_allowed = ["portable"]\n' + config.read_text())

    cmd = ["emforge", "lint", "--json", "--platform", "emscripten-wasm32", "--config", str(repo / "emforge.toml")]
    result = subprocess.run(cmd, capture_output=True, text=True)
    assert result.returncode == 1
    found = {(p["rule"], p["package"], Path(p["recipe_dir"]).name) for p in json.loads(result.stdout)}
    assert found == {
        ("noarch-in-wasm", "purepy", "purepy"),
        ("duplicate-package", "liba", "liba"),
        ("duplicate-package", "liba", "liba-again"),
    }

    add("recipes/recipes_native/typo", listing.format("typo", "liba, nope, nada"))
    add("recipes/recipes_wasm/itself", listing.format("itself", "itself"))
    result = subprocess.run(["emforge", "lint", "--json", "--config", str(config)], capture_output=True, text=True)
    found = {p["package"]: p["message"] for p in json.loads(result.stdout) if p["rule"] == "test-with"}
    assert set(found) == {"typo", "itself"} and "lists nope, nada, which no recipe" in found["typo"]
    # one platform does not know the packages of the others
    native = ["emforge","lint", "--json", "--platform", "native", "--config", str(config)]
    assert json.loads(subprocess.run(native, capture_output=True, text=True).stdout) == []
    # a native recipe has to list something
    add("recipes/recipes_native/untested", "package: {name: untested, version: '1'}\n")
    (problem,) = json.loads(subprocess.run(native, capture_output=True, text=True).stdout)
    assert (problem["rule"], problem["package"]) == ("test-with", "untested")


def test_lint_pins(repo):
    def add(name, version="1.0", host="", key=None):
        folder = repo / "recipes/recipes_wasm" / (key or name)
        folder.mkdir()
        (folder / "recipe.yaml").write_text(f"package: {{name: {name}, version: '{version}'}}\nrequirements: {{host: [{host}]}}\n")

    def problems():
        command = ["emforge", "lint", "--json", "--config", str(repo / "emforge.toml")]
        return {p["package"]: p["message"] for p in json.loads(subprocess.run(command, capture_output=True, text=True).stdout) if p["rule"] == "pin"}

    add("old-static", "1.4.2")
    add("two-static", "5.4")
    add("two-static", "5.5", key="two-static-5.5")
    add("ext", host="python")
    before = problems()
    assert before == {}  # (without a variant file there are no pins)

    # a pin may be behind the version we build (old-static): published first, migrated later
    pins = 'liba: [1.*]  # wide\nold-static:\n  # comment\n  - 1.3\ntwo-static:\n  - "5.5.*"\npython:\n  - 3.14.*\n'
    (repo / "variant.yaml").write_text(pins)
    found = problems()
    assert "ext" in found and "has no pin" in found["ext"] and not {"liba", "old-static", "two-static"} & set(found)

    (repo / "variant.yaml").write_text(pins + "".join(f"{name}: ['*']\n" for name in found))
    assert problems() == {}


def test_a_pins_file_is_for_wasm_recipes_only(repo):
    """With `pins` in emforge.toml the pins are in a file of their own, which a native recipe never sees."""
    config = repo / "emforge.toml"
    config.write_text('pins = "pins.yaml"\n' + config.read_text())
    (repo / "variant.yaml").write_text("python:\n  - 3.14.*\n")
    (repo / "pins.yaml").write_text("liba: [1.*]\n")
    for kind, name in (("native", "ntool"), ("wasm", "wuser")):
        (repo / f"recipes/recipes_{kind}/{name}").mkdir()
        (repo / f"recipes/recipes_{kind}/{name}/recipe.yaml").write_text(f"package: {{name: {name}, version: '1.0'}}\nrequirements:\n  host: [liba]\n")
    listed = subprocess.run(["emforge", "list", "ntool", "wuser", "--json", "--config", str(config)], capture_output=True, text=True)
    variants = {p["name"]: p["variant"].get("liba") for p in json.loads(listed.stdout)}
    assert variants == {"ntool": None, "wuser": "1.*"}
    subprocess.run(["emforge", "pin", "--config", str(config)], check=True, capture_output=True)
    assert "wuser: [1.*]\n" in (repo / "pins.yaml").read_text() and "wuser" not in (repo / "variant.yaml").read_text()


def test_pin(repo):
    def add(name, version):
        folder = repo / "recipes/recipes_wasm" / name
        folder.mkdir(exist_ok=True)
        (folder / "recipe.yaml").write_text(f"package: {{name: {name}, version: '{version}'}}\n")

    def pin(*arguments):
        command = ["emforge", "pin", *arguments, "--json", "--config", str(repo / "emforge.toml")]
        return {c["package"]: (c["old"], c["new"]) for c in json.loads(subprocess.run(command, capture_output=True, text=True).stdout)}

    add("young", "0.3_1")  # (as R packages count)
    add("commit", "31c1ad3")
    add("strict", "1.6.2")
    variant = repo / "variant.yaml"
    variant.write_text("# pins\nstrict: [1.6.*]  # a minor version breaks it\npython:\n  - 3.14.*\n  - 3.15.*\n")
    # every wasm package without a pin gets one; mytool is native
    expected = {"liba": (None, "1.*"), "libb": (None, "2.*"), "libb-tests": (None, "2.*"), "pkgc": (None, "0.1.*"), "young": (None, "0.3.*"), "commit": (None, "*")}
    assert pin("--dry-run") == expected and "liba" not in variant.read_text()
    assert pin() == expected and pin() == {}
    assert 'strict: [1.6.*]  # a minor version breaks it\n' in variant.read_text() and variant.read_text().endswith('pkgc: [0.1.*]\nyoung: [0.3.*]\n')
    assert 'commit: ["*"]\n' in variant.read_text()
    lint = ["emforge", "lint", "--json", "--platform", "emscripten-wasm32", "--config", str(repo / "emforge.toml")]
    assert [p for p in json.loads(subprocess.run(lint, capture_output=True, text=True).stdout) if p["rule"] == "pin"] == []
    # a pin follows a new version only when asked to, and keeps its width
    add("strict", "1.7.0")
    add("liba", "1.5")
    assert pin() == {} and pin("strict", "liba") == {"strict": ("1.6.*", "1.7.*")}
    assert "strict: [1.7.*]\n" in variant.read_text()
    failed = subprocess.run(["emforge", "pin", "python", "nope", "--config", str(repo / "emforge.toml")], capture_output=True, text=True)
    assert failed.returncode == 1 and "no wasm recipe produces" in failed.stderr


def test_lint_pin_width(repo):
    def add(name, requirements):
        folder = repo / "recipes/recipes_wasm" / name
        folder.mkdir()
        (folder / "recipe.yaml").write_text(f"package: {{name: {name}, version: '1.4.2'}}\nrequirements:\n{requirements}")

    # zed is pinned to its major version; "minor" and the run exports of zed itself are stricter
    add("zed", "  run_exports:\n    - ${{ pin_subpackage('zed', upper_bound='x.x') }}\n")
    add("major", "  host: [zed]\n  run:\n    - ${{ pin_compatible('zed') }}\n")
    add("minor", "  host: [zed]\n  run:\n    - ${{ pin_compatible('zed', upper_bound='x.x') }}\n    - ${{ pin_compatible('liba', upper_bound='x.x') }}\n")
    add("exact", "  host: [zed]\n  run:\n    - ${{ pin_compatible('zed', exact=True) }}\n")
    add("per-r", "  host: [r-base]\n  run:\n    - ${{ pin_compatible('r-base', upper_bound='x.x') }}\n")
    (repo / "variant.yaml").write_text("zed: [1.*]\nliba:\n  - 1.0\nr_base:\n  - 4.5.3\n  - 4.6.2\n")
    command = ["emforge", "lint", "--json", "--platform", "emscripten-wasm32", "--config", str(repo / "emforge.toml")]
    found = {p["package"]: p["message"] for p in json.loads(subprocess.run(command, capture_output=True, text=True).stdout) if p["rule"] == "pin-width"}
    assert set(found) == {"zed", "minor"}
    assert found["minor"] == "minor pins zed with upper_bound='x.x', but variant.yaml pins it to 1.*; use upper_bound='x', or change the pin"


def test_licenses(repo):
    def add(name, about, host=""):
        folder = repo / "recipes/recipes_wasm" / name
        folder.mkdir()
        (folder / "recipe.yaml").write_text(f"package: {{name: {name}, version: '1'}}\nrequirements: {{host: [{host}]}}\nabout: {{license: {about}}}\n")

    def run(*command):
        return json.loads(subprocess.run(["emforge", *command, "--json", "--config", str(config)], capture_output=True, text=True).stdout)

    add("gpl-static", "GPL-3.0-or-later")
    add("choice-static", "FTL OR GPL-2.0-only", host="gpl-static")
    add("app", "MIT, license_file: [LICENSE, '${{ PREFIX }}/share/licenses/*/*']", host="choice-static")
    add("gpl-app", "GPL-3.0-only", host="choice-static")
    add("plain", "MIT")
    config = repo / "emforge.toml"
    config.write_text('static = ["gpl-static", "choice-static"]\n' + config.read_text())
    # the code of gpl-static is in both apps, through choice-static; only app does not say so
    inside = {"choice-static": "FTL OR GPL-2.0-only", "gpl-static": "GPL-3.0-or-later"}
    assert run("licenses") == [
        {"package": "app", "license": "MIT", "linked": inside, "flags": ["gpl-static"]},
        {"package": "gpl-app", "license": "GPL-3.0-only", "linked": inside, "flags": []},
    ]
    assert [e["package"] for e in run("licenses", "gpl-app", "plain")] == ["gpl-app"]
    # and only app takes the license files along
    assert [(p["rule"], p["package"]) for p in run("lint")] == [("license", "gpl-app")]


@pytest.mark.parametrize(
    "license, flagged",
    [
        ("GPL-2.0-only WITH GCC-exception-2.0", False),
        ("GPL-2.0-only WITH Classpath-exception-2.0", False),
        ("LGPL-3.0-only WITH LGPL-3.0-linking-exception", False),
        ("GPL-2.0-only WITH GCC-exception-2.0 AND GPL-3.0-only", True),
        ("GPL-3.0-only WITH Bison-exception-2.2", True),  # about generated code, not linking
    ],
)
def test_licenses_linking_exception(license, flagged):
    config = SimpleNamespace(static=["lib-static"], header_only=[])
    lib = SimpleNamespace(name="lib-static", license=license, requirements={"host": [], "run": []})
    app = SimpleNamespace(name="app", license="MIT", requirements={"host": ["lib-static"], "run": []})
    assert linked.licenses(config, [lib, app])[0]["flags"] == (["lib-static"] if flagged else [])


def test_lint_code_lists(repo):
    config = repo / "emforge.toml"
    config.write_text('static = ["liba", "gone-static"]\nheader_only = ["nope"]\n' + config.read_text())
    command = ["emforge", "lint", "--json", "--config", str(config)]
    found = [p["package"] for p in json.loads(subprocess.run(command, capture_output=True, text=True).stdout) if p["rule"] == "code-list"]
    assert found == ["gone-static", "nope"]


def test_upload_dry_run(repo):
    package = repo / "output" / "emscripten-wasm32" / "liba-1.0-h_0.conda"
    package.parent.mkdir(parents=True)
    package.write_text("")
    (repo / "output" / "bld").mkdir()
    # a package whose test failed is never uploaded
    (repo / "output" / "broken").mkdir()
    (repo / "output" / "broken" / "libb-1.0-h_0.conda").write_text("")
    # a downloaded source is not a package
    (repo / "output" / "src_cache").mkdir()
    (repo / "output" / "src_cache" / "abc_expat-2.6.4.tar.bz2").write_text("")
    result = emforge(repo, "upload", "--dry-run")
    assert result == {"channel": "test-channel", "packages": [str(package)], "existing": []}
    assert emforge(repo, "upload", "osx-arm64", "--dry-run")["packages"] == []

    # what the channel has is not uploaded again
    channel = repo.parent / "channel" / "emscripten-wasm32"
    channel.mkdir(parents=True)
    (channel / package.name).write_text("")
    config = repo / "emforge.toml"
    config.write_text(config.read_text().replace("https://prefix.dev/emscripten-forge/does-not-exist", channel.parent.as_uri()))
    assert emforge(repo, "upload", "--dry-run") == {"channel": "test-channel", "packages": [], "existing": [str(package)]}


def test_prune(repo):
    local = repo / "output" / "emscripten-wasm32"
    local.mkdir(parents=True)
    names = [
        "liba-1.0-habc_1.conda",  # the channel has build 2 of this variant
        "liba-1.0-hdef_1.conda",  # another variant: only local
        "libb-1.0-habc_0.conda",  # the channel has libb 1.1
        "libc-2.0-habc_0.conda",  # the channel has libc 1.0 only
        "libd-1.0-habc_3.conda",  # the same file is on the channel, not yet in its index
    ]
    for name in names:
        (local / name).write_text("")
    (local / "repodata.json").write_text("{}")
    channel = repo.parent / "channel" / "emscripten-wasm32"
    channel.mkdir(parents=True)
    index = {"packages.conda": {n: {} for n in ["liba-1.0-habc_2.conda", "libb-1.1-habc_0.conda", "libc-1.0-habc_0.conda"]}}
    (channel / "repodata.json").write_text(json.dumps(index))
    (channel / "libd-1.0-habc_3.conda").write_text("")
    config = repo / "emforge.toml"
    config.write_text(config.read_text().replace("https://prefix.dev/emscripten-forge/does-not-exist", channel.parent.as_uri()))

    gone = {str(local / n) for n in ["liba-1.0-habc_1.conda", "libb-1.0-habc_0.conda", "libd-1.0-habc_3.conda"]}
    result = emforge(repo, "prune", "--dry-run")
    assert set(result["removed"]) == gone and result["kept"] == 2
    assert (local / "liba-1.0-habc_1.conda").exists()

    emforge(repo, "prune")
    assert sorted(p.name for p in local.iterdir()) == ["liba-1.0-hdef_1.conda", "libc-2.0-habc_0.conda"]


def test_prune_channel_dry_run(repo):
    def record(name, version, build, depends=()):
        return f"{name}-{version}-{build}.conda", {
            "name": name, "version": version, "build": build,
            "build_number": int(next(t for t in reversed(build.split("_")) if t.isdigit())), "depends": list(depends)}

    wasm = dict([
        record("liba", "1.0", "py314h1111111_0", ["libe ==1.0 py314h5555555_0"]),  # older: goes, its pin keeps nothing
        record("liba", "1.0", "py314h1111111_1"),  # older: goes
        record("liba", "1.0", "py314h1111111_2"),  # newest: stays
        record("liba", "1.0", "py315h2222222_0"),  # another tag (Python): stays
        record("liba", "0.9", "py314h1111111_0"),  # another version: stays
        record("python", "3.14.0", "h_3dee405_9_cp314"),  # older: goes
        record("python", "3.14.0", "h_3dee405_10_cp314"),
        # build 2 exists for one variant only: both variants of build 1 stay
        record("libt", "1.0", "h0000001_1"),
        record("libt", "1.0", "h0000002_1"),
        record("libt", "1.0", "h0000001_2"),
        # the hash changes with every build (it pins a sibling exactly): older builds go
        record("libpd", "1.0", "py314haaaaaaa_1", ["libp ==1.0 py314hbbbbbbb_1"]),
        record("libpd", "1.0", "py314hccccccc_2", ["libp ==1.0 py314hbbbbbbb_2"]),
        record("libp", "1.0", "py314hbbbbbbb_1"),
        record("libp", "1.0", "py314hbbbbbbb_2"),
        record("libb", "1.0", "h0b0b0b0_0", ["libd 1.0 h0d0d0d0_0"]),  # older, but libc pins it: stays
        record("libb", "1.0", "h0b0b0b0_1"),
        record("libc", "1.0", "h0c0c0c0_0", ["libb ==1.0 h0b0b0b0_0", "liba >=1.0", "libn 1.0 pyh0e0e0e0_0"]),
        record("libd", "1.0", "h0d0d0d0_0"),  # older, but the kept libb pins it: stays
        record("libd", "1.0", "h0d0d0d0_1"),
        record("libe", "1.0", "py314h5555555_0"),  # older: goes
        record("libe", "1.0", "py314h5555555_1"),
    ])
    noarch = dict([record("libn", "1.0", "pyh0e0e0e0_0"), record("libn", "1.0", "pyh0e0e0e0_1")])  # pinned from wasm32
    channel = repo.parent / "channel"
    for subdir, packages in [("emscripten-wasm32", wasm), ("noarch", noarch)]:
        (channel / subdir).mkdir(parents=True)
        (channel / subdir / "repodata.json").write_text(json.dumps({"packages.conda": packages}))
    config = repo / "emforge.toml"
    config.write_text(config.read_text().replace("https://prefix.dev/emscripten-forge/does-not-exist", channel.as_uri()))

    result = emforge(repo, "prune-channel", "--dry-run")
    w = "emscripten-wasm32/"
    assert result == {
        "channel": "test-channel",
        "deleted": [w + "liba-1.0-py314h1111111_0.conda", w + "liba-1.0-py314h1111111_1.conda",
                    w + "libe-1.0-py314h5555555_0.conda", w + "libp-1.0-py314hbbbbbbb_1.conda",
                    w + "libpd-1.0-py314haaaaaaa_1.conda", w + "python-3.14.0-h_3dee405_9_cp314.conda"],
        "partial": [w + "libt-1.0-h0000001_1.conda", w + "libt-1.0-h0000002_1.conda"],
        "required": [
            {"package": w + "libb-1.0-h0b0b0b0_0.conda", "by": w + "libc-1.0-h0c0c0c0_0.conda"},
            {"package": w + "libd-1.0-h0d0d0d0_0.conda", "by": w + "libb-1.0-h0b0b0b0_0.conda"},
            {"package": "noarch/libn-1.0-pyh0e0e0e0_0.conda", "by": w + "libc-1.0-h0c0c0c0_0.conda"},
        ],
    }
    assert emforge(repo, "prune-channel", "--name", "python", "--dry-run")["deleted"] == [w + "python-3.14.0-h_3dee405_9_cp314.conda"]
    assert emforge(repo, "prune-channel", "noarch", "--dry-run") == {
        "channel": "test-channel", "deleted": [], "partial": [],
        "required": [{"package": "noarch/libn-1.0-pyh0e0e0e0_0.conda", "by": w + "libc-1.0-h0c0c0c0_0.conda"}]}


def test_copy(repo, tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    index = {}
    for file, name in [
        ("linux-64/mytool-1.0-h1_0.conda", "mytool"),
        ("noarch/mytool-1.0-h2_0.conda", "mytool"),
        ("emscripten-wasm32/mytool-1.0-h3_0.conda", "mytool"),
        ("linux-64/mytool-extra-1.0-h1_0.conda", "mytool-extra"),
        ("linux-64/there-1.0-h1_0.conda", "there"),
        ("linux-64/bad-1.0-h1_0.conda", "bad"),
    ]:
        subdir, file_name = file.split("/")
        (source / subdir).mkdir(parents=True, exist_ok=True)
        (source / file).write_text(file)
        sha256 = "0" * 64 if name == "bad" else hashlib.sha256(file.encode()).hexdigest()
        index.setdefault(subdir, {})[file_name] = {"name": name, "sha256": sha256}
    for subdir, packages in index.items():
        (source / subdir / "repodata.json").write_text(json.dumps({"packages.conda": packages}))
    (target / "linux-64").mkdir(parents=True)
    (target / "linux-64/there-1.0-h1_0.conda").write_text("")
    # a rattler-build that "uploads" by writing down its arguments and the file;
    # it renders for real
    uploads = tmp_path / "uploads"
    fake = tmp_path / "fake-rattler-build"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "if '--render-only' in sys.argv:\n"
        f"    os.execv({shutil.which('rattler-build')!r}, sys.argv)\n"
        f"open({str(uploads)!r}, 'a').write(' '.join(sys.argv[1:-1]) + ' ' + open(sys.argv[-1]).read() + '\\n')\n"
    )
    fake.chmod(0o755)
    config = repo / "emforge.toml"
    config.write_text(f'rattler_build = "{fake}"\n' + config.read_text())

    def copy(*args):
        cmd = ["emforge", "copy", *args, "--from", source.as_uri(), "--to", target.as_uri(), "--json", "--config", str(config)]
        run = subprocess.run(cmd, capture_output=True, text=True)
        return run.returncode, json.loads(run.stdout) if run.stdout else None, run.stderr

    wasm, linux, noarch = "emscripten-wasm32/mytool-1.0-h3_0.conda", "linux-64/mytool-1.0-h1_0.conda", "noarch/mytool-1.0-h2_0.conda"
    upload = f"upload prefix --skip-existing --channel {target.as_uri()} "

    # --dry-run: the uploads are only printed
    code, result, stderr = copy("mytool", "there", "--dry-run")
    assert code == 0 and not uploads.exists()
    assert result == {"from": source.as_uri(), "to": target.as_uri(), "copied": [wasm, linux, noarch],
                      "existing": ["linux-64/there-1.0-h1_0.conda"], "failed": [], "missing": []}
    assert stderr.count(upload) == 3
    assert copy("mytool", "--platform", "noarch", "--dry-run")[1]["copied"] == [noarch]
    # an exact file, also outside of --platform
    assert copy(linux, "--platform", "noarch", "--dry-run")[1]["copied"] == [linux]
    # a folder stands for the packages of its recipes: mytool is native there, so not the wasm one
    assert copy("--recipes", "recipes/recipes_native", "--dry-run")[1]["copied"] == [linux, noarch]

    # a wrong checksum and an unknown name are reported, the rest is copied
    code, result, _ = copy("bad", "mytool", "nope", "linux-64/nope-1.0-h1_0.conda")
    assert code == 1
    assert result["copied"] == [wasm, linux, noarch] and result["missing"] == ["nope", "linux-64/nope-1.0-h1_0.conda"]
    (failed,) = result["failed"]
    assert failed["package"] == "linux-64/bad-1.0-h1_0.conda" and "sha256" in failed["error"] and "run the same" in failed["error"]
    assert uploads.read_text().splitlines() == [upload + wasm, upload + linux, upload + noarch]

    # nothing asked for; a source without packages
    assert "nothing to copy" in copy()[2]
    assert "check --from" in copy("mytool", "--platform", "osx-64")[2]


def test_delete_dry_run(repo):
    result = emforge(repo, "delete", "noarch/foo-1.0-h123_0.conda", "--dry-run")
    assert result == {"channel": "test-channel", "packages": ["noarch/foo-1.0-h123_0.conda"]}
    bad = subprocess.run(
        ["emforge", "delete", "foo-1.0-h123_0.conda", "--dry-run", "--config", str(repo / "emforge.toml")],
        capture_output=True,
        text=True,
    )
    assert bad.returncode != 0 and "<platform folder>/<file name>" in bad.stderr


def test_platform_native_selects_native_recipes_only(repo):
    assert [o["name"] for o in emforge(repo, "list", "--platform", "native")] == ["mytool"]
