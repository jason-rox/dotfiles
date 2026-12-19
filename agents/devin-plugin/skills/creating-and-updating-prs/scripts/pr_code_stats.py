#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14"
# dependencies = ["libcst==1.9.0", "pydantic==2.14.4", "protobuf==7.37.0"]
# ///
"""Analyze moved lines and Python function changes in a git commit pair."""

from __future__ import annotations

import argparse
import ast as ast_module
import bisect
import hashlib
import heapq
import io
import keyword
import itertools
import json
import multiprocessing
import os
import re
import string
import struct
import subprocess
import sys
import tempfile
import tokenize
import warnings
from array import array
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field, fields as dataclass_fields, replace as dataclass_replace
from pathlib import Path
from typing import Any, Callable, Generic, Iterable, Literal, Sequence, TypeVar

import libcst as cst
from libcst.metadata import (
    CodeRange, ComprehensionScope, FunctionScope, MetadataWrapper, PositionProvider,
    QualifiedName, QualifiedNameProvider, QualifiedNameSource, Scope, ScopeProvider,
)
from libcst.metadata.scope_provider import AnnotationScope, Assignment, ImportAssignment
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from google.protobuf.message import DecodeError
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

ANALYZER_VERSION = 1


class AnalysisModel(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        alias_generator=to_camel,
        populate_by_name=True,
        extra="forbid",
    )


class LineRange(AnalysisModel):
    path: str
    start: int
    end: int


MoveTier = Literal["normalized", "renamed", "import"]
CandidateTier = Literal["normalized", "renamed", "loose"]
RenameEvidence = Literal["definition", "function-pair", "parameter"]
GitStatus = Literal["A", "M", "D", "R"]
PathChange = Literal["added", "removed", "renamed", "modified"]
Side = Literal["old", "new"]
ElementKind = Literal["python", "text"]
BlobKind = Literal["py", "txt"]
Runner = Callable[..., subprocess.CompletedProcess]


def index_kind(is_python: bool) -> BlobKind:
    return "py" if is_python else "txt"


class MoveEntry(AnalysisModel):
    from_: LineRange = Field(alias="from")
    to: LineRange
    tier: MoveTier
    weight: int


class RenameEntry(AnalysisModel):
    from_: str = Field(alias="from")
    to: str
    evidence: RenameEvidence


class FunctionMove(AnalysisModel):
    from_: str = Field(alias="from")
    to: str


class FunctionStats(AnalysisModel):
    added: list[str]
    removed: list[str]
    moved: list[FunctionMove]
    modified: list[str]


class FileStats(AnalysisModel):
    path: str
    old_path: str | None
    status: GitStatus
    binary: bool
    python: bool
    parse_error: str | None
    additions: int
    deletions: int
    moved_added: int
    moved_removed: int
    duplicated_added: int = 0
    base_empty: bool
    head_empty: bool
    path_change: PathChange
    functions: FunctionStats | None


class SymlinkChange(AnalysisModel):
    path: str
    change: Literal["added", "removed", "retargeted"]
    old_target: str | None
    new_target: str | None


class DuplicateEntry(AnalysisModel):
    range: LineRange
    source: LineRange


class AnalysisResult(AnalysisModel):
    version: int
    merge_base: str
    head: str
    files: list[FileStats]
    moves: list[MoveEntry]
    renames: list[RenameEntry]
    symlinks: list[SymlinkChange] = []
    duplicates: list[DuplicateEntry] = []
    duplicates_unavailable: str | None = None
GIT_CONFIG = (
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=false",
    "-c", "core.quotePath=false",
)
DIFF_OPTIONS = (
    "--no-color", "--no-ext-diff", "--no-textconv", "--diff-algorithm=myers",
    "-M", "--full-index", "--src-prefix=a/", "--dst-prefix=b/",
)
PYTHON_SUFFIXES = {".py", ".pyi"}
_TEXT_BLOCK_IDS = itertools.count(-1, -1)
SKIP_TOKENS = {
    tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT,
    tokenize.DEDENT, tokenize.ENCODING, tokenize.ENDMARKER,
}


T = TypeVar("T")
type Rep = str | int | float | complex | bool | bytes | None | tuple[Rep, ...]
type FormatPart = tuple[Literal["lit"], str] | tuple[Literal["expr"], Rep, str | None]


@dataclass(slots=True)
class BySide(Generic[T]):
    old: T
    new: T

    def __getitem__(self, side: Side) -> T:
        return self.old if side == "old" else self.new

    def __setitem__(self, side: Side, value: T) -> None:
        if side == "old":
            self.old = value
        else:
            self.new = value


class CodeStatsUnavailable(RuntimeError):
    """Local code analysis is unavailable."""


def run_git(
    cwd: Path,
    args: list[str],
    *,
    timeout: int = 120,
    input_data: str | bytes | None = None,
    text: bool = True,
    runner: Runner = subprocess.run,
    no_lazy: bool = False,
) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    if no_lazy:
        env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    kwargs = {
        "cwd": str(cwd), "env": env, "timeout": timeout,
        "capture_output": True, "text": False,
    }
    if input_data is not None:
        kwargs["input"] = input_data.encode() if isinstance(input_data, str) else input_data
    result = runner(["git", *GIT_CONFIG, *args], **kwargs)
    if text:
        for stream in ("stdout", "stderr"):
            value = getattr(result, stream, None)
            if isinstance(value, bytes):
                setattr(result, stream, value.decode("utf-8", errors="replace"))
    return result


def _stderr_line(result: subprocess.CompletedProcess) -> str:
    stderr = result.stderr if isinstance(result.stderr, str) else (result.stderr or b"").decode(errors="replace")
    return stderr.strip().splitlines()[0] if stderr.strip() else "git failed"


def find_checkout(repository: str, directory: Path, *, runner: Runner = subprocess.run) -> tuple[Path, str] | None:
    try:
        top = run_git(Path(directory), ["rev-parse", "--show-toplevel"], runner=runner)
        if top.returncode != 0:
            return None
        toplevel = Path(top.stdout.strip())
        remotes = run_git(toplevel, ["remote", "-v"], runner=runner)
        if remotes.returncode != 0:
            return None
        owner_repo = re.escape(repository)
        pattern = re.compile(rf"github\.com[:/]{owner_repo}(?:\.git)?/?(?:\s|$)", re.IGNORECASE)
        for line in remotes.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2 and pattern.search(parts[1]):
                return toplevel, parts[0]
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def ensure_commits(toplevel: Path, remote: str, oids: Iterable[str], *, runner: Runner = subprocess.run) -> None:
    missing = []
    seen = set()
    for oid in oids:
        if oid in seen:
            continue
        seen.add(oid)
        result = run_git(toplevel, ["cat-file", "-e", f"{oid}^{{commit}}"], runner=runner)
        if result.returncode != 0:
            missing.append(oid)
    if not missing:
        return
    result = run_git(
        toplevel,
        ["fetch", "--no-tags", "--no-write-fetch-head", remote, *missing],
        timeout=300,
        runner=runner,
    )
    if result.returncode != 0:
        raise CodeStatsUnavailable(f"fetch failed: {_stderr_line(result)}")


def merge_base(toplevel: Path, base: str, head: str, *, runner: Runner = subprocess.run) -> str:
    result = run_git(toplevel, ["merge-base", base, head], runner=runner)
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip()
    shallow = run_git(toplevel, ["rev-parse", "--is-shallow-repository"], runner=runner)
    if shallow.returncode == 0 and shallow.stdout.strip() == "true":
        raise CodeStatsUnavailable("shallow clone; run git fetch --unshallow")
    raise CodeStatsUnavailable("no merge base")


def _unquote_c(text: str) -> str:
    if len(text) < 2 or not (text.startswith('"') and text.endswith('"')):
        return text
    body = text[1:-1]
    output = bytearray()
    index = 0
    escapes = {
        "a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13,
        "\\": 92, '"': 34,
    }
    while index < len(body):
        char = body[index]
        if char != "\\":
            output.extend(char.encode("utf-8"))
            index += 1
            continue
        index += 1
        if index >= len(body):
            output.append(92)
            break
        escaped = body[index]
        if escaped in "01234567":
            digits = escaped
            index += 1
            while index < len(body) and len(digits) < 3 and body[index] in "01234567":
                digits += body[index]
                index += 1
            output.append(int(digits, 8))
            continue
        output.append(escapes.get(escaped, ord(escaped)))
        index += 1
    return bytes(output).decode("utf-8", errors="replace")


def _split_diff_git(line: str) -> tuple[str | None, str | None]:
    rest = line[len("diff --git "):]

    def token_at(pos: int):
        if pos < len(rest) and rest[pos] == '"':
            index = pos + 1
            while index < len(rest):
                if rest[index] == "\\":
                    index += 2
                elif rest[index] == '"':
                    return rest[pos:index + 1], index + 1
                else:
                    index += 1
            return rest[pos:], len(rest)
        end = rest.find(" ", pos)
        if end < 0:
            end = len(rest)
        return rest[pos:end], end

    if rest.startswith('"'):
        first, end = token_at(0)
        second, _ = token_at(end + 1 if end < len(rest) and rest[end:end + 1] == " " else end)
    else:
        first = second = None
        if len(rest) % 2 == 1:
            middle = len(rest) // 2
            left, right = rest[:middle], rest[middle + 1:]
            if rest[middle] == " " and left.startswith("a/") and right.startswith("b/") and left[2:] == right[2:]:
                first, second = left, right
        if first is None:
            old, marker, new = rest.partition(" b/")
            if marker:
                first, second = old, "b/" + new
            else:
                first, end = token_at(0)
                second, _ = token_at(end + 1 if end < len(rest) and rest[end:end + 1] == " " else end)

    def strip(token: str, prefix: str):
        if not token:
            return None
        decoded = _unquote_c(token)
        return decoded[len(prefix):] if decoded.startswith(prefix) else decoded

    return strip(first, "a/"), strip(second, "b/")


def _header_path(text: str, prefix: str) -> str | None:
    token = text[:-1] if text.endswith("\t") else text
    if token == "/dev/null":
        return None
    decoded = _unquote_c(token)
    if decoded.startswith(prefix):
        return decoded[len(prefix):]
    return decoded


@dataclass(slots=True)
class FileDiff:
    path: str
    old_path: str | None
    status: GitStatus
    binary: bool = False
    added: set[int] = field(default_factory=set)
    removed: set[int] = field(default_factory=set)
    added_text: dict[int, str] = field(default_factory=dict)
    removed_text: dict[int, str] = field(default_factory=dict)
    old_content: str | None = None
    new_content: str | None = None
    python: bool = False
    parse_error: str | None = None
    moved_added: set[int] = field(default_factory=set)
    moved_removed: set[int] = field(default_factory=set)
    duplicated_added_lines: set[int] = field(default_factory=set)
    base_empty: bool = False
    head_empty: bool = False
    path_change: PathChange = "modified"
    functions: FunctionStats | None = None
    sides: dict[Side, PythonSideData] = field(default_factory=dict)
    old_mode: str | None = None
    new_mode: str | None = None
    old_blob_oid: str | None = None
    new_blob_oid: str | None = None

    @property
    def symlink(self) -> bool:
        return self.old_mode == "120000" or self.new_mode == "120000"

    @property
    def gitlink(self) -> bool:
        return self.old_mode == "160000" or self.new_mode == "160000"

    @property
    def additions(self) -> int:
        return len(self.added)

    @property
    def deletions(self) -> int:
        return len(self.removed)



@dataclass(frozen=True, slots=True)
class RawDiffEntry:
    old_mode: str | None
    new_mode: str | None
    old_path: str | None
    new_path: str | None
    status: str


def parse_diff_raw_z(text: str) -> list[RawDiffEntry]:
    parts = text.split("\0")
    entries = []
    index = 0
    while index < len(parts):
        metadata = parts[index]
        index += 1
        if not metadata:
            continue
        fields = metadata.split()
        if len(fields) < 5:
            continue
        def mode(value: str) -> str | None:
            return None if set(value) == {"0"} else value

        old_mode, new_mode = mode(fields[0].lstrip(":")), mode(fields[1])
        status = fields[4]
        old_path: str | None = parts[index] if index < len(parts) else ""
        index += 1
        new_path: str | None = None
        if status.startswith(("R", "C")):
            new_path = parts[index] if index < len(parts) else ""
            index += 1
        elif status.startswith("A"):
            new_path = old_path
            old_path = None
        elif not status.startswith("D"):
            new_path = old_path
        entries.append(RawDiffEntry(old_mode=old_mode, new_mode=new_mode, old_path=old_path or None, new_path=new_path or None, status=status))
    return entries

def parse_diff(text: str) -> list[FileDiff]:
    files: list[FileDiff] = []
    current: FileDiff | None = None
    header_old = header_new = None
    rename_old = rename_new = None
    new_file = deleted_file = False
    old_mode_value = new_mode_value = index_mode = None
    index_old_oid = index_new_oid = None
    old_line = new_line = 0
    in_hunk = False
    pending = False
    hunk_re = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

    def reset_pending() -> None:
        nonlocal header_old, header_new, rename_old, rename_new, new_file, deleted_file, in_hunk, pending, old_mode_value, new_mode_value, index_mode, index_old_oid, index_new_oid
        header_old = header_new = rename_old = rename_new = None
        new_file = deleted_file = False
        old_mode_value = new_mode_value = index_mode = None
        index_old_oid = index_new_oid = None
        in_hunk = False
        pending = False

    def ensure_file() -> None:
        nonlocal current, pending
        if current is not None or not pending:
            return
        old = rename_old if rename_old is not None else header_old
        new = rename_new if rename_new is not None else header_new
        status: GitStatus
        if deleted_file:
            status, path = "D", old or ""
        elif new_file:
            status, path = "A", new or ""
        elif rename_old is not None or rename_new is not None:
            status, path = "R", new or old or ""
        else:
            status, path = "M", new or old or ""
        current = FileDiff(
            path=path, old_path=old, status=status,
            old_mode=old_mode_value or index_mode, new_mode=new_mode_value or index_mode,
            old_blob_oid=index_old_oid, new_blob_oid=index_new_oid,
        )
        files.append(current)
        pending = False

    for line in text.split("\n"):
        if line.startswith("diff --git "):
            ensure_file()
            reset_pending()
            header_old, header_new = _split_diff_git(line)
            current = None
            pending = True
            continue
        if line.startswith("rename from "):
            rename_old = _unquote_c(line[len("rename from "):])
            continue
        if line.startswith("rename to "):
            rename_new = _unquote_c(line[len("rename to "):])
            continue
        if line.startswith("new file mode"):
            new_file = True
            match_mode = re.search(r"\b(\d{6})$", line)
            new_mode_value = match_mode.group(1) if match_mode else None
            continue
        if line.startswith("deleted file mode"):
            deleted_file = True
            match_mode = re.search(r"\b(\d{6})$", line)
            old_mode_value = match_mode.group(1) if match_mode else None
            continue
        if line.startswith("old mode "):
            old_mode_value = line.rsplit(None, 1)[-1]
            continue
        if line.startswith("new mode "):
            new_mode_value = line.rsplit(None, 1)[-1]
            continue
        if line.startswith("index "):
            match_index = re.match(r"index ([0-9a-f]{40,64})\.\.([0-9a-f]{40,64})(?:\s+(\d{6}))?$", line)
            if match_index:
                index_old_oid, index_new_oid = match_index.group(1), match_index.group(2)
                index_mode = match_index.group(3)
            else:
                match_mode = re.search(r"\b(\d{6})$", line)
                index_mode = match_mode.group(1) if match_mode else None
            continue
        if not in_hunk and line.startswith("--- "):
            header_old = _header_path(line[4:], "a/")
            continue
        if not in_hunk and line.startswith("+++ "):
            header_new = _header_path(line[4:], "b/")
            ensure_file()
            continue
        if line.startswith("Binary files ") and line.endswith(" differ"):
            ensure_file()
            if current is not None:
                current.binary = True
            continue
        match = hunk_re.match(line)
        if match:
            ensure_file()
            old_line = int(match.group(1))
            new_line = int(match.group(3))
            in_hunk = True
            continue
        if current is None or not in_hunk:
            continue
        marker = line[:1]
        if marker == "-":
            current.removed.add(old_line)
            current.removed_text[old_line] = line[1:]
            old_line += 1
        elif marker == "+":
            current.added.add(new_line)
            current.added_text[new_line] = line[1:]
            new_line += 1
        elif marker == " ":
            old_line += 1
            new_line += 1
    ensure_file()
    return files


def _batch_contents(toplevel: Path, specs: list[str], *, runner: Runner = subprocess.run) -> dict[str, str | None]:
    if not specs:
        return {}
    input_data = ("\n".join(specs) + "\n").encode()
    result = run_git(
        toplevel, ["cat-file", "--batch"], input_data=input_data, text=False, runner=runner,
    )
    if result.returncode != 0:
        raise CodeStatsUnavailable(f"cat-file failed: {_stderr_line(result)}")
    data = result.stdout.encode() if isinstance(result.stdout, str) else result.stdout
    if not isinstance(data, bytes):
        raise CodeStatsUnavailable("cat-file batch output has the wrong shape")
    output: dict[str, str | None] = {}
    position = 0
    try:
        for spec in specs:
            newline = data.index(b"\n", position)
            header = data[position:newline].decode(errors="replace")
            position = newline + 1
            if header.endswith(" missing"):
                output[spec] = None
                continue
            parts = header.rsplit(" ", 2)
            if len(parts) < 3 or parts[-2] != "blob":
                raise ValueError("malformed header")
            size = int(parts[-1])
            if size < 0 or position + size > len(data):
                raise ValueError("malformed content length")
            content = data[position:position + size]
            position += size
            if position < len(data) and data[position:position + 1] == b"\n":
                position += 1
            output[spec] = content.decode("utf-8", errors="replace")
        if position != len(data):
            raise ValueError("trailing batch data")
    except (IndexError, ValueError) as error:
        raise CodeStatsUnavailable("cat-file batch output has the wrong shape") from error
    return output



