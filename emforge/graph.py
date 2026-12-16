"""Dependency graph between our own packages.

Nodes are package names. An edge `a -> b` means "b needs a". A requirement is
ours when one of our recipes produces a package of that name for the platform
the requirement is installed on: our channel has the highest priority, so the
solver would pick ours over a package of the same name from conda-forge. The
`python` a wasm package is built with is conda-forge's, not our wasm `python`.
"""

import networkx as nx

from .render import KINDS, Output


def _fits(producer: Output, consumer: Output, kind: str) -> bool:
    """Can `producer` be what `consumer` installs for a requirement of `kind`?"""
    if producer.platform == "noarch" or kind == "test":  # tests install for both platforms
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
        raise SystemExit(f"error: unknown package(s): {', '.join(unknown)}; run `emforge list` to see all packages")


def dependents(graph: nx.DiGraph, names: list[str]) -> set[str]:
    """Everything that directly or indirectly needs one of `names`.

    Needing a package only to run tests does not count: a change in it does
    not make the tested package stale.
    """
    _check(graph, names)
    needs = nx.DiGraph((a, b) for a, b, kinds in graph.edges(data="kinds") if kinds != {"test"})
    needs.add_nodes_from(graph)
    return set().union(*(nx.descendants(needs, name) for name in names))


def build_order(graph: nx.DiGraph, names=None, group=None) -> list:
    """`names` (default: all) sorted so that every package comes after what it needs.

    Packages that only need each other for their tests or at runtime form
    cycles; those edges are dropped (tests first, then run) until none is left.

    With `group` (package name -> group, e.g. its recipe folder) the result is
    the groups of `names` instead: a recipe builds all its packages at once, so
    it has to come after everything any of them needs.
    """
    names = set(graph if names is None else names)
    _check(graph, names)
    group = group or {name: name for name in graph}
    for dropped in ((), ("test",), ("test", "run")):
        edges = [
            (group[a], group[b])
            for a, b, kinds in graph.edges(data="kinds")
            if kinds - set(dropped) and group[a] != group[b]
        ]
        ordered = nx.DiGraph(edges)
        ordered.add_nodes_from(group[name] for name in graph)
        if nx.is_directed_acyclic_graph(ordered):
            wanted = {group[name] for name in names}
            return [n for n in nx.lexicographical_topological_sort(ordered) if n in wanted]
    cycle = " -> ".join(a for a, _ in nx.find_cycle(ordered))
    raise SystemExit(f"error: build/host dependency cycle: {cycle}")
