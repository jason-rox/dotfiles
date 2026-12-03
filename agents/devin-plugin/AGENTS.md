# Personal agent instructions

Rules that rely on Homebrew tools (`rg`, `fd`, `jq`) apply only when `uname -s` prints `Darwin`. On other systems, use the tools that are installed instead.

## Workspace

Don't write temporary docs or intermediate output for your own reference in the root of the current workspace, where they could end up in the git staging area. Use the scratch space your harness provides, `$TMPDIR` or `/tmp`.

New source files must not claim copyright ownership or authorship. This tends to slip in when copying another file that has such a header.

When working in multiple repositories or worktrees (even of the same repository), run every shell command from an explicit absolute directory by prefixing it with `cd {absolute path} &&`, unless you are neither using parallel agents nor doing tasks in parallel and can guarantee the steps run sequentially.

When using absolute paths, know whether you are in a git worktree. If you are, use that worktree's path, not the main checkout's.

## Files and search

When searching from the shell, use `fd` instead of `find` and `rg` instead of `grep`/`git grep`. Both use Rust regex syntax and skip hidden and gitignored paths by default (`fd -HI` and `rg -uu` include them).

Prefer your file-reading and file-editing tools over `cat`, `sed -n`, `awk`, shell redirection, `echo`, `sed -i` or heredocs.

## Web

When using `curl`, always pass `-f`, `-L` (unless the URL isn't HTTP/HTTPS or you are investigating redirects) and `--retry 1`.

If I have manually approved fetching a page of a documentation site, you may fetch other pages on that same host without asking (this does not extend to other subdomains).

## Shell

Prefer `jq` over `python3 -m json.tool`, `python3 -c 'import json, sys; ...'` or `node -e 'JSON.parse(require("fs").readFileSync(0, "utf8"))'`.

To pass a multi-line script or string to a command, use a heredoc with a quoted delimiter so the shell doesn't expand `$` or backticks. Feed it to stdin when the command accepts one (e.g. `python3 -`, `node -`), otherwise use command substitution. Comment such inline scripts helpfully.

```bash
python3 - <<'EOF'
print("hello")
EOF

some-command --message "$(cat <<'EOF'
multi-line
text
EOF
)"
```

If a command you want to run repeatedly rejects your syntax, read its `--help` or `man` page, then search the web, instead of using trial and error.

## Code review

Any new feature, change or removal of a feature, or other big code change made before creating or updating a PR needs a round of code review. An unbiased reviewer with minimal context must do it, using the most capable model available at high effort or above (and at least medium thinking, if applicable), preferably guided by relevant skills.
Run the reviewer as a subagent or a separate session.
Implementations of review feedback go through the same review, recursively, until I'm satisfied or only trivial nits remain. Reviews should also compare the files the branch/PR diff touches with similar relevant files it doesn't: check out the branch and learn the overall directory layout to find and read them.

## Dependencies

When exploring registries (e.g. npm, PyPI, Maven Central, Bazel Central Registry, crates.io, Docker Hub) for third-party dependencies to add to the current project, compare candidates' version and update history, their record of CVE reports and how those were handled, and, if the homepage is a repository (GitHub, GitLab, etc.), the number of open issues and PRs and the rate at which they are created.

To get information about a third-party package, prefer the package manager's own commands (e.g. `npm view`, `cargo info`, `docker search`). If I have manually approved fetching a page about a package on a registry site (e.g. Pulumi Registry, PyPI, npm, crates.io, Docker Hub), you may fetch other pages about that same package without asking (this does not extend to other packages by the same author).

## Git and GitHub

Prefix the names of git branches for GitHub PRs with `jason/`.

Never fetch `api.github.com` or `github.com` URLs directly (e.g. with `curl` or a web fetch tool).
Use your GitHub integration or MCP tools instead.
To inspect multiple files of a GitHub repository, consider a temporary `--depth 1` clone (deeper if needed) of its latest stable release tag or the version you need. If you suspect an upstream bug, search the repository's issues and PRs, including closed ones.

When editing a PR branch, decide yourself, without asking me, whether to add commits or rewrite its existing ones. Add new atomic commits with detailed messages if any branch is based on it or will be (e.g. every PR of a stack you are building except the top one, even before the PRs above it exist). Otherwise, amend or fix up its commits with improved messages; pushing them then needs `--force-with-lease`.
Stage individual file paths, never directories, `git add -A` or `git commit -a`, so untracked files and unrelated changes stay out. When amending or fixing up, put a change that only fixes a failing lint/build/test into the commit that introduced the failure. Check the current branch name before committing, amending or fixing up. Push commands must always name the remote branch.

Whenever you change a PR description, fetch the current one first so you don't overwrite edits made since. Follow the repository's PR template if it has one (GitHub looks in `.github/`, the repository root and `docs/`, e.g. `.github/pull_request_template.md`), and put nothing before its first header. Describe the end result the changes achieve; mention implementation details only when they deliver quantifiable improvements. Never describe changes that exist only between two commits of the PR but not relative to the target branch. If you feel you have to because a later commit is a proposed alternative to an earlier one, that alternative could be its own PR (stacked or cherry-picked).