@dataclass(frozen=True, slots=True)
class ContentTarget:
    file: FileDiff
    side: Side
    spec: str

def load_file_contents(toplevel: Path, files: list[FileDiff], *, runner: Runner = subprocess.run) -> None:
    specs = []
    targets: list[ContentTarget] = []
    for item in files:
        suffix = Path(item.path).suffix
        if item.binary or item.symlink or item.gitlink:
            continue
        is_python = suffix in PYTHON_SUFFIXES
        if is_python and ("\n" in item.path or (item.old_path is not None and "\n" in item.old_path)):
            item.parse_error = "path contains a newline"
            continue
        if is_python and item.status != "A" and item.old_blob_oid is not None:
            spec = item.old_blob_oid
            specs.append(spec)
            targets.append(ContentTarget(file=item, side="old", spec=spec))
        if item.status != "D" and item.new_blob_oid is not None:
            spec = item.new_blob_oid
            specs.append(spec)
            targets.append(ContentTarget(file=item, side="new", spec=spec))
    contents = _batch_contents(toplevel, specs, runner=runner)
    for target in targets:
        value = contents.get(target.spec)
        if value is None:
            raise CodeStatsUnavailable(f"missing blob {target.spec}")
        if target.side == "old":
            target.file.old_content = value
        else:
            target.file.new_content = value


def _token_info(text: str) -> tuple[set[int], dict[int, list[tokenize.TokenInfo]]]:
    lines = set()
    by_line: dict[int, list[tokenize.TokenInfo]] = defaultdict(list)
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        if token.type in SKIP_TOKENS:
            continue
        for line in range(token.start[0], token.end[0] + 1):
            lines.add(line)
            by_line[line].append(token)
    return lines, by_line


def _code_lines(text: str) -> set[int]:
    lines, _tokens = _token_info(text)
    return lines


class NoForm:
    pass


_NO_FORM = NoForm()


def rename_marker(name: str) -> str:
    return f"\x00M:{name}\x00"


RENAME_MARKER_REP_PATTERN = re.compile(r"\\x00M:(.*?)\\x00")


def apply_rename_markers(key: str, rename_map: dict[str, str], side: Side) -> str:
    def replacement(match: re.Match[str]) -> str:
        name = match.group(1)
        return rename_map.get(name, name) if side == "old" else name

    return RENAME_MARKER_REP_PATTERN.sub(replacement, key)


class CstResolver:
    """Eager libcst metadata and module-level import facts for one parsed side."""

    POSITION_TYPES = (cst.BaseStatement, cst.BaseSmallStatement, cst.Decorator, cst.ImportAlias)
    QNAME_TYPES = (cst.Name, cst.Attribute, cst.FunctionDef, cst.ClassDef)
    SCOPE_TYPES = (cst.Name, cst.AnnAssign, cst.Annotation, cst.SimpleString)

    def __init__(self, module: cst.Module):
        self.positions: dict[int, CodeRange] = {}
        self.qnames: dict[int, set[QualifiedName]] = {}
        self.scopes: dict[int, Scope] = {}
        self.parents: dict[int, cst.CSTNode] = {}
        self._typing_aliases: dict[str, str] = {}
        self._other_star = False
        self._typing_star = False
        self._functools_star = False
        self.walrus_function_names: dict[int, set[str]] = {}

        resolver = self

        class Collector(cst.CSTVisitor):
            METADATA_DEPENDENCIES = (PositionProvider, QualifiedNameProvider, ScopeProvider)

            def __init__(self):
                super().__init__()
                self.stack: list[cst.CSTNode] = []

            def on_visit(self, node: cst.CSTNode) -> bool:
                if self.stack:
                    resolver.parents[id(node)] = self.stack[-1]
                if isinstance(node, resolver.POSITION_TYPES):
                    position = self.get_metadata(PositionProvider, node, None)
                    if position is not None:
                        resolver.positions[id(node)] = position
                if isinstance(node, resolver.QNAME_TYPES):
                    resolver.qnames[id(node)] = self.get_metadata(QualifiedNameProvider, node, set())  # type: ignore[arg-type]  # libcst provider generic is imprecise
                if isinstance(node, resolver.SCOPE_TYPES):
                    scope = self.get_metadata(ScopeProvider, node, None)
                    if scope is not None:
                        resolver.scopes[id(node)] = scope
                self.stack.append(node)
                return True

            def on_leave(self, node: cst.CSTNode) -> None:
                self.stack.pop()

        MetadataWrapper(module, unsafe_skip_copy=True).visit(Collector())

        def dotted(node: cst.CSTNode | None) -> str | None:
            if isinstance(node, cst.Name):
                return node.value
            if isinstance(node, cst.Attribute):
                base = dotted(node.value)
                return f"{base}.{node.attr.value}" if base else None
            return None

        def scan(node: cst.CSTNode) -> None:
            if isinstance(node, cst.ImportFrom):
                module_name = dotted(node.module)
                if isinstance(node.names, cst.ImportStar):
                    if module_name in {"typing", "typing_extensions"}:
                        self._typing_star = True
                    elif module_name == "functools":
                        self._functools_star = True
                        self._other_star = True
                    else:
                        self._other_star = True
                elif module_name in {"typing", "typing_extensions"} and isinstance(node.names, (list, tuple)):
                    for alias in node.names:
                        imported = dotted(alias.name)
                        if imported:
                            bound = alias.asname.name.value if alias.asname is not None and isinstance(alias.asname.name, cst.Name) else imported
                            self.typing_aliases[bound] = imported
            elif isinstance(node, cst.Import):
                for alias in node.names:
                    module_name = dotted(alias.name)
                    if module_name in {"typing", "typing_extensions"}:
                        bound = alias.asname.name.value if alias.asname is not None and isinstance(alias.asname.name, cst.Name) else module_name
                        self.typing_aliases[bound] = ""
            for _field in dataclass_fields(node):
                value = getattr(node, _field.name)
                values = value if isinstance(value, (list, tuple)) else [value]
                for child in values:
                    if isinstance(child, cst.CSTNode):
                        scan(child)

        scan(module)
        self.collect_walrus_bindings(module)

    def collect_walrus_bindings(self, node: cst.CSTNode) -> None:
        def nearest_function(current: cst.CSTNode) -> cst.FunctionDef | None:
            ancestor = self.parent(current)
            seen = set()
            while ancestor is not None and id(ancestor) not in seen:
                seen.add(id(ancestor))
                if isinstance(ancestor, cst.FunctionDef):
                    return ancestor
                ancestor = self.parent(ancestor)
            return None

        def visit(current: cst.CSTNode) -> None:
            capture = None
            comprehension_walrus = False
            if isinstance(current, cst.NamedExpr) and isinstance(current.target, cst.Name):
                capture = current.target.value
                ancestor = self.parent(current)
                seen = set()
                while ancestor is not None and id(ancestor) not in seen:
                    seen.add(id(ancestor))
                    if isinstance(ancestor, (cst.ListComp, cst.SetComp, cst.DictComp, cst.GeneratorExp)):
                        comprehension_walrus = True
                        break
                    if isinstance(ancestor, cst.FunctionDef):
                        break
                    ancestor = self.parent(ancestor)
            elif isinstance(current, cst.MatchAs) and isinstance(current.name, cst.Name):
                capture = current.name.value
            elif isinstance(current, cst.MatchStar) and isinstance(current.name, cst.Name):
                capture = current.name.value
            elif isinstance(current, cst.MatchMapping) and isinstance(current.rest, cst.Name):
                capture = current.rest.value
            elif isinstance(current, cst.TypeAlias) and isinstance(current.name, cst.Name):
                capture = current.name.value
            if capture is not None and (
                not isinstance(current, cst.NamedExpr) or comprehension_walrus
            ):
                function = nearest_function(current)
                if function is not None:
                    self.walrus_function_names.setdefault(id(function), set()).add(capture)
            for field_info in dataclass_fields(current):
                value = getattr(current, field_info.name)
                values = value if isinstance(value, (list, tuple)) else [value]
                for child in values:
                    if isinstance(child, cst.CSTNode):
                        visit(child)
        visit(node)

    def walrus_local(self, node: cst.Name) -> bool:
        ancestor = self.parent(node)
        seen = set()
        while ancestor is not None and id(ancestor) not in seen:
            seen.add(id(ancestor))
            if isinstance(ancestor, cst.FunctionDef):
                return node.value in self.walrus_function_names.get(id(ancestor), set())
            ancestor = self.parent(ancestor)
        return False

    def position(self, node: cst.CSTNode) -> CodeRange | None:
        return self.positions.get(id(node))

    @property
    def typing_aliases(self) -> dict[str, str]:
        return self._typing_aliases

    @property
    def other_star(self) -> bool:
        return self._other_star

    @property
    def typing_star(self) -> bool:
        return self._typing_star

    @property
    def functools_star(self) -> bool:
        return self._functools_star

    def parent(self, node: cst.CSTNode) -> cst.CSTNode | None:
        return self.parents.get(id(node))

    def qualified(self, node: cst.CSTNode) -> set[QualifiedName]:
        return self.qnames.get(id(node), set())

    def scope_for(self, node: cst.CSTNode) -> Scope | None:
        current: cst.CSTNode | None = node
        seen = set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            scope = self.scopes.get(id(current))
            if scope is not None:
                return scope
            current = self.parents.get(id(current))
        return None

    @staticmethod
    def dotted(node: cst.CSTNode | None) -> str | None:
        if isinstance(node, cst.Name):
            return node.value
        if isinstance(node, cst.Attribute):
            base = CstResolver.dotted(node.value)
            return f"{base}.{node.attr.value}" if base else None
        return None

    def name_canonical(self, node: cst.CSTNode) -> bool:
        if isinstance(node, cst.Name) and isinstance(self.parent(node), (cst.TypeVar, cst.ParamSpec, cst.TypeVarTuple)):
            return True
        if isinstance(node, cst.Name) and self.walrus_local(node):
            return True
        if not isinstance(node, cst.Name):
            return False
        scope = self.scope_for(node)
        if scope is None or node.value not in scope:
            return False
        assignments = scope[node.value]
        return bool(assignments) and all(
            isinstance(assignment, Assignment)
            and not isinstance(assignment, ImportAssignment)
            and isinstance(assignment.scope, (FunctionScope, ComprehensionScope, AnnotationScope))
            for assignment in assignments
        )

    def builtin_is(self, name: str, node: cst.CSTNode) -> bool:
        if self.other_star:
            return False
        return any(
            qualified.name == f"builtins.{name}" and qualified.source is QualifiedNameSource.BUILTIN
            for qualified in self.qualified(node)
        )

    def qualified_is(self, node: cst.CSTNode, names: set[str]) -> bool:
        return any(qualified.name in names for qualified in self.qualified(node))

    def typing_terminal(self, node: cst.CSTNode) -> str | None:
        if isinstance(node, cst.Name):
            terminal = node.value
        elif isinstance(node, cst.Attribute):
            terminal = node.attr.value
        else:
            return None
        for qualified in self.qualified(node):
            parts = qualified.name.split(".")
            if len(parts) >= 2 and parts[0] in {"typing", "typing_extensions"} and parts[-1] == terminal:
                return terminal
        if isinstance(node, cst.Name) and not self.qualified(node) and self.typing_star:
            return terminal
        return None

    def typing_rule_allowed(self, node: cst.CSTNode, terminal: str) -> bool:
        return not self.other_star and self.typing_terminal(node) == terminal

    def lru_cache_rule_allowed(self, node: cst.CSTNode) -> bool:
        if self.qualified_is(node, {"functools.lru_cache"}):
            return True
        return self.functools_star and self.dotted(node) == "lru_cache"


def cst_evaluated_value(node: cst.SimpleString | cst.ConcatenatedString | cst.Integer | cst.Float | cst.Imaginary) -> object:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return node.evaluated_value


