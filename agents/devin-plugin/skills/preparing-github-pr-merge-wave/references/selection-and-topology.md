# Selection and topology

## Contents

- Snapshot and selector rules
- GitHub base topology and external roots
- Dependency DAG verification
- Fetching and local divergence
- Diff and ordering analysis

## Snapshot and selector rules

1. Confirm the current repository and authenticated login with `gh auth status`, `gh api user`, and `gh repo view`.
2. Snapshot every open PR needed for selector expansion in two phases. First fetch a lean catalog containing only identity, author, repository-qualified head/base branches and OIDs, creation time, draft state, repository permission, and changed-file count. After resolving selectors, hydrate checks, reviews, and review requests only for selected PRs in sequential GraphQL batches of at most five; fetch their file patches through the paginated REST endpoint. Read-only GitHub commands retry 5xx and transient network failures with exponential backoff, up to four attempts; 4xx errors are not retried. After exhausting retries for a hydration HTTP 5xx or subprocess timeout, the planner splits only the failed batch recursively. An exhausted singleton or any snapshot identity drift fails closed and requires a fresh run. Never replace this with an all-open query containing nested check or review collections. Separately inspect GitHub stack membership with `gh stack`; the planner reports `stack_membership_complete: false` because ordinary PR-list APIs do not expose authoritative stack membership.
3. Run `scripts/plan_pr_wave.py`. Selectors are a deduplicated union:
   - A bare number is an explicit PR before it can be a numeric branch; use `branch:` for the latter.
   - Explicit PRs/branches may be foreign-authored. Warn and ask once with the exact list. Declined PRs leave the set.
   - PR/date ranges and bounds select only open PRs authored by the authenticated user.
   - Date predicates use `createdAt`. Plain dates and ranges include whole local calendar days. `>` begins after the named day; `<` ends before it.
4. Reject cross-repository URLs, closed PRs, ambiguous branch matches, duplicate heads, cycles, or an empty result.

## GitHub base topology and external roots

The legacy branch map `edges` maps `head -> base`. Follow it to the first branch outside the selection: the external root. The PR-number `base_graph` instead directs each edge from the current base PR to its child, and reflects GitHub layout only.

When there is more than one root:

1. Count selected PRs per root. If tied, ask which root is canonical.
2. For each minority group, present two choices: drop that group, or include the unique open-PR connector path from its root to the canonical root.
3. If no unique path exists, report that it cannot be automatically connected. If multiple connector PRs share a head, ask which path is intended.
4. Apply the foreign-author and write-permission gates to connectors. Re-run the planner after every inclusion/exclusion.

Inspect GitHub stack membership for every selected and connector PR. Existing stack members outside the set are not implicitly authorized. Ask whether to include them or leave their stack untouched; never silently remove or relink them.

## Dependency DAG verification

Each selected PR is a vertex. A directed edge `A:B` means B needs A, not that B currently targets A. In-degree may exceed one. Start with code-based claims, not base edges; omitted edges are unclaimed. JSON reports sources (in-degree zero), sinks (out-degree zero), ancestors, descendants, weakly connected components, a topological order, and the transitive reduction (edges implied by another path removed).

Delta boundary inference requires full (non-shallow) Git history. If the checkout is shallow, run `git fetch --unshallow`, or supply a verified boundary with `--delta-base PR=OID` instead.

After fetching the exact snapshotted base/head objects locally, run from the Git checkout:

```bash
uv run --script <skill-dir>/scripts/plan_pr_wave.py \
  --selector 101..104 --depends-on 101:103 --depends-on 102:103 \
  --format json --check 'git diff --cached --check'
```

Use a trusted quick formatter check, lint, or type check that can run in a clean checkout. Do not run full CI or remote jobs. The command is parsed as argv; it is not run through a shell implicitly. Use `--check-root <full-oid>` for a proposed destination (required before proposing a retarget or for edges crossing root snapshots); otherwise the verifier tests the snapshotted bases of the selected base-graph sources, not necessarily the default branch. Use `--check-timeout` for a bounded per-run timeout.

