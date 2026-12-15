# Stack topology and dependency checks

Live mode requires authenticated `gh`. If only the GitHub integration is available, use it to collect the snapshot and pass `--fixture <file>`: the JSON object contains `viewer`, `repository` (OWNER/REPO), `defaultBranch`, and `pullRequests`. Each PR supplies `number`, `url`, `state`, `author` (login), `createdAt`, `headRefName`, `headRefOid`, `headRepository`, `baseRefName`, `baseRefOid`, and `baseRepository` (repositories as OWNER/REPO). Include `files` if available for overlap analysis; otherwise inspect diffs separately.

For verification, set each fixture PR's `baseClassification` to `"pr-head"` when its base is a current or former PR head, or `"integration"` only after verifying it is an integration branch. A matching PR in any state also establishes PR-head provenance. For a PR-head base, supply `baseForcePushes` on the child with the parent's complete head force-push history: an array of objects with full commit OIDs in `before` and `after`, or `[]` if verified empty. The boundary must be a recorded parent tip that contains every commit the child shares with any current, before, or after parent tip. Missing or ambiguous evidence and unclassified bases yield an inconclusive result unless a validated `--delta-base` is supplied.

Live verification looks up matching PRs in all states and loads the parent's force-push timeline. Only the repository default branch is automatically classified as integration when no matching PR exists.

Delta boundary inference requires full (non-shallow) Git history. If the checkout is shallow, run `git fetch --unshallow`, or supply a verified boundary with `--delta-base PR=OID` instead.

After fetching the exact planned head, base, and proposed destination commits locally, run from the repository checkout:

```bash
uv run --script <skill-dir>/scripts/analyze_pr_topology.py \
  --selector 101 --selector 102 --selector 103 --selector 104 \
  --depends-on 101:103 --depends-on 102:103 \
  --check-root "$destination_oid" --format json --check 'git diff --cached --check'
```

Each selected PR is a vertex; a directed edge `A:B` claims B needs A. In-degree can exceed one. A source has in-degree zero and a sink has out-degree zero. `base_graph` describes GitHub's current bases; `dependency_graph` describes only your proposed edges, including ancestors, descendants, weakly connected components, topological order and transitive reduction. Do not copy base edges into the DAG without evidence.

Use a trusted local formatting check, linter or type checker that runs quickly in a clean checkout. Don't run full CI or remote jobs. `--check` takes a quoted command parsed into argv, without an implicit shell; `--check-timeout` bounds each check. Split verification requires `--check-root` with the full destination commit OID, not a branch name. Findings apply only to the reported `destination_oid`. Re-run if the destination advances. Read-only GitHub requests retry 5xx and transient network failures with bounded backoff, not 4xx.

In `dependency_verification`, the root baseline, each PR alone, the PR with its claimed ancestors, and trials after removing individual incoming edges run in detached disposable worktrees. Ordinary integration branches use the merge base even if the branch advanced. A stale or ambiguous base known to be a current or former PR head needs a fresh snapshot, a rebase, or repeatable `--delta-base PR=OID` with the verified original parent commit. Confirm the boundary from history: Git validates ancestry, not that the commit semantically separates the two changes.

Linux requires util-linux, system Python 3, libseccomp, and working unprivileged user/mount/PID/network/IPC namespaces; macOS requires `/usr/bin/sandbox-exec`. Checks cannot use the network or connect to host Unix sockets, can write only to scratch, and use fresh HOME/TMPDIR with an allowlisted environment. Linux permits anonymous stream socketpairs for piped subprocesses and exposes system runtime and tool directories from PATH or repeatable `--tool-path <directory>` read-only, not the entire home or checkout. Add specific installation directories if a tool needs support files outside PATH. Common credential locations are masked on both platforms. A report with `status: unavailable` is not a check result.

- `passes_alone` supports independence for the selected check, not proof of no semantic dependencies. `supported` means removing a claimed prerequisite breaks an otherwise passing configuration. `not_required_by_check` and `transitively_redundant` are reasons to revisit an edge.
- `possible_missing_dependency_or_pr_failure` needs inspection. `missing_edge_candidates` lists single eligible prerequisite additions that repair the configuration; empty results do not rule out combinations or PRs outside the selection. A failing root, setup error or check error is inconclusive.
- Review diff overlaps and semantics, adjust the edges, and rerun after changing the claims or snapshot. Separate independent PRs where safe. Keep dependent groups sequential under their coordinator, respecting a topological linearization even when several incoming DAG edges cannot be represented as GitHub bases.
