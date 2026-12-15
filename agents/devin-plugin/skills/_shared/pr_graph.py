"""A directed acyclic graph of PR dependencies, prerequisite → dependent."""

from collections import deque
from collections.abc import Iterable
from graphlib import CycleError, TopologicalSorter


class GraphError(ValueError):
    """An invalid dependency graph."""


class DependencyGraph:
    def __init__(self, vertices: Iterable[int], edges: Iterable[tuple[int, int]] = ()):
        self.vertices = tuple(sorted(set(vertices)))
        self.edges = tuple(sorted(set(edges)))
        self.parents = {vertex: set() for vertex in self.vertices}
        self.children = {vertex: set() for vertex in self.vertices}
        for parent, child in self.edges:
            if parent not in self.parents or child not in self.parents:
                raise GraphError(
                    f"edge {parent}:{child} must reference two selected PRs"
                )
            self.parents[child].add(parent)
            self.children[parent].add(child)
        try:
            self.topological_order = tuple(
                TopologicalSorter(
                    {vertex: sorted(self.parents[vertex]) for vertex in self.vertices}
                ).static_order()
            )
        except CycleError as error:
            cycle = " → ".join(f"#{vertex}" for vertex in error.args[1])
            raise GraphError(
                f"PR dependency graph contains a cycle: {cycle}"
            ) from error

    @staticmethod
    def _walk(start, neighbors):
        seen = set()
        queue = deque(start)
        while queue:
            vertex = queue.popleft()
            if vertex not in seen:
                seen.add(vertex)
                queue.extend(neighbors[vertex] - seen)
        return seen

    def ancestors(self, vertex: int, *, omit_parent: int | None = None) -> set[int]:
        return self._walk(self.parents[vertex] - {omit_parent}, self.parents)

    def descendants(self, vertex: int) -> set[int]:
        return self._walk(self.children[vertex], self.children)

    def components(self) -> list[list[int]]:
        neighbors = {
            vertex: self.parents[vertex] | self.children[vertex]
            for vertex in self.vertices
        }
        seen = set()
        result = []
        for vertex in self.vertices:
            if vertex not in seen:
                component = self._walk([vertex], neighbors)
                result.append(sorted(component))
                seen.update(component)
        return result

    def transitive_reduction(self) -> list[tuple[int, int]]:
        return [
            (parent, child)
            for parent, child in self.edges
            if parent not in self.ancestors(child, omit_parent=parent)
        ]

    def to_dict(self) -> dict:
        return {
            "vertices": self.vertices,
            "edges": self.edges,
            "sources": [vertex for vertex in self.vertices if not self.parents[vertex]],
            "sinks": [vertex for vertex in self.vertices if not self.children[vertex]],
            "in_degree": {
                vertex: len(self.parents[vertex]) for vertex in self.vertices
            },
            "out_degree": {
                vertex: len(self.children[vertex]) for vertex in self.vertices
            },
            "ancestors": {
                vertex: sorted(self.ancestors(vertex)) for vertex in self.vertices
            },
            "descendants": {
                vertex: sorted(self.descendants(vertex)) for vertex in self.vertices
            },
            "weakly_connected_components": self.components(),
            "topological_order": self.topological_order,
            "transitive_reduction": self.transitive_reduction(),
        }
