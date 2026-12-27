"""`emforge report`, on results written by hand; nothing is built."""

import json
import subprocess

from emforge.report import markdown, warnings


def package(name="foo", build="py314h1111111_1", *, depends=(), compiled=1, size=1_000_000, flavor="nothreads", old=None, **more):
    entry = {"platform": "emscripten-wasm32", "name": name, "version": "1.0", "build": build, "flavor": flavor, "size": size, "extracted": size}
    return entry | {"depends": list(depends), "compiled": compiled, "new": old is None, "old": old} | more


def before(**more):
    return {"version": "0.9", "build": "py314h1111111_0", "size": 1_000_000, "extracted": 1_000_000, "depends": [], "compiled": 1} | more


def found(*packages):
    return [(w["package"], w["rule"], w["message"], len(w["builds"])) for w in warnings(list(packages))]


def test_warnings():
    assert found(package(), package(old=before())) == []
    # silently pure Python: in every variant, so one warning
    [warning] = found(package(compiled=0), package(build="py315h1111111_1", compiled=0, old=before(compiled=0)))
    assert warning[:2] == ("foo", "not-compiled") and warning[3] == 2
    assert found(package(compiled=0, flavor=None)) == []  # uses no compiler
    assert found(package(compiled=2, old=before(compiled=5))) == [("foo", "compiled-lost", "compiled files: 5 -> 2", 1)]
    assert found(package(compiled=0, old=before(compiled=None)))[0][1] == "not-compiled"  # the old one was not downloaded
    # dependencies; the pin on a package of the same recipe follows its version
    then = before(depends=["numpy >=2.2,<3", "python", "libfoo ==0.9 h1_0", "bar <2"])
    now = package(depends=["python", "libfoo ==1.0 h2_0", "bar <3", "zlib"], old=then)
    assert [w[2] for w in found(now, package("libfoo"))] == ["dependency changed: bar <2 -> bar <3", "dependency gone: numpy >=2.2,<3", "new dependency: zlib"]
    # size: neither a small part nor a few bytes
    assert found(package(size=1_150_000, old=before()), package(size=3000, old=before(size=1000))) == []
    assert found(package(size=1_300_000, old=before()))[0][2] == ".conda file much larger"
    assert found(package(size=500_000, old=before()))[0][2] == ".conda file much smaller"


BUILDS = [
    {"recipe": "recipes/a", "where": "recipes/a (emscripten-wasm32)", "status": "built", "seconds": 60, "flavor": "emscripten"},
    {"recipe": "recipes/b", "where": "recipes/b (emscripten-wasm32)", "status": "failed", "seconds": 600, "flavor": "emscripten-mt", "log_tail": ["x"] * 40 + ["\x1b[31merror: no `foo`"]},
    {"recipe": "recipes/c", "where": "recipes/c (native)", "status": "skipped", "machine": "Linux"},
]


def test_report(tmp_path):
    build = {"packages": ["a", "b"], "builds": BUILDS, "failed": []}
    sizes = {"packages": [package(compiled=0)], "existing": [], "notes": []}
    for name, content in {"build": build, "sizes": sizes, "again": sizes}.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(content))

    def run(*args):
        return subprocess.run(["emforge", "report", *args], check=True, capture_output=True, text=True, cwd=tmp_path).stdout

    merged = run("build.json", "sizes.json", "again.json", "--json")
    result = json.loads(merged)
    assert len(result["builds"]) == 3 and len(result["packages"]) == 1 and [w["rule"] for w in result["warnings"]] == ["not-compiled"]
    text = run("build.json", "sizes.json")
    assert text.startswith("**1 recipe build(s) passed, 1 failed, 1 not run; 1 warning(s)**")
    assert text.index("#### Failed") < text.index("#### Not run") < text.index("#### Worth a look") < text.index("Build times") < text.index("Package sizes")
    assert "\nerror: no 'foo'\n```\n" in text and text.count("\nx") == 29 and "- `recipes/c (native), Linux`" in text
    assert text.index("- 10.0 min: `recipes/b (emscripten-wasm32), emscripten-mt`") < text.index("- 1.0 min")
    assert text.count("<details>") == text.count("</details>")
    # a recipe that fails in several jobs: one log
    other = BUILDS[1] | {"where": "recipes/b (emscripten-wasm64)"}
    twice = "\n".join(markdown(result | {"builds": [*BUILDS, other]}))
    assert twice.count("```text") == 1 and "2 failed" in twice and "- `recipes/b (emscripten-wasm64), emscripten-mt`" in twice.split("```text")[0]
    # its own result can be read again
    (tmp_path / "merged.json").write_text(merged)
    assert run("merged.json") == text
    (tmp_path / "empty.json").write_text(json.dumps({"packages": [], "builds": []}))
    assert run("empty.json") == "No packages were built.\n"


def test_untrusted():
    """A pull request writes the JSON: its texts stay text in the comment, and it stays short enough."""
    evil = "a`|b\n```\n</details>\n# @someone <img src=x> [x](https://example.com) \u202e"
    build = {"recipe": evil, "where": evil, "status": "failed", "seconds": 1, "flavor": evil, "log_tail": [evil, "```", "~~~"], "problems": [{"package": evil, "message": evil}]}
    result = {"builds": [build, build | {"status": "skipped"}], "packages": [package(evil, depends=[evil], old=before())], "existing": [], "notes": []}
    result["warnings"] = warnings(result["packages"])
    lines = markdown(result)
    assert all("\n" not in line and "\u202e" not in line for line in lines)
    fences = [i for i, line in enumerate(lines) if line.startswith("```")]
    assert len(fences) == 2 and not any("`" in line for line in lines[fences[0] + 1 : fences[1]])
    outside = lines[: fences[0]] + lines[fences[1] + 1 :]
    assert all(line.count("`") % 2 == 0 for line in outside)
    text = "\n".join(part for line in outside for part in line.split("`")[::2])  # what is not in a code span
    assert not any(bad in text for bad in ("example.com", "@", "<img")) and text.count("<details>") == text.count("</details>")

    many = [build | {"recipe": str(i % 100), "log_tail": ["y" * 1000] * 100} for i in range(1000)]
    result |= {"builds": many, "packages": [package(f"p{i}", compiled=0) for i in range(2000)]}
    result["warnings"] = warnings(result["packages"])
    assert len("\n".join(markdown(result))) < 65_000
