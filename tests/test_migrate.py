"""`migrate` with the real git, the real render and the fake `gh` of test_bump_pull_requests.py."""

import json
import re

import pytest
from test_automerge import BOT, commit, job, merge
from test_bump import repo  # noqa: F401  (fixture)
from test_bump_pull_requests import github  # noqa: F401

import emforge
from emforge import Error, cli
from emforge.migrate import raise_number

RECIPE = """package:
  name: {name}
  version: "1.0"
build:
  number: 3  # a comment
requirements:
  {kind}:
"""


@pytest.fixture
def channel(monkeypatch):
    """The package files on the channel, as (platform folder, file name)."""
    files = set()
    monkeypatch.setattr(emforge.api, "_on_channel", lambda config, platform, name: (platform, name) in files)
    return files


def add(github, name, *needs, kind="host"):  # noqa: F811
    folder = github.root / "recipes/recipes_wasm" / name
    folder.mkdir()
    (folder / "recipe.yaml").write_text(RECIPE.format(name=name, kind=kind) + "".join(f"    - {n}\n" for n in needs))


def publish(github, channel, *names):  # noqa: F811
    packages = emforge.list_packages(*names, config=github.root / "emforge.toml")
    channel.update((p["platform"], f"{p['name']}-{p['version']}-{p['build_string']}.conda") for p in packages)


def pin(github, value):  # noqa: F811
    (github.root / "variant.yaml").write_text(f"zlib:\n  - {value}\n")


@pytest.fixture
def migration(github, channel):  # noqa: F811
    """Everything is published with zlib 1.3, then the pin becomes 2: `low` and `high` use zlib, `high` needs `low`, `other` does not use it."""
    config = github.root / "emforge.toml"
    config.write_text('bot = "the-bot"\n' + config.read_text())
    for name, needs in {"low": ["zlib"], "high": ["zlib", "low"], "other": ["low"]}.items():
        add(github, name, *needs)
    pin(github, "1.3")
    commit(github, "recipes")
    publish(github, channel)
    assert run(github) == {}
    pin(github, "2")
    commit(github, "zlib 2")
    return github


def run(github, *names, **kwargs):  # noqa: F811
    """Package -> its entry, without the pkgc of the test data (it uses zlib too)."""
    result = emforge.migrate(*names, config=github.root / "emforge.toml", **kwargs)
    return {r["packages"][0]: r for r in result["recipes"] if r["packages"] != ["pkgc"]}


def statuses(github, *names, **kwargs):  # noqa: F811
    return {name: r["status"] for name, r in run(github, *names, **kwargs).items()}


def existing(github, *found):  # noqa: F811
    (github.gh / "existing.json").write_text(json.dumps(found))


def as_pull_request(github, number, name, branch, state="OPEN"):  # noqa: F811
    return {
        "number": number, "state": state, "isCrossRepository": False, "title": name, "url": f"https://github.com/pull/{number}",
        "author": BOT, "headRefName": branch, "headRefOid": github.git("rev-parse", "main"), "isDraft": False, "mergeable": "MERGEABLE",
        "labels": [{"name": "migration"}, {"name": "automerge"}], "files":[{"path": f"recipes/recipes_wasm/{name}/recipe.yaml"}],
        "statusCheckRollup": [job("linux (emscripten-wasm32)"), job("linux (emscripten-wasm64)")],
    }


def test_raise_number():
    assert raise_number("build:\n  number: 9  # why\n") == "build:\n  number: 10  # why\n"
    assert raise_number("context:\n  build_number: 0\nbuild:\n  number: ${{ build_number }}\n").startswith("context:\n  build_number: 1\n")
    assert raise_number("build:\n  script: x\n") is None
    assert raise_number("  number: 1\n  number: 2\n") is None


def test_finds_what_a_pin_changes(migration):
    found = run(migration)
    assert {name: r["status"] for name, r in found.items()} == {"low": "ready", "high": "waiting"}  # not `other`
    assert found["high"]["reason"] == "needs packages that are not on the channel yet: low"
    assert [f.split("/")[0] for f in found["low"]["missing"]] == ["emscripten-wasm32", "emscripten-wasm64"]
    assert list(run(migration, "high")) == ["high"]
    with pytest.raises(Error, match="unknown package"):
        run(migration, "nope")
    with pytest.raises(Error, match="--max-missing"):
        run(migration, max_missing=1)