class CstSerializer:
    """Structural CST serialization with normalization and scope-aware renaming tiers."""

    def __init__(
        self,
        *,
        normalize: bool,
        rename: bool,
        resolver: CstResolver | None = None,
        loose: bool = False,
        strip_statement_lists: bool = False,
        fixed_ids: set[int] | None = None,
    ):
        self.normalize = normalize
        self.rename = rename
        self.resolver = resolver
        self.loose = loose
        self.strip_statement_lists = strip_statement_lists
        self.fixed_ids = fixed_ids or set()
        self.placeholders: dict[str, str] = {}

    def placeholder(self, name: str) -> str:
        if name not in self.placeholders:
            self.placeholders[name] = f"_v{len(self.placeholders)}"
        return self.placeholders[name]

    def mapped_exact(self, name: str) -> str:
        if not self.rename:
            return name
        return rename_marker(name)

    def identifier(self, name: str, node: cst.CSTNode | None = None, *, fixed: bool = False) -> str:
        if fixed:
            return "<defined>"
        if not self.rename and not self.loose:
            return name
        canonical = self.loose
        if not canonical and self.rename and node is not None and self.resolver is not None:
            canonical = self.resolver.name_canonical(node)
        if canonical:
            return self.placeholder(name)
        return self.mapped_exact(name) if self.rename else name

    @staticmethod
    def string_value(node: cst.CSTNode) -> str | bytes | None:
        if isinstance(node, (cst.SimpleString, cst.ConcatenatedString)):
            value = cst_evaluated_value(node)
            return value if isinstance(value, (str, bytes)) else None
        return None

    @staticmethod
    def constant_repr(value: Rep) -> tuple[str, Rep]:
        if isinstance(value, bytes):
            return "Bytes", value
        return "Constant", value

    def ser_name(self, node: cst.Name) -> Rep:
        value = node.value
        if value in {"None", "True", "False"}:
            return self.constant_repr({"None": None, "True": True, "False": False}[value])
        if self.normalize:
            if value in {"IOError", "EnvironmentError"} and self.resolver is not None and self.resolver.builtin_is(value, node):
                return "Name", self.mapped_exact("OSError")
            if value in {"List", "Dict", "Set", "FrozenSet", "Tuple", "Type"} and self.resolver is not None and self.resolver.typing_rule_allowed(node, value):
                return "Name", self.mapped_exact(value.lower() if value != "FrozenSet" else "frozenset")
        fixed = id(node) in self.fixed_ids
        return "Name", self.identifier(value, node, fixed=fixed)

    def ser_attribute(self, node: cst.Attribute) -> Rep:
        if id(node) in self.fixed_ids:
            return "Attribute", self.ser(node.value), "<defined>"
        if self.normalize and self.resolver is not None:
            if self.resolver.qualified_is(node, {"socket.error", "select.error"}):
                return "Name", self.mapped_exact("OSError")
            if node.attr.value in {"List", "Dict", "Set", "FrozenSet", "Tuple", "Type"} and self.resolver.typing_rule_allowed(node, node.attr.value):
                return "Name", self.mapped_exact(node.attr.value.lower() if node.attr.value != "FrozenSet" else "frozenset")
            if self.resolver.qualified_is(node, {"datetime.UTC", "datetime.timezone.utc"}):
                return "Name", self.mapped_exact("UTC")
        if (self.rename or self.loose) and isinstance(node.value, cst.Name) and node.value.value in {"self", "cls"}:
            return "Name", self.placeholder(node.attr.value)
        if self.loose:
            attr = self.placeholder(node.attr.value)
        else:
            attr = self.mapped_exact(node.attr.value) if self.rename else node.attr.value
        return "Attribute", self.ser(node.value), attr

    @staticmethod
    def union_items(node: cst.CSTNode) -> list[cst.CSTNode] | None:
        if not (isinstance(node, cst.BinaryOperation) and isinstance(node.operator, cst.BitOr)):
            return None
        items: list[cst.CSTNode] = []
        current: cst.CSTNode = node
        while isinstance(current, cst.BinaryOperation) and isinstance(current.operator, cst.BitOr):
            items.append(current.right)
            current = current.left
        items.append(current)
        items.reverse()
        return items

    def merged_format_parts(self, parts: Sequence[FormatPart]) -> Rep:
        merged: list[FormatPart] = []
        for part in parts:
            if (
                part[0] == "lit" and merged and merged[-1][0] == "lit"
                and isinstance(part[1], str) and isinstance(merged[-1][1], str)
            ):
                merged[-1] = ("lit", merged[-1][1] + part[1])
            else:
                merged.append(part)
        return tuple(merged)

    def fstring_form(self, node: cst.FormattedString) -> Rep | NoForm:
        if "r" in node.prefix.lower() or any(
            isinstance(part, cst.FormattedStringText)
            and ("\\" in part.value or "{{" in part.value or "}}" in part.value)
            for part in node.parts
        ):
            return _NO_FORM
        parts: list[FormatPart] = []
        for part in node.parts:
            if isinstance(part, cst.FormattedStringText):
                parts.append(("lit", part.value))
            elif isinstance(part, cst.FormattedStringExpression):
                if part.format_spec is not None or part.conversion == "a" or part.equal is not None:
                    return _NO_FORM
                parts.append(("expr", self.ser(part.expression), "r" if part.conversion == "r" else None))
            else:
                return _NO_FORM
        return "strfmt", self.merged_format_parts(parts)

    def percent_form(self, node: cst.BinaryOperation) -> Rep | NoForm:
        template = self.string_value(node.left)
        if not isinstance(template, str) or not isinstance(node.right, cst.Tuple):
            return _NO_FORM
        if any(isinstance(element, cst.StarredElement) for element in node.right.elements):
            return _NO_FORM
        expressions = [element.value for element in node.right.elements]
        pieces: list[FormatPart] = []
        expression_index = 0
        literal = []
        index = 0
        while index < len(template):
            if template[index] != "%":
                literal.append(template[index])
                index += 1
                continue
            if index + 1 >= len(template):
                return _NO_FORM
            marker = template[index + 1]
            if marker == "%":
                literal.append("%")
            elif marker in {"s", "r"}:
                if expression_index >= len(expressions):
                    return _NO_FORM
                if literal:
                    pieces.append(("lit", "".join(literal)))
                    literal = []
                pieces.append(("expr", self.ser(expressions[expression_index]), "r" if marker == "r" else None))
                expression_index += 1
            else:
                return _NO_FORM
            index += 2
        if expression_index != len(expressions):
            return _NO_FORM
        if literal:
            pieces.append(("lit", "".join(literal)))
        return "strfmt", self.merged_format_parts(pieces)

    def dot_format_form(self, node: cst.Call) -> Rep | NoForm:
        if not (isinstance(node.func, cst.Attribute) and node.func.attr.value == "format"):
            return _NO_FORM
        template = self.string_value(node.func.value)
        if not isinstance(template, str):
            return _NO_FORM
        positional = []
        keywords = {}
        for argument in node.args:
            if argument.star or not isinstance(argument.keyword, (cst.Name, type(None))):
                return _NO_FORM
            if argument.keyword is None:
                positional.append(argument.value)
            else:
                keywords[argument.keyword.value] = argument.value
        pieces: list[FormatPart] = []
        positional_uses = []
        keyword_uses = []
        automatic_index = 0
        automatic = False
        manual = False
        try:
            parsed = list(string.Formatter().parse(template))
        except ValueError:
            return _NO_FORM
        for literal, field_name, format_spec, conversion in parsed:
            if format_spec:
                return _NO_FORM
            if literal:
                pieces.append(("lit", literal))
            if field_name is None:
                continue
            if conversion in {None, "s"}:
                canonical_conversion = None
            elif conversion == "r":
                canonical_conversion = "r"
            else:
                return _NO_FORM
            if field_name == "":
                automatic = True
                position = automatic_index
                automatic_index += 1
            elif field_name.isdecimal():
                manual = True
                position = int(field_name)
            elif field_name.isidentifier():
                if field_name not in keywords:
                    return _NO_FORM
                keyword_uses.append(field_name)
                pieces.append(("expr", self.ser(keywords[field_name]), canonical_conversion))
                continue
            else:
                return _NO_FORM
            if automatic and manual or position >= len(positional):
                return _NO_FORM
            positional_uses.append(position)
            pieces.append(("expr", self.ser(positional[position]), canonical_conversion))
        if sorted(positional_uses) != list(range(len(positional))) or len(positional_uses) != len(positional):
            return _NO_FORM
        if sorted(keyword_uses) != sorted(keywords) or len(keyword_uses) != len(keywords):
            return _NO_FORM
        return "strfmt", self.merged_format_parts(pieces)

    def string_format_form(self, node: cst.CSTNode) -> Rep | NoForm:
        if isinstance(node, cst.FormattedString):
            return self.fstring_form(node)
        if isinstance(node, cst.BinaryOperation) and isinstance(node.operator, cst.Modulo):
            return self.percent_form(node)
        if isinstance(node, cst.Call):
            return self.dot_format_form(node)
        return _NO_FORM

    def call_repr(self, func: cst.CSTNode, args: Sequence[cst.Arg]) -> Rep:
        positional = []
        keywords = []
        for argument in args:
            if argument.keyword is None:
                positional.append((self.ser(argument.value), argument.star or ""))
            else:
                keyword = argument.keyword.value
                if self.loose:
                    keyword = self.placeholder(keyword)
                elif self.rename:
                    keyword = self.mapped_exact(keyword)
                keywords.append((keyword, self.ser(argument.value), argument.star or ""))
        return "Call", self.ser(func), tuple(positional), tuple(keywords)

    def serialize_import(self, node: cst.Import | cst.ImportFrom) -> Rep:
        aliases = []
        names = node.names if isinstance(node.names, (list, tuple)) else []
        for alias in names:
            name = self.resolver.dotted(alias.name) if self.resolver is not None else CstResolver.dotted(alias.name)
            asname = alias.asname.name.value if alias.asname is not None and isinstance(alias.asname.name, cst.Name) else None
            if self.rename:
                name = self.mapped_exact(name or "")
                if asname is not None:
                    asname = self.mapped_exact(asname)
            aliases.append((name, asname))
        aliases.sort(key=lambda item: (item[0] or "", "" if item[1] is None else item[1]))
        return type(node).__name__, tuple(aliases)

    def annotation_repr(self, node: cst.Annotation) -> Rep:
        expression = node.annotation
        quoted_expression = None
        if self.normalize:
            value = self.string_value(expression)
            if isinstance(value, str):
                try:
                    quoted_expression = cst.parse_expression(value)
                except cst.ParserSyntaxError:
                    pass
        if quoted_expression is None or self.resolver is None:
            return "Annotation", self.ser(expression)
        original_resolver = self.resolver
        self.resolver = QuotedAnnotationResolver(original_resolver, expression)
        try:
            return "Annotation", self.ser(quoted_expression)
        finally:
            self.resolver = original_resolver

    def generic_ser_fallback(self, node: cst.CSTNode) -> Rep:
        node_type = type(node).__name__
        return tuple([node_type, *[self.convert(getattr(node, field.name), node, field.name) for field in dataclass_fields(node) if not self.formatting_field(field.name)]])

    def convert(self, value: Any, parent: cst.CSTNode | None = None, field_name: str = "") -> Rep:
        if isinstance(value, cst.CSTNode):
            return self.ser(value, parent, field_name)
        if isinstance(value, (list, tuple)):
            if self.strip_statement_lists and value and all(isinstance(item, (cst.SimpleStatementLine, cst.BaseCompoundStatement)) for item in value):
                return ()
            return tuple(self.convert(item, parent, field_name) for item in value)
        if value is cst.MaybeSentinel.DEFAULT:
            return None
        return value

    @staticmethod
    def formatting_field(name: str) -> bool:
        return (
            name.startswith("whitespace")
            or name in {
                "lpar", "rpar", "comma", "semicolon", "colon", "dot",
                "leading_lines", "leading_whitespace", "trailing_whitespace", "lines_after_decorators",
                "newline", "comment",
                "header", "footer", "encoding", "default_indent", "default_newline",
                "has_trailing_newline", "start", "end", "indent", "whitespace",
            }
        )

    def ser(self, node: cst.CSTNode, parent: cst.CSTNode | None = None, field_name: str = "") -> Rep:
        if isinstance(node, cst.Name):
            return self.ser_name(node)
        if isinstance(node, cst.Attribute):
            return self.ser_attribute(node)
        if isinstance(node, cst.SimpleString):
            value = self.string_value(node)
            return self.constant_repr(value if value is not None else node.value)
        if isinstance(node, cst.ConcatenatedString):
            value = self.string_value(node)
            if value is not None:
                return self.constant_repr(value)
            return "ConcatenatedString", self.ser(node.left), self.ser(node.right)
        if isinstance(node, (cst.Integer, cst.Float, cst.Imaginary)):
            evaluated = cst_evaluated_value(node)
            if isinstance(evaluated, (str, int, float, complex, bool, bytes, type(None))):
                return self.constant_repr(evaluated)
            return self.generic_ser_fallback(node)

        if self.normalize:
            form = self.string_format_form(node)
            if not isinstance(form, NoForm):
                return form

        if isinstance(node, (cst.IndentedBlock, cst.SimpleStatementSuite)):
            if self.strip_statement_lists:
                return "Block", ()
            statements = []
            if isinstance(node, cst.IndentedBlock):
                for statement in node.body:
                    statements.extend(logical_statements(statement))
            else:
                statements.extend(node.body)
            return "Block", tuple(self.ser(statement) for statement in statements)

        if isinstance(node, cst.Tuple):
            return "Tuple", tuple((isinstance(element, cst.StarredElement), self.ser(element.value)) for element in node.elements)
        if isinstance(node, cst.List):
            return "List", tuple((isinstance(element, cst.StarredElement), self.ser(element.value)) for element in node.elements)
        if isinstance(node, cst.Set):
            return "Set", tuple((isinstance(element, cst.StarredElement), self.ser(element.value)) for element in node.elements)
        if isinstance(node, cst.Dict):
            entries = []
            for element in node.elements:
                key = self.ser(element.key) if isinstance(element, cst.DictElement) and element.key is not None else None
                entries.append((key, self.ser(element.value)))
            return "Dict", tuple(entries)
        if isinstance(node, cst.Annotation):
            return self.annotation_repr(node)

        if self.normalize and isinstance(node, cst.UnaryOperation) and isinstance(node.operator, cst.Not):
            operand = node.expression
            if isinstance(operand, cst.Comparison) and len(operand.comparisons) == 1:
                operator = operand.comparisons[0].operator
                if isinstance(operator, (cst.In, cst.Is)):
                    op_name = "NotIn" if isinstance(operator, cst.In) else "IsNot"
                    return "Compare", self.ser(operand.left), (op_name,), (self.ser(operand.comparisons[0].comparator),)

        if self.normalize and isinstance(node, cst.BinaryOperation) and isinstance(node.operator, cst.BitOr):
            items = self.union_items(node)
            if items is not None:
                return "UnionChain", tuple(self.ser(item) for item in items)

        if self.normalize and isinstance(node, cst.Subscript) and self.resolver is not None:
            terminal = node.value.attr.value if isinstance(node.value, cst.Attribute) else node.value.value if isinstance(node.value, cst.Name) else ""
            if terminal == "Optional" and self.resolver.typing_rule_allowed(node.value, terminal):
                slice_values = []
                for subscript_element in node.slice:
                    if not isinstance(subscript_element.slice, cst.Index):
                        return self.generic_ser_fallback(node)
                    slice_values.append(subscript_element.slice.value)
                if len(slice_values) == 1:
                    return "UnionChain", (self.ser(slice_values[0]), ("Constant", None))
            if terminal == "Union" and self.resolver.typing_rule_allowed(node.value, terminal):
                slice_values = []
                for subscript_element in node.slice:
                    if not isinstance(subscript_element.slice, cst.Index):
                        return self.generic_ser_fallback(node)
                    slice_values.append(subscript_element.slice.value)
                if len(slice_values) == 1:
                    return self.ser(slice_values[0])
                return "UnionChain", tuple(self.ser(item) for item in slice_values)

        if self.normalize and isinstance(node, cst.Call) and self.resolver is not None:
            dotted = self.resolver.dotted(node.func)
            if isinstance(parent, cst.Decorator) and not node.args and self.resolver.lru_cache_rule_allowed(node.func):
                return self.ser(node.func)
            positional = [argument for argument in node.args if argument.keyword is None and not argument.star]
            if (
                dotted == "super" and len(positional) == 2 and len(node.args) == 2
                and isinstance(node.args[1].value, cst.Name) and node.args[1].value.value in {"self", "cls"}
                and self.resolver.builtin_is("super", node.func)
            ):
                return self.call_repr(node.func, [])
            if dotted in {"dict", "list", "tuple"} and self.resolver.builtin_is(dotted, node.func) and not node.args:
                return {"dict": ("Dict", ()), "list": ("List", ()), "tuple": ("Tuple", ())}[dotted]
            if dotted == "dict" and self.resolver.builtin_is("dict", node.func) and node.args and all(argument.keyword is not None and not argument.star for argument in node.args):
                entries = []
                for argument in node.args:
                    keyword = argument.keyword
                    if keyword is None:
                        return self.generic_ser_fallback(node)
                    entries.append((self.constant_repr(keyword.value), self.ser(argument.value)))
                return "Dict", tuple(entries)
            if dotted == "set" and self.resolver.builtin_is("set", node.func) and len(positional) == 1 and len(node.args) == 1:
                set_argument = positional[0].value
                if isinstance(set_argument, (cst.List, cst.Tuple)) and set_argument.elements:
                    return "Set", tuple((isinstance(element, cst.StarredElement), self.ser(element.value)) for element in set_argument.elements)
            if dotted == "open" and self.resolver.builtin_is("open", node.func):
                args = list(node.args)
                changed = False
                positional_open_args = [argument for argument in args if argument.keyword is None and not argument.star]
                if len(positional_open_args) == 2:
                    mode = self.string_value(positional_open_args[1].value)
                    if mode in {"r", "rt"}:
                        args.remove(positional_open_args[1])
                        changed = True
                filtered = []
                for argument in args:
                    if argument.keyword is not None and argument.keyword.value == "mode" and self.string_value(argument.value) in {"r", "rt"}:
                        changed = True
                        continue
                    filtered.append(argument)
                if changed:
                    return self.call_repr(node.func, filtered)
            if dotted in {"isinstance", "issubclass"} and self.resolver.builtin_is(dotted, node.func) and len(positional) == 2 and len(node.args) == 2:
                union = self.union_items(positional[1].value)
                if union is not None:
                    tuple_node = "Tuple", tuple((False, self.ser(item)) for item in union)
                    return "Call", self.ser(node.func), ((self.ser(positional[0].value), ""), (tuple_node, "")), ()

        if isinstance(node, cst.Call):
            return self.call_repr(node.func, node.args)

        if isinstance(node, cst.Comparison):
            return "Compare", self.ser(node.left), tuple(type(item.operator).__name__ for item in node.comparisons), tuple(self.ser(item.comparator) for item in node.comparisons)

        if isinstance(node, cst.Assign):
            return "Assign", tuple(self.ser(item.target) for item in node.targets), self.ser(node.value)

        if self.normalize and isinstance(node, cst.AnnAssign) and self.resolver is not None:
            scope = self.resolver.scope_for(node)
            if isinstance(scope, FunctionScope):
                target = self.ser(node.target)
                if node.value is None:
                    return "Declare", target
                return "Assign", (target,), self.ser(node.value)

        if self.normalize and isinstance(node, (cst.Import, cst.ImportFrom)):
            return self.serialize_import(node)

        if isinstance(node, cst.Nonlocal):
            names = [item.name.value for item in node.names]
            if self.rename or self.loose:
                names = [self.placeholder(name) for name in names]
            return "Nonlocal", tuple(names)
        if isinstance(node, cst.Global):
            names = [item.name.value for item in node.names]
            if self.rename:
                names = [self.mapped_exact(name) for name in names]
            return "Global", tuple(names)

        node_type = type(node).__name__
        if isinstance(node, (cst.SimpleStatementLine, cst.IndentedBlock, cst.SimpleStatementSuite)):
            node_type = "StatementGroup"
        parts: list[Rep] = [node_type]
        if isinstance(node, (cst.FormattedString, cst.TemplatedString)):
            parts.append("r" in node.prefix.lower())
        dropped_parameter = None
        if (self.rename or self.loose) and isinstance(node, cst.Parameters):
            positional_parameters = [*node.posonly_params, *node.params]
            if positional_parameters and positional_parameters[0].name.value in {"self", "cls"}:
                dropped_parameter = positional_parameters[0]
        for field_info in dataclass_fields(node):
            field_name = field_info.name
            if self.formatting_field(field_name):
                continue
            if self.strip_statement_lists and isinstance(node, cst.If) and field_name == "orelse":
                continue
            child_value = getattr(node, field_name)
            if dropped_parameter is not None and field_name in {"posonly_params", "params"}:
                child_value = tuple(item for item in child_value if item is not dropped_parameter)
            if self.normalize and isinstance(node, cst.ClassDef) and field_name == "bases":
                child_value = [
                    base for base in child_value
                    if not (
                        isinstance(base.value, cst.Name) and base.value.value == "object"
                        and self.resolver is not None and self.resolver.builtin_is("object", base.value)
                    )
                ]
            if isinstance(child_value, str) and (
                isinstance(node, (cst.FunctionDef, cst.ClassDef)) and field_name == "name"
                or isinstance(node, cst.Param) and field_name == "star"
            ):
                child_value = self.identifier(child_value, node)
            parts.append(self.convert(child_value, node, field_name))
        return tuple(parts)



def key_digest(text: str) -> str:
    return hashlib.blake2b(text.encode(), digest_size=16).hexdigest()


def serialize_cst_rep(
    node: cst.CSTNode,
    *,
    normalize: bool,
    rename: bool,
    resolver: CstResolver | None = None,
    loose: bool = False,
    strip_statement_lists: bool = False,
    fixed_ids: set[int] | None = None,
) -> str:
    return repr(CstSerializer(
        normalize=normalize,
        rename=rename,
        resolver=resolver,
        loose=loose,
        strip_statement_lists=strip_statement_lists,
        fixed_ids=fixed_ids,
    ).ser(node))


def serialize_cst_key(
    node: cst.CSTNode,
    *,
    normalize: bool,
    rename: bool,
    resolver: CstResolver | None = None,
    loose: bool = False,
    strip_statement_lists: bool = False,
    fixed_ids: set[int] | None = None,
) -> str:
    return key_digest(serialize_cst_rep(
        node,
        normalize=normalize,
        rename=rename,
        resolver=resolver,
        loose=loose,
        strip_statement_lists=strip_statement_lists,
        fixed_ids=fixed_ids,
    ))


