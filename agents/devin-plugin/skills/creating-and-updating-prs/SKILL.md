---
name: creating-and-updating-prs
description: >-
  Use before creating, pushing to, retargeting, merging, editing the title or
  description of, or handling review feedback on a PR, including code review
  before creating or updating one. Not needed just to read or analyze PRs,
  even if you check them out, edit locally, run tests, or deploy previews or
  dev environments. For requests that only name PRs to rebase, use
  preparing-github-pr-merge-wave instead.
---

# Creating and updating PRs

## Code review

Any new feature, change or removal of a feature, or other big code change made before creating or updating a PR needs a round of code review. An unbiased reviewer with minimal context must do it, using the most capable model available at high effort or above (and at least medium thinking, if applicable), preferably guided by relevant skills.
Run the reviewer as a subagent or a separate session.
Implementations of review feedback go through the same review, recursively, until I'm satisfied or only trivial nits remain. Reviews should also compare the files the branch/PR diff touches with similar relevant files it doesn't: check out the branch and learn the overall directory layout to find and read them.

## Git and GitHub

Prefix the names of git branches for GitHub PRs with `jason/`.

If you're allowed to push to the PR branch, decide yourself whether to add commits or rewrite its existing ones. Add new atomic commits with detailed messages if any branch is based on it or will be (e.g. every PR of a stack you are building except the top one, even before the PRs above it exist). Otherwise, amend or fix up its commits with improved messages; pushing them then needs `--force-with-lease`.
Stage individual file paths, never directories, `git add -A` or `git commit -a`, so untracked files and unrelated changes stay out. When amending or fixing up, put a change that only fixes a failing lint/build/test into the commit that introduced the failure. Check the current branch name before committing, amending or fixing up. Push commands must always name the remote branch.

Whenever you change a PR description, fetch the current one first so you don't overwrite edits made since. Follow the repository's PR template if it has one (GitHub looks in `.github/`, the repository root and `docs/`, e.g. `.github/pull_request_template.md`), and put nothing before its first header. Describe the end result the changes achieve; mention implementation details only when they deliver quantifiable improvements. Never describe changes that exist only between two commits of the PR but not relative to the target branch. If you feel you have to because a later commit is a proposed alternative to an earlier one, that alternative could be its own PR (stacked or cherry-picked).

## PR ownership

### Roles

- **Owner:** the one session that owns a PR. A session owns at most one PR. Except for approved amendment rebases below, only the owner pushes to the PR's branch. Only the owner edits its title and description, retargets it, handles its review feedback, and merges PRs into it.
- **Coordinator:** a session that delegates PRs to child owners instead of owning them. The session I prompt to create or change a PR is a coordinator, even for one PR. Any session about to open a PR it wasn't created to own delegates it to a child.
- **Parent:** the session that created you, or the coordinator you were moved to.
- **Amendment:** a PR whose only purpose is to change its target PR. It merges only into the target's branch, so its changes reach `main` only through the target. A later layer of a stack is not an amendment. A **review-fix** is an amendment that addresses review feedback.
- **Depth:** stack layers are `d0`. An amendment is one deeper than its target. Coordinators have their own depth: the one I prompt is `c0`, and each child coordinator is one deeper.

### Names and markers

- PR description, last lines, maintained by the owner:
  - `Owner session: <URL> · depth <N>`, plus `· review-fix` for review-fixes
  - `Parent session: <URL>`
  - for amendments: `Amends: <target PR URL> · target owner session: <URL>`
- PR title: a normal title for `d0`. Amendments use `[d<N> → #<target>] <summary>`, and review-fixes use `[d<N> → #<target>] fix: <summary>`.
- Owner session title: `PR <repo>#<number> d<N>: <summary>`, with `#pending` until the PR exists. Amendments add `→ #<target>` after `d<N>`. Tags: `pr-<repo>-<number>`, `pr-depth-<N>`, `stack-<slug>`.
- Coordinator session title: `Coordinator <repo> c<N>: <summary>`. Once it manages a stack of two or more PRs, it appends ` · stack #<number>`, using GitHub's stack number or else the lowest PR number. Tags: `coordinator` and `stack-<slug>`.
- Setting session titles and tags: a parent sets each child's initial title and tags at creation and updates them via `devin_session_interact` (`action=rename`, `action=set_tags`) whenever the PR number, target, or stack number changes, since only the creator can rename or retag a child with `devin_session_interact`. A child that can't update its own title or tags reports the values to its parent. Top-level sessions (`c0`) rename themselves with `rename_title`.
- A PR's owner is the session in its owner marker. If the marker is missing, search sessions by tag. The "Link to Devin session" footer shows who created the PR, not who owns it.
- Before acting on any event for a PR, re-read its owner marker. If the owner is another session, don't change, push or reply on the PR. For review feedback, post `Devin: feedback for the current owner: <link>` and do nothing else.

### Coordinating

- Create every child with `notify_on_response=true`.
- Each time you wake, read each PR's base, head, state and markers from GitHub before deciding anything.
- When you reshape a stack, tell each affected owner its new base. Each owner rebases and retargets its own PR.
- You can only message your own descendants. Reach other sessions through a shared ancestor, or else with a PR comment.
- Coordination comments start with `Devin`, never contain `(aside)`, and are never treated as review feedback.
- If a request gets no response within an hour, ask your parent to relay it. If no session can reach the target, the top-level coordinator tells me and links the target session.

### Splitting stacks

