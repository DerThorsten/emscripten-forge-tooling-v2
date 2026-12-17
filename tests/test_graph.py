from pathlib import Path

from emforge.graph import build_graph, build_order
from emforge.render import KINDS, Output


def output(name, platform, build_for, **requirements):
    reqs = {kind: requirements.get(kind, []) for kind in KINDS}
    return Output(name, "1", "0", platform, build_for, Path(name), reqs)


def test_a_dependency_is_ours_only_on_the_platform_we_build_it_for():
    wasm = "emscripten-wasm32"
    graph = build_graph(
        [
            output("python", wasm, wasm, build=["python"]),
            output("tool", "osx-arm64", None, host=["python"], run=["python"]),
            output("ext", wasm, wasm, build=["python", "tool"], host=["python"]),
            output("helper", "noarch", wasm),
            output("other", "osx-arm64", None, build=["helper"], host=["ext"]),
        ]
    )
    # The native tool uses conda-forge's python, the wasm extension ours; noarch fits everywhere.
    assert sorted(graph.edges) == [("helper", "other"), ("python", "ext"), ("tool", "ext")]
    assert graph.edges["python", "ext"]["kinds"] == {"host"}


def test_a_cycle_is_cut_at_its_weakest_edge_only():
    # runtime and its tester need each other (a cycle through a test); "app"
    # is tested with the tester too and must still come after it and the runtime
    wasm = "emscripten-wasm32"
    graph = build_graph(
        [
            output("app", "noarch", wasm, test=["tester"]),
            output("runtime", wasm, wasm, test=["tester"]),
            output("tester", "noarch", None, run=["runtime"]),
        ]
    )
    assert build_order(graph) == ["runtime", "tester", "app"]


def test_a_recipe_comes_after_everything_any_of_its_packages_needs():
    # One recipe ("mt") makes a package per compiler; by package name alone it
    # would be built after the first compiler and before the second.
    graph = build_graph(
        [
            output("cc32", "osx-arm64", None),
            output("cc64", "osx-arm64", None),
            output("mt32", "noarch", None, run=["cc32"]),
            output("mt64", "noarch", None, run=["cc64"]),
        ]
    )
    recipe_of = {"cc32": "cc32", "cc64": "cc64", "mt32": "mt", "mt64": "mt"}
    assert build_order(graph, group=recipe_of) == ["cc32", "cc64", "mt"]
    assert build_order(graph, ["mt32"], group=recipe_of) == ["mt"]