def alnum_weight(text: str) -> int:
    return sum(1 for char in text if char.isalnum())


@dataclass(frozen=True, eq=False, slots=True)
class Element:
    kind: ElementKind
    side: Side
    file_key: str
    path: str
    span: tuple[int, int]
    exact: str
    normalized: str
    renamed: str
    loose: str
    weight: int
    renamed_source: str = ""
    ancestors: frozenset[int] = frozenset()
    lines: frozenset[int] = frozenset()
    block_id: int = 0
    related_ids: frozenset[int] = frozenset()
    file_index: int = 0

    def __post_init__(self) -> None:
        if not self.block_id:
            object.__setattr__(self, "block_id", next(_TEXT_BLOCK_IDS))
        if not self.lines:
            object.__setattr__(self, "lines", frozenset(range(self.span[0], self.span[1] + 1)))


@dataclass(frozen=True, slots=True)
class SequenceInfo:
    kind: ElementKind
    side: Side
    file_key: str
    elements: list[Element]


@dataclass(frozen=True, slots=True)
class ImportAliasInfo:
    side: Side
    file_key: str
    path: str
    name: str
    asname: str | None
    from_import: bool
    lines: frozenset[int]
    statement_lines: frozenset[int]
    statement_id: int
    span: tuple[int, int]


@dataclass(frozen=True, slots=True)
class PythonSideData:
    code_lines: frozenset[int]
    sequences: list[SequenceInfo]
    imports: list[ImportAliasInfo]
    functions: list[FunctionRecord]
    definitions: list[DefinitionInfo]


@dataclass(frozen=True, slots=True)
class ExtractionSideInput:
    side: Side
    text: str | None
    changed: set[int]
    path: str


@dataclass(frozen=True, slots=True)
class ExtractionTask:
    file_index: int
    side: Side
    text: str
    changed: frozenset[int]
    path: str
    file_key: str
    id_base: int


@dataclass(frozen=True, slots=True)
class FunctionNodeInfo:
    node: cst.FunctionDef
    qualname: str
    ancestors: tuple[cst.CSTNode, ...]


@dataclass(frozen=True, slots=True)
class SerializedElement:
    exact: str
    normalized: str
    renamed: str
    loose: str
    source: str


@dataclass(frozen=True, slots=True)
class ExtractionResult:
    file_index: int
    side: Side
    data: PythonSideData | None = None
    error: str | None = None


def _unit_span(node: cst.CSTNode, resolver: CstResolver | None = None) -> tuple[int, int]:
    position = resolver.position(node) if resolver is not None else None
    if position is None:
        return 0, 0
    start = position.start.line
    decorators = getattr(node, "decorators", [])
    for decorator in decorators:
        decorator_position = resolver.position(decorator) if resolver is not None else None
        if decorator_position is not None:
            start = min(start, decorator_position.start.line)
    return start, position.end.line


def qualifies_ratio(lines: set[int] | frozenset[int], changed: set[int] | frozenset[int]) -> bool:
    if not lines:
        return False
    hits = len(set(lines) & changed)
    return hits >= 1 and hits * 3 >= len(lines) * 2


def logical_statements(node: cst.CSTNode) -> list[cst.CSTNode]:
    if isinstance(node, cst.SimpleStatementLine):
        return list(node.body)
    return [node]


def suite_statements(suite: cst.BaseSuite) -> list[cst.CSTNode]:
    if isinstance(suite, cst.IndentedBlock):
        result = []
        for statement in suite.body:
            result.extend(logical_statements(statement))
        return result
    if isinstance(suite, cst.SimpleStatementSuite):
        return list(suite.body)
    return []


def direct_statement_groups(node: cst.CSTNode) -> list[list[cst.CSTNode]]:
    groups = []

    def collect(owner: cst.CSTNode) -> None:
        for field_info in dataclass_fields(owner):
            value = getattr(owner, field_info.name)
            values = value if isinstance(value, (list, tuple)) else [value]
            for child in values:
                if isinstance(child, cst.BaseSuite):
                    statements = suite_statements(child)
                    if statements:
                        groups.append(statements)
                elif isinstance(child, (cst.Else, cst.Finally, cst.ExceptHandler, cst.ExceptStarHandler, cst.MatchCase)):
                    collect(child)
                elif isinstance(owner, cst.If) and isinstance(child, cst.If) and field_info.name == "orelse":
                    groups.append([child])

    collect(node)
    return groups


def direct_statement_nodes(node: cst.CSTNode) -> list[cst.CSTNode]:
    return [statement for group in direct_statement_groups(node) for statement in group]


def direct_statement_spans(node: cst.CSTNode, resolver: CstResolver) -> list[tuple[int, int]]:
    return [_unit_span(item, resolver) for item in direct_statement_nodes(node)]


def header_lines_for(node: cst.CSTNode, resolver: CstResolver, code: set[int]) -> set[int]:
    start, end = _unit_span(node, resolver)
    intervals = []
    for child_start, child_end in direct_statement_spans(node, resolver):
        intervals.append((max(start, child_start), min(end, child_end)))
    intervals.sort()
    lines: set[int] = set()
    cursor = start
    for child_start, child_end in intervals:
        if child_start > cursor:
            lines.update(line for line in range(cursor, child_start) if line in code)
        cursor = max(cursor, child_end + 1)
    if cursor <= end:
        lines.update(line for line in range(cursor, end + 1) if line in code)
    return lines


def header_token_weight(lines: set[int], tokens_by_line: dict[int, list[tokenize.TokenInfo]]) -> int:
    seen = set()
    weight = 0
    for line in sorted(lines):
        for token in tokens_by_line.get(line, []):
            key = (token.type, token.string, token.start, token.end)
            if key not in seen:
                seen.add(key)
                weight += alnum_weight(token.string)
    return weight


def walk_cst(node: cst.CSTNode):
    yield node
    for field_info in dataclass_fields(node):
        value = getattr(node, field_info.name)
        values = value if isinstance(value, (list, tuple)) else [value]
        for child in values:
            if isinstance(child, cst.CSTNode):
                yield from walk_cst(child)


def cst_node_weight(node: cst.CSTNode) -> int:
    try:
        text = cst.Module([]).code_for_node(node)
        return sum(
            alnum_weight(token.string)
            for token in tokenize.generate_tokens(io.StringIO(text).readline)
            if token.type not in SKIP_TOKENS
        )
    except Exception:
        return 0


def parse_python_side(
    text: str,
    changed: set[int] | frozenset[int],
    *,
    side: Side,
    path: str,
    file_key: str,
    id_base: int = 1,
    file_index: int = 0,
) -> PythonSideData:
    tree = cst.parse_module(text)
    resolver = CstResolver(tree)
    code, tokens_by_line = _token_info(text)
    node_ids: dict[int, int] = {}
    next_node_id = id_base

    def new_ref() -> int:
        nonlocal next_node_id
        result = next_node_id
        next_node_id += 1
        return result

    def ref(node: cst.CSTNode) -> int:
        key = id(node)
        if key not in node_ids:
            node_ids[key] = new_ref()
        return node_ids[key]

    qualified_nodes: set[int] = set()
    units: dict[int, Element] = {}
    header_elements: list[Element] = []
    all_elements: list[Element] = []

    def serialize(element_node: cst.CSTNode, *, strip: bool = False) -> SerializedElement:
        renamed_source = serialize_cst_rep(element_node, normalize=True, rename=True, resolver=resolver, strip_statement_lists=strip)
        return SerializedElement(
            exact=serialize_cst_key(element_node, normalize=False, rename=False, resolver=resolver, strip_statement_lists=strip),
            normalized=serialize_cst_key(element_node, normalize=True, rename=False, resolver=resolver, strip_statement_lists=strip),
            renamed=key_digest(renamed_source),
            loose=serialize_cst_key(element_node, normalize=False, rename=False, resolver=resolver, loose=True, strip_statement_lists=strip),
            source=renamed_source,
        )

    def visit_statement(node: cst.CSTNode, ancestors: tuple[int, ...]) -> None:
        node_ref = ref(node)
        span = _unit_span(node, resolver)
        code_in_span = {line for line in range(span[0], span[1] + 1) if line in code}
        is_import = isinstance(node, (cst.Import, cst.ImportFrom))
        if not is_import and qualifies_ratio(code_in_span, changed):
            serialized = serialize(node)
            element = Element(
                kind="python", side=side, file_key=file_key, path=path, span=span,
                exact=serialized.exact, normalized=serialized.normalized, renamed=serialized.renamed, loose=serialized.loose,
                weight=cst_node_weight(node),
                renamed_source=serialized.source,
                ancestors=frozenset(ancestors),
                block_id=node_ref,
                file_index=file_index,
            )
            units[id(node)] = element
            all_elements.append(element)
            qualified_nodes.add(node_ref)
        if isinstance(node, cst.BaseCompoundStatement):
            header_lines = header_lines_for(node, resolver, code)
            if header_lines and qualifies_ratio(header_lines, changed):
                serialized = serialize(node, strip=True)
                header = Element(
                    kind="python", side=side, file_key=file_key, path=path,
                    span=(min(header_lines), max(header_lines)),
                    exact=serialized.exact, normalized=serialized.normalized, renamed=serialized.renamed, loose=serialized.loose,
                    weight=header_token_weight(header_lines, tokens_by_line),
                    renamed_source=serialized.source,
                    ancestors=frozenset([node_ref, *ancestors]),
                    lines=frozenset(header_lines), block_id=new_ref(),
                    file_index=file_index,
                )
                header_elements.append(header)
                all_elements.append(header)
                qualified_nodes.add(node_ref)
            next_ancestors = (*ancestors, node_ref)
            for child in direct_statement_nodes(node):
                visit_statement(child, next_ancestors)

    top_level = []
    for statement in tree.body:
        top_level.extend(logical_statements(statement))
    for logical_statement in top_level:
        visit_statement(logical_statement, ())

    sequences: list[SequenceInfo] = []

    def scan_statements(statements: list[cst.CSTNode]) -> None:
        run: list[Element] = []
        for item in statements:
            if isinstance(item, (cst.Import, cst.ImportFrom)):
                continue
            element = units.get(id(item))
            if element is None:
                if run:
                    sequences.append(SequenceInfo("python", side, file_key, run))
                    run = []
            else:
                run.append(element)
        if run:
            sequences.append(SequenceInfo("python", side, file_key, run))
        for item in statements:
            if isinstance(item, cst.BaseCompoundStatement):
                for group in direct_statement_groups(item):
                    scan_statements(group)

    scan_statements(top_level)
    sequences.extend(
        SequenceInfo("python", side, file_key, [element]) for element in header_elements
    )

    family: dict[int, set[int]] = {element.block_id: set() for element in all_elements}
    for element in all_elements:
        family[element.block_id].update(element.ancestors)
        for ancestor_id in element.ancestors:
            family.setdefault(ancestor_id, set()).add(element.block_id)
    for element in all_elements:
        object.__setattr__(element, "related_ids", frozenset(family.get(element.block_id, ())))

    imports: list[ImportAliasInfo] = []
    for node in walk_cst(tree):
        if not isinstance(node, (cst.Import, cst.ImportFrom)):
            continue
        position = resolver.position(node)
        if position is None:
            continue
        statement_start, statement_end = position.start.line, position.end.line
        statement_lines = frozenset(
            line for line in range(statement_start, statement_end + 1)
            if line in code
        )
        names = node.names if isinstance(node.names, (list, tuple)) else []
        for alias in names:
            alias_position = resolver.position(alias)
            if alias_position is None:
                continue
            start, end = alias_position.start.line, alias_position.end.line
            name = CstResolver.dotted(alias.name) or ""
            asname = alias.asname.name.value if alias.asname is not None and isinstance(alias.asname.name, cst.Name) else None
            imports.append(ImportAliasInfo(
                side=side, file_key=file_key, path=path,
                name=name, asname=asname,
                from_import=isinstance(node, cst.ImportFrom),
                lines=frozenset(line for line in range(start, end + 1) if line in code),
                statement_lines=statement_lines,
                statement_id=ref(node), span=(start, end),
            ))

    functions: list[FunctionRecord] = []
    qualname_counter: dict[str, int] = {}
    function_nodes: list[FunctionNodeInfo] = []

    def visit_functions(node: cst.CSTNode, context: list[str], ancestors: tuple[cst.CSTNode, ...]) -> None:
        child_context = context
        if isinstance(node, cst.FunctionDef):
            qualified = sorted((item.name for item in resolver.qualified(node) if item.name))
            qualname = ".".join([*context, node.name.value]) if context else (qualified[0] if qualified else node.name.value)
            qualname_counter[qualname] = qualname_counter.get(qualname, 0) + 1
            if qualname_counter[qualname] > 1:
                qualname = f"{qualname}#{qualname_counter[qualname]}"
            function_nodes.append(FunctionNodeInfo(node=node, qualname=qualname, ancestors=ancestors))
            child_context = [*context, node.name.value, "<locals>"]
        elif isinstance(node, cst.ClassDef):
            child_context = [*context, node.name.value]
        for field_info in dataclass_fields(node):
            value = getattr(node, field_info.name)
            values = value if isinstance(value, (list, tuple)) else [value]
            for child in values:
                if isinstance(child, cst.CSTNode):
                    visit_functions(child, child_context, (*ancestors, node) if isinstance(node, cst.FunctionDef) else ancestors)

    visit_functions(tree, [], ())
    spans = {id(item.node): _unit_span(item.node, resolver) for item in function_nodes}
    nested_by_id: dict[int, list[cst.CSTNode]] = {id(item.node): [] for item in function_nodes}
    for item in function_nodes:
        for ancestor in item.ancestors:
            if id(ancestor) in nested_by_id:
                nested_by_id[id(ancestor)].append(item.node)
    for item in function_nodes:
        node = item.node
        qualname = item.qualname
        start, end = spans[id(node)]
        nested_lines: set[int] = set()
        for other in nested_by_id[id(node)]:
            other_start, other_end = spans[id(other)]
            nested_lines.update(range(other_start, other_end + 1))
        span_lines = set(range(start, end + 1))
        all_code = span_lines & code
        own_lines = span_lines - nested_lines
        parameters = getattr(node, "params", None)
        positional_params = tuple(
            item.name.value for item in [*parameters.posonly_params, *parameters.params]
            if item.name.value not in {"self", "cls"}
        ) if parameters is not None else ()
        functions.append(FunctionRecord(
            side=side,
            file_key=file_key,
            file_index=file_index,
            old_path=path,
            qualname=qualname,
            identity=(file_index, qualname),
            span=(start, end),
            all_code=frozenset(all_code),
            own_lines=frozenset(own_lines),
            positional_params=positional_params,
        ))

    definitions: list[DefinitionInfo] = []

    def add_definition(node: cst.CSTNode, name: str, target: cst.CSTNode | None) -> None:
        fixed_ids = {id(node)}
        if isinstance(node, (cst.FunctionDef, cst.ClassDef)):
            fixed_ids.add(id(node.name))
        if target is not None:
            fixed_ids = {id(target)}
        key = serialize_cst_key(
            node,
            normalize=True,
            rename=True,
            resolver=resolver,
            fixed_ids=fixed_ids,
        )
        definitions.append(DefinitionInfo(
            side=side, file_key=file_key, path=path, name=name,
            qualified=ref(node) in qualified_nodes, key=key,
        ))

    def visit_definitions(node: cst.CSTNode, scope: str, method_receiver: str | None = None) -> None:
        child_scope = scope
        child_method_receiver = method_receiver
        if isinstance(node, (cst.FunctionDef, cst.ClassDef)):
            add_definition(node, node.name.value, None)
            child_scope = "function" if isinstance(node, cst.FunctionDef) else "class"
            child_method_receiver = None
            if isinstance(node, cst.FunctionDef) and scope == "class":
                positional = [*node.params.posonly_params, *node.params.params]
                if positional and positional[0].name.value in {"self", "cls"}:
                    child_method_receiver = positional[0].name.value
        elif isinstance(node, (cst.Assign, cst.AnnAssign)):
            targets = [item.target for item in node.targets] if isinstance(node, cst.Assign) else [node.target]
            if len(targets) == 1:
                target = targets[0]
                if scope in {"module", "class"} and isinstance(target, cst.Name):
                    add_definition(node, target.value, target)
                elif (
                    scope == "function"
                    and method_receiver is not None
                    and isinstance(target, cst.Attribute)
                    and isinstance(target.value, cst.Name)
                    and target.value.value == method_receiver
                ):
                    add_definition(node, target.attr.value, target)
        for field_info in dataclass_fields(node):
            value = getattr(node, field_info.name)
            values = value if isinstance(value, (list, tuple)) else [value]
            for child in values:
                if isinstance(child, cst.CSTNode):
                    visit_definitions(child, child_scope, child_method_receiver)

    visit_definitions(tree, "module")

    return PythonSideData(
        code_lines=frozenset(code),
        sequences=sequences,
        imports=imports,
        functions=functions,
        definitions=definitions,
    )


def extraction_error_message(error: BaseException) -> str:
    return next(iter(str(error).splitlines()), "")[:100] or type(error).__name__


