# /// script
# requires-python = ">=3.14"
# dependencies = ["libcst==1.9.0", "pydantic==2.14.4", "protobuf==7.37.0"]
# ///

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).parents[1] / "scripts" / "render_pr_dashboard.py"
sys.path.insert(0, str(Path(__file__).parents[2] / "_shared"))

from pr_graph import GraphError  # noqa: E402


_RENDERER = None


def load_renderer():
    global _RENDERER
    if _RENDERER is not None:
        return _RENDERER
    spec = importlib.util.spec_from_file_location("render_pr_dashboard", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    _RENDERER = module
    return module


def author(login=None, typename="User"):
    if login is None:
        return None
    return {"__typename": typename, "login": login}


def conn(nodes, *, total=None, has_next=False):
    return {
        "totalCount": len(nodes) if total is None else total,
        "pageInfo": {"hasNextPage": has_next, "endCursor": "cursor"},
        "nodes": nodes,
    }


def pr(
    number,
    head="main-feature",
    base="main",
    *,
    title=None,
    body="",
    state="OPEN",
    head_oid=None,
    base_oid=None,
    files=None,
    threads=None,
    comments=None,
    reviews=None,
    mergeable="MERGEABLE",
    merge_state="CLEAN",
    ci="SUCCESS",
    review_decision="APPROVED",
    draft=False,
    head_repository="acme/widgets",
):
    return {
        "number": number,
        "url": f"https://github.com/acme/widgets/pull/{number}",
        "title": f"PR {number}" if title is None else title,
        "body": body,
        "state": state,
        "isDraft": draft,
        "headRefName": head,
        "headRefOid": head_oid or f"{number:040x}",
        "baseRefName": base,
        "baseRefOid": base_oid or f"{number + 1000:040x}",
        "headRepository": None if head_repository is None else {"nameWithOwner": head_repository},
        "mergeable": mergeable,
        "mergeStateStatus": merge_state,
        "reviewDecision": review_decision,
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": ci}}}] if ci else []},
        "files": conn([{"changeType": "MODIFIED", **file} for file in files or []]),
        "reviewThreads": conn(threads or []),
        "comments": conn(comments or []),
        "reviews": conn(reviews or []),
    }


def thread(logins, *, resolved=False, total=None):
    return {
        "isResolved": resolved,
        "comments": {
            "totalCount": len(logins) if total is None else total,
            "nodes": [{"author": author(login)} for login in logins],
        },
    }


def entry(number, **kwargs):
    return {"number": number, **kwargs}


def state(entries):
    return {"repository": "acme/widgets", "pullRequests": entries}


def validated(entries):
    return load_renderer().validate_state(state(entries))


def payload(data):
    return load_renderer().PullRequestPayload.model_validate(data)


def payload_list(items):
    return [payload(item) for item in items]


def analysis_model(data):
    return load_renderer().pr_code_stats.AnalysisResult.model_validate(data)


def ok_entry(data):
    return load_renderer().AnalysisOkEntry(status="ok", result=analysis_model(data))


def unavailable_entry(reason):
    return load_renderer().AnalysisUnavailableEntry(status="unavailable", reason=reason)


def managed_entry(number, **kwargs):
    return load_renderer().ManagedPullRequest.model_validate(entry(number, **kwargs))


class ClassificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_renderer()

    def test_must_not_be_tests(self):
        for path in [
            "src/latest.ts", "attestation.py", "contest.py", "Manifest.java",
            "testimonial.tsx", "pytest.ini", "testing.py", "api/spec/openapi.yaml",
        ]:
            with self.subTest(path=path):
                self.assertEqual("source", self.m.classify_file(path))

    def test_must_be_tests(self):
        for path in [
            "tests/a.py", "pkg/foo_test.go", "web/a.test.tsx", "web/a.spec.ts",
            "test_x.py", "conftest.py", "FooTest.java", "Tests/AppTests.swift",
            "spec/models/user_spec.rb", "__snapshots__/a.snap", "test-utils.ts",
        ]:
            with self.subTest(path=path):
                self.assertEqual("test", self.m.classify_file(path))

    def test_lockfiles_and_generated_patterns(self):
        self.assertEqual("lockfile", self.m.classify_file("web/package-lock.json"))
        self.assertEqual("lockfile", self.m.classify_file("uv.lock"))
        for path in [
            "vendor/x.go", "third_party/x.js", "node_modules/x.js", "dist/bundle.js",
            "proto/x.pb.go", "web/app.min.js", "web/app.css.map", "x_pb2.py",
            "x_pb2_grpc.pyi", "api.generated.ts",
        ]:
            with self.subTest(path=path):
                self.assertEqual("generated", self.m.classify_file(path))

    def test_attributes_force_and_disable_generated(self):
        attrs = {"linguist-generated": "true"}
        self.assertEqual("generated", self.m.classify_file("src/normal.py", attrs))
        attrs = {"linguist-vendored": "set"}
        self.assertEqual("generated", self.m.classify_file("src/normal.py", attrs))
        attrs = {"linguist-generated": "false"}
        self.assertEqual("source", self.m.classify_file("generated/client.py", attrs))


class LineStatsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_renderer()

    def files(self):
        return [
            self.m.FileLineCounts(path="src/a.py", additions=10, deletions=2),
            self.m.FileLineCounts(path="tests/a_test.py", additions=20, deletions=3),
            self.m.FileLineCounts(path="generated/x.pb.go", additions=100, deletions=4),
            self.m.FileLineCounts(path="uv.lock", additions=200, deletions=5),
        ]

    def test_override_true_counts_tests(self):
        result = self.m.line_stats(self.files(), "feature", managed_entry(1, testFocused=True), {})
        self.assertTrue(result.test_focused)
        self.assertEqual((30, 5), (result.additions, result.deletions))
        self.assertNotIn("test", result.excluded)
        self.assertEqual(100, result.excluded["generated"].additions)
        self.assertEqual(1, result.excluded["lockfile"].files)

    def test_override_false_excludes_tests_even_for_test_title(self):
        result = self.m.line_stats(self.files(), "test: x", managed_entry(1, testFocused=False), {})
        self.assertFalse(result.test_focused)
        self.assertEqual((10, 2), (result.additions, result.deletions))
        self.assertEqual(20, result.excluded["test"].additions)

    def test_auto_all_tests_and_title(self):
        only_tests = [self.m.FileLineCounts(path="tests/a_test.py", additions=2, deletions=1)]
        self.assertTrue(self.m.line_stats(only_tests, "feature", managed_entry(1), {}).test_focused)
        self.assertTrue(self.m.line_stats([], "test: x", managed_entry(1), {}).test_focused)
        self.assertTrue(self.m.line_stats([], "[d1 → #5] test(api): x", managed_entry(1), {}).test_focused)
        mixed = self.files()
        self.assertFalse(self.m.line_stats(mixed, "feature", managed_entry(1), {}).test_focused)


class HumanCountTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_renderer()

    def test_filters_and_splits_human_activity(self):
        item = pr(
            1,
            threads=[
                thread(["copilot", "human"], total=4),
                thread(["reviewer"], resolved=True),
                thread(["dependabot[bot]"]),
                thread(["alice"]),
                thread(["teammate"], resolved=False),
            ],
            comments=[{"author": author("human")}, {"author": author("Botty", "Bot")}, {"author": None}],
            reviews=[
                {"author": author("reviewer"), "body": "please change"},
                {"author": author("reviewer"), "body": "  "},
                {"author": author("helper"), "body": "note"},
            ],
        )
        result = self.m.human_counts(payload(item), "ALICE", ["helper"])
        self.assertEqual((2, 1, 3, True), (result.open, result.resolved, result.general, result.approximate))

    def test_deleted_account_counts_as_human(self):
        item = pr(1, comments=[{"author": None}])
        self.assertEqual(1, self.m.human_counts(payload(item), "alice", []).general)

    def test_zero_human_parts_are_hidden_and_approximate_only_marks_threads(self):
        model = self.m.build_model(
            validated([entry(1), entry(2), entry(3), entry(4), entry(5)]),
            payload_list([
                pr(1, head="h1", threads=[thread(["bob"], resolved=True)]),
                pr(2, head="h2", comments=[{"author": author("bob")}]),
                pr(3, head="h3", threads=[thread(["bob"], total=150)]),
                pr(4, head="h4", threads=[thread(["bob"])], comments=[{"author": author("bob")} for _ in range(3)]),
                pr(5, head="h5", threads=[thread(["bob"])], comments=[{"author": author("bob")}]),
            ]),
            me="alice", attribute_source={},
        )
        html_text = self.m.render_html(model)
        self.assertIn('title="Human threads: 1 resolved"', html_text)
        self.assertIn('title="Human comments: 1"', html_text)
        self.assertIn('title="Human threads: ≥1 open"', html_text)
        self.assertIn('title="Human threads: 1 open · 3 other comments"', html_text)
        self.assertIn('title="Human threads: 1 open · 1 other comment"', html_text)
        self.assertNotIn("0 open", html_text)
        self.assertNotIn("0 resolved", html_text)
        self.assertNotIn("≥0", html_text)


class MarkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_renderer()

    def test_owner_amends_attestation_and_external_target(self):
        body = (
            "Owner session: https://app.devin.ai/sessions/own). depth 3 review-fix\n"
            "Amends: https://github.com/other/widgets/pull/44\n"
            "Attestation: head abcdef1\n"
            "Attestation: head 1234567\n"
        )
        markers = self.m.parse_markers(payload(pr(2, body=body)), "acme/widgets")
        self.assertEqual("https://app.devin.ai/sessions/own", markers.owner_url)
        self.assertEqual(3, markers.depth)
        self.assertTrue(markers.review_fix)
        self.assertTrue(markers.is_amendment)
        self.assertEqual(44, markers.target)
        self.assertTrue(markers.target_external)
        self.assertEqual("1234567", markers.attestation)

    def test_same_repo_amends_and_title_fallback(self):
        body = "Amends: https://github.com/acme/widgets/pull/9"
        markers = self.m.parse_markers(payload(pr(2, body=body)), "acme/widgets")
        self.assertFalse(markers.target_external)
        fallback = self.m.parse_markers(payload(pr(3, title="[d2 -> #9] fix: repair")), "acme/widgets")
        self.assertTrue(fallback.is_amendment)
        self.assertEqual((2, 9), (fallback.depth, fallback.target))
        self.assertTrue(fallback.review_fix)
        main = self.m.parse_markers(payload(pr(4)), "acme/widgets")
        self.assertEqual(0, main.depth)

    def test_last_owner_session_marker_wins(self):
        body = (
            "Owner session: https://app.devin.ai/sessions/first depth 1\n"
            "Owner session: https://app.devin.ai/sessions/last depth 4 review-fix\n"
        )
        markers = self.m.parse_markers(payload(pr(2, body=body)), "acme/widgets")
        self.assertEqual("https://app.devin.ai/sessions/last", markers.owner_url)
        self.assertEqual(4, markers.depth)
        self.assertTrue(markers.review_fix)

    def test_sha_prefix_matching_requires_seven_characters(self):
        head = "abcdef1234567890"
        self.assertTrue(self.m.sha_matches("ABCDEF1", head))
        self.assertFalse(self.m.sha_matches("abcdef", head))
        self.assertFalse(self.m.sha_matches("bcdef12", head))

    def test_duplicate_amends_marker_uses_last_match(self):
        item = pr(
            1,
            body=(
                "Amends: https://github.com/acme/widgets/pull/10\n"
                "text between\n"
                "Amends: https://github.com/acme/widgets/pull/11"
            ),
        )
        markers = self.m.parse_markers(payload(item), "acme/widgets")
        self.assertEqual(11, markers.target)


class ReadinessAndGraphTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_renderer()

    def model(self, entries, prs):
        return self.m.build_model(validated(entries), payload_list(prs), me="alice", attribute_source={})

    def test_main_readiness_reasons(self):
        head = "abcdef1234567890" + "0" * 24
        amendment_body = "Amends: https://github.com/acme/widgets/pull/1"
        model = self.model(
            [entry(1, readyAtHead="aaaaaaa"), entry(2), entry(3, readyAtHead=head[:7])],
            [
                pr(1, head_oid=head, title="blocked"),
                pr(2, head="two", head_oid="bbbbbb" + "0" * 34, title="unmarked"),
                pr(3, head="three", head_oid=head, title="ready"),
                pr(4, head="fix", base="main-feature", body=amendment_body),
            ],
        )
        self.assertIn("New head since marked ready at aaaaaaa", model.nodes[1].reasons)
        self.assertIn("1 open amendment: #4", model.nodes[1].reasons)
        self.assertEqual(["Not marked ready"], model.nodes[2].reasons)
        self.assertTrue(model.nodes[3].ready)

    def test_amendment_readiness_reasons(self):
        head1 = "1111111" + "0" * 33
        head2 = "2222222" + "0" * 33
        old = "9999999"
        bodies = {
            4: f"Amends: https://github.com/acme/widgets/pull/1\nAttestation: head {head1}",
            5: f"Amends: https://github.com/acme/widgets/pull/1\nAttestation: head {old}",
            6: "Amends: https://github.com/acme/widgets/pull/1",
            7: "Amends: https://github.com/acme/widgets/pull/6",
        }
        model = self.model(
            [entry(1, readyAtHead=head1[:7])],
            [
                pr(1, head_oid=head1),
                pr(4, head="a4", base="main-feature", head_oid=head1, body=bodies[4]),
                pr(5, head="a5", base="main-feature", head_oid=head2, body=bodies[5]),
                pr(6, head="a6", base="main-feature", head_oid=head2, body=bodies[6]),
                pr(7, head="a7", base="a6", body=bodies[7]),
            ],
        )
        self.assertTrue(model.nodes[4].ready)
        self.assertIn(f"Attestation is for {old[:7]}, head is {head2[:7]}", model.nodes[5].reasons)
        self.assertIn("No attestation", model.nodes[6].reasons)
        self.assertIn("1 open amendment: #7", model.nodes[6].reasons)

    def test_external_amends_target_stays_outside_graph(self):
        head = "abcdef1" + "0" * 33
        external = "Amends: https://github.com/Other/Widgets/pull/44"
        model = self.model(
            [entry(44, readyAtHead=head[:7])],
            [
                pr(44, head="local", head_oid=head),
                pr(2, head="fix", base="not-local", body=external),
            ],
        )
        self.assertEqual([], model.amends_edges)
        self.assertTrue(model.nodes[44].ready)
        self.assertEqual([], model.warnings)
        self.assertIsNone(model.nodes[2].root)
        self.assertEqual(0, model.nodes[2].column)
        html_text = self.m.render_html(model)
        self.assertIn("d1 → Other/Widgets#44", html_text)

    def test_needs_omits_merged_prerequisite_from_card(self):
        model = self.model(
            [entry(1, dependsOn=[2]), entry(2)],
            [pr(1, head="one"), pr(2, head="two", state="MERGED")],
        )
        html_text = self.m.render_html(model)
        self.assertNotIn("needs #2", html_text)
        self.assertEqual([], model.depends_edges)

    def test_depends_stacked_empty_and_merged_prerequisite(self):
        entries = [entry(1), entry(2, dependsOn=[]), entry(3, dependsOn=[4]), entry(4), entry(5)]
        prs = [
            pr(1, head="one"),
            pr(2, head="two", base="one"),
            pr(3, head="three"),
            pr(4, head="four", state="MERGED"),
            pr(5, head="five", base="one"),
        ]
        model = self.model(entries, prs)
        self.assertEqual([(1, 5)], model.stacked_edges)
        self.assertEqual([], model.depends_edges)
        self.assertNotIn((1, 2), model.stacked_edges)

    def test_cycle_error(self):
        with self.assertRaisesRegex(GraphError, "cycle"):
            self.model(
                [entry(1, dependsOn=[2]), entry(2, dependsOn=[1])],
                [pr(1, head="one"), pr(2, head="two")],
            )

    def test_longest_path_and_amendment_columns(self):
        entries = [entry(1), entry(2, dependsOn=[1]), entry(3, dependsOn=[1]), entry(4, dependsOn=[2, 3])]
        amend1 = "Amends: https://github.com/acme/widgets/pull/4"
        amend2 = "Amends: https://github.com/acme/widgets/pull/5"
        model = self.model(
            entries,
            [
                pr(1, head="one"), pr(2, head="two"), pr(3, head="three"), pr(4, head="four"),
                pr(5, head="fix", base="four", body=amend1),
                pr(6, head="fixfix", base="fix", body=amend2),
            ],
        )
        self.assertEqual(0, model.nodes[1].column)
        self.assertEqual(1, model.nodes[2].column)
        self.assertEqual(1, model.nodes[3].column)
        self.assertEqual(2, model.nodes[4].column)
        self.assertEqual(2, model.nodes[5].column)
        self.assertEqual(2, model.nodes[6].column)

    def test_unchecked_base_edge_that_would_cycle_is_skipped_with_warning(self):
        model = self.m.build_model(
            validated([entry(1, dependsOn=[2]), entry(2)]),
            payload_list([pr(1, head="one", base="main"), pr(2, head="two", base="one")]),
            me="alice", attribute_source={},
        )
        self.assertEqual([(2, 1)], model.depends_edges)
        self.assertEqual([], model.stacked_edges)
        self.assertTrue(any("#1 → #2" in warning for warning in model.warnings))
        self.m.render_html(model)

    def test_cycle_among_recorded_depends_edges_still_fails(self):
        with self.assertRaises(GraphError):
            self.m.build_model(
                validated([entry(1, dependsOn=[2]), entry(2, dependsOn=[1])]),
                payload_list([pr(1, head="one"), pr(2, head="two")]),
                me="alice", attribute_source={},
            )


class RenderingBehaviorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_renderer()

    def test_same_column_edge_uses_30_and_75_percent_card_height(self):
        amendment = pr(2, head="fix", base="main-feature", body="Amends: https://github.com/acme/widgets/pull/1")
        model = self.m.build_model(
            validated([entry(1)]), payload_list([pr(1), amendment]), me="alice", attribute_source={}
        )
        layout_info = self.m.layout(model)
        path = self.m.edge_path(layout_info, 2, 1, "amends")
        source = layout_info.positions[2]
        target = layout_info.positions[1]
        sx = source.x + self.m.CARD_W
        sy = source.y + self.m.CARD_H * 0.30
        tx = target.x + self.m.CARD_W
        ty = target.y + self.m.CARD_H * 0.75
        def coordinate(value):
            return f"{value:.1f}".rstrip("0").rstrip(".")

        self.assertIn(f"M {coordinate(sx)} {coordinate(sy)}", path)
        self.assertIn(f", {coordinate(tx)} {coordinate(ty)}\"", path)

    def test_note_linkification_labels_and_escaping(self):
        same = self.m.note_html(
            "see https://github.com/acme/widgets/pull/12, please", "acme/widgets"
        )
        self.assertIn('href="https://github.com/acme/widgets/pull/12"', same)
        self.assertIn('>#12</a>, please', same)
        fragment = self.m.note_html(
            "see https://github.com/ACME/WIDGETS/pull/12#discussion_r1", "acme/widgets"
        )
        self.assertIn('>#12 comment</a>', fragment)
        other = self.m.note_html("see https://github.com/other/widgets/pull/12", "acme/widgets")
        self.assertIn('>link</a>', other)
        quoted = self.m.note_html('see https://example.com/a"b', "acme/widgets")
        self.assertIn("https://example.com/a&quot;b", quoted)
        self.assertNotIn('a"b', quoted)

    def test_write_atomic_uses_umask_file_mode(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "index.html"
            old_umask = os.umask(0o022)
            try:
                self.m.write_atomic(output, "html")
            finally:
                os.umask(old_umask)
            self.assertEqual(0o644, stat.S_IMODE(output.stat().st_mode))

    def test_write_atomic_closes_fd_and_removes_temp_on_setup_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "index.html"
            with (
                mock.patch("os.fchmod", side_effect=OSError("no chmod")),
                mock.patch("os.close", wraps=os.close) as close,
                self.assertRaises(OSError),
            ):
                self.m.write_atomic(output, "html")
            self.assertTrue(close.called)
            self.assertEqual([], list(Path(temporary).glob(".index.html.*")))

    def test_gh_failure_message_hides_command_and_shows_stderr(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state_path = root / "state.json"
            output = root / "index.html"
            state_path.write_text(json.dumps(state([entry(1)])))
            command = ["gh", "api", "graphql", "-f", "query=secret-query"]
            failure = subprocess.CalledProcessError(1, command, stderr="boom happened\n")
            stderr = io.StringIO()
            with mock.patch.object(self.m, "run_gh", side_effect=failure), mock.patch("sys.stderr", stderr):
                code = self.m.main(["--me", "alice", "--state", str(state_path), "--output", str(output)])
            self.assertEqual(1, code)
            self.assertEqual("error: gh failed: boom happened\n", stderr.getvalue())
            self.assertNotIn("secret-query", stderr.getvalue())

    def test_missing_state_file_message(self):
        with tempfile.TemporaryDirectory() as temporary:
            missing = Path(temporary) / "missing.json"
            stderr = io.StringIO()
            with mock.patch("sys.stderr", stderr):
                code = self.m.main(["--me", "alice", "--state", str(missing)])
            self.assertEqual(1, code)
            self.assertEqual(
                f"error: state file {missing} not found; create it as described in references/pr-dashboard.md\n",
                stderr.getvalue(),
            )

    def test_invalid_state_and_snapshot_json_messages(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state_path = root / "state.json"
            snapshot_path = root / "snapshot.json"
            state_path.write_text("{")
            stderr = io.StringIO()
            with mock.patch("sys.stderr", stderr):
                code = self.m.main(["--me", "alice", "--state", str(state_path)])
            self.assertEqual(1, code)
            self.assertTrue(stderr.getvalue().startswith(f"error: cannot parse {state_path}: Expecting property name"))
            state_path.write_text(json.dumps(state([])))
            snapshot_path.write_text("{")
            stderr = io.StringIO()
            with mock.patch("sys.stderr", stderr):
                code = self.m.main(["--me", "alice", "--state", str(state_path), "--snapshot", str(snapshot_path)])
            self.assertEqual(1, code)
            self.assertTrue(stderr.getvalue().startswith(f"error: cannot parse {snapshot_path}: Expecting property name"))

    def test_pull_request_enums_are_strict_or_display_fallbacks(self):
        with self.assertRaisesRegex(self.m.DashboardError, "OPEN"):
            self.m.normalize_snapshot_pr(pr(1, state="open"))
        item = payload(pr(
            1, mergeable="FUTURE_VALUE", merge_state="FUTURE_VALUE",
            review_decision="FUTURE_VALUE", ci="FUTURE_VALUE",
        ))
        self.assertEqual("UNKNOWN", item.mergeable)
        self.assertEqual("UNKNOWN", item.merge_state_status)
        self.assertIsNone(item.review_decision)
        self.assertEqual("UNKNOWN", item.commits.nodes[0].commit.status_check_rollup.state)

    def test_enum_fallbacks_pass_non_strings_to_normal_validation(self):
        item = payload(pr(
            1, mergeable="FUTURE_VALUE", merge_state="FUTURE_VALUE",
            review_decision="FUTURE_VALUE", ci="FUTURE_VALUE",
        ))
        self.assertEqual("UNKNOWN", item.mergeable)
        self.assertEqual("UNKNOWN", item.merge_state_status)
        self.assertIsNone(item.review_decision)
        for bad in ([], {"x": 1}, 5):
            for field in ("mergeable", "mergeStateStatus", "reviewDecision"):
                data = pr(1)
                data[field] = bad
                with self.subTest(field=field, bad=bad):
                    with self.assertRaisesRegex(self.m.DashboardError, "invalid payload"):
                        self.m.normalize_snapshot_pr(data)

    def test_snapshot_error_has_location_and_bool_number_is_rejected(self):
        data = pr(1, files=[{"path": "a.py", "additions": None, "deletions": 1}])
        with self.assertRaisesRegex(self.m.DashboardError, r"files\.nodes\.0\.additions"):
            self.m.normalize_snapshot_pr(data)
        data = pr(1)
        data["number"] = True
        with self.assertRaisesRegex(self.m.DashboardError, "integer numbers"):
            self.m.normalize_snapshot_pr(data)

    def test_snapshot_connections_with_next_page_are_rejected(self):
        item = pr(1)
        item["reviewThreads"]["pageInfo"]["hasNextPage"] = True
        del item["reviewThreads"]["totalCount"]
        with self.assertRaisesRegex(self.m.DashboardError, "incomplete"):
            self.m.normalize_snapshot_pr(item)


class CodeAnalysisRendererTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_renderer()

    def analysis(self):
        return {
            "version": self.m.pr_code_stats.ANALYZER_VERSION,
            "mergeBase": "abc",
            "head": "def",
            "moves": [],
            "renames": [],
            "symlinks": [],
            "duplicates": [],
            "duplicatesUnavailable": None,
            "files": [
                {
                    "path": "src/a.py", "oldPath": "src/a.py", "status": "M", "binary": False,
                    "python": True, "parseError": None, "additions": 80, "deletions": 40,
                    "movedAdded": 30, "movedRemoved": 10, "duplicatedAdded": 0,
                    "baseEmpty": False, "headEmpty": False, "pathChange": "modified",
                    "functions": {
                        "added": ["new_function"], "removed": ["old_function"],
                        "modified": ["changed_function"],
                        "moved": [{"from": "src/old.py::moved_function", "to": "moved_function"}],
                    },
                },
                {
                    "path": "src/broken.py", "oldPath": "src/broken.py", "status": "M", "binary": False,
                    "python": True, "parseError": "bad syntax", "additions": 0, "deletions": 0,
                    "movedAdded": 0, "movedRemoved": 0, "duplicatedAdded": 0,
                    "baseEmpty": False, "headEmpty": False, "pathChange": "modified", "functions": None,
                },
            ],
        }

    def test_pure_symlink_rename_has_no_local_mismatch_or_target_metric(self):
        result = self.analysis()
        result["files"] = [{
            "path": "link_b", "oldPath": "link_a", "status": "R", "binary": False,
            "python": False, "parseError": None, "additions": 0, "deletions": 0,
            "movedAdded": 0, "movedRemoved": 0, "duplicatedAdded": 0,
            "baseEmpty": False, "headEmpty": False, "pathChange": "modified", "functions": None,
        }]
        result["symlinks"] = []
        gh_files = [{"path": "link_b", "additions": 0, "deletions": 0}]
        model = self.m.build_model(
            validated([entry(1)]), payload_list([pr(1, files=gh_files)]), me="alice", attribute_source={},
            analysis_source={1: ok_entry(result)},
        )
        self.assertIsNone(model.nodes[1].lines.local_note)
        self.assertEqual([], model.nodes[1].lines.symlinks)
        html_text = self.m.render_html(model)
        self.assertNotIn('class="symlinks"', html_text)
        self.assertNotIn("∅ → ∅", html_text)

    def test_symlink_target_lines_are_compared_with_github_totals(self):
        item = pr(1, files=[{"path": "src/a.py", "additions": 81, "deletions": 41}])
        result = json.loads(json.dumps(self.analysis()))
        result["symlinks"] = [
            {"path": "link", "change": "retargeted", "oldTarget": "old.txt", "newTarget": "new.txt"}
        ]
        model = self.m.build_model(
            validated([entry(1)]), payload_list([item]), me="alice", attribute_source={},
            analysis_source={1: ok_entry(result)},
        )
        self.assertIsNone(model.nodes[1].lines.local_note)

    def test_injected_analysis_net_counts_functions_partial_and_mismatch(self):
        item = pr(1, files=[{"path": "src/a.py", "additions": 100, "deletions": 50}])
        result = self.analysis()
        model = self.m.build_model(
            validated([entry(1)]), payload_list([item]), me="alice", attribute_source={},
            analysis_source={1: ok_entry(result)},
        )
        node = model.nodes[1]
        self.assertEqual((50, 30), (node.lines.additions, node.lines.deletions))
        self.assertEqual(30, node.lines.moved)
        self.assertEqual(
            "Local diff +80 −40 differs from GitHub's +100 −50.",
            node.lines.local_note,
        )
        html_text = self.m.render_html(model)
        self.assertIn(" · 30 moved", html_text)
        self.assertIn("30 added and 10 removed lines are moved, re-indented or reformatted code", html_text)
        self.assertIn("Functions: +1 −1 · 1 moved · 1 modified (partial)", html_text)
        self.assertIn("Added: new_function", html_text)
        self.assertIn("Moved: src/old.py::moved_function → moved_function", html_text)
        self.assertIn("Parse errors: src/broken.py", html_text)

    def test_duplicated_and_symlink_metrics_and_tooltips(self):
        result = self.analysis()
        result["files"][0]["duplicatedAdded"] = 20
        result["duplicates"] = [{
            "range": {"path": "src/a.py", "start": 10, "end": 29},
            "source": {"path": "src/source.py", "start": 100, "end": 119},
        }]
        result["symlinks"] = [{
            "path": "link", "change": "retargeted",
            "oldTarget": "old.txt", "newTarget": "new.txt",
        }]
        model = self.m.build_model(
            validated([entry(1)]), payload_list([pr(1)]), me="alice", attribute_source={},
            analysis_source={1: ok_entry(result)},
        )
        lines = model.nodes[1].lines
        self.assertEqual((30, 20, 1), (lines.additions, lines.duplicated, len(lines.symlinks)))
        html_text = self.m.render_html(model)
        self.assertIn("20 duplicated", html_text)
        self.assertIn("1 symlink target changed", html_text)
        self.assertIn("src/source.py:100–119", html_text)
        self.assertIn("link: old.txt → new.txt", html_text)

        result["symlinks"].append({
            "path": "other", "change": "added", "oldTarget": None, "newTarget": "new.txt",
        })
        model = self.m.build_model(
            validated([entry(1)]), payload_list([pr(1)]), me="alice", attribute_source={},
            analysis_source={1: ok_entry(result)},
        )
        self.assertIn("2 symlink targets changed", self.m.render_html(model))

    def test_zero_metrics_are_hidden(self):
        result = self.analysis()
        for file in result["files"]:
            file["additions"] = file["deletions"] = 0
            file["movedAdded"] = file["movedRemoved"] = 0
            file["duplicatedAdded"] = 0
            file["functions"] = {"added": [], "removed": [], "modified": [], "moved": []}
        model = self.m.build_model(
            validated([entry(1)]), payload_list([pr(1)]), me="alice", attribute_source={},
            analysis_source={1: ok_entry(result)},
        )
        html_text = self.m.render_html(model)
        self.assertIn("no counted line changes", html_text)
        self.assertNotIn("+0", html_text)
        self.assertNotIn("−0", html_text)
        self.assertNotIn("0 moved", html_text)
        self.assertNotIn("0 duplicated", html_text)
        self.assertNotIn("symlinks changed", html_text)
        self.assertNotIn("Functions:", html_text)

    def test_excluded_zero_parts_are_hidden(self):
        files = [
            {"path": "src/a.py", "additions": 7, "deletions": 2},
            {"path": "generated/x.pb.go", "additions": 5, "deletions": 0},
        ]
        model = self.m.build_model(
            validated([entry(1)]), payload_list([pr(1, files=files)]), me="alice", attribute_source={},
        )
        html_text = self.m.render_html(model)
        self.assertIn("excl. +5", html_text)
        self.assertNotIn("excl. +5 −0", html_text)

        zero_files = [
            {"path": "src/a.py", "additions": 7, "deletions": 2},
            {"path": "generated/x.pb.go", "additions": 0, "deletions": 0},
        ]
        model = self.m.build_model(
            validated([entry(1)]), payload_list([pr(1, files=zero_files)]), me="alice", attribute_source={},
        )
        self.assertNotIn("excl.", self.m.render_html(model))

    def test_duplicates_unavailable_only_appears_in_count_tooltip(self):
        result = self.analysis()
        result["duplicatesUnavailable"] = "partial clone: 3 blobs unavailable"
        result["files"][0]["duplicatedAdded"] = 20
        result["duplicates"] = [{
            "range": {"path": "src/a.py", "start": 10, "end": 29},
            "source": {"path": "src/source.py", "start": 100, "end": 119},
        }]
        result["symlinks"] = [{
            "path": "link", "change": "retargeted",
            "oldTarget": "old.txt", "newTarget": "new.txt",
        }]
        model = self.m.build_model(
            validated([entry(1)]), payload_list([pr(1)]), me="alice", attribute_source={},
            analysis_source={1: ok_entry(result)},
        )
        html_text = self.m.render_html(model)
        self.assertEqual(2, html_text.count("partial clone: 3 blobs unavailable"))

    def test_unavailable_analysis_uses_github_counts_and_reason(self):
        item = pr(1, files=[{"path": "src/a.py", "additions": 7, "deletions": 2}])
        model = self.m.build_model(
            validated([entry(1)]), payload_list([item]), me="alice", attribute_source={},
            analysis_source={1: unavailable_entry("run from a checkout of acme/widgets")},
        )
        self.assertEqual((7, 2), (model.nodes[1].lines.additions, model.nodes[1].lines.deletions))
        html_text = self.m.render_html(model)
        self.assertIn(" · moves n/a", html_text)
        self.assertIn("run from a checkout of acme/widgets", html_text)

    def test_mode_only_python_change_does_not_show_empty_functions_row(self):
        result = self.analysis()
        result["files"] = [{
            "path": "src/mode.py", "oldPath": "src/mode.py", "status": "M", "binary": False,
            "python": True, "parseError": None, "additions": 0, "deletions": 0,
            "movedAdded": 0, "movedRemoved": 0, "duplicatedAdded": 0,
            "baseEmpty": False, "headEmpty": False, "pathChange": "modified",
            "functions": {"added": [], "removed": [], "modified": [], "moved": []},
        }]
        model = self.m.build_model(
            validated([entry(1)]), payload_list([pr(1)]), me="alice", attribute_source={},
            analysis_source={1: ok_entry(result)},
        )
        self.assertFalse(model.nodes[1].function_summary.python_changed)
        html_text = self.m.render_html(model)
        self.assertNotIn("Functions:", html_text)
        self.assertIn("no counted line changes", html_text)
        self.assertNotIn("+0", html_text)
        self.assertNotIn("−0", html_text)

    def test_moved_suffix_uses_max_of_added_and_removed_moved_lines(self):
        result = self.analysis()
        result["files"][0]["movedAdded"] = 0
        result["files"][0]["movedRemoved"] = 10
        model = self.m.build_model(
            validated([entry(1)]), payload_list([pr(1)]), me="alice", attribute_source={},
            analysis_source={1: ok_entry(result)},
        )
        html_text = self.m.render_html(model)
        self.assertIn(" · 10 moved", html_text)
        self.assertIn("0 added and 10 removed lines are moved", html_text)

    def test_analysis_source_failure_and_malformed_result_fall_back_to_github_counts(self):
        item = pr(1, files=[{"path": "src/a.py", "additions": 7, "deletions": 2}])

        def raising_source(*_args):
            raise RuntimeError("boom")

        model = self.m.build_model(
            validated([entry(1)]), payload_list([item]), me="alice", attribute_source={},
            analysis_source=raising_source,
        )
        node = model.nodes[1]
        self.assertEqual((7, 2), (node.lines.additions, node.lines.deletions))
        self.assertEqual("analysis failed: boom", node.analysis_error)
        html_text = self.m.render_html(model)
        self.assertIn(" · moves n/a", html_text)
        self.assertIn("analysis failed: boom", html_text)

    def test_invalid_analysis_shapes_fall_back_without_failing_render(self):
        item = pr(1, files=[{"path": "src/a.py", "additions": 7, "deletions": 2}])
        cases = [
            (
                lambda *_args: [1],
                "analysis failed: returned list",
            ),
        ]
        for source, reason in cases:
            with self.subTest(reason):
                model = self.m.build_model(
                    validated([entry(1)]), payload_list([item]), me="alice", attribute_source={},
                    analysis_source=source,
                )
                node = model.nodes[1]
                self.assertEqual(reason, node.analysis_error)
                self.assertEqual((7, 2), (node.lines.additions, node.lines.deletions))
                html_text = self.m.render_html(model)
                self.assertIn(" · moves n/a", html_text)
                self.assertIn(reason, html_text)

    def test_invalid_cache_entries_are_recomputed(self):
        item = pr(1)
        merge = "a" * 40
        cache_name = (
            f"{self.m.pr_code_stats.ANALYZER_VERSION}-py{sys.version_info.major}{sys.version_info.minor}"
            f"-{merge}-{item['headRefOid']}.json"
        )
        cases = []
        cases.append(("garbage", "garbage"))
        cases.append(("files-null", json.dumps({"files": None})))
        mismatch = self.analysis()
        mismatch["version"] = self.m.pr_code_stats.ANALYZER_VERSION - 1
        mismatch["head"] = item["headRefOid"]
        cases.append(("version-mismatch", json.dumps(mismatch)))

        for label, content in cases:
            with self.subTest(label), tempfile.TemporaryDirectory() as temporary:
                cache_dir = Path(temporary)
                (cache_dir / cache_name).write_text(content)
                recomputed = self.analysis()
                recomputed["head"] = item["headRefOid"]
                analyze_calls = []
                with (
                    mock.patch.object(self.m.pr_code_stats, "find_checkout", return_value=(Path("/repo"), "origin")),
                    mock.patch.object(self.m.pr_code_stats, "ensure_commits"),
                    mock.patch.object(self.m.pr_code_stats, "merge_base", return_value=merge),
                    mock.patch.object(
                        self.m.pr_code_stats, "analyze",
                        side_effect=lambda *args, **kwargs: analyze_calls.append((args, kwargs)) or analysis_model(recomputed),
                    ),
                ):
                    loaded = self.m.load_code_analyses(
                        validated([entry(1)]), [payload(item)], Path("."), cache_dir,
                    )
                self.assertEqual(1, len(analyze_calls))
                self.assertEqual("ok", loaded[1].status)
        self.assertEqual(analysis_model(recomputed), loaded[1].result)

    def test_checkout_partial_clone_detection_uses_partialclone_and_promisor_keys(self):
        def completed(stdout):
            return subprocess.CompletedProcess(["git"], 0, stdout=stdout, stderr="")

        cases = [
            ("extensions.partialclone=origin\n", True),
            ("remote.origin.promisor=true\n", True),
            ("remote.origin.partialclonefilter=blob:none\n", False),
            ("core.repositoryformatversion=1\n", False),
        ]
        for stdout, expected in cases:
            with self.subTest(stdout=stdout):
                self.assertEqual(
                    expected,
                    self.m.checkout_is_partial_clone(Path("/repo"), runner=lambda *args, **kwargs: completed(stdout)),
                )

    def test_partial_clone_duplicate_analysis_is_cached_while_clone_is_partial(self):
        result = self.analysis()
        item = pr(1)
        result["head"] = item["headRefOid"]
        result["duplicatesUnavailable"] = "partial clone: 2 blobs unavailable"
        merge = "a" * 40
        cache_name = (
            f"{self.m.pr_code_stats.ANALYZER_VERSION}-py{sys.version_info.major}{sys.version_info.minor}"
            f"-{merge}-{item['headRefOid']}.json"
        )
        calls = []
        with tempfile.TemporaryDirectory() as temporary:
            cache_dir = Path(temporary)
            with (
                mock.patch.object(self.m.pr_code_stats, "find_checkout", return_value=(Path("/repo"), "origin")),
                mock.patch.object(self.m.pr_code_stats, "ensure_commits"),
                mock.patch.object(self.m.pr_code_stats, "merge_base", return_value=merge),
                mock.patch.object(self.m.pr_code_stats, "analyze", side_effect=lambda *args, **kwargs: calls.append(1) or analysis_model(result)),
                mock.patch.object(self.m, "checkout_is_partial_clone", return_value=True),
            ):
                first = self.m.load_code_analyses(validated([entry(1)]), [payload(item)], Path("."), cache_dir)
                second = self.m.load_code_analyses(validated([entry(1)]), [payload(item)], Path("."), cache_dir)
            self.assertEqual("ok", first[1].status)
            self.assertEqual("ok", second[1].status)
            self.assertEqual(1, len(calls))
            self.assertTrue((cache_dir / cache_name).exists())

    def test_partial_clone_cache_is_recomputed_when_checkout_is_complete(self):
        result = self.analysis()
        item = pr(1)
        result["head"] = item["headRefOid"]
        result["duplicatesUnavailable"] = "partial clone: 2 blobs unavailable"
        merge = "a" * 40
        calls = []
        with tempfile.TemporaryDirectory() as temporary:
            cache_dir = Path(temporary)
            patches = (
                mock.patch.object(self.m.pr_code_stats, "find_checkout", return_value=(Path("/repo"), "origin")),
                mock.patch.object(self.m.pr_code_stats, "ensure_commits"),
                mock.patch.object(self.m.pr_code_stats, "merge_base", return_value=merge),
                mock.patch.object(self.m.pr_code_stats, "analyze", side_effect=lambda *args, **kwargs: calls.append(1) or analysis_model(result)),
            )
            with patches[0], patches[1], patches[2], patches[3], mock.patch.object(self.m, "checkout_is_partial_clone", return_value=True):
                self.m.load_code_analyses(validated([entry(1)]), [payload(item)], Path("."), cache_dir)
            with patches[0], patches[1], patches[2], patches[3], mock.patch.object(self.m, "checkout_is_partial_clone", return_value=False):
                self.m.load_code_analyses(validated([entry(1)]), [payload(item)], Path("."), cache_dir)
        self.assertEqual(2, len(calls))

    def test_non_partial_duplicate_analysis_is_not_cached(self):
        result = self.analysis()
        item = pr(1)
        result["head"] = item["headRefOid"]
        result["duplicatesUnavailable"] = "corpus read failed"
        merge = "a" * 40
        cache_name = (
            f"{self.m.pr_code_stats.ANALYZER_VERSION}-py{sys.version_info.major}{sys.version_info.minor}"
            f"-{merge}-{item['headRefOid']}.json"
        )
        with tempfile.TemporaryDirectory() as temporary:
            cache_dir = Path(temporary)
            with (
                mock.patch.object(self.m.pr_code_stats, "find_checkout", return_value=(Path("/repo"), "origin")),
                mock.patch.object(self.m.pr_code_stats, "ensure_commits"),
                mock.patch.object(self.m.pr_code_stats, "merge_base", return_value=merge),
                mock.patch.object(self.m.pr_code_stats, "analyze", return_value=analysis_model(result)),
            ):
                loaded = self.m.load_code_analyses(validated([entry(1)]), [payload(item)], Path("."), cache_dir)
            self.assertEqual("ok", loaded[1].status)
            self.assertFalse((cache_dir / cache_name).exists())

    def test_cache_hit_skips_analyze_and_uses_expected_filename(self):
        result = self.analysis()
        item = pr(1)
        result["head"] = item["headRefOid"]
        merge = "a" * 40
        cache_name = (
            f"{self.m.pr_code_stats.ANALYZER_VERSION}-py{sys.version_info.major}{sys.version_info.minor}"
            f"-{merge}-{item['headRefOid']}.json"
        )
        calls = []
        with tempfile.TemporaryDirectory() as temporary:
            cache_dir = Path(temporary)
            (cache_dir / cache_name).write_text(json.dumps(result))
            with (
                mock.patch.object(self.m.pr_code_stats, "find_checkout", return_value=(Path("/repo"), "origin")),
                mock.patch.object(self.m.pr_code_stats, "ensure_commits", side_effect=lambda *args, **_kwargs: calls.append(args[2])),
                mock.patch.object(self.m.pr_code_stats, "merge_base", return_value=merge),
                mock.patch.object(self.m.pr_code_stats, "analyze", side_effect=AssertionError("analyze called")),
            ):
                loaded = self.m.load_code_analyses(
                    validated([entry(1)]), [payload(item)], Path("."), cache_dir,
                )
        self.assertEqual("ok", loaded[1].status)
        self.assertEqual(analysis_model(result), loaded[1].result)
        self.assertEqual([[item["headRefOid"], item["baseRefOid"]]], calls)

    def test_ensure_commits_batches_one_fetch_and_failure_is_unavailable(self):
        fetch_calls = []

        def runner(command, **kwargs):
            action = next((item for item in command if item in {"cat-file", "fetch"}), None)
            if action == "cat-file":
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="missing")
            if action == "fetch":
                fetch_calls.append(command)
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="boom happened\nmore")
            raise AssertionError(command)

        with mock.patch.object(self.m.pr_code_stats, "find_checkout", return_value=(Path("/repo"), "origin")):
            loaded = self.m.load_code_analyses(
                validated([entry(1)]), [payload(pr(1))], Path("."), Path("/tmp/cache"), runner=runner,
            )
        self.assertEqual(1, len(fetch_calls))
        self.assertIn("--no-write-fetch-head", fetch_calls[0])
        self.assertIn("origin", fetch_calls[0])
        self.assertIn("unavailable", loaded[1].status)
        self.assertIn("fetch failed: boom happened", loaded[1].reason)

    def test_checkout_dir_is_used_for_gitattributes(self):
        with mock.patch.object(self.m, "load_git_attributes", return_value={}) as load_attributes:
            self.m.build_model(
                validated([entry(1)]), payload_list([pr(1)]), me="alice",
                checkout_dir=Path("/tmp/example-checkout"),
            )
        self.assertEqual(Path("/tmp/example-checkout"), load_attributes.call_args.kwargs["cwd"])

    def test_no_code_analysis_cli_omits_moves_na(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state_path = root / "state.json"
            snapshot_path = root / "snapshot.json"
            output = root / "index.html"
            state_path.write_text(json.dumps(state([entry(1)])))
            snapshot_path.write_text(json.dumps({"pullRequests": [pr(1)]}))
            with mock.patch("sys.stderr"):
                code = self.m.main([
                    "--me", "alice", "--state", str(state_path), "--snapshot", str(snapshot_path),
                    "--output", str(output), "--no-code-analysis",
                ])
            self.assertEqual(0, code)
            self.assertNotIn("moves n/a", output.read_text())

    def test_symlinks_in_excluded_categories_are_not_counted(self):
        result = self.analysis()
        result["files"] = [
            {
                "path": "src/a.py", "oldPath": "src/a.py", "status": "M", "binary": False,
                "python": True, "parseError": None, "additions": 1, "deletions": 1,
                "movedAdded": 0, "movedRemoved": 0, "duplicatedAdded": 0,
            "baseEmpty": False, "headEmpty": False, "pathChange": "modified", "functions": None,
            },
            {
                "path": "node_modules/pkg/link", "oldPath": "node_modules/pkg/link", "status": "A", "binary": False,
                "python": False, "parseError": None, "additions": 0, "deletions": 0,
                "movedAdded": 0, "movedRemoved": 0, "duplicatedAdded": 0,
            "baseEmpty": False, "headEmpty": False, "pathChange": "modified", "functions": None,
            },
        ]
        result["symlinks"] = [{
            "path": "node_modules/pkg/link", "change": "added", "oldTarget": None, "newTarget": "../x",
        }]
        gh_files = [
            {"path": "src/a.py", "additions": 1, "deletions": 1},
            {"path": "node_modules/pkg/link", "additions": 1, "deletions": 0},
        ]
        model = self.m.build_model(
            validated([entry(1)]), payload_list([pr(1, files=gh_files)]), me="alice", attribute_source={},
            analysis_source={1: ok_entry(result)},
        )
        self.assertEqual([], model.nodes[1].lines.symlinks)
        self.assertNotIn("symlinks changed", self.m.render_html(model))

    def test_line_tooltip_survives_when_all_lines_are_moved(self):
        result = self.analysis()
        result["duplicatesUnavailable"] = "partial clone: 3 blobs unavailable"
        result["files"][0]["movedAdded"] = result["files"][0]["additions"]
        result["files"][0]["movedRemoved"] = result["files"][0]["deletions"]
        item = pr(1, files=[{"path": "src/a.py", "additions": 82, "deletions": 40}])
        model = self.m.build_model(
            validated([entry(1)]), payload_list([item]), me="alice", attribute_source={},
            analysis_source={1: ok_entry(result)},
        )
        html_text = self.m.render_html(model)
        self.assertIn("partial clone: 3 blobs unavailable", html_text)
        self.assertIn("differs from GitHub", html_text)


class StateValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_renderer()

    def test_unknown_duplicate_unlisted_self_and_bad_hex(self):
        with self.assertRaisesRegex(self.m.DashboardError, "unknown key"):
            self.m.validate_state({"repository": "acme/widgets", "pullRequests": [], "extra": 1})
        with self.assertRaisesRegex(self.m.DashboardError, "duplicate"):
            self.m.validate_state(state([entry(1), entry(1)]))
        with self.assertRaisesRegex(self.m.DashboardError, "unlisted"):
            self.m.validate_state(state([entry(1, dependsOn=[2])]))
        with self.assertRaisesRegex(self.m.DashboardError, "itself"):
            self.m.validate_state(state([entry(1, dependsOn=[1])]))
        with self.assertRaisesRegex(self.m.DashboardError, "hexadecimal"):
            self.m.validate_state(state([entry(1, readyAtHead="zzzzzzz")]))

    def test_amendment_state_restrictions(self):
        amendment = pr(2, body="Amends: https://github.com/acme/widgets/pull/1")
        with self.assertRaisesRegex(self.m.DashboardError, "amendment"):
            self.m.build_model(
                validated([entry(1), entry(2, readyAtHead="abcdef1")]),
                payload_list([pr(1), amendment]), me="alice", attribute_source={},
            )
        with self.assertRaisesRegex(self.m.DashboardError, "names amendment"):
            self.m.build_model(
                validated([entry(1, dependsOn=[2]), entry(2)]),
                payload_list([pr(1), amendment]), me="alice", attribute_source={},
            )

    def test_test_focused_is_strict_and_snake_case_keys_are_rejected(self):
        for extra in ({"testFocused": "yes"}, {"testFocused": 0}, {"ready_at_head": "abcdef1"}, {"depends_on": []}):
            with self.subTest(extra=extra), self.assertRaises(self.m.DashboardError):
                self.m.validate_state({"repository": "a/b", "pullRequests": [{"number": 1, **extra}]})
        with self.assertRaises(self.m.DashboardError):
            self.m.validate_state({"repository": "a/b", "pull_requests": [{"number": 1}]})


class LiveLoaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_renderer()

    def response(self, item):
        return json.dumps({"data": {"repository": {"pullRequest": item}}})

    def empty_base_page(self):
        return [{"data": {"repository": {"pullRequests": conn([], total=0)}}}]

    def fake_gh(self, prs, bases=None, paginated=None, calls=None):
        bases = bases or {}
        paginated = paginated or {}

        def run(command, **_kwargs):
            if calls is not None:
                calls.append(list(command))
            query = next((value[6:] for value in command if value.startswith("query=")), "")
            if "--paginate" in command and "pullRequests(states: OPEN" in query:
                base = next(value[5:] for value in command if value.startswith("base="))
                return json.dumps(bases.get(base, self.empty_base_page()))
            if "--paginate" in command:
                number = int(next(value[7:] for value in command if value.startswith("number=")))
                connection = next((name for name in ("files", "reviewThreads", "comments", "reviews") if f"{name}(first: 100, after:" in query), None)
                return json.dumps(paginated[(number, connection)])
            number = int(next(value[7:] for value in command if value.startswith("number=")))
            return self.response(prs[number])

        return run

    def test_first_page_only_and_exact_query_argv(self):
        calls = []
        item = pr(1)
        fake = self.fake_gh({1: item}, calls=calls)
        with mock.patch.object(self.m, "run_gh", side_effect=fake):
            result = self.m.load_live(validated([entry(1)]))
        self.assertEqual([1], [item.number for item in result])
        expected = [
            "gh", "api", "graphql", "-f", "owner=acme", "-f", "name=widgets",
            "-F", "number=1", "-f", f"query={self.m.PR_QUERY}",
        ]
        self.assertEqual(expected, calls[0])
        base_call = next(call for call in calls if "--paginate" in call and any(value.startswith("base=") for value in call))
        self.assertIn("--paginate", base_call)
        self.assertIn("--slurp", base_call)
        self.assertIn("base=main-feature", base_call)

    def test_threads_paginate_and_concatenate(self):
        item = pr(1)
        first_thread = thread(["a"])
        second_thread = thread(["b"])
        item["reviewThreads"] = conn([first_thread], total=2, has_next=True)
        pages = [
            {"data": {"repository": {"pullRequest": {"reviewThreads": conn([first_thread], total=2, has_next=True)}}}},
            {"data": {"repository": {"pullRequest": {"reviewThreads": conn([second_thread], total=2, has_next=False)}}}},
        ]
        fake = self.fake_gh({1: item}, paginated={(1, "reviewThreads"): pages})
        with mock.patch.object(self.m, "run_gh", side_effect=fake):
            result = self.m.load_live(validated([entry(1)]))
        self.assertEqual(["a", "b"], [item.comments.nodes[0].author.login for item in result[0].review_threads.nodes])

    def test_head_repository_validation_and_null_acceptance(self):
        nullable = pr(1, head_repository=None)
        self.assertEqual(1, self.m.normalize_snapshot_pr(nullable).number)
        missing = pr(1)
        del missing["headRepository"]
        with self.assertRaisesRegex(self.m.DashboardError, r"PR #1 headRepository"):
            self.m.normalize_snapshot_pr(missing)
        with mock.patch.object(self.m, "run_gh", side_effect=self.fake_gh({1: missing})):
            with self.assertRaisesRegex(self.m.DashboardError, r"PR #1 headRepository"):
                self.m.load_live(validated([entry(1)]))
        malformed = pr(1, head_repository=None)
        malformed["headRepository"] = {"nameWithOwner": 7}
        with self.assertRaisesRegex(self.m.DashboardError, r"PR #1 headRepository"):
            self.m.normalize_snapshot_pr(malformed)
        bad_oid = pr(1, base_oid="abc123")
        with self.assertRaisesRegex(self.m.DashboardError, r"PR #1 baseRefOid"):
            self.m.normalize_snapshot_pr(bad_oid)
        with mock.patch.object(self.m, "run_gh", side_effect=self.fake_gh({1: bad_oid})):
            with self.assertRaisesRegex(self.m.DashboardError, r"PR #1 baseRefOid"):
                self.m.load_live(validated([entry(1)]))

    def test_fork_head_collision_and_no_discovery_base_query(self):
        calls = []
        fork = pr(1, head="shared", head_repository="fork/widgets")
        with mock.patch.object(self.m, "run_gh", side_effect=self.fake_gh({1: fork}, calls=calls)):
            self.m.load_live(validated([entry(1)]))
        self.assertFalse(any("base=shared" in call for call in calls))

        local = pr(2, head="shared")
        dependent = pr(3, head="child", base="shared")
        model = self.m.build_model(
            validated([entry(1), entry(2), entry(3)]),
            payload_list([fork, local, dependent]), me="alice", attribute_source={},
        )
        self.assertEqual(2, model.branch_owners["shared"])
        self.assertEqual([(2, 3)], model.stacked_edges)
        html_text = self.m.render_html(model)
        self.assertIn("on #2", html_text)
        self.assertNotIn("on #1", html_text)

        closed_local = pr(2, head="shared", state="CLOSED")
        model = self.m.build_model(
            validated([entry(1), entry(2), entry(3)]),
            payload_list([fork, closed_local, dependent]), me="alice", attribute_source={},
        )
        self.assertNotIn("shared", model.branch_owners)
        self.assertEqual([], model.stacked_edges)
        html_text = self.m.render_html(model)
        self.assertNotIn("on #1", html_text)
        self.assertNotIn("on #2", html_text)

    def test_paginated_connection_argv_and_page_validation(self):
        first_thread = thread(["a"])
        second_thread = thread(["b"])
        item = pr(1)
        item["reviewThreads"] = conn([first_thread], total=2, has_next=True)
        valid_pages = [
            {"data": {"repository": {"pullRequest": {"reviewThreads": conn([first_thread], total=2, has_next=True)}}}},
            {"data": {"repository": {"pullRequest": {"reviewThreads": conn([second_thread], total=2, has_next=False)}}}},
        ]
        calls = []
        fake = self.fake_gh({1: item}, paginated={(1, "reviewThreads"): valid_pages}, calls=calls)
        with mock.patch.object(self.m, "run_gh", side_effect=fake):
            self.m.load_live(validated([entry(1)]))
        paginated_call = next(
            call for call in calls
            if "--paginate" in call and not any(value.startswith("base=") for value in call)
        )
        self.assertIn("--slurp", paginated_call)
        number_option = paginated_call.index("-F") + 1
        self.assertEqual("number=1", paginated_call[number_option])
        self.assertTrue(any("after: $endCursor" in value for value in paginated_call))

        bad_last = [valid_pages[0], {"data": {"repository": {"pullRequest": {"reviewThreads": conn([second_thread], total=2, has_next=True)}}}}]
        fake = self.fake_gh({1: item}, paginated={(1, "reviewThreads"): bad_last})
        with mock.patch.object(self.m, "run_gh", side_effect=fake):
            with self.assertRaisesRegex(self.m.DashboardError, "inconsistent pagination"):
                self.m.load_live(validated([entry(1)]))

        short_pages = [
            {"data": {"repository": {"pullRequest": {"reviewThreads": conn([first_thread], total=3, has_next=True)}}}},
            {"data": {"repository": {"pullRequest": {"reviewThreads": conn([second_thread], total=3, has_next=False)}}}},
        ]
        item["reviewThreads"] = conn([first_thread], total=3, has_next=True)
        fake = self.fake_gh({1: item}, paginated={(1, "reviewThreads"): short_pages})
        with mock.patch.object(self.m, "run_gh", side_effect=fake):
            with self.assertRaisesRegex(self.m.DashboardError, r"node count 2 != totalCount 3"):
                self.m.load_live(validated([entry(1)]))

        error_pages = [{"errors": [{"message": "boom"}]}]
        fake = self.fake_gh({1: item}, paginated={(1, "reviewThreads"): error_pages})
        with mock.patch.object(self.m, "run_gh", side_effect=fake):
            with self.assertRaisesRegex(self.m.DashboardError, "contained errors"):
                self.m.load_live(validated([entry(1)]))

        def graphql_error(command, **_kwargs):
            if "--paginate" in command:
                return json.dumps(self.empty_base_page())
            return json.dumps({"errors": [{"message": "boom"}]})

        with mock.patch.object(self.m, "run_gh", side_effect=graphql_error):
            with self.assertRaisesRegex(self.m.DashboardError, "GitHub GraphQL error"):
                self.m.load_live(validated([entry(1)]))

    def test_count_mismatch_and_null_pr_errors(self):
        item = pr(1)
        item["files"] = conn([], total=1)
        with mock.patch.object(self.m, "run_gh", side_effect=self.fake_gh({1: item})):
            with self.assertRaisesRegex(self.m.DashboardError, r"PR #1 files"):
                self.m.load_live(validated([entry(1)]))

        def null_pr(command, **_kwargs):
            if "--paginate" in command:
                return json.dumps(self.empty_base_page())
            return json.dumps({"data": {"repository": {"pullRequest": None}}})

        with mock.patch.object(self.m, "run_gh", side_effect=null_pr):
            with self.assertRaisesRegex(self.m.DashboardError, "PR #1 not found in acme/widgets"):
                self.m.load_live(validated([entry(1)]))

    def test_base_query_shape_errors_use_connection_messages(self):
        def base_page(connection):
            return [{"data": {"repository": {"pullRequests": connection}}}]

        cases = []
        malformed = conn([])
        malformed["totalCount"] = "0"
        cases.append((malformed, "totalCount must be an integer"))
        malformed = conn([])
        malformed["nodes"] = "x"
        cases.append((malformed, "nodes must be a list"))
        malformed = conn([])
        malformed["pageInfo"] = []
        cases.append((malformed, "pageInfo must be an object"))
        cases.append((None, "missing connection"))
        for connection, expected in cases:
            with self.subTest(expected=expected):
                with mock.patch.object(self.m, "run_gh", return_value=json.dumps(base_page(connection))):
                    with self.assertRaisesRegex(self.m.DashboardError, rf"base query for main: {expected}"):
                        self.m.fetch_base_numbers("acme", "widgets", "main")

    def test_concurrent_reads_match_sequential_despite_completion_order(self):
        prs = {
            1: pr(1, head="branch-one", base="main"),
            2: pr(2, head="branch-two", base="main"),
        }
        entries = [entry(1), entry(2)]
        validated_state = validated(entries)

        def exercise(delayed, concurrent):
            calls = []
            base_fake = self.fake_gh(prs, calls=calls)

            def run(command, **kwargs):
                if delayed and "--paginate" not in command:
                    number = int(next(value[7:] for value in command if value.startswith("number=")))
                    if number == 1:
                        time.sleep(0.05)
                return base_fake(command, **kwargs)

            with mock.patch.object(self.m, "run_gh", side_effect=run):
                if concurrent:
                    return self.m.load_live(validated_state), calls
                return self.m.collect_prs(
                    validated_state,
                    lambda number: self.m.fetch_pr("acme", "widgets", number),
                    lambda branch: self.m.fetch_base_numbers("acme", "widgets", branch),
                    concurrent_reads=False,
                ), calls

        sequential, sequential_calls = exercise(delayed=False, concurrent=False)
        concurrent_result, concurrent_calls = exercise(delayed=True, concurrent=True)
        self.assertEqual(sequential, concurrent_result)
        self.assertEqual([1, 2], [item.number for item in concurrent_result])
        self.assertEqual(
            sorted(map(tuple, sequential_calls)),
            sorted(map(tuple, concurrent_calls)),
        )

    def test_concurrent_first_error_uses_pr_order_not_completion_order(self):
        def run(command, **_kwargs):
            number = int(next(value[7:] for value in command if value.startswith("number=")))
            if number == 1:
                time.sleep(0.05)
            raise self.m.DashboardError(f"error {number}")

        with mock.patch.object(self.m, "run_gh", side_effect=run):
            with self.assertRaisesRegex(self.m.DashboardError, "error 1"):
                self.m.load_live(validated([entry(1), entry(2)]))

    def test_bfs_discovers_nested_amendments_and_warns_about_untracked_pr(self):
        amend1 = "Amends: https://github.com/acme/widgets/pull/1"
        amend2 = "Amends: https://github.com/acme/widgets/pull/2"
        prs = {
            1: pr(1, head="root"),
            2: pr(2, head="fix", base="root", body=amend1),
            3: pr(3, head="fixfix", base="fix", body=amend2),
            4: pr(4, head="untracked", base="root"),
        }
        bases = {"root": self.pages_numbers([2, 4]), "fix": self.pages_numbers([3])}
        with mock.patch.object(self.m, "run_gh", side_effect=self.fake_gh(prs, bases)):
            fetched = self.m.load_live(validated([entry(1)]))
        self.assertEqual({1, 2, 3, 4}, {item.number for item in fetched})
        model = self.m.build_model(validated([entry(1)]), fetched, me="alice", attribute_source={})
        self.assertIn("#4 is based on #1's branch but is neither listed nor an amendment.", model.warnings)

    @staticmethod
    def pages_numbers(numbers):
        return [{
            "data": {
                "repository": {
                    "pullRequests": conn([{"number": number} for number in numbers], total=len(numbers))
                }
            }
        }]


class GitAttributeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_renderer()

    def fake_git(self, remote):
        calls = []

        def run(command, **kwargs):
            calls.append((list(command), dict(kwargs)))
            action = next((item for item in command if item in {"rev-parse", "remote", "check-attr"}), None)
            if action == "rev-parse":
                return subprocess.CompletedProcess(command, 0, stdout="/repo\n", stderr="")
            if action == "remote":
                return subprocess.CompletedProcess(command, 0, stdout=remote, stderr="")
            if action == "check-attr":
                output = (
                    "src/a.py\0linguist-generated\0set\0"
                    "src/a.py\0linguist-vendored\0unspecified\0"
                    "gen/x.go\0linguist-generated\0unspecified\0"
                    "gen/x.go\0linguist-vendored\0true\0"
                )
                return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")
            raise AssertionError(command)

        return run, calls

    def test_matching_remote_calls_check_attr_with_nul_stdin_and_parses(self):
        runner, calls = self.fake_git("origin git@github.com:acme/widgets.git (fetch)\n")
        result = self.m.load_git_attributes(["src/a.py", "gen/x.go"], "acme/widgets", cwd=Path("/tmp"), runner=runner)
        self.assertEqual("set", result["src/a.py"]["linguist-generated"])
        self.assertEqual("true", result["gen/x.go"]["linguist-vendored"])
        check_call, check_kwargs = next(item for item in calls if item[0][1] == "check-attr")
        self.assertEqual(["git", "check-attr", "-z", "--stdin", "linguist-generated", "linguist-vendored"], check_call)
        self.assertEqual("src/a.py\0gen/x.go\0", check_kwargs["input"])

    def test_nonmatching_remote_and_git_failure_return_empty(self):
        runner, calls = self.fake_git("origin git@github.com:other/widgets.git (fetch)\n")
        self.assertEqual({}, self.m.load_git_attributes(["src/a.py"], "acme/widgets", cwd=Path("/tmp"), runner=runner))
        self.assertFalse(any("check-attr" in command for command, _ in calls))

        def failing(command, **_kwargs):
            raise subprocess.CalledProcessError(1, command)

        self.assertEqual({}, self.m.load_git_attributes(["src/a.py"], "acme/widgets", cwd=Path("/tmp"), runner=failing))


class FileAndLineSplitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_renderer()

    def analysis_file(self, path, *, additions=0, deletions=0, moved_added=0, moved_removed=0,
                      duplicated=0, base_empty=False, head_empty=False, path_change="modified"):
        return {
            "path": path, "oldPath": path, "status": "M", "binary": False,
            "python": False, "parseError": None, "additions": additions, "deletions": deletions,
            "movedAdded": moved_added, "movedRemoved": moved_removed, "duplicatedAdded": duplicated,
            "baseEmpty": base_empty, "headEmpty": head_empty, "pathChange": path_change,
            "functions": None,
        }

    def analysis_result(self, files):
        return {
            "version": self.m.pr_code_stats.ANALYZER_VERSION,
            "mergeBase": "abc", "head": "def", "moves": [], "renames": [],
            "symlinks": [], "duplicates": [], "duplicatesUnavailable": None,
            "files": files,
        }

    def model_for_analysis(self, files):
        result = self.analysis_result(files)
        return self.m.build_model(
            validated([entry(1)]), payload_list([pr(1)]), me="alice", attribute_source={},
            analysis_source={1: ok_entry(result)},
        )

    def test_gitlink_bump_stays_in_compact_existing_file_lines(self):
        files = [
            self.analysis_file("a.py", additions=1, deletions=1),
            self.analysis_file("deps/lib", additions=1, deletions=1),
        ]
        model = self.model_for_analysis(files)
        lines = model.nodes[1].lines
        self.assertEqual((2, 2), (lines.existing.additions, lines.existing.deletions))
        self.assertEqual((0, 0), (lines.new_file.additions, lines.deleted_file.deletions))
        html_text = self.m.render_html(model)
        start = html_text.index('<div class="lines">')
        end = html_text.index('<div class="humans"', start)
        row = html_text[start:end]
        visible = re.sub(r"<[^>]+>", "", row)
        self.assertIn("+2 · −2", visible)
        self.assertNotIn("new files", visible)
        self.assertNotIn("deleted files", visible)

    def test_existing_only_lines_row_keeps_compact_shape(self):
        files = [{"path": "src/a.py", "additions": 7, "deletions": 2, "changeType": "MODIFIED"}]
        model = self.m.build_model(
            validated([entry(1)]), payload_list([pr(1, files=files)]), me="alice", attribute_source={},
        )
        html_text = self.m.render_html(model)
        row = html_text[html_text.index('<div class="lines">'):html_text.index('</div>', html_text.index('<div class="lines">'))]
        visible = re.sub(r"<[^>]+>", "", row)
        self.assertIn("+7 · −2", visible)
        self.assertNotIn("existing files", visible)
        self.assertNotIn("new files", visible)
        self.assertNotIn("deleted files", visible)

    def test_mixed_lines_row_groups_file_kinds_and_parenthesizes_duplicates(self):
        files = [
            self.analysis_file("src/existing.py", additions=40, deletions=30, duplicated=6),
            self.analysis_file("src/new.py", additions=52, deletions=4, duplicated=4, base_empty=True, path_change="added"),
            self.analysis_file("src/deleted.py", additions=2, deletions=20, head_empty=True, path_change="removed"),
        ]
        model = self.model_for_analysis(files)
        lines = model.nodes[1].lines
        self.assertEqual((34, 30, 6), (lines.existing.additions, lines.existing.deletions, lines.existing.duplicated))
        self.assertEqual((48, 4, 4), (lines.new_file.additions, lines.new_file.deletions, lines.new_file.duplicated))
        self.assertEqual((2, 20), (lines.deleted_file.additions, lines.deleted_file.deletions))
        self.assertEqual((84, 54), (lines.additions, lines.deletions))
        html_text = self.m.render_html(model)
        self.assertIn("existing files +34 −30 (6 duplicated)", html_text)
        self.assertIn("new files +48 −4 (4 duplicated)", html_text)
        self.assertIn("deleted files +2 −20", html_text)
        self.assertIn("existing files +34 −30 (6 duplicated)\nnew files +48 −4 (4 duplicated)\ndeleted files +2 −20", html_text)

    def test_new_file_consisting_entirely_of_duplicates_has_no_parentheses(self):
        files = [
            self.analysis_file("src/new.py", additions=40, duplicated=40, base_empty=True, path_change="added"),
        ]
        result = self.analysis_result(files)
        result["duplicates"] = [{
            "range": {"path": "src/new.py", "start": 1, "end": 40},
            "source": {"path": "src/source.py", "start": 10, "end": 49},
        }]
        model = self.m.build_model(
            validated([entry(1)]), payload_list([pr(1)]), me="alice", attribute_source={},
            analysis_source={1: ok_entry(result)},
        )
        html_text = self.m.render_html(model)
        self.assertIn("new files 40 duplicated", html_text)
        self.assertIn("src/source.py:10–49", html_text)
        self.assertNotIn("new files (40 duplicated)", html_text)
        self.assertNotIn("existing files", html_text)

    def test_files_row_and_zero_hiding(self):
        files = [
            {"path": "src/new.py", "additions": 5, "deletions": 0, "changeType": "ADDED"},
            {"path": "src/deleted.py", "additions": 0, "deletions": 3, "changeType": "DELETED"},
        ]
        model = self.m.build_model(
            validated([entry(1)]), payload_list([pr(1, files=files)]), me="alice", attribute_source={},
        )
        self.assertIn("Files: +1 −1", self.m.render_html(model))

        modified = [{"path": "src/a.py", "additions": 5, "deletions": 3, "changeType": "MODIFIED"}]
        model = self.m.build_model(
            validated([entry(1)]), payload_list([pr(1, files=modified)]), me="alice", attribute_source={},
        )
        self.assertNotIn("Files:", self.m.render_html(model))

    def test_file_counts_follow_counted_categories(self):
        files = [
            {"path": "generated/new.py", "additions": 5, "deletions": 0, "changeType": "ADDED"},
            {"path": "src/deleted.py", "additions": 0, "deletions": 3, "changeType": "DELETED"},
        ]
        model = self.m.build_model(
            validated([entry(1)]), payload_list([pr(1, files=files)]), me="alice", attribute_source={},
        )
        lines = model.nodes[1].lines
        self.assertEqual((0, 1), (lines.files_added, lines.files_removed))
        self.assertNotIn("Files: +1", self.m.render_html(model))

    def test_whitespace_only_conversions_split_lines_but_not_file_counts(self):
        files = [
            self.analysis_file("src/empty.py", additions=7, deletions=2, base_empty=True),
            self.analysis_file("src/emptied.py", additions=3, deletions=4, head_empty=True),
        ]
        model = self.model_for_analysis(files)
        lines = model.nodes[1].lines
        self.assertEqual((7, 2), (lines.new_file.additions, lines.new_file.deletions))
        self.assertEqual((3, 4), (lines.deleted_file.additions, lines.deleted_file.deletions))
        self.assertEqual((10, 6), (lines.additions, lines.deletions))
        self.assertEqual((0, 0), (lines.files_added, lines.files_removed))
        html_text = self.m.render_html(model)
        self.assertIn("new files +7 −2", html_text)
        self.assertIn("deleted files +3 −4", html_text)
        self.assertNotIn("Files:", html_text)

    def test_moved_lines_combine_with_split_file_groups(self):
        files = [
            self.analysis_file("src/new_mod.py", additions=11, moved_added=8, base_empty=True, path_change="added"),
            self.analysis_file("src/new_dup.py", additions=11, moved_added=8, base_empty=True, path_change="added"),
            self.analysis_file("src/old_mod.py", deletions=21, moved_removed=18, head_empty=True, path_change="removed"),
        ]
        model = self.model_for_analysis(files)
        lines = model.nodes[1].lines
        self.assertEqual((6, 0), (lines.new_file.additions, lines.new_file.deletions))
        self.assertEqual((0, 3), (lines.deleted_file.additions, lines.deleted_file.deletions))
        self.assertEqual((16, 18, 0), (lines.moved, lines.moved_removed, lines.duplicated))
        self.assertEqual((2, 1), (lines.files_added, lines.files_removed))
        html_text = self.m.render_html(model)
        self.assertIn("new files +6", html_text)
        self.assertIn(" · deleted files −3", html_text)
        self.assertIn(" · 18 moved", html_text)

    def test_whitespace_only_added_and_removed_paths_use_new_deleted_groups(self):
        files = [
            self.analysis_file("pkg/__init__.py", additions=1, base_empty=True, head_empty=True, path_change="added"),
            self.analysis_file("pkg/mod.py", additions=5, base_empty=True, path_change="added"),
            self.analysis_file("old/__init__.py", deletions=2, base_empty=True, head_empty=True, path_change="removed"),
            self.analysis_file("old/mod.py", deletions=5, head_empty=True, path_change="removed"),
        ]
        model = self.model_for_analysis(files)
        lines = model.nodes[1].lines
        self.assertEqual((6, 0), (lines.new_file.additions, lines.new_file.deletions))
        self.assertEqual((0, 7), (lines.deleted_file.additions, lines.deleted_file.deletions))
        self.assertEqual((0, 0), (lines.existing.additions, lines.existing.deletions))
        html_text = self.m.render_html(model)
        start = html_text.index('<div class="lines">')
        end = html_text.index('<div class="humans"', start)
        visible = re.sub(r"<[^>]+>", "", html_text[start:end])
        self.assertIn("new files +6", visible)
        self.assertIn("deleted files −7", visible)
        self.assertNotIn("existing files", visible)

    def test_analysis_symlink_paths_count_as_files_added_and_removed(self):
        files = [
            self.analysis_file("link-added", base_empty=True, head_empty=True, path_change="added"),
            self.analysis_file("link-removed", base_empty=True, head_empty=True, path_change="removed"),
        ]
        model = self.model_for_analysis(files)
        lines = model.nodes[1].lines
        self.assertEqual((1, 1), (lines.files_added, lines.files_removed))
        self.assertIn("Files: +1 −1", self.m.render_html(model))

    def test_change_type_fallback_and_unknown_mapping(self):
        self.assertIn("path additions deletions changeType", self.m.PR_QUERY)
        nodes = [
            {"path": "added.py", "additions": 2, "deletions": 0, "changeType": "added"},
            {"path": "copied.py", "additions": 3, "deletions": 0, "changeType": "COPIED"},
            {"path": "deleted.py", "additions": 0, "deletions": 4, "changeType": "removed"},
            {"path": "renamed.py", "additions": 5, "deletions": 6, "changeType": "RENAMED"},
            {"path": "unchanged.py", "additions": 1, "deletions": 1, "changeType": "unchanged"},
        ]
        model = self.m.build_model(
            validated([entry(1)]), payload_list([pr(1, files=nodes)]), me="alice", attribute_source={},
        )
        lines = model.nodes[1].lines
        self.assertEqual((5, 2), (lines.new_file.additions, lines.files_added))
        self.assertEqual((4, 1), (lines.deleted_file.deletions, lines.files_removed))
        self.assertEqual((6, 7), (lines.existing.additions, lines.existing.deletions))
        self.assertEqual(["ADDED", "COPIED", "DELETED", "RENAMED", "MODIFIED"], [item.change_type for item in model.nodes[1].pr.files.nodes])
        validated_file = self.m.ChangedFile.model_validate({"path": "x", "changeType": "FUTURE"})
        self.assertEqual("MODIFIED", validated_file.change_type)
        with self.assertRaises(self.m.ValidationError):
            self.m.ChangedFile.model_validate({"path": "x"})

    def test_bot_typename_is_excluded_without_bot_suffix(self):
        bot = self.m.Author.model_validate(author("devin-ai-integration", "Bot"))
        user = self.m.Author.model_validate(author("devin-ai-integration", "User"))
        self.assertFalse(self.m.is_human_author(bot, "alice", set()))
        self.assertTrue(self.m.is_human_author(user, "alice", set()))

    def test_login_resolution_order_and_failure(self):
        with mock.patch.object(self.m, "run_read_only", side_effect=AssertionError("gh called")):
            self.assertEqual("explicit", self.m.resolve_login("explicit"))
            self.assertEqual("snapshot-user", self.m.resolve_login(None, "snapshot-user"))
        with mock.patch.object(self.m, "run_read_only", return_value="gh-user\n") as run:
            self.assertEqual("gh-user", self.m.resolve_login(None))
            run.assert_called_once_with(["gh", "api", "user", "--jq", ".login"])
        error = subprocess.CalledProcessError(1, ["gh"], stderr="not logged in")
        with mock.patch.object(self.m, "run_read_only", side_effect=error):
            with self.assertRaisesRegex(
                self.m.DashboardError,
                r"could not determine your GitHub login from gh \(not logged in\); pass --me LOGIN",
            ):
                self.m.resolve_login(None)

    def test_snapshot_viewer_shapes_and_invalid_types(self):
        self.assertEqual("alice", self.m.snapshot_viewer({"viewer": "alice", "pullRequests": []}))
        self.assertEqual("obj-user", self.m.snapshot_viewer({"viewer": {"login": "obj-user"}, "pullRequests": []}))
        self.assertIsNone(self.m.snapshot_viewer({"pullRequests": []}))
        for viewer in (None, 3, [], {}, {"login": 3}, ""):
            with self.subTest(viewer=viewer), self.assertRaises(self.m.DashboardError):
                self.m.snapshot_viewer({"viewer": viewer, "pullRequests": []})

    def test_legend_describes_line_and_file_splits(self):
        model = self.m.build_model(
            validated([entry(1)]), payload_list([pr(1)]), me="alice", attribute_source={},
        )
        html_text = self.m.render_html(model)
        self.assertIn("Lines in new and deleted files are counted apart from the rest, including files that were or become empty, whitespace-only or symlinks.", html_text)
        self.assertIn("Files +N −M counts paths added and removed, symlinks included; renames and type changes don't count.", html_text)


class EndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_renderer()

    def test_committed_demo_fixtures_render_with_expected_lanes_and_edges(self):
        fixtures = Path(__file__).parent / "fixtures"
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "index.html"
            with mock.patch("sys.stderr"):
                code = self.m.main([
                    "--me", "alice",
                    "--state", str(fixtures / "demo_state.json"),
                    "--snapshot", str(fixtures / "demo_snapshot.json"),
                    "--output", str(output),
                ])
            self.assertEqual(0, code)
            text = output.read_text()
        for heading, count in [
            ("Ready for your review", 1),
            ("In progress", 4),
            ("Amendments ready", 2),
            ("Amendments in progress", 2),
        ]:
            with self.subTest(heading=heading):
                self.assertIn(f'{heading} <span class="lane-count">({count})</span>', text)
        self.assertEqual(3, text.count('class="edge depends"'))
        self.assertEqual(1, text.count('class="edge stacked"'))
        self.assertEqual(4, text.count('class="edge amends"'))
        self.assertIn("Matching tolerates annotation spelling changes and annotations on local variables, but not changes to parameter, return or field types.", text)
        self.assertIn("symlink target changes are reported separately, not counted as lines", text)
        self.assertIn("Function counts cover Python files, including methods and nested functions.", text)

    def test_listed_amendment_may_carry_only_note_and_note_renders(self):
        note = "Coordinator note <careful>"
        amendment = pr(2, head="fix", base="main-feature", body="Amends: https://github.com/acme/widgets/pull/1")
        model = self.m.build_model(
            validated([entry(1), entry(2, note=note)]),
            payload_list([pr(1), amendment]), me="alice", attribute_source={},
        )
        text = self.m.render_html(model)
        self.assertIn("Coordinator note &lt;careful&gt;", text)

    def write_login_fixture(self, root, viewer=...):
        state_path = root / "state.json"
        snapshot_path = root / "snapshot.json"
        output = root / "index.html"
        state_path.write_text(json.dumps({"repository": "acme/widgets", "pullRequests": [entry(1)]}))
        snapshot = {"pullRequests": [pr(1)]}
        if viewer is not ...:
            snapshot["viewer"] = viewer
        snapshot_path.write_text(json.dumps(snapshot))
        return state_path, snapshot_path, output

    def run_login_main(self, state_path, snapshot_path, output):
        return self.m.main([
            "--state", str(state_path), "--snapshot", str(snapshot_path),
            "--output", str(output), "--no-code-analysis",
        ])

    def test_main_uses_snapshot_viewer_without_gh(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for viewer, login in (("snapshot-user", "snapshot-user"), ({"login": "obj-user"}, "obj-user")):
                with self.subTest(viewer=viewer):
                    state_path, snapshot_path, output = self.write_login_fixture(root, viewer)
                    with mock.patch.object(self.m, "run_read_only", side_effect=AssertionError("gh called")):
                        code = self.run_login_main(state_path, snapshot_path, output)
                    self.assertEqual(0, code)
                    self.assertIn(f"Human threads and comments exclude bots and {login}.", output.read_text())
                    output.unlink()

    def test_main_falls_back_to_gh_login(self):
        with tempfile.TemporaryDirectory() as temporary:
            state_path, snapshot_path, output = self.write_login_fixture(Path(temporary))
            with mock.patch.object(self.m, "run_read_only", return_value="gh-user\n") as run:
                code = self.run_login_main(state_path, snapshot_path, output)
            self.assertEqual(0, code)
            run.assert_called_once_with(["gh", "api", "user", "--jq", ".login"])
            self.assertIn("Human threads and comments exclude bots and gh-user.", output.read_text())

    def test_main_login_failure_message_and_snapshot_error_order(self):
        with tempfile.TemporaryDirectory() as temporary:
            state_path, snapshot_path, output = self.write_login_fixture(Path(temporary))
            error = subprocess.CalledProcessError(1, ["gh"], stderr="not logged in")
            stderr = io.StringIO()
            with mock.patch.object(self.m, "run_read_only", side_effect=error), mock.patch("sys.stderr", stderr):
                code = self.run_login_main(state_path, snapshot_path, output)
            self.assertEqual(1, code)
            self.assertIn("could not determine your GitHub login from gh (not logged in); pass --me LOGIN", stderr.getvalue())
            self.assertFalse(output.exists())

            snapshot_path.write_text("{")
            stderr = io.StringIO()
            with mock.patch.object(self.m, "run_read_only", side_effect=AssertionError("gh called")) as run, mock.patch("sys.stderr", stderr):
                code = self.run_login_main(state_path, snapshot_path, output)
            self.assertEqual(1, code)
            self.assertIn("cannot parse", stderr.getvalue())
            run.assert_not_called()

    def test_snapshot_render_success_and_bad_state_preserves_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            head1 = "abcdef1" + "0" * 33
            head2 = "1234567" + "0" * 33
            malicious = "<script>alert(1)</script>"
            entries = [
                entry(1, readyAtHead=head1[:7]),
                entry(2, readyAtHead=head2[:7], dependsOn=[1], note="Needs your decision: https://github.com/acme/widgets/pull/2"),
                entry(4),
            ]
            prs = [
                pr(1, head="one", head_oid=head1, title=malicious, files=[{"path": "src/a.py", "additions": 3, "deletions": 1}]),
                pr(2, head="two", head_oid=head2, files=[{"path": "tests/a_test.py", "additions": 5, "deletions": 2}]),
                pr(3, head="fix", base="one", body=f"Amends: https://github.com/acme/widgets/pull/1\nAttestation: head {'fabcdef' + '0' * 33}", head_oid="fabcdef" + "0" * 33),
                pr(4, head="four", base="one"),
            ]
            state_path = root / "state.json"
            snapshot_path = root / "snapshot.json"
            output = root / "html" / "index.html"
            state_path.write_text(json.dumps({"repository": "acme/widgets", "title": "Dashboard", "pullRequests": entries}))
            snapshot_path.write_text(json.dumps({"pullRequests": prs}))
            with mock.patch("sys.stderr"):
                code = self.m.main(["--me", "alice", "--state", str(state_path), "--snapshot", str(snapshot_path), "--output", str(output)])
            self.assertEqual(0, code)
            self.assertTrue(output.exists())
            text = output.read_text()
            self.assertNotIn(malicious, text)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", text)
            for heading in ["Ready for your review", "In progress", "Amendments ready", "Amendments in progress"]:
                with self.subTest(heading=heading):
                    self.assertIn(heading, text)
            self.assertIn('id="pr-1"', text)
            self.assertIn('id="pr-3"', text)
            self.assertEqual(1, text.count('class="edge depends"'))
            self.assertEqual(1, text.count('class="edge stacked"'))
            self.assertEqual(1, text.count('class="edge amends"'))
            self.assertIn("Columns are dependency layers: each PR sits right of the PRs it needs.", text)
            self.assertIn("Solid arrows are dependencies you recorded; dashed arrows are GitHub bases whose dependency hasn't been checked; dotted arrows point from an amendment to its target.", text)
            self.assertIn("Line counts exclude tests, generated files and lockfiles unless the PR focuses on tests. Hover a count for what was excluded.", text)
            self.assertIn("Human threads and comments exclude bots and alice.", text)
            self.assertFalse(list(output.parent.glob(".index.html.*")))
            sentinel = output.read_text()
            state_path.write_text(json.dumps({"repository": "acme/widgets", "pullRequests": [], "bad": True}))
            with mock.patch("sys.stderr"):
                code = self.m.main(["--me", "alice", "--state", str(state_path), "--snapshot", str(snapshot_path), "--output", str(output)])
            self.assertEqual(1, code)
            self.assertEqual(sentinel, output.read_text())


if __name__ == "__main__":
    unittest.main(verbosity=2)