def test_a_migration_from_start_to_end(migration, channel):
    found = run(migration, "low", "high", pull_requests=True)
    assert [r["status"] for r in found.values()] == ["opened", "waiting"]
    branch = found["low"]["branch"]
    assert re.fullmatch(r"migrate/low-[0-9a-f]{8}", branch)
    (created,) = migration.created()
    assert created[5] == "migrate: low (zlib 1.3 -> 2)" and created[-2:] == ["--label", "migration,automerge"]
    data = json.loads(created[7].split("```json\n")[1].split("```")[0])
    assert data["pins"] == {"zlib": [["1.3"], ["2"]]} and data["recipes"] == ["recipes/recipes_wasm/low"] and len(data["missing"]) == 2
    assert migration.git("diff", "--name-only", "main", branch) == "recipes/recipes_wasm/low/recipe.yaml"
    assert "number: 4  # a comment" in migration.git("show", f"{branch}:recipes/recipes_wasm/low/recipe.yaml")
    migration.assert_back_on_main()

    # merged, but only one platform is published: not opened again with another number
    migration.git("merge", "-q", "--ff-only", branch)
    existing(migration, as_pull_request(migration, 7, "low", branch, "MERGED") | {"headRefName": branch})
    packages = emforge.list_packages("low", platform="emscripten-wasm32", config=migration.root / "emforge.toml")
    channel.update((p["platform"], f"{p['name']}-{p['version']}-{p['build_string']}.conda") for p in packages)
    low = run(migration, "low", pull_requests=True)["low"]
    assert low["status"] == "skipped" and "#7, merged" in low["reason"] and "publish run" in low["reason"]

    publish(migration, channel, "low")
    assert statuses(migration, "low", "high", pull_requests=True) == {"high": "opened"}
    publish(migration, channel)
    assert run(migration) == {}


def test_native_recipes_on_linux_only(migration, monkeypatch):
    folder = migration.root / "recipes/recipes_native/tool"
    folder.mkdir()
    (folder / "recipe.yaml").write_text(RECIPE.format(name="tool", kind="host") + "    - zlib\n")
    add(migration, "user", "zlib", "tool", kind="build")
    commit(migration, "a native recipe and one that needs it")
    monkeypatch.setattr(emforge.api, "_on_linux", lambda: True)
    found = run(migration, "tool", "user", pull_requests=True, dry_run=True)
    assert {name: r["status"] for name, r in found.items()} == {"tool": "would open", "user": "waiting"}
    old = as_pull_request(migration, 7, "tool", "migrate/tool-00000000") | {"files": [{"path": "recipes/recipes_native/tool/recipe.yaml"}]}
    existing(migration, old)
    config = migration.root / "emforge.toml"
    assert [p["number"] for p in emforge.migrate(pull_requests=True, dry_run=True, config=config)["closed"]] == [7]

    monkeypatch.setattr(emforge.api, "_on_linux", lambda: False)
    assert statuses(migration, "tool", "user") == {"tool": "ready", "user": "waiting"}
    assert statuses(migration, "tool", "user", pull_requests=True, dry_run=True) == {"user": "waiting"}
    assert emforge.migrate(pull_requests=True, dry_run=True, config=config)["closed"] == []