def extract_python_side_worker(task: ExtractionTask) -> ExtractionResult:
    try:
        data = parse_python_side(
            task.text,
            task.changed,
            side=task.side,
            path=task.path,
            file_key=task.file_key,
            id_base=task.id_base,
            file_index=task.file_index,
        )
        return ExtractionResult(task.file_index, task.side, data=data)
    except (cst.ParserSyntaxError, SyntaxError, ValueError, RecursionError, MemoryError, tokenize.TokenError) as error:
        return ExtractionResult(task.file_index, task.side, error=extraction_error_message(error))


def extraction_tasks(files: list[FileDiff]) -> list[ExtractionTask]:
    tasks: list[ExtractionTask] = []
    for file_index, file in enumerate(files):
        if not file.python or file.parse_error is not None:
            continue
        sides = [
            ExtractionSideInput("old", file.old_content if file.status != "A" else None, file.removed, file.old_path or file.path),
            ExtractionSideInput("new", file.new_content if file.status != "D" else None, file.added, file.path),
        ]
        for item in sides:
            if item.text is None:
                continue
            tasks.append(ExtractionTask(
                file_index=file_index,
                side=item.side,
                text=item.text,
                changed=frozenset(item.changed),
                path=item.path,
                file_key=file.path,
                id_base=(len(tasks) + 1) * 10_000_000,
            ))
    return tasks


def run_extraction_tasks(tasks: list[ExtractionTask], use_pool: bool) -> list[ExtractionResult]:
    if not use_pool or len(tasks) < 2:
        return [extract_python_side_worker(task) for task in tasks]
    try:
        context = multiprocessing.get_context()
        workers = min(len(tasks), os.cpu_count() or 1)
        with ProcessPoolExecutor(max_workers=workers, mp_context=context) as executor:
            return list(executor.map(extract_python_side_worker, tasks, chunksize=1))
    except (BrokenProcessPool, OSError):
        return [extract_python_side_worker(task) for task in tasks]


def prepare_python_files(files: list[FileDiff], *, extraction: Literal["auto", "serial", "pool"] = "auto") -> None:
    tasks = extraction_tasks(files)
    python_bytes = sum(len(task.text) for task in tasks)
    use_pool = extraction == "pool" or (
        extraction == "auto" and len(tasks) >= 2 and python_bytes >= 512 * 1024
    )
    results = run_extraction_tasks(tasks, use_pool)
    by_key = {(result.file_index, result.side): result for result in results}
    for file_index, file in enumerate(files):
        if not file.python or file.parse_error is not None:
            continue
        sides: dict[Side, PythonSideData] = {}
        errors = []
        for side in ("old", "new"):
            result = by_key.get((file_index, side))
            if result is None:
                continue
            if result.error is not None:
                errors.append(result.error)
            elif result.data is not None:
                data = result.data
                if file.old_path and file.old_path != file.path:
                    data = dataclass_replace(data, functions=[
                        dataclass_replace(item, old_path=file.old_path)
                        for item in data.functions
                    ])
                sides[side] = data
        if errors:
            file.parse_error = errors[0]
            file.sides = {}
        else:
            file.sides = sides


def text_sequences(file: FileDiff) -> list[SequenceInfo]:
    result = []

    def make(side: Side, changed: set[int], texts: dict[int, str], path: str):
        ordered = sorted(changed)
        run: list[Element] = []
        previous = None
        for line in ordered:
            if previous is not None and line != previous + 1 and run:
                result.append(SequenceInfo("text", side, file.path, run))
                run = []
            text = texts.get(line, "")
            key = " ".join(text.split())
            element = Element(
                kind="text", side=side, file_key=file.path, path=path,
                span=(line, line), exact=key, normalized=key, renamed=key, loose=key, weight=alnum_weight(text),
            )
            run.append(element)
            previous = line
        if run:
            result.append(SequenceInfo("text", side, file.path, run))

    if file.status != "A":
        make("old", file.removed, file.removed_text, file.old_path or file.path)
    if file.status != "D":
        make("new", file.added, file.added_text, file.path)
    return result


@dataclass(frozen=True, slots=True)
class Candidate:
    tier: CandidateTier
    pairs: list[tuple[Element, Element]]

    @property
    def tier_rank(self) -> int:
        if all(old.exact == new.exact for old, new in self.pairs):
            return 0
        if all(old.normalized == new.normalized for old, new in self.pairs):
            return 1
        return 2

    @property
    def weight(self) -> int:
        return min(sum(old.weight for old, _ in self.pairs), sum(new.weight for _, new in self.pairs))

    @property
    def threshold(self) -> int:
        if self.tier == "normalized":
            return 20
        if self.tier == "loose":
            return 60
        return 40

    def ordering(self, counter: int) -> tuple[int, int, int, int, str, int, str, int, int]:
        old = self.pairs[0][0]
        new = self.pairs[0][1]
        return (
            -self.weight,
            self.tier_rank,
            0 if old.file_key == new.file_key else 1,
            abs(old.span[0] - new.span[0]),
            old.path,
            old.span[0],
            new.path,
            new.span[0],
            counter,
        )


def element_key(element: Element, tier: CandidateTier) -> str:
    if tier == "normalized":
        return element.normalized
    if tier == "loose":
        return element.loose
    return element.renamed


def generate_candidates(sequences: list[SequenceInfo], tier: CandidateTier) -> list[Candidate]:
    old_sequences = [item for item in sequences if item.side == "old"]
    new_sequences = [item for item in sequences if item.side == "new"]
    counts: BySide[dict[str, int]] = BySide(old={}, new={})
    sequence_sides: tuple[tuple[Side, list[SequenceInfo]], ...] = (("old", old_sequences), ("new", new_sequences))
    for side, group in sequence_sides:
        for sequence in group:
            for element in sequence.elements:
                key = element_key(element, tier)
                counts[side][key] = counts[side].get(key, 0) + 1

    new_index: dict[str, list[tuple[SequenceInfo, int]]] = {}
    for sequence in new_sequences:
        if tier in {"renamed", "loose"} and sequence.kind != "python":
            continue
        for index, element in enumerate(sequence.elements):
            key = element_key(element, tier)
            new_index.setdefault(key, []).append((sequence, index))

    found = {}
    for old_sequence in old_sequences:
        if tier in {"renamed", "loose"} and old_sequence.kind != "python":
            continue
        for old_index, old_element in enumerate(old_sequence.elements):
            key = element_key(old_element, tier)
            if (
                old_element.weight <= 0
                or counts["old"].get(key, 0) > 50
                or counts["new"].get(key, 0) > 50
            ):
                continue
            for new_sequence, new_index_in_sequence in new_index.get(key, []):
                if old_sequence.kind != new_sequence.kind:
                    continue
                if new_sequence.elements[new_index_in_sequence].weight <= 0:
                    continue

                def key_at(sequence, index):
                    element = sequence.elements[index]
                    return element_key(element, tier)

                back = 0
                while (
                    old_index - back - 1 >= 0
                    and new_index_in_sequence - back - 1 >= 0
                    and key_at(old_sequence, old_index - back - 1) == key_at(new_sequence, new_index_in_sequence - back - 1)
                ):
                    back += 1
                forward = 0
                while (
                    old_index + forward + 1 < len(old_sequence.elements)
                    and new_index_in_sequence + forward + 1 < len(new_sequence.elements)
                    and key_at(old_sequence, old_index + forward + 1) == key_at(new_sequence, new_index_in_sequence + forward + 1)
                ):
                    forward += 1
                first_old = old_index - back
                first_new = new_index_in_sequence - back
                length = back + forward + 1
                pairs = [
                    (old_sequence.elements[first_old + offset], new_sequence.elements[first_new + offset])
                    for offset in range(length)
                ]
                signature = (
                    tuple(id(pair[0]) for pair in pairs),
                    tuple(id(pair[1]) for pair in pairs),
                )
                found[signature] = Candidate(tier, pairs)
    return list(found.values())


def match_elements(
    sequences: list[SequenceInfo],
    tiers: tuple[CandidateTier, ...] = ("normalized", "renamed"),
) -> tuple[list[tuple[Element, Element]], list[MoveEntry]]:
    blocked: BySide[set[int]] = BySide(old=set(), new=set())
    accepted_pairs: list[tuple[Element, Element]] = []
    accepted_runs: list[MoveEntry] = []

    def free(element: Element) -> bool:
        return element.block_id not in blocked[element.side]

    heap: list[tuple[tuple[int, int, int, int, str, int, str, int, int], int, Candidate]] = []
    counter = 0

    def push(candidate: Candidate):
        nonlocal counter
        if not candidate.pairs or candidate.weight < candidate.threshold:
            return
        heapq.heappush(heap, (candidate.ordering(counter), counter, candidate))
        counter += 1

    for tier in tiers:
        for candidate in generate_candidates(sequences, tier):
            push(candidate)

    while heap:
        _, _, candidate = heapq.heappop(heap)
        conflicts = [not free(old) or not free(new) for old, new in candidate.pairs]
        if any(conflicts):
            start = None
            for index, pair_blocked in enumerate([*conflicts, True]):
                if not pair_blocked and start is None:
                    start = index
                elif pair_blocked and start is not None:
                    subrun = Candidate(candidate.tier, candidate.pairs[start:index])
                    push(subrun)
                    start = None
            continue
        for pair in candidate.pairs:
            accepted_pairs.append(pair)
            for element in pair:
                blocked[element.side].add(element.block_id)
                blocked[element.side].update(element.related_ids)
        first_old, first_new = candidate.pairs[0]
        last_old, last_new = candidate.pairs[-1]
        if candidate.tier != "loose":
            accepted_runs.append(MoveEntry(  # type: ignore[call-arg]  # pydantic populate_by_name accepts from_
                tier=candidate.tier,
                weight=candidate.weight,
                from_=LineRange(path=first_old.path, start=first_old.span[0], end=last_old.span[1]),
                to=LineRange(path=first_new.path, start=first_new.span[0], end=last_new.span[1]),
            ))
    return accepted_pairs, accepted_runs


def unmatched_loose_pairs(
    sequences: list[SequenceInfo],
    strict_pairs: list[tuple[Element, Element]],
) -> list[tuple[Element, Element]]:
    matched = {id(element) for pair in strict_pairs for element in pair}
    filtered = []
    for sequence in sequences:
        elements = [element for element in sequence.elements if id(element) not in matched]
        if elements:
            filtered.append(SequenceInfo(sequence.kind, sequence.side, sequence.file_key, elements))
    pairs, _runs = match_elements(filtered, tiers=("loose",))
    return pairs


@dataclass(frozen=True, slots=True)
class ImportAliasCandidate:
    priority: int
    old_path: str
    old_line: int
    new_path: str
    new_line: int
    old: ImportAliasInfo
    new: ImportAliasInfo


@dataclass(frozen=True, slots=True)
class RenameRelation:
    old: str
    new: str
    evidence: RenameEvidence


def import_alias_key(info: ImportAliasInfo, rename_map: dict[str, str]) -> tuple[str, str, str | None]:
    name = info.name
    asname = info.asname
    if info.side == "old":
        name = rename_map.get(name, name)
        if asname is not None:
            asname = rename_map.get(asname, asname)
    kind = "from" if info.from_import else "import"
    return kind, name, asname


def match_import_aliases(
    files: list[FileDiff],
    code_pairs: list[tuple[Element, Element]],
    rename_map: dict[str, str],
) -> list[tuple[ImportAliasInfo, ImportAliasInfo]]:
    aliases: list[ImportAliasInfo] = []
    for file in files:
        if not file.python or file.parse_error:
            continue
        for side in ("old", "new"):
            info = file.sides.get(side)
            if info is None:
                continue
            changed = file.removed if side == "old" else file.added
            for alias in info.imports:
                if alias.lines and alias.lines <= changed:
                    aliases.append(alias)

    by_key: dict[tuple[str, str, str | None], BySide[list[ImportAliasInfo]]] = defaultdict(lambda: BySide(old=[], new=[]))
    for alias in aliases:
        by_key[import_alias_key(alias, rename_map)][alias.side].append(alias)

    exchanged = {(old.file_key, new.file_key) for old, new in code_pairs}
    candidates = []
    for sides in by_key.values():
        for old in sides["old"]:
            for new in sides["new"]:
                if old.file_key == new.file_key:
                    priority = 0
                elif (old.file_key, new.file_key) in exchanged:
                    priority = 1
                else:
                    priority = 2
                candidates.append(ImportAliasCandidate(priority, old.path, old.span[0], new.path, new.span[0], old, new))
    candidates.sort(key=lambda item: (item.priority, item.old_path, item.old_line, item.new_path, item.new_line))

    matched_old = set()
    matched_new = set()
    matches = []
    for candidate in candidates:
        old = candidate.old
        new = candidate.new
        if id(old) in matched_old or id(new) in matched_new:
            continue
        matched_old.add(id(old))
        matched_new.add(id(new))
        matches.append((old, new))
    return matches


def import_move_entries(matches: list[tuple[ImportAliasInfo, ImportAliasInfo]]) -> list[MoveEntry]:
    return [
        MoveEntry(  # type: ignore[call-arg]  # pydantic populate_by_name accepts from_
            tier="import",
            weight=0,
            from_=LineRange(path=old.path, start=old.span[0], end=old.span[1]),
            to=LineRange(path=new.path, start=new.span[0], end=new.span[1]),
        )
        for old, new in matches
    ]


def import_moved_lines(
    files: list[FileDiff], matches: list[tuple[ImportAliasInfo, ImportAliasInfo]],
) -> dict[tuple[int, str], set[int]]:
    matched_ids = {id(alias) for pair in matches for alias in pair}
    result: dict[tuple[int, str], set[int]] = defaultdict(set)
    for file_index, file in enumerate(files):
        if not file.python or file.parse_error:
            continue
        for side in ("old", "new"):
            info = file.sides.get(side)
            if info is None or not info.imports:
                continue
            changed = file.removed if side == "old" else file.added
            statements: dict[int, list[ImportAliasInfo]] = defaultdict(list)
            for alias in info.imports:
                statements[alias.statement_id].append(alias)
            for aliases in statements.values():
                lines = set().union(*(set(alias.statement_lines) for alias in aliases))
                for line in lines & changed:
                    touching = [alias for alias in aliases if line in alias.lines]
                    if touching:
                        line_moved = all(id(alias) in matched_ids for alias in touching)
                    else:
                        line_moved = any(id(alias) in matched_ids for alias in aliases)
                    if line_moved:
                        result[(file_index, side)].add(line)
    return result


def renumber_block_ids(sequences: list[SequenceInfo]) -> None:
    mapping: dict[int, int] = {}
    next_id = 1

    def remap(identifier: int) -> int:
        nonlocal next_id
        if identifier not in mapping:
            mapping[identifier] = next_id
            next_id += 1
        return mapping[identifier]

    for sequence in sequences:
        for element in sequence.elements:
            object.__setattr__(element, "block_id", remap(element.block_id))
            object.__setattr__(element, "ancestors", frozenset(remap(item) for item in element.ancestors))
            object.__setattr__(element, "related_ids", frozenset(remap(item) for item in element.related_ids))


def absorb_trivia(file: FileDiff) -> None:
    side_inputs: tuple[tuple[Side, set[int], set[int]], ...] = (
        ("old", file.removed, file.moved_removed),
        ("new", file.added, file.moved_added),
    )
    for side, changed, moved in side_inputs:
        if not changed:
            continue
        side_data = file.sides.get(side)
        code = side_data.code_lines if side_data is not None else None
        texts = file.removed_text if side == "old" else file.added_text
        ordered = sorted(changed)
        blocks = []
        block = []
        previous = None
        for line in ordered:
            if previous is not None and line != previous + 1:
                blocks.append(block)
                block = []
            block.append(line)
            previous = line
        if block:
            blocks.append(block)
        for lines in blocks:
            def trivia(line: int) -> bool:
                if code is not None:
                    return line not in code
                return alnum_weight(texts.get(line, "")) == 0

            nontrivia = [line for line in lines if not trivia(line)]
            nontrivia_set = set(nontrivia)
            for line in lines:
                if line in nontrivia_set:
                    continue
                below_index = bisect.bisect_right(nontrivia, line)
                below = nontrivia[below_index] if below_index < len(nontrivia) else None
                above = nontrivia[below_index - 1] if below_index else None
                donor = below if below is not None else above
                if donor in moved:
                    moved.add(line)


def compute_moved_lines(
    files: list[FileDiff],
    pairs: list[tuple[Element, Element]],
    import_matches: list[tuple[ImportAliasInfo, ImportAliasInfo]] | None = None,
) -> None:
    removed_elements: dict[str, list[Element]] = defaultdict(list)
    added_elements: dict[str, list[Element]] = defaultdict(list)
    for old, new in pairs:
        removed_elements[old.file_key].append(old)
        added_elements[new.file_key].append(new)
    for file in files:
        file.moved_added = set()
        file.moved_removed = set()
        for element in removed_elements.get(file.path, []):
            file.moved_removed.update(element.lines & file.removed)
        for element in added_elements.get(file.path, []):
            file.moved_added.update(element.lines & file.added)
    if import_matches is not None:
        for (file_index, side), lines in import_moved_lines(files, import_matches).items():
            file = files[file_index]
            if side == "old":
                file.moved_removed.update(lines & file.removed)
            else:
                file.moved_added.update(lines & file.added)
    for file in files:
        absorb_trivia(file)


@dataclass(frozen=True, slots=True)
class FunctionRecord:
    side: Side
    file_key: str
    file_index: int
    old_path: str
    qualname: str
    identity: tuple[int, str]
    span: tuple[int, int]
    all_code: frozenset[int]
    own_lines: frozenset[int]
    positional_params: tuple[str, ...]