Read `dependency_verification`: detached disposable worktrees check the clean root, each vertex's base-relative delta alone, its delta with only its claimed ancestors in topological order, and the ancestor set remaining after each incoming edge is removed. Results are relative to the reported `destination_oid`. Advanced integration branches use their merge base. For a stale or ambiguous base known to be a current or former PR head, refresh the snapshot, rebase, or pass the verified original boundary as repeatable `--delta-base PR=OID`; ancestry is checked but Git cannot establish semantic ownership of the delta. For a failed claimed configuration, the verifier also tries each eligible unclaimed candidate with its ancestor closure.

Live verification looks up PRs in any state with each selected base as their head and loads the parent's force-push history. An empty lookup verifies integration only for the repository default branch. For fixtures, use `baseClassification: "integration"` only for a verified integration branch or `"pr-head"` for a current or former PR head. A matching PR in the fixture also identifies a current or former PR head. Set the child's `baseForcePushes` to the complete parent history (an array of `{"before": "<OID>", "after": "<OID>"}`, or `[]` for verified empty). The boundary must be a recorded parent tip that contains every commit the child shares with any current, before, or after parent tip. Missing or ambiguous evidence and unclassified bases yield an inconclusive result unless a validated `--delta-base` is supplied.

Linux requires util-linux, system Python 3, libseccomp, and working unprivileged user/mount/PID/network/IPC namespaces; macOS requires `/usr/bin/sandbox-exec`. Checks have no network or access to host Unix sockets, write only in scratch, and use an allowlisted environment with fresh HOME/TMPDIR. Linux permits anonymous stream socketpairs for piped subprocesses and exposes system runtime and tool directories from PATH or repeatable `--tool-path <directory>` read-only, not the entire home or checkout. Add specific installation directories if a tool needs support files outside PATH. Common credential paths are masked on both platforms. If isolation is unavailable, JSON reports `status: unavailable` and no check runs.

- `passes_alone` supports independence for this check only. `supported` means the root and claimed configuration passed but omitting that prerequisite broke the check or the dependent's patch application. `not_required_by_check` and `transitively_redundant` identify edges to reconsider.
- `possible_missing_dependency_or_pr_failure` means the claimed configuration failed. `missing_edge_candidates` lists single-prerequisite additions that made it pass; an empty list does not rule out a missing combination, out-of-scope prerequisite, or a PR defect.
- Treat a failing root baseline, setup/check errors, or conflicts as diagnostics, not semantic dependency proof. Read the exit status and diagnostics, inspect the diffs for runtime/semantic dependencies, revise the DAG and rerun for changed claims or snapshots before approving a reshape.

## Fetching and local divergence

Detect plain Git versus colocated/non-colocated jj before commands. Use isolated worktrees/workspaces and preserve the user's current checkout.

Fetch targeted remote refs for every selected head, connector, and external root. Record fetched OIDs. Then classify each local PR ref:

- Missing: create it at the fetched remote head.
- Equal: no action.
- Behind and fast-forwardable: advance it.
- Ahead or divergent: stop and ask whether to preserve/replay local work, preserve it under recovery metadata while using remote, drop the PR, or abort.

Do not infer that an untracked local commit is disposable. Do not use reset, checkout-discard, unqualified force, or automatic merge to resolve divergence.

Before mutations, create exact recovery refs/bookmarks for every branch that may change. Re-read remote heads immediately before pushes; a changed remote invalidates the plan.

## Diff and ordering analysis

For every base-relative PR diff, collect status, old/new path, additions/deletions, and zero-context hunks. Conservatively flag:

- overlapping changed-line intervals;
- rename/copy/delete interactions;
- binary, submodule, or unavailable patches;
- whole-file replacements and generated artifacts.

Confirm risks with disposable `git merge-tree` or temporary rebase simulations. The planner's overlap report is a warning, not proof that a merge is safe or unsafe.

GitHub stacks do not support multiple immediate parents. When publishing a component as a stack, its topological linearization must place all prerequisites before each dependent. When the DAG allows multiple orders, recommend a bottom-to-top order using:

1. semantic dependency;
2. conflict resolution direction;
3. least history/review-anchor churn;
4. smaller foundational diff;
5. creation time and PR number only as final tie-breakers.

Show the proposed graph and require approval before changing bases or histories. Never interpret selector order as stack order.
