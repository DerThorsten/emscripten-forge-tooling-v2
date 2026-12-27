"""Dependency graph between our own packages.

Nodes are package names. An edge `a -> b` means "b needs a". A requirement is
ours when one of our recipes produces a package of that name for the platform
the requirement is installed on: our channel has the highest priority, so the
solver would pick ours over a package of the same name from conda-forge. The
`python` a wasm package is built with is conda-forge's, not our wasm `python`.
"""

import networkx as nx

from . import Error
from .render import KINDS, Output


def _fits(producer: Output, consumer: Output, kind: str) -> bool:
    """Can `producer` be what `consumer` installs for a requirement of `kind`?"""
    if producer.platform == "noarch" or kind == "test":  # tests install for both platforms
        return True
    if kind == "run" and consumer.platform == "noarch":  # installed on any platform
        return True
    native = kind == "build" or consumer.build_for is None
    return (producer.build_for is None) == native


def build_graph(outputs: list[Output]) -> nx.DiGraph:
    graph = nx.DiGraph()
    producers = {}
    for output in outputs:
        graph.add_node(output.name)
        producers.setdefault(output.name, []).append(output)
    for output in outputs:
        for kind in KINDS:
            for dep in output.requirements[kind]:
                if dep != output.name and any(_fits(p, output, kind) for p in producers.get(dep, [])):
                    kinds = graph.get_edge_data(dep, output.name, {}).get("kinds", set())
                    graph.add_edge(dep, output.name, kinds=kinds | {kind})
    return graph


def _check(graph: nx.DiGraph, names) -> None:
    unknown = sorted(set(names) - set(graph))
    if unknown:
        raise Error(f"error: unknown package(s): {', '.join(unknown)}; run `emforge list` to see all packages")


def dependents(graph: nx.DiGraph, names: list[str]) -> set[str]:
    """Everything that directly or indirectly needs one of `names`.

    Needing a package only to run tests does not count: a change in it does
    not make the tested package stale.
    """
    _check(graph, names)
    needs = nx.DiGraph((a, b) for a, b, kinds in graph.edges(data="kinds") if kinds != {"test"})
    needs.add_nodes_from(graph)
    return set().union(*(nx.descendants(needs, name) for name in names))


def installed(graph: nx.DiGraph, names) -> set[str]:
    """What is installed to build and use `names`: what they need directly, and what that needs at runtime."""
    direct = {a for a, _, kinds in graph.in_edges(names, data="kinds") if kinds != {"test"}}
    runtime = nx.DiGraph((a, b) for a, b, kinds in graph.edges(data="kinds") if "run" in kinds)
    return direct.union(*(nx.ancestors(runtime, name) for name in direct & set(runtime))) - set(names)


def build_order(graph: nx.DiGraph, names=None, group=None) -> list:
    """`names` (default: all) sorted so that every package comes after what it needs.

    Packages that only need each other for their tests or at runtime form
    cycles. Each cycle is cut at its weakest edge (needed for tests only,
    else at runtime only); every other edge is kept, so a package is still
    built after what its tests need wherever that is possible.

    With `group` (package name -> group, e.g. its recipe folder) the result is
    the groups of `names` instead: a recipe builds all its packages at once, so
    it has to come after everything any of them needs.
    """
    names = set(graph if names is None else names)
    _check(graph, names)
    group = group or {name: name for name in graph}
    ordered = nx.DiGraph()
    ordered.add_nodes_from(group[name] for name in graph)
    for a, b, kinds in graph.edges(data="kinds"):
        if group[a] != group[b]:
            # 0: tests only, 1: at runtime, 2: to build
            strength = 2 if kinds & {"build", "host"} else 1 if "run" in kinds else 0
            strength = max(strength, ordered.get_edge_data(group[a], group[b], {}).get("strength", 0))
            ordered.add_edge(group[a], group[b], strength=strength)
    while not nx.is_directed_acyclic_graph(ordered):
        cycle = nx.find_cycle(ordered)
        a, b = min(cycle, key=lambda edge: ordered.edges[edge]["strength"])
        if ordered.edges[a, b]["strength"] == 2:
            raise Error(f"error: build/host dependency cycle: {' -> '.join(str(a) for a, _ in cycle)}")
        ordered.remove_edge(a, b)
    wanted = {group[name] for name in names}
    return [n for n in nx.lexicographical_topological_sort(ordered) if n in wanted]