def test_a_migration_file(github, channel, monkeypatch):  # noqa: F811
    """base-static changed without a new pin: what has its code inside is built again, in order, and then the file goes."""
    config = github.root / "emforge.toml"
    config.write_text('bot = "the-bot"\nstatic = ["base-static", "mid-static"]\n' + config.read_text())
    add(github, "base-static")
    add(github, "mid-static", "base-static")  # passes the code on
    add(github, "app", "mid-static")  # has the code inside
    add(github, "user", "app")  # does not
    add(github, "runs", "base-static", kind="run")
    add(github, "old", "base-static <1")  # cannot use it anyway
    commit(github, "recipes")
    publish(github, channel)
    built = dict.fromkeys(channel, 1_000)  # (file -> when it was built, ms)
    index = lambda config, subdir: {"packages.conda": {name: {"timestamp": at} for (folder, name), at in built.items() if folder == subdir}}  # noqa: E731
    monkeypatch.setattr(emforge.api, "_channel_index", index)

    def rebuilt(*names):
        publish(github, channel, *names)
        built.update(dict.fromkeys(channel - set(built), 3_000_000))

    assert emforge.migrate(config=config) == {"recipes": [], "closed": [], "migrations": [], "pins": []}
    (github.root / "migrations").mkdir()
    (github.root / "migrations/base.yaml").write_text("# its patch changed the ABI\npackage: base-static\ndate: 1970-01-01T00:30:00  # UTC\n")
    commit(github, "migration")
    result = emforge.migrate(config=config)
    assert statuses(github) == {"mid-static": "ready", "app": "waiting", "runs": "ready"}
    recipes = [f"recipes/recipes_wasm/{name}" for name in ("app", "mid-static", "runs")]
    blocked = [{"recipe": "recipes/recipes_wasm/old", "requires": "base-static <1"}]
    expected = {"file": "migrations/base.yaml", "package": "base-static", "date": "1970-01-01T00:30:00+00:00", "stale": recipes, "blocked": blocked, "status": "running"}
    assert result["migrations"] == [expected]

    found = run(github, pull_requests=True)
    assert {name: r["status"] for name, r in found.items()} == {"mid-static": "opened", "app": "waiting", "runs": "opened"}
    assert [created[5] for created in github.created()] == ["migrate: mid-static (migration of base-static)", "migrate: runs (migration of base-static)"]
    for name in ("mid-static", "runs"):
        github.git("merge", "-q", found[name]["branch"])
    rebuilt("mid-static", "runs")
    assert statuses(github) == {"app": "ready"}
    branch = run(github, pull_requests=True)["app"]["branch"]
    github.git("merge", "-q", branch)
    # app is uploaded but not in the index yet: nothing to do, and not finished by mistake either way
    publish(github, channel, "app")
    assert statuses(github) == {}
    rebuilt()
    (finished,) = emforge.migrate(config=config, pull_requests=True)["migrations"]
    assert finished == expected | {"stale": [], "status": "deleted"}
    assert github.created()[-1][5] == "migration of base-static is finished"
    assert "migrations/base.yaml" in github.git("diff", "--name-only", "main", github.created()[-1][3])
    github.assert_back_on_main()

    (github.root / "migrations/typo.yaml").write_text("package: nope\ndate: 2026-01-01\n")
    with pytest.raises(Error, match="which no recipe produces"):
        emforge.migrate(config=config)
    (github.root / "migrations/typo.yaml").write_text("package: app\n")
    with pytest.raises(Error, match="needs the lines"):
        emforge.migrate(config=config)


def test_a_pin_that_is_behind(github, channel):  # noqa: F811
    """lib and lone are built in 1.0, their pins say 0.x: once 1.0 is published, a pull request moves each pin and adds a migration file."""
    config = github.root / "emforge.toml"
    config.write_text('bot = "the-bot"\n' + config.read_text())
    add(github, "lib")
    add(github, "user", "lib")
    add(github, "lone")
    (github.root / "variant.yaml").write_text("zlib:\n  - 1.3\nlib: [0.9.*]\nlone: [0.*]\nuser: [1.*]\n")
    commit(github, "recipes")
    lib = {"package": "lib", "old": "0.9.*", "new": "1.0.*", "recipe": "recipes/recipes_wasm/lib"}
    lone = {"package": "lone", "old": "0.*", "new": "1.*", "recipe": "recipes/recipes_wasm/lone"}
    waiting = {"status": "waiting", "reason": "1.0 is not on the channel yet"}
    assert emforge.migrate(config=config)["pins"] == [lib | waiting, lone | waiting]

    publish(github, channel)
    assert emforge.migrate(config=config)["pins"] == [lib, lone]
    found = {p["package"]: p for p in emforge.migrate(config=config, pull_requests=True)["pins"]}
    assert {name: p["status"] for name, p in found.items()} == {"lib": "opened", "lone": "opened"}
    for_lib, for_lone = github.created()
    assert for_lib[5] == "pin: lib 0.9.* -> 1.0.*" and for_lib[-2:] == ["--label", "migration"] and "user" in for_lib[7]
    assert for_lone[-2:] == ["--label", "migration,automerge"]  # nothing else is built with it
    branch = found["lib"]["branch"]
    assert re.fullmatch(r"pin/lib-[0-9a-f]{8}", branch)
    assert github.git("diff", "--name-only", "main", branch).split() == ["migrations/lib.yaml", "variant.yaml"]
    assert "lib: [1.0.*]" in github.git("show", f"{branch}:variant.yaml")
    assert github.git("show", f"{branch}:migrations/lib.yaml").startswith("package: lib\ndate: 20")
    github.assert_back_on_main()

    existing(github, as_pull_request(github, 7, "lib", branch, "CLOSED"))  # declined
    found = {p["package"]: p for p in emforge.migrate(config=config, pull_requests=True, dry_run=True)["pins"]}
    assert {name: p["status"] for name, p in found.items()} == {"lib": "skipped", "lone": "would open"}


