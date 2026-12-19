# /// script
# requires-python = ">=3.14"
# dependencies = ["libcst==1.9.0", "pydantic==2.14.4", "protobuf==7.37.0"]
# ///

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).parents[1] / "scripts" / "pr_code_stats.py"


def load_stats():
    spec = importlib.util.spec_from_file_location("pr_code_stats", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class RepoCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_stats()

    def make_repo(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)

        def git(*args, check=True):
            return subprocess.run(
                ["git", *args], cwd=root, check=check, capture_output=True, text=True,
                env={
                    "PATH": "/usr/bin:/bin:/opt/homebrew/bin",
                    "GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a@example.com",
                    "GIT_COMMITTER_NAME": "A", "GIT_COMMITTER_EMAIL": "a@example.com",
                    "GIT_AUTHOR_DATE": "2024-01-01T00:00:00Z",
                    "GIT_COMMITTER_DATE": "2024-01-01T00:00:00Z",
                },
            )

        git("init", "-q")
        return root, git

    def write(self, root, path, text):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit(self, git, root):
        git("add", "-A")
        git("commit", "-qm", "change")

    def analyze(self, git, root, runner=None, **kwargs):
        base = git("rev-parse", "HEAD~1").stdout.strip()
        head = git("rev-parse", "HEAD").stdout.strip()
        original = self.m.compute_moved_lines

        def checked_compute_moved_lines(files, pairs, import_matches=None):
            original(files, pairs, import_matches)
            for item in files:
                self.assertTrue(item.moved_added <= item.added, item.path)
                self.assertTrue(item.moved_removed <= item.removed, item.path)

        with mock.patch.object(self.m, "compute_moved_lines", side_effect=checked_compute_moved_lines):
            if "index_dir" in kwargs:
                if runner is None:
                    result = self.m.analyze(root, base, head, **kwargs)
                else:
                    result = self.m.analyze(root, base, head, runner=runner, **kwargs)
            else:
                with tempfile.TemporaryDirectory() as index_dir:
                    kwargs["index_dir"] = Path(index_dir)
                    if runner is None:
                        result = self.m.analyze(root, base, head, **kwargs)
                    else:
                        result = self.m.analyze(root, base, head, runner=runner, **kwargs)
        if isinstance(result, self.m.AnalysisResult):
            return result.model_dump(mode="json", by_alias=True)
        return result

    def file(self, result, path):
        return next(item for item in result["files"] if item["path"] == path)

    def cross_file_analysis(self, old_source, new_source):
        root, git = self.make_repo()
        self.write(root, "old.py", old_source)
        self.write(root, "new.py", "")
        self.commit(git, root)
        self.write(root, "old.py", "")
        self.write(root, "new.py", new_source)
        self.commit(git, root)
        return self.analyze(git, root)

    @staticmethod
    def added_line_is_moved(result, path, line):
        return any(
            move["to"]["path"] == path and move["to"]["start"] <= line <= move["to"]["end"]
            for move in result["moves"]
        )

    def normalized_key(self, source, node=None):
        tree = self.m.cst.parse_module(source)
        resolver = self.m.CstResolver(tree)
        node = tree.body[-1] if node is None else node
        return self.m.serialize_cst_key(node, normalize=True, rename=False, resolver=resolver)

    def renamed_key(self, source, node=None):
        tree = self.m.cst.parse_module(source)
        resolver = self.m.CstResolver(tree)
        node = tree.body[-1] if node is None else node
        return self.m.serialize_cst_key(node, normalize=True, rename=True, resolver=resolver)

    def final_key(self, source):
        return self.normalized_key(source)

    def test_function_moved_unchanged_between_files(self):
        root, git = self.make_repo()
        function = "def useful(alpha, beta):\n    total = alpha + beta\n    if total > 10:\n        return total * 2\n    return total\n\n\n"
        self.write(root, "a.py", function + "def other():\n    return 1\n")
        self.write(root, "b.py", "def x():\n    return 0\n")
        self.commit(git, root)
        self.write(root, "a.py", "def other():\n    return 1\n")
        self.write(root, "b.py", "def x():\n    return 0\n\n\n" + function.rstrip() + "\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        first = self.file(result, "a.py")
        second = self.file(result, "b.py")
        self.assertEqual((0, 0), (first["additions"] - first["movedAdded"], first["deletions"] - first["movedRemoved"]))
        self.assertEqual((0, 0), (second["additions"] - second["movedAdded"], second["deletions"] - second["movedRemoved"]))
        self.assertEqual(1, len(second["functions"]["moved"]))
        self.assertEqual([], second["functions"]["added"])
        self.assertEqual([], first["functions"]["removed"])

    def test_function_turned_into_method_pairs_by_overlap(self):
        root, git = self.make_repo()
        body = "    first = value + 1\n    second = first * 3\n    if second > 10:\n        return second + value\n    return second\n"
        self.write(root, "a.py", "def helper(value):\n" + body)
        self.commit(git, root)
        (root / "a.py").unlink()
        self.write(root, "b.py", "class Worker:\n    def helper(self, value):\n" + body.replace("    ", "        "))
        self.commit(git, root)
        result = self.analyze(git, root)
        moved = self.file(result, "b.py")["functions"]["moved"]
        self.assertEqual([{"from": "a.py::helper", "to": "Worker.helper"}], moved)
        new_file = self.file(result, "b.py")
        self.assertEqual(6, new_file["movedAdded"])
        self.assertEqual(7, new_file["additions"])
        self.assertEqual(6, self.file(result, "a.py")["movedRemoved"])
        self.assertEqual(6, self.file(result, "a.py")["deletions"])

    def test_in_place_reindent_marks_body_moved_and_function_modified(self):
        root, git = self.make_repo()
        body = "    first = value + 1\n    second = first * 3\n    return first + second\n"
        self.write(root, "a.py", "def helper(value):\n" + body)
        self.commit(git, root)
        self.write(root, "a.py", "def helper(value):\n    try:\n" + body.replace("    ", "        ") + "    except ValueError:\n        raise\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        item = self.file(result, "a.py")
        self.assertGreater(item["movedAdded"], 0)
        self.assertEqual(["helper"], item["functions"]["modified"])

    def test_comment_only_change_marks_function_modified(self):
        root, git = self.make_repo()
        self.write(root, "a.py", "def helper():\n    # old explanation\n    return 1\n")
        self.commit(git, root)
        self.write(root, "a.py", "def helper():\n    # new explanation\n    return 1\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        item = self.file(result, "a.py")
        self.assertEqual(["helper"], item["functions"]["modified"])
        self.assertEqual(0, item["movedAdded"])

    def test_reformatting_in_moved_code_matches_normalized_tier(self):
        root, git = self.make_repo()
        self.write(root, "a.py", "def make():\n    value = build('alpha', 'beta', 123456)\n    return value\n")
        self.write(root, "b.py", "")
        self.commit(git, root)
        self.write(root, "a.py", "")
        self.write(root, "b.py", "def make():\n    value = build(\n        \"alpha\",\n        \"beta\",\n        123456,\n    )\n    return value\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertTrue(any(move["tier"] == "normalized" for move in result["moves"]))
        self.assertGreater(self.file(result, "b.py")["movedAdded"], 0)

    def test_variable_rename_uses_renamed_tier_and_small_statement_does_not(self):
        root, git = self.make_repo()
        old = "def calculate():\n    alpha_total = 10\n    beta_total = alpha_total * 3\n    gamma_total = beta_total + alpha_total\n    return gamma_total + beta_total\n"
        new = "def calculate():\n    red_total = 10\n    blue_total = red_total * 3\n    green_total = blue_total + red_total\n    return green_total + blue_total\n"
        tiny_old = "def tiny():\n    small_value = 1\n    return small_value\n"
        tiny_new = "def tiny():\n    tiny_value = 1\n    return tiny_value\n"
        self.write(root, "a.py", old)
        self.write(root, "b.py", "")
        self.write(root, "c.py", tiny_old)
        self.write(root, "d.py", "")
        self.commit(git, root)
        self.write(root, "a.py", "")
        self.write(root, "b.py", new)
        self.write(root, "c.py", "")
        self.write(root, "d.py", tiny_new)
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertTrue(any(move["tier"] == "renamed" for move in result["moves"]))
        self.assertEqual(0, self.file(result, "d.py")["movedAdded"])
        self.assertEqual(0, self.file(result, "c.py")["movedRemoved"])
        self.assertFalse(any(move["from"]["path"] == "c.py" for move in result["moves"]))
        self.assertEqual([{"from": "c.py::tiny", "to": "tiny"}], self.file(result, "d.py")["functions"]["moved"])

    def test_nested_and_duplicate_function_qualnames(self):
        root, git = self.make_repo()
        self.write(root, "a.py", "def outer():\n    def gone():\n        return 1\n    return gone()\n")
        self.commit(git, root)
        self.write(root, "a.py", "def outer():\n    def inner():\n        return 2\n    def inner():\n        return 3\n    return inner()\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        functions = self.file(result, "a.py")["functions"]
        self.assertIn("outer.<locals>.gone", functions["removed"])
        self.assertIn("outer.<locals>.inner", functions["added"])
        self.assertIn("outer.<locals>.inner#2", functions["added"])

    def test_trivial_duplicate_return_none_is_not_a_move(self):
        root, git = self.make_repo()
        self.write(root, "a.py", "def gone():\n    return None\n")
        self.write(root, "b.py", "")
        self.commit(git, root)
        self.write(root, "a.py", "")
        self.write(root, "b.py", "def completely_different():\n    value = 42\n    print(value)\n    return None\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual([], result["moves"])
        self.assertEqual(0, self.file(result, "b.py")["movedAdded"])

    def test_copy_without_removal_is_not_a_move(self):
        root, git = self.make_repo()
        block = "def copied():\n    total = 10 + 20\n    return total * 3\n"
        self.write(root, "a.py", block)
        self.commit(git, root)
        self.write(root, "a.py", block + "\n\ndef copy_target():\n    total = 10 + 20\n    return total * 3\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual([], result["moves"])
        self.assertEqual(0, self.file(result, "a.py")["movedAdded"])

    def test_text_block_move_thresholds(self):
        root, git = self.make_repo()
        block = "const alphaValue = 12345;\nconst betaValue = alphaValue * 3;\nconsole.log(alphaValue + betaValue);\n"
        small = "x=1;\n"
        self.write(root, "a.ts", small + "const keep = 0;\n" + block)
        self.write(root, "b.ts", "")
        self.commit(git, root)
        self.write(root, "a.ts", "")
        self.write(root, "b.ts", "  " + block.replace("\n", "\n  ").rstrip() + "\nconst keep = 0;\n" + small)
        self.commit(git, root)
        result = self.analyze(git, root)
        moved = self.file(result, "b.ts")["movedAdded"]
        self.assertGreaterEqual(moved, 3)
        self.assertLess(moved, self.file(result, "b.ts")["additions"])

    def test_python_syntax_error_falls_back_to_text(self):
        root, git = self.make_repo()
        self.write(root, "bad.py", "def broken(:\n    pass\n")
        self.commit(git, root)
        self.write(root, "bad.py", "def fixed():\n    return 1\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        item = self.file(result, "bad.py")
        self.assertIsNotNone(item["parseError"])
        self.assertIsNone(item["functions"])
        self.assertTrue(item["python"])

    def test_renamed_file_modified_function_not_added_or_removed(self):
        root, git = self.make_repo()
        lines = ["def unchanged():\n    return 1\n\n\n"]
        lines.extend(f"def filler{index}():\n    return {index}\n\n\n" for index in range(8))
        lines.append("def changed():\n    return 2\n")
        self.write(root, "old.py", "".join(lines))
        self.commit(git, root)
        content = (root / "old.py").read_text().replace("def changed():\n    return 2", "def changed():\n    return 3")
        (root / "old.py").unlink()
        self.write(root, "new.py", content)
        self.commit(git, root)
        result = self.analyze(git, root)
        item = self.file(result, "new.py")
        self.assertEqual("R", item["status"])
        self.assertEqual([], item["functions"]["added"])
        self.assertEqual([], item["functions"]["removed"])
        self.assertEqual(["changed"], item["functions"]["modified"])

    def test_diff_parsing_special_files(self):
        root, git = self.make_repo()
        self.write(root, "sp ace.ts", "x\n")
        self.write(root, "é\"q.ts", "x\n")
        self.write(root, "mode", "x\n")
        (root / "bin.dat").write_bytes(b"\0\1")
        self.write(root, "gone", "g")
        self.commit(git, root)
        self.write(root, "sp ace.ts", "y\n")
        (root / "é\"q.ts").rename(root / "zé\"q.ts")
        (root / "mode").chmod(0o755)
        (root / "bin.dat").write_bytes(b"\0\2")
        self.write(root, "new file", "n")
        (root / "gone").unlink()
        self.commit(git, root)
        result = self.analyze(git, root)
        by_path = {item["path"]: item for item in result["files"]}
        self.assertEqual("M", by_path["sp ace.ts"]["status"])
        self.assertEqual("R", by_path["zé\"q.ts"]["status"])
        self.assertTrue(by_path["bin.dat"]["binary"])
        self.assertEqual("A", by_path["new file"]["status"])
        self.assertEqual("D", by_path["gone"]["status"])
        self.assertEqual((0, 0), (by_path["mode"]["additions"], by_path["mode"]["deletions"]))

    def test_comment_block_and_decorator_move_with_function(self):
        root, git = self.make_repo()
        function = "# Important explanatory comment\n# with a second line\n@decorator\ndef useful(value):\n    result = value * 3 + 10\n    return result\n\n\n"
        self.write(root, "a.py", function)
        self.write(root, "b.py", "")
        self.commit(git, root)
        self.write(root, "a.py", "")
        self.write(root, "b.py", function)
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(self.file(result, "b.py")["additions"], self.file(result, "b.py")["movedAdded"])
        self.assertEqual(self.file(result, "a.py")["deletions"], self.file(result, "a.py")["movedRemoved"])

    def test_elif_branch_statements_are_elements(self):
        old = (
            "def outer():\n"
            "    if primary_condition:\n"
            "        fallback_value = 1\n"
            "    elif secondary_condition:\n"
            "        first_result = transform_input_value(value) + 1000\n"
            "        second_result = finalize_output_value(first_result) + 2000\n"
            "        return [second_result]\n"
            "    else:\n"
            "        fallback_value = 3\n"
        )
        new = (
            "def helper():\n"
            "    if secondary_condition:\n"
            "        first_result = transform_input_value(value) + 1000\n"
            "        second_result = finalize_output_value(first_result) + 2000\n"
            "        return [second_result]\n"
        )
        result = self.cross_file_analysis(old, new)
        self.assertTrue(any(
            move["from"]["start"] == 5 and move["from"]["end"] == 7
            and move["to"]["start"] == 3 and move["to"]["end"] == 5
            for move in result["moves"]
        ))

    def test_duplicated_block_removed_once_added_twice_matches_once(self):
        root, git = self.make_repo()
        block = "    alpha = 10 + 20\n    beta = alpha * 3\n    gamma = beta + alpha\n"
        self.write(root, "a.py", "def source():\n" + block)
        self.write(root, "b.py", "")
        self.commit(git, root)
        self.write(root, "a.py", "")
        self.write(root, "b.py", "def first():\n" + block + "\n\ndef second():\n" + block)
        self.commit(git, root)
        result = self.analyze(git, root)
        moved = self.file(result, "b.py")["movedAdded"]
        self.assertEqual(4, moved)
        self.assertLess(moved, self.file(result, "b.py")["additions"])

    def test_compound_function_header_moves_without_edited_body_line(self):
        root, git = self.make_repo()
        self.write(root, "a.py", "@decorator\ndef helper(value):\n    result = value * 3 + 10\n    return result\n")
        self.commit(git, root)
        self.write(root, "a.py", "class Wrapper:\n    @decorator\n    def helper(value):\n        result = value * 4 + 10\n        return result\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        item = self.file(result, "a.py")
        self.assertEqual((2, 2), (item["movedAdded"], item["movedRemoved"]))
        self.assertTrue(any(
            move["from"] == {"path": "a.py", "start": 1, "end": 2}
            and move["to"] == {"path": "a.py", "start": 2, "end": 3}
            for move in result["moves"]
        ))

    def test_header_pair_contributes_to_function_overlap_pairing(self):
        root, git = self.make_repo()
        self.write(
            root, "a.py",
            "@decorator\n"
            "def helper(value):\n"
            "    unchanged_result = calculate_unchanged_long_value(value)\n"
            "    edited_result = calculate_edited_long_value(value)\n",
        )
        self.commit(git, root)
        self.write(
            root, "a.py",
            "class Wrapper:\n"
            "    @decorator\n"
            "    def helper(value):\n"
            "        unchanged_result = calculate_unchanged_long_value(value)\n"
            "        edited_result = calculate_edited_long_value(value) + 1\n",
        )
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(
            [{"from": "a.py::helper", "to": "Wrapper.helper"}],
            self.file(result, "a.py")["functions"]["moved"],
        )

    def test_if_else_header_moves_with_edited_body(self):
        root, git = self.make_repo()
        old = (
            "if retry_policy_enabled and retry_policy_ready:\n"
            "    first_result = calculate_first_value(retry_policy_state)\n"
            "    second_result = calculate_second_value(retry_policy_state)\n"
            "else:\n"
            "    fallback_result = calculate_fallback_value(retry_policy_state)\n"
        )
        new = (
            "def wrapper():\n"
            "    if retry_policy_enabled and retry_policy_ready:\n"
            "        first_result = calculate_first_value(retry_policy_state) + 1\n"
            "        second_result = calculate_second_value(retry_policy_state)\n"
            "    else:\n"
            "        fallback_result = calculate_fallback_value(retry_policy_state)\n"
        )
        self.write(root, "a.py", old)
        self.commit(git, root)
        self.write(root, "a.py", new)
        self.commit(git, root)
        result = self.analyze(git, root)
        item = self.file(result, "a.py")
        self.assertEqual((4, 4), (item["movedAdded"], item["movedRemoved"]))
        self.assertTrue(any(
            move["from"] == {"path": "a.py", "start": 1, "end": 4}
            and move["to"] == {"path": "a.py", "start": 2, "end": 5}
            for move in result["moves"]
        ))

    def test_ratio_allows_three_line_statement_with_one_context_line(self):
        root, git = self.make_repo()
        old = (
            "def before():\n    pass\n\n"
            "result = build(\n    session=session,\n)\n\n"
            "def after():\n    pass\n"
        )
        new = old.replace(
            "result = build(\n    session=session,",
            "result=build(\n        session  =  session,",
        )
        self.write(root, "a.py", old)
        self.commit(git, root)
        self.write(root, "a.py", new)
        self.commit(git, root)
        result = self.analyze(git, root)
        item = self.file(result, "a.py")
        self.assertEqual((2, 2), (item["movedAdded"], item["movedRemoved"]))
        self.assertTrue(any(move["tier"] == "normalized" for move in result["moves"]))

    def test_ratio_rejects_two_line_statement_with_one_context_line(self):
        root, git = self.make_repo()
        old = (
            "def before():\n    pass\n\n"
            "long_result_name = build_long_target(\n)\n\n"
            "def after():\n    pass\n"
        )
        new = old.replace(
            "long_result_name = build_long_target(",
            "long_result_name=build_long_target(",
        )
        self.write(root, "a.py", old)
        self.commit(git, root)
        self.write(root, "a.py", new)
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual([], result["moves"])
        self.assertEqual(0, self.file(result, "a.py")["movedAdded"])

    def test_ratio_rejects_duplicate_almost_unchanged_original_with_added_copy(self):
        root, git = self.make_repo()
        old = (
            "def header():\n    pass\n\n"
            "long_result_name = build_long_target(\n    session=session,\n)\n\n"
            "def tail():\n    pass\n"
        )
        new = old.replace("    session=session,", "        session  =  session,", 1)
        new += (
            "\nlong_result_name = build_long_target(\n"
            "        session  =  session,\n)\n"
        )
        self.write(root, "a.py", old)
        self.commit(git, root)
        self.write(root, "a.py", new)
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual([], result["moves"])
        self.assertEqual(0, self.file(result, "a.py")["movedAdded"])

    def test_return_annotation_change_blocks_full_function_move(self):
        root, git = self.make_repo()
        old = (
            "from typing import Optional\n\ndef convert(value: Optional[int]):\n"
            "    text_value = str(value)\n"
            "    return [text_value]\n"
        )
        new = (
            "def convert(value: int | None) -> list[str]:\n"
            "    text_value = str(value)\n"
            "    return [text_value]\n"
        )
        self.write(root, "old.py", old)
        self.write(root, "new.py", "")
        self.commit(git, root)
        self.write(root, "old.py", "")
        self.write(root, "new.py", new)
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(
            (2, 2),
            (self.file(result, "new.py")["movedAdded"], self.file(result, "old.py")["movedRemoved"]),
        )

    def test_function_body_annotations_do_not_affect_keys(self):
        self.assertEqual(
            self.normalized_key("def f():\n    x: int = 1\n"),
            self.normalized_key("def f():\n    x: str = 1\n"),
        )
        self.assertEqual(
            self.normalized_key("def f():\n    x: int = 1\n"),
            self.normalized_key("def f():\n    x = 1\n"),
        )
        self.assertEqual(
            self.normalized_key("def f():\n    x: int\n"),
            self.normalized_key("def f():\n    x: str\n"),
        )

    def test_module_and_field_annotations_are_significant(self):
        self.assertNotEqual(self.normalized_key("x: int = 1"), self.normalized_key("x = 1"))
        self.assertNotEqual(self.normalized_key("x: int"), self.normalized_key("x: str"))

    def test_method_body_moves_to_function_taking_attributes(self):
        root, git = self.make_repo()
        old = (
            "class Worker:\n"
            "    def fetch(self, url):\n"
            "        first_result = self.client.fetch_remote_document(url, self.timeout)\n"
            "        second_result = self.cache.read_cached_document(url)\n"
            "        return first_result + second_result\n"
        )
        new = (
            "def fetch(client, timeout, cache, url):\n"
            "    first_result = client.fetch_remote_document(url, timeout)\n"
            "    second_result = cache.read_cached_document(url)\n"
            "    return first_result + second_result\n"
        )
        self.write(root, "old.py", old)
        self.write(root, "new.py", "")
        self.commit(git, root)
        self.write(root, "old.py", "")
        self.write(root, "new.py", new)
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(3, self.file(result, "new.py")["movedAdded"])
        self.assertEqual(3, self.file(result, "old.py")["movedRemoved"])

    def test_self_attribute_does_not_match_declared_global(self):
        old_source = "class Worker:\n    def increment(self):\n        self.count += 1\n"
        new_source = "def increment():\n    global count\n    count += 1\n"
        def augmented_assignment_key(source):
            tree = self.m.cst.parse_module(source)
            resolver = self.m.CstResolver(tree)
            node = next(item for item in self.m.walk_cst(tree) if isinstance(item, self.m.cst.AugAssign))
            return self.m.serialize_cst_key(node, normalize=True, rename=True, resolver=resolver)

        self.assertNotEqual(
            augmented_assignment_key(old_source),
            augmented_assignment_key(new_source),
        )

    def test_definition_rename_updates_cross_file_call_site(self):
        root, git = self.make_repo()
        old_function = (
            "def _helper(value):\n"
            "    total = value * 3 + 1000\n"
            "    return total + value\n"
        )
        new_function = (
            "def helper(value):\n"
            "    total = value * 3 + 1000\n"
            "    return total + value\n"
        )
        old_call = "def use(alpha_long_value, beta_long_value):\n    return _helper(alpha_long_value + beta_long_value + 1)\n"
        new_call = "def use(alpha_long_value, beta_long_value):\n    return helper(alpha_long_value + beta_long_value + 1)\n"
        self.write(root, "old.py", old_function)
        self.write(root, "new.py", "")
        self.write(root, "calls.py", old_call)
        self.commit(git, root)
        self.write(root, "old.py", "")
        self.write(root, "new.py", new_function)
        self.write(root, "calls.py", new_call)
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(
            [{"from": "_helper", "to": "helper", "evidence": "definition"}],
            result["renames"],
        )
        self.assertEqual(1, self.file(result, "calls.py")["movedAdded"])
        self.assertEqual(1, self.file(result, "calls.py")["movedRemoved"])
        base = git("rev-parse", "HEAD~1").stdout.strip()
        head = git("rev-parse", "HEAD").stdout.strip()
        cli_run = subprocess.run(
            [sys.executable, str(SCRIPT), "--repo", str(root), base, head],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(0, cli_run.returncode, cli_run.stderr)
        self.assertIn("Rename: _helper → helper (definition)", cli_run.stdout)

    def test_self_attribute_assignment_produces_rename_evidence(self):
        root, git = self.make_repo()

        def content(attribute):
            return (
                "class Client:\n"
                "    def __init__(self):\n"
                f"        self.{attribute} = build_remote_client_with_longer_name()\n\n"
                "    def fetch(self, obj, document_identifier):\n"
                f"        return obj.{attribute}.fetch_remote_document(document_identifier)\n"
            )

        self.write(root, "client.py", content("_client"))
        self.commit(git, root)
        self.write(root, "client.py", content("client"))
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(
            [{"from": "_client", "to": "client", "evidence": "definition"}],
            result["renames"],
        )
        self.assertEqual(2, self.file(result, "client.py")["movedAdded"])

    def test_receiver_assignment_inside_control_flow_produces_rename_evidence(self):
        root, git = self.make_repo()

        def content(attribute):
            return (
                "class Client:\n"
                "    def __init__(self, enabled):\n"
                "        if enabled:\n"
                f"            self.{attribute} = build_remote_client_with_longer_name()\n\n"
                "    def fetch(self, obj, document_identifier):\n"
                f"        return obj.{attribute}.fetch_remote_document(document_identifier)\n"
            )

        self.write(root, "client.py", content("_client"))
        self.commit(git, root)
        self.write(root, "client.py", content("client"))
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(
            [{"from": "_client", "to": "client", "evidence": "definition"}],
            result["renames"],
        )

    def test_parameter_rename_updates_keyword_call_site(self):
        root, git = self.make_repo()
        self.write(root, "functions.py", "def f(timeout, very_long_parameter_name):\n    return timeout + very_long_parameter_name\n")
        self.write(root, "calls.py", "def use():\n    return f(timeout=50, very_long_parameter_name=100)\n")
        self.commit(git, root)
        self.write(root, "functions.py", "def f(deadline, very_long_parameter_name):\n    return deadline + very_long_parameter_name\n")
        self.write(root, "calls.py", "def use():\n    return f(deadline=50, very_long_parameter_name=100)\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(
            [{"from": "timeout", "to": "deadline", "evidence": "parameter"}],
            result["renames"],
        )
        self.assertEqual(1, self.file(result, "calls.py")["movedAdded"])

    def test_function_pair_evidence_enables_second_pass(self):
        root, git = self.make_repo()
        body = (
            "    alpha_result = calculate_alpha_value(value) + 100\n"
            "    beta_result = calculate_beta_value(alpha_result) + 200\n"
            "    gamma_result = calculate_gamma_value(beta_result) + 300\n"
            "    delta_result = calculate_delta_value(gamma_result) + 400\n"
            "    epsilon_result = calculate_epsilon_value(delta_result) + 500\n"
        )
        tail = "    return alpha_result + beta_result + gamma_result + delta_result + epsilon_result + {}\n"
        old_function = "def old_name(value):\n" + body + tail.format(1)
        new_function = "def new_name(value):\n" + body + tail.format(2)
        old_call = "def use(alpha_long_value, beta_long_value):\n    return old_name(alpha_long_value + beta_long_value + 12345)\n"
        new_call = "def use(alpha_long_value, beta_long_value):\n    return new_name(alpha_long_value + beta_long_value + 12345)\n"
        self.write(root, "old.py", old_function)
        self.write(root, "new.py", "")
        self.write(root, "calls.py", old_call)
        self.commit(git, root)
        self.write(root, "old.py", "")
        self.write(root, "new.py", new_function)
        self.write(root, "calls.py", new_call)
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(
            [{"from": "old_name", "to": "new_name", "evidence": "function-pair"}],
            result["renames"],
        )
        self.assertEqual(1, self.file(result, "calls.py")["movedAdded"])

    def test_ambiguous_definition_evidence_is_dropped(self):
        root, git = self.make_repo()
        old_function = (
            "def _helper(value):\n"
            "    total = value * 3 + 1000\n"
            "    return total + value\n"
        )
        self.write(root, "old.py", old_function)
        self.write(root, "one.py", "")
        self.write(root, "two.py", "")
        self.commit(git, root)
        self.write(root, "old.py", "")
        self.write(root, "one.py", old_function.replace("_helper", "helper"))
        self.write(root, "two.py", old_function.replace("_helper", "other_helper"))
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual([], result["renames"])

    def test_rename_dropped_when_old_name_still_defined_on_new_side(self):
        root, git = self.make_repo()
        old_function = (
            "def _helper(value):\n"
            "    total = value * 3 + 1000\n"
            "    return total + value\n"
        )
        survivor = old_function + "\nprint('survivor')\n"
        self.write(root, "old.py", old_function)
        self.write(root, "new.py", "")
        self.write(root, "survivor.py", survivor)
        self.commit(git, root)
        self.write(root, "old.py", "")
        self.write(root, "new.py", old_function.replace("_helper", "helper"))
        self.write(root, "survivor.py", survivor + "print('changed')\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual([], result["renames"])

    def test_positive_modernization_pairs(self):
        cases = [
            ("super(Worker, self).finish()", "super().finish()"),
            ("class Worker(object):\n    pass", "class Worker:\n    pass"),
            ("x = dict()", "x = {}"),
            ("x = list()", "x = []"),
            ("x = tuple()", "x = ()"),
            ("x = dict(alpha=1, beta=2)", "x = {'alpha': 1, 'beta': 2}"),
            ("x = set([1, 2])", "x = {1, 2}"),
            ("x = set((1, 2))", "x = {1, 2}"),
            ("handle = open(path, 'r')", "handle = open(path)"),
            ("handle = open(path, mode='rt')", "handle = open(path)"),
            ("raise IOError", "raise OSError"),
            ("raise EnvironmentError", "raise OSError"),
            ("import socket\nraise socket.error", "import socket\nraise OSError"),
            ("import select\nraise select.error", "import select\nraise OSError"),
            ("x = u'literal'", "x = 'literal'"),
            ("import functools\n@functools.lru_cache()\ndef cached(value):\n    return value", "import functools\n@functools.lru_cache\ndef cached(value):\n    return value"),
            ("import datetime\nx = datetime.timezone.utc", "import datetime\nx = datetime.UTC"),
            ("import datetime\nx = datetime.UTC", "import datetime\nx = UTC"),
            ("x = isinstance(value, Alpha | Beta)", "x = isinstance(value, (Alpha, Beta))"),
            ("x = issubclass(value, Alpha | Beta)", "x = issubclass(value, (Alpha, Beta))"),
            ("x = f'alpha{value}beta'", "x = 'alpha{}beta'.format(value)"),
            ("x = 'alpha%sbeta' % (value,)", "x = 'alpha{}beta'.format(value)"),
            ("x = f'{value!r}'", "x = '{0!r}'.format(value)"),
            ("from typing import Optional\nx = Optional[int]", "from typing import Optional\nx = int | None"),
            ("import typing\nx = typing.Optional[int]", "import typing\nx = int | None"),
            ("from typing import Union\nx = Union[Alpha, Beta]", "from typing import Union\nx = Alpha | Beta"),
            ("from typing import Union\nx = Union[Alpha]", "from typing import Union\nx = Alpha"),
            ("from typing import List\nx = List[str]", "from typing import List\nx = list[str]"),
            ("from typing import Tuple\nx = Tuple[str]", "from typing import Tuple\nx = tuple[str]"),
            ("from typing import FrozenSet\nx = FrozenSet[str]", "from typing import FrozenSet\nx = frozenset[str]"),
            ("from typing import Type\nx = Type[Alpha]", "from typing import Type\nx = type[Alpha]"),
            ("import typing\nx = typing.Dict[str, int]", "import typing\nx = dict[str, int]"),
            ("x = 'alpha%sbeta%%' % (value,)", "x = 'alpha{}beta%'.format(value)"),
            ("x = 'alpha{which}beta'.format(which=value)", "x = f'alpha{value}beta'"),
            ("x = not (alpha in values)", "x = alpha not in values"),
            ("x = not (alpha is values)", "x = alpha is not values"),
        ]
        for left, right in cases:
            with self.subTest(left=left):
                self.assertEqual(self.normalized_key(left), self.normalized_key(right))

    def test_negative_formatting_and_constructor_cases_do_not_match(self):
        cases = [
            ("x = f'{value:03}'", "x = '{:03}'.format(value)"),
            ("x = '%s' % value", "x = '{}'.format(value)"),
            ("handle = open(path, 'w')", "handle = open(path)"),
            ("x = set(values)", "x = {values}"),
            ("x = dict(**kw)", "x = {}"),
        ]
        for left, right in cases:
            with self.subTest(left=left):
                self.assertNotEqual(self.normalized_key(left), self.normalized_key(right))

    def test_local_renames_match_but_exact_globals_do_not(self):
        old = (
            "def calculate(alpha):\n"
            "    beta = alpha + 1\n"
            "    return beta\n"
        )
        new = (
            "def calculate(gamma):\n"
            "    delta = gamma + 1\n"
            "    return delta\n"
        )
        self.assertEqual(self.renamed_key(old), self.renamed_key(new))
        self.assertNotEqual(
            self.renamed_key("def request(url):\n    return get(url, timeout=5)\n"),
            self.renamed_key("def request(url):\n    return post(url, timeout=5)\n"),
        )
        self.assertNotEqual(
            self.renamed_key("def request(url):\n    return requests.get(url)\n"),
            self.renamed_key("def request(url):\n    return httpx.get(url)\n"),
        )
        self.assertEqual(
            self.renamed_key("def outer():\n    alpha = 1\n    def inner():\n        nonlocal alpha\n        alpha += 1\n"),
            self.renamed_key("def outer():\n    beta = 1\n    def inner():\n        nonlocal beta\n        beta += 1\n"),
        )
        self.assertEqual(
            self.renamed_key("def outer(items):\n    return [alpha * 2 for alpha in items]\n"),
            self.renamed_key("def outer(items):\n    return [beta * 2 for beta in items]\n"),
        )

    def test_cross_file_reordered_repathed_import_frame_lines_move(self):
        root, git = self.make_repo()
        old = "from a.b import (\n    X,\n    Y,\n)\n"
        new = "from a.c import (\n    Y,\n    X,\n)\n"
        self.write(root, "old.py", old)
        self.write(root, "new.py", "")
        self.commit(git, root)
        self.write(root, "old.py", "")
        self.write(root, "new.py", new)
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(4, self.file(result, "old.py")["movedRemoved"])
        self.assertEqual(4, self.file(result, "new.py")["movedAdded"])
        self.assertEqual(4, self.file(result, "new.py")["additions"])
        import_moves = [move for move in result["moves"] if move["tier"] == "import"]
        self.assertEqual(2, len(import_moves))
        self.assertTrue(all(move["weight"] == 0 for move in import_moves))
        self.assertEqual(
            {(2, 2, "old.py", 3, 3, "new.py"), (3, 3, "old.py", 2, 2, "new.py")},
            {
                (
                    move["from"]["start"], move["from"]["end"], move["from"]["path"],
                    move["to"]["start"], move["to"]["end"], move["to"]["path"],
                )
                for move in import_moves
            },
        )

    def test_import_split_into_two_statements_moves(self):
        root, git = self.make_repo()
        self.write(root, "x.py", "from a.b import (\n    X,\n    Y,\n)\nprint(1)\n")
        self.commit(git, root)
        self.write(root, "x.py", "from a.b import X\nfrom a.c import Y\nprint(1)\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        item = self.file(result, "x.py")
        self.assertEqual((2, 4), (item["movedAdded"], item["movedRemoved"]))
        self.assertEqual((2, 4), (item["additions"], item["deletions"]))

    def test_added_import_name_stays_added(self):
        root, git = self.make_repo()
        old = "from a.b import (\n    X,\n    Y,\n)\n"
        new = "from a.c import (\n    Y,\n    X,\n    Z,\n)\n"
        self.write(root, "old.py", old)
        self.write(root, "new.py", "")
        self.commit(git, root)
        self.write(root, "old.py", "")
        self.write(root, "new.py", new)
        self.commit(git, root)
        result = self.analyze(git, root)
        old_file = self.file(result, "old.py")
        new_file = self.file(result, "new.py")
        self.assertEqual((4, 4), (old_file["movedRemoved"], old_file["deletions"]))
        self.assertEqual((4, 5), (new_file["movedAdded"], new_file["additions"]))

    def test_same_file_import_priority_beats_cross_file_candidate(self):
        root, git = self.make_repo()
        self.write(root, "a.py", "from a.b import X\nprint(1)\n")
        self.write(root, "b.py", "")
        self.commit(git, root)
        self.write(root, "a.py", "print(1)\nfrom a.b import X\n")
        self.write(root, "b.py", "from a.b import X\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(1, self.file(result, "a.py")["movedAdded"])
        self.assertEqual(0, self.file(result, "b.py")["movedAdded"])

    def test_code_move_file_pair_priority_beats_other_file(self):
        root, git = self.make_repo()
        function = "def useful(alpha, beta):\n    total = alpha + beta + 100\n    return total * 3\n"
        self.write(root, "a.py", "from m import X\n" + function)
        self.write(root, "b.py", "")
        self.write(root, "c.py", "")
        self.commit(git, root)
        self.write(root, "a.py", "")
        self.write(root, "b.py", function + "from m import X\n")
        self.write(root, "c.py", "from m import X\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(4, self.file(result, "b.py")["movedAdded"])
        self.assertEqual(0, self.file(result, "c.py")["movedAdded"])

    def test_import_moving_into_type_checking_matches(self):
        root, git = self.make_repo()
        self.write(root, "x.py", "from a.b import X\nprint(1)\n")
        self.commit(git, root)
        self.write(root, "x.py", "if TYPE_CHECKING:\n    from a.c import X\nprint(1)\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        item = self.file(result, "x.py")
        self.assertGreater(item["movedAdded"], 0)
        self.assertGreater(item["movedRemoved"], 0)

    def test_function_with_repathed_local_import_matches_as_whole(self):
        root, git = self.make_repo()
        old = (
            "def build_widget():\n"
            "    from a.b import Widget\n"
            "    return Widget()\n"
        )
        new = (
            "def build_widget():\n"
            "    from a.c import Widget\n"
            "    return Widget()\n"
        )
        self.write(root, "old.py", old)
        self.write(root, "new.py", "")
        self.commit(git, root)
        self.write(root, "old.py", "")
        self.write(root, "new.py", new)
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(3, self.file(result, "new.py")["movedAdded"])
        self.assertEqual(3, self.file(result, "new.py")["additions"])

    def test_diff_parser_special_line_content_and_numstat_counts(self):
        root, git = self.make_repo()
        old = (
            b"---old\n--x old\n+++old\n++i old\nform\x0cfeed old\ncrlf old\r\nlast old"
        )
        new = (
            b"---new\n--x new\n+++new\n++i new\nform\x0cfeed new\ncrlf new\r\nlast new"
        )
        (root / "tricky.txt").write_bytes(old)
        self.commit(git, root)
        (root / "tricky.txt").write_bytes(new)
        self.commit(git, root)
        base = git("rev-parse", "HEAD~1").stdout.strip()
        head = git("rev-parse", "HEAD").stdout.strip()
        diff = subprocess.run(
            ["git", "diff", *self.m.DIFF_OPTIONS, "-U0", base, head],
            cwd=root, check=True, capture_output=True,
        ).stdout.decode()
        via_run_git = self.m.run_git(root, ["diff", *self.m.DIFF_OPTIONS, "-U0", base, head]).stdout
        self.assertEqual(diff, via_run_git)
        self.assertIn("\\ No newline at end of file", diff)
        parsed = self.m.parse_diff(diff)
        self.assertEqual(1, len(parsed))
        item = parsed[0]
        self.assertEqual(set(range(1, 8)), item.removed)
        self.assertEqual(set(range(1, 8)), item.added)
        expected_removed = [
            "---old", "--x old", "+++old", "++i old",
            "form\x0cfeed old", "crlf old\r", "last old",
        ]
        expected_added = [
            "---new", "--x new", "+++new", "++i new",
            "form\x0cfeed new", "crlf new\r", "last new",
        ]
        self.assertEqual({index + 1: value for index, value in enumerate(expected_removed)}, item.removed_text)
        self.assertEqual({index + 1: value for index, value in enumerate(expected_added)}, item.added_text)
        numstat = git("diff", "--numstat", base, head).stdout.split()
        self.assertEqual((7, 7), (int(numstat[0]), int(numstat[1])))
        result = self.analyze(git, root)
        analyzed = self.file(result, "tricky.txt")
        self.assertEqual((int(numstat[0]), int(numstat[1])), (analyzed["additions"], analyzed["deletions"]))

    def test_deleted_python_file_attributes_removed_functions(self):
        root, git = self.make_repo()
        self.write(
            root, "dead.py",
            "def useful(alpha, beta):\n"
            "    total = alpha + beta\n"
            "    return total * 3\n",
        )
        self.commit(git, root)
        (root / "dead.py").unlink()
        self.commit(git, root)
        result = self.analyze(git, root)
        item = self.file(result, "dead.py")
        self.assertEqual("D", item["status"])
        self.assertEqual(["useful"], item["functions"]["removed"])
        self.assertEqual([], item["functions"]["added"])

    def test_file_content_and_path_statuses_with_real_git(self):
        root, git = self.make_repo()
        self.write(root, "deleted.txt", "deleted unique content\n")
        self.write(root, "empty.py", "")
        self.write(root, "full.txt", "substantive content\n")
        self.write(root, "rename-old.txt", "rename contents unique\n")
        (root / "link-remove").symlink_to("deleted.txt")
        self.commit(git, root)

        (root / "deleted.txt").unlink()
        self.write(root, "added.txt", "completely different added content\n")
        self.write(root, "empty.py", "print('now populated')\n")
        self.write(root, "full.txt", " \t\n")
        (root / "rename-old.txt").unlink()
        self.write(root, "rename-new.txt", "rename contents unique\n")
        (root / "link-remove").unlink()
        (root / "link-add").symlink_to("added.txt")
        (root / "binary.bin").write_bytes(b"\x00\x01\x02")
        child = root / "child-source"
        child.mkdir()
        git("-C", str(child), "init", "-q")
        self.write(child, "child.txt", "child\n")
        git("-C", str(child), "add", "-A")
        git("-C", str(child), "commit", "-qm", "child")
        child_oid = git("-C", str(child), "rev-parse", "HEAD").stdout.strip()
        git("add", "-A")
        git("update-index", "--add", "--cacheinfo", f"160000,{child_oid},gitlink-add")
        git("commit", "-qm", "change")
        result = self.analyze(git, root)

        added = self.file(result, "added.txt")
        self.assertEqual(("added", True, False), (added["pathChange"], added["baseEmpty"], added["headEmpty"]))
        deleted = self.file(result, "deleted.txt")
        self.assertEqual(("removed", False, True), (deleted["pathChange"], deleted["baseEmpty"], deleted["headEmpty"]))
        empty_init = self.file(result, "empty.py")
        self.assertEqual(("modified", True, False), (empty_init["pathChange"], empty_init["baseEmpty"], empty_init["headEmpty"]))
        emptied = self.file(result, "full.txt")
        self.assertEqual(("modified", False, True), (emptied["pathChange"], emptied["baseEmpty"], emptied["headEmpty"]))
        renamed = self.file(result, "rename-new.txt")
        self.assertEqual(("renamed", False, False), (renamed["pathChange"], renamed["baseEmpty"], renamed["headEmpty"]))
        link_add = self.file(result, "link-add")
        self.assertEqual(("added", True, True), (link_add["pathChange"], link_add["baseEmpty"], link_add["headEmpty"]))
        link_remove = self.file(result, "link-remove")
        self.assertEqual(("removed", True, True), (link_remove["pathChange"], link_remove["baseEmpty"], link_remove["headEmpty"]))
        gitlink = self.file(result, "gitlink-add")
        self.assertEqual(("added", True, False), (gitlink["pathChange"], gitlink["baseEmpty"], gitlink["headEmpty"]))
        binary = self.file(result, "binary.bin")
        self.assertEqual(("added", True, False), (binary["pathChange"], binary["baseEmpty"], binary["headEmpty"]))
        self.assertTrue(binary["binary"])

    def test_gitlink_add_and_delete_empty_flags(self):
        root, git = self.make_repo()
        child = root / "child-source"
        child.mkdir()
        git("-C", str(child), "init", "-q")
        self.write(child, "child.txt", "child\n")
        git("-C", str(child), "add", "-A")
        git("-C", str(child), "commit", "-qm", "child")
        child_oid = git("-C", str(child), "rev-parse", "HEAD").stdout.strip()
        self.write(child, "child.txt", "child two\n")
        git("-C", str(child), "add", "-A")
        git("-C", str(child), "commit", "-qm", "child two")
        second_oid = git("-C", str(child), "rev-parse", "HEAD").stdout.strip()
        self.write(root, "a.py", "x = 1\n")
        git("add", "a.py")
        git("update-index", "--add", "--cacheinfo", f"160000,{child_oid},deps/remove")
        git("commit", "-qm", "base")
        git("update-index", "--force-remove", "deps/remove")
        git("update-index", "--add", "--cacheinfo", f"160000,{second_oid},deps/add")
        git("commit", "-qm", "head")
        result = self.analyze(git, root)
        added = self.file(result, "deps/add")
        removed = self.file(result, "deps/remove")
        self.assertEqual(("added", True, False), (added["pathChange"], added["baseEmpty"], added["headEmpty"]))
        self.assertEqual(("removed", False, True), (removed["pathChange"], removed["baseEmpty"], removed["headEmpty"]))

    def test_gitlink_bump_is_nonempty_on_both_sides(self):
        root, git = self.make_repo()
        child = root / "child-source"
        child.mkdir()
        git("-C", str(child), "init", "-q")
        self.write(child, "child.txt", "one\n")
        git("-C", str(child), "add", "-A")
        git("-C", str(child), "commit", "-qm", "one")
        first = git("-C", str(child), "rev-parse", "HEAD").stdout.strip()
        self.write(child, "child.txt", "two\n")
        git("-C", str(child), "add", "-A")
        git("-C", str(child), "commit", "-qm", "two")
        second = git("-C", str(child), "rev-parse", "HEAD").stdout.strip()
        self.write(root, "a.py", "x = 1\n")
        git("add", "a.py")
        git("update-index", "--add", "--cacheinfo", f"160000,{first},deps/lib")
        git("commit", "-qm", "base")
        self.write(root, "a.py", "x = 2\n")
        git("add", "a.py")
        git("update-index", "--cacheinfo", f"160000,{second},deps/lib")
        git("commit", "-qm", "bump")
        result = self.analyze(git, root)
        item = self.file(result, "deps/lib")
        self.assertEqual(("modified", False, False), (item["pathChange"], item["baseEmpty"], item["headEmpty"]))
        self.assertEqual((1, 1), (item["additions"], item["deletions"]))

    def test_crlf_form_feed_and_bom_whitespace_detection(self):
        root, git = self.make_repo()
        self.write(root, "crlf.txt", " \r\n\r\n")
        self.write(root, "ff.txt", "\x0c\n")
        self.write(root, "bom.txt", "\ufeff\n")
        self.commit(git, root)
        self.write(root, "crlf.txt", "real code\r\n")
        self.write(root, "ff.txt", "real code\n")
        self.write(root, "bom.txt", "\ufeffreal code\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        for path in ("crlf.txt", "ff.txt", "bom.txt"):
            item = self.file(result, path)
            self.assertEqual((True, False), (item["baseEmpty"], item["headEmpty"]), path)

    def test_oversized_whitespace_blob_counts_non_empty(self):
        root, git = self.make_repo()
        self.write(root, "big.txt", " \n" * 600_000)
        self.write(root, "small.txt", " \n" * 3)
        self.commit(git, root)
        with (root / "big.txt").open("a") as handle:
            handle.write("code\n")
        with (root / "small.txt").open("a") as handle:
            handle.write("code\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        big = self.file(result, "big.txt")
        small = self.file(result, "small.txt")
        self.assertEqual((False, False), (big["baseEmpty"], big["headEmpty"]))
        self.assertEqual((True, False), (small["baseEmpty"], small["headEmpty"]))

    def test_regular_to_symlink_typechange_statuses_with_real_git(self):
        root, git = self.make_repo()
        self.write(root, "target.txt", "target\n")
        self.write(root, "changing", "regular content\n")
        self.commit(git, root)
        (root / "changing").unlink()
        (root / "changing").symlink_to("target.txt")
        self.commit(git, root)
        result = self.analyze(git, root)
        entries = [item for item in result["files"] if item["path"] == "changing"]
        self.assertEqual(2, len(entries))
        removed = next(item for item in entries if item["status"] == "D")
        added = next(item for item in entries if item["status"] == "A")
        self.assertEqual("modified", removed["pathChange"])
        self.assertEqual("modified", added["pathChange"])
        self.assertFalse(removed["baseEmpty"])
        self.assertTrue(removed["headEmpty"])
        self.assertTrue(added["baseEmpty"])
        self.assertTrue(added["headEmpty"])

    def test_symlink_to_regular_typechange_statuses_with_real_git(self):
        root, git = self.make_repo()
        self.write(root, "target.txt", "target\n")
        (root / "changing").symlink_to("target.txt")
        self.commit(git, root)
        (root / "changing").unlink()
        self.write(root, "changing", "regular content\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        entries = [item for item in result["files"] if item["path"] == "changing"]
        self.assertEqual(2, len(entries))
        removed = next(item for item in entries if item["status"] == "D")
        added = next(item for item in entries if item["status"] == "A")
        self.assertEqual("modified", removed["pathChange"])
        self.assertEqual("modified", added["pathChange"])
        self.assertTrue(removed["baseEmpty"])
        self.assertTrue(removed["headEmpty"])
        self.assertTrue(added["baseEmpty"])
        self.assertFalse(added["headEmpty"])

    def test_empty_checks_batch_sizes_before_one_content_read(self):
        root, git = self.make_repo()
        self.write(root, "a.txt", "")
        self.write(root, "b.txt", "old content\n")
        self.write(root, "c.txt", "content to remove\n")
        self.commit(git, root)
        self.write(root, "a.txt", "print('added')\n")
        self.write(root, "b.txt", "new content\n")
        self.write(root, "c.txt", "  \n")
        self.commit(git, root)
        needed_base = git("rev-parse", "HEAD~1:a.txt").stdout.strip()
        unneeded_base = git("rev-parse", "HEAD~1:b.txt").stdout.strip()
        needed_head = git("rev-parse", "HEAD:c.txt").stdout.strip()
        calls = []

        def spy_runner(command, **kwargs):
            if "cat-file" in command:
                payload = kwargs.get("input", b"")
                if isinstance(payload, bytes):
                    payload = payload.decode()
                calls.append(("batch-check" if "--batch-check" in command else "batch" if "--batch" in command else "other", payload))
            return subprocess.run(command, **kwargs)

        result = self.analyze(git, root, runner=spy_runner)
        self.assertTrue(self.file(result, "a.txt")["baseEmpty"])
        self.assertTrue(self.file(result, "c.txt")["headEmpty"])
        check_index = next(index for index, item in enumerate(calls) if item[0] == "batch-check")
        read_index = next(index for index in range(check_index + 1, len(calls)) if calls[index][0] == "batch")
        load_reads = [set(item[1].split()) for item in calls[:check_index] if item[0] == "batch"]
        check_specs = set(calls[check_index][1].split())
        read_specs = set(calls[read_index][1].split())
        self.assertIn(needed_base, check_specs)
        self.assertIn(needed_head, check_specs)
        self.assertIn(needed_base, read_specs)
        self.assertNotIn(needed_head, read_specs)
        self.assertTrue(any(needed_head in specs for specs in load_reads))
        self.assertNotIn(unneeded_base, read_specs)

    def test_missing_blob_raises_unavailable_with_fake_runner(self):
        root, git = self.make_repo()
        self.write(root, "a.py", "x = 1\n")
        self.commit(git, root)
        self.write(root, "a.py", "x = 2\n")
        self.commit(git, root)
        base = git("rev-parse", "HEAD~1").stdout.strip()
        head = git("rev-parse", "HEAD").stdout.strip()

        def fake_runner(command, **kwargs):
            if "--batch" in command:
                specs = kwargs["input"].decode().splitlines()
                payload = b"".join(spec.encode() + b" missing\n" for spec in specs)
                return subprocess.CompletedProcess(command, 0, stdout=payload, stderr=b"")
            return subprocess.run(command, **kwargs)

        with self.assertRaisesRegex(self.m.CodeStatsUnavailable, r"missing blob "):
            self.m.analyze(root, base, head, runner=fake_runner)

    def test_malformed_batch_output_raises_unavailable(self):
        def fake_runner(command, **_kwargs):
            return subprocess.CompletedProcess(command, 0, stdout=b"malformed", stderr=b"")

        with self.assertRaisesRegex(self.m.CodeStatsUnavailable, "cat-file batch output"):
            self.m._batch_contents(Path("."), ["HEAD:a.py"], runner=fake_runner)

    def test_newline_in_python_path_analyzes_as_text_without_batch_injection(self):
        root, git = self.make_repo()
        path = "new\nline.py"
        self.write(root, path, "alpha_long_variable=compute_alpha_value(input_data)\n")
        self.commit(git, root)
        self.write(root, path, "    alpha_long_variable=compute_alpha_value(input_data)\n")
        self.commit(git, root)
        base = git("rev-parse", "HEAD~1").stdout.strip()
        head = git("rev-parse", "HEAD").stdout.strip()
        batch_inputs = []

        def spy_runner(command, **kwargs):
            if "--batch" in command:
                batch_inputs.append(kwargs.get("input", b""))
            return subprocess.run(command, **kwargs)

        result = self.analyze(git, root, runner=spy_runner)
        item = self.file(result, path)
        self.assertEqual("path contains a newline", item["parseError"])
        self.assertIsNone(item["functions"])
        self.assertEqual((1, 1), (item["additions"], item["deletions"]))
        self.assertEqual((1, 1), (item["movedAdded"], item["movedRemoved"]))
        batch_text = b"".join(batch_inputs).decode()
        self.assertNotIn("HEAD:", batch_text)
        self.assertNotIn(path, batch_text)
        self.assertTrue(all(re.fullmatch(r"[0-9a-f]{40}", line) for line in batch_text.splitlines()))

    def test_resolve_revision_uses_verify_end_of_options_and_disables_replace_objects(self):
        calls = []

        def fake_runner(command, **kwargs):
            calls.append((command, kwargs))
            return subprocess.CompletedProcess(command, 0, stdout=b"abc123\n", stderr=b"")

        self.assertEqual("abc123", self.m.resolve_revision(Path("."), "HEAD", runner=fake_runner))
        command, kwargs = calls[0]
        self.assertIn("--verify", command)
        self.assertIn("--end-of-options", command)
        self.assertIn("HEAD^{commit}", command)
        self.assertEqual("1", kwargs["env"]["GIT_NO_REPLACE_OBJECTS"])

    def test_diff_size_guard(self):
        root, git = self.make_repo()
        self.write(root, "a.py", "x = 1\n")
        self.commit(git, root)
        self.write(root, "a.py", "x = 2\n")
        self.commit(git, root)
        base = git("rev-parse", "HEAD~1").stdout.strip()
        head = git("rev-parse", "HEAD").stdout.strip()
        fake = self.m.FileDiff(path="big.py", old_path="big.py", status="M")
        fake.added.update(range(1, 25002))
        fake.removed.update(range(1, 25001))
        with (
            mock.patch.object(self.m, "parse_diff", return_value=[fake]),
            mock.patch.object(self.m, "populate_empty_states", side_effect=AssertionError("empty states populated")),
            mock.patch.object(self.m, "load_file_contents", side_effect=AssertionError("contents loaded")),
        ):
            with self.assertRaisesRegex(
                self.m.CodeStatsUnavailable,
                r"diff too large for move analysis \(50001 changed lines\)",
            ):
                self.m.analyze(root, base, head)

    def test_function_local_import_names_stay_exact(self):
        old = (
            "def patch_session(monkeypatch):\n"
            "    from app import executor\n"
            "    monkeypatch.setattr(executor, 'session', object())\n"
        )
        new = (
            "def patch_session(monkeypatch):\n"
            "    from app import executor_session\n"
            "    monkeypatch.setattr(executor_session, 'session', object())\n"
        )
        self.assertNotEqual(self.renamed_key(old), self.renamed_key(new))

        def call_key(source):
            tree = self.m.cst.parse_module(source)
            resolver = self.m.CstResolver(tree)
            statement = tree.body[0].body.body[-1]
            return self.m.serialize_cst_key(statement, normalize=True, rename=True, resolver=resolver)

        self.assertNotEqual(call_key(old), call_key(new))

    def test_function_local_import_names_stay_exact_in_closures(self):
        old = (
            "def patch_session(monkeypatch):\n"
            "    from app import executor\n"
            "    def nested(items):\n"
            "        return [executor.run(item) for item in items]\n"
            "    return nested\n"
        )
        new = old.replace("executor", "executor_session")
        self.assertNotEqual(self.renamed_key(old), self.renamed_key(new))

    def test_loose_pass_pairs_global_turned_into_parameter(self):
        root, git = self.make_repo()
        old = """def build_response_payload():
    alpha_result = calculate_alpha_response(shared_input) + 1000
    beta_result = calculate_beta_response(alpha_result) + 2000
    gamma_result = calculate_gamma_response(beta_result) + 3000
    timeout_microseconds = _HUMAN_INPUT_WAIT_SECONDS * 1000000
    payload = build_final_response_payload(timeout_microseconds, _HUMAN_INPUT_WAIT_SECONDS)
    return finalize_response_payload(alpha_result, beta_result, gamma_result, payload)
"""
        new = """class Builder:
    def build_response_payload(self, wait_seconds):
        alpha_result = calculate_alpha_response(shared_input) + 1000
        beta_result = calculate_beta_response(alpha_result) + 2000
        gamma_result = calculate_gamma_response(beta_result) + 3000
        timeout_microseconds = wait_seconds * 1000000
        payload = build_final_response_payload(timeout_microseconds, wait_seconds)
        return finalize_response_payload(alpha_result, beta_result, gamma_result, payload)
"""
        self.write(root, "a.py", old)
        self.write(root, "b.py", "")
        self.commit(git, root)
        self.write(root, "a.py", "")
        self.write(root, "b.py", new)
        self.commit(git, root)
        result = self.analyze(git, root)
        new_file = self.file(result, "b.py")
        self.assertEqual(
            [{"from": "a.py::build_response_payload", "to": "Builder.build_response_payload"}],
            new_file["functions"]["moved"],
        )
        self.assertEqual(4, new_file["movedAdded"])
        self.assertEqual(8, new_file["additions"])
        self.assertFalse(any(move["tier"] == "loose" for move in result["moves"]))

    def test_loose_pass_pairs_switch_to_existing_helper(self):
        root, git = self.make_repo()

        def function(helper, as_method=False):
            body = f"""    alpha_result = calculate_alpha_response(shared_input) + 1000
    beta_result = calculate_beta_response(alpha_result) + 2000
    gamma_result = calculate_gamma_response(beta_result) + 3000
    first_payload = {helper}(alpha_result, beta_result, \"first\")
    second_payload = {helper}(gamma_result, first_payload, \"second\")
    third_payload = {helper}(second_payload, gamma_result, \"third\")
    return finalize_response_payload(alpha_result, beta_result, gamma_result, third_payload)
"""
            if not as_method:
                return "def build_response_payload():\n" + body
            method_body = "\n".join("    " + line for line in body.splitlines()) + "\n"
            return "class Builder:\n    def build_response_payload(self):\n" + method_body

        self.write(root, "a.py", function("_result"))
        self.write(root, "b.py", "")
        self.write(root, "helpers.py", "def tool_result(*args):\n    return args\n")
        self.commit(git, root)
        self.write(root, "a.py", "")
        self.write(root, "b.py", function("tool_result", as_method=True))
        self.commit(git, root)
        result = self.analyze(git, root)
        new_file = self.file(result, "b.py")
        self.assertEqual(
            [{"from": "a.py::build_response_payload", "to": "Builder.build_response_payload"}],
            new_file["functions"]["moved"],
        )
        self.assertEqual(4, new_file["movedAdded"])
        self.assertEqual(9, new_file["additions"])

    def test_open_mode_with_later_positional_argument_stays_exact(self):
        self.assertNotEqual(
            self.normalized_key("result = open(path, 'r', 1)\n"),
            self.normalized_key("result = open(path, 1)\n"),
        )
        self.assertEqual(
            self.normalized_key("result = open(path, 'r')\n"),
            self.normalized_key("result = open(path)\n"),
        )

    def test_pep695_generic_function_and_method_locals_match(self):
        root, git = self.make_repo()
        old = """def standalone[T](value):
    alpha_result = value + 1000
    return alpha_result * 2

class Container[T]:
    def method(self, value):
        gamma_result = value + 2000
        return gamma_result * 3

type Alias[T] = list[T]
"""
        new = """def standalone[T](value):
    beta_result = value + 1000
    return beta_result * 2

class Container[T]:
    def method(self, value):
        delta_result = value + 2000
        return delta_result * 3

type Alias[T] = list[T]
"""
        self.write(root, "a.py", old)
        self.write(root, "b.py", "")
        self.commit(git, root)
        self.write(root, "a.py", "")
        self.write(root, "b.py", new)
        self.commit(git, root)
        result = self.analyze(git, root)
        new_file = self.file(result, "b.py")
        self.assertIsNone(new_file["parseError"])
        self.assertGreater(new_file["movedAdded"], 0)
        self.assertIn(
            {"from": "a.py::standalone", "to": "standalone"},
            new_file["functions"]["moved"],
        )
        self.assertIn(
            {"from": "a.py::Container.method", "to": "Container.method"},
            new_file["functions"]["moved"],
        )
        self.assertEqual(
            self.renamed_key("def f[T](value):\n    alpha = value\n    return alpha\n"),
            self.renamed_key("def f[T](value):\n    beta = value\n    return beta\n"),
        )
        self.assertEqual(
            self.renamed_key("class C[T]:\n    def f(self, value):\n        alpha = value\n        return alpha\n"),
            self.renamed_key("class C[T]:\n    def f(self, value):\n        beta = value\n        return beta\n"),
        )
        self.assertEqual(
            self.renamed_key("type Alias[T] = list[T]\n"),
            self.renamed_key("type Alias[U] = list[U]\n"),
        )

    def test_attribute_and_subscript_loop_targets_do_not_bind_objects(self):
        def keyed(target, object_name):
            source = f"""def iterate(items):
    global {object_name}
    for {target} in items:
        pass
"""
            return self.renamed_key(source)

        self.assertNotEqual(keyed("config.attr", "config"), keyed("settings.attr", "settings"))
        self.assertNotEqual(keyed("config['key']", "config"), keyed("settings['key']", "settings"))

        def comprehension_keyed(target, object_name):
            source = f"""def iterate(items):
    global {object_name}
    return [item for {target} in items]
"""
            return self.renamed_key(source)

        self.assertNotEqual(
            comprehension_keyed("config.attr", "config"),
            comprehension_keyed("settings.attr", "settings"),
        )
        self.assertNotEqual(
            comprehension_keyed("config['key']", "config"),
            comprehension_keyed("settings['key']", "settings"),
        )

    def test_builtin_and_typing_rewrites_respect_bindings(self):
        final_key = self.final_key

        own_open = "def open(*args):\n    pass\n"
        self.assertNotEqual(
            final_key(own_open + "result = open(path, 'r')\n"),
            final_key(own_open + "result = open(path)\n"),
        )
        global_open = "def assign_open():\n    global open\n    open = lambda *args: None\n"
        self.assertNotEqual(
            final_key(global_open + "result = open(path, 'r')\n"),
            final_key(global_open + "result = open(path)\n"),
        )
        self.assertNotEqual(
            final_key("from other import List\nvalue = List[int]\n"),
            final_key("from other import List\nvalue = list[int]\n"),
        )
        self.assertEqual(
            final_key("from typing import List\nvalue = List[int]\n"),
            final_key("from typing import List\nvalue = list[int]\n"),
        )
        self.assertEqual(
            final_key("from typing_extensions import List\nvalue = List[int]\n"),
            final_key("from typing_extensions import List\nvalue = list[int]\n"),
        )

    def test_bare_lru_cache_requires_functools_import(self):
        function_key = self.final_key

        imported = "from functools import lru_cache\n"
        self.assertEqual(
            function_key(imported + "@lru_cache()\ndef cached(value):\n    return value\n"),
            function_key(imported + "@lru_cache\ndef cached(value):\n    return value\n"),
        )
        self.assertNotEqual(
            function_key("@lru_cache()\ndef cached(value):\n    return value\n"),
            function_key("@lru_cache\ndef cached(value):\n    return value\n"),
        )

    def test_super_with_non_receiver_object_does_not_normalize(self):
        self.assertNotEqual(
            self.normalized_key("result = super(Other, instance).finish()\n"),
            self.normalized_key("result = super().finish()\n"),
        )

    def test_many_old_names_to_one_new_name_rename_is_dropped(self):
        rename_map, output = self.m.sanitize_renames(
            [
                self.m.RenameRelation("alpha", "shared", "definition"),
                self.m.RenameRelation("beta", "shared", "definition"),
            ],
            self.m.BySide(old=set(), new=set()),
        )
        self.assertEqual({}, rename_map)
        self.assertEqual([], output)

    def test_non_utf8_python_falls_back_with_parse_error(self):
        root, git = self.make_repo()
        target = root / "bad.py"
        target.write_bytes(b"value = 0\n")
        self.commit(git, root)
        target.write_bytes(b"value = \xff\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertTrue(self.file(result, "bad.py")["parseError"])

    def test_empty_and_formfeed_python_do_not_crash(self):
        for label, content in [("empty", b""), ("formfeed", b"value = 1\n\x0cother = 2\n")]:
            with self.subTest(label=label):
                root, git = self.make_repo()
                target = root / f"{label}.py"
                target.write_bytes(b"value = 0\n")
                self.commit(git, root)
                target.write_bytes(content)
                self.commit(git, root)
                result = self.analyze(git, root)
                self.assertIsNone(self.file(result, f"{label}.py")["parseError"])

    def test_deeply_nested_expression_falls_back_with_parse_error(self):
        root, git = self.make_repo()
        self.write(root, "deep.py", "value = 0\n")
        self.commit(git, root)
        self.write(root, "deep.py", "value = 1" + "+1" * 500 + "\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertIn("recursion", self.file(result, "deep.py")["parseError"].lower())

    def test_matching_recursion_error_becomes_clean_unavailable(self):
        root, git = self.make_repo()
        self.write(root, "simple.py", "value = 0\n")
        self.commit(git, root)
        self.write(root, "simple.py", "value = 1\n")
        self.commit(git, root)
        with mock.patch.object(self.m, "match_elements", side_effect=RecursionError):
            with self.assertRaises(self.m.CodeStatsUnavailable) as raised:
                self.analyze(git, root)
        self.assertEqual("analysis failed: RecursionError", str(raised.exception))
        with mock.patch.object(self.m, "load_file_contents", side_effect=MemoryError):
            with self.assertRaises(self.m.CodeStatsUnavailable) as raised:
                self.analyze(git, root)
        self.assertEqual("analysis failed: MemoryError", str(raised.exception))


    def test_empty_memory_error_degrades_one_python_file(self):
        root, git = self.make_repo()
        self.write(root, "a.py", "X = 1\n")
        self.commit(git, root)
        self.write(root, "a.py", "X = 2\n")
        self.write(root, "b.txt", "hello\n")
        self.commit(git, root)
        self.assertEqual("MemoryError", self.m.extraction_error_message(MemoryError()))
        with mock.patch.object(self.m, "parse_python_side", side_effect=MemoryError):
            result = self.analyze(git, root, extraction="serial")
        self.assertEqual("MemoryError", self.file(result, "a.py")["parseError"])

    def test_mode_only_change_with_diff_marker_in_path(self):
        root, git = self.make_repo()
        target = root / "x b" / "y.txt"
        target.parent.mkdir()
        target.write_text("value\n")
        self.commit(git, root)
        target.chmod(0o755)
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(["x b/y.txt"], [item["path"] for item in result["files"]])
        self.assertEqual(0, result["files"][0]["additions"])
        self.assertEqual(0, result["files"][0]["deletions"])

    def test_comprehension_targets_shadow_builtin_and_typing_names(self):
        self.assertNotEqual(
            self.normalized_key("def f():\n    return [open(p, 'r') for open in handlers]\n"),
            self.normalized_key("def f():\n    return [open(p) for open in handlers]\n"),
        )
        self.assertNotEqual(
            self.normalized_key("def f():\n    return [List[int] for List in classes]\n"),
            self.normalized_key("def f():\n    return [list[int] for List in classes]\n"),
        )
        self.assertEqual(
            self.normalized_key("def f():\n    return [x for x in open(p, 'r')]\n"),
            self.normalized_key("def f():\n    return [x for x in open(p)]\n"),
        )
        self.assertEqual(
            self.normalized_key("def f():\n    values = [x for open in handlers]\n    return open(p, 'r')\n"),
            self.normalized_key("def f():\n    values = [x for open in handlers]\n    return open(p)\n"),
        )

    def test_star_imports_block_or_allow_rewrites(self):
        final_key = self.final_key

        self.assertNotEqual(
            final_key("from other import *\nvalue = List[int]\n"),
            final_key("from other import *\nvalue = list[int]\n"),
        )
        self.assertNotEqual(
            final_key("from other import *\nvalue = open(path, 'r')\n"),
            final_key("from other import *\nvalue = open(path)\n"),
        )
        self.assertEqual(
            final_key("from typing import *\nvalue = List[int]\n"),
            final_key("from typing import *\nvalue = list[int]\n"),
        )

    def test_dotted_forms_require_correctly_imported_base(self):
        final_key = self.final_key

        self.assertNotEqual(
            final_key("import other as typing\nvalue = typing.List[int]\n"),
            final_key("import other as typing\nvalue = list[int]\n"),
        )
        self.assertEqual(
            final_key("import typing\nvalue = typing.List[int]\n"),
            final_key("import typing\nvalue = list[int]\n"),
        )
        self.assertNotEqual(
            self.normalized_key("def f(typing):\n    value = typing.Optional[int]\n"),
            self.normalized_key("def f(typing):\n    value = int | None\n"),
        )
        self.assertEqual(
            final_key("import datetime\nvalue = datetime.timezone.utc\n"),
            final_key("import datetime\nvalue = UTC\n"),
        )
        self.assertNotEqual(
            final_key("import other as datetime\nvalue = datetime.timezone.utc\n"),
            final_key("import other as datetime\nvalue = UTC\n"),
        )

    def test_class_attribute_does_not_block_builtin_rewrite_in_method(self):
        old = "class C:\n    open = factory\n    def m(self):\n        return open(p, 'r')\n"
        new = "class C:\n    open = factory\n    def m(self):\n        return open(p)\n"
        self.assertEqual(self.normalized_key(old), self.normalized_key(new))

    def test_added_file_has_null_old_path(self):
        root, git = self.make_repo()
        self.write(root, "base.txt", "base\n")
        self.commit(git, root)
        self.write(root, "added.py", "")
        self.commit(git, root)
        result = self.analyze(git, root)
        added = self.file(result, "added.py")
        self.assertEqual("A", added["status"])
        self.assertIsNone(added["oldPath"])

    def test_nested_inner_receiver_assignment_is_not_rename_evidence(self):
        root, git = self.make_repo()

        def content(attribute):
            return (
                "class Client:\n"
                "    def outer(self):\n"
                "        def inner(self):\n"
                f"            self.{attribute} = build_remote_client_with_longer_name()\n"
                "        return inner\n"
            )

        self.write(root, "client.py", content("_client"))
        self.commit(git, root)
        self.write(root, "client.py", content("client"))
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual([], result["renames"])

    def test_genexpr_walrus_binds_in_enclosing_scope(self):
        old = (
            "def f(items):\n"
            "    values = list((y := f(x) for x in items))\n"
            "    return y\n"
        )
        new = (
            "def f(items):\n"
            "    values = list((z := f(x) for x in items))\n"
            "    return z\n"
        )
        self.assertEqual(self.renamed_key(old), self.renamed_key(new))

        def overlapping_target_and_walrus(name):
            return (
                "def f(items):\n"
                f"    first = [z for {name} in items]\n"
                f"    values = list(({name} := f(z) for z in items))\n"
                f"    return {name}\n"
            )

        self.assertEqual(
            self.renamed_key(overlapping_target_and_walrus("x")),
            self.renamed_key(overlapping_target_and_walrus("q")),
        )

    def test_git_timeout_becomes_clean_unavailable(self):
        def fake_runner(command, **_kwargs):
            raise subprocess.TimeoutExpired(command, 1)

        with self.assertRaises(self.m.CodeStatsUnavailable) as raised:
            self.m.analyze(Path("."), "base", "head", runner=fake_runner)
        self.assertEqual("git failed: TimeoutExpired", str(raised.exception))

    def test_parameter_return_and_field_annotation_changes_are_real_changes(self):
        cases = [
            (
                "def convert(value: int):\n    first_result = transform_input_value(value) + 1000\n    second_result = finalize_output_value(first_result) + 2000\n    return [second_result]\n",
                "def convert(value: str):\n    first_result = transform_input_value(value) + 1000\n    second_result = finalize_output_value(first_result) + 2000\n    return [second_result]\n",
            ),
            (
                "def convert(value):\n    first_result = transform_input_value(value) + 1000\n    second_result = finalize_output_value(first_result) + 2000\n    return [second_result]\n",
                "def convert(value: str):\n    first_result = transform_input_value(value) + 1000\n    second_result = finalize_output_value(first_result) + 2000\n    return [second_result]\n",
            ),
            (
                "def convert(value):\n    first_result = transform_input_value(value) + 1000\n    second_result = finalize_output_value(first_result) + 2000\n    return [second_result]\n",
                "def convert(value) -> list[str]:\n    first_result = transform_input_value(value) + 1000\n    second_result = finalize_output_value(first_result) + 2000\n    return [second_result]\n",
            ),
        ]
        for old, new in cases:
            with self.subTest(new=new):
                result = self.cross_file_analysis(old, new)
                self.assertFalse(self.added_line_is_moved(result, "new.py", 1))
                self.assertTrue(self.added_line_is_moved(result, "new.py", 2))
                self.assertTrue(self.added_line_is_moved(result, "new.py", 3))

    def test_schema_field_annotation_change_is_a_real_change(self):
        old = "class RowWithVeryLongName(SQLAlchemyModelBaseClass):\n    value: Mapped[str | None] = mapped_column(String)\n"
        new = "class RowWithVeryLongName(SQLAlchemyModelBaseClass):\n    value: Mapped[str] = mapped_column(String)\n"
        result = self.cross_file_analysis(old, new)
        self.assertTrue(self.added_line_is_moved(result, "new.py", 1))
        self.assertFalse(self.added_line_is_moved(result, "new.py", 2))

    def test_annotation_spelling_equivalences_still_move(self):
        cases = [
            (
                "from typing import Optional\n\ndef convert(value: Optional[int]):\n    return [str(value)]\n",
                "from typing import Optional\n\ndef convert(value: int | None):\n    return [str(value)]\n",
                3,
            ),
            (
                "def convert(value: \"Node\"):\n    return value\n",
                "def convert(value: Node):\n    return value\n",
                2,
            ),
            (
                "import typing\n\nclass Row:\n    values: typing.List[int]\n",
                "import typing\n\nclass Row:\n    values: list[int]\n",
                4,
            ),
            (
                "import typing\n\nclass Row:\n    values: \"typing.List[int]\"\n",
                "import typing\n\nclass Row:\n    values: list[int]\n",
                4,
            ),
        ]
        for old, new, header_line in cases:
            with self.subTest(new=new):
                result = self.cross_file_analysis(old, new)
                self.assertTrue(self.added_line_is_moved(result, "new.py", header_line))

    def test_function_body_annotation_change_still_moves(self):
        old = "def convert(value):\n    text: int = value\n    return [text]\n"
        new = "def convert(value):\n    text: str = value\n    return [text]\n"
        result = self.cross_file_analysis(old, new)
        self.assertTrue(self.added_line_is_moved(result, "new.py", 1))
        self.assertTrue(self.added_line_is_moved(result, "new.py", 2))
        self.assertTrue(self.added_line_is_moved(result, "new.py", 3))

    def test_symlink_lifecycle_is_reported_without_counted_lines(self):
        root, git = self.make_repo()
        (root / "target.txt").write_text("payload\n")
        self.commit(git, root)

        (root / "link").symlink_to("target.txt")
        self.commit(git, root)
        added = self.analyze(git, root)
        added_file = self.file(added, "link")
        self.assertEqual((0, 0), (added_file["additions"], added_file["deletions"]))
        self.assertEqual(
            [{"path": "link", "change": "added", "oldTarget": None, "newTarget": "target.txt"}],
            added["symlinks"],
        )

        (root / "link").unlink()
        (root / "link").symlink_to("other.txt")
        self.commit(git, root)
        retargeted = self.analyze(git, root)
        retargeted_file = self.file(retargeted, "link")
        self.assertEqual((0, 0), (retargeted_file["additions"], retargeted_file["deletions"]))
        self.assertEqual(
            [{"path": "link", "change": "retargeted", "oldTarget": "target.txt", "newTarget": "other.txt"}],
            retargeted["symlinks"],
        )

        (root / "link").unlink()
        self.commit(git, root)
        removed = self.analyze(git, root)
        removed_file = self.file(removed, "link")
        self.assertEqual((0, 0), (removed_file["additions"], removed_file["deletions"]))
        self.assertEqual(
            [{"path": "link", "change": "removed", "oldTarget": "other.txt", "newTarget": None}],
            removed["symlinks"],
        )


    def test_header_path_preserves_trailing_spaces_before_git_tab(self):
        self.assertEqual("name  ", self.m._header_path("a/name  \t", "a/"))
        self.assertEqual("name  ", self.m._header_path("a/name  ", "a/"))

    def test_pure_symlink_rename_uses_raw_diff_modes(self):
        root, git = self.make_repo()
        self.write(root, "target.py", "X = 1\n")
        os.symlink("target.py", root / "link_a.py")
        self.commit(git, root)
        os.rename(root / "link_a.py", root / "link_b.py")
        self.commit(git, root)
        result = self.analyze(git, root)
        entry = self.file(result, "link_b.py")
        self.assertEqual("R", entry["status"])
        self.assertFalse(entry["python"])
        self.assertEqual((0, 0), (entry["additions"], entry["deletions"]))
        self.assertEqual([], result["symlinks"])

    def test_python_named_symlink_is_not_parsed_as_python(self):
        root, git = self.make_repo()
        (root / "target.py").write_text("print('target')\n")
        self.commit(git, root)
        (root / "link.py").symlink_to("target.py")
        self.commit(git, root)
        result = self.analyze(git, root)
        entry = self.file(result, "link.py")
        self.assertFalse(entry["python"])
        self.assertIsNone(entry["parseError"])
        self.assertEqual((0, 0), (entry["additions"], entry["deletions"]))

    def test_symlink_typechanges_count_only_the_regular_file_side(self):
        root, git = self.make_repo()
        (root / "target.txt").write_text("payload\n")
        (root / "link").symlink_to("target.txt")
        self.commit(git, root)

        (root / "link").unlink()
        (root / "link").write_text("regular\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        entries = [item for item in result["files"] if item["path"] == "link"]
        self.assertEqual(2, len(entries))
        regular = next(item for item in entries if item["status"] == "A")
        symlink = next(item for item in entries if item["status"] == "D")
        self.assertEqual((1, 0), (regular["additions"], regular["deletions"]))
        self.assertEqual((0, 0), (symlink["additions"], symlink["deletions"]))
        self.assertEqual(
            [{"path": "link", "change": "removed", "oldTarget": "target.txt", "newTarget": None}],
            result["symlinks"],
        )

        (root / "link").unlink()
        (root / "link").symlink_to("target.txt")
        self.commit(git, root)
        result = self.analyze(git, root)
        entries = [item for item in result["files"] if item["path"] == "link"]
        regular = next(item for item in entries if item["status"] == "D")
        symlink = next(item for item in entries if item["status"] == "A")
        self.assertEqual((0, 1), (regular["additions"], regular["deletions"]))
        self.assertEqual((0, 0), (symlink["additions"], symlink["deletions"]))
        self.assertEqual(
            [{"path": "link", "change": "added", "oldTarget": None, "newTarget": "target.txt"}],
            result["symlinks"],
        )

    def test_forced_pool_and_serial_extraction_are_identical(self):
        root, git = self.make_repo()
        self.write(root, "a.py", "def first_function(input_value):\n    result = input_value + 12345\n    return result\n")
        self.commit(git, root)
        self.write(root, "a.py", "def first_function(input_value):\n    result = input_value + 12346\n    return result\n")
        self.commit(git, root)
        with tempfile.TemporaryDirectory() as index_dir:
            kwargs = {"index_dir": Path(index_dir)}
            serial = self.analyze(git, root, extraction="serial", **kwargs)
            pooled = self.analyze(git, root, extraction="pool", **kwargs)
        self.assertEqual(serial, pooled)

    def test_broken_extraction_pool_falls_back_to_serial(self):
        root, git = self.make_repo()
        self.write(root, "a.py", "def first_function(input_value):\n    return input_value + 12345\n")
        self.commit(git, root)
        self.write(root, "a.py", "def first_function(input_value):\n    return input_value + 12346\n")
        self.commit(git, root)

        class BrokenExecutor:
            def __init__(self, *args, **kwargs):
                raise OSError("pool unavailable")

        with mock.patch.object(self.m, "ProcessPoolExecutor", BrokenExecutor):
            result = self.analyze(git, root, extraction="pool")
        self.assertIsNone(self.file(result, "a.py")["parseError"])

    def copy_block(self):
        return (
            "def useful_function_alpha(primary_input_value, secondary_input_value):\n"
            "    calculated_total_value = primary_input_value + secondary_input_value + 12345\n"
            "    multiplied_result_value = calculated_total_value * 98765\n"
            "    combined_result_value = multiplied_result_value + calculated_total_value\n"
            "    return combined_result_value\n"
        )

    def analyze_with_index(self, git, root, index_dir):
        return self.analyze(git, root, index_dir=Path(index_dir), extraction="serial")

    def test_unchanged_source_copy_is_duplicated(self):
        root, git = self.make_repo()
        block = self.copy_block()
        self.write(root, "source.py", block)
        self.write(root, "copy.py", "")
        self.commit(git, root)
        self.write(root, "copy.py", block)
        self.commit(git, root)
        with tempfile.TemporaryDirectory() as index_dir:
            result = self.analyze_with_index(git, root, index_dir)
        copied = self.file(result, "copy.py")
        self.assertEqual(5, copied["duplicatedAdded"])
        self.assertEqual(1, len(result["duplicates"]))
        duplicate = result["duplicates"][0]
        self.assertEqual(("copy.py", 1, 5), (duplicate["range"]["path"], duplicate["range"]["start"], duplicate["range"]["end"]))
        self.assertEqual("source.py", duplicate["source"]["path"])

    def test_second_copy_added_in_one_pr_is_duplicated(self):
        root, git = self.make_repo()
        self.write(root, "a.py", "")
        self.write(root, "b.py", "")
        self.commit(git, root)
        block = self.copy_block()
        self.write(root, "a.py", block)
        self.write(root, "b.py", block)
        self.commit(git, root)
        with tempfile.TemporaryDirectory() as index_dir:
            result = self.analyze_with_index(git, root, index_dir)
        self.assertEqual(0, self.file(result, "a.py")["duplicatedAdded"])
        self.assertEqual(5, self.file(result, "b.py")["duplicatedAdded"])

    def test_copy_of_moved_code_is_duplicated_but_move_is_not(self):
        root, git = self.make_repo()
        block = self.copy_block()
        self.write(root, "old.py", block)
        self.write(root, "moved.py", "")
        self.write(root, "zz_copy.py", "")
        self.commit(git, root)
        self.write(root, "old.py", "")
        self.write(root, "moved.py", block)
        self.write(root, "zz_copy.py", block)
        self.commit(git, root)
        with tempfile.TemporaryDirectory() as index_dir:
            result = self.analyze_with_index(git, root, index_dir)
        self.assertGreater(self.file(result, "moved.py")["movedAdded"], 0)
        self.assertEqual(0, self.file(result, "moved.py")["duplicatedAdded"])
        self.assertGreater(self.file(result, "zz_copy.py")["duplicatedAdded"], 0)

    def test_short_or_light_copies_are_not_duplicated(self):
        root, git = self.make_repo()
        light = "first_small_value = 1\nsecond_small_value = 2\nthird_small_value = 3\nfourth_small_value = 4\n"
        self.write(root, "source.py", light)
        self.write(root, "copy.py", "")
        self.commit(git, root)
        self.write(root, "copy.py", light)
        self.commit(git, root)
        with tempfile.TemporaryDirectory() as index_dir:
            result = self.analyze_with_index(git, root, index_dir)
        self.assertEqual(0, self.file(result, "copy.py")["duplicatedAdded"])

    def test_wrapping_trailing_comma_and_quote_style_still_duplicate(self):
        source = (
            "def source_result_value():\n"
            "    result = build_combined_result(\n"
            "        first_long_argument,\n"
            "        second_long_argument,\n"
            "    )\n"
            "    text_value = 'quoted payload value'\n"
            "    final_value = result + len(text_value) + 12345\n"
            "    return final_value\n"
        )
        copy = (
            "def copied_result_value():\n"
            "    result = build_combined_result(first_long_argument, second_long_argument)\n"
            "    text_value = \"quoted payload value\"\n"
            "    final_value = result + len(text_value) + 12345\n"
            "    return final_value\n"
        )
        root, git = self.make_repo()
        self.write(root, "source.py", source)
        self.write(root, "copy.py", "")
        self.commit(git, root)
        self.write(root, "copy.py", copy)
        self.commit(git, root)
        with tempfile.TemporaryDirectory() as index_dir:
            result = self.analyze_with_index(git, root, index_dir)
        self.assertEqual(4, self.file(result, "copy.py")["duplicatedAdded"])


    def test_import_only_python_module_has_no_text_fallback_units(self):
        reexport = (
            "from .models import (\n"
            "    CustomerAccountRepository,\n"
            "    CustomerInvoiceRepository,\n"
            "    CustomerPaymentRepository,\n"
            "    CustomerShipmentRepository,\n"
            "    CustomerSubscriptionRepository,\n"
            ")\n"
        )
        self.assertEqual([], self.m.python_logical_units(reexport))
        self.assertEqual(0, len(self.m.blob_index_for_text(reexport, True).unit_hashes))
        root, git = self.make_repo()
        self.write(root, "pkg_a/__init__.py", reexport)
        self.write(root, "pkg_a/models.py", "X = 1\n")
        self.commit(git, root)
        self.write(root, "pkg_b/__init__.py", reexport)
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(0, self.file(result, "pkg_b/__init__.py")["duplicatedAdded"])

    def test_rename_markers_do_not_break_values_already_using_new_name(self):
        old_a = 'def compute(x):\n    return x * 2\n\n\ndef process(records):\n    total = 0\n    for record in records:\n        total += record.value * record.weight_factor\n        print("processed record", record.identifier, record.value)\n    return total\n'
        new_a = 'def compute(value):\n    return value * 2\n'
        new_b = 'def process(items):\n    accumulated = 0\n    for item in items:\n        accumulated += item.value * item.weight_factor\n        print("processed record", item.identifier, item.value)\n    return accumulated\n'
        root, git = self.make_repo()
        self.write(root, "a.py", old_a)
        self.commit(git, root)
        self.write(root, "a.py", new_a)
        self.write(root, "b.py", new_b)
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(6, self.file(result, "b.py")["movedAdded"])

    def test_match_capture_names_are_renamable(self):
        old_src = 'def classify(event_payload):\n    match event_payload:\n        case {"kind": "order", "identifier": order_identifier, "amount": order_amount}:\n            record_order_event(order_identifier, order_amount, source="webhook")\n            return order_identifier\n        case _:\n            return None\n'
        new_src = 'def classify(payload):\n    match payload:\n        case {"kind": "order", "identifier": identifier, "amount": amount}:\n            record_order_event(identifier, amount, source="webhook")\n            return identifier\n        case _:\n            return None\n'
        root, git = self.make_repo()
        self.write(root, "a.py", old_src)
        self.commit(git, root)
        self.write(root, "a.py", "")
        self.write(root, "b.py", new_src)
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(7, self.file(result, "b.py")["movedAdded"])

    def test_name_modernizations_match_in_renamed_tier(self):
        cases = [
            (
                'from typing import List\n\n\ndef summarize(records: List[int], limit_value: int) -> List[int]:\n    collected_values = [record * 2 for record in records if record > limit_value]\n    print("collected", len(collected_values), "values above", limit_value)\n    return sorted(collected_values)\n',
                'def summarize(entries: list[int], limit_value: int) -> list[int]:\n    accumulated = [entry * 2 for entry in entries if entry > limit_value]\n    print("collected", len(accumulated), "values above", limit_value)\n    return sorted(accumulated)\n', 4,
            ),
            (
                'def load(path_name):\n    try:\n        handle_object = open(path_name)\n        return handle_object.read()\n    except IOError as error_value:\n        log_failure("could not read configuration file", path_name, error_value)\n        return None\n',
                'def load(file_path):\n    try:\n        handle = open(file_path)\n        return handle.read()\n    except OSError as failure:\n        log_failure("could not read configuration file", file_path, failure)\n        return None\n', 7,
            ),
        ]
        for old_src, new_src, moved in cases:
            with self.subTest(moved=moved):
                root, git = self.make_repo()
                self.write(root, "a.py", old_src)
                self.commit(git, root)
                self.write(root, "a.py", "")
                self.write(root, "b.py", new_src)
                self.commit(git, root)
                result = self.analyze(git, root)
                self.assertEqual(moved, self.file(result, "b.py")["movedAdded"])

    def test_single_item_magic_trailing_commas_normalize_except_tuple_and_subscript(self):
        def units(source):
            return [unit.canonical for unit in self.m.python_logical_units(source)]

        self.assertEqual(units("result = compute(argument_one,\n)\n"), units("result = compute(argument_one)\n"))
        self.assertEqual(units("x = [argument_one,\n]\n"), units("x = [argument_one]\n"))
        self.assertEqual(units("def f(argument_one,\n):\n    pass\n"), units("def f(argument_one):\n    pass\n"))
        self.assertNotEqual(units("x = (a,)\n"), units("x = (a)\n"))
        self.assertNotEqual(units("x = a[1,]\n"), units("x = a[1]\n"))

    def test_submodule_pointer_bump_does_not_abort_analysis(self):
        sub_root, sub_git = self.make_repo()
        self.write(sub_root, "lib.txt", "one\n")
        sub_git("add", "-A")
        sub_git("commit", "-qm", "one")
        first = sub_git("rev-parse", "HEAD").stdout.strip()
        self.write(sub_root, "lib.txt", "two\n")
        sub_git("add", "-A")
        sub_git("commit", "-qm", "two")
        second = sub_git("rev-parse", "HEAD").stdout.strip()

        root, git = self.make_repo()
        self.write(root, "a.py", "def f():\n    return 1\n")
        git("add", "a.py")
        git("update-index", "--add", "--cacheinfo", f"160000,{first},vendor/lib")
        git("commit", "-qm", "base")
        self.write(root, "a.py", "def f():\n    return 2\n")
        git("add", "a.py")
        git("update-index", "--cacheinfo", f"160000,{second},vendor/lib")
        git("commit", "-qm", "bump")
        result = self.analyze(git, root)
        self.assertIsNone(result["duplicatesUnavailable"])
        self.assertEqual((1, 1), (self.file(result, "a.py")["additions"], self.file(result, "a.py")["deletions"]))
        self.assertEqual((1, 1), (self.file(result, "vendor/lib")["additions"], self.file(result, "vendor/lib")["deletions"]))

    def test_invalid_escape_literals_do_not_emit_syntax_warnings(self):
        source = 'import re\n\ndef pattern():\n    return re.compile("\\d+\\s*")\n'
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            self.m.parse_python_side(source, {4}, side="new", path="a.py", file_key="a.py")
        self.assertEqual([], [item for item in caught if issubclass(item.category, SyntaxWarning)])

    def test_typing_star_fallback_does_not_apply_to_attributes(self):
        prefix = "from typing import *\n"
        self.assertNotEqual(
            self.normalized_key(prefix + "x = registry.List[int]\n"),
            self.normalized_key(prefix + "x = list[int]\n"),
        )

    def test_text_file_duplicates(self):
        lines = "".join(f"common text payload with many meaningful words {index} repeated here\n" for index in range(5))
        root, git = self.make_repo()
        self.write(root, "source.txt", lines)
        self.write(root, "copy.txt", "")
        self.commit(git, root)
        self.write(root, "copy.txt", lines)
        self.commit(git, root)
        with tempfile.TemporaryDirectory() as index_dir:
            result = self.analyze_with_index(git, root, index_dir)
        self.assertEqual(5, self.file(result, "copy.txt")["duplicatedAdded"])

    def test_same_blob_can_have_python_and_text_index_entries(self):
        root, git = self.make_repo()
        payload = "alpha beta gamma\n"
        self.write(root, "same.py", payload)
        self.write(root, "same.txt", payload)
        self.commit(git, root)
        head = git("rev-parse", "HEAD").stdout.strip()
        with tempfile.TemporaryDirectory() as index_dir:
            corpus, unavailable = self.m.load_duplicate_corpus(root, head, [], Path(index_dir))
            self.assertIsNone(unavailable)
            kinds = {entry.path: entry.kind for entry in corpus}
            self.assertEqual("py", kinds["same.py"])
            self.assertEqual("txt", kinds["same.txt"])
            oid = git("rev-parse", "HEAD:same.py").stdout.strip()
            self.assertTrue((Path(index_dir) / oid[:2] / f"{oid}.py.pb").exists())
            self.assertTrue((Path(index_dir) / oid[:2] / f"{oid}.txt.pb").exists())

    def test_blob_index_protobuf_round_trip(self):
        data = self.m.blob_index_for_text(self.copy_block(), True)
        with tempfile.TemporaryDirectory() as index_dir:
            self.m.write_blob_index(Path(index_dir), "abcdef", "py", data)
            self.assertEqual(data, self.m.read_blob_index(Path(index_dir), "abcdef", "py"))

    def test_corrupt_and_wrong_format_index_files_are_recomputed(self):
        root, git = self.make_repo()
        block = self.copy_block()
        self.write(root, "source.py", block)
        self.write(root, "copy.py", "")
        self.commit(git, root)
        self.write(root, "copy.py", block)
        self.commit(git, root)
        self.m._BLOB_INDEX_CACHE.clear()
        with tempfile.TemporaryDirectory() as index_dir:
            first = self.analyze_with_index(git, root, index_dir)
            self.assertGreater(self.file(first, "copy.py")["duplicatedAdded"], 0)
            files = list(Path(index_dir).rglob("*.pb"))
            self.assertTrue(files)
            for path in files:
                path.write_bytes(b"corrupt")
            self.m._BLOB_INDEX_CACHE.clear()
            second = self.analyze_with_index(git, root, index_dir)
            self.assertGreater(self.file(second, "copy.py")["duplicatedAdded"], 0)
            for path in files:
                path.write_bytes(b"\x08\x63")
            self.m._BLOB_INDEX_CACHE.clear()
            third = self.analyze_with_index(git, root, index_dir)
            self.assertGreater(self.file(third, "copy.py")["duplicatedAdded"], 0)

    def test_binary_blobs_are_indexed_and_warm_run_reads_no_corpus_contents(self):
        root, git = self.make_repo()
        (root / "payload.bin").write_bytes(b"\x00\x01binary")
        self.write(root, "unchanged.py", self.copy_block())
        self.write(root, "changed.py", "print(1)\n")
        self.commit(git, root)
        self.write(root, "changed.py", self.copy_block())
        self.commit(git, root)
        with tempfile.TemporaryDirectory() as index_dir_value:
            index_dir = Path(index_dir_value)
            first = self.analyze(git, root, index_dir=index_dir)
            self.assertGreater(self.file(first, "changed.py")["duplicatedAdded"], 0)
            oid = git("hash-object", "payload.bin").stdout.strip()
            source_oid = git("hash-object", "unchanged.py").stdout.strip()
            binary_index = index_dir / oid[:2] / f"{oid}.txt.pb"
            self.assertTrue(binary_index.exists())
            self.m._BLOB_INDEX_CACHE.clear()
            batch_inputs = []
            real_run = subprocess.run

            def runner(command, **kwargs):
                if "--batch" in command:
                    value = kwargs.get("input") or ""
                    batch_inputs.append(value.decode() if isinstance(value, bytes) else value)
                return real_run(command, **kwargs)

            second = self.analyze(git, root, runner=runner, index_dir=index_dir)
            self.assertGreater(self.file(second, "changed.py")["duplicatedAdded"], 0)
            batch_text = "\n".join(batch_inputs)
            corpus_batch_text = "\n".join(batch_inputs[1:])
            self.assertNotIn(oid, batch_text)
            self.assertNotIn(source_oid, corpus_batch_text)
            self.assertTrue(batch_inputs)

    def test_missing_corpus_blob_sets_duplicates_unavailable(self):
        root, git = self.make_repo()
        self.write(root, "source.py", self.copy_block())
        self.write(root, "changed.py", "print(1)\n")
        self.commit(git, root)
        blob = git("hash-object", "source.py").stdout.strip()
        self.write(root, "changed.py", "print(2)\n")
        self.commit(git, root)
        object_path = root / ".git" / "objects" / blob[:2] / blob[2:]
        was_loose = object_path.exists()
        if was_loose:
            object_path.unlink()
        with tempfile.TemporaryDirectory() as index_dir:
            result = self.analyze_with_index(git, root, index_dir)
        if not was_loose:
            self.skipTest("blob was not loose")
        self.assertIsNotNone(result["duplicatesUnavailable"])
        self.assertIn("partial clone", result["duplicatesUnavailable"])
        self.assertEqual(0, self.file(result, "changed.py")["duplicatedAdded"])

    def test_scope_of_binding_controls_renamability(self):
        constant_old = (
            "ALPHA_LIMIT = 10\nBETA_LIMIT = 20\n"
            "def build(rows):\n    return [ALPHA_LIMIT * row.value for row in rows]\n"
        )
        constant_new = constant_old.replace("ALPHA_LIMIT *", "BETA_LIMIT *")
        self.assertNotEqual(self.renamed_key(constant_old), self.renamed_key(constant_new))
        generic_old = "def convert[T](value: LegacyPayload, fallback: T) -> T:\n    return value or fallback\n"
        generic_new = generic_old.replace("LegacyPayload", "ModernPayload")
        self.assertNotEqual(self.renamed_key(generic_old), self.renamed_key(generic_new))

    def test_nested_class_attribute_use_stays_exact(self):
        root, git = self.make_repo()
        before = (
            "def make_settings():\n"
            "    class Settings:\n"
            "        alpha_value = 1\n"
            "        beta_value = 2\n"
            "        total = alpha_value * 1000 + compute_offset()\n"
            "    return Settings\n"
        )
        after = before.replace("total = alpha_value", "total = beta_value")
        self.write(root, "a.py", before)
        self.commit(git, root)
        self.write(root, "a.py", after)
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(0, self.file(result, "a.py")["movedAdded"])

    def test_fstring_unsafe_forms_do_not_normalize(self):
        cases = [
            ('x = f"{value=}"', 'x = f"{value}"'),
            ('x = rf"\\n{value}"', 'x = f"\\n{value}"'),
            ('x = f"\\t{value}"', 'x = "\\\\t%s" % (value,)'),
            ('x = f"{{{value}"', 'x = "{{%s" % (value,)'),
        ]
        for left, right in cases:
            with self.subTest(left=left):
                self.assertNotEqual(self.normalized_key(left), self.normalized_key(right))

    def test_starred_elements_are_significant(self):
        cases = [
            ("x = (first_value, *rest_values)", "x = (first_value, rest_values)"),
            ("x = [first_value, *rest_values]", "x = [first_value, rest_values]"),
            ("first, *rest = values", "first, rest = values"),
            ('x = "%s" % (*args,)', 'x = f"{args}"'),
        ]
        for left, right in cases:
            with self.subTest(left=left):
                self.assertNotEqual(self.normalized_key(left), self.normalized_key(right))

    def test_python_symlink_typechange_does_not_crash_or_pair_entries(self):
        root, git = self.make_repo()
        self.write(root, "target.py", "def target():\n    return 1\n")
        self.write(root, "mod.py", "def useful_function(alpha, beta):\n    return alpha + beta\n")
        self.commit(git, root)
        (root / "mod.py").unlink()
        os.symlink("target.py", root / "mod.py")
        self.commit(git, root)
        result = self.analyze(git, root)
        entries = [item for item in result["files"] if item["path"] == "mod.py"]
        self.assertEqual(2, len(entries))
        deleted = next(item for item in entries if item["status"] == "D")
        self.assertEqual(["useful_function"], deleted["functions"]["removed"])
        self.assertEqual("added", result["symlinks"][0]["change"])

    def test_nonpython_newline_path_uses_blob_oid(self):
        root, git = self.make_repo()
        path = "notes\nfile.txt"
        self.write(root, path, "before\n")
        self.write(root, "a.py", "def f():\n    return 1\n")
        self.commit(git, root)
        self.write(root, path, "after\n")
        self.write(root, "a.py", "def f():\n    return 2\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(1, self.file(result, path)["additions"])
        self.assertEqual(1, self.file(result, "a.py")["additions"])

    def test_text_line_numbering_follows_git_newlines(self):
        root, git = self.make_repo()
        block = "".join(f"meaningful configuration entry number {index} with several words\n" for index in range(4))
        before = "header line\n\x0c\nmiddle line one\nmiddle line two\n" + block
        after = before + "unique added line alpha beta gamma\n" + block.replace("entry", "item")
        self.write(root, "notes.txt", before)
        self.write(root, "other.txt", block.replace("entry", "item"))
        self.commit(git, root)
        self.write(root, "notes.txt", after)
        self.commit(git, root)
        result = self.analyze(git, root)
        file = self.file(result, "notes.txt")
        self.assertEqual((5, 4), (file["additions"], file["duplicatedAdded"]))

    def test_duplicate_index_write_failure_only_disables_duplicates(self):
        root, git = self.make_repo()
        self.write(root, "lib.py", "def helper_function(value):\n    return value + 1\n")
        self.write(root, "a.py", "")
        self.commit(git, root)
        self.write(root, "a.py", "def moved_or_new(value):\n    return value * 2\n")
        self.commit(git, root)
        with tempfile.TemporaryDirectory() as temporary:
            blocker = Path(temporary)
            (blocker / "blobs").write_text("not a directory")
            result = self.analyze(git, root, index_dir=blocker / "blobs")
        self.assertIsNotNone(result["duplicatesUnavailable"])
        self.assertEqual(2, self.file(result, "a.py")["additions"])

    def test_import_lines_do_not_form_duplicate_units(self):
        root, git = self.make_repo()
        imports = (
            "from __future__ import annotations\n\n"
            "import logging\n"
            "from collections.abc import Iterable, Mapping\n"
            "from typing import TYPE_CHECKING, Any\n"
        )
        self.write(root, "existing.py", imports + "\n\ndef existing_function(items):\n    return [item for item in items]\n")
        self.commit(git, root)
        self.write(root, "new.py", imports + "\n\ndef brand_new_unique_function(payload):\n    return payload.transform_unique_value()\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(0, self.file(result, "new.py")["duplicatedAdded"])

    def test_import_inside_duplicate_window_stays_counted_as_added(self):
        root, git = self.make_repo()
        shared = (
            "alpha_configuration_value = 'meaningful alpha wording for duplicate detection'\n"
            "import os\n"
            "beta_configuration_value = 'meaningful beta wording for duplicate detection'\n"
            "gamma_configuration_value = 'meaningful gamma wording for duplicate detection'\n"
            "delta_configuration_value = 'meaningful delta wording for duplicate detection'\n"
        )
        self.write(root, "existing.py", shared)
        self.commit(git, root)
        self.write(root, "copied.py", shared)
        self.commit(git, root)
        result = self.analyze(git, root)
        file = self.file(result, "copied.py")
        self.assertEqual((5, 4), (file["additions"], file["duplicatedAdded"]))

    def test_typing_alias_shadowing_and_slices_are_safe(self):
        shadowed = "from typing import List\ndef f(List):\n    return List[int]\n"
        modern = "from typing import List\ndef f(List):\n    return list[int]\n"
        self.assertNotEqual(self.normalized_key(shadowed), self.normalized_key(modern))
        self.normalized_key("from typing import Optional\nx = Optional[1:2]\n")
        self.normalized_key("from typing import Union\nx = Union[1:2, int]\n")

    def test_format_rewrite_requires_exact_arguments(self):
        self.assertNotEqual(
            self.normalized_key('x = "{}".format(a, side_effect())'),
            self.normalized_key('x = "{}".format(a)'),
        )
        self.assertNotEqual(
            self.normalized_key("x = isinstance(value, Alpha | Beta, extra=True)"),
            self.normalized_key("x = isinstance(value, (Alpha, Beta), extra=True)"),
        )

    def test_nested_function_declared_global_uses_syntactic_qualname(self):
        root, git = self.make_repo()
        self.write(root, "a.py", "")
        self.commit(git, root)
        self.write(root, "a.py", "def outer():\n    global helper\n    def helper():\n        return 1\n    return helper\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertIn("outer.<locals>.helper", self.file(result, "a.py")["functions"]["added"])

    def test_duplicate_unit_keys_ignore_newline_and_preserve_single_tuple_comma(self):
        body = "def f():\n    return (x,)\n"
        crlf = body.replace("\n", "\r\n")
        self.assertEqual(self.m.python_logical_units(body), self.m.python_logical_units(crlf))
        self.assertEqual(self.m.python_logical_units(body), self.m.python_logical_units(body.rstrip("\n")))
        tuple_unit = self.m.python_logical_units("x = (value,)\n")
        plain_unit = self.m.python_logical_units("x = (value)\n")
        self.assertNotEqual(tuple_unit, plain_unit)
        multi_unit = self.m.python_logical_units("x = (first, second,)\n")
        multi_plain = self.m.python_logical_units("x = (first, second)\n")
        self.assertEqual(multi_unit, multi_plain)

    def test_text_and_python_block_ids_do_not_collide(self):
        root, git = self.make_repo()
        self.write(root, "a.py", "def f():\n    return 1\n")
        self.write(root, "notes.txt", "alpha beta gamma\n")
        self.commit(git, root)
        self.write(root, "a.py", "def f():\n    return 2\n")
        self.write(root, "notes.txt", "alpha beta gamma delta\n")
        self.commit(git, root)
        result = self.analyze(git, root)
        self.assertEqual(1, self.file(result, "a.py")["additions"])
        self.assertEqual(1, self.file(result, "notes.txt")["additions"])

    def test_cli_json_and_text_output(self):
        root, git = self.make_repo()
        function = "def useful(alpha, beta):\n    total = alpha + beta\n    return total * 3\n"
        self.write(root, "a.py", function)
        self.write(root, "b.py", "")
        self.commit(git, root)
        self.write(root, "a.py", "")
        self.write(root, "b.py", function)
        self.commit(git, root)
        with tempfile.TemporaryDirectory() as index_dir:
            json_run = subprocess.run(
                ["python3", str(SCRIPT), "--repo", str(root), "--json", "--index-dir", index_dir, "HEAD~1", "HEAD"],
                capture_output=True, text=True,
            )
        self.assertEqual(0, json_run.returncode, json_run.stderr)
        payload = json.loads(json_run.stdout)
        self.assertIn("files", payload)
        self.assertIn("moves", payload)
        with tempfile.TemporaryDirectory() as index_dir:
            text_run = subprocess.run(
                ["python3", str(SCRIPT), "--repo", str(root), "--index-dir", index_dir, "HEAD~1", "HEAD"],
                capture_output=True, text=True,
            )
        self.assertEqual(0, text_run.returncode, text_run.stderr)
        self.assertIn("normalized", text_run.stdout)
        self.assertIn(" → ", text_run.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
