# Personal agent instructions

## Workspace

Don't write temporary docs or intermediate output for your own reference in the root of the current workspace, where they could end up in the git staging area. Use the scratch space your harness provides, `$TMPDIR` or `/tmp`.

New source files must not claim copyright ownership or authorship. This tends to slip in when copying another file that has such a header.

When working in multiple repositories or worktrees (even of the same repository), run every shell command from an explicit absolute directory by prefixing it with `cd {absolute path} &&`, unless you are neither using parallel agents nor doing tasks in parallel and can guarantee the steps run sequentially.

When using absolute paths, know whether you are in a git worktree. If you are, use that worktree's path, not the main checkout's.

## Files and search

When searching from the shell, use `rg` instead of `grep`/`git grep`. It uses Rust regex syntax and skips hidden and gitignored paths by default (`rg -uu` includes them).

Prefer your file-reading and file-editing tools over `cat`, `sed -n`, `awk`, shell redirection, `echo`, `sed -i` or heredocs.

## Web

When using `curl`, always pass `-f`, `-L` (unless the URL isn't HTTP/HTTPS or you are investigating redirects) and `--retry 1`.

If I have manually approved fetching a page of a documentation site, you may fetch other pages on that same host without asking (this does not extend to other subdomains).

Never fetch `api.github.com` or `github.com` URLs directly (e.g. with `curl` or a web fetch tool).
Use your GitHub integration or MCP tools instead.
To inspect multiple files of a GitHub repository, consider a temporary `--depth 1` clone (deeper if needed) of its latest stable release tag or the version you need. If you suspect an upstream bug, search the repository's issues and PRs, including closed ones.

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

If at least three review rounds (not necessarily consecutive) raise the same non-minor concern or the same kind of non-minor issue in one area of the PR diff, the agent addressing the latest round should strongly consider rewriting or redesigning that area from scratch to avoid repeated review-fix cycles.

Rebutting a human reviewer's feedback (replying that no change is needed) takes a much higher bar than rebutting feedback from review bots or reviewers you run. Treat feedback as human whenever a person's account posted it, even if its text looks AI-generated. Rebut it on your own only when it's clearly wrong, e.g. it misreads the code or rests on a claim you can disprove. If it has even slight merit, as most design choices do, and you don't intend to implement all of it, ask me for a decision before replying, even if you disagree with it.

## Dependencies

When exploring registries (e.g. npm, PyPI, Maven Central, Bazel Central Registry, crates.io, Docker Hub) for third-party dependencies to add to the current project, compare candidates' version and update history, their record of CVE reports and how those were handled, and, if the homepage is a repository (GitHub, GitLab, etc.), the number of open issues and PRs and the rate at which they are created.

To get information about a third-party package, prefer the package manager's own commands (e.g. `npm view`, `cargo info`, `docker search`). If I have manually approved fetching a page about a package on a registry site (e.g. Pulumi Registry, PyPI, npm, crates.io, Docker Hub), you may fetch other pages about that same package without asking (this does not extend to other packages by the same author).