def test_limit_and_dry_run(migration, channel):
    publish(migration, channel, "low")
    add(migration, "low2", "zlib")
    commit(migration, "low2")
    assert sorted(statuses(migration, "high", "low2", pull_requests=True, dry_run=True, limit=1).values()) == ["ready", "would open"]
    assert not migration.created()
    migration.assert_back_on_main()


def test_recipes_that_need_each_other_share_one(migration):
    add(migration, "a1", "zlib", "b1", kind="run")
    add(migration, "b1", "a1", kind="run")
    commit(migration, "a cycle")
    found = run(migration, "a1", pull_requests=True)
    assert {name: r["status"] for name, r in found.items()} == {"a1": "opened", "b1": "opened"}
    assert found["a1"]["branch"] == found["b1"]["branch"] and len(migration.created()) == 1


@pytest.mark.parametrize("state", ["OPEN", "CLOSED"])
def test_one_that_exists_is_skipped(migration, state):
    branch = run(migration, "low", pull_requests=True, dry_run=True)["low"]["branch"]
    existing(migration, as_pull_request(migration, 7, "low", branch, state))
    assert statuses(migration, "low", pull_requests=True) == {"low": "skipped"}
    pin(migration, "3")  # another pin: another branch
    commit(migration, "zlib 3")
    assert statuses(migration, "low", pull_requests=True) == {"low": "opened"}


def test_a_version_update_wins(migration, capfd):
    branch = run(migration, "low", pull_requests=True, dry_run=True)["low"]["branch"]
    mine, bump = as_pull_request(migration, 7, "low", branch), as_pull_request(migration, 8, "low", "bump/low-2.0")
    existing(migration, mine)
    config = migration.root / "emforge.toml"
    assert emforge.migrate(pull_requests=True, dry_run=True, config=config)["closed"] == []
    existing(migration, mine, bump)
    result = emforge.migrate("low", pull_requests=True, dry_run=True, config=config)
    assert result["recipes"][0]["reason"] == "#8 updates it to a new version"
    assert result["closed"] == []  # (the update may be declined)
    recipe = migration.root / "recipes/recipes_wasm/low/recipe.yaml"
    recipe.write_text(recipe.read_text().replace('"1.0"', '"2.0"'))
    commit(migration, "low 2.0")
    existing(migration, mine)
    result = emforge.migrate("low", pull_requests=True, dry_run=True, config=config)
    assert [p["number"] for p in result["closed"]] == [7]
    assert "dry-run: gh pr close 7" in capfd.readouterr().err
    existing(migration, mine | {"author": {"login": "somebody"}})
    assert emforge.migrate("low", pull_requests=True, dry_run=True, config=config)["closed"] == []


def test_a_refused_pull_request(migration, capfd):
    (migration.gh / "refuse").touch()
    with pytest.raises(SystemExit):
        cli.app(["migrate", "low", "--pull-requests", "--json", "--config", str(migration.root / "emforge.toml")], exit_on_error=False)
    assert json.loads(capfd.readouterr().out)["recipes"][0]["status"] == "failed"
    migration.assert_back_on_main()


def test_automerge_merges_a_migration(migration, monkeypatch):
    monkeypatch.setattr("emforge.github.time.sleep", lambda seconds: None)
    run(migration, "low", pull_requests=True)
    (migration.root / "variant.yaml").write_text("zlib:\n  - 2\nlow:\n  - 1.0\n")  # (pinned itself; its version stays)
    commit(migration, "pin low")
    branch = next(b for b in migration.branches() if "migrate/" in b).removeprefix("refs/heads/")
    found = as_pull_request(migration, 7, "low", branch) | {"headRefOid": migration.git("rev-parse", branch)}
    assert merge(migration, [found]) == ([7], {})
