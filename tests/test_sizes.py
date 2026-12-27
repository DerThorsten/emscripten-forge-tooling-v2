"""`emforge sizes`, on fake packages and a fake channel; nothing is built."""

import hashlib
import io
import json
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

from emforge.sizes import table

DATA = Path(__file__).parent / "data" / "repo"
WASM = "emscripten-wasm32"


def tar_zst(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:zst") as tar:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
        link = tarfile.TarInfo("bin/link")
        link.type, link.linkname = tarfile.SYMTYPE, "foo"
        tar.addfile(link)
    return buffer.getvalue()


def make(folder: Path, name: str, version: str, build: str, extracted: int, flavor: str | None = None) -> dict:
    """Write a package that installs `extracted` bytes; returns its record in an index."""
    index = {"name": name, "version": version, "build": build, "build_number": int(build.rsplit("_", 1)[1]),
             "depends": [f"emscripten-abi ==7.0.5 {flavor}_*"] if flavor else []}
    folder.mkdir(parents=True, exist_ok=True)
    stem = f"{name}-{version}-{build}"
    info = {"info/index.json": json.dumps(index).encode(), "info/paths.json": b'{"paths": []}'}
    with zipfile.ZipFile(folder / f"{stem}.conda", "w") as archive:
        archive.writestr(f"info-{stem}.tar.zst", tar_zst(info))
        archive.writestr(f"pkg-{stem}.tar.zst", tar_zst({"bin/foo": b"x" * (extracted - 1), "bin/bar": b"y"}))
    data = (folder / f"{stem}.conda").read_bytes()
    return index | {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


@pytest.fixture
def repo(tmp_path):
    shutil.copytree(DATA, tmp_path / "repo")
    config = tmp_path / "repo" / "emforge.toml"
    config.write_text(config.read_text().replace("https://prefix.dev/emscripten-forge/does-not-exist", (tmp_path / "channel").as_uri()))
    return tmp_path / "repo"


def run(repo, *args):
    cmd = ["emforge", "sizes", *args, "--config", str(repo / "emforge.toml")]
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout


def write_index(folder: Path, records: list[dict]):
    files = {f"{r['name']}-{r['version']}-{r['build']}.conda": r for r in records}
    (folder / "repodata.json").write_text(json.dumps({"packages.conda": files}))


def test_sizes(repo, tmp_path):
    output, channel = repo / "output" / WASM, tmp_path / "channel" / WASM
    records = [
        make(channel, "foo", "1.0", "py314h1111111_0", 1000, "nothreads"),
        make(channel, "foo", "1.0", "py314h1111111_1", 2000, "nothreads"),  # <- replaced
        make(channel, "foo", "1.0", "py314h2222222_1", 9000, "pthreads"),  # another flavor
        make(channel, "foo", "1.0", "py315h3333333_1", 9000, "nothreads"),  # another tag
        make(channel, "foo", "2.0", "py314h1111111_0", 9000, "nothreads"),  # newer than ours
        make(channel, "same-name", "1.0", "h1111111_0", 1000),
        make(channel, "copied", "1.0", "h1111111_0", 1000),
        make(channel, "large", "1.0", "h1111111_0", 1000) | {"size": 400_000_000},
    ]
    write_index(channel, records)
    make(output, "foo", "1.1", "py314h4444444_0", 3000, "nothreads")
    make(output, "same-name", "1.0", "h1111111_0", 1500)  # rebuilt without a new build number
    make(output, "brandnew", "1.0", "h1111111_0", 2_500_000)
    make(output, "large", "1.0", "h1111111_1", 1000)
    shutil.copy(channel / "copied-1.0-h1111111_0.conda", output)
    make(repo / "output" / "noarch", "mytool", "1.0", "h1111111_0", 1000)  # from recipes_native: not reported

    result = json.loads(run(repo, "--json"))
    assert result["existing"] == [f"{WASM}/copied-1.0-h1111111_0.conda"] and result["notes"] == []
    packages = {p["name"]: p for p in result["packages"]}
    assert list(packages) == ["brandnew", "foo", "large", "same-name"]
    assert packages["foo"] == {
        "platform": WASM, "name": "foo", "version": "1.1", "build": "py314h4444444_0", "flavor": "nothreads",
        "size": (output / "foo-1.1-py314h4444444_0.conda").stat().st_size, "extracted": 3000, "new": False,
        "largest": [["bin/foo", 2999], ["bin/bar", 1]], "endings": {"": 3000}, "compiled": 0, "depends": ["emscripten-abi ==7.0.5 nothreads_*"],
        "old": {"version": "1.0", "build": "py314h1111111_1", "size": records[1]["size"], "extracted": 2000,
                "compiled": 0, "depends": ["emscripten-abi ==7.0.5 nothreads_*"]},
    }
    assert packages["brandnew"]["new"] and packages["brandnew"]["old"] is None
    assert packages["same-name"]["old"]["extracted"] == 1000
    assert packages["large"]["old"] == {
        "version": "1.0", "build": "h1111111_0", "size": 400_000_000, "extracted": None, "compiled": None, "depends": []}
    # nothing is downloaded
    assert json.loads(run(repo, "--json", "--dry-run"))["packages"][1]["old"]["extracted"] is None

    markdown = run(repo, WASM, "--markdown")
    assert "| 2.5 MB | new package |  |" in markdown and "| 400.0 MB | not measured |" in markdown and "| +50.0 % |" in markdown
    assert markdown.splitlines()[-1].startswith("Total: 4 package(s)")
    # the contents of one build per package name
    assert markdown.count("<details>") == 4 and "- `bin/foo`: 3.0 KB" in markdown and "\n- `no ending`: 3.0 KB\n" in markdown
    assert "foo 1.1 py314h4444444_0" in run(repo)
    assert run(repo, "noarch").strip() == "No packages were built."


def test_unreadable_index_and_download(repo, tmp_path):
    make(repo / "output" / WASM, "foo", "1.0", "h1111111_0", 1000)
    index = tmp_path / "channel" / WASM / "repodata.json"
    index.mkdir(parents=True)  # opening a folder is an error other than "not found"
    result = json.loads(run(repo, "--json"))
    [package] = result["packages"]
    assert package["extracted"] == 1000 and package["old"] is None and not package["new"]
    assert "cannot be read" in result["notes"][0]
    assert "not compared" in run(repo, "--markdown")

    index.rmdir()
    old = make(index.parent, "foo", "0.9", "h1111111_0", 1000)
    write_index(index.parent, [old])
    (index.parent / "foo-0.9-h1111111_0.conda").unlink()
    result = json.loads(run(repo, "--json"))
    assert result["packages"][0]["old"] == {
        "version": "0.9", "build": "h1111111_0", "size": old["size"], "extracted": None, "compiled": None, "depends": []}
    assert "cannot be downloaded" in result["notes"][0]


def test_merge(repo, tmp_path):
    for i, platform in enumerate(["emscripten-wasm64", WASM]):
        shutil.rmtree(repo / "output", ignore_errors=True)
        make(repo / "output" / platform, "foo", "1.0", "h1111111_0", 1000)
        make(repo / "output" / "linux-64", "tool", "1.0", "h1111111_0", 1000)  # native: built by both jobs
        (tmp_path / f"{i}.json").write_text(run(repo, "--json"))
    files = [str(tmp_path / "0.json"), str(tmp_path / "1.json")]
    merged = json.loads(run(repo, "--from-json", *files, "--json"))
    assert [(p["platform"], p["name"]) for p in merged["packages"]] == [(WASM, "foo"), ("emscripten-wasm64", "foo"), ("linux-64", "tool")]
    assert "Total: 3 package(s)" in run(repo, "--from-json", *files, "--markdown")


def test_markdown_of_untrusted_json():
    """A pull request writes the JSON: its texts stay text in the comment."""
    evil = "a`|b\n\n# @someone <img src=x> [x](https://example.com) \u202e"
    old = {"version": evil, "build": evil, "size": 1, "extracted": 1}
    package = {"platform": evil, "name": evil, "version": evil, "build": evil, "flavor": evil, "size": 1, "extracted": 1, "new": False, "old": old}
    lines = table({"packages": [package], "existing": [evil], "notes": [evil]}, markdown=True)
    assert len(lines) == 9  # platform, "", header, line, row, "", note, "", totals
    assert not set("\n@<#[\u202e") & set("".join(lines))
    row = lines[4]
    assert row.count("|") == 9 and row.count("`") == 4 and lines[0].count("`") == lines[6].count("`") == 2
    # (a link outside of code would be clickable)
    assert all("example.com" not in part for line in lines for part in line.split("`")[::2])
    with pytest.raises(TypeError):  # sizes are numbers
        table({"packages": [package | {"size": evil}], "existing": [], "notes": []}, markdown=True)
    # the contents: only our own tags are HTML
    package |= {"largest": [[evil, 1]], "endings": {evil: 1}}
    details = table({"packages": [package], "existing": [], "notes": []}, markdown=True)[6:-1]
    assert details[0].startswith("<details><summary>`") and details[-2] == "</details>" and len(details) == 10
    assert not set("\n@<#[\u202e") & set("".join(details).replace("<details><summary>", "").replace("</summary>", "").replace("</details>", ""))
    assert all("example.com" not in part for line in details for part in line.split("`")[::2])
    many = table({"packages": [package] * 1000, "existing": [], "notes": []}, markdown=True)
    assert len("\n".join(many)) < 1000 and many[-1].startswith("Total: 1000")
