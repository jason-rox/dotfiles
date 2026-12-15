"""Check a claimed PR dependency DAG without rewriting any real refs."""

from __future__ import annotations

import os
import re
import subprocess
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from check_sandbox import (
    VerificationError,
    cancel_on_sigterm,
    run_check,
    sandbox_available,
)

if TYPE_CHECKING:
    from pr_planner import WavePlan


def _git_env() -> dict[str, str]:
    return {
        "PATH": os.defpath,
        "LC_ALL": "C",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TEMPLATE_DIR": "",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
    }


def _git(
    cwd: Path, env: dict[str, str], *args: str, check: bool = False, **kwargs
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.attributesFile=/dev/null",
            *args,
        ],
        cwd=cwd,
        env=env,
        capture_output=True,
        check=check,
        **kwargs,
    )


def _commit(repository: Path, env: dict[str, str], ref: str) -> str:
    result = _git(
        repository,
        env,
        "rev-parse",
        "--verify",
        "--end-of-options",
        f"{ref}^{{commit}}",
        text=True,
    )
    if result.returncode:
        raise VerificationError(
            f"missing commit {ref!r}; fetch the exact planned base and head objects"
        )
    return result.stdout.strip()


def _is_ancestor(source: Path, env: dict[str, str], commit: str, tip: str) -> bool:
    result = _git(source, env, "merge-base", "--is-ancestor", commit, tip)
    if result.returncode not in (0, 1):
        result.check_returncode()
    return result.returncode == 0


def _merge_bases(source: Path, env: dict[str, str], left: str, right: str) -> list[str]:
    result = _git(source, env, "merge-base", "--all", left, right, text=True)
    if result.returncode not in (0, 1):
        result.check_returncode()
    return result.stdout.splitlines()


def _has_full_history(repository: Path, env: dict[str, str]) -> bool:
    result = _git(repository, env, "rev-parse", "--is-shallow-repository", text=True)
    return result.returncode == 0 and result.stdout.strip() == "false"


_INCOMPLETE_HISTORY = (
    "cannot infer a delta boundary without full Git history; "
    "unshallow the checkout or supply --delta-base"
)


def _stack_boundary(
    source: Path,
    env: dict[str, str],
    vertex: int,
    base: str,
    head: str,
    history: Sequence[tuple[str, str]] | None,
) -> str:
    if history is None:
        raise VerificationError(
            f"PR #{vertex} parent force-push history is unavailable or ambiguous; supply --delta-base"
        )
    tips = {base}
    for oid in sorted({oid for event in history for oid in event}):
        try:
            tips.add(_commit(source, env, oid))
        except VerificationError as error:
            raise VerificationError(
                f"PR #{vertex} parent history is incomplete: {error}; supply --delta-base"
            ) from error

    # Each merge base bounds part of the shared history, including shared
    # commits below a parent tip that the child does not contain.
    shared = {commit for tip in tips for commit in _merge_bases(source, env, tip, head)}
    frontier = (
        _git(
            source,
            env,
            "merge-base",
            "--independent",
            *sorted(shared),
            check=True,
            text=True,
        ).stdout.splitlines()
        if shared
        else []
    )
    if len(frontier) != 1 or frontier[0] not in tips or frontier[0] == head:
        raise VerificationError(
            f"PR #{vertex} parent history does not establish a unique strict delta boundary at a recorded parent tip; supply --delta-base"
        )
    return frontier[0]


