"""Dependency graph between our own packages.

Nodes are package names. An edge `a -> b` means "b needs a". A requirement is
ours exactly when one of our recipes produces a package of that name: our
channel has the highest priority, so the solver would pick ours over a package
of the same name from conda-forge.
"""

import networkx as nx

from .render import KINDS, Output


def build_graph(outputs: list[Output]) -> nx.DiGraph:
    graph = nx.DiGraph()
    for output in outputs:
        graph.add_node(output.name)
    for output in outputs:
        for kind in KINDS:
            for dep in output.requirements[kind]:
                if dep in graph and dep != output.name:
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


def build_order(graph: nx.DiGraph, names=None) -> list[str]:
    """`names` (default: all) sorted so that every package comes after what it needs.

    Packages that only need each other for their tests or at runtime form
    cycles; those edges are dropped (tests first, then run) until none is left.
    """
    names = set(graph if names is None else names)
    _check(graph, names)
    for dropped in ((), ("test",), ("test", "run")):
        edges = [(a, b) for a, b, kinds in graph.edges(data="kinds") if kinds - set(dropped)]
        ordered = nx.DiGraph(edges)
        ordered.add_nodes_from(graph)
        if nx.is_directed_acyclic_graph(ordered):
            return [n for n in nx.lexicographical_topological_sort(ordered) if n in names]
    cycle = " -> ".join(a for a, _ in nx.find_cycle(ordered))
    raise SystemExit(f"error: build/host dependency cycle: {cycle}")
