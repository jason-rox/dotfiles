import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from test_plan_pr_wave import SCRIPT, load_planner, pr

CREATION_SCRIPT = (
    SCRIPT.parents[2]
    / "creating-and-updating-prs"
    / "scripts"
    / "analyze_pr_topology.py"
)


class VerificationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.checkout = Path(temporary.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "tests@example.com")
        self.git("config", "user.name", "Tests")
        self.root = self.write_commit("root", "root.txt")
        self.git("switch", "-c", "left")
        self.left = self.write_commit("left", "left.txt")
        self.git("switch", "-c", "right")
        self.right = self.write_commit("right", "right.txt")
        self.git("switch", "-c", "join")
        self.join = self.write_commit("join", "join.txt")
        self.git("switch", "-c", "independent")
        self.independent = self.write_commit("independent", "independent.txt")
        self.git("switch", "main")
        self.rows = [
            self.row(1, "left", "main", self.left, self.root),
            self.row(2, "right", "left", self.right, self.left),
            self.row(3, "join", "right", self.join, self.right),
            self.row(4, "independent", "join", self.independent, self.join),
        ]
        self.check = [
            sys.executable,
            "-c",
            (
                "from pathlib import Path; "
                "raise SystemExit(Path('join.txt').exists() and "
                "not (Path('left.txt').exists() and Path('right.txt').exists()))"
            ),
        ]

    def git(self, *args):
        return subprocess.run(
            ["git", *args],
            cwd=self.checkout,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def write_commit(self, message, name, value="content"):
        (self.checkout / name).write_text(value)
        self.git("add", name)
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    @staticmethod
    def row(number, head, base, head_oid, base_oid):
        return {
            **pr(number, head, base),
            "headRefOid": head_oid,
            "baseRefOid": base_oid,
            "baseForcePushes": [],
        }

    def plan(self, edges, selectors=("1..4",)):
        module = load_planner()
        return module.plan_wave(
            selectors,
            self.rows,
            "alice",
            repository="acme/widgets",
            dependency_edges=edges,
            default_branch="main",
        )

    def verify(self, edges, *, check=None, root=None, selectors=("1..4",), **kwargs):
        module = load_planner()
        return module.verify_dependencies(
            self.plan(edges, selectors),
            self.check if check is None else check,
            directory=self.checkout,
            root=root,
            **kwargs,
        )

    def test_stacked_deltas_verify_multiple_dependencies_and_pass_alone(self):
        refs = self.git("show-ref")
        worktrees = self.git("worktree", "list", "--porcelain")
        results = self.verify([(1, 3), (2, 3), (1, 4)])["vertices"]
        self.assertEqual("passes_alone", results[2]["finding"])
        self.assertEqual("passes_with_claimed_ancestors_only", results[3]["finding"])
        self.assertEqual([1, 2, 3], results[3]["claimed"]["applied_order"])
        self.assertEqual("check_failed", results[3]["alone"]["status"])
        self.assertEqual("supported", results[3]["edge_tests"][1]["finding"])
        self.assertEqual("supported", results[3]["edge_tests"][2]["finding"])
        self.assertEqual(
            "not_required_by_check", results[4]["edge_tests"][1]["finding"]
        )
        self.assertEqual(refs, self.git("show-ref"))
        self.assertEqual(worktrees, self.git("worktree", "list", "--porcelain"))
        self.assertEqual("main", self.git("branch", "--show-current"))
        self.assertEqual("", self.git("status", "--porcelain"))

    def test_missing_edge_can_be_suggested_even_when_prerequisite_number_is_higher(
        self,
    ):
        self.rows[1]["number"] = 5
        self.rows[3]["number"] = 2
        module = load_planner()
        plan = module.plan_wave(
            ["1..5"],
            self.rows,
            "alice",
            repository="acme/widgets",
            dependency_edges=[(1, 3)],
            default_branch="main",
        )
        result = module.verify_dependencies(
            plan,
            self.check,
            directory=self.checkout,
        )["vertices"][3]
        self.assertEqual("possible_missing_dependency_or_pr_failure", result["finding"])
        self.assertEqual(
            [1, 5, 3], result["missing_edge_candidates"][5]["applied_order"]
        )
        self.assertEqual({5}, set(result["missing_edge_candidates"]))

    def test_claimed_source_is_checked_even_when_no_single_candidate_can_fix_it(self):
        result = self.verify([])["vertices"][3]
        self.assertEqual([], result["claimed_ancestors"])
        self.assertEqual([3], result["claimed"]["applied_order"])
        self.assertEqual("possible_missing_dependency_or_pr_failure", result["finding"])
        self.assertEqual({}, result["missing_edge_candidates"])

    def test_baseline_or_missing_executable_is_not_dependency_evidence(self):
        for command, status in [
            ([sys.executable, "-c", "raise SystemExit(1)"], "check_failed"),
            ([str(self.checkout / "missing-check")], "check_error"),
        ]:
            with self.subTest(status=status):
                result = self.verify([(1, 3)], check=command)
                self.assertEqual(status, result["root_baselines"][self.root]["status"])
                self.assertEqual(
                    "inconclusive_root_baseline", result["vertices"][3]["finding"]
                )
                self.assertEqual(
                    "inconclusive", result["vertices"][3]["edge_tests"][1]["finding"]
                )

    def test_apply_failure_and_missing_commit_are_distinct(self):
        self.git("switch", "join")
        replacement = self.write_commit("edit ancestor file", "left.txt", "edited")
        self.rows[2]["headRefOid"] = replacement
        self.rows[3]["headRefOid"] = "0" * 40
        result = self.verify([(1, 3), (2, 3)])["vertices"]
        self.assertEqual("apply_failed", result[3]["alone"]["status"])
        self.assertEqual("setup_error", result[4]["alone"]["status"])

    def fixture(self):
        fixture = self.checkout / "fixture.json"
        fixture.write_text(
            json.dumps(
                {
                    "viewer": "alice",
                    "repository": "acme/widgets",
                    "defaultBranch": "main",
                    "pullRequests": self.rows,
                }
            )
        )
        return fixture

    def test_both_skill_entry_points_produce_dependency_evidence(self):
        fixture = self.fixture()
        for script in (SCRIPT, CREATION_SCRIPT):
            with self.subTest(script=script.name):
                response = subprocess.run(
                    [
                        sys.executable,
                        str(script),
                        "--fixture",
                        str(fixture),
                        "--selector",
                        "1..4",
                        "--depends-on",
                        "1:3",
                        "--depends-on",
                        "2:3",
                        "--format",
                        "json",
                        "--check-root",
                        self.root,
                        "--check",
                        shlex.join(self.check),
                    ],
                    cwd=self.checkout,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                result = json.loads(response.stdout)
                self.assertEqual([[1, 3], [2, 3]], result["dependency_graph"]["edges"])
                self.assertEqual(
                    [[1, 2], [2, 3], [3, 4]], result["base_graph"]["edges"]
                )
                self.assertEqual(
                    "passes_alone",
                    result["dependency_verification"]["vertices"]["4"]["finding"],
                )

    def test_rewritten_selected_and_unselected_parent_fail_closed(self):
        self.git("switch", "-c", "rewritten", self.root)
        rewritten = self.write_commit("rewrite", "replacement.txt")
        self.rows[0]["headRefOid"] = rewritten
        self.rows[1]["baseRefOid"] = rewritten
        for selectors in (("1", "2"), ("2",)):
            with self.subTest(selectors=selectors):
                result = self.verify([], root=self.root, selectors=selectors)[
                    "vertices"
                ][2]
                self.assertEqual("inconclusive", result["finding"])
                self.assertIn("unique strict delta boundary", result["alone"]["detail"])

    def test_split_checks_exact_destination_not_unselected_current_parent(self):
        fixture = self.fixture()
        snapshot_only = subprocess.run(
            [
                sys.executable,
                str(CREATION_SCRIPT),
                "--fixture",
                str(fixture),
                "--selector",
                "3",
                "--format",
                "json",
            ],
            cwd=self.checkout,
            env={**os.environ, "PATH": ""},
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual([3], json.loads(snapshot_only.stdout)["selected_prs"])
        command = [
            sys.executable,
            str(CREATION_SCRIPT),
            "--fixture",
            str(fixture),
            "--selector",
            "3",
            "--format",
            "json",
            "--check",
            shlex.join(self.check),
        ]
        for supplied in ([], ["--check-root", "main"]):
            response = subprocess.run(
                [*command, *supplied],
                cwd=self.checkout,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(2, response.returncode)
            self.assertIn("exact proposed destination commit OID", response.stderr)
        response = subprocess.run(
            [*command, "--check-root", self.root],
            cwd=self.checkout,
            check=True,
            capture_output=True,
            text=True,
        )
        result = json.loads(response.stdout)["dependency_verification"]["vertices"]["3"]
        self.assertEqual(self.root, result["destination_oid"])
        self.assertEqual("check_failed", result["alone"]["status"])

    def test_parent_reset_to_ancestor_uses_recorded_previous_head(self):
        self.rows[0]["headRefOid"] = self.root
        self.rows[0]["state"] = "MERGED"
        self.rows[1]["baseRefOid"] = self.root
        del self.rows[1]["baseForcePushes"]
        check = ["/bin/sh", "-c", "test ! -e right.txt || test -e left.txt"]
        options = {"selectors": ("2",), "root": self.root, "check": check}
        unknown = self.verify([], **options)["vertices"][2]
        self.assertEqual("inconclusive", unknown["finding"])
        self.assertIn("history is unavailable", unknown["alone"]["detail"])

        self.rows[1]["baseForcePushes"] = [{"before": self.left, "after": self.root}]
        verified = self.verify([], **options)["vertices"][2]
        self.assertEqual(self.left, verified["delta_base_oid"])
        self.assertEqual("check_failed", verified["alone"]["status"])

        self.git("switch", "--detach", self.left)
        second_parent_head = self.write_commit("more parent work", "more.txt")
        self.rows[1]["headRefOid"] = self.write_commit("new child", "right.txt")
        self.rows[1]["baseForcePushes"].append(
            {"before": second_parent_head, "after": self.root}
        )
        maximal = self.verify([], **options)["vertices"][2]
        self.assertEqual(second_parent_head, maximal["delta_base_oid"])
        self.assertEqual("check_failed", maximal["alone"]["status"])

        self.git("switch", "--detach", self.left)
        other_parent_head = self.write_commit("parallel parent work", "other.txt")
        self.git("switch", "--detach", self.rows[1]["headRefOid"])
        self.git(
            "merge", "--no-ff", "-m", "merge parallel parent work", other_parent_head
        )
        self.rows[1]["headRefOid"] = self.git("rev-parse", "HEAD")
        self.rows[1]["baseForcePushes"].append(
            {"before": other_parent_head, "after": self.root}
        )
        ambiguous = self.verify([], **options)["vertices"][2]
        self.assertEqual("inconclusive", ambiguous["finding"])
        self.assertIn("unique strict delta boundary", ambiguous["alone"]["detail"])

    def test_parent_reset_with_unrecorded_child_fork_point_is_inconclusive(self):
        self.git("switch", "left")
        later_parent = self.write_commit("parent advanced after fork", "more.txt")
        self.rows[0]["headRefOid"] = self.root
        self.rows[1]["baseRefOid"] = self.root
        self.rows[1]["baseForcePushes"] = [{"before": later_parent, "after": self.root}]
        options = {"selectors": ("2",), "root": self.root, "check": ["/bin/true"]}
        result = self.verify([], **options)["vertices"][2]
        self.assertEqual("inconclusive", result["finding"])
        self.assertIsNone(result["delta_base_oid"])
        self.assertIn(
            "at a recorded parent tip; supply --delta-base", result["alone"]["detail"]
        )

        self.rows[1]["baseForcePushes"].insert(
            0, {"before": self.root, "after": self.left}
        )
        result = self.verify([], **options)["vertices"][2]
        self.assertEqual(self.left, result["delta_base_oid"])
        self.assertEqual("passes_alone", result["finding"])

    def test_unclassified_ancestor_base_in_child_only_fixture_is_inconclusive(self):
        self.rows = [self.rows[1]]
        self.rows[0]["baseRefOid"] = self.root
        del self.rows[0]["baseForcePushes"]
        response = subprocess.run(
            [
                sys.executable,
                str(CREATION_SCRIPT),
                "--fixture",
                str(self.fixture()),
                "--selector",
                "2",
                "--format",
                "json",
                "--check-root",
                self.root,
                "--check",
                "/bin/true",
            ],
            cwd=self.checkout,
            check=True,
            capture_output=True,
            text=True,
        )
        result = json.loads(response.stdout)["dependency_verification"]["vertices"]["2"]
        self.assertEqual("inconclusive", result["finding"])
        self.assertIsNone(result["delta_base_oid"])
        self.assertIn("base is unclassified", result["alone"]["detail"])
        self.assertIn("--delta-base", result["alone"]["detail"])

    def test_shallow_history_cannot_establish_stack_or_integration_boundary(self):
        self.git("switch", "left")
        later_parent = self.write_commit("parent advanced after fork", "more.txt")
        self.rows[0]["headRefOid"] = self.root
        self.rows[1]["baseRefOid"] = self.root
        self.rows[1]["baseForcePushes"] = [{"before": later_parent, "after": self.root}]
        origin = self.checkout.as_uri()
        clone = self.checkout / "shallow"
        self.git("clone", "--single-branch", "--branch", "right", origin, str(clone))
        self.checkout = clone
        self.git("fetch", "--depth=1", "origin", "left")
        self.assertEqual("true", self.git("rev-parse", "--is-shallow-repository"))
        self.assertEqual(later_parent, self.git("rev-parse", "FETCH_HEAD"))
        self.assertEqual(self.left, self.git("rev-parse", f"{self.right}^"))
        options = {"selectors": ("2",), "root": self.root, "check": ["/bin/true"]}
        result = self.verify([], **options)["vertices"][2]
        self.assertEqual("inconclusive", result["finding"])
        self.assertIsNone(result["delta_base_oid"])
        self.assertIn(
            "unshallow the checkout or supply --delta-base", result["alone"]["detail"]
        )

        supplied = self.verify([], delta_bases={2: self.left}, **options)["vertices"][2]
        self.assertEqual(self.left, supplied["delta_base_oid"])
        self.assertEqual("passes_alone", supplied["finding"])

        self.rows = [self.rows[1]]
        self.rows[0]["baseClassification"] = "integration"
        result = self.verify([], **options)["vertices"][2]
        self.assertEqual("inconclusive", result["finding"])
        self.assertIsNone(result["delta_base_oid"])
        self.assertIn("unshallow", result["alone"]["detail"])

    def test_open_parent_tip_must_match_child_base_snapshot(self):
        self.git("switch", "left")
        self.rows[0]["headRefOid"] = self.write_commit("parent advanced", "more.txt")
        self.rows[1]["baseRefOid"] = self.root
        options = {"selectors": ("2",), "root": self.root, "check": ["/bin/true"]}
        result = self.verify([], **options)["vertices"][2]
        self.assertEqual("inconclusive", result["finding"])
        self.assertIsNone(result["delta_base_oid"])
        self.assertIn(
            "refresh the snapshot or supply --delta-base", result["alone"]["detail"]
        )

        result = self.verify([], delta_bases={2: self.left}, **options)["vertices"][2]
        self.assertEqual(self.left, result["delta_base_oid"])
        self.assertEqual("passes_alone", result["finding"])

    def test_edge_removal_drops_ancestors_reachable_only_through_that_edge(self):
        check = [
            sys.executable,
            "-c",
            "from pathlib import Path; raise SystemExit(Path('join.txt').exists() and not Path('left.txt').exists())",
        ]
        result = self.verify([(1, 2), (2, 3)], check=check)["vertices"][3][
            "edge_tests"
        ][2]
        self.assertEqual([3], result["without_prerequisite"]["applied_order"])
        self.assertEqual("supported", result["finding"])

    def test_staged_diff_contract_exposes_trailing_whitespace(self):
        self.git("switch", "left")
        self.rows[0]["headRefOid"] = self.write_commit(
            "whitespace", "whitespace.txt", "bad \n"
        )
        result = self.verify(
            [], check=["git", "diff", "--cached", "--check"], selectors=("1",)
        )
        self.assertEqual("pass", result["root_baselines"][self.root]["status"])
        self.assertEqual("check_failed", result["vertices"][1]["alone"]["status"])

    def test_host_git_checkout_cannot_invoke_configured_smudge_filter(self):
        self.git("switch", "main")
        self.write_commit(
            "configure attributes", ".gitattributes", "root.txt filter=fixture\n"
        )
        root = self.git("rev-parse", "HEAD")
        self.git("switch", "-c", "filtered")
        head = self.write_commit("change root", "root.txt", "updated\n")
        self.rows = [self.row(1, "filtered", "main", head, root)]
        marker = self.checkout / "filter-ran-on-host"
        command = f"touch {shlex.quote(str(marker))}; cat"
        config = self.checkout / "global.gitconfig"
        self.git("config", "--file", str(config), "filter.fixture.smudge", command)
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)}):
            control = self.checkout / "control-checkout"
            self.git("worktree", "add", "--detach", str(control), root)
            self.assertTrue(
                marker.exists(), "fixture filter must run in an ordinary checkout"
            )
            marker.unlink()
            self.git("worktree", "remove", "--force", str(control))
            report = self.verify([], root=root, selectors=("1",), check=["/bin/true"])
        self.assertTrue(report["sandboxed"])
        self.assertEqual("pass", report["vertices"][1]["alone"]["status"])
        self.assertFalse(marker.exists())

    def test_advanced_nondefault_integration_branch_uses_merge_base(self):
        self.git("switch", "-c", "release/1")
        branch_point = self.write_commit("release", "release.txt")
        self.git("switch", "-c", "release-feature")
        head = self.write_commit("feature", "release-feature.txt")
        self.git("switch", "release/1")
        latest = self.write_commit("unrelated release change", "unrelated.txt")
        self.rows = [self.row(1, "release-feature", "release/1", head, latest)]
        self.rows[0]["baseClassification"] = "integration"
        result = self.verify([], selectors=("1",), check=["/bin/true"])["vertices"][1]
        self.assertEqual(branch_point, result["delta_base_oid"])
        self.assertEqual(latest, result["destination_oid"])
        self.assertEqual("passes_alone", result["finding"])

    def test_explicit_delta_base_recovers_stale_stack_and_validates_ancestry(self):
        self.git("switch", "-c", "rewritten-base", self.root)
        rewritten = self.write_commit("rewrite", "replacement.txt")
        self.rows[1]["headRefOid"] = rewritten
        self.rows[2]["baseRefOid"] = rewritten
        self.rows = [self.rows[2]]
        fixture = self.fixture()
        command = [
            sys.executable,
            str(SCRIPT),
            "--fixture",
            str(fixture),
            "--selector",
            "3",
            "--format",
            "json",
            "--check-root",
            self.root,
            "--check",
            shlex.join(self.check),
        ]
        response = subprocess.run(
            command, cwd=self.checkout, check=True, capture_output=True, text=True
        )
        unclassified = json.loads(response.stdout)["dependency_verification"][
            "vertices"
        ]["3"]
        self.assertEqual("inconclusive", unclassified["finding"])
        self.assertIn("base is unclassified", unclassified["alone"]["detail"])
        self.assertIsNone(unclassified["delta_base_oid"])
        self.rows[0]["baseClassification"] = "pr-head"
        known = self.verify([], selectors=("3",), root=self.root)["vertices"][3]
        self.assertEqual("inconclusive", known["finding"])
        self.assertIn("unique strict delta boundary", known["alone"]["detail"])
        response = subprocess.run(
            [*command, "--delta-base", f"3={self.right}"],
            cwd=self.checkout,
            check=True,
            capture_output=True,
            text=True,
        )
        good = json.loads(response.stdout)["dependency_verification"]["vertices"]["3"]
        self.assertEqual(self.right, good["delta_base_oid"])
        self.assertEqual("check_failed", good["alone"]["status"])
        for invalid in (rewritten, self.join, "HEAD"):
            with self.subTest(invalid=invalid):
                bad = self.verify(
                    [], selectors=("3",), root=self.root, delta_bases={3: invalid}
                )["vertices"][3]
                self.assertEqual("setup_error", bad["alone"]["status"])
                self.assertIsNone(bad["delta_base_oid"])

    def test_linux_sandbox_finds_path_and_extra_tools_without_exposing_credentials(
        self,
    ):
        if sys.platform != "linux":
            self.skipTest("Linux sandbox test")
        fake_home = self.checkout / "host home"
        default_bin = fake_home / ".local/bin"
        extra_bin = fake_home / "installation bin"
        default_bin.mkdir(parents=True)
        extra_bin.mkdir()
        for directory, name in ((default_bin, "path-tool"), (extra_bin, "extra-tool")):
            tool = directory / name
            tool.write_text("#!/bin/sh\nprintf '%s\\n' tool-ran\n")
            tool.chmod(0o755)
        files = [
            ".ssh/id_fixture",
            ".config/gh/hosts.yml",
            ".aws/credentials",
            ".docker/config.json",
            ".netrc",
            ".git-credentials",
            "Library/Keychains/fixture",
        ]
        for name in files:
            location = fake_home / name
            location.parent.mkdir(parents=True, exist_ok=True)
            location.write_text("fake credential")
        check = [
            "/bin/sh",
            "-ec",
            (
                'test "$(path-tool)" = tool-ran; test "$(extra-tool)" = tool-ran; '
                'for target; do if test -s "$target"; then exit 1; fi; done; '
                'if touch "$1" 2>/dev/null; then exit 1; fi'
            ),
            "check",
            *[str(fake_home / name) for name in files],
        ]
        with mock.patch.dict(
            os.environ, {"HOME": str(fake_home), "PATH": str(default_bin)}
        ):
            report = self.verify(
                [], selectors=("1",), check=check, tool_paths=(extra_bin,)
            )
        self.assertEqual("pass", report["vertices"][1]["alone"]["status"])

    def test_macos_profile_denies_network_and_limits_write_and_credential_reads(self):
        load_planner()
        profile = sys.modules["check_sandbox"]._macos_profile(
            [Path("/private/tmp/check worktree"), Path("/private/tmp/check home")],
            [Path("/Users/example/.ssh"), Path("/Users/example/Library/Keychains")],
        )
        self.assertIn("(deny network*)", profile)
        self.assertIn("(deny ipc-posix-sem*)", profile)
        self.assertIn("(deny ipc-posix-shm*)", profile)
        self.assertIn("(deny file-write*)", profile)
        self.assertIn(
            '(allow file-write* (subpath "/private/tmp/check worktree") (subpath "/private/tmp/check home")',
            profile,
        )
        self.assertIn(
            '(deny file-read* (subpath "/Users/example/.ssh") (subpath "/Users/example/Library/Keychains"))',
            profile,
        )
        self.assertIn("com.apple.securityd", profile)

    @unittest.skipUnless(sys.platform == "darwin", "macOS sandbox test")
    def test_macos_sandbox_live_write_and_network_policy(self):
        load_planner()
        sandbox = sys.modules["check_sandbox"]
        scratch = self.checkout.resolve() / "scratch"
        scratch.mkdir()
        if not sandbox.sandbox_available(scratch):
            self.skipTest("sandbox-exec unavailable")
        worktree = scratch / "worktree"
        worktree.mkdir()
        with socket.socket() as listener, socket.socket(socket.AF_UNIX) as local:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            socket_path = str(self.checkout / "host.sock")
            local.bind(socket_path)
            local.listen()
            result = sandbox.run_check(
                worktree,
                [
                    "/bin/sh",
                    "-ec",
                    (
                        'touch inside; if touch "$1" || /usr/bin/nc -z -G 1 127.0.0.1 "$2" '
                        '|| /usr/bin/nc -z -U "$3"; then exit 1; fi'
                    ),
                    "check",
                    str(self.checkout / "outside"),
                    str(listener.getsockname()[1]),
                    socket_path,
                ],
                10,
            )
        self.assertEqual("pass", result["status"], result)

    def test_no_sandbox_reports_unavailable_and_never_runs_check(self):
        module = load_planner()
        verification = sys.modules["pr_verification"]
        with (
            mock.patch.object(verification, "sandbox_available", return_value=False),
            mock.patch.object(verification, "run_check") as run,
        ):
            report = module.verify_dependencies(
                self.plan([]), self.check, directory=self.checkout
            )
            run.assert_not_called()
        self.assertEqual("unavailable", report["status"])
        self.assertFalse(report["sandboxed"])
        self.assertNotIn("vertices", report)
        with (
            mock.patch.object(verification, "sandbox_available", return_value=False),
            mock.patch("sys.stdout") as stdout,
        ):
            with mock.patch.object(
                module,
                "verify_dependencies",
                wraps=lambda plan, check, **opts: verification.verify_dependencies(
                    plan, check, directory=self.checkout, **opts
                ),
            ):
                self.assertEqual(
                    0,
                    module.main(
                        [
                            "--fixture",
                            str(self.fixture()),
                            "--selector",
                            "1",
                            "--format",
                            "json",
                            "--check",
                            "true",
                        ]
                    ),
                )
            output = "".join(call.args[0] for call in stdout.write.call_args_list)
            self.assertEqual(
                "unavailable", json.loads(output)["dependency_verification"]["status"]
            )
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            module.parse_args(["--selector", "1", "--allow-unsandboxed-check"])

    def test_sandbox_keeps_allowlisted_environment(self):
        with mock.patch.dict(
            os.environ,
            {
                "GH_TOKEN": "fixture",
                "SSH_AUTH_SOCK": "fixture",
                "SECRET_FIXTURE": "fixture",
            },
        ):
            report = self.verify(
                [],
                selectors=("1",),
                check=[
                    sys.executable,
                    "-c",
                    (
                        "import os; from pathlib import Path; "
                        "assert not {'GH_TOKEN','SSH_AUTH_SOCK','SECRET_FIXTURE'} & os.environ.keys(); "
                        "assert all(Path.cwd().parent in Path(os.environ[k]).parents for k in ('HOME','TMPDIR')); "
                        "assert not Path(os.environ['HOME'],'trial').exists(); Path(os.environ['HOME'],'trial').touch()"
                    ),
                ],
            )
        self.assertTrue(report["sandboxed"])
        self.assertEqual("pass", report["vertices"][1]["alone"]["status"])

    @unittest.skipUnless(sys.platform == "linux", "Linux sandbox test")
    def test_sandbox_limits_writes_and_has_no_host_network(self):
        load_planner()
        sandbox = sys.modules["check_sandbox"]
        scratch = self.checkout / "scratch"
        scratch.mkdir()
        if not sandbox.sandbox_available(scratch):
            self.skipTest("Linux namespace sandbox unavailable")
        worktree = scratch / "worktree"
        worktree.mkdir()
        command = [
            "/usr/bin/python3",
            "-c",
            (
                "import os,sys; from pathlib import Path; "
                "assert not Path(sys.argv[1]).exists(); "
                "assert {row.split(':',1)[0].strip() for row in Path('/proc/net/dev').read_text().splitlines()[2:]} == {'lo'}; "
                "assert not os.access('/usr',os.W_OK); "
                "Path('ok').touch(); Path(os.environ['HOME'],'ok').touch()"
            ),
            str(self.checkout / "root.txt"),
        ]
        result = sandbox.run_check(worktree, command, 10)
        self.assertEqual("pass", result["status"], result)

    @unittest.skipUnless(sys.platform == "linux", "Linux sandbox test")
    def test_host_unix_socket_in_exposed_tool_path_is_unreachable(self):
        load_planner()
        sandbox = sys.modules["check_sandbox"]
        tools = self.checkout / "tools"
        scratch = self.checkout / "scratch"
        worktree = scratch / "worktree"
        tools.mkdir()
        worktree.mkdir(parents=True)
        endpoint = str(tools / "host.sock")
        command = [
            "/usr/bin/python3",
            "-c",
            (
                "import errno, socket, subprocess, sys; from pathlib import Path\n"
                "assert Path(sys.argv[1]).is_socket(), 'socket path was not exposed'\n"
                "try:\n"
                "    with socket.socket(socket.AF_UNIX) as client:\n"
                "        client.connect(sys.argv[1])\n"
                "except OSError as error:\n"
                "    assert error.errno in (errno.EACCES, errno.EPERM), error\n"
                "else:\n"
                "    raise AssertionError('connected to host Unix socket')\n"
                "left, right = socket.socketpair()\n"
                "with left, right:\n"
                "    left.sendall(b'ok'); assert right.recv(2) == b'ok'\n"
                "    for address in (sys.argv[1], '\\0pr-check-abstract'):\n"
                "        for operation in (left.connect, left.bind):\n"
                "            try:\n"
                "                operation(address)\n"
                "            except OSError as error:\n"
                "                assert error.errno == errno.EPERM, error\n"
                "            else:\n"
                "                raise AssertionError('Unix endpoint operation allowed')\n"
                "try:\n"
                "    socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)\n"
                "except PermissionError:\n"
                "    pass\n"
                "else:\n"
                "    raise AssertionError('created Unix datagram socket pair')\n"
                "assert subprocess.run(['/bin/cat'], input=b'piped', capture_output=True, check=True).stdout == b'piped'\n"
                "if len(sys.argv) > 2:\n"
                "    subprocess.run([sys.argv[2], '-e', "
                "\"const r = require('node:child_process').spawnSync('/bin/cat', [], {input: 'piped'});"
                " if (r.error) throw r.error; if (r.status !== 0 || String(r.stdout) !== 'piped') process.exit(1);"
                '"], check=True)\n'
            ),
            endpoint,
        ]
        if node := shutil.which("node"):
            command.append(node)
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(endpoint)
            listener.listen()
            with socket.socket(socket.AF_UNIX) as control:
                control.connect(endpoint)
            result = sandbox.run_check(worktree, command, 10, tool_paths=(tools,))
        self.assertEqual("pass", result["status"], result)

    def test_timeout_kills_child_process_group(self):
        load_planner()
        sandbox = sys.modules["check_sandbox"]
        worktree = self.checkout / "worktree"
        worktree.mkdir()
        result = sandbox.run_check(
            worktree,
            ["/bin/sh", "-c", "(sleep 1.5; touch survived) & wait"],
            1,
        )
        self.assertIn("timed out", result["detail"])
        time.sleep(0.7)
        self.assertFalse((worktree / "survived").exists())

    def test_sigterm_cleans_scratch_and_kills_child(self):
        scratch = self.checkout / "temporary"
        scratch.mkdir()
        fixture = self.fixture()
        command = [
            sys.executable,
            str(SCRIPT),
            "--fixture",
            str(fixture),
            "--selector",
            "1",
            "--format",
            "json",
            "--check",
            shlex.join(
                ["/bin/sh", "-c", "sleep 30 & printf '%s' $! > child.pid; wait"]
            ),
        ]
        with subprocess.Popen(
            command,
            cwd=self.checkout,
            env={**os.environ, "TMPDIR": str(scratch)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as process:
            try:
                deadline = time.monotonic() + 10
                while (
                    not (
                        pid_files := list(scratch.glob("*/scratch/worktree/child.pid"))
                    )
                    or not pid_files[0].stat().st_size
                ):
                    if time.monotonic() >= deadline or process.poll() is not None:
                        self.fail("check process did not start")
                    time.sleep(0.02)
                process.send_signal(signal.SIGTERM)
                _, stderr = process.communicate(timeout=5)
            finally:
                if process.poll() is None:
                    process.kill()
        self.assertIn("cancelled by SIGTERM", stderr)
        self.assertEqual([], list(scratch.iterdir()))

    def test_sigterm_kills_check_process_group(self):
        load_planner()
        sandbox = sys.modules["check_sandbox"]
        worktree = self.checkout / "worktree"
        worktree.mkdir()
        script = (
            "import sys; from pathlib import Path; from check_sandbox import cancel_on_sigterm, run_check; "
            "exec('with cancel_on_sigterm():\\n run_check(Path(sys.argv[1]), "
            '["/bin/sh", "-c", "(sleep 1.5; touch survived) & touch started; wait"], 30)\')'
        )
        with subprocess.Popen(
            [sys.executable, "-B", "-c", script, str(worktree)],
            cwd=Path(sandbox.__file__).parent,
            stderr=subprocess.PIPE,
            text=True,
        ) as process:
            try:
                deadline = time.monotonic() + 5
                while not (worktree / "started").exists():
                    if time.monotonic() >= deadline or process.poll() is not None:
                        self.fail("check process did not start")
                    time.sleep(0.02)
                process.send_signal(signal.SIGTERM)
                _, stderr = process.communicate(timeout=5)
            finally:
                if process.poll() is None:
                    process.kill()
        self.assertIn("cancelled by SIGTERM", stderr)
        time.sleep(1.6)
        self.assertFalse((worktree / "survived").exists())
