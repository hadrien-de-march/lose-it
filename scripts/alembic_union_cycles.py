"""Cycles in an alembic revision graph, found explicitly -- never inferred from the head count.

Part of the alembic UNION guard (``alembic_union_check.py`` carries the story).
A graph with no head certainly has a cycle, but a graph with a head can have one
too: another revision outside the cycle stays a head. So a cycle is found as a
strongly connected component of the parent relation (more than one revision, or
a revision naming itself), with an iterative Tarjan walk -- no recursion limit
on a long linear history. Pure: no git, no I/O.

WHAT A MERGE "INTRODUCES" IS AN EDGE, NOT A COMPONENT. A partial repair that
removes one edge of a knot shrinks its component without adding anything, yet
the smaller component differs from main's. Comparing components would refuse
that repair; comparing CYCLIC EDGES (``child -> parent`` links inside a cycle)
refuses only a link that closes a cycle main did not already close.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping


def parent_map(edges: Iterable[tuple[str, tuple[str, ...]]]) -> dict[str, set[str]]:
    """``revision -> parents``, merged across files claiming one id; unknown parents dropped.

    A dangling parent is a separate finding and cannot be part of a cycle.
    """
    edge_list = list(edges)
    known = {revision for revision, _parents in edge_list}
    graph: dict[str, set[str]] = {revision: set() for revision in known}
    for revision, parents in edge_list:
        graph[revision].update(parent for parent in parents if parent in known)
    return graph


def _strong_components(graph: Mapping[str, set[str]]) -> list[list[str]]:
    """Tarjan's strongly connected components, iteratively."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[list[str]] = []
    for root in sorted(graph):
        if root in index:
            continue
        work = [(root, iter(sorted(graph[root])))]
        index[root] = low[root] = len(index)
        stack.append(root)
        on_stack.add(root)
        while work:
            node, children = work[-1]
            child = next(children, None)
            if child is not None:
                _visit_child(graph, work, node, child, index, low, stack, on_stack)
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[node])
            if low[node] == index[node]:
                components.append(_pop_component(node, stack, on_stack))
    return components


def _visit_child(
    graph: Mapping[str, set[str]],
    work: list[tuple[str, Iterable[str]]],
    node: str,
    child: str,
    index: dict[str, int],
    low: dict[str, int],
    stack: list[str],
    on_stack: set[str],
) -> None:
    if child not in index:
        index[child] = low[child] = len(index)
        stack.append(child)
        on_stack.add(child)
        work.append((child, iter(sorted(graph[child]))))
    elif child in on_stack:
        low[node] = min(low[node], index[child])


def _pop_component(node: str, stack: list[str], on_stack: set[str]) -> list[str]:
    component: list[str] = []
    while True:
        member = stack.pop()
        on_stack.discard(member)
        component.append(member)
        if member == node:
            return sorted(component)


def cyclic_edges(graph: Mapping[str, set[str]]) -> frozenset[tuple[str, str]]:
    """Every ``(child, parent)`` link that lies on a cycle (both ends in one cyclic component)."""
    component_of = {member: index for index, component in enumerate(cycles(graph)) for member in component}
    return frozenset(
        (child, parent)
        for child, parents in graph.items()
        for parent in parents
        if child in component_of and component_of.get(parent) == component_of[child]
    )


def cycles(graph: Mapping[str, set[str]]) -> tuple[tuple[str, ...], ...]:
    """Every cycle as the sorted revisions of its component, sorted."""
    found = [
        tuple(component)
        for component in _strong_components(graph)
        if len(component) > 1 or component[0] in graph[component[0]]
    ]
    return tuple(sorted(found))
