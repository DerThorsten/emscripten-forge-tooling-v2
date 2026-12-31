"""`emforge verify`: build string and dependencies of a built package must say
what it was built against (emscripten ABI and flavor, Python version)."""

import io
import json
import tarfile
import zipfile

from emforge.verify import read_package, verify

ABI = "emscripten-abi ==7.0.5 nothreads_*"
PY314 = "python_abi 3.14.* *_cp314"
NUMPY = ["lib/python3.14/site-packages/numpy/__init__.py", "lib/python3.14/site-packages/numpy/core.so"]


def package(name="foo-static", build="h123_0", subdir="emscripten-wasm32", depends=(), files=(), licensed=True, **extra):
    files = list(files) + ([f"share/licenses/{name}/LICENSE"] if files and licensed else [])
    return {"name": name, "version": "1.0", "build": build, "subdir": subdir, "depends": list(depends), "files": files} | extra


def rules(*packages, static=("foo-static", "bar-static", "libtorch-static", "meta-static", "h3-py"), header_only=("headers",)):
    return sorted({p["rule"] for p in verify({f"{p['subdir']}/{p['name']}-{p['build']}.conda": p for p in packages}, static, header_only)})


def test_good_packages_pass():
    assert rules(
        package(depends=[ABI], files=["lib/libfoo.a"]),
        package("numpy", "py314h1_0", depends=[ABI, "python", PY314], files=NUMPY),
        package("six", "py314h1_0", depends=["python", PY314], files=["lib/python3.14/site-packages/six.py"]),
        package("headers", files=["include/foo.h"]),
        package("python-ssl", "h_1_9_cp314", depends=[ABI, "python ==3.14.3 *_9_cp314"], files=["lib/python3.14/lib-dynload/_ssl.so"]),
        package("tool", subdir="noarch", files=["bin/tool"]),
        # links libpython, installs nothing into it
        package("runtime", "py314h1_0", depends=[ABI, PY314], files=["lib_js/runtime.wasm"]),
        package("emscripten-abi", "nothreads_2", subdir="noarch"),
        package("emscripten-abi", "pthreads_2", subdir="noarch", track_features="emscripten-abi-p-0"),
    ) == []


def test_compiled_code_needs_the_abi_pin():
    assert rules(package(files=["lib/libfoo.a"])) == ["abi-pin"]
    assert rules(package("foo", files=["lib/libfoo.so"], depends=["emscripten-abi 7.0.5.*"])) == ["abi-pin"]
    assert rules(package(subdir="noarch", depends=[ABI])) == ["abi-pin"]
    mixed = package("bar-static", depends=["emscripten-abi ==8.0.0 nothreads_*"], files=["lib/libbar.a"])
    assert rules(package(depends=[ABI], files=["lib/libfoo.a"]), mixed) == ["abi-version"]


def test_the_abi_package_names_its_flavor():
    assert rules(package("emscripten-abi", "h123_0", subdir="noarch")) == ["abi-flavor"]
    assert rules(package("emscripten-abi", "pthreads_2", subdir="noarch")) == ["abi-flavor"]
    assert rules(package("emscripten-abi", "nothreads_2", subdir="noarch", track_features="x")) == ["abi-flavor"]


def test_a_python_package_is_pinned_to_its_python():
    # what old-repo pull request 9022 had to patch on the channel afterwards
    assert rules(package("numpy", "py314h1_0", depends=[ABI, "python"], files=NUMPY)) == ["python-abi"]
    assert rules(package("numpy", "py314h1_0", depends=[ABI], files=NUMPY)) == ["python-abi"]
    assert rules(package("numpy", "py314h1_0", depends=[ABI, "python_abi 3.15.* *_cp315"], files=NUMPY)) == ["python-abi"]
    assert rules(package("numpy", "h1_0", depends=[ABI, PY314], files=NUMPY)) == ["python-build-string"]
    # python was only a build tool: one useless build per Python version
    assert rules(package("libtorch-static", "py314h1_0", depends=[ABI], files=["lib/libtorch.a"])) == ["python-build-string"]


def test_static_and_header_only_packages_are_listed_and_named():
    archive, header = ["lib/libfoo.a"], ["include/foo.h", "lib/cmake/foo.cmake", "share/doc/foo.md"]
    assert rules(package(depends=[ABI], files=archive), package("headers", files=header), package("meta-static")) == []
    # a static library inside a Python package does not count; one inside an R package does, and it keeps its name
    inside = ["lib/python3.14/site-packages/h3/libh3.a"]
    assert rules(package("h3", "py314h1_0", depends=[ABI, PY314], files=inside)) == []
    assert rules(package("h3-py", "py314h1_0", depends=[ABI, PY314], files=inside)) == ["code-list"]
    assert rules(package("r-hts", depends=[ABI], files=["lib/R/library/Rhtslib/usrlib/libhts.a"]), static=("r-hts",)) == []
    assert rules(package("qepcad", depends=[ABI], files=["lib/qepcad.a"])) == ["code-list", "static-name"]
    assert rules(package("lie", depends=[ABI], files=["share/lie/INFO.a"])) == []
    # the plain name is for a shared build
    assert rules(package("foo", depends=[ABI], files=archive)) == ["code-list", "static-name"]
    assert rules(package("foo", depends=[ABI], files=archive), static=("foo",)) == ["static-name"]
    assert rules(package("new-headers", files=header)) == rules(package("new-headers", subdir="noarch", files=header)) == ["code-list"]
    # listed, but the files say something else
    assert rules(package(depends=[ABI], files=["lib/libfoo.so", "include/foo.h"])) == ["code-list"]
    assert rules(package("headers", depends=[ABI], files=archive)) == ["code-list", "static-name"]
    # what is built with them takes their license along, from share/licenses/<name>
    assert rules(package(depends=[ABI], files=archive, licensed=False)) == rules(package("headers", files=header, licensed=False)) == ["license-installed"]
    assert rules(package("tool", depends=[ABI], files=["bin/tool.wasm"], licensed=False)) == []
    # native packages are not looked at
    assert rules(package("clang", subdir="linux-64", files=["lib/libclang.a", "include/clang.h"])) == []


def test_read_package(tmp_path):
    info = io.BytesIO()
    with tarfile.open(fileobj=info, mode="w:zst") as tar:
        for name, content in [
            ("info/index.json", {"name": "foo", "build": "h1_0", "subdir": "noarch"}),
            ("info/paths.json", {"paths": [{"_path": "bin/foo"}]}),
        ]:
            data = json.dumps(content).encode()
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    with zipfile.ZipFile(tmp_path / "foo-1.0-h1_0.conda", "w") as archive:
        archive.writestr("info-foo-1.0-h1_0.tar.zst", info.getvalue())
    assert read_package(tmp_path / "foo-1.0-h1_0.conda") == {"name": "foo", "build": "h1_0", "subdir": "noarch", "files": ["bin/foo"]}
