# PR dashboard

Every coordinator keeps an HTML dashboard of the PRs it manages, including PRs under its child coordinators. The script renders `~/pr-dashboard/index.html` from GitHub and from `~/pr-dashboard/state.json`, which you maintain. Keep both outside repository checkouts.

## State

```json
{
  "repository": "OWNER/REPO",
  "title": "<your session title>",
  "coordinator": "<your session URL>",
  "pullRequests": [
    {"number": 101},
    {"number": 102, "dependsOn": [101], "readyAtHead": "<head SHA>"},
    {"number": 103, "dependsOn": [], "testFocused": true, "managedBy": "<child coordinator URL>", "note": "Needs your decision: <thread URL>"}
  ]
}
```

- List every non-amendment PR you or your child coordinators manage, including merged and closed ones. List an amendment only to give it a `note` or `testFocused`: the script finds open amendments by following PR bases and reads owners, depths and attestations from their markers.
- `readyAtHead`: the head SHA at which the PR became ready for my review. Set it once its owner reports its work finished, no amendment into it is open, CI has run on that head, and every review thread has a fix or a reply or awaits my decision (put that in `note`). A new head or a new amendment shows the PR as in progress again until you set it anew. Amendments count as ready once their attestation matches their head.
- `dependsOn`: the PRs it needs, established by the [topology and dependency check](stack-topology.md) or diff inspection. Omit it until you have checked; the dashboard then draws the GitHub base as an unchecked edge. `[]` means independent.
- `testFocused`: `true` if the PR's purpose is tests, so line counts include test files; `false` overrides the automatic guess.
- `managedBy`: the child coordinator's session URL. A child coordinator reports each of its PRs that becomes ready, with the head SHA, to its parent, which records it.
- `note`: what I have to act on, such as a question awaiting my decision, with its link. Remove it once handled.

## Rendering

Run from a full (non-shallow) checkout of the repository with a remote pointing at it, or pass `--checkout <dir>`. The script reads `.gitattributes` there to mark generated files and fetches each open PR's head and base commits into it to detect moved lines and count Python functions:

```bash
uv run --script <skill-dir>/scripts/render_pr_dashboard.py
```

It replaces the page atomically and keeps the previous one on failure; fix the reported error and rerun. Live mode requires authenticated `gh`. With only the GitHub integration, pass `--snapshot <file>` instead: `{"viewer": "<my GitHub login>", "pullRequests": [...]}`, each item shaped like `PR_QUERY`'s `pullRequest` in the script with complete connections, covering every listed PR and every open PR whose base is the head branch of an included open PR. A card showing `moves n/a` names the reason; fix it, e.g. with `git fetch --unshallow`. Duplicate detection reads every file of each PR's head commit, so it also needs a checkout that isn't a partial (`--filter`) clone; the first render indexes the repository into `~/pr-dashboard/cache/blobs`, and later renders reuse that index.

## Viewing

After the first render, serve the directory, open a browser preview named `PR dashboard` for that port, and send me its link and the file path:

```bash
python3 -m http.server 8765 --bind 127.0.0.1 --directory ~/pr-dashboard
```

Keep the server running in the background and restart it if it stops. An open page reloads itself when the file changes.

## Reading it

- Lanes group the PRs: ready for my review, in progress, amendments ready (attested, waiting for the target owner to merge), and amendments in progress. Each in-progress card says why.
- Columns are dependency layers. Solid arrows are `dependsOn` edges, dashed arrows unchecked GitHub bases, and dotted arrows point from amendments to their targets.
- Cards show lines added and removed excluding tests, generated files and lockfiles (unless test-focused), leaving out any count that is zero:
  - Moved code counts once, as moved, even when re-indented, reformatted, renamed, imported from a new path, turned from a method into a function or the reverse, or changed by common syntax modernizations or type-hint spelling (`Optional[X]` → `X | None`). Changed parameter, return or field types count as real changes, since they can change a schema or API; hints on local variables don't.
  - Added code that copies code existing elsewhere in the PR's head commit (at least 4 statements or lines, ignoring formatting, imports and Python comments) counts as duplicated, so the added count is new code only.
  - Symlinks count as symlink targets changed (added, removed or retargeted), never as lines, except on cards showing `moves n/a`, whose counts come from GitHub.
  - Lines in new and deleted files are counted apart from the rest. That includes files that were empty, whitespace-only or a symlink, and files left empty, whitespace-only or replaced by a symlink.
- Cards also show files added and removed (symlinks included, renames and type changes not) and Python functions added, removed, moved and modified, from the same files as the line counts; human review threads (open and resolved) and other comments, excluding bots and my login (`--me`, else the snapshot's `viewer`, else the login `gh` is authenticated as); and mergeability, CI and review decision badges.