def verify_dependencies(
    plan: WavePlan,
    command: Sequence[str],
    *,
    root: str | None = None,
    timeout: int = 120,
    directory: Path | None = None,
    tool_paths: Sequence[Path] = (),
    delta_bases: Mapping[int, str] | None = None,
) -> dict:
    if root is not None and not re.fullmatch(
        r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", root
    ):
        raise VerificationError(
            "--check-root must be the exact proposed destination commit OID"
        )
    env = _git_env()
    checkout = Path.cwd() if directory is None else directory
    source = Path(
        _git(
            checkout, env, "rev-parse", "--show-toplevel", check=True, text=True
        ).stdout.strip()
    )
    graph = plan.dependency_graph
    prs = {pr.number: pr for pr in plan.selected}
    delta_bases = delta_bases or {}
    if delta_bases.keys() - prs.keys():
        raise VerificationError("--delta-base must reference selected PRs")
    base_sources = {
        vertex: next(
            ancestor
            for ancestor in plan.base_graph.ancestors(vertex) | {vertex}
            if not plan.base_graph.parents[ancestor]
        )
        for vertex in graph.vertices
    }
    roots = (
        dict.fromkeys(graph.vertices, _commit(source, env, root))
        if root is not None
        else {vertex: prs[base].base_oid for vertex, base in base_sources.items()}
    )
    if any(roots[parent] != roots[child] for parent, child in graph.edges):
        raise VerificationError(
            "a dependency edge crosses external-root commits; specify a common --check-root"
        )

    full_history = _has_full_history(source, env)
    patches = {}
    boundaries = {}
    for vertex, pr in prs.items():
        try:
            if vertex not in delta_bases and not full_history:
                raise VerificationError(_INCOMPLETE_HISTORY)
            if vertex not in delta_bases and vertex in plan.mismatched_stack_bases:
                raise VerificationError(
                    f"PR #{vertex} base snapshot disagrees with its open parent's head; refresh the snapshot or supply --delta-base"
                )
            head = _commit(source, env, pr.head_oid)
            base = _commit(source, env, pr.base_oid)
            classification = plan.base_classifications[vertex]
            if vertex in delta_bases:
                explicit = delta_bases[vertex]
                if not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", explicit):
                    raise VerificationError(
                        f"PR #{vertex} delta base must be a full commit OID"
                    )
                boundary = _commit(source, env, explicit)
                if boundary == head or not _is_ancestor(source, env, boundary, head):
                    raise VerificationError(
                        f"PR #{vertex} delta base must be a strict ancestor of its head"
                    )
                if _is_ancestor(
                    source, env, boundary, base
                ) and boundary not in _merge_bases(source, env, base, head):
                    raise VerificationError(
                        f"PR #{vertex} delta base cannot precede the current merge base"
                    )
            elif classification == "pr-head":
                boundary = _stack_boundary(
                    source, env, vertex, base, head, pr.base_force_pushes
                )
            elif classification == "integration":
                merge_bases = _merge_bases(source, env, base, head)
                if len(merge_bases) != 1:
                    raise VerificationError(
                        f"PR #{vertex} has no unique integration merge base; supply --delta-base"
                    )
                boundary = merge_bases[0]
            else:
                raise VerificationError(
                    f"PR #{vertex} base is unclassified; verify its classification or supply --delta-base"
                )
            boundaries[vertex] = boundary
            patches[vertex] = _git(
                source,
                env,
                "diff",
                "--binary",
                "--full-index",
                "--no-ext-diff",
                "--no-textconv",
                "--no-color",
                "--submodule=short",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                boundary,
                head,
                "--",
                check=True,
            ).stdout
        except VerificationError as error:
            patches[vertex] = str(error)
        except subprocess.CalledProcessError as error:
            detail = (
                error.stderr.decode(errors="replace")
                if isinstance(error.stderr, bytes)
                else error.stderr
            )
            patches[vertex] = (
                f"cannot compute the PR delta for #{vertex}: {detail or error}"
            )

    with cancel_on_sigterm(), TemporaryDirectory(prefix="pr-dependency-") as temporary:
        scratch = Path(temporary).resolve() / "scratch"
        scratch.mkdir()
        if not sandbox_available(scratch, tool_paths=tool_paths):
            return {
                "status": "unavailable",
                "sandboxed": False,
                "detail": "static-check sandbox unavailable",
            }
        repository = scratch / "repository"
        _git(
            scratch,
            env,
            "clone",
            "--local",
            "--no-hardlinks",
            "--dissociate",
            "--no-checkout",
            "--template=",
            "--",
            str(source),
            str(repository),
            check=True,
        )
        _git(repository, env, "remote", "remove", "origin", check=True)
        inferred = boundaries.keys() - delta_bases.keys()
        if inferred and not _has_full_history(repository, env):
            for vertex in inferred:
                del boundaries[vertex]
                patches[vertex] = _INCOMPLETE_HISTORY
        cache = {}

        def trial(
            root_oid: str, vertices: set[int], topological_order=graph.topological_order
        ) -> dict:
            order = tuple(vertex for vertex in topological_order if vertex in vertices)
            key = (root_oid, order)
            if key in cache:
                return cache[key]
            worktree = scratch / "worktree"
            added = _git(
                repository,
                env,
                "worktree",
                "add",
                "--detach",
                str(worktree),
                root_oid,
                text=True,
            )
            if added.returncode:
                result = {"status": "setup_error", "detail": added.stderr.strip()}
            else:
                try:
                    for vertex in order:
                        patch = patches[vertex]
                        if isinstance(patch, str):
                            result = {
                                "status": "setup_error",
                                "pr": vertex,
                                "detail": patch,
                            }
                            break
                        if not patch:
                            continue
                        applied = _git(
                            worktree,
                            env,
                            "apply",
                            "--3way",
                            "--index",
                            "--whitespace=nowarn",
                            input=patch,
                        )
                        if applied.returncode:
                            result = {
                                "status": "apply_failed",
                                "pr": vertex,
                                "detail": applied.stderr[-8000:].decode(
                                    errors="replace"
                                ),
                            }
                            break
                    else:
                        result = run_check(
                            worktree, command, timeout, tool_paths=tool_paths
                        )
                finally:
                    _git(
                        repository,
                        env,
                        "worktree",
                        "remove",
                        "--force",
                        str(worktree),
                        check=True,
                    )
            cache[key] = {"applied_order": list(order), **result}
            return cache[key]

        root_baselines = {oid: trial(oid, set()) for oid in sorted(set(roots.values()))}
        vertices = {}
        for vertex in graph.topological_order:
            root_oid = roots[vertex]
            ancestors = graph.ancestors(vertex)
            claimed_set = ancestors | {vertex}
            claimed = trial(root_oid, claimed_set)
            alone = trial(root_oid, {vertex})
            comparable = root_baselines[root_oid]["status"] == "pass"
            failures = {"apply_failed", "check_failed"}
            edge_tests = {}
            for parent in sorted(graph.parents[vertex]):
                remaining = graph.ancestors(vertex, omit_parent=parent)
                if parent in remaining:
                    edge_tests[parent] = {"finding": "transitively_redundant"}
                    continue
                without = trial(root_oid, remaining | {vertex})
                finding = "inconclusive"
                if comparable and claimed["status"] == "pass":
                    if without["status"] == "pass":
                        finding = "not_required_by_check"
                    elif (
                        without["status"] in failures
                        and without.get("pr", vertex) == vertex
                    ):
                        finding = "supported"
                edge_tests[parent] = {
                    "finding": finding,
                    "without_prerequisite": without,
                }

            missing_candidates = {}
            if comparable and claimed["status"] in failures:
                descendants = graph.descendants(vertex)
                for candidate in graph.vertices:
                    if (
                        candidate in claimed_set
                        or candidate in descendants
                        or roots[candidate] != root_oid
                    ):
                        continue
                    with_candidate = (
                        claimed_set | graph.ancestors(candidate) | {candidate}
                    )
                    # Simulate adding candidate → vertex, so the topological order respects the new edge.
                    trial_graph = type(graph)(
                        graph.vertices, (*graph.edges, (candidate, vertex))
                    )
                    result = trial(
                        root_oid, with_candidate, trial_graph.topological_order
                    )
                    if result["status"] == "pass":
                        missing_candidates[candidate] = result
            if not comparable:
                finding = "inconclusive_root_baseline"
            elif claimed["status"] in failures:
                finding = "possible_missing_dependency_or_pr_failure"
            elif claimed["status"] != "pass":
                finding = "inconclusive"
            elif alone["status"] == "pass":
                finding = "passes_alone"
            elif alone["status"] in failures:
                finding = "passes_with_claimed_ancestors_only"
            else:
                finding = "inconclusive"
            vertices[vertex] = {
                "external_root_oid": root_oid,
                "destination_oid": root_oid,
                "delta_base_oid": boundaries.get(vertex),
                "claimed_ancestors": sorted(ancestors),
                "claimed": claimed,
                "alone": alone,
                "finding": finding,
                "edge_tests": edge_tests,
                "missing_edge_candidates": missing_candidates,
            }
    return {
        "root_baselines": root_baselines,
        "destination_kind": "explicit"
        if root is not None
        else "snapshot_external_root",
        "status": "completed",
        "sandboxed": True,
        "vertices": vertices,
        "trial_counts": dict(Counter(result["status"] for result in cache.values())),
    }