@dataclass(frozen=True, slots=True)
class FunctionPair:
    old: FunctionRecord
    new: FunctionRecord
    moved: bool


@dataclass(frozen=True, slots=True)
class FunctionContribution:
    old: FunctionRecord
    new: FunctionRecord
    old_moved_lines: set[int] = field(default_factory=set)
    new_moved_lines: set[int] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class OverlapCandidate:
    moved_lines: int
    old_name: str
    new_name: str
    old: FunctionRecord
    new: FunctionRecord



def compute_functions(
    files: list[FileDiff],
    pairs: list[tuple[Element, Element]],
    *,
    populate: bool = True,
) -> list[FunctionPair]:
    all_defs = []
    function_pairs: list[FunctionPair] = []
    for file in files:
        if not file.python or file.parse_error:
            file.functions = None
            continue
        if populate:
            file.functions = FunctionStats(added=[], removed=[], modified=[], moved=[])
        for side in file.sides.values():
            all_defs.extend(side.functions)

    files_by_index = {index: item for index, item in enumerate(files)}
    by_identity: dict[tuple[int, str], BySide[list[FunctionRecord]]] = {}
    for item in all_defs:
        by_identity.setdefault(item.identity, BySide(old=[], new=[]))[item.side].append(item)

    unpaired = []
    for (file_index, _qualname), sides in by_identity.items():
        file = files_by_index[file_index]
        old_items = sides["old"]
        new_items = sides["new"]
        paired_count = min(len(old_items), len(new_items))
        for index in range(paired_count):
            old = old_items[index]
            new = new_items[index]
            if populate and (old.own_lines & file.removed or new.own_lines & file.added):
                stats = file.functions
                assert stats is not None
                stats.modified.append(new.qualname)
            function_pairs.append(FunctionPair(old=old, new=new, moved=False))
        unpaired.extend(old_items[paired_count:])
        unpaired.extend(new_items[paired_count:])

    removed = [item for item in unpaired if item.side == "old"]
    added = [item for item in unpaired if item.side == "new"]
    remaining_removed = set(map(id, removed))
    remaining_added = set(map(id, added))

    span_lists: dict[tuple[Side, int], list[FunctionRecord]] = defaultdict(list)
    for item in all_defs:
        span_lists[(item.side, item.file_index)].append(item)
    span_index = {}
    for key, items in span_lists.items():
        ordered = sorted(items, key=lambda item: (item.span[0], -item.span[1], item.qualname))
        roots = []
        children = defaultdict(list)
        stack: list[FunctionRecord] = []
        for item in ordered:
            while stack and item.span[0] > stack[-1].span[1]:
                stack.pop()
            if stack and item.span[1] <= stack[-1].span[1]:
                children[id(stack[-1])].append(item)
            else:
                roots.append(item)
            stack.append(item)
        child_index = {
            parent_id: (items, [item.span[0] for item in items])
            for parent_id, items in children.items()
        }
        span_index[key] = ((roots, [item.span[0] for item in roots]), child_index)

    def containing_defs(side: Side, file_index: int, element: Element) -> list[FunctionRecord]:
        root_info, children = span_index.get((side, file_index), (([], []), {}))
        result = []

        def descend(items: list[FunctionRecord], starts: list[int]) -> bool:
            index = bisect.bisect_right(starts, element.span[0]) - 1
            if index < 0:
                return False
            item = items[index]
            if item.span[1] < element.span[1]:
                return False
            result.append(item)
            child_items, child_starts = children.get(id(item), ([], []))
            descend(child_items, child_starts)
            return True

        descend(*root_info)
        return result

    def overlapping_defs(side: Side, file_index: int, element: Element) -> list[FunctionRecord]:
        root_info, children = span_index.get((side, file_index), (([], []), {}))
        result = []

        def visit_intervals(items: list[FunctionRecord], starts: list[int]) -> None:
            index = max(0, bisect.bisect_right(starts, element.span[0]) - 1)
            for item in items[index:]:
                if item.span[0] > element.span[1]:
                    break
                if item.span[1] < element.span[0]:
                    continue
                result.append(item)
                child_items, child_starts = children.get(id(item), ([], []))
                visit_intervals(child_items, child_starts)

        visit_intervals(*root_info)
        return result

    def contribution(old: FunctionRecord, new: FunctionRecord) -> FunctionContribution:
        key = (id(old), id(new))
        if key not in contributions:
            contributions[key] = FunctionContribution(old=old, new=new)
        return contributions[key]

    contributions: dict[tuple[int, int], FunctionContribution] = {}
    for old_element, new_element in pairs:
        if old_element.kind != "python":
            continue
        old_partner_defs = [
            item for item in containing_defs("old", old_element.file_index, old_element)
            if id(item) in remaining_removed
        ]
        new_partner_defs = [
            item for item in containing_defs("new", new_element.file_index, new_element)
            if id(item) in remaining_added
        ]
        overlapping_old = [
            item for item in overlapping_defs("old", old_element.file_index, old_element)
            if id(item) in remaining_removed
        ]
        overlapping_new = [
            item for item in overlapping_defs("new", new_element.file_index, new_element)
            if id(item) in remaining_added
        ]
        for new in new_partner_defs:
            for old in overlapping_old:
                old_lines = old.all_code & old_element.lines
                if old_lines:
                    contribution(old, new).old_moved_lines.update(old_lines)
        for old in old_partner_defs:
            for new in overlapping_new:
                new_lines = new.all_code & new_element.lines
                if new_lines:
                    contribution(old, new).new_moved_lines.update(new_lines)

    overlap_candidates: list[OverlapCandidate] = []
    for contribution_item in contributions.values():
        old = contribution_item.old
        new = contribution_item.new
        old_moved = len(contribution_item.old_moved_lines)
        new_moved = len(contribution_item.new_moved_lines)
        if old.all_code and new.all_code:
            old_ratio = old_moved / len(old.all_code)
            new_ratio = new_moved / len(new.all_code)
            if old_ratio >= 0.7 and new_ratio >= 0.7:
                overlap_candidates.append(OverlapCandidate(old_moved, old.qualname, new.qualname, old, new))
    overlap_candidates.sort(key=lambda item: (
        -item.moved_lines, item.old_name, item.new_name, item.old.file_key, item.old.span, item.new.file_key, item.new.span,
    ))
    for candidate in overlap_candidates:
        old = candidate.old
        new = candidate.new
        if id(old) in remaining_removed and id(new) in remaining_added:
            remaining_removed.remove(id(old))
            remaining_added.remove(id(new))
            if populate:
                destination = files_by_index[new.file_index]
                stats = destination.functions
                assert stats is not None
                stats.moved.append(FunctionMove(  # type: ignore[call-arg]  # pydantic populate_by_name accepts from_
                    from_=f"{old.old_path}::{old.qualname}",
                    to=new.qualname,
                ))
            function_pairs.append(FunctionPair(old=old, new=new, moved=True))

    leftover_removed = [item for item in removed if id(item) in remaining_removed]
    leftover_added = [item for item in added if id(item) in remaining_added]
    for old in list(leftover_removed):
        same_old = [item for item in leftover_removed if item.qualname == old.qualname]
        same_new = [item for item in leftover_added if item.qualname == old.qualname]
        if len(same_old) == 1 and len(same_new) == 1:
            new = same_new[0]
            if new.file_key != old.file_key and id(new) in remaining_added:
                remaining_removed.remove(id(old))
                remaining_added.remove(id(new))
                if populate:
                    destination = files_by_index[new.file_index]
                    stats = destination.functions
                    assert stats is not None
                    stats.moved.append(FunctionMove(  # type: ignore[call-arg]  # pydantic populate_by_name accepts from_
                        from_=f"{old.old_path}::{old.qualname}",
                        to=new.qualname,
                    ))
                function_pairs.append(FunctionPair(old=old, new=new, moved=True))

    if populate:
        for item in removed:
            if id(item) in remaining_removed:
                file = files_by_index[item.file_index]
                stats = file.functions
                assert stats is not None
                stats.removed.append(item.qualname)
        for item in added:
            if id(item) in remaining_added:
                file = files_by_index[item.file_index]
                stats = file.functions
                assert stats is not None
                stats.added.append(item.qualname)

    for file in files:
        if populate and file.functions is not None:
            file.functions.added.sort()
            file.functions.removed.sort()
            file.functions.modified.sort()
    return function_pairs


@dataclass(frozen=True, slots=True)
class DefinitionInfo:
    side: Side
    file_key: str
    path: str
    name: str
    qualified: bool
    key: str


def definition_rename_evidence(definitions: list[DefinitionInfo]) -> list[RenameRelation]:
    grouped: dict[str, BySide[list[DefinitionInfo]]] = defaultdict(lambda: BySide(old=[], new=[]))
    for definition in definitions:
        if definition.qualified:
            grouped[definition.key][definition.side].append(definition)
    relations = []
    for sides in grouped.values():
        if len(sides["old"]) == 1 and len(sides["new"]) == 1:
            old = sides["old"][0]
            new = sides["new"][0]
            if old.name != new.name:
                relations.append(RenameRelation(old.name, new.name, "definition"))
    return relations


def function_pair_rename_evidence(function_pairs: list[FunctionPair]) -> list[RenameRelation]:
    relations = []
    for pair in function_pairs:
        old = pair.old
        new = pair.new
        old_name = re.sub(r"#\d+$", "", old.qualname.split(".")[-1])
        new_name = re.sub(r"#\d+$", "", new.qualname.split(".")[-1])
        if old_name != new_name:
            relations.append(RenameRelation(old_name, new_name, "function-pair"))
        old_params = old.positional_params
        new_params = new.positional_params
        if len(old_params) == len(new_params):
            for old_param, new_param in zip(old_params, new_params):
                if old_param != new_param:
                    relations.append(RenameRelation(old_param, new_param, "parameter"))
    return relations


def sanitize_renames(
    relations: list[RenameRelation],
    defined_names: BySide[set[str]],
) -> tuple[dict[str, str], list[RenameEntry]]:
    first_evidence: dict[tuple[str, str], RenameEvidence] = {}
    ordered_relations = []
    for relation in relations:
        old = relation.old
        new = relation.new
        if old == new:
            continue
        key = (old, new)
        if key not in first_evidence:
            first_evidence[key] = relation.evidence
            ordered_relations.append(key)

    new_by_old: dict[str, set[str]] = defaultdict(set)
    old_by_new: dict[str, set[str]] = defaultdict(set)
    for old, new in ordered_relations:
        new_by_old[old].add(new)
        old_by_new[new].add(old)
    invalid_old = {old for old, targets in new_by_old.items() if len(targets) > 1}
    invalid_new = {new for new, sources in old_by_new.items() if len(sources) > 1}

    rename_map: dict[str, str] = {}
    output: list[RenameEntry] = []
    for old, new in ordered_relations:
        if old in invalid_old or new in invalid_new:
            continue
        if old in defined_names["new"] or new in defined_names["old"]:
            continue
        if old in rename_map:
            continue
        rename_map[old] = new
        output.append(RenameEntry(from_=old, to=new, evidence=first_evidence[(old, new)]))  # type: ignore[call-arg]  # pydantic populate_by_name accepts from_
    output.sort(key=lambda item: (item.from_, item.to, item.evidence))
    return rename_map, output


class QuotedAnnotationResolver(CstResolver):
    """Approximate metadata for an expression parsed out of a quoted annotation."""

    def __init__(self, resolver: CstResolver, original: cst.CSTNode):
        self.resolver = resolver
        self.original = original
        self.scope = resolver.scope_for(original)
        self._typing_aliases = resolver.typing_aliases
        self._other_star = resolver.other_star
        self._typing_star = resolver.typing_star
        self._functools_star = resolver.functools_star
        self.type_names: set[str] = set()
        ancestor = resolver.parent(original)
        seen = set()
        while ancestor is not None and id(ancestor) not in seen:
            seen.add(id(ancestor))
            type_parameters = getattr(ancestor, "type_parameters", None)
            if type_parameters is not None:
                for parameter in type_parameters.params:
                    inner = parameter.param
                    if isinstance(inner, (cst.TypeVar, cst.ParamSpec, cst.TypeVarTuple)):
                        self.type_names.add(inner.name.value)
            ancestor = resolver.parent(ancestor)

    def walrus_local(self, node: cst.Name) -> bool:
        return False

    def parent(self, node: cst.CSTNode) -> None:
        return None

    def position(self, node: cst.CSTNode) -> None:
        return None

    def scope_for(self, node: cst.CSTNode) -> Scope | None:
        return self.scope

    def qualified(self, node: cst.CSTNode) -> set[QualifiedName]:
        dotted = CstResolver.dotted(node)
        if dotted is None:
            return set()
        if dotted in self.type_names:
            return {QualifiedName(dotted, QualifiedNameSource.LOCAL)}
        parts = dotted.split(".")
        first, rest = parts[0], parts[1:]
        if first in self.resolver.typing_aliases:
            prefix = self.resolver.typing_aliases[first]
            full = ".".join([*prefix.split("."), *rest] if prefix else rest)
            if full in {"Optional", "Union", "List", "Dict", "Set", "FrozenSet", "Tuple", "Type"}:
                return {QualifiedName(f"typing.{full}", QualifiedNameSource.IMPORT)}
        return set()


def update_renamed_keys(files: list[FileDiff], rename_map: dict[str, str]) -> None:
    for file in files:
        if not file.python or file.parse_error:
            continue
        for side in ("old", "new"):
            info = file.sides.get(side)
            if info is None:
                continue
            for sequence in info.sequences:
                for element in sequence.elements:
                    object.__setattr__(element, "renamed", key_digest(apply_rename_markers(element.renamed_source, rename_map, side)))



INDEX_FORMAT = 1
DEFAULT_INDEX_DIR = Path.home() / "pr-dashboard" / "cache" / "blobs"
DUPLICATE_WINDOW = 4
DUPLICATE_MIN_WEIGHT = 100
MAX_INDEX_BLOB = 1024 * 1024


def _blob_index_message_class():
    file_proto = descriptor_pb2.FileDescriptorProto()
    file_proto.name = "pr_dashboard_blob_index.proto"
    file_proto.package = "prdashboard"
    file_proto.syntax = "proto3"
    message = file_proto.message_type.add()
    message.name = "BlobIndex"

    def add_field(name: str, number: int, field_type: int, repeated: bool = False) -> None:
        item = message.field.add()
        item.name = name
        item.number = number
        item.type = field_type
        item.label = (
            descriptor_pb2.FieldDescriptorProto.LABEL_REPEATED
            if repeated else descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
        )

    add_field("format", 1, descriptor_pb2.FieldDescriptorProto.TYPE_UINT32)
    add_field("unit_hashes", 2, descriptor_pb2.FieldDescriptorProto.TYPE_FIXED64, True)
    add_field("unit_weights", 3, descriptor_pb2.FieldDescriptorProto.TYPE_UINT32, True)
    add_field("unit_start_lines", 4, descriptor_pb2.FieldDescriptorProto.TYPE_UINT32, True)
    add_field("unit_end_lines", 5, descriptor_pb2.FieldDescriptorProto.TYPE_UINT32, True)
    add_field("shingle_hashes", 6, descriptor_pb2.FieldDescriptorProto.TYPE_FIXED64, True)
    pool = descriptor_pool.DescriptorPool()
    file_descriptor = pool.Add(file_proto)
    return message_factory.GetMessageClass(file_descriptor.message_types_by_name["BlobIndex"])


BlobIndexMessage = _blob_index_message_class()


@dataclass(frozen=True, slots=True)
class BlobIndexData:
    unit_hashes: array
    unit_weights: array
    unit_start_lines: array
    unit_end_lines: array
    shingle_hashes: array


@dataclass(frozen=True, slots=True)
class DuplicateUnit:
    canonical: str
    weight: int
    start_line: int
    end_line: int


@dataclass(frozen=True, slots=True)
class IndexWindow:
    index: int
    hash_value: int
    start_line: int
    end_line: int


@dataclass(frozen=True, slots=True)
class ChangedWindow:
    index: int
    hash_value: int
    start_line: int
    end_line: int
    eligible: bool
    lines: frozenset[int]


@dataclass(frozen=True, slots=True)
class ChangedFileWindows:
    file: FileDiff
    code: set[int]
    windows: list[ChangedWindow]


@dataclass(frozen=True, slots=True)
class Occurrence:
    entry_index: int
    window_index: int


@dataclass(frozen=True, slots=True)
class OccurrenceDetails:
    path: str
    start_line: int
    end_line: int
    eligible: bool


@dataclass(frozen=True, slots=True)
class DuplicateSource:
    path: str
    start_line: int
    end_line: int


@dataclass(frozen=True, slots=True)
class DuplicatedWindow:
    start_line: int
    end_line: int
    source: DuplicateSource
    lines: frozenset[int]


@dataclass(frozen=True, slots=True)
class WindowOwner:
    entry: "CorpusEntry | None"
    changed_file: FileDiff | None
    changed_windows: list[ChangedWindow] | None


@dataclass(frozen=True, slots=True)
class LsTreeEntry:
    mode: str
    oid: str
    path: str


@dataclass(frozen=True, slots=True)
class BlobCheck:
    size: int


@dataclass(frozen=True, slots=True)
class IndexWorkerItem:
    oid: str
    kind: BlobKind
    payload: bytes


@dataclass(frozen=True, slots=True)
class IndexedBlobResult:
    oid: str
    kind: BlobKind
    index: BlobIndexData


@dataclass(frozen=True, slots=True)
class CorpusEntry:
    oid: str
    path: str
    kind: BlobKind
    index: BlobIndexData
    changed: bool = False