- Build one sequential stack first. Split it only when feedback on every PR is mostly addressed, so the remaining fixes can't change the dependencies.
- Use this skill's [topology and dependency check](references/stack-topology.md) before proposing new bases. Treat the current linear stack as review layout, not the dependency DAG. Split only where static-check evidence and diff inspection support independence; don't mirror the DAG in GitHub.
- Live analysis requires authenticated `gh`; if using the GitHub integration instead, supply its snapshot with `--fixture`. For split checks, pass the exact proposed destination OID as `--check-root`.
- Static checks run in a disposable worktree with PR deltas staged over the destination HEAD. Use `git diff --cached --check` for whitespace checks. Checks require Linux namespaces and libseccomp or macOS `sandbox-exec`. If isolation is unavailable, the verifier returns `dependency_verification.status: unavailable` and does not run checks.
- Independent PRs become standalone PRs targeting `main`. Each dependent group stays sequential under a new child coordinator. Move its owners there as below.
- When a substack's base PR merges, re-check dependencies, and move PRs that are now independent back to the parent as standalone PRs.
- Example: A → B → C → D, where B and C each depend only on A, and D is independent. D goes standalone, and A → B → C moves to a child coordinator. After A merges, B and C return to the parent as standalone PRs, and the child coordinator is archived.

### Moving a PR to another coordinator

1. The receiving coordinator, created first if needed, creates a new owner child and gives it the PR URL and the old owner's session URL.
2. The old owner's parent tells the old owner to stop. Once the old owner confirms, the parent tells the receiving coordinator.
3. The new owner then:
   - takes over the PR with `git_take_over_pr`
   - updates the markers (and asks the receiving coordinator to set its title and tags if not already set)
   - rebases the PR onto its new base
   - comments `Devin: ownership moved to <URL>: <reason>`

If an owner is archived, errored or unresponsive for a day, its parent replaces it the same way without waiting for confirmation.

### Changing a PR you don't own

1. **Open an amendment.** A dedicated child opens a PR into the target's branch from `jason/pr-<target>-<slug>`, with the markers and no reviewers or mentions. The child owns this PR.
2. **Get it reviewed.** Every amendment needs the independent review above before you notify the target owner. The reviewer reports only to its creator and does nothing on GitHub.
   - Fix the reviewer's feedback on your branch until it approves.
   - Wait for the review bots (e.g. Cursor Bugbot, Devin Review) to finish on the current head SHA. Address every unresolved thread: get a fix onto the branch or reply explaining why no change is needed, then resolve it as below.
   - Then add `Attestation: head <SHA>; independently reviewed by <URL>; approved after <N> rounds; all feedback addressed; no unresolved review threads.`
   - If CI didn't run, list the checks you ran and their results in it.
   - The attestation is honor-based. Remove it before changing the PR again. A new head, review thread, or review-bot run invalidates it: remove it, repeat the checks, and notify the target owner again.
3. **Notify the target owner.** If it is your parent, report the PR URL. Otherwise, comment on the target PR: `Devin: amendment ready: #<PR> — <summary>`.
4. **Wait.**
   - Keep addressing new review feedback and any criteria the target owner says are unmet until your PR merges or closes.
   - While the target owner is rebasing your PR, don't push.
   - When your PR merges or closes and you have no other work to finish, end your turn with `stop`.

### Receiving amendments

- Rely on the independent review; don't code-review or edit amendments. Handle them one at a time, in arrival order.
- Merge any amendment, whether or not it is a review-fix, only if:
  - it fits your PR's goal and the stack's boundaries
  - it doesn't conflict with other pending amendments
  - CI, or the checks listed in its attestation, passed
  - it has a valid attestation for the current head SHA
  - no review threads are unresolved, including outdated threads
  - review bots have finished on that head, with no run pending or completed since the attestation

  Otherwise, tell the amendment owner what's unmet. Stack and feature branches often lack `main`'s conversation-resolution rule; enforce these criteria even there. Never merge around unresolved feedback.
- Squash amendments. Re-check these criteria immediately before merging the checked head. Don't enable auto-merge unless GitHub enforces all of them at merge time.
- After an amendment lands, update your PR description if it significantly changes the PR's scope or behavior. Simple implementation fixes don't need an update.
- If a qualifying amendment conflicts with your branch, you may fix it yourself:
  1. Comment `Devin: rebasing. Don't push until I hand it back.`
  2. Rebase it, resolve the conflicts, and push with `--force-with-lease`.
  3. Hand it back to the amendment owner for review and a fresh attestation on the new head before merging.

  If resolving the conflicts would change what was approved, hand it back instead.
- Never re-implement an amendment yourself.
- If an amendment is obsolete, close it with a reason.
- Before your PR merges, land or close every amendment into it.

### Review feedback

- As owner, handle human comments, Devin Review findings, and comments from bots your org allows. Repository rules decide which ones need a change.
- On a PR that isn't a review-fix, group feedback by root cause. Each group that needs a change gets a short-lived child that opens a review-fix. Reply on each thread with the review-fix PR, or explain why no change is needed.
- On a review-fix, fix feedback directly on your branch. Review-fixes never target review-fixes.
- Never bulk-resolve review threads, even when resolution is required to merge. For each unresolved thread, verify the current head addresses it or that a reply explains why no change is needed before resolving it. Otherwise address it first. Outdated is not addressed.

### Merging, stacks and archiving

- Only merge amendments into your own branch. Never merge a `d0` PR unless I tell you to.
- When your base changes, rebase your own branch.
- When you change a branch other PRs build on, comment on each one: `Devin: base #<number> changed at <sha>; please rebase.`
- Never archive a session while it or any descendant owns an open PR.
- After any amendment (including a review-fix) merges or is closed, even as obsolete, the target owner archives the amendment owner's session with `devin_session_interact` (`action=archive`, `mark_done=true`), which also archives its reviewer children. Check for open PRs as above first. If you can't archive it directly, ask its coordinator to do it.
