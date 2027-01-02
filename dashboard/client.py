"""Provider-independent dashboard data and client interfaces."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable


Repositories = list[tuple[str, str]]
Progress = Callable[[str, int, int], None]


@dataclass(slots=True)
class CIStatus:
    """Represents the CI status of a pull request."""
    state: str  # 'success', 'pending', 'failure', 'error', or 'unknown'
    passed_count: int = 0
    total_count: int = 0
    pending_approval: bool = False
    checks_hidden: bool = False
    failed_workflow_run_ids: tuple[int, ...] = ()


@dataclass(slots=True)
class ReviewStatus:
    """Represents the review status of a pull request."""
    state: str  # 'approved', 'changes_requested', 'not_reviewed'
    approval_count: int = 0
    comment_count: int = 0
    review_decision: str | None = None  # 'APPROVED', 'CHANGES_REQUESTED', 'REVIEW_REQUIRED', or None
    approvers: list[str] = field(default_factory=list)
    review_states: dict[str, str] = field(default_factory=dict)  # username -> latest review state
    last_reviewed_at: dict[str, datetime] = field(default_factory=dict)  # username -> latest review of any state


@dataclass(slots=True)
class LinkedIssue:
    """Represents a linked issue."""
    number: int
    url: str

    @property
    def repo_full_name(self) -> str:
        return '/'.join(self.url.split('/')[3:5])

    @property
    def key(self) -> tuple[str, str, int]:
        repo_owner, repo_name = self.url.split('/')[3:5]
        return repo_owner.casefold(), repo_name.casefold(), self.number


@dataclass(slots=True)
class PullRequestDependency:
    """Represents a pull request referenced as a dependency."""
    number: int
    url: str
    repo_owner: str
    repo_name: str
    status: str = 'unknown'

    @property
    def repo_full_name(self) -> str:
        return f"{self.repo_owner}/{self.repo_name}"

    @property
    def key(self) -> tuple[str, str, int]:
        return self.repo_owner.casefold(), self.repo_name.casefold(), self.number


@dataclass(slots=True)
class StackLayer:
    """One pull request of a stack, position 1 is closest to the base branch."""
    position: int
    number: int
    url: str
    title: str = ''
    status: str = 'open'  # 'open', 'draft', 'merged', or 'closed'


@dataclass(slots=True)
class PullRequestStack:
    """The stack a pull request belongs to and its position in it."""
    number: int
    size: int
    position: int
    base_ref: str
    layers: list[StackLayer] = field(default_factory=list)


@dataclass(slots=True)
class IssueInfo:
    """Represents an issue assigned to the current user."""
    number: int
    title: str
    url: str
    repo_owner: str
    repo_name: str
    author: str
    author_avatar: str
    state: str
    created_at: datetime
    updated_at: datetime
    labels: list[dict] = field(default_factory=list)
    assignees: list[str] = field(default_factory=list)
    comment_count: int = 0
    milestone: str = ''
    closed_at: datetime | None = None

    @property
    def repo_full_name(self) -> str:
        return f"{self.repo_owner}/{self.repo_name}"


@dataclass(slots=True)
class PullRequestInfo:
    """Represents a pull request with relevant information."""
    number: int
    title: str
    url: str
    repo_owner: str
    repo_name: str
    author: str
    author_avatar: str
    created_at: datetime
    updated_at: datetime
    labels: list[dict]
    ci_status: CIStatus
    review_status: ReviewStatus
    draft: bool
    additions: int
    deletions: int
    branch_name: str = ""
    head_repo_owner: str = ""
    head_repo_name: str = ""
    mergeable: str | None = None
    can_update_branch: bool = False
    merged_at: datetime | None = None
    auto_merge_enabled: bool = False
    auto_merge_enabled_by: str | None = None
    is_queued: bool = False
    linked_issues: list[LinkedIssue] = None
    mentioned_issues: list[LinkedIssue] = None
    dependencies: list[PullRequestDependency] = None
    stack: PullRequestStack | None = None
    last_commit_at: datetime | None = None
    # plugin_id -> JSON data from the pr_list.process hook of that plugin
    plugin_annotations: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if self.linked_issues is None:
            self.linked_issues = []
        if self.mentioned_issues is None:
            self.mentioned_issues = []
        if self.dependencies is None:
            self.dependencies = []

    @property
    def repo_full_name(self) -> str:
        return f"{self.repo_owner}/{self.repo_name}"


class Client(ABC):
    """Dashboard access for one user. Errors and warnings indicate partial results."""

    @property
    @abstractmethod
    def errors(self) -> list[str]:
        ...

    @property
    @abstractmethod
    def warnings(self) -> list[str]:
        ...

    @abstractmethod
    def get_username(self) -> str | None:
        ...

    @abstractmethod
    def validate_repo(self, owner: str, name: str) -> tuple[bool, str]:
        ...

    @abstractmethod
    def get_all_user_prs(self, repos: Repositories, author: str | None = None) -> list[PullRequestInfo]:
        """Open PRs by the given author, defaulting to the current user."""

    @abstractmethod
    def get_all_merged_prs(self, repos: Repositories, author: str | None = None) -> list[PullRequestInfo]:
        """Recently merged PRs by the given author, defaulting to the current user."""

    @abstractmethod
    def get_all_assigned_prs(self, repos: Repositories, author: str | None = None) -> list[PullRequestInfo]:
        """Open PRs assigned to the current user, optionally filtered by author."""

    @abstractmethod
    def get_all_review_requests(
        self, repos: Repositories, approved_by_me: bool = False, reviewed_by_me: bool = False,
        include_all: bool = False, author: str | None = None,
    ) -> list[PullRequestInfo]:
        """Pending by default. reviewed_by_me excludes approvals. include_all overrides both filters."""

    @abstractmethod
    def get_all_open_prs(
        self, repos: Repositories, exclude_author: str | None = None, updated_since: str | None = None,
        search: dict | None = None, progress: Progress | None = None,
    ) -> list[PullRequestInfo]:
        """Open PRs across authors. Search may narrow the fetch before local filtering."""

    @abstractmethod
    def pull_requests_with_other_activity(self, entries: list[dict], username: str) -> set[tuple[str, int]]:
        """Return (repository, number) keys with activity by others since each read timestamp."""

    @abstractmethod
    def get_assigned_issues(self, repos: Repositories, state: str = 'open') -> list[IssueInfo]:
        ...

    @abstractmethod
    def get_pr_suggestions(self, enabled_repos: list[str]) -> list[dict]:
        ...


class StatsClient(ABC):
    """Activity reports for plugin callbacks."""

    @abstractmethod
    def get_prs_for_stats(self, repos: Repositories, days: int = 30) -> list[dict]:
        ...

    @abstractmethod
    def get_reviews_for_stats(self, repos: Repositories, username: str, days: int = 30) -> dict:
        ...