_BLOB_INDEX_CACHE: dict[tuple[str, BlobKind], BlobIndexData] = {}


def unsigned_hash(text: str) -> int:
    return int.from_bytes(hashlib.blake2b(text.encode(), digest_size=8).digest(), "big")


def window_hash(unit_hashes: Sequence[int]) -> int:
    payload = struct.pack("<4Q", *unit_hashes)
    return int.from_bytes(hashlib.blake2b(payload, digest_size=8).digest(), "big")


def python_logical_units(text: str) -> list[DuplicateUnit] | None:
    units = []
    current: list[tokenize.TokenInfo] = []
    start_line: int | None = None
    opening = {"(": ")", "[": "]", "{": "}"}

    def finish(end_line: int) -> None:
        nonlocal current, start_line
        if start_line is None or not current:
            current = []
            start_line = None
            return
        entries: list[tuple[str, tokenize.TokenInfo]] = []
        stack: list[tuple[int, bool]] = []
        comma_counts: dict[int, int] = defaultdict(int)
        bracket_serial = 0

        def preceded_by_value_token() -> bool:
            if not entries:
                return False
            previous, previous_token = entries[-1]
            return (
                previous in {")", "]"}
                or previous_token.type == tokenize.STRING
                or (previous_token.type == tokenize.NAME and not keyword.iskeyword(previous))
            )

        for token in current:
            value = token.string
            if token.type == tokenize.OP and value in opening:
                bracket_serial += 1
                if value == "(":
                    keep_single_comma = not preceded_by_value_token()
                elif value == "[":
                    keep_single_comma = preceded_by_value_token()
                else:
                    keep_single_comma = False
                stack.append((bracket_serial, keep_single_comma))
            elif token.type == tokenize.OP and value == "," and stack:
                comma_counts[stack[-1][0]] += 1
            elif token.type == tokenize.OP and value in ")]}" and stack:
                bracket, keep_single_comma = stack.pop()
                if entries and entries[-1][0] == "," and (comma_counts[bracket] > 1 or not keep_single_comma):
                    entries.pop()
            entries.append((value, token))
        canonical = "\x00".join(value for value, _token in entries)
        first = entries[0][0] if entries else ""
        if first not in {"import", "from"}:
            units.append(DuplicateUnit(canonical, alnum_weight(canonical), start_line, end_line))
        current = []
        start_line = None

    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        if token.type in {tokenize.COMMENT, tokenize.NL, tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING}:
            continue
        if token.type == tokenize.ENDMARKER:
            break
        if start_line is None:
            start_line = token.start[0]
        if token.type == tokenize.NEWLINE:
            finish(token.end[0])
            continue
        value = token.string
        if token.type == tokenize.STRING:
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", SyntaxWarning)
                    value = repr(ast_module.literal_eval(token.string))
            except (ValueError, SyntaxError, MemoryError, RecursionError):
                value = token.string
        current.append(token._replace(string=value))
    return units


def text_lines(text: str) -> list[str]:
    return [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]


def text_units(text: str) -> list[DuplicateUnit]:
    result = []
    for number, line in enumerate(text_lines(text), 1):
        stripped = line.strip()
        if not stripped:
            continue
        canonical = re.sub(r"\s+", " ", stripped)
        first = canonical.split(" ", 1)[0]
        if first not in {"import", "from"}:
            result.append(DuplicateUnit(canonical, alnum_weight(canonical), number, number))
    return result


def blob_index_for_text(text: str, is_python: bool) -> BlobIndexData:
    units = None
    if is_python:
        try:
            units = python_logical_units(text)
        except (tokenize.TokenError, IndentationError, SyntaxError):
            units = None
    if units is None:
        units = text_units(text)
    hashes = array("Q", (unsigned_hash(unit.canonical) for unit in units))
    weights = array("I", (unit.weight for unit in units))
    starts = array("I", (unit.start_line for unit in units))
    ends = array("I", (unit.end_line for unit in units))
    shingles = array("Q", (
        window_hash(hashes[index:index + DUPLICATE_WINDOW])
        for index in range(max(0, len(hashes) - DUPLICATE_WINDOW + 1))
    ))
    return BlobIndexData(hashes, weights, starts, ends, shingles)


def blob_index_path(index_dir: Path, oid: str, kind: BlobKind) -> Path:
    return index_dir / oid[:2] / f"{oid}.{kind}.pb"


def valid_blob_index(data: BlobIndexData) -> bool:
    count = len(data.unit_hashes)
    return (
        len(data.unit_weights) == count
        and len(data.unit_start_lines) == count
        and len(data.unit_end_lines) == count
        and len(data.shingle_hashes) == max(0, count - DUPLICATE_WINDOW + 1)
    )


def read_blob_index(index_dir: Path, oid: str, kind: BlobKind) -> BlobIndexData | None:
    key = (oid, kind)
    if key in _BLOB_INDEX_CACHE:
        return _BLOB_INDEX_CACHE[key]
    path = blob_index_path(index_dir, oid, kind)
    try:
        message = BlobIndexMessage()
        message.ParseFromString(path.read_bytes())
        if message.format != INDEX_FORMAT:
            return None
        data = BlobIndexData(
            array("Q", message.unit_hashes),
            array("I", message.unit_weights),
            array("I", message.unit_start_lines),
            array("I", message.unit_end_lines),
            array("Q", message.shingle_hashes),
        )
        if not valid_blob_index(data):
            return None
    except (OSError, ValueError, DecodeError):
        return None
    _BLOB_INDEX_CACHE[key] = data
    return data


