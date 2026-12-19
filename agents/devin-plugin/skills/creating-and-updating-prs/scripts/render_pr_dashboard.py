#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14"
# dependencies = ["libcst==1.9.0", "pydantic==2.14.4", "protobuf==7.37.0"]
# ///
"""Render a coordinator's pull requests as a self-contained HTML swimlane dashboard."""

from __future__ import annotations

import argparse
import concurrent.futures
import html
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field as dc_field, replace as dc_replace
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Generic, Literal, Protocol, TypeVar, get_args
from urllib.parse import urlsplit

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, StrictInt, StringConstraints, ValidationError, field_validator, model_validator

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "_shared"))

import pr_code_stats
from pr_graph import DependencyGraph
from pr_planner import REPOSITORY_NAME, run_gh, run_read_only

PR_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      number url title body state isDraft
      headRefName headRefOid baseRefName baseRefOid
      headRepository { nameWithOwner }
      mergeable mergeStateStatus reviewDecision
      commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
      files(first: 100) { totalCount pageInfo { hasNextPage endCursor } nodes { path additions deletions changeType } }
      reviewThreads(first: 100) { totalCount pageInfo { hasNextPage endCursor } nodes { isResolved comments(first: 100) { totalCount nodes { author { __typename login } } } } }
      comments(first: 100) { totalCount pageInfo { hasNextPage endCursor } nodes { author { __typename login } } }
      reviews(first: 100) { totalCount pageInfo { hasNextPage endCursor } nodes { author { __typename login } body } }
    }
  }
}"""

BASE_QUERY = """query($owner: String!, $name: String!, $base: String!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, baseRefName: $base, first: 100, after: $endCursor) {
      totalCount pageInfo { hasNextPage endCursor } nodes { number }
    }
  }
}"""

CONNECTION_SELECTIONS = {
    "files": "nodes { path additions deletions changeType }",
    "reviewThreads": "nodes { isResolved comments(first: 100) { totalCount nodes { author { __typename login } } } }",
    "comments": "nodes { author { __typename login } }",
    "reviews": "nodes { author { __typename login } body }",
}

OWNER_MARKER = re.compile(r"^\s*Owner session:.*$", re.MULTILINE)
AMENDS_MARKER = re.compile(
    r"^\s*Amends:.*?https://github\.com/([^/\s]+)/([^/\s]+)/pull/(\d+)",
    re.MULTILINE,
)
ATTESTATION_MARKER = re.compile(
    r"^\s*Attestation:\s*head\s+([0-9a-fA-F]{7,64})\b", re.MULTILINE
)
TITLE_MARKER = re.compile(r"^\[d(\d+)\s*(?:→|->)\s*#(\d+)\]\s*(fix:)?")
HEX_SHA = re.compile(r"[0-9a-fA-F]{7,64}")
TEST_TITLE = re.compile(r"^tests?(?:\([^)]*\))?!?:", re.IGNORECASE)

LOCKFILES = {
    "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml",
    "bun.lock", "bun.lockb", "Cargo.lock", "go.sum", "poetry.lock", "uv.lock",
    "Pipfile.lock", "pdm.lock", "Gemfile.lock", "composer.lock", "mix.lock",
    "Podfile.lock", "flake.lock", "gradle.lockfile", "packages.lock.json",
    "pubspec.lock", "MODULE.bazel.lock", "Package.resolved",
}
GENERATED_DIRS = {"vendor", "third_party", "node_modules", "__generated__", "generated", "dist"}
TEST_DIRS = {
    "test", "tests", "__tests__", "__mocks__", "__snapshots__", "__fixtures__",
    "testdata", "test-data", "test_data", "fixtures", "e2e",
}
GENERATED_BASENAME = re.compile(
    r"\.(?:pb\.go|pb\.cc|pb\.h|min\.js|min\.css|js\.map|css\.map|g\.dart|freezed\.dart)$"
    r"|_pb2(?:_grpc)?\.pyi?$"
)
TEST_STEM = re.compile(r"(?:^|[._-])(?:tests?|specs?)(?:[._-]|$)")
CAMEL_TEST_STEM = re.compile(r"[a-z0-9](?:Test|Tests|Spec|Specs)$")

CARD_W = 320
CARD_H = 282
ROW_GAP = 16
COL_GAP = 96
LEFT_MARGIN = 24
RIGHT_MARGIN = 56
LANE_HEADER = 58
LANE_BOTTOM = 18
NONE_ROW = 30

LaneKey = Literal["ready-main", "progress-main", "ready-amendment", "progress-amendment"]
BadgeKind = Literal["ok", "warn", "bad", "neutral"]
EdgeKind = Literal["depends", "stacked", "amends"]
ExcludedCategory = Literal["test", "generated", "lockfile"]

LANES: tuple[tuple[LaneKey, str], ...] = (
    ("ready-main", "Ready for your review"),
    ("progress-main", "In progress"),
    ("ready-amendment", "Amendments ready"),
    ("progress-amendment", "Amendments in progress"),
)


class DashboardError(ValueError):
    """Invalid dashboard input or GitHub data."""


class DashboardModel(BaseModel):
    model_config = ConfigDict(frozen=True, populate_by_name=True, extra="forbid")


class ManagedPullRequest(DashboardModel):
    model_config = ConfigDict(frozen=True, populate_by_name=False, extra="forbid")

    number: StrictInt = Field(gt=0)
    ready_at_head: str | None = Field(default=None, alias="readyAtHead")
    depends_on: list[StrictInt] | None = Field(default=None, alias="dependsOn")
    test_focused: StrictBool | None = Field(default=None, alias="testFocused")
    managed_by: str | None = Field(default=None, alias="managedBy")
    note: str | None = None

    @field_validator("ready_at_head")
    @classmethod
    def valid_ready_at_head(cls, value: str | None) -> str | None:
        if value is not None and not HEX_SHA.fullmatch(value):
            raise ValueError("readyAtHead must be 7 to 64 hexadecimal characters")
        return value

    @field_validator("depends_on")
    @classmethod
    def unique_depends_on(cls, value: list[int] | None) -> list[int] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("dependsOn must be a list of unique integers")
        return value


class DashboardState(DashboardModel):
    model_config = ConfigDict(frozen=True, populate_by_name=False, extra="forbid")

    repository: str
    title: str | None = None
    coordinator: str | None = None
    pull_requests: list[ManagedPullRequest] = Field(alias="pullRequests")

    @field_validator("repository")
    @classmethod
    def valid_repository(cls, value: str) -> str:
        if not REPOSITORY_NAME.fullmatch(value):
            raise ValueError("state repository must be OWNER/REPO")
        return value

    @model_validator(mode="after")
    def valid_references(self) -> DashboardState:
        numbers = [item.number for item in self.pull_requests]
        if len(set(numbers)) != len(numbers):
            duplicates = sorted({number for number in numbers if numbers.count(number) > 1})
            raise ValueError(f"duplicate pull request number #{duplicates[0]}")
        known = set(numbers)
        for item in self.pull_requests:
            for dependency in item.depends_on or []:
                if dependency == item.number:
                    raise ValueError(f"PR #{item.number} cannot depend on itself")
                if dependency not in known:
                    raise ValueError(f"PR #{item.number} dependsOn names unlisted PR #{dependency}")
        return self


def page_query(connection: str) -> str:
    return f"""query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {{
  repository(owner: $owner, name: $name) {{
    pullRequest(number: $number) {{
      {connection}(first: 100, after: $endCursor) {{ totalCount pageInfo {{ hasNextPage endCursor }} {CONNECTION_SELECTIONS[connection]} }}
    }}
  }}
}}"""


def _escape(value: object) -> str:
    return html.escape(str(value), quote=True)


def _https_link(url: str | None, label: str, css_class: str | None = None) -> str:
    label_html = _escape(label)
    class_attr = f' class="{css_class}"' if css_class else ""
    if url is not None and url.startswith("https://"):
        return f'<a{class_attr} href="{_escape(url)}" target="_blank" rel="noopener">{label_html}</a>'
    return f'<span{class_attr}>{label_html}</span>'


@dataclass(frozen=True, slots=True)
class Markers:
    owner_url: str | None
    depth: int
    review_fix: bool
    is_amendment: bool
    target: int | None
    target_external: bool
    target_repository: str | None
    attestation: str | None


@dataclass(frozen=True, slots=True)
class HumanCounts:
    open: int
    resolved: int
    general: int
    approximate: bool


@dataclass(frozen=True, slots=True)
class FileLineCounts:
    path: str
    additions: int
    deletions: int
    duplicated: int = 0
    base_empty: bool = False
    head_empty: bool = False
    path_change: pr_code_stats.PathChange = "modified"


FileCategory = Literal["source", "test", "generated", "lockfile"]


@dataclass(slots=True)
class LineSplit:
    additions: int = 0
    deletions: int = 0
    duplicated: int = 0


@dataclass(slots=True)
class CategoryTotals:
    additions: int = 0
    deletions: int = 0
    files: int = 0


@dataclass(frozen=True, slots=True)
class ExcludedLines:
    additions: int
    deletions: int
    files: int


@dataclass(frozen=True, slots=True)
class LineStats:
    test_focused: bool
    additions: int
    deletions: int
    excluded: dict[ExcludedCategory, ExcludedLines]
    classes: dict[str, FileCategory]
    moved: int = 0
    moved_removed: int = 0
    duplicated: int = 0
    duplicate_sources: list[str] = dc_field(default_factory=list)
    duplicates_unavailable: str | None = None
    symlinks: list[pr_code_stats.SymlinkChange] = dc_field(default_factory=list)
    local_note: str | None = None
    existing: LineSplit = dc_field(default_factory=LineSplit)
    new_file: LineSplit = dc_field(default_factory=LineSplit)
    deleted_file: LineSplit = dc_field(default_factory=LineSplit)
    files_added: int = 0
    files_removed: int = 0


@dataclass(frozen=True, slots=True)
class AnalysisSummary:
    moved: int
    moved_removed: int
    duplicated: int
    duplicate_sources: list[str]
    duplicates_unavailable: str | None
    symlinks: list[pr_code_stats.SymlinkChange]
    functions: pr_code_stats.FunctionStats
    python_changed: bool
    partial: bool
    parse_errors: list[str]


@dataclass(frozen=True, slots=True)
class PullRequestNode:
    number: int
    pr: PullRequestPayload
    entry: ManagedPullRequest | None
    drawn_depends: list[int]
    markers: Markers
    is_amendment: bool
    ready: bool
    reasons: list[str]
    column: int
    root: int | None
    lines: LineStats
    analysis: pr_code_stats.AnalysisResult | None
    analysis_error: str | None
    function_summary: AnalysisSummary | None
    humans: HumanCounts


@dataclass(frozen=True, slots=True)
class DashboardModelData:
    state: DashboardState
    me: str
    nodes: dict[int, PullRequestNode]
    topo_index: dict[int, int]
    depends_edges: list[tuple[int, int]]
    stacked_edges: list[tuple[int, int]]
    amends_edges: list[tuple[int, int]]
    warnings: list[str]
    merged_closed: list[PullRequestPayload]
    branch_owners: dict[str, int]


@dataclass(frozen=True, slots=True)
class CardPosition:
    x: int
    y: int


@dataclass(frozen=True, slots=True)
class LayoutInfo:
    positions: dict[int, CardPosition]
    lane_y: dict[LaneKey, int]
    lane_heights: dict[LaneKey, int]
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class LineMetric:
    text: str
    tooltip: str
    css_class: str


def line_split_group_text(label: str, split: LineSplit) -> str | None:
    parts = []
    if split.additions:
        parts.append(f"+{split.additions}")
    if split.deletions:
        parts.append(f"−{split.deletions}")
    if split.duplicated:
        duplicated = f"{split.duplicated} duplicated"
        parts.append(f"({duplicated})" if parts else duplicated)
    return f"{label} {' '.join(parts)}" if parts else None


def line_split_groups(lines: LineStats) -> list[str]:
    groups = []
    for label, split in (
        ("existing files", lines.existing),
        ("new files", lines.new_file),
        ("deleted files", lines.deleted_file),
    ):
        text = line_split_group_text(label, split)
        if text is not None:
            groups.append(text)
    return groups


def duplicate_tooltip(lines: LineStats) -> str:
    tooltip = "Duplicated lines are left out of +/−."
    sources = list(lines.duplicate_sources)
    if sources:
        shown = sources[:5]
        tooltip += "\nSources: " + ", ".join(shown)
        if len(sources) > 5:
            tooltip += f" and {len(sources) - 5} more"
    return tooltip


class GitHubPayloadModel(BaseModel):
    model_config = ConfigDict(frozen=True, populate_by_name=True, extra="ignore")


NodeT = TypeVar("NodeT")
DataT = TypeVar("DataT")


class PageInfo(GitHubPayloadModel):
    has_next_page: StrictBool | None = Field(default=None, alias="hasNextPage")
    end_cursor: str | None = Field(default=None, alias="endCursor")


class Connection(GitHubPayloadModel, Generic[NodeT]):
    nodes: list[NodeT] = Field(default_factory=list)
    total_count: StrictInt | None = Field(default=None, alias="totalCount")
    page_info: PageInfo | None = Field(default=None, alias="pageInfo")


class CompletePageInfo(GitHubPayloadModel):
    has_next_page: StrictBool = Field(alias="hasNextPage")
    end_cursor: str | None = Field(default=None, alias="endCursor")


class CompleteConnection(GitHubPayloadModel, Generic[NodeT]):
    nodes: list[NodeT]
    total_count: StrictInt = Field(alias="totalCount")
    page_info: CompletePageInfo = Field(alias="pageInfo")


class GraphQLError(GitHubPayloadModel):
    message: str


class GraphQLResponse(GitHubPayloadModel, Generic[DataT]):
    data: DataT | None = None
    errors: list[GraphQLError] | None = None


class Author(GitHubPayloadModel):
    typename: str | None = Field(default=None, alias="__typename")
    login: str | None = None


class Comment(GitHubPayloadModel):
    author: Author | None = None


class ReviewThread(GitHubPayloadModel):
    is_resolved: bool | None = Field(default=None, alias="isResolved")
    comments: Connection[Comment] | None = None


class Review(GitHubPayloadModel):
    author: Author | None = None
    body: str | None = None


PatchStatusKey = Literal["ADDED", "CHANGED", "COPIED", "DELETED", "MODIFIED", "RENAMED"]
PATCH_STATUS_VALUES: frozenset[str] = frozenset(get_args(PatchStatusKey))


class ChangedFile(GitHubPayloadModel):
    path: str
    additions: StrictInt = 0
    deletions: StrictInt = 0
    change_type: Annotated[PatchStatusKey, BeforeValidator(patch_status_input)] = Field(alias="changeType")


MERGEABLE_VALUES = {"MERGEABLE", "CONFLICTING", "UNKNOWN"}
MERGE_STATE_VALUES = {"BEHIND", "BLOCKED", "CLEAN", "DIRTY", "DRAFT", "HAS_HOOKS", "UNKNOWN", "UNSTABLE"}
REVIEW_DECISION_VALUES = {"APPROVED", "CHANGES_REQUESTED", "REVIEW_REQUIRED"}
CI_STATE_VALUES = {"EXPECTED", "ERROR", "FAILURE", "PENDING", "SUCCESS", "UNKNOWN"}


def unknown_unless_allowed(value: object, allowed: set[str]) -> object:
    if value is None or isinstance(value, str) and value in allowed:
        return value
    if isinstance(value, str):
        return "UNKNOWN"
    return value


def mergeable_input(value: object) -> object:
    return unknown_unless_allowed(value, MERGEABLE_VALUES)


def merge_state_input(value: object) -> object:
    return unknown_unless_allowed(value, MERGE_STATE_VALUES)


def ci_state_input(value: object) -> object:
    return unknown_unless_allowed(value, CI_STATE_VALUES)


def patch_status_input(value: object) -> object:
    if isinstance(value, str):
        upper = value.upper()
        if upper in PATCH_STATUS_VALUES:
            return upper
        return "DELETED" if value.lower() == "removed" else "MODIFIED"
    return value


def review_decision_input(value: object) -> object:
    if value is None or isinstance(value, str) and value in REVIEW_DECISION_VALUES:
        return value
    if isinstance(value, str):
        return None
    return value


MergeableKey = Literal["MERGEABLE", "CONFLICTING", "UNKNOWN"]
MergeStateKey = Literal["BEHIND", "BLOCKED", "CLEAN", "DIRTY", "DRAFT", "HAS_HOOKS", "UNKNOWN", "UNSTABLE"]
MergeableValue = Annotated[MergeableKey, BeforeValidator(mergeable_input)]
MergeStateValue = Annotated[MergeStateKey, BeforeValidator(merge_state_input)]
ReviewDecisionKey = Literal["APPROVED", "CHANGES_REQUESTED", "REVIEW_REQUIRED"]
ReviewDecisionValue = Annotated[ReviewDecisionKey | None, BeforeValidator(review_decision_input)]
CiStateValue = Annotated[
    Literal["EXPECTED", "ERROR", "FAILURE", "PENDING", "SUCCESS", "UNKNOWN"],
    BeforeValidator(ci_state_input),
]
PullRequestState = Literal["OPEN", "CLOSED", "MERGED"]


class StatusCheckRollup(GitHubPayloadModel):
    state: CiStateValue | None = None


class Commit(GitHubPayloadModel):
    status_check_rollup: StatusCheckRollup | None = Field(default=None, alias="statusCheckRollup")


class CommitNode(GitHubPayloadModel):
    commit: Commit | None = None


CommitOid = Annotated[str, StringConstraints(pattern=r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")]


class RepositoryRef(GitHubPayloadModel):
    name_with_owner: str = Field(alias="nameWithOwner")


class PullRequestConnections(GitHubPayloadModel):
    commits: Connection[CommitNode] | None = None
    files: Connection[ChangedFile] | None = None
    review_threads: Connection[ReviewThread] | None = Field(default=None, alias="reviewThreads")
    comments: Connection[Comment] | None = None
    reviews: Connection[Review] | None = None


class PullRequestQueryRepository(GitHubPayloadModel):
    pull_request: "PullRequestPayload | None" = Field(default=None, alias="pullRequest")


class PullRequestQueryData(GitHubPayloadModel):
    repository: PullRequestQueryRepository | None = None


class PullRequestPageRepository(GitHubPayloadModel):
    pull_request: PullRequestConnections | None = Field(default=None, alias="pullRequest")


class PullRequestPageData(GitHubPayloadModel):
    repository: PullRequestPageRepository | None = None


class BasePullRequest(GitHubPayloadModel):
    number: StrictInt


class BaseQueryRepository(GitHubPayloadModel):
    pull_requests: Connection[BasePullRequest] | None = Field(default=None, alias="pullRequests")


class BaseQueryData(GitHubPayloadModel):
    repository: BaseQueryRepository | None = None


class PullRequestPayload(PullRequestConnections):
    number: StrictInt
    url: str | None = None
    title: str | None = None
    body: str | None = None
    state: PullRequestState
    is_draft: StrictBool | None = Field(default=None, alias="isDraft")
    head_ref_name: str | None = Field(default=None, alias="headRefName")
    head_ref_oid: CommitOid = Field(alias="headRefOid")
    base_ref_name: str | None = Field(default=None, alias="baseRefName")
    base_ref_oid: CommitOid = Field(alias="baseRefOid")
    head_repository: RepositoryRef | None = Field(alias="headRepository")
    mergeable: MergeableValue | None = None
    merge_state_status: MergeStateValue | None = Field(default=None, alias="mergeStateStatus")
    review_decision: ReviewDecisionValue = Field(default=None, alias="reviewDecision")


class AnalysisUnavailableEntry(DashboardModel):
    status: Literal["unavailable"]
    reason: str


class AnalysisOkEntry(DashboardModel):
    status: Literal["ok"]
    result: pr_code_stats.AnalysisResult


AnalysisEntryPayload = Annotated[
    AnalysisOkEntry | AnalysisUnavailableEntry,
    Field(discriminator="status"),
]
class AttributeSource(Protocol):
    def __call__(self, paths: Sequence[str], repository: str) -> Mapping[str, dict[str, str]]:
        ...


class AnalysisSource(Protocol):
    def __call__(
        self,
        state: DashboardState,
        prs: Sequence[PullRequestPayload],
        checkout_dir: Path,
        cache_dir: Path,
    ) -> Mapping[int, AnalysisEntryPayload]:
        ...


def validate_state(data: object) -> DashboardState:
    try:
        state = DashboardState.model_validate(data)
    except ValidationError as error:
        details = []
        for item in error.errors()[:4]:
            location = ".".join(str(part) for part in item.get("loc", ())) or "state"
            if item.get("type") == "extra_forbidden":
                details.append(f"{location} has unknown key")
            else:
                details.append(f"{location}: {item.get('msg', 'invalid')}")
        raise DashboardError("invalid state: " + "; ".join(details)) from error
    return state


def sha_matches(sha: str | None, head: str) -> bool:
    return bool(
        sha and len(sha) >= 7 and head.lower().startswith(sha.lower())
    )


def parse_markers(pr: PullRequestPayload, repository: str) -> Markers:
    body = pr.body or ""
    title = pr.title or ""
    owner_url = None
    owner_depth = None
    owner_review_fix = False
    owner_matches = list(OWNER_MARKER.finditer(body))
    owner_line = owner_matches[-1].group(0) if owner_matches else None
    if owner_line is not None:
        url_match = re.search(r"https://\S+", owner_line)
        if url_match:
            owner_url = url_match.group(0).rstrip(")>.,")
        depth_match = re.search(r"\bdepth\s+(\d+)", owner_line)
        if depth_match:
            owner_depth = int(depth_match.group(1))
        owner_review_fix = bool(re.search(r"\breview-fix\b", owner_line))
    amends_matches = list(AMENDS_MARKER.finditer(body))
    amends_match = amends_matches[-1] if amends_matches else None
    title_match = TITLE_MARKER.match(title)
    amends_target = None
    amends_external = False
    amends_repository = None
    if amends_match:
        owner, repo, number = amends_match.groups()
        amends_target = int(number)
        amends_repository = f"{owner}/{repo}"
        amends_external = amends_repository.casefold() != repository.casefold()
    title_target = int(title_match.group(2)) if title_match else None
    title_depth = int(title_match.group(1)) if title_match else None
    title_review_fix = bool(title_match and title_match.group(3))
    is_amendment = bool(amends_match or title_match)
    attestations = ATTESTATION_MARKER.findall(body)
    return Markers(
        owner_url=owner_url,
        depth=owner_depth if owner_depth is not None else title_depth if title_depth is not None else (1 if is_amendment else 0),
        review_fix=owner_review_fix or title_review_fix,
        is_amendment=is_amendment,
        target=amends_target if amends_target is not None else title_target,
        target_external=amends_external,
        target_repository=amends_repository,
        attestation=attestations[-1] if attestations else None,
    )


def same_repo_head(pr: PullRequestPayload, repository: str) -> bool:
    value = pr.head_repository
    return (
        value is not None
        and value.name_with_owner.casefold() == repository.casefold()
    )


def _connection_error(number: int, connection: str, detail: str) -> DashboardError:
    return DashboardError(f"PR #{number} {connection}: {detail}")


CONNECTION_FIELDS = {
    "files": "files",
    "reviewThreads": "review_threads",
    "comments": "comments",
    "reviews": "reviews",
}


def connection_location_detail(location: tuple[str, ...]) -> str | None:
    if not location:
        return "missing connection"
    if len(location) == 1:
        if location[0] == "nodes":
            return "nodes must be a list"
        if location[0] == "totalCount":
            return "totalCount must be an integer"
        if location[0] == "pageInfo":
            return "pageInfo must be an object"
    if len(location) == 2 and location == ("pageInfo", "hasNextPage"):
        return "hasNextPage must be a boolean"
    return None


def connection_validation_detail(error: ValidationError) -> str:
    for item in error.errors():
        location = tuple(str(part) for part in item.get("loc", ()))
        detail = connection_location_detail(location)
        if detail is not None:
            return detail
    return "connection has the wrong shape"


ConnectionPayload = (
    Connection[ChangedFile] | Connection[ReviewThread] | Connection[Comment] | Connection[Review]
)
CompleteConnectionPayload = (
    CompleteConnection[ChangedFile] | CompleteConnection[ReviewThread]
    | CompleteConnection[Comment] | CompleteConnection[Review]
)


def _validate_connection_shape(
    number: int, connection: str, value: ConnectionPayload | None,
) -> CompleteConnectionPayload:
    if value is None:
        raise _connection_error(number, connection, "missing connection")
    serialized = value.model_dump(mode="python", by_alias=True, exclude_unset=True)
    try:
        if connection == "files":
            return CompleteConnection[ChangedFile].model_validate(serialized)
        if connection == "reviewThreads":
            return CompleteConnection[ReviewThread].model_validate(serialized)
        if connection == "comments":
            return CompleteConnection[Comment].model_validate(serialized)
        return CompleteConnection[Review].model_validate(serialized)
    except ValidationError as error:
        raise _connection_error(number, connection, connection_validation_detail(error)) from error


def graphql_error_payload(errors: list[GraphQLError]) -> list[dict[str, object]]:
    return [error.model_dump(mode="python", by_alias=True, exclude_none=True) for error in errors]


def head_repository_message(number: int, *, missing: bool = False) -> str:
    if missing:
        return f"PR #{number} headRepository is missing"
    return f"PR #{number} headRepository must be null or an object with a string nameWithOwner"


def commit_oid_message(number: int, field: str) -> str:
    return f"PR #{number} {field} must be a 40- or 64-character hexadecimal commit OID"


def pull_request_error_mapper(number: int, only_connection: str | None = None) -> Callable[[ValidationError], DashboardError | None]:
    def mapper(error: ValidationError) -> DashboardError | None:
        for item in error.errors():
            location = tuple(str(part) for part in item.get("loc", ()))
            if len(location) < 4 or location[:3] != ("data", "repository", "pullRequest"):
                continue
            field = location[3]
            if field == "headRepository":
                missing = item.get("type") == "missing" and len(location) == 4
                return DashboardError(head_repository_message(number, missing=missing))
            if field in {"headRefOid", "baseRefOid"}:
                return DashboardError(commit_oid_message(number, field))
            if field not in CONNECTION_FIELDS or (only_connection is not None and field != only_connection):
                continue
            detail = connection_location_detail(location[4:])
            if detail is not None:
                return _connection_error(number, field, detail)
        return None
    return mapper


def _payload_data(
    text: str,
    error_mapper: Callable[[ValidationError], DashboardError | None] | None = None,
) -> PullRequestQueryData:
    payload = json.loads(text)
    if not isinstance(payload, Mapping):
        raise DashboardError("GitHub returned a non-object GraphQL response")
    try:
        response = GraphQLResponse[PullRequestQueryData].model_validate(payload)
    except ValidationError as error:
        if error_mapper is not None:
            mapped = error_mapper(error)
            if mapped is not None:
                raise mapped from error
        raise DashboardError("GitHub returned an invalid GraphQL response") from error
    if response.errors:
        raise DashboardError(f"GitHub GraphQL error: {graphql_error_payload(response.errors)}")
    if response.data is None:
        raise DashboardError("GitHub returned no GraphQL data")
    return response.data


def _paginated_connection(owner: str, name: str, number: int, connection: str) -> list[ChangedFile | ReviewThread | Comment | Review]:
    command = [
        "gh", "api", "graphql", "--paginate", "--slurp",
        "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}",
        "-f", f"query={page_query(connection)}",
    ]
    pages = json.loads(run_gh(command))
    if not isinstance(pages, list) or not pages:
        raise _connection_error(number, connection, "--slurp output was empty or not a list")
    nodes: list[ChangedFile | ReviewThread | Comment | Review] = []
    last_total = None
    field_name = CONNECTION_FIELDS[connection]
    for index, page in enumerate(pages):
        if not isinstance(page, Mapping):
            raise _connection_error(number, connection, "paginated response has the wrong shape")
        try:
            response = GraphQLResponse[PullRequestPageData].model_validate(page)
        except ValidationError as error:
            mapped = pull_request_error_mapper(number, connection)(error)
            if mapped is not None:
                raise mapped from error
            raise _connection_error(number, connection, "paginated response has the wrong shape") from error
        if response.errors:
            raise _connection_error(number, connection, "a paginated response contained errors")
        page_pr = (
            response.data.repository.pull_request
            if response.data is not None and response.data.repository is not None
            else None
        )
        conn = getattr(page_pr, field_name, None) if page_pr is not None else None
        if conn is None:
            raise _connection_error(number, connection, "paginated response has the wrong shape")
        complete = _validate_connection_shape(number, connection, conn)
        expected_next = index < len(pages) - 1
        if complete.page_info.has_next_page is not expected_next:
            raise _connection_error(number, connection, "inconsistent pagination pageInfo")
        nodes.extend(complete.nodes)
        last_total = complete.total_count
    if len(nodes) != last_total:
        raise _connection_error(number, connection, f"node count {len(nodes)} != totalCount {last_total}")
    return nodes


def fetch_pr(owner: str, name: str, number: int) -> PullRequestPayload:
    command = [
        "gh", "api", "graphql",
        "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}",
        "-f", f"query={PR_QUERY}",
    ]
    data = _payload_data(run_gh(command), pull_request_error_mapper(number))
    repository = data.repository
    pr = repository.pull_request if repository is not None else None
    if pr is None:
        raise DashboardError(f"PR #{number} not found in {owner}/{name}")
    for connection, field_name in CONNECTION_FIELDS.items():
        conn = getattr(pr, field_name)
        complete = _validate_connection_shape(number, connection, conn)
        connection_nodes: list[ChangedFile | ReviewThread | Comment | Review] = list(complete.nodes)
        if complete.page_info.has_next_page:
            connection_nodes = _paginated_connection(owner, name, number, connection)
        elif len(connection_nodes) != complete.total_count:
            raise _connection_error(number, connection, f"node count {len(connection_nodes)} != totalCount {complete.total_count}")
        updated = conn.model_copy(update={"nodes": connection_nodes, "total_count": len(connection_nodes), "page_info": None})
        pr = pr.model_copy(update={field_name: updated})
    return pr


def fetch_base_numbers(owner: str, name: str, base: str) -> list[int]:
    command = [
        "gh", "api", "graphql", "--paginate", "--slurp",
        "-f", f"owner={owner}", "-f", f"name={name}", "-f", f"base={base}",
        "-f", f"query={BASE_QUERY}",
    ]
    pages = json.loads(run_gh(command))
    if not isinstance(pages, list) or not pages:
        raise DashboardError(f"base query for {base}: --slurp output was empty or not a list")
    numbers: list[int] = []
    last_total = None
    for index, page in enumerate(pages):
        if not isinstance(page, Mapping):
            raise DashboardError(f"base query for {base}: response has the wrong shape")
        try:
            response = GraphQLResponse[BaseQueryData].model_validate(page)
        except ValidationError as error:
            for item in error.errors():
                location = tuple(str(part) for part in item.get("loc", ()))
                if location[:3] == ("data", "repository", "pullRequests"):
                    detail = connection_location_detail(location[3:])
                    if detail is not None:
                        raise DashboardError(f"base query for {base}: {detail}") from error
            raise DashboardError(f"base query for {base}: response has the wrong shape") from error
        if response.errors:
            raise DashboardError(f"base query for {base}: a paginated response contained errors")
        conn = (
            response.data.repository.pull_requests
            if response.data is not None and response.data.repository is not None
            else None
        )
        if conn is None:
            raise DashboardError(f"base query for {base}: missing connection")
        try:
            complete = CompleteConnection[BasePullRequest].model_validate(
                conn.model_dump(mode="python", by_alias=True, exclude_unset=True)
            )
        except ValidationError as error:
            raise DashboardError(f"base query for {base}: {connection_validation_detail(error)}") from error
        expected_next = index < len(pages) - 1
        if complete.page_info.has_next_page is not expected_next:
            raise DashboardError(f"base query for {base}: inconsistent pagination pageInfo")
        numbers.extend(node.number for node in complete.nodes)
        last_total = complete.total_count
    if len(numbers) != last_total:
        raise DashboardError(f"base query for {base}: node count {len(numbers)} != totalCount {last_total}")
    return numbers

def normalize_snapshot_pr(data: object) -> PullRequestPayload:
    if not isinstance(data, Mapping) or not isinstance(data.get("number"), int) or isinstance(data.get("number"), bool):
        raise DashboardError("snapshot pullRequests entries must be objects with integer numbers")
    result = dict(data)
    number = result["number"]
    try:
        payload = PullRequestPayload.model_validate(result)
    except ValidationError as error:
        for item in error.errors():
            location = tuple(str(part) for part in item.get("loc", ()))
            if location and location[0] == "headRepository":
                missing = item.get("type") == "missing" and len(location) == 1
                raise DashboardError(head_repository_message(number, missing=missing)) from error
            if location and location[0] in {"headRefOid", "baseRefOid"}:
                raise DashboardError(commit_oid_message(number, location[0])) from error
        first = error.errors()[0]
        location_text = ".".join(str(part) for part in first.get("loc", ()))
        detail = first.get("msg", "invalid")
        if location_text:
            detail = f"{location_text}: {detail}"
        raise DashboardError(f"invalid payload for PR #{number}: {detail}") from error
    for connection, field_name in CONNECTION_FIELDS.items():
        conn = getattr(payload, field_name)
        if conn is None or "nodes" not in conn.model_fields_set:
            raise _connection_error(number, connection, "snapshot connection must contain a nodes list")
        if conn.page_info is not None and conn.page_info.has_next_page is True:
            raise _connection_error(number, connection, "snapshot connection is incomplete")
        if conn.total_count is not None and conn.total_count != len(conn.nodes):
            raise _connection_error(number, connection, f"node count {len(conn.nodes)} != totalCount {conn.total_count}")
    for thread in (payload.review_threads.nodes if payload.review_threads else []):
        comments = thread.comments
        if comments is not None and comments.page_info is not None and comments.page_info.has_next_page is True:
            raise _connection_error(number, "reviewThreads.comments", "snapshot connection is incomplete")
    return payload

def run_read_batch(items: Sequence[NodeT], worker: Callable[[NodeT], DataT]) -> list[DataT]:
    if len(items) <= 1:
        return [worker(item) for item in items]
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(items))) as executor:
        futures = [executor.submit(worker, item) for item in items]
        return [future.result() for future in futures]


def collect_prs(
    state: DashboardState,
    get_pr: Callable[[int], PullRequestPayload | None],
    get_based: Callable[[str], Sequence[int]],
    *, concurrent_reads: bool = False,
) -> list[PullRequestPayload]:
    repository = state.repository
    listed_numbers = [entry.number for entry in state.pull_requests]
    listed = set(listed_numbers)
    fetched: dict[int, PullRequestPayload] = {}

    def read_batch(items: Sequence[NodeT], worker: Callable[[NodeT], DataT]) -> list[DataT]:
        if concurrent_reads:
            return run_read_batch(items, worker)
        return [worker(item) for item in items]

    def fetch_details(numbers: Sequence[int]) -> list[PullRequestPayload]:
        results = read_batch(list(numbers), lambda number: (number, get_pr(number)))
        items = []
        for number, pr in results:
            if pr is None:
                raise DashboardError(f"PR #{number} not found in {repository}")
            item = pr
            fetched[number] = item
            items.append(item)
        return items

    frontier = fetch_details(listed_numbers)
    while frontier:
        lookups = []
        for pr in frontier:
            if pr.state != "OPEN":
                continue
            number = pr.number
            markers = parse_markers(pr, repository)
            if number not in listed and not markers.is_amendment:
                continue
            if not same_repo_head(pr, repository):
                continue
            head = pr.head_ref_name
            if head is not None:
                lookups.append((number, head))
        lookup_results = read_batch(
            lookups,
            lambda task: (task[0], list(get_based(task[1]))),
        )
        child_numbers = []
        child_seen = set(fetched)
        for _number, numbers in lookup_results:
            for child_number in numbers:
                if child_number not in child_seen:
                    child_seen.add(child_number)
                    child_numbers.append(child_number)
        frontier = fetch_details(child_numbers) if child_numbers else []
    return list(fetched.values())


def load_snapshot_data(data: object, state: DashboardState) -> list[PullRequestPayload]:
    if not isinstance(data, Mapping) or not isinstance(data.get("pullRequests"), list):
        raise DashboardError("snapshot must be an object with a pullRequests list")
    by_number: dict[int, PullRequestPayload] = {}
    for item in data["pullRequests"]:
        pr = normalize_snapshot_pr(item)
        number = pr.number
        if number in by_number:
            raise DashboardError(f"snapshot contains duplicate PR #{number}")
        by_number[number] = pr
    for entry in state.pull_requests:
        if entry.number not in by_number:
            raise DashboardError(f"listed PR #{entry.number} is missing from the snapshot")

    def get_based(branch: str) -> list[int]:
        return [
            number for number, pr in sorted(by_number.items())
            if pr.state == "OPEN" and pr.base_ref_name == branch
        ]

    return collect_prs(state, lambda number: by_number.get(number), get_based)


def load_snapshot(path: Path, state: DashboardState) -> list[PullRequestPayload]:
    return load_snapshot_data(json.loads(path.read_text()), state)


def snapshot_viewer(data: object) -> str | None:
    if not isinstance(data, Mapping) or "viewer" not in data:
        return None
    viewer = data["viewer"]
    login = viewer.get("login") if isinstance(viewer, Mapping) else viewer
    if isinstance(login, str) and login.strip():
        return login.strip()
    raise DashboardError("snapshot viewer must be a non-empty string or an object with a non-empty string login")


def load_live(state: DashboardState) -> list[PullRequestPayload]:
    owner, name = state.repository.split("/", 1)
    return collect_prs(
        state,
        lambda number: fetch_pr(owner, name, number),
        lambda branch: fetch_base_numbers(owner, name, branch),
        concurrent_reads=True,
    )


def parse_check_attr(output: str) -> dict[str, dict[str, str]]:
    parts = output.split("\0")
    if parts and parts[-1] == "":
        parts.pop()
    result: dict[str, dict[str, str]] = defaultdict(dict)
    for index in range(0, len(parts) - len(parts) % 3, 3):
        path, attr, value = parts[index : index + 3]
        result[path][attr] = value
    return dict(result)


def load_git_attributes(
    paths: Sequence[str], repository: str, *, cwd: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, dict[str, str]]:
    if not paths:
        return {}
    directory = cwd or Path.cwd()
    try:
        found = pr_code_stats.find_checkout(repository, directory, runner=runner)
        if found is None:
            return {}
        directory, _remote = found
        output = runner(
            ["git", "check-attr", "-z", "--stdin", "linguist-generated", "linguist-vendored"],
            cwd=directory, check=True, capture_output=True, text=True,
            input="\0".join(paths) + "\0",
        ).stdout
        return parse_check_attr(output)
    except (OSError, subprocess.SubprocessError):
        return {}


def unavailable_analysis(reason: str) -> AnalysisUnavailableEntry:
    return AnalysisUnavailableEntry(status="unavailable", reason=reason)


def valid_cached_analysis(result: pr_code_stats.AnalysisResult, head_oid: str) -> bool:
    return result.version == pr_code_stats.ANALYZER_VERSION and result.head == head_oid


def checkout_is_partial_clone(
    toplevel: Path, *, runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> bool:
    try:
        result = runner(
            ["git", "config", "--local", "--list"],
            cwd=toplevel, check=True, capture_output=True, text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    for line in result.stdout.splitlines():
        key = line.split("=", 1)[0].strip().lower()
        if key == "extensions.partialclone" or (key.startswith("remote.") and key.endswith(".promisor")):
            return True
    return False


def load_code_analyses(
    state: DashboardState, prs: Sequence[PullRequestPayload],
    checkout_dir: Path, cache_dir: Path, *, runner: pr_code_stats.Runner = subprocess.run,
) -> dict[int, AnalysisEntryPayload]:
    repository = state.repository
    found = pr_code_stats.find_checkout(repository, checkout_dir, runner=runner)
    if found is None:
        reason = f"run from a checkout of {repository}"
        return {pr.number: unavailable_analysis(reason) for pr in prs}
    toplevel, remote = found
    oids: list[str] = []
    for pr in prs:
        oids.extend((pr.head_ref_oid, pr.base_ref_oid))
    try:
        pr_code_stats.ensure_commits(toplevel, remote, oids, runner=runner)
    except Exception as error:
        return {pr.number: unavailable_analysis(str(error)) for pr in prs}

    results: dict[int, AnalysisEntryPayload] = {}
    cache_dir = cache_dir.expanduser()
    py_version = f"py{sys.version_info.major}{sys.version_info.minor}"
    partial_checkout: bool | None = None

    def is_partial_checkout() -> bool:
        nonlocal partial_checkout
        if partial_checkout is None:
            partial_checkout = checkout_is_partial_clone(toplevel, runner=runner)
        return partial_checkout

    for pr in prs:
        number = pr.number
        try:
            merge = pr_code_stats.merge_base(toplevel, pr.base_ref_oid, pr.head_ref_oid, runner=runner)
            cache_path = cache_dir / f"{pr_code_stats.ANALYZER_VERSION}-{py_version}-{merge}-{pr.head_ref_oid}.json"
            parsed_result = None
            cache_hit = False
            if cache_path.exists():
                try:
                    cached = pr_code_stats.AnalysisResult.model_validate_json(cache_path.read_text())
                    if valid_cached_analysis(cached, pr.head_ref_oid):
                        duplicates_reason = cached.duplicates_unavailable
                        if duplicates_reason is None or (duplicates_reason.startswith("partial clone") and is_partial_checkout()):
                            parsed_result = cached
                            cache_hit = True
                except (OSError, ValueError):
                    parsed_result = None
            if parsed_result is None:
                analyzed = pr_code_stats.analyze(
                    toplevel, pr.base_ref_oid, pr.head_ref_oid, runner=runner,
                    index_dir=cache_dir / "blobs",
                )
                parsed_result = analyzed
            entry = AnalysisOkEntry(status="ok", result=parsed_result)
            if not cache_hit and (
                parsed_result.duplicates_unavailable is None
                or parsed_result.duplicates_unavailable.startswith("partial clone")
            ):
                try:
                    pr_code_stats.write_json_atomic(cache_path, parsed_result)
                except OSError:
                    pass
            results[number] = entry
        except Exception as error:
            results[number] = unavailable_analysis(str(error))
    return results

def _direct_attrs(attributes: Mapping[str, str] | None) -> dict[str, str]:
    if not attributes:
        return {}
    if any(key in attributes for key in ("linguist-generated", "linguist-vendored")):
        return {str(key): str(value) for key, value in attributes.items()}
    return {}


def classify_file(path: str, attributes: Mapping[str, str] | None = None) -> FileCategory:
    attrs = _direct_attrs(attributes)
    generated_value = attrs.get("linguist-generated", "").lower()
    vendored_value = attrs.get("linguist-vendored", "").lower()
    if generated_value in {"set", "true"} or vendored_value in {"set", "true"}:
        return "generated"
    normalized = path.replace("\\", "/")
    segments = [segment for segment in normalized.split("/") if segment]
    basename = segments[-1] if segments else normalized
    if basename in LOCKFILES:
        return "lockfile"
    directories = {segment.casefold() for segment in segments[:-1]}
    stem = basename.rsplit(".", 1)[0] if "." in basename else basename
    generated_disabled = generated_value in {"unset", "false"}
    if not generated_disabled and (
        directories & GENERATED_DIRS
        or GENERATED_BASENAME.search(basename)
        or ".generated." in basename
    ):
        return "generated"
    if (
        directories & TEST_DIRS
        or basename == "conftest.py"
        or basename.endswith(".snap")
        or TEST_STEM.search(stem)
        or CAMEL_TEST_STEM.search(stem)
    ):
        return "test"
    return "source"


def file_line_counts(nodes: Sequence[ChangedFile]) -> list[FileLineCounts]:
    return [
        FileLineCounts(
            path=item.path,
            additions=item.additions,
            deletions=item.deletions,
            base_empty=item.change_type in {"ADDED", "COPIED"},
            head_empty=item.change_type == "DELETED",
            path_change=(
                "added" if item.change_type in {"ADDED", "COPIED"}
                else "removed" if item.change_type == "DELETED"
                else "renamed" if item.change_type == "RENAMED"
                else "modified"
            ),
        )
        for item in nodes
    ]


def classify_files(files: Sequence[FileLineCounts], attributes: Mapping[str, dict[str, str]] | None = None) -> dict[str, FileCategory]:
    result = {}
    path_attrs = attributes or {}
    for item in files:
        path = item.path
        attrs = path_attrs.get(path, {})
        result[path] = classify_file(path, attrs)
    return result


def title_suggests_tests(title: str | None) -> bool:
    if title is None:
        return False
    stripped = re.sub(r"^\s*\[[^\]]*\]\s*", "", title, count=1)
    return bool(TEST_TITLE.match(stripped))


def line_stats(
    files: Sequence[FileLineCounts], title: str | None, entry: ManagedPullRequest | None,
    attributes: Mapping[str, dict[str, str]] | None = None,
) -> LineStats:
    categories: dict[FileCategory, CategoryTotals] = {
        "source": CategoryTotals(),
        "test": CategoryTotals(),
        "generated": CategoryTotals(),
        "lockfile": CategoryTotals(),
    }
    classes = classify_files(files, attributes)
    for item in files:
        path = item.path
        category = classes.get(path, "source")
        bucket = categories[category]
        bucket.additions += item.additions
        bucket.deletions += item.deletions
        bucket.files += 1
    if entry is not None and entry.test_focused is not None:
        test_focused = entry.test_focused
    else:
        test_focused = (
            categories["test"].files > 0 and categories["source"].files == 0
        ) or title_suggests_tests(title)
    existing = LineSplit()
    new_file = LineSplit()
    deleted_file = LineSplit()
    added_paths: set[str] = set()
    removed_paths: set[str] = set()
    for item in files:
        category = classes.get(item.path, "source")
        if category != "source" and not (test_focused and category == "test"):
            continue
        if item.path_change == "added":
            added_paths.add(item.path)
        elif item.path_change == "removed":
            removed_paths.add(item.path)
        if item.base_empty and (not item.head_empty or item.path_change == "added"):
            target = new_file
        elif item.head_empty and (not item.base_empty or item.path_change == "removed"):
            target = deleted_file
        else:
            target = existing
        target.additions += item.additions
        target.deletions += item.deletions
        target.duplicated += item.duplicated
    counted_additions = existing.additions + new_file.additions + deleted_file.additions
    counted_deletions = existing.deletions + new_file.deletions + deleted_file.deletions
    excluded: dict[ExcludedCategory, ExcludedLines] = {}
    if not test_focused and categories["test"].files:
        value = categories["test"]
        excluded["test"] = ExcludedLines(value.additions, value.deletions, value.files)
    if categories["generated"].files:
        value = categories["generated"]
        excluded["generated"] = ExcludedLines(value.additions, value.deletions, value.files)
    if categories["lockfile"].files:
        value = categories["lockfile"]
        excluded["lockfile"] = ExcludedLines(value.additions, value.deletions, value.files)
    return LineStats(
        test_focused=test_focused,
        additions=counted_additions,
        deletions=counted_deletions,
        excluded=excluded,
        classes=classes,
        duplicated=existing.duplicated + new_file.duplicated + deleted_file.duplicated,
        existing=existing,
        new_file=new_file,
        deleted_file=deleted_file,
        files_added=len(added_paths),
        files_removed=len(removed_paths),
    )

def is_human_author(author: Author | None, me: str, ignored: set[str]) -> bool:
    if author is None:
        return True
    if author.typename == "Bot":
        return False
    login = author.login
    if not login:
        return True
    lowered = login.lower()
    return not (
        login.endswith("[bot]")
        or lowered == me.lower()
        or lowered in ignored
    )


def human_counts(pr: PullRequestPayload, me: str, ignored_logins: Sequence[str]) -> HumanCounts:
    ignored = {login.lower() for login in ignored_logins}
    open_threads = 0
    resolved_threads = 0
    approximate = False
    for thread in (pr.review_threads.nodes if pr.review_threads else []):
        comments = thread.comments
        nodes = comments.nodes if comments else []
        total = comments.total_count if comments else None
        if total is not None and total > len(nodes):
            approximate = True
        if any(is_human_author(comment.author, me, ignored) for comment in nodes):
            if thread.is_resolved:
                resolved_threads += 1
            else:
                open_threads += 1
    general = 0
    for comment in (pr.comments.nodes if pr.comments else []):
        if is_human_author(comment.author, me, ignored):
            general += 1
    for review in (pr.reviews.nodes if pr.reviews else []):
        if not is_human_author(review.author, me, ignored):
            continue
        if review.body and review.body.strip():
            general += 1
    return HumanCounts(open=open_threads, resolved=resolved_threads, general=general, approximate=approximate)


def net_analysis_files(result: pr_code_stats.AnalysisResult) -> list[FileLineCounts]:
    return [
        FileLineCounts(
            path=file.path,
            additions=file.additions - file.moved_added - file.duplicated_added,
            deletions=file.deletions - file.moved_removed,
            duplicated=file.duplicated_added,
            base_empty=file.base_empty,
            head_empty=file.head_empty,
            path_change=file.path_change,
        )
        for file in result.files
    ]


def counted_analysis_path(path: str, stats: LineStats) -> bool:
    category = stats.classes.get(path, "source")
    return category == "source" or (stats.test_focused and category == "test")


def counted_analysis_file(file: pr_code_stats.FileStats, stats: LineStats) -> bool:
    return counted_analysis_path(file.path, stats)


def summarize_analysis(result: pr_code_stats.AnalysisResult, stats: LineStats) -> AnalysisSummary:
    counted = [file for file in result.files if counted_analysis_file(file, stats)]
    function_added = []
    function_removed = []
    function_modified = []
    function_moved = []
    python_changed = False
    partial = False
    parse_errors = []
    for file in counted:
        if not file.python:
            continue
        if file.additions > 0 or file.deletions > 0:
            python_changed = True
        if file.parse_error:
            partial = True
            parse_errors.append(file.path)
        value = file.functions
        if value is not None:
            function_added.extend(value.added)
            function_removed.extend(value.removed)
            function_modified.extend(value.modified)
            function_moved.extend(value.moved)
    counted_paths = {file.path for file in counted}
    duplicate_entries = [item for item in result.duplicates if item.range.path in counted_paths]
    duplicate_sources = list(dict.fromkeys(
        f"{item.source.path}:{item.source.start}–{item.source.end}"
        for item in duplicate_entries
    ))
    symlink_entries = [
        item for item in result.symlinks
        if counted_analysis_path(item.path, stats)
    ]
    return AnalysisSummary(
        moved=sum(file.moved_added for file in counted),
        moved_removed=sum(file.moved_removed for file in counted),
        duplicated=sum(file.duplicated_added for file in counted),
        duplicate_sources=duplicate_sources,
        duplicates_unavailable=result.duplicates_unavailable,
        symlinks=symlink_entries,
        functions=pr_code_stats.FunctionStats(added=function_added, removed=function_removed, moved=function_moved, modified=function_modified),
        python_changed=python_changed,
        partial=partial,
        parse_errors=parse_errors,
    )


def validate_amendment_state(state: DashboardState, markers: Mapping[int, Markers]) -> None:
    for entry in state.pull_requests:
        number = entry.number
        is_amendment = markers[number].is_amendment if number in markers else False
        if is_amendment and (entry.ready_at_head is not None or entry.depends_on is not None):
            raise DashboardError(f"PR #{number} is an amendment and cannot have readyAtHead or dependsOn")
        for dep in entry.depends_on or []:
            if markers[dep].is_amendment if dep in markers else False:
                raise DashboardError(f"PR #{number} dependsOn names amendment PR #{dep}")


def edge_closes_cycle(edges: Sequence[tuple[int, int]], source: int, target: int) -> bool:
    adjacency: dict[int, list[int]] = defaultdict(list)
    for edge_source, edge_target in edges:
        adjacency[edge_source].append(edge_target)
    pending = [target]
    seen = set()
    while pending:
        current = pending.pop()
        if current == source:
            return True
        if current in seen:
            continue
        seen.add(current)
        pending.extend(adjacency.get(current, ()))
    return False

def build_model(
    state: DashboardState, prs: Sequence[PullRequestPayload], *, me: str,
    ignore_logins: Sequence[str] = (),
    attribute_source: AttributeSource | Mapping[str, dict[str, str]] | None = None,
    analysis_source: AnalysisSource | Mapping[int, AnalysisEntryPayload] | None = None,
    checkout_dir: Path | None = None,
    cache_dir: Path | None = None,
) -> DashboardModelData:
    repository = state.repository
    entries = {entry.number: entry for entry in state.pull_requests}
    by_number = {pr.number: pr for pr in prs}
    markers = {number: parse_markers(pr, repository) for number, pr in by_number.items()}
    validate_amendment_state(state, markers)

    drawn: dict[int, PullRequestPayload] = {}
    for number, pr in by_number.items():
        if pr.state != "OPEN":
            continue
        if markers[number].is_amendment or number in entries:
            drawn[number] = pr
    main_numbers = {
        number for number in drawn
        if number in entries and not markers[number].is_amendment
    }
    amendment_numbers = set(drawn) - main_numbers

    analyses: dict[int, AnalysisEntryPayload] = {}
    if analysis_source is not None:
        source_error = None
        if callable(analysis_source):
            checkout = checkout_dir or Path.cwd()
            cache = cache_dir or Path("~/pr-dashboard/cache")
            try:
                source_result = analysis_source(state, list(drawn.values()), checkout, cache)
            except Exception as error:
                source_result = None
                source_error = str(error)
        else:
            source_result = analysis_source
        if source_error is None and not isinstance(source_result, Mapping):
            source_error = f"returned {type(source_result).__name__}"
        if source_error is not None:
            analyses = {
                number: unavailable_analysis(f"analysis failed: {source_error}")
                for number in drawn
            }
        elif isinstance(source_result, Mapping):
            analyses = dict(source_result)

    warnings = []
    branch_owners: dict[str, int] = {}
    for number in sorted(drawn):
        head = drawn[number].head_ref_name
        if same_repo_head(drawn[number], repository) and head is not None and head not in branch_owners:
            branch_owners[head] = number
    for number in sorted(set(by_number) - set(drawn)):
        pr = by_number[number]
        if pr.state != "OPEN":
            continue
        owner = branch_owners.get(pr.base_ref_name) if pr.base_ref_name is not None else None
        if owner is not None:
            warnings.append(f"#{number} is based on #{owner}'s branch but is neither listed nor an amendment.")
    for number in sorted(amendment_numbers):
        target = markers[number].target
        if not markers[number].target_external and target in by_number:
            target_pr = by_number[target]
            base = drawn[number].base_ref_name
            head = target_pr.head_ref_name
            if base != head:
                warnings.append(f"#{number} amends #{target}, but its base {base} isn't #{target}'s head branch {head}.")

    depends_edges = []
    for number in sorted(main_numbers):
        managed_entry = entries[number]
        if managed_entry.depends_on is not None:
            for dep in managed_entry.depends_on:
                if dep in main_numbers:
                    depends_edges.append((dep, number))
    DependencyGraph(main_numbers, depends_edges)

    stacked_edges: list[tuple[int, int]] = []
    for number in sorted(main_numbers):
        pr = drawn[number]
        managed_entry = entries[number]
        if managed_entry.depends_on is not None:
            continue
        base = pr.base_ref_name
        for other in sorted(main_numbers):
            if (
                other != number
                and same_repo_head(drawn[other], repository)
                and drawn[other].head_ref_name == base
            ):
                if edge_closes_cycle([*depends_edges, *stacked_edges], other, number):
                    warnings.append(f"Skipping unchecked base edge #{other} → #{number}: it would create a dependency cycle.")
                else:
                    stacked_edges.append((other, number))
                break
    amends_edges = []
    for number in sorted(amendment_numbers):
        target = markers[number].target
        if not markers[number].target_external and target in drawn:
            amends_edges.append((number, target))

    graph = DependencyGraph(main_numbers, depends_edges + stacked_edges)
    topo_index = {number: index for index, number in enumerate(graph.topological_order)}
    layers: dict[int, int] = {}
    for number in graph.topological_order:
        parents = graph.parents[number]
        layers[number] = 0 if not parents else 1 + max(layers[parent] for parent in parents)

    def root_main(number: int) -> int | None:
        current = number
        seen = set()
        while current in amendment_numbers and current not in seen:
            seen.add(current)
            if markers[current].target_external:
                return None
            target = markers[current].target
            if target in main_numbers:
                return target
            if target not in amendment_numbers:
                return None
            current = target
        return current if current in main_numbers else None

    amendment_roots = {number: root_main(number) for number in amendment_numbers}
    columns = dict(layers)
    for number in amendment_numbers:
        root = amendment_roots[number]
        columns[number] = layers.get(root, 0) if root is not None else 0

    all_path_set = {
        item.path for pr in drawn.values()
        for item in (pr.files.nodes if pr.files else [])
    }
    for cached_entry in analyses.values():
        if isinstance(cached_entry, AnalysisOkEntry):
            all_path_set.update(file.path for file in cached_entry.result.files)
    all_paths = sorted(all_path_set)
    if callable(attribute_source):
        attributes = attribute_source(all_paths, repository) or {}
    elif isinstance(attribute_source, Mapping):
        attributes = attribute_source
    else:
        attributes = load_git_attributes(all_paths, repository, cwd=checkout_dir or Path.cwd())

    amendment_children: dict[int, list[int]] = defaultdict(list)
    for number in amendment_numbers:
        target = markers[number].target
        if not markers[number].target_external and target in drawn:
            amendment_children[target].append(number)

    nodes: dict[int, PullRequestNode] = {}
    for number, pr in drawn.items():
        entry = entries.get(number)
        targeters = sorted(amendment_children.get(number, []))
        reasons = []
        if targeters:
            label = "amendment" if len(targeters) == 1 else "amendments"
            reasons.append(f"{len(targeters)} open {label}: {', '.join(f'#{item}' for item in targeters)}")
        is_amendment = number in amendment_numbers
        if is_amendment:
            attestation = markers[number].attestation
            head = pr.head_ref_oid
            if not attestation:
                reasons.append("No attestation")
            elif not sha_matches(attestation, head):
                reasons.append(f"Attestation is for {attestation[:7]}, head is {head[:7]}")
        else:
            ready_at = entry.ready_at_head if entry is not None else None
            head = pr.head_ref_oid
            if not ready_at:
                reasons.append("Not marked ready")
            elif not sha_matches(ready_at, head):
                reasons.append(f"New head since marked ready at {ready_at[:7]}")
        drawn_depends = [dep for dep in ((entry.depends_on or []) if entry is not None else []) if dep in main_numbers]
        github_files = file_line_counts(pr.files.nodes if pr.files else [])
        analysis_entry = analyses.get(number)
        analysis_result = None
        analysis_error = None
        summary: AnalysisSummary | None = None
        if isinstance(analysis_entry, AnalysisOkEntry):
            analysis_result = analysis_entry.result
        elif isinstance(analysis_entry, AnalysisUnavailableEntry):
            analysis_error = analysis_entry.reason
        if analysis_result is not None:
            try:
                source_files = net_analysis_files(analysis_result)
                stats = line_stats(source_files, pr.title, entry, attributes)
                summary = summarize_analysis(analysis_result, stats)
                stats = dc_replace(
                    stats,
                    moved=summary.moved,
                    moved_removed=summary.moved_removed,
                    duplicated=summary.duplicated,
                    duplicate_sources=summary.duplicate_sources,
                    duplicates_unavailable=summary.duplicates_unavailable,
                    symlinks=summary.symlinks,
                )
                local_additions = sum(file.additions for file in analysis_result.files)
                local_deletions = sum(file.deletions for file in analysis_result.files)
                local_additions += sum(1 for item in analysis_result.symlinks if item.new_target is not None)
                local_deletions += sum(1 for item in analysis_result.symlinks if item.old_target is not None)
                github_additions = sum(file.additions for file in github_files)
                github_deletions = sum(file.deletions for file in github_files)
                if (local_additions, local_deletions) != (github_additions, github_deletions):
                    stats = dc_replace(stats, local_note=(
                        f"Local diff +{local_additions} −{local_deletions} differs from "
                        f"GitHub's +{github_additions} −{github_deletions}."
                    ))
            except Exception as error:
                analysis_result = None
                analysis_error = f"invalid analysis result: {type(error).__name__}"
        if analysis_result is None:
            stats = line_stats(github_files, pr.title, entry, attributes)
            summary = None
        nodes[number] = PullRequestNode(
            number=number,
            pr=pr,
            entry=entry,
            drawn_depends=drawn_depends,
            markers=markers[number],
            is_amendment=is_amendment,
            ready=not reasons,
            reasons=reasons,
            column=columns[number],
            root=amendment_roots.get(number),
            lines=stats,
            analysis=analysis_result,
            analysis_error=analysis_error,
            function_summary=summary,
            humans=human_counts(pr, me, ignore_logins),
        )


    merged_closed = [
        by_number[entry.number] for entry in state.pull_requests
        if entry.number in by_number and by_number[entry.number].state in {"MERGED", "CLOSED"}
    ]
    return DashboardModelData(
        state=state,
        me=me,
        nodes=nodes,
        topo_index=topo_index,
        depends_edges=sorted(set(depends_edges)),
        stacked_edges=sorted(set(stacked_edges)),
        amends_edges=sorted(set(amends_edges)),
        warnings=warnings,
        merged_closed=merged_closed,
        branch_owners=branch_owners,
    )


def lane_key(node: PullRequestNode) -> LaneKey:
    if node.is_amendment:
        return "ready-amendment" if node.ready else "progress-amendment"
    return "ready-main" if node.ready else "progress-main"


def layout(model: DashboardModelData) -> LayoutInfo:
    nodes = model.nodes
    lane_nodes: dict[LaneKey, list[PullRequestNode]] = {key: [] for key, _ in LANES}
    for node in nodes.values():
        lane_nodes[lane_key(node)].append(node)
    max_column = max((node.column for node in nodes.values()), default=0)
    column_count = max_column + 1
    cells: dict[LaneKey, dict[int, list[PullRequestNode]]] = {}
    lane_heights: dict[LaneKey, int] = {}
    for key, _ in LANES:
        per_column: dict[int, list[PullRequestNode]] = defaultdict(list)
        for node in lane_nodes[key]:
            per_column[node.column].append(node)
        for column, items in per_column.items():
            if key.endswith("main"):
                items.sort(key=lambda item: model.topo_index.get(item.number, len(model.topo_index)))
            else:
                def amendment_key(item: PullRequestNode) -> tuple[int, int, int]:
                    root = item.root
                    return (
                        model.topo_index.get(root, len(model.topo_index)) if root is not None else len(model.topo_index),
                        item.markers.depth,
                        item.number,
                    )
                items.sort(key=amendment_key)
        cells[key] = dict(per_column)
        rows = max((len(items) for items in per_column.values()), default=0)
        if rows:
            lane_heights[key] = LANE_HEADER + rows * CARD_H + (rows - 1) * ROW_GAP + LANE_BOTTOM
        else:
            lane_heights[key] = LANE_HEADER + NONE_ROW + 14
    lane_y: dict[LaneKey, int] = {}
    y = 0
    positions = {}
    for key, _ in LANES:
        lane_y[key] = y
        for column, items in cells[key].items():
            for row, node in enumerate(items):
                positions[node.number] = CardPosition(
                    x=LEFT_MARGIN + column * (CARD_W + COL_GAP),
                    y=y + LANE_HEADER + row * (CARD_H + ROW_GAP),
                )
        y += lane_heights[key]
    width = max(
        760,
        LEFT_MARGIN + column_count * CARD_W + max(0, column_count - 1) * COL_GAP + RIGHT_MARGIN,
    )
    return LayoutInfo(
        positions=positions,
        lane_y=lane_y,
        lane_heights=lane_heights,
        width=width,
        height=y,
    )


@dataclass(frozen=True, slots=True)
class MergeStateInfo:
    label: str
    kind: BadgeKind
    tooltip: str


def badge(text: str, kind: BadgeKind, tooltip: str) -> str:
    return f'<span class="badge {kind}" title="{_escape(tooltip)}">{_escape(text)}</span>'


def pr_badges(pr: PullRequestPayload) -> str:
    result = []
    mergeable = pr.mergeable
    if mergeable == "MERGEABLE":
        result.append(badge("no conflicts", "ok", "GitHub reports this pull request has no merge conflicts."))
    elif mergeable == "CONFLICTING":
        result.append(badge("conflicts", "bad", "GitHub reports merge conflicts with the base branch."))
    else:
        result.append(badge("checking", "neutral", "GitHub has not finished calculating mergeability."))
    state = pr.merge_state_status
    state_info: dict[MergeStateKey, MergeStateInfo] = {
        "CLEAN": MergeStateInfo("clean", "ok", "All required checks and reviews are satisfied."),
        "HAS_HOOKS": MergeStateInfo("clean", "ok", "Merge requirements are satisfied; repository hooks may run."),
        "UNSTABLE": MergeStateInfo("unstable", "warn", "Non-required checks are failing."),
        "BEHIND": MergeStateInfo("behind base", "warn", "The head branch is behind the base branch."),
        "BLOCKED": MergeStateInfo("blocked", "warn", "Required reviews or checks are missing."),
        "DRAFT": MergeStateInfo("draft", "warn", "The pull request is still marked as a draft."),
        "DIRTY": MergeStateInfo("dirty", "bad", "The merge cannot be performed cleanly."),
        "UNKNOWN": MergeStateInfo("unknown", "neutral", "GitHub does not know the merge state."),
    }
    info = state_info.get(state if state is not None else "UNKNOWN", state_info["UNKNOWN"])
    result.append(badge(info.label, info.kind, info.tooltip))
    ci_state = None
    commit_nodes = pr.commits.nodes if pr.commits else []
    if commit_nodes:
        commit = commit_nodes[0].commit
        rollup = commit.status_check_rollup if commit else None
        if rollup is not None:
            ci_state = rollup.state
    if ci_state == "SUCCESS":
        result.append(badge("CI passing", "ok", "The latest head commit's status checks are passing."))
    elif ci_state in {"FAILURE", "ERROR"}:
        result.append(badge("CI failing", "bad", "The latest head commit has failing status checks."))
    elif ci_state in {"PENDING", "EXPECTED"}:
        result.append(badge("CI pending", "warn", "The latest head commit's status checks are still pending."))
    else:
        result.append(badge("no CI", "neutral", "The latest head commit has no status check rollup."))
    decision = pr.review_decision
    if decision == "APPROVED":
        result.append(badge("approved", "ok", "The pull request has the required approving reviews."))
    elif decision == "CHANGES_REQUESTED":
        result.append(badge("changes requested", "bad", "A reviewer has requested changes."))
    elif decision == "REVIEW_REQUIRED":
        result.append(badge("review required", "neutral", "A review is required before merge."))
    return "".join(result)


def exclusion_title(excluded: Mapping[ExcludedCategory, ExcludedLines]) -> str:
    parts = []
    labels = {"test": "tests", "generated": "generated", "lockfile": "lockfiles"}
    for category in ("test", "generated", "lockfile"):
        stats = excluded.get(category)
        if stats:
            files = stats.files
            parts.append(f"{labels[category]}: +{stats.additions} −{stats.deletions} in {files} {'file' if files == 1 else 'files'}")
    return "; ".join(parts)


def note_html(note: str, repository: str) -> str:
    bits = []
    position = 0
    for match in re.finditer(r"https://\S+", note):
        bits.append(_escape(note[position:match.start()]))
        token = match.group(0)
        end = len(token)
        while end and token[end - 1] in ").,>":
            end -= 1
        url = token[:end]
        label = "link"
        try:
            parsed = urlsplit(url)
        except ValueError:
            parsed = None
        segments = [segment for segment in parsed.path.split("/") if segment] if parsed else []
        if (
            parsed
            and parsed.netloc.casefold() == "github.com"
            and len(segments) == 4
            and segments[2] == "pull"
            and segments[3].isdigit()
            and f"{segments[0]}/{segments[1]}".casefold() == repository.casefold()
        ):
            label = f"#{segments[3]}"
            if parsed.fragment:
                label += " comment"
        bits.append(_https_link(url, label))
        bits.append(_escape(token[end:]))
        position = match.end()
    bits.append(_escape(note[position:]))
    return "".join(bits)


def limited_tooltip_names(label: str, names: Sequence[str]) -> str | None:
    if not names:
        return None
    shown = list(names[:8])
    if len(names) > 8:
        shown.append(f"and {len(names) - 8} more")
    return f"{label}: {', '.join(shown)}"


def functions_tooltip(summary: AnalysisSummary) -> str:
    functions = summary.functions
    moved_names = [f"{item.from_} → {item.to}" for item in functions.moved]
    lines = [
        value for value in (
            limited_tooltip_names("Added", functions.added),
            limited_tooltip_names("Removed", functions.removed),
            limited_tooltip_names("Moved", moved_names),
            limited_tooltip_names("Modified", functions.modified),
        )
        if value
    ]
    if summary.parse_errors:
        lines.append("Parse errors: " + ", ".join(summary.parse_errors))
    return "\n".join(lines)


def card_html(node: PullRequestNode, position: CardPosition, branch_owners: Mapping[str, int], repository: str) -> str:
    pr = node.pr
    entry = node.entry
    markers = node.markers
    number = node.number
    classes = "card " + ("ready" if node.ready else "progress") + (" amendment" if node.is_amendment else " main")
    bits = [f'<div class="{classes}" id="pr-{number}" style="left: {position.x}px; top: {position.y}px">']
    bits.append('<div class="card-top">')
    bits.append(_https_link(pr.url, f"#{number}", "pr-number"))
    if node.is_amendment:
        if markers.target_external and markers.target_repository:
            target_label = f'{markers.target_repository}#{markers.target}'
        else:
            target_label = f'#{markers.target}'
        bits.append(f'<span class="tag">d{markers.depth} → {_escape(target_label)}</span>')
    else:
        bits.append('<span class="tag">d0</span>')
    if markers.review_fix:
        bits.append('<span class="tag accent">review-fix</span>')
    if pr.is_draft:
        bits.append('<span class="tag">draft</span>')
    bits.append('<span class="card-links">')
    if markers.owner_url:
        bits.append(_https_link(markers.owner_url, "session"))
    if entry is not None and entry.managed_by:
        bits.append(_https_link(entry.managed_by, "child coordinator"))
    bits.append("</span></div>")
    title = pr.title or ""
    bits.append(f'<div class="title" title="{_escape(title)}">{_escape(title)}</div>')
    lines = node.lines
    line_title = "Counted lines"
    if lines.local_note:
        line_title += "\n" + lines.local_note
    duplicates_unavailable = lines.duplicates_unavailable
    if duplicates_unavailable:
        line_title += "\n" + duplicates_unavailable
    bits.append('<div class="lines">')
    metric_segments = []
    split_groups = line_split_groups(lines)
    duplicated = lines.duplicated
    use_line_split = bool(
        lines.new_file.additions or lines.new_file.deletions or lines.new_file.duplicated
        or lines.deleted_file.additions or lines.deleted_file.deletions or lines.deleted_file.duplicated
    )
    if use_line_split:
        line_title += "\n" + "\n".join(split_groups)
        if duplicated:
            line_title += "\n" + duplicate_tooltip(lines)
        for group in split_groups:
            metric_segments.append(LineMetric(group, line_title, "line-count"))
    else:
        if lines.additions:
            metric_segments.append(LineMetric(f'+{lines.additions}', line_title, "line-count"))
        if lines.deletions:
            metric_segments.append(LineMetric(f'−{lines.deletions}', line_title, "line-count"))
    moved_display = max(lines.moved, lines.moved_removed)
    if moved_display:
        moved_title = (
            f'{lines.moved} added and {lines.moved_removed} removed lines are moved, '
            're-indented or reformatted code (variables may be renamed) and are left out of +/−.'
        )
        metric_segments.append(LineMetric(f'{moved_display} moved', moved_title, "moved"))
    if duplicated and not use_line_split:
        metric_segments.append(LineMetric(f'{duplicated} duplicated', duplicate_tooltip(lines), "duplicated"))
    symlinks_changed = len(lines.symlinks)
    if symlinks_changed:
        symlink_lines = []
        for item in lines.symlinks:
            old_target = item.old_target if item.old_target is not None else "∅"
            new_target = item.new_target if item.new_target is not None else "∅"
            symlink_lines.append(f'{item.path}: {old_target} → {new_target}')
        symlink_title = "Symlink target lines are not counted."
        if symlink_lines:
            symlink_title += "\n" + "\n".join(symlink_lines)
        label = "symlink target changed" if symlinks_changed == 1 else "symlink targets changed"
        metric_segments.append(LineMetric(f'{symlinks_changed} {label}', symlink_title, "symlinks"))
    if metric_segments and not any(metric.css_class == "line-count" for metric in metric_segments):
        first = metric_segments[0]
        metric_segments[0] = LineMetric(first.text, line_title + "\n" + first.tooltip, first.css_class)
    for index, metric in enumerate(metric_segments):
        prefix = " · " if index else ""
        bits.append(f'<span class="{metric.css_class}" title="{_escape(metric.tooltip)}">{_escape(prefix + metric.text)}</span>')
    if not moved_display and node.analysis_error:
        prefix = " · " if metric_segments else ""
        bits.append(f'<span class="moved" title="{_escape(node.analysis_error)}">{_escape(prefix + "moves n/a")}</span>')
    if not metric_segments and not node.analysis_error:
        bits.append(f'<span class="empty-lines" title="{_escape(line_title)}">no counted line changes</span>')
    if lines.excluded:
        excluded_title = exclusion_title(lines.excluded)
        excluded_add = sum(item.additions for item in lines.excluded.values())
        excluded_del = sum(item.deletions for item in lines.excluded.values())
        excluded_parts = []
        if excluded_add:
            excluded_parts.append(f"+{excluded_add}")
        if excluded_del:
            excluded_parts.append(f"−{excluded_del}")
        if excluded_parts:
            bits.append(f'<span class="excluded" title="{_escape(excluded_title)}"> · excl. {" ".join(excluded_parts)}</span>')
    if lines.test_focused:
        bits.append('<span class="tag small">tests counted</span>')
    bits.append('</div>')
    row_parts = []
    row_tooltip = []
    file_count_parts = []
    if lines.files_added:
        file_count_parts.append(f'+{lines.files_added}')
    if lines.files_removed:
        file_count_parts.append(f'−{lines.files_removed}')
    if file_count_parts:
        row_parts.append("Files: " + " ".join(file_count_parts))
        row_tooltip.append("Files +N −M counts paths added and removed, symlinks included; renames and type changes don't count.")
    summary = node.function_summary
    if node.analysis is not None and summary and summary.python_changed:
        functions = summary.functions
        count_parts = []
        if functions.added:
            count_parts.append(f'+{len(functions.added)}')
        if functions.removed:
            count_parts.append(f'−{len(functions.removed)}')
        other_parts = []
        if functions.moved:
            other_parts.append(f'{len(functions.moved)} moved')
        if functions.modified:
            other_parts.append(f'{len(functions.modified)} modified')
        function_text = ""
        if count_parts or other_parts:
            function_text = "Functions:"
            if count_parts:
                function_text += " " + " ".join(count_parts)
            if other_parts:
                function_text += (" · " if count_parts else " ") + " · ".join(other_parts)
            if summary.partial:
                function_text += " (partial)"
        if function_text:
            row_parts.append(function_text)
            row_tooltip.append(functions_tooltip(summary))
    if row_parts:
        text = " · ".join(row_parts)
        bits.append(f'<div class="functions" title="{_escape("\n".join(row_tooltip))}">{_escape(text)}</div>')
    humans = node.humans
    if humans.open or humans.resolved:
        prefix = "≥" if humans.approximate else ""
        human_parts = []
        if humans.open:
            human_parts.append(f'{prefix}{humans.open} open')
        if humans.resolved:
            human_parts.append(f'{prefix}{humans.resolved} resolved')
        if humans.general:
            noun = "comment" if humans.general == 1 else "comments"
            human_parts.append(f'{humans.general} other {noun}')
        text = "Human threads: " + " · ".join(human_parts)
    elif humans.general:
        text = f"Human comments: {humans.general}"
    else:
        text = "No human comments"
    bits.append(f'<div class="humans" title="{_escape(text)}">{_escape(text)}</div>')
    bits.append(f'<div class="badges">{pr_badges(pr)}</div>')
    base = pr.base_ref_name or ""
    base_owner = branch_owners.get(base)
    base_text = f"on #{base_owner}" if base_owner is not None else f"base {base}"
    depends = node.drawn_depends
    if depends:
        base_text += " · needs " + ", ".join(f"#{dep}" for dep in depends)
    bits.append(f'<div class="base" title="{_escape(base_text)}">{_escape(base_text)}</div>')
    if not node.ready:
        reasons = "; ".join(node.reasons)
        bits.append(f'<div class="reasons" title="{_escape(reasons)}">{_escape(reasons)}</div>')
    if entry is not None and entry.note:
        note = entry.note
        bits.append(f'<div class="note" title="{_escape(note)}">{note_html(note, repository)}</div>')
    bits.append('</div>')
    return "".join(bits)


def edge_path(layout_info: LayoutInfo, source: int, target: int, kind: EdgeKind) -> str:
    positions = layout_info.positions
    if source not in positions or target not in positions:
        return ""
    sx = positions[source].x + CARD_W
    cx1: float
    cx2: float
    if positions[source].x == positions[target].x:
        sy = positions[source].y + CARD_H * 0.30
        tx = positions[target].x + CARD_W
        ty = positions[target].y + CARD_H * 0.75
        cx1 = cx2 = sx + RIGHT_MARGIN
    else:
        sy = positions[source].y + CARD_H / 2
        tx = positions[target].x
        ty = positions[target].y + CARD_H / 2
        offset = COL_GAP / 2
        cx1 = sx + offset
        cx2 = tx - offset
    def coordinate(value: float) -> str:
        return f"{value:.1f}".rstrip("0").rstrip(".")

    d = (
        f"M {coordinate(sx)} {coordinate(sy)} C {coordinate(cx1)} {coordinate(sy)}, "
        f"{coordinate(cx2)} {coordinate(ty)}, {coordinate(tx)} {coordinate(ty)}"
    )
    return f'<path class="edge {kind}" data-from="{source}" data-to="{target}" d="{d}" marker-end="url(#arrow-{kind})"/>'


CSS = """
:root {
  color-scheme: light dark;
  --bg-light: #f6f8fa; --bg-dark: #0d1117;
  --panel-light: #ffffff; --panel-dark: #161b22;
  --lane-light: rgba(9, 105, 218, 0.035); --lane-dark: rgba(88, 166, 255, 0.045);
  --text-light: #1f2328; --text-dark: #e6edf3;
  --muted-light: #59636e; --muted-dark: #9198a1;
  --border-light: #d1d9e0; --border-dark: #3d444d;
  --ready-light: #1a7f37; --ready-dark: #3fb950;
  --progress-light: #9a6700; --progress-dark: #d29922;
  --accent-light: #8250df; --accent-dark: #d2a8ff;
  --bad-light: #cf222e; --bad-dark: #f85149;
  --warn-light: #9a6700; --warn-dark: #d29922;
  --bg: var(--bg-light); --panel: var(--panel-light); --lane-bg: var(--lane-light);
  --text: var(--text-light); --muted: var(--muted-light); --border: var(--border-light);
  --ready: var(--ready-light); --progress: var(--progress-light); --accent: var(--accent-light);
  --bad: var(--bad-light); --warn: var(--warn-light);
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: var(--bg-dark); --panel: var(--panel-dark); --lane-bg: var(--lane-dark);
    --text: var(--text-dark); --muted: var(--muted-dark); --border: var(--border-dark);
    --ready: var(--ready-dark); --progress: var(--progress-dark); --accent: var(--accent-dark);
    --bad: var(--bad-dark); --warn: var(--warn-dark);
  }
}
@supports (color: light-dark(white, black)) {
  :root {
    --bg: light-dark(var(--bg-light), var(--bg-dark));
    --panel: light-dark(var(--panel-light), var(--panel-dark));
    --lane-bg: light-dark(var(--lane-light), var(--lane-dark));
    --text: light-dark(var(--text-light), var(--text-dark));
    --muted: light-dark(var(--muted-light), var(--muted-dark));
    --border: light-dark(var(--border-light), var(--border-dark));
    --ready: light-dark(var(--ready-light), var(--ready-dark));
    --progress: light-dark(var(--progress-light), var(--progress-dark));
    --accent: light-dark(var(--accent-light), var(--accent-dark));
    --bad: light-dark(var(--bad-light), var(--bad-dark));
    --warn: light-dark(var(--warn-light), var(--warn-dark));
  }
}
* { box-sizing: border-box; }
body {
  margin: 0; padding: 24px; background: var(--bg); color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Noto Sans", Helvetica, Arial, sans-serif;
  font-size: 14px; line-height: 1.35;
}
a { color: light-dark(#0969da, #58a6ff); text-decoration: none; }
a:hover { text-decoration: underline; }
header { max-width: 1280px; margin-bottom: 18px; }
h1 { font-size: 24px; margin: 0 0 6px; }
.meta, .summary, .legend { color: var(--muted); margin: 5px 0; }
.legend { display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: center; max-width: 1280px; }
.legend .sample { display: inline-block; width: 42px; border-top: 2px solid var(--text); vertical-align: middle; margin-right: 4px; }
.legend .sample.stacked { border-top-style: dashed; border-color: var(--muted); }
.legend .sample.amends { border-top-style: dotted; border-color: var(--accent); }
.legend .swatch { display: inline-block; width: 10px; height: 10px; border-radius: 3px; margin-right: 4px; vertical-align: -1px; }
.legend .swatch.ready { background: var(--ready); }
.legend .swatch.progress { background: var(--progress); }
.warnings { max-width: 1280px; border: 1px solid var(--warn); border-radius: 8px; padding: 10px 14px; margin: 12px 0; background: light-dark(#fff8c5, rgba(187,128,9,.15)); }
.warnings strong { display: block; margin-bottom: 4px; }
.warnings ul { margin: 0; padding-left: 20px; }
.scroll { overflow-x: auto; padding-bottom: 12px; }
.board { position: relative; min-height: 100px; }
.edges { position: absolute; inset: 0; z-index: 1; pointer-events: none; overflow: visible; }
.edge { fill: none; stroke: var(--text); stroke-width: 2; opacity: .72; }
.edge.stacked { stroke: var(--muted); stroke-dasharray: 7 5; }
.edge.amends { stroke: var(--accent); stroke-dasharray: 1.5 5; stroke-linecap: round; }
#arrow-depends path { fill: var(--text); }
#arrow-stacked path { fill: var(--muted); }
#arrow-amends path { fill: var(--accent); }
.lane { position: absolute; left: 0; right: 0; z-index: 0; background: var(--lane-bg); border-top: 1px solid var(--border); }
.lane h2 { position: absolute; left: 24px; top: 12px; margin: 0; font-size: 16px; }
.lane-count, .empty-lines { color: var(--muted); font-weight: 500; }
.subheading { position: absolute; left: 270px; top: 15px; color: var(--muted); font-size: 12px; }
.none { position: absolute; left: 24px; top: 58px; color: var(--muted); font-style: italic; }
.card {
  position: absolute; z-index: 2; width: __CARD_W__px; height: __CARD_H__px; overflow: hidden;
  display: flex; flex-direction: column; gap: 3px; padding: 7px 10px;
  background: var(--panel); border: 1px solid var(--border); border-radius: 9px;
  box-shadow: 0 2px 8px light-dark(rgba(31,35,40,.08), rgba(1,4,9,.45));
  font-size: 12px; line-height: 1.25;
}
.card.ready { border-left: 5px solid var(--ready); }
.card.progress { border-left: 5px solid var(--progress); }
.card.amendment { border-top-style: dashed; }
.card-top { display: flex; align-items: center; gap: 5px; min-height: 20px; white-space: nowrap; }
.pr-number { font-weight: 700; font-size: 13px; }
.card-links { margin-left: auto; display: flex; gap: 7px; color: var(--muted); overflow: hidden; }
.tag {
  flex: none; border: 1px solid var(--border); border-radius: 999px; padding: 0 5px;
  color: var(--muted); font-size: 10.5px; line-height: 16px; background: light-dark(#f6f8fa, #21262d);
}
.tag.accent { color: var(--accent); border-color: var(--accent); }
.tag.small { margin-left: 5px; line-height: 14px; }
.title {
  height: 32px; font-weight: 650; font-size: 12.5px; overflow: hidden;
  display: -webkit-box; -webkit-line-clamp: 2; line-clamp: 2; -webkit-box-orient: vertical;
}
.lines {
  overflow: hidden; min-height: 15px; max-height: 46px; white-space: normal;
}
.base { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-height: 15px; }
.functions { color: var(--muted); overflow: hidden; min-height: 15px; max-height: 31px; white-space: normal; }
.moved { color: var(--muted); cursor: help; }
.line-count { font-weight: 650; }
.excluded { color: var(--muted); cursor: help; }
.humans, .reasons, .note {
  overflow: hidden; overflow-wrap: break-word; min-height: 15px;
  display: -webkit-box; -webkit-line-clamp: 2; line-clamp: 2; -webkit-box-orient: vertical;
}
.badges { display: flex; flex-wrap: wrap; gap: 3px; }
.badge { border-radius: 4px; padding: 1px 4px; font-size: 10.5px; line-height: 14px; border: 1px solid var(--border); }
.badge.ok { color: var(--ready); border-color: var(--ready); }
.badge.warn { color: var(--warn); border-color: var(--warn); }
.badge.bad { color: var(--bad); border-color: var(--bad); }
.badge.neutral { color: var(--muted); }
.reasons { color: var(--progress); }
.note { color: var(--accent); font-weight: 650; }
.note a { color: inherit; text-decoration: underline; }
footer { max-width: 1280px; color: var(--muted); margin-top: 14px; }
footer ul { margin: 6px 0 0; padding-left: 22px; }
"""


def render_html(model: DashboardModelData, *, now: datetime | None = None) -> str:
    generated_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    stamp = generated_at.isoformat(timespec="seconds").replace("+00:00", "Z")
    updated = generated_at.strftime("%Y-%m-%d %H:%M UTC")
    state = model.state
    title = state.title or f"PRs in {state.repository}"
    layout_info = layout(model)
    nodes = model.nodes
    counts = {key: 0 for key, _ in LANES}
    for node in nodes.values():
        counts[lane_key(node)] += 1

    bits = [
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n',
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n',
        '<meta name="color-scheme" content="light dark">\n',
        f'<meta name="pr-dashboard-generated" content="{stamp}">\n',
        f'<title>{_escape(title)}</title>\n<style>{CSS.replace("__CARD_H__", str(CARD_H)).replace("__CARD_W__", str(CARD_W))}</style>\n</head>\n<body>\n<header>\n',
        f'<h1>{_escape(title)}</h1>\n',
    ]
    if state.coordinator:
        bits.append(f'<div class="meta">Coordinator: {_https_link(state.coordinator, state.coordinator)}</div>\n')
    bits.append(f'<div class="meta">Updated {updated}</div>\n')
    bits.append(
        '<div class="summary">'
        f'{counts["ready-main"]} ready for your review · {counts["progress-main"]} in progress · '
        f'{counts["ready-amendment"]} amendments ready · {counts["progress-amendment"]} amendments in progress · '
        f'{len(model.merged_closed)} merged/closed'
        '</div>\n'
    )
    bits.append("""<div class="legend">
<span><span class="sample depends"></span>recorded dependency</span>
<span><span class="sample stacked"></span>unchecked GitHub base</span>
<span><span class="sample amends"></span>amendment → target</span>
<span><span class="swatch ready"></span>ready</span>
<span><span class="swatch progress"></span>in progress</span>
<span>Columns are dependency layers: each PR sits right of the PRs it needs.</span>
<span>Solid arrows are dependencies you recorded; dashed arrows are GitHub bases whose dependency hasn't been checked; dotted arrows point from an amendment to its target.</span>
<span>Line counts exclude tests, generated files and lockfiles unless the PR focuses on tests. Hover a count for what was excluded.</span>
<span>Lines in new and deleted files are counted apart from the rest, including files that were or become empty, whitespace-only or symlinks.</span>
<span>Files +N −M counts paths added and removed, symlinks included; renames and type changes don't count.</span>
<span>Duplicated lines count once as duplicated, not as new unique code; symlink target changes are reported separately, not counted as lines.</span>
<span>Moved lines count once as moved, not as added and removed. Matching tolerates annotation spelling changes and annotations on local variables, but not changes to parameter, return or field types.</span>
<span>Function counts cover Python files, including methods and nested functions.</span>
<span>Human threads and comments exclude bots and """ + _escape(model.me) + ".</span>\n</div>\n")
    if model.warnings:
        bits.append('<div class="warnings"><strong>Warnings</strong><ul>')
        for warning in model.warnings:
            bits.append(f'<li>{_escape(warning)}</li>')
        bits.append('</ul></div>\n')
    bits.append('</header>\n')
    bits.append(f'<div class="scroll"><div class="board" style="width: {layout_info.width}px; height: {layout_info.height}px">\n')
    bits.append(f'<svg class="edges" width="{layout_info.width}" height="{layout_info.height}" viewBox="0 0 {layout_info.width} {layout_info.height}" aria-hidden="true">')
    bits.append('<defs>')
    for kind in ("depends", "stacked", "amends"):
        bits.append(f'<marker id="arrow-{kind}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z"/></marker>')
    bits.append('</defs>')
    for source, target in model.depends_edges:
        bits.append(edge_path(layout_info, source, target, "depends"))
    for source, target in model.stacked_edges:
        bits.append(edge_path(layout_info, source, target, "stacked"))
    for source, target in model.amends_edges:
        bits.append(edge_path(layout_info, source, target, "amends"))
    bits.append('</svg>\n')
    for key, heading in LANES:
        top = layout_info.lane_y[key]
        height = layout_info.lane_heights[key]
        bits.append(f'<section class="lane" style="top: {top}px; height: {height}px"><h2>{_escape(heading)} <span class="lane-count">({counts[key]})</span></h2>')
        if key == "ready-amendment":
            bits.append('<div class="subheading">Attested at their head; waiting for the target owner to merge</div>')
        if not counts[key]:
            bits.append('<div class="none">None</div>')
        bits.append('</section>\n')
    for number in sorted(nodes):
        node = nodes[number]
        bits.append(card_html(node, layout_info.positions[number], model.branch_owners, state.repository))
    bits.append('\n</div></div>\n')
    if model.merged_closed:
        bits.append('<footer><strong>Merged or closed listed PRs</strong><ul>')
        for pr in model.merged_closed:
            label = f'#{pr.number} {pr.title or ""} ({pr.state.lower()})'
            bits.append(f'<li>{_https_link(pr.url, label)}</li>')
        bits.append('</ul></footer>\n')
    bits.append(f"""<script>
(() => {{
  const stamp = {json.dumps(stamp)};
  if (!location.protocol.startsWith("http")) return;
  setInterval(async () => {{
    try {{
      const response = await fetch(location.href, {{cache: "no-store"}});
      const text = await response.text();
      if (!text.includes(stamp)) location.reload();
    }} catch (error) {{}}
  }}, 15000);
}})();
</script>
</body>
</html>
""")
    return "".join(bits)


def write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    wrapped = False
    try:
        umask = os.umask(0)
        os.umask(umask)
        os.fchmod(fd, 0o666 & ~umask)
        handle = os.fdopen(fd, "w", encoding="utf-8")
        wrapped = True
        with handle:
            handle.write(content)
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


def resolve_login(me: str | None, viewer: str | None = None) -> str:
    if me:
        return me
    if viewer:
        return viewer
    reason = "empty response"
    try:
        login = run_read_only(["gh", "api", "user", "--jq", ".login"]).strip()
        if login:
            return login
    except Exception as error:
        if isinstance(error, subprocess.CalledProcessError):
            details = []
            for value in (error.stderr, error.stdout):
                text = str(value or "").strip()
                if text:
                    details.append(text)
            reason = "\n".join(details) or str(error) or type(error).__name__
        else:
            reason = str(error) or type(error).__name__
    raise DashboardError(f"could not determine your GitHub login from gh ({reason}); pass --me LOGIN")


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--me", help="your GitHub login")
    parser.add_argument("--state", type=Path, default=Path("~/pr-dashboard/state.json"))
    parser.add_argument("--output", type=Path, default=Path("~/pr-dashboard/index.html"))
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--checkout", type=Path, default=Path("."))
    parser.add_argument("--cache-dir", type=Path, default=Path("~/pr-dashboard/cache"))
    parser.add_argument("--no-code-analysis", action="store_true")
    parser.add_argument("--ignore-login", action="append", default=[])
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        state_path = args.state.expanduser()
        output_path = args.output.expanduser()
        try:
            state_text = state_path.read_text()
        except FileNotFoundError:
            print(
                f"error: state file {state_path} not found; create it as described in references/pr-dashboard.md",
                file=sys.stderr,
            )
            return 1
        try:
            state_data = json.loads(state_text)
        except json.JSONDecodeError as error:
            print(f"error: cannot parse {state_path}: {error}", file=sys.stderr)
            return 1
        state = validate_state(state_data)
        viewer = None
        if args.snapshot:
            snapshot_path = args.snapshot.expanduser()
            try:
                snapshot_data = json.loads(snapshot_path.read_text())
            except json.JSONDecodeError as error:
                print(f"error: cannot parse {snapshot_path}: {error}", file=sys.stderr)
                return 1
            prs = load_snapshot_data(snapshot_data, state)
            viewer = snapshot_viewer(snapshot_data)
        else:
            prs = load_live(state)
        me = resolve_login(args.me, viewer)
        model = build_model(
            state, prs, me=me, ignore_logins=args.ignore_login,
            analysis_source=None if args.no_code_analysis else load_code_analyses,
            checkout_dir=args.checkout.expanduser(), cache_dir=args.cache_dir,
        )
        content = render_html(model)
        write_atomic(output_path, content)
        print(output_path)
        return 0
    except subprocess.CalledProcessError as error:
        def output_text(value: object) -> str:
            if isinstance(value, bytes):
                return value.decode(errors="replace").strip()
            return str(value).strip() if value else ""

        message = output_text(error.stderr) or output_text(error.stdout)
        print(f"error: gh failed: {message}", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired:
        print("error: gh timed out", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