def write_bytes_atomic(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    wrapped = False
    try:
        handle = os.fdopen(fd, "wb")
        wrapped = True
        with handle:
            handle.write(payload)
        os.replace(temporary, path)
    except BaseException:
        if not wrapped:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def write_blob_index(index_dir: Path, oid: str, kind: BlobKind, data: BlobIndexData) -> None:
    message = BlobIndexMessage()
    message.format = INDEX_FORMAT
    message.unit_hashes.extend(data.unit_hashes)
    message.unit_weights.extend(data.unit_weights)
    message.unit_start_lines.extend(data.unit_start_lines)
    message.unit_end_lines.extend(data.unit_end_lines)
    message.shingle_hashes.extend(data.shingle_hashes)
    write_bytes_atomic(blob_index_path(index_dir, oid, kind), message.SerializeToString())
    _BLOB_INDEX_CACHE[(oid, kind)] = data


def index_blob_worker(items: list[IndexWorkerItem]) -> list[IndexedBlobResult]:
    output = []
    for item in items:
        text = item.payload.decode("utf-8", errors="replace")
        output.append(IndexedBlobResult(item.oid, item.kind, blob_index_for_text(text, item.kind == "py")))
    return output


def index_missing_blobs(
    index_dir: Path,
    items: list[IndexWorkerItem],
) -> dict[tuple[str, BlobKind], BlobIndexData]:
    if not items:
        return {}
    chunks = [items[index:index + 100] for index in range(0, len(items), 100)]
    results = []
    if len(items) > 500 and len(chunks) > 1:
        try:
            context = multiprocessing.get_context()
            with ProcessPoolExecutor(max_workers=min(len(chunks), os.cpu_count() or 1), mp_context=context) as executor:
                for chunk_result in executor.map(index_blob_worker, chunks, chunksize=1):
                    results.extend(chunk_result)
        except (BrokenProcessPool, OSError):
            results = []
    if not results:
        for chunk in chunks:
            results.extend(index_blob_worker(chunk))
    output = {}
    for result in results:
        write_blob_index(index_dir, result.oid, result.kind, result.index)
        output[(result.oid, result.kind)] = result.index
    return output


def parse_ls_tree(output: str) -> list[LsTreeEntry]:
    entries = []
    for item in output.split("\0"):
        if not item:
            continue
        metadata, _tab, path = item.partition("\t")
        parts = metadata.split()
        if len(parts) >= 3:
            entries.append(LsTreeEntry(mode=parts[0], oid=parts[2], path=path))
    return entries


def batch_check_blobs(toplevel: Path, oids: list[str], *, runner: Runner = subprocess.run, no_lazy: bool = True) -> dict[str, BlobCheck | None]:
    if not oids:
        return {}
    result = run_git(
        toplevel,
        ["cat-file", "--batch-check"],
        input_data="\n".join(oids) + "\n",
        runner=runner,
        no_lazy=no_lazy,
    )
    if result.returncode != 0:
        raise CodeStatsUnavailable(f"corpus read failed: {_stderr_line(result)}")
    output: dict[str, BlobCheck | None] = {}
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[1] == "blob":
            try:
                output[parts[0]] = BlobCheck(size=int(parts[2]))
            except ValueError:
                output[parts[0]] = None
        elif len(parts) >= 2 and parts[1] == "missing":
            output[parts[0]] = None
    return output


def batch_read_blobs(toplevel: Path, oids: list[str], *, runner: Runner = subprocess.run) -> tuple[dict[str, bytes], set[str]]:
    if not oids:
        return {}, set()
    result = run_git(
        toplevel,
        ["cat-file", "--batch"],
        input_data="\n".join(oids) + "\n",
        text=False,
        timeout=300,
        runner=runner,
        no_lazy=True,
    )
    if result.returncode != 0:
        raise CodeStatsUnavailable(f"corpus read failed: {_stderr_line(result)}")
    payload = result.stdout
    if isinstance(payload, str):
        payload = payload.encode()
    output = {}
    missing = set()
    position = 0
    while position < len(payload):
        newline = payload.find(b"\n", position)
        if newline < 0:
            break
        header = payload[position:newline].decode("utf-8", errors="replace").split()
        position = newline + 1
        if len(header) >= 2 and header[1] == "missing":
            missing.add(header[0])
            continue
        if len(header) < 3:
            break
        try:
            size = int(header[2])
        except ValueError:
            break
        content = payload[position:position + size]
        output[header[0]] = content
        position += size
        if position < len(payload) and payload[position:position + 1] == b"\n":
            position += 1
    return output, missing


def git_major_minor(toplevel: Path, *, runner: Runner = subprocess.run) -> tuple[int, int] | None:
    result = run_git(toplevel, ["--version"], runner=runner)
    match = re.search(r"(\d+)\.(\d+)", result.stdout or "")
    return (int(match.group(1)), int(match.group(2))) if match else None


def partial_clone_needs_skip(toplevel: Path, *, runner: Runner = subprocess.run) -> bool:
    config = run_git(toplevel, ["config", "--get", "extensions.partialClone"], runner=runner)
    if config.returncode != 0 or not config.stdout.strip():
        return False
    version = git_major_minor(toplevel, runner=runner)
    return version is None or version < (2, 44)


def head_code_lines(file: FileDiff, text: str, is_python: bool) -> set[int]:
    if not is_python:
        return {number for number, line in enumerate(text_lines(text), 1) if line.strip()}
    side = file.sides.get("new")
    if side is not None:
        return set(side.code_lines)
    try:
        return _code_lines(text)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return {number for number, line in enumerate(text_lines(text), 1) if line.strip()}


def load_duplicate_corpus(
    toplevel: Path,
    head_oid: str,
    files: list[FileDiff],
    index_dir: Path,
    *,
    runner: Runner = subprocess.run,
) -> tuple[list[CorpusEntry], str | None]:
    if partial_clone_needs_skip(toplevel, runner=runner):
        return [], "partial clone"
    tree = run_git(toplevel, ["ls-tree", "-r", "-z", "--full-tree", head_oid], runner=runner, no_lazy=True)
    if tree.returncode != 0:
        return [], f"corpus read failed: {_stderr_line(tree)}"
    entries = []
    seen_oids = []
    seen_oid_set = set()
    for tree_entry in parse_ls_tree(tree.stdout):
        if tree_entry.mode in {"120000", "160000"}:
            continue
        entries.append(tree_entry)
        if tree_entry.oid not in seen_oid_set:
            seen_oid_set.add(tree_entry.oid)
            seen_oids.append(tree_entry.oid)
    checks = batch_check_blobs(toplevel, seen_oids, runner=runner)
    missing = sum(1 for oid in seen_oids if checks.get(oid) is None)
    if missing:
        return [], f"partial clone: {missing} blobs unavailable"

    changed_content = {
        file.path: file.new_content
        for file in files
        if file.status != "D" and not file.binary and not file.symlink and file.new_content is not None
    }
    loaded: dict[tuple[str, BlobKind], BlobIndexData] = {}
    missing_kinds: dict[str, set[BlobKind]] = defaultdict(set)
    binary_oids = set()
    for tree_entry in entries:
        oid = tree_entry.oid
        path = tree_entry.path
        check = checks.get(oid)
        if check is None or check.size > MAX_INDEX_BLOB:
            continue
        is_python = Path(path).suffix in PYTHON_SUFFIXES
        kind = index_kind(is_python)
        if path in changed_content:
            payload = changed_content[path].encode("utf-8", errors="replace")
            if b"\0" in payload[:8192]:
                continue
            loaded[(oid, kind)] = blob_index_for_text(changed_content[path], is_python)
            continue
        cached = read_blob_index(index_dir, oid, kind)
        if cached is not None:
            loaded[(oid, kind)] = cached
        else:
            missing_kinds[oid].add(kind)

    read_oids = sorted(missing_kinds)
    contents, read_missing = batch_read_blobs(toplevel, read_oids, runner=runner)
    missing = len(read_missing | {oid for oid in read_oids if oid not in contents and oid not in read_missing})
    if missing:
        return [], f"partial clone: {missing} blobs unavailable"
    index_items = []
    for oid, kinds in missing_kinds.items():
        payload = contents[oid]
        if b"\0" in payload[:8192]:
            binary_oids.add(oid)
            payload = b""
        for kind in sorted(kinds):
            index_items.append(IndexWorkerItem(oid=oid, kind=kind, payload=payload))

    loaded.update(index_missing_blobs(index_dir, index_items))

    output = []
    changed_paths = set(changed_content)
    for tree_entry in entries:
        oid = tree_entry.oid
        path = tree_entry.path
        check = checks.get(oid)
        if check is None or check.size > MAX_INDEX_BLOB or oid in binary_oids:
            continue
        is_python = Path(path).suffix in PYTHON_SUFFIXES
        kind = index_kind(is_python)
        data = loaded.get((oid, kind))
        if data is not None:
            output.append(CorpusEntry(oid=oid, path=path, kind=kind, index=data, changed=path in changed_paths))
    return output, None


def index_windows(data: BlobIndexData) -> list[IndexWindow]:
    count = len(data.shingle_hashes)
    return [
        IndexWindow(
            index=index,
            hash_value=data.shingle_hashes[index],
            start_line=data.unit_start_lines[index],
            end_line=data.unit_end_lines[index + DUPLICATE_WINDOW - 1],
        )
        for index in range(count)
    ]


def absorb_duplicated_trivia(file: FileDiff, duplicated: set[int], code: set[int]) -> None:
    if not file.added:
        return
    ordered = sorted(file.added)
    blocks = []
    block = []
    previous = None
    for line in ordered:
        if previous is not None and line != previous + 1:
            blocks.append(block)
            block = []
        block.append(line)
        previous = line
    if block:
        blocks.append(block)
    for lines in blocks:
        nontrivia = [line for line in lines if line in code]
        if not nontrivia:
            continue
        nontrivia_set = set(nontrivia)
        for line in lines:
            if line in nontrivia_set or line in file.moved_added:
                continue
            below_index = bisect.bisect_right(nontrivia, line)
            below = nontrivia[below_index] if below_index < len(nontrivia) else None
            above = nontrivia[below_index - 1] if below_index else None
            donor = below if below is not None else above
            if donor in duplicated:
                duplicated.add(line)


def compute_duplicates(
    toplevel: Path,
    head_oid: str,
    files: list[FileDiff],
    index_dir: Path | None,
    *,
    runner: Runner = subprocess.run,
) -> tuple[list[DuplicateEntry], str | None]:
    if index_dir is None:
        index_dir = DEFAULT_INDEX_DIR
    corpus, unavailable = load_duplicate_corpus(toplevel, head_oid, files, index_dir, runner=runner)
    if unavailable is not None:
        return [], unavailable

    changed: list[ChangedFileWindows] = []
    for file in files:
        if file.status == "D" or file.binary or file.symlink or file.gitlink or file.new_content is None:
            continue
        is_python = Path(file.path).suffix in PYTHON_SUFFIXES
        kind: BlobKind = index_kind(is_python)
        data = next(
            (entry.index for entry in corpus if entry.changed and entry.path == file.path and entry.kind == kind),
            None,
        )
        if data is None:
            data = blob_index_for_text(file.new_content, is_python)
        code = head_code_lines(file, file.new_content, is_python)
        candidate = set(file.added) - set(file.moved_added)
        eligible_units = []
        for index in range(len(data.unit_hashes)):
            start = data.unit_start_lines[index]
            end = data.unit_end_lines[index]
            unit_code = {line for line in range(start, end + 1) if line in code}
            eligible_units.append(bool(unit_code) and unit_code <= candidate)
        windows = []
        for index_window in index_windows(data):
            indexes = range(index_window.index, index_window.index + DUPLICATE_WINDOW)
            weight = sum(data.unit_weights[index] for index in indexes)
            eligible = all(eligible_units[index] for index in indexes) and weight >= DUPLICATE_MIN_WEIGHT
            window_lines = frozenset(
                line
                for index in indexes
                for line in range(data.unit_start_lines[index], data.unit_end_lines[index] + 1)
            )
            windows.append(ChangedWindow(
                index=index_window.index,
                hash_value=index_window.hash_value,
                start_line=index_window.start_line,
                end_line=index_window.end_line,
                eligible=eligible,
                lines=window_lines,
            ))
        changed.append(ChangedFileWindows(file=file, code=code, windows=windows))

    query_hashes = {
        window.hash_value
        for changed_file in changed
        for window in changed_file.windows
        if window.eligible
    }
    all_entries: list[WindowOwner] = []
    occurrence_positions: dict[int, list[Occurrence]] = defaultdict(list)
    for entry in corpus:
        if entry.changed:
            continue
        entry_index = len(all_entries)
        all_entries.append(WindowOwner(entry=entry, changed_file=None, changed_windows=None))
        for window_index, hash_value in enumerate(entry.index.shingle_hashes):
            if hash_value in query_hashes:
                occurrence_positions[hash_value].append(Occurrence(entry_index, window_index))
    for changed_file in changed:
        entry_index = len(all_entries)
        all_entries.append(WindowOwner(entry=None, changed_file=changed_file.file, changed_windows=changed_file.windows))
        for window in changed_file.windows:
            if window.hash_value in query_hashes:
                occurrence_positions[window.hash_value].append(Occurrence(entry_index, window.index))

    def occurrence_info(occurrence: Occurrence) -> OccurrenceDetails:
        owner = all_entries[occurrence.entry_index]
        if owner.changed_file is not None and owner.changed_windows is not None:
            window = owner.changed_windows[occurrence.window_index]
            return OccurrenceDetails(
                path=owner.changed_file.path,
                start_line=window.start_line,
                end_line=window.end_line,
                eligible=window.eligible,
            )
        if owner.entry is None:
            raise ValueError("window owner is missing")
        data = owner.entry.index
        return OccurrenceDetails(
            path=owner.entry.path,
            start_line=data.unit_start_lines[occurrence.window_index],
            end_line=data.unit_end_lines[occurrence.window_index + DUPLICATE_WINDOW - 1],
            eligible=False,
        )

    duplicate_entries: list[DuplicateEntry] = []
    for changed_file in changed:
        file = changed_file.file
        code = changed_file.code
        duplicated_windows: list[DuplicatedWindow] = []
        for window in changed_file.windows:
            if not window.eligible:
                continue
            encoded = occurrence_positions.get(window.hash_value, [])
            decoded = [occurrence_info(occurrence) for occurrence in encoded]
            noneligible = sorted((item for item in decoded if not item.eligible), key=lambda item: (item.path, item.start_line))
            eligible_items = sorted((item for item in decoded if item.eligible), key=lambda item: (item.path, item.start_line))
            source_details: OccurrenceDetails | None
            if noneligible:
                duplicated = True
                source_details = noneligible[0]
            else:
                first = eligible_items[0] if eligible_items else None
                duplicated = first is not None and (first.path, first.start_line) != (file.path, window.start_line)
                source_details = first
            if duplicated and source_details is not None:
                duplicated_windows.append(DuplicatedWindow(
                    start_line=window.start_line,
                    end_line=window.end_line,
                    source=DuplicateSource(
                        path=source_details.path,
                        start_line=source_details.start_line,
                        end_line=source_details.end_line,
                    ),
                    lines=window.lines,
                ))

        if not duplicated_windows:
            continue
        duplicated_lines = set()
        for duplicated_window in duplicated_windows:
            for line in range(duplicated_window.start_line, duplicated_window.end_line + 1):
                if line in duplicated_window.lines and line in code and line in file.added:
                    duplicated_lines.add(line)
        absorb_duplicated_trivia(file, duplicated_lines, code)
        file.duplicated_added_lines.update(duplicated_lines)

        duplicated_windows.sort(key=lambda item: (item.start_line, item.end_line))
        groups: list[list[DuplicatedWindow]] = []
        for item in duplicated_windows:
            if not groups:
                groups.append([item])
                continue
            previous = groups[-1][-1]
            gap = range(previous.end_line + 1, item.start_line)
            trivia_gap = all(line in file.added and line not in code for line in gap)
            if item.start_line <= previous.end_line + 1 or trivia_gap:
                groups[-1].append(item)
            else:
                groups.append([item])
        for group in groups:
            source = group[0].source
            duplicate_entries.append(DuplicateEntry(
                range=LineRange(path=file.path, start=group[0].start_line, end=group[-1].end_line),
                source=LineRange(path=source.path, start=source.start_line, end=source.end_line),
            ))
    duplicate_entries.sort(key=lambda item: (item.range.path, item.range.start, item.range.end))
    return duplicate_entries, None


def mark_path_changes(files: list[FileDiff], raw_entries: list[RawDiffEntry]) -> None:
    typechange_paths = {
        path
        for entry in raw_entries
        if entry.status.startswith("T")
        for path in (entry.old_path, entry.new_path)
        if path is not None
    }
    for file in files:
        if file.status == "R":
            file.path_change = "renamed"
        elif file.path in typechange_paths or (file.old_path is not None and file.old_path in typechange_paths):
            file.path_change = "modified"
        elif file.status == "A":
            file.path_change = "added"
        elif file.status == "D":
            file.path_change = "removed"
        else:
            file.path_change = "modified"


def _regular_blob_side(mode: str | None) -> bool:
    return mode not in {"120000", "160000"}


def whitespace_only_text(text: str) -> bool:
    return text.removeprefix("\ufeff").strip() == ""


def populate_empty_states(toplevel: Path, files: list[FileDiff], *, runner: Runner = subprocess.run) -> None:
    targets: list[ContentTarget] = []
    for file in files:
        base_needs_check = bool(file.added) and all(whitespace_only_text(line) for line in file.removed_text.values())
        head_needs_check = bool(file.removed) and all(whitespace_only_text(line) for line in file.added_text.values())
        for side in ("old", "new"):
            present = file.status != "A" if side == "old" else file.status != "D"
            mode = file.old_mode if side == "old" else file.new_mode
            oid = file.old_blob_oid if side == "old" else file.new_blob_oid
            needs_check = base_needs_check if side == "old" else head_needs_check
            empty = False
            if not present:
                empty = True
            elif not _regular_blob_side(mode):
                empty = mode == "120000"
            elif file.binary:
                empty = False
            elif needs_check and oid is not None:
                targets.append(ContentTarget(file=file, side=side, spec=oid))
            if side == "old":
                file.base_empty = empty
            else:
                file.head_empty = empty
    oids = list(dict.fromkeys(target.spec for target in targets)) if targets else []
    checks = batch_check_blobs(toplevel, oids, runner=runner, no_lazy=False)

    def loaded_content(file: FileDiff, side: Side) -> str | None:
        return file.old_content if side == "old" else file.new_content

    loaded_by_oid: dict[str, str] = {}
    for target in targets:
        loaded_value = loaded_content(target.file, target.side)
        if loaded_value is not None:
            loaded_by_oid.setdefault(target.spec, loaded_value)
    loaded_oids = set(loaded_by_oid)
    readable = []
    oversized: set[str] = set()
    for oid in oids:
        check = checks.get(oid)
        if check is None:
            raise CodeStatsUnavailable(f"missing blob {oid}")
        if check.size > MAX_INDEX_BLOB:
            oversized.add(oid)
        elif oid not in loaded_oids:
            readable.append(oid)
    contents = _batch_contents(toplevel, readable, runner=runner)
    for target in targets:
        file = target.file
        oid = target.spec
        loaded = loaded_content(file, target.side)
        content: str | None
        if loaded is not None:
            content = loaded
        else:
            content = loaded_by_oid.get(oid, contents.get(oid))
        if oid not in oversized and content is None:
            raise CodeStatsUnavailable(f"missing blob {oid}")
        empty = False if oid in oversized else whitespace_only_text(content or "")
        if target.side == "old":
            file.base_empty = empty
        else:
            file.head_empty = empty
    for file in files:
        if file.status == "A" and not file.binary and not file.added:
            file.head_empty = True
        if file.status == "D" and not file.binary and not file.removed:
            file.base_empty = True
        if not file.binary and file.base_empty and all(whitespace_only_text(line) for line in file.added_text.values()):
            file.head_empty = True
        if not file.binary and file.head_empty and all(whitespace_only_text(line) for line in file.removed_text.values()):
            file.base_empty = True


def apply_symlink_rules(files: list[FileDiff]) -> list[SymlinkChange]:
    changes = []
    for file in files:
        if not file.symlink:
            continue
        old_target = file.removed_text[min(file.removed_text)] if file.removed_text else None
        new_target = file.added_text[min(file.added_text)] if file.added_text else None
        if file.status != "R":
            change: Literal["added", "removed", "retargeted"]
            if file.status == "A":
                change = "added"
            elif file.status == "D":
                change = "removed"
            else:
                change = "retargeted"
            changes.append(SymlinkChange(
                path=file.path,
                change=change,
                old_target=None if change == "added" else old_target,
                new_target=None if change == "removed" else new_target,
            ))
        file.added.clear()
        file.removed.clear()
        file.added_text.clear()
        file.removed_text.clear()
        file.old_content = None
        file.new_content = None
        file.python = False
    return changes


def analyze(
    toplevel: Path, base_oid: str, head_oid: str, *, runner: Runner = subprocess.run,
    extraction: Literal["auto", "serial", "pool"] = "auto",
    index_dir: Path | None = None,
) -> AnalysisResult:
    try:
        return _analyze_impl(toplevel, base_oid, head_oid, runner=runner, extraction=extraction, index_dir=index_dir)
    except (OSError, subprocess.SubprocessError) as error:
        raise CodeStatsUnavailable(f"git failed: {type(error).__name__}") from error


def _analyze_impl(
    toplevel: Path, base_oid: str, head_oid: str, *, runner: Runner = subprocess.run,
    extraction: Literal["auto", "serial", "pool"] = "auto",
    index_dir: Path | None = None,
) -> AnalysisResult:
    merge = merge_base(toplevel, base_oid, head_oid, runner=runner)
    diff = run_git(
        Path(toplevel),
        ["diff", *DIFF_OPTIONS, "-U0", merge, head_oid],
        runner=runner,
    )
    if diff.returncode != 0:
        raise CodeStatsUnavailable(f"diff failed: {_stderr_line(diff)}")
    files = parse_diff(diff.stdout)
    raw_diff = run_git(
        Path(toplevel),
        ["diff", *DIFF_OPTIONS, "--raw", "-z", merge, head_oid],
        runner=runner,
    )
    if raw_diff.returncode != 0:
        raise CodeStatsUnavailable(f"raw diff failed: {_stderr_line(raw_diff)}")
    raw_entries = parse_diff_raw_z(raw_diff.stdout)
    modes_by_paths = {(entry.old_path, entry.new_path): entry for entry in raw_entries}
    typechanges = {entry.old_path: entry for entry in raw_entries if entry.status.startswith("T")}
    for file in files:
        key = (
            None if file.status == "A" else file.old_path,
            None if file.status == "D" else file.path,
        )
        raw_entry = modes_by_paths.get(key)
        typechange = typechanges.get(file.path)
        if raw_entry is not None:
            file.old_mode = raw_entry.old_mode
            file.new_mode = raw_entry.new_mode
        elif typechange is not None:
            if file.status == "D":
                file.old_mode = typechange.old_mode
                file.new_mode = None
            elif file.status == "A":
                file.old_mode = None
                file.new_mode = typechange.new_mode
    mark_path_changes(files, raw_entries)
    symlink_changes = apply_symlink_rules(files)
    changed_lines = sum(file.additions + file.deletions for file in files)
    if changed_lines > 50_000:
        raise CodeStatsUnavailable(f"diff too large for move analysis ({changed_lines} changed lines)")
    for file in files:
        file.python = not file.binary and not file.symlink and not file.gitlink and Path(file.path).suffix in PYTHON_SUFFIXES
    try:
        load_file_contents(Path(toplevel), files, runner=runner)
        populate_empty_states(Path(toplevel), files, runner=runner)
        prepare_python_files(files, extraction=extraction)
        definitions = [
            definition
            for file in files
            if file.python and not file.parse_error
            for side in file.sides.values()
            for definition in side.definitions
        ]
        defined_names: BySide[set[str]] = BySide(old=set(), new=set())
        for definition in definitions:
            defined_names[definition.side].add(definition.name)

        sequences: list[SequenceInfo] = []
        for file in files:
            if file.python and file.parse_error is None:
                for side in file.sides:
                    sequences.extend(file.sides[side].sequences)
            elif not file.binary and not file.gitlink:
                sequences.extend(text_sequences(file))
        renumber_block_ids(sequences)
        definition_relations = definition_rename_evidence(definitions)
        first_map, _first_output = sanitize_renames(definition_relations, defined_names)
        if first_map:
            update_renamed_keys(files, first_map)
        pairs, runs = match_elements(sequences)
        first_import_matches = match_import_aliases(files, pairs, first_map)
        loose_pairs = unmatched_loose_pairs(sequences, pairs)
        first_function_pairs = compute_functions(files, [*pairs, *loose_pairs], populate=False)

        pair_relations = function_pair_rename_evidence(first_function_pairs)
        rename_map, renames = sanitize_renames(
            [*definition_relations, *pair_relations], defined_names,
        )
        import_matches = first_import_matches
        if rename_map != first_map:
            update_renamed_keys(files, rename_map)
            pairs, runs = match_elements(sequences)
            import_matches = match_import_aliases(files, pairs, rename_map)
            loose_pairs = unmatched_loose_pairs(sequences, pairs)

        compute_moved_lines(files, pairs, import_matches)
        compute_functions(files, [*pairs, *loose_pairs])
        try:
            duplicates, duplicates_unavailable = compute_duplicates(
                Path(toplevel), head_oid, files, index_dir, runner=runner,
            )
        except (OSError, subprocess.SubprocessError, CodeStatsUnavailable) as error:
            duplicates = []
            duplicates_unavailable = next(iter(str(error).splitlines()), "")[:100] or type(error).__name__
        runs = [*runs, *import_move_entries(import_matches)]

        return AnalysisResult(
            version=ANALYZER_VERSION,
            merge_base=merge,
            head=head_oid,
            files=[
                FileStats(
                    path=file.path,
                    old_path=None if file.status == "A" else file.old_path,
                    status=file.status,
                    binary=file.binary,
                    python=file.python,
                    parse_error=file.parse_error,
                    additions=file.additions,
                    deletions=file.deletions,
                    moved_added=len(file.moved_added),
                    moved_removed=len(file.moved_removed),
                    duplicated_added=len(file.duplicated_added_lines),
                    base_empty=file.base_empty,
                    head_empty=file.head_empty,
                    path_change=file.path_change,
                    functions=file.functions,
                )
                for file in files
            ],
            moves=runs,
            renames=renames,
            symlinks=symlink_changes,
            duplicates=duplicates,
            duplicates_unavailable=duplicates_unavailable,
        )
    except (RecursionError, MemoryError) as error:
        raise CodeStatsUnavailable(f"analysis failed: {type(error).__name__}") from error


def resolve_revision(toplevel: Path, revision: str, *, runner: Runner = subprocess.run) -> str:
    result = run_git(toplevel, ["rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"], runner=runner)
    if result.returncode != 0 or not result.stdout.strip():
        raise CodeStatsUnavailable(f"cannot resolve {revision}")
    return result.stdout.strip()


def write_json_atomic(path: Path, value: AnalysisResult) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    wrapped = False
    try:
        handle = os.fdopen(fd, "w", encoding="utf-8")
        wrapped = True
        with handle:
            json.dump(value.model_dump(mode="json", by_alias=True), handle, indent=2)
            handle.write("\n")
        os.replace(temporary, path)
    except BaseException:
        if not wrapped:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--index-dir", type=Path, default=DEFAULT_INDEX_DIR)
    parser.add_argument("base")
    parser.add_argument("head")
    args = parser.parse_args(argv)
    try:
        top_result = run_git(args.repo, ["rev-parse", "--show-toplevel"])
        if top_result.returncode != 0:
            raise CodeStatsUnavailable("not a git checkout")
        toplevel = Path(top_result.stdout.strip())
        base = resolve_revision(toplevel, args.base)
        head = resolve_revision(toplevel, args.head)
        result = analyze(toplevel, base, head, index_dir=args.index_dir)
    except (CodeStatsUnavailable, OSError, subprocess.SubprocessError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    payload = result.model_dump(mode="json", by_alias=True)
    if args.json:
        print(json.dumps(payload, indent=2))
        return 0
    print("path  +  -  moved+/-  functions +/-/moved/modified")
    for file in result.files:
        functions = file.functions or FunctionStats(added=[], removed=[], moved=[], modified=[])
        print(
            f"{file.path}  +{file.additions} −{file.deletions}  "
            f"+{file.moved_added}/−{file.moved_removed}  "
            f"+{len(functions.added)}/−{len(functions.removed)}/"
            f"{len(functions.moved)}/{len(functions.modified)}"
        )
    for move in result.moves:
        old = move.from_
        new = move.to
        print(f"{old.path}:{old.start}-{old.end} → {new.path}:{new.start}-{new.end} {move.tier} {move.weight}")
    for rename in result.renames:
        print(f"Rename: {rename.from_} → {rename.to} ({rename.evidence})")
    for file in result.files:
        file_functions = file.functions
        if file_functions is None:
            continue
        for label, names in (("Added", file_functions.added), ("Removed", file_functions.removed), ("Modified", file_functions.modified)):
            if names:
                print(f"{label}: {', '.join(names)}")
        for moved in file_functions.moved:
            print(f"Moved: {moved.from_} → {moved.to}")
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
