"""GitHub API client for fetching PR information."""
import json
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import cached_property
from typing import Any, Callable, Optional
from urllib.parse import quote

from allauth.socialaccount.models import SocialAccount
from django.core.cache import cache

from prdash import pr_search
from .github_transport import (
    GRAPHQL_RETRY_ATTEMPTS, TRANSIENT_STATUS_CODES, GitHubError, GitHubTransport, RateLimited, TransientError,
)
from .pr_suggestions import find_pr_suggestions


logger = logging.getLogger(__name__)

GITHUB_PROVIDER = 'github'
MERGED_PR_LIMIT = 200
USERNAME_CACHE_TTL_SECONDS = 86400
GRAPHQL_PR_BATCH_SIZE = 25
GRAPHQL_INT_MAX = 2**31 - 1
GRAPHQL_REVIEW_PAGE_SIZE = 100
SEARCH_PAGE_SIZE = 100
MAX_SEARCH_RESULTS = 1000
SEARCH_QUERY_MAX_LENGTH = 2000

DEPENDENCY_PHRASE_RE = re.compile(
    r'\b(?:depends?\s+(?:on|upon)|dependent\s+on|blocked\s+by|requires?|needs?|dependenc(?:y|ies))\b\s*:?',
    re.IGNORECASE,
)
PULL_REQUEST_REFERENCE_RE = re.compile(
    r'''(?ix)
    https?://github\.com/(?P<url_owner>[a-z0-9-]+)/(?P<url_repo>[a-z0-9_.-]+)/(?:pull|pulls)/(?P<url_number>\d+)
    |
    (?:(?P<owner>[a-z0-9-]+)/(?P<repo>[a-z0-9_.-]+))?\#(?P<number>\d+)(?![a-z0-9])
    '''
)
MARKDOWN_PULL_REQUEST_LINK_RE = re.compile(
    r'\[[^\]]*\]\((https?://github\.com/[a-z0-9-]+/[a-z0-9_.-]+/(?:pull|pulls)/\d+)\)',
    re.IGNORECASE,
)
ISSUE_REFERENCE_RE = re.compile(
    r'''(?ix)
    https?://github\.com/(?P<url_owner>[a-z0-9-]+)/(?P<url_repo>[a-z0-9_.-]+)/issues/(?P<url_number>\d+)
    |
    (?<![\w/#&.-])(?:(?P<owner>[a-z0-9-]+)/(?P<repo>[a-z0-9_.-]+))?\#(?P<number>\d+)(?![a-z0-9])
    '''
)
MARKDOWN_CODE_OR_COMMENT_RE = re.compile(r'```.*?```|~~~.*?~~~|`[^`\n]*`|<!--.*?-->', re.DOTALL)
MARKDOWN_LINK_RE = re.compile(r'\[[^\]]*\]\((https?://[^\s)]+)[^)]*\)', re.IGNORECASE)
MENTIONED_ISSUE_LIMIT = 10

PR_CI_FIELDS = '''
    commits(last: 1) {
        nodes {
            commit {
                committedDate
                statusCheckRollup {
                    state
                    contexts(first: 100) {
                        totalCount
                        nodes {
                            ... on CheckRun {
                                conclusion
                                checkSuite {
                                    workflowRun {
                                        databaseId
                                        runNumber
                                        workflow {
                                            name
                                        }
                                    }
                                }
                            }
                            ... on StatusContext {
                                state
                            }
                        }
                    }
                }
                checkSuites(first: 100) {
                    nodes {
                        status
                        conclusion
                    }
                }
            }
        }
    }
'''

PR_GRAPHQL_FIELDS = '''
    number
    title
    body
    url
    author {
        login
        avatarUrl
    }
    createdAt
    updatedAt
    mergedAt
    isDraft
    additions
    deletions
    mergeable
    viewerCanUpdateBranch
    autoMergeRequest {
        enabledAt
        enabledBy {
            login
        }
    }
    mergeQueueEntry {
        id
    }
    headRefName
    stack {
        number
        size
        baseRefName
        entries(first: 25) {
            nodes {
                position
                pullRequest {
                    number
                    title
                    url
                    state
                    isDraft
                }
            }
        }
    }
    stackEntry {
        position
    }
    headRepository {
        owner {
            login
        }
        name
    }
    closingIssuesReferences(first: 10) {
        nodes {
            number
            url
        }
    }
    labels(first: 20) {
        nodes {
            name
            color
        }
    }
''' + PR_CI_FIELDS + '''
    reviewDecision
    reviews(first: 100) {
        pageInfo {
            hasNextPage
            endCursor
        }
        nodes {
            author {
                login
            }
            state
            submittedAt
        }
    }
    comments {
        totalCount
    }
    reviewThreads(first: 100) {
        pageInfo {
            hasNextPage
            endCursor
        }
        nodes {
            comments {
                totalCount
            }
        }
    }
'''


def _is_hidden_check(error: dict) -> bool:
    """Fine-grained PATs cannot read check runs or suites, so GitHub nulls those nodes."""
    path = error.get('path') or []
    error_type = error.get('type') or (error.get('extensions') or {}).get('code')
    return (
        error_type == 'FORBIDDEN'
        and len(path) >= 4
        and path[-4:-1] in (['statusCheckRollup', 'contexts', 'nodes'], ['commit', 'checkSuites', 'nodes'])
        and isinstance(path[-1], int)
    )


def _is_unresolved_reference(error: dict) -> bool:
    """Body references may point to missing numbers or inaccessible repos, which resolve to nothing.

    A mention alone (alias m<index>) also resolves to nothing when access is denied, e.g. by SAML.
    """
    path = error.get('path') or []
    error_type = error.get('type') or (error.get('extensions') or {}).get('code')
    if path[1:] not in ([], ['issueOrPullRequest']):
        return False
    return error_type == 'NOT_FOUND' or (error_type == 'FORBIDDEN' and bool(path) and str(path[0]).startswith('m'))


def _reference_target(reference: re.Match, owner: str, name: str) -> tuple[str, str, int] | None:
    """Owner, name, and number of a body reference, None when GraphQL Int cannot hold the number."""
    digits = reference.group('url_number') or reference.group('number')
    if len(digits) > len(str(GRAPHQL_INT_MAX)) or int(digits) > GRAPHQL_INT_MAX:
        return None
    return (
        reference.group('url_owner') or reference.group('owner') or owner,
        reference.group('url_repo') or reference.group('repo') or name,
        int(digits),
    )


PR_ACTIVITY_FIELDS = '''
    pageInfo { hasNextPage endCursor }
    nodes {
        __typename
        ... on Comment {
            author { login }
            editor { login }
            createdAt
            updatedAt
        }
        ... on PullRequestReviewThread {
            comments(last: 100) {
                pageInfo { hasPreviousPage }
                nodes {
                    author { login }
                    editor { login }
                    createdAt
                    updatedAt
                }
            }
        }
        ... on PullRequestCommitCommentThread {
            comments(last: 100) {
                pageInfo { hasPreviousPage }
                nodes {
                    author { login }
                    editor { login }
                    createdAt
                    updatedAt
                }
            }
        }
        ... on PullRequestCommit { commit { author { user { login } } } }
        ... on AssignedEvent { actor { login } }
        ... on BaseRefChangedEvent { actor { login } }
        ... on BaseRefForcePushedEvent { actor { login } }
        ... on BaseRefDeletedEvent { actor { login } }
        ... on ClosedEvent { actor { login } }
        ... on ConvertToDraftEvent { actor { login } }
        ... on ConvertedFromDraftEvent { actor { login } }
        ... on HeadRefForcePushedEvent { actor { login } }
        ... on HeadRefDeletedEvent { actor { login } }
        ... on HeadRefRestoredEvent { actor { login } }
        ... on LabeledEvent { actor { login } }
        ... on LockedEvent { actor { login } }
        ... on MergedEvent { actor { login } }
        ... on MilestonedEvent { actor { login } }
        ... on RenamedTitleEvent { actor { login } }
        ... on ReopenedEvent { actor { login } }
        ... on ReadyForReviewEvent { actor { login } }
        ... on ReviewDismissedEvent { actor { login } }
        ... on ReviewRequestRemovedEvent { actor { login } }
        ... on ReviewRequestedEvent { actor { login } }
        ... on UnassignedEvent { actor { login } }
        ... on UnlabeledEvent { actor { login } }
        ... on UnlockedEvent { actor { login } }
    }
'''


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
    review_decision: Optional[str] = None  # 'APPROVED', 'CHANGES_REQUESTED', 'REVIEW_REQUIRED', or None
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
    """One pull request of a GitHub stack, position 1 is closest to the base branch."""
    position: int
    number: int
    url: str
    title: str = ''
    status: str = 'open'  # 'open', 'draft', 'merged', or 'closed'


@dataclass(slots=True)
class PullRequestStack:
    """The GitHub stack a pull request belongs to and its position in it."""
    number: int
    size: int
    position: int
    base_ref: str
    layers: list[StackLayer] = field(default_factory=list)


@dataclass(slots=True)
class IssueInfo:
    """Represents a GitHub issue assigned to the current user."""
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
    closed_at: Optional[datetime] = None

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
    mergeable: Optional[str] = None
    can_update_branch: bool = False
    merged_at: Optional[datetime] = None
    auto_merge_enabled: bool = False
    auto_merge_enabled_by: Optional[str] = None
    is_queued: bool = False
    linked_issues: list[LinkedIssue] = None
    mentioned_issues: list[LinkedIssue] = None
    dependencies: list[PullRequestDependency] = None
    stack: Optional[PullRequestStack] = None
    last_commit_at: Optional[datetime] = None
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


def without_stack_layers(
    dependencies: list[PullRequestDependency], stack: PullRequestStack, owner: str, name: str,
) -> list[PullRequestDependency]:
    """Drop dependencies the stack map already shows, stacks never span repositories."""
    layer_keys = {(owner.casefold(), name.casefold(), layer.number) for layer in stack.layers}
    return [dependency for dependency in dependencies if dependency.key not in layer_keys]


class GitHubClient:
    """Client for interacting with the GitHub API."""

    @staticmethod
    def _compute_latest_review_states(
        reviews: list[dict],
        author_key: str = 'author',
        login_key: str = 'login',
        state_key: str = 'state',
        time_key: str = 'submittedAt',
    ) -> dict[str, tuple[str, str]]:
        """Compute the latest review state per user from a list of reviews.

        Returns dict mapping username -> (state, submitted_at).
        Only considers APPROVED, CHANGES_REQUESTED, COMMENTED states.
        COMMENTED reviews don't override APPROVED/CHANGES_REQUESTED.
        """
        latest: dict[str, tuple[str, str]] = {}
        for review in reviews:
            author = review.get(author_key)
            if not author:
                continue
            user = author.get(login_key) if isinstance(author, dict) else author
            if not user:
                continue
            state = review.get(state_key, '')
            submitted_at = review.get(time_key)

            if state in ('APPROVED', 'CHANGES_REQUESTED', 'COMMENTED'):
                if user not in latest:
                    latest[user] = (state, submitted_at)
                elif submitted_at and submitted_at > latest[user][1]:
                    old_state = latest[user][0]
                    if state in ('APPROVED', 'CHANGES_REQUESTED') or old_state == 'COMMENTED':
                        latest[user] = (state, submitted_at)
        return latest

    @staticmethod
    def _compute_last_reviewed_at(reviews: list[dict]) -> dict[str, datetime]:
        """Map each reviewer to their latest submitted review, regardless of its state."""
        latest: dict[str, str] = {}
        for review in reviews:
            user = (review.get('author') or {}).get('login')
            submitted_at = review.get('submittedAt')
            if user and submitted_at and submitted_at > latest.get(user, ''):
                latest[user] = submitted_at
        return {
            user: datetime.fromisoformat(submitted_at.replace('Z', '+00:00'))
            for user, submitted_at in latest.items()
        }

    def __init__(self, user):
        self.user = user
        self._grouped_errors = {}  # {(error_type, detail): [repo1, repo2, ...]}
        self._grouped_warnings = {}  # {(warning_type, detail): [repo1, repo2, ...]}
        self._rate_limited_repos = set()
        # Guards the collections above: multiple searches can run concurrently
        # (e.g. get_all_review_requests' include_all branch) and each may report
        # errors/warnings from its own thread.
        self._message_lock = threading.Lock()

    @cached_property
    def _api(self) -> GitHubTransport | None:
        token = self._get_token()
        return GitHubTransport(token) if token else None

    def _fetch_concurrently(self, jobs, fetch):
        """Yield jobs with their results as they finish, using the caller for a single job."""
        # Resolve credentials before the workers start so they never need database connections.
        if not jobs or not self._api:
            return
        if len(jobs) == 1:
            yield jobs[0], fetch(jobs[0])
            return
        with ThreadPoolExecutor(max_workers=min(10, len(jobs))) as executor:
            futures = {executor.submit(fetch, job): job for job in jobs}
            for future in as_completed(futures):
                yield futures[future], future.result()

    def _get_token(self) -> Optional[str]:
        """Get the GitHub token for the user.

        Prefers Personal Access Token (PAT) if available, falls back to OAuth token.
        PAT is useful for accessing enterprise repos that require SSO authorization.
        """
        from allauth.socialaccount.models import SocialToken
        from .models import PersonalAccessToken

        if self.user is None:
            return None
        pat = PersonalAccessToken.objects.filter(user=self.user).values_list('token', flat=True).first()
        if pat:
            return pat

        social_token = SocialToken.objects.filter(
            account__user=self.user,
            account__provider=GITHUB_PROVIDER
        ).first()
        if social_token:
            return social_token.token
        return None

    def _add_grouped_message(
        self, collection: dict, msg_type: str, repo_name: str, detail: str
    ) -> None:
        """Add a message to a grouped collection. Thread-safe: callers may run in parallel."""
        with self._message_lock:
            key = (msg_type, detail)
            if key not in collection:
                collection[key] = []
            if repo_name and repo_name not in collection[key]:
                collection[key].append(repo_name)

    def _add_error(self, error_type: str, repo_name: str = '', detail: str = '') -> None:
        """Add a structured error, grouped by type and detail."""
        self._add_grouped_message(self._grouped_errors, error_type, repo_name, detail)

    def _add_warning(self, warning_type: str, repo_name: str = '', detail: str = '') -> None:
        """Add a structured warning, grouped by type and detail."""
        self._add_grouped_message(self._grouped_warnings, warning_type, repo_name, detail)

    @staticmethod
    def _format_grouped_messages(grouped: dict) -> list[str]:
        """Format grouped messages into a list of strings."""
        result = []
        for (msg_type, detail), repos in grouped.items():
            msg = f"{msg_type}: {', '.join(repos)}" if repos else msg_type
            if detail:
                msg += f": {detail}"
            result.append(msg)
        return result

    @property
    def errors(self) -> list[str]:
        """Return formatted error messages grouped by type."""
        with self._message_lock:
            return self._format_grouped_messages(self._grouped_errors)

    @property
    def warnings(self) -> list[str]:
        with self._message_lock:
            warnings = self._format_grouped_messages(self._grouped_warnings)
            repos = sorted(self._rate_limited_repos)
        if len(repos) > 3:
            warnings.append(f"Rate limit hit. {len(repos)} repos not loaded.")
        elif repos:
            warnings.append(f"Rate limit hit. Not loaded: {', '.join(repos)}")
        return warnings

    @staticmethod
    def _repo_label(owner: Optional[str], name: Optional[str]) -> str:
        """Return a display name for a repo-scoped GitHub request."""
        return f"{owner}/{name}" if owner and name else "GitHub"

    @staticmethod
    def _iter_chunks(items: list, size: int):
        """Yield fixed-size chunks from a list."""
        for start in range(0, len(items), size):
            yield items[start:start + size]

    def _report_failure(self, error: GitHubError, owner=None, name=None, operation='GitHub request'):
        if isinstance(error, RateLimited):
            with self._message_lock:
                self._rate_limited_repos.add(self._repo_label(owner, name))
        elif error.status is None:
            self._add_warning(f'{error}. Try refreshing', self._repo_label(owner, name))
        else:
            self._handle_error(owner, name, status_code=error.status, message=str(error), operation=operation)

    def _handle_error(
        self,
        owner: str,
        name: str,
        status_code: Optional[int] = None,
        message: str = '',
        error_type: Optional[str] = None,
        operation: str = 'GitHub request',
        path: Optional[list] = None,
    ) -> None:
        """Unified error handler for all GitHub API errors.

        Args:
            owner: Repository owner
            name: Repository name
            status_code: HTTP status code (if applicable)
            message: Error message from API
            error_type: GraphQL error type (if applicable)
            operation: Description of the operation that failed
            path: GraphQL error path (if applicable)
        """
        repo_name = self._repo_label(owner, name)
        message_lower = message.lower()

        if status_code:
            logger.warning("%s failed for %s: HTTP %s, %s", operation, repo_name, status_code, message)
        else:
            logger.warning(
                "%s failed for %s: %s %s%s",
                operation,
                repo_name,
                error_type or 'Error',
                message,
                f" (path: {'.'.join(map(str, path))})" if path else '',
            )

        if error_type == 'RATE_LIMITED' or 'rate limit' in message_lower:
            with self._message_lock:
                self._rate_limited_repos.add(repo_name)
            return

        if 'saml' in message_lower:
            self._add_error("Access denied", repo_name, "SAML SSO required")
            return

        # Handle specific status codes and error types
        if status_code == 401:
            self._add_error("GitHub authentication failed", detail="Reconnect GitHub or update your PAT")
        elif status_code == 403 or error_type == 'FORBIDDEN':
            detail = message if message and not message_lower.startswith('github') else ''
            self._add_error("Access denied", repo_name, detail)
        elif status_code == 404 or error_type == 'NOT_FOUND':
            self._add_error("Repository not found or not accessible", repo_name)
        elif status_code in TRANSIENT_STATUS_CODES:
            self._add_warning(
                "GitHub temporarily unavailable. Try refreshing",
                repo_name,
                f"HTTP {status_code}",
            )
        elif 'timeout' in message_lower or 'timed out' in message_lower:
            self._add_warning("GitHub timed out. Try refreshing", repo_name)
        elif status_code:
            self._add_warning(f"GitHub returned HTTP {status_code}", repo_name)
        else:
            detail = ': '.join(part for part in (error_type, message[:200]) if part)
            self._add_error(f"{operation} failed", repo_name if "/" in repo_name else "", detail)

    def _post_graphql(
        self,
        query: str,
        owner: str | None = None,
        name: str | None = None,
        operation: str = 'GitHub GraphQL query',
        max_attempts: int = GRAPHQL_RETRY_ATTEMPTS,
        ignore_error: Callable[[dict], bool] | None = None,
        allow_split: bool = False,
    ) -> dict | None:
        if not self._api:
            return None
        try:
            payload = self._api.graphql(query, attempts=max_attempts)
        except GitHubError as error:
            if allow_split and isinstance(error, TransientError):
                raise
            self._report_failure(error, owner, name, operation)
            return None

        errors = payload.get('errors') or []
        if errors and ignore_error:
            errors = [error for error in errors if not ignore_error(error)]
            payload['errors'] = errors
        for error in errors:
            self._handle_error(
                owner, name, operation=operation, path=error.get('path'),
                error_type=error.get('type') or (error.get('extensions') or {}).get('code'),
                message=str(error.get('message') or ''),
            )
        return payload

    def _query_batch(self, batch, build_query, **options):
        """Retry each half once in the same worker, reporting only unrecovered failures."""
        try:
            payload = self._post_graphql(build_query(batch), allow_split=len(batch) > 1, **options)
        except TransientError:
            for half in self._iter_chunks(batch, (len(batch) + 1) // 2):
                payload = self._post_graphql(build_query(half), max_attempts=1, **options)
                if payload is not None:
                    yield half, payload['data']
        else:
            if payload is not None:
                yield batch, payload['data']

    def get_notification_triggers(self) -> dict:
        """Get HX-Trigger dict for errors and warnings."""
        triggers = {}
        if errors := self.errors:
            triggers['showErrors'] = errors
        if warnings := self.warnings:
            triggers['showWarnings'] = warnings
        return triggers

    def get_pr_suggestions(self, enabled_repos: list[str]) -> list[dict]:
        if not enabled_repos or not self._api:
            return []
        return find_pr_suggestions(
            self.user.id, self.get_username(), self._api, enabled_repos, self._post_graphql,
        )

    def validate_repo(self, owner: str, name: str) -> tuple[bool, str]:
        """Validate that a repository exists and is accessible."""
        if not self._api:
            return False, "Not authenticated with GitHub"

        repo = f'{owner}/{name}'
        try:
            data = self._api.get_json(f'repos/{quote(owner, safe="")}/{quote(name, safe="")}')
        except GitHubError as error:
            if error.status == 404:
                return False, f'Repository {repo} not found'
            if error.status == 403:
                if 'saml' in str(error).lower():
                    return False, f'Access denied to {repo}: SAML SSO enforcement. Re-authorize OAuth app.'
                return False, f'Access denied to {repo}: {error}'
            return False, f'Error accessing {repo}: {error}'
        if not data.get('full_name'):
            return False, f'Error accessing {repo}'
        return True, f"Found: {data['full_name']}"

    def _fetch_multi_repo_prs(
        self, pr_data: dict[tuple[str, str], list[int]],
        progress: Optional[Callable[[str, int, int], None]] = None,
    ) -> list[PullRequestInfo]:
        """Fetch PRs from multiple repos in a single GraphQL query.

        This reduces API calls from N (one per repo) to ceil(total_prs / batch_size).
        Batches are independent network calls, so they are fetched in parallel.
        `progress`, if provided, is called as progress(phase, done, total) in PRs.
        """
        all_prs = [(owner, name, number) for (owner, name), numbers in pr_data.items() for number in numbers]
        if not all_prs:
            return []

        batches = list(self._iter_chunks(all_prs, GRAPHQL_PR_BATCH_SIZE))
        if progress:
            progress('Fetching PR details', 0, len(all_prs))
        result = []
        done = 0
        for batch, details in self._fetch_concurrently(batches, self._fetch_pr_batch_multi_repo):
            result.extend(details)
            done += len(batch)
            if progress:
                progress('Fetching PR details', done, len(all_prs))

        self._resolve_body_references(result)
        return result

    @staticmethod
    def _pr_details_query(prs):
        repositories = {}
        for i, (owner, name, number) in enumerate(prs):
            repositories.setdefault((owner, name), []).append(f'pr{i}: pullRequest(number: {number}) {{ ...Details }}')
        selections = [
            f'r{i}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ {" ".join(fields)} }}'
            for i, ((owner, name), fields) in enumerate(repositories.items())
        ]
        return f"query {{ {' '.join(selections)} }} fragment Details on PullRequest {{ {PR_GRAPHQL_FIELDS} }}"

    def _fetch_pr_batch_multi_repo(self, prs: list[tuple[str, str, int]]) -> list[PullRequestInfo]:
        repos = {(owner, name) for owner, name, _ in prs}
        owner, name = next(iter(repos)) if len(repos) == 1 else (None, None)
        pages = self._query_batch(
            prs, self._pr_details_query, owner=owner, name=name,
            operation='PR details GraphQL query', ignore_error=_is_hidden_check,
        )
        pr_nodes = []
        for batch, data in pages:
            nodes = {alias: node for repo in data.values() if isinstance(repo, dict) for alias, node in repo.items()}
            for i, (owner, name, _) in enumerate(batch):
                node = nodes.get(f'pr{i}')
                if isinstance(node, dict):
                    pr_nodes.append((node, owner, name))
                else:
                    self._add_warning('GitHub returned incomplete PR details', f'{owner}/{name}')

        self._paginate_pr_review_connections_batch(pr_nodes)
        result = []
        for node, owner, name in pr_nodes:
            pr = self._parse_pr_from_graphql(node, owner, name)
            if pr:
                result.append(pr)
            elif node.get('author'):
                self._add_warning('GitHub returned incomplete PR details', f'{owner}/{name}')
        return result

    @staticmethod
    def _parse_pull_request_dependencies(
        body: Optional[str], owner: str, name: str,
    ) -> list[PullRequestDependency]:
        """Find PR references that follow dependency wording in the same sentence."""
        if not body:
            return []

        body = MARKDOWN_PULL_REQUEST_LINK_RE.sub(r'\1', body)
        dependencies = []
        seen = set()

        def add_reference(reference):
            target = _reference_target(reference, owner, name)
            if not target:
                return
            ref_owner, ref_name, number = target
            if ref_owner.casefold() == owner.casefold() and ref_name.casefold() == name.casefold():
                ref_owner, ref_name = owner, name
            key = (ref_owner.casefold(), ref_name.casefold(), number)
            if key in seen:
                return

            seen.add(key)
            dependencies.append(PullRequestDependency(
                number=number,
                url=f'https://github.com/{ref_owner}/{ref_name}/pull/{number}',
                repo_owner=ref_owner,
                repo_name=ref_name,
            ))

        for line in body.splitlines():
            for sentence in re.split(r'(?<=[.!?;])\s+', line):
                dependency_phrases = list(DEPENDENCY_PHRASE_RE.finditer(sentence))
                for phrase in dependency_phrases:
                    reference = PULL_REQUEST_REFERENCE_RE.search(sentence, phrase.end())
                    if not reference or ';' in sentence[phrase.end():reference.start()]:
                        continue
                    add_reference(reference)
                    cursor = reference.end()
                    while True:
                        separator = re.match(
                            r'\s*(?:,|\b(?:and|or)\b)\s*'
                            r'(?:(?:another|the)\s+)?(?:(?:pull\s+request|pr)\s+)?',
                            sentence[cursor:],
                            re.IGNORECASE,
                        )
                        if not separator:
                            break
                        next_start = cursor + separator.end()
                        next_reference = PULL_REQUEST_REFERENCE_RE.match(sentence, next_start)
                        if not next_reference:
                            break
                        add_reference(next_reference)
                        cursor = next_reference.end()

        return dependencies

    @staticmethod
    def _parse_mentioned_issues(
        body: Optional[str], owner: str, name: str, closing_issues: list[LinkedIssue],
    ) -> list[LinkedIssue]:
        """Find references GitHub autolinks outside code, PRs among them are dropped once resolved."""
        if not body:
            return []

        seen = {issue.url.casefold() for issue in closing_issues}
        mentioned = []
        body = MARKDOWN_LINK_RE.sub(r'\1', MARKDOWN_CODE_OR_COMMENT_RE.sub(' ', body))
        for reference in ISSUE_REFERENCE_RE.finditer(body):
            target = _reference_target(reference, owner, name)
            if not target:
                continue
            ref_owner, ref_name, number = target
            url = f'https://github.com/{ref_owner}/{ref_name}/issues/{number}'
            if url.casefold() in seen:
                continue
            seen.add(url.casefold())
            mentioned.append(LinkedIssue(number=number, url=url))
            if len(mentioned) == MENTIONED_ISSUE_LIMIT:
                break
        return mentioned

    @staticmethod
    def _parse_pull_request_stack(pr_data: dict) -> Optional[PullRequestStack]:
        """Build the stack map of a PR from its GraphQL stack and stackEntry fields."""
        stack_data = pr_data.get('stack')
        entry_data = pr_data.get('stackEntry')
        if not stack_data or not entry_data:
            return None
        if not isinstance(stack_data.get('number'), int) or not isinstance(entry_data.get('position'), int):
            return None

        layers = []
        for entry in (stack_data.get('entries') or {}).get('nodes') or []:
            layer_pr = (entry or {}).get('pullRequest')
            if not layer_pr or not isinstance(entry.get('position'), int) or not layer_pr.get('number'):
                continue
            state = (layer_pr.get('state') or '').lower()
            if state == 'open' and layer_pr.get('isDraft'):
                state = 'draft'
            layers.append(StackLayer(
                position=entry['position'],
                number=layer_pr['number'],
                url=layer_pr.get('url') or '',
                title=layer_pr.get('title') or '',
                status=state if state in {'open', 'draft', 'merged', 'closed'} else 'open',
            ))
        layers.sort(key=lambda layer: layer.position)
        return PullRequestStack(
            number=stack_data['number'],
            size=stack_data.get('size') or len(layers),
            position=entry_data['position'],
            base_ref=stack_data.get('baseRefName') or '',
            layers=layers,
        )

    def _resolve_body_references(self, prs: list[PullRequestInfo]) -> None:
        """Resolve dependencies and mentioned issues in bounded GraphQL batches, dropping the wrong kind."""
        kinds = {}
        for pr in prs:
            for dependency in pr.dependencies:
                kinds[dependency.key] = 'd'
            for issue in pr.mentioned_issues:
                kinds.setdefault(issue.key, 'm')

        if not kinds:
            return

        batches = list(self._iter_chunks(list(kinds.items()), GRAPHQL_PR_BATCH_SIZE))
        statuses = {}
        issues = {}
        for _, (batch_statuses, batch_issues) in self._fetch_concurrently(batches, self._resolve_body_reference_batch):
            statuses.update(batch_statuses)
            issues.update(batch_issues)

        for pr in prs:
            valid_dependencies = []
            for dependency in pr.dependencies:
                status = statuses.get(dependency.key)
                if status is not None:
                    dependency.status = status
                    valid_dependencies.append(dependency)
            pr.dependencies = valid_dependencies

            seen = {issue.url.casefold() for issue in pr.linked_issues}
            mentioned_issues = []
            for issue in pr.mentioned_issues:
                resolved_issue = issues.get(issue.key)
                if resolved_issue and resolved_issue.url.casefold() not in seen:
                    seen.add(resolved_issue.url.casefold())
                    mentioned_issues.append(resolved_issue)
            pr.mentioned_issues = mentioned_issues

    @staticmethod
    def _body_reference_query(batch: list[tuple[tuple[str, str, int], str]]) -> str:
        selections = [
            f'{kind}{index}: repository(owner: {json.dumps(ref_owner)}, name: {json.dumps(ref_name)}) {{ '
            f'issueOrPullRequest(number: {number}) {{ __typename '
            f'... on Issue {{ number url }} ... on PullRequest {{ state mergedAt }} }} }}'
            for index, ((ref_owner, ref_name, number), kind) in enumerate(batch)
        ]
        return f"query {{ {' '.join(selections)} }}"

    def _resolve_body_reference_batch(
        self, batch: list[tuple[tuple[str, str, int], str]],
    ) -> tuple[dict[tuple, str], dict[tuple, LinkedIssue]]:
        """Dependency status and issue by key, the canonical issue may differ after a rename or transfer."""
        statuses = {key: 'unknown' for key, kind in batch if kind == 'd'}
        issues = {}
        pages = self._query_batch(
            batch, self._body_reference_query,
            operation='PR body reference GraphQL query', ignore_error=_is_unresolved_reference,
        )
        for half, data in pages:
            for index, (key, kind) in enumerate(half):
                statuses.pop(key, None)
                item = ((data or {}).get(f'{kind}{index}') or {}).get('issueOrPullRequest')
                if not item:
                    continue
                if item.get('__typename') == 'Issue':
                    if item.get('url') and isinstance(item.get('number'), int):
                        issues[key] = LinkedIssue(number=item['number'], url=item['url'])
                elif item.get('mergedAt'):
                    statuses[key] = 'merged'
                else:
                    state = (item.get('state') or '').lower()
                    if state in {'open', 'closed'}:
                        statuses[key] = state
        return statuses, issues

    def _paginate_pr_review_connections_batch(
        self, pr_nodes: list[tuple[dict, str, str]]
    ) -> None:
        """Append remaining review pages for PRs using bounded batched queries."""
        pending = [
            (pr_data, owner, name)
            for pr_data, owner, name in pr_nodes
            if pr_data.get('number') and (
                self._next_cursor(pr_data.get('reviews'))
                or self._next_cursor(pr_data.get('reviewThreads'))
            )
        ]

        while pending:
            next_pending = []
            for batch in self._iter_chunks(pending, GRAPHQL_PR_BATCH_SIZE):
                next_pending.extend(self._fetch_pr_review_page_batch(batch))
            pending = next_pending

    def _pr_review_page_query(self, pr_nodes):
        pr_queries = []
        for i, (pr_data, owner, name) in enumerate(pr_nodes):
            review_cursor = self._next_cursor(pr_data.get('reviews'))
            thread_cursor = self._next_cursor(pr_data.get('reviewThreads'))

            review_field = ''
            if review_cursor:
                review_field = f'''
                    reviews(first: {GRAPHQL_REVIEW_PAGE_SIZE}, after: {json.dumps(review_cursor)}) {{
                        pageInfo {{ hasNextPage endCursor }}
                        nodes {{
                            author {{ login avatarUrl }}
                            state
                            submittedAt
                        }}
                    }}
                '''

            thread_field = ''
            if thread_cursor:
                thread_field = f'''
                    reviewThreads(first: {GRAPHQL_REVIEW_PAGE_SIZE}, after: {json.dumps(thread_cursor)}) {{
                        pageInfo {{ hasNextPage endCursor }}
                        nodes {{
                            comments {{ totalCount }}
                        }}
                    }}
                '''

            pr_queries.append(f'''
                p{i}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{
                    pullRequest(number: {pr_data['number']}) {{
                        {review_field}
                        {thread_field}
                    }}
                }}
            ''')

        return f"query {{ {' '.join(pr_queries)} }}"

    def _fetch_pr_review_page_batch(
        self, pr_nodes: list[tuple[dict, str, str]]
    ) -> list[tuple[dict, str, str]]:
        repos = {(owner, name) for _, owner, name in pr_nodes}
        owner, name = next(iter(repos)) if len(repos) == 1 else (None, None)
        pages = self._query_batch(
            pr_nodes, self._pr_review_page_query, owner=owner, name=name,
            operation='PR review pagination GraphQL query',
        )
        next_pending = []
        for batch, data in pages:
            for i, (pr, owner, name) in enumerate(batch):
                page = (data.get(f'p{i}') or {}).get('pullRequest') or {}
                pending = False
                for connection_name in ('reviews', 'reviewThreads'):
                    connection = pr.get(connection_name)
                    cursor = self._next_cursor(connection)
                    if not cursor:
                        continue
                    part = page.get(connection_name) or {}
                    next_cursor = self._next_cursor(part)
                    has_more = (part.get('pageInfo') or {}).get('hasNextPage')
                    if not isinstance(part.get('nodes'), list) or (has_more and next_cursor in (None, cursor)):
                        self._add_warning('GitHub returned an incomplete review page', f'{owner}/{name}')
                        connection['pageInfo'] = {}
                        continue
                    connection.setdefault('nodes', []).extend(part['nodes'])
                    connection['pageInfo'] = part.get('pageInfo') or {}
                    pending = pending or bool(next_cursor)
                if pending:
                    next_pending.append((pr, owner, name))
        return next_pending

    @staticmethod
    def _next_cursor(connection: Optional[dict]) -> Optional[str]:
        """Return the cursor for a connection with another page."""
        page_info = (connection or {}).get('pageInfo', {})
        if page_info.get('hasNextPage'):
            return page_info.get('endCursor')
        return None

    @staticmethod
    def _pr_activity_query(entries: list[dict]) -> tuple[str, dict]:
        repositories = {}
        aliases = {}
        for index, entry in enumerate(entries):
            pr = entry['pr']
            repository = (pr.repo_owner, pr.repo_name)
            if repository not in repositories:
                repositories[repository] = (f'repo{len(repositories)}', [])
            repo_alias, fields = repositories[repository]
            pr_alias = f'pr{index}'
            queries = []
            if not entry.get('timeline_done'):
                since = json.dumps(entry['since'].isoformat())
                after = f", after: {json.dumps(entry['cursor'])}" if entry.get('cursor') else ''
                queries.append(f'''
                    timelineItems(since: {since}, first: 100{after}) {{
                        {PR_ACTIVITY_FIELDS}
                    }}
                ''')
            if not entry.get('edits_done'):
                after = f", after: {json.dumps(entry['edits_cursor'])}" if entry.get('edits_cursor') else ''
                queries.append(f'''
                    userContentEdits(first: 100{after}) {{
                        pageInfo {{ hasNextPage endCursor }}
                        nodes {{ editedAt editor {{ login }} deletedAt deletedBy {{ login }} }}
                    }}
                ''')
            fields.append(f'''
                {pr_alias}: pullRequest(number: {pr.number}) {{
                    editor {{ login }}
                    lastEditedAt
                    {' '.join(queries)}
                }}
            ''')
            aliases[entry['key']] = (repo_alias, pr_alias)

        repo_queries = [
            f'''{repo_alias}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{
                {' '.join(fields)}
            }}'''
            for (owner, name), (repo_alias, fields) in repositories.items()
        ]
        return f"query {{ {' '.join(repo_queries)} }}", aliases

    @staticmethod
    def _activity_has_other_author(
        connection: dict,
        since: datetime,
        username: str,
        last_edited_by: Optional[str],
        last_edited_at: Optional[datetime],
    ) -> bool:
        if last_edited_at and last_edited_at > since and GitHubClient._activity_actor_is_other(
            {'login': last_edited_by}, username
        ):
            return True

        def comment_has_other_author(comment):
            created_at = GitHubClient._graphql_timestamp(comment.get('createdAt'))
            updated_at = GitHubClient._graphql_timestamp(comment.get('updatedAt'))
            author = comment.get('author')
            editor = comment.get('editor')
            if (
                created_at and created_at > since
                and GitHubClient._activity_actor_is_other(author, username)
            ):
                return True
            if (
                updated_at and updated_at > since and updated_at != created_at
                and GitHubClient._activity_actor_is_other(editor, username)
            ):
                return True
            return not created_at and not updated_at

        nodes = connection.get('nodes', [])
        if not nodes:
            return not (last_edited_at and last_edited_at > since and last_edited_by)

        for item in nodes:
            if not item:
                return True
            item_type = item.get('__typename')
            if item_type == 'PullRequestRevisionMarker':
                continue

            if item_type in {'IssueComment', 'PullRequestReview', 'PullRequestReviewComment'}:
                if comment_has_other_author(item):
                    return True
                continue

            if item_type in {'PullRequestReviewThread', 'PullRequestCommitCommentThread'}:
                comments = item.get('comments', {})
                nodes = comments.get('nodes', [])
                for comment in nodes:
                    if not comment or comment_has_other_author(comment):
                        return True

                if comments.get('pageInfo', {}).get('hasPreviousPage'):
                    return True
                continue

            if item_type == 'PullRequestCommit':
                actor = ((item.get('commit') or {}).get('author') or {}).get('user')
            else:
                actor = item.get('editor') or item.get('author') or item.get('actor')
            if GitHubClient._activity_actor_is_other(actor, username):
                return True

        return False

    @staticmethod
    def _activity_actor_is_other(actor: Optional[dict], username: str) -> bool:
        return not actor or (actor.get('login') or '').casefold() != username

    @staticmethod
    def _activity_edit_is_other(edit: dict, since: datetime, username: str) -> bool:
        edited_at = GitHubClient._graphql_timestamp(edit.get('editedAt'))
        deleted_at = GitHubClient._graphql_timestamp(edit.get('deletedAt'))
        return bool(
            (edited_at and edited_at > since and GitHubClient._activity_actor_is_other(edit.get('editor'), username))
            or (
                deleted_at and deleted_at > since
                and GitHubClient._activity_actor_is_other(edit.get('deletedBy'), username)
            )
        )

    @staticmethod
    def _advance_activity_page(entry: dict, connection: Optional[dict], done_key: str, cursor_key: str) -> bool:
        if entry.get(done_key):
            return True
        if not connection:
            return False

        page_info = connection.get('pageInfo') or {}
        has_next_page = page_info.get('hasNextPage', False)
        entry[done_key] = not has_next_page
        if not has_next_page:
            return True

        cursor = page_info.get('endCursor')
        if not cursor or cursor == entry.get(cursor_key):
            return False
        entry[cursor_key] = cursor
        return True

    @staticmethod
    def _graphql_timestamp(value: Optional[str]) -> Optional[datetime]:
        if not isinstance(value, str):
            return None
        try:
            return datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return None

    def pull_requests_with_other_activity(self, entries: list[dict], username: str) -> set[tuple[str, int]]:
        """Find PRs with any non-user activity since their read timestamp."""
        username = (username or '').casefold()
        pending = entries
        unread = set()

        while pending:
            next_page = []
            for batch in self._iter_chunks(pending, GRAPHQL_PR_BATCH_SIZE):
                query, aliases = self._pr_activity_query(batch)
                data = self._post_graphql(query, operation='PR activity GraphQL query')
                if data is None or data.get('errors'):
                    unread.update(entry['key'] for entry in batch)
                    continue

                response_data = data.get('data') or {}
                for entry in batch:
                    key = entry['key']
                    repo_alias, pr_alias = aliases[key]
                    pr_data = (response_data.get(repo_alias) or {}).get(pr_alias) or {}
                    connection = pr_data.get('timelineItems')
                    editor = pr_data.get('editor') or {}
                    if connection and self._activity_has_other_author(
                        connection,
                        entry['since'],
                        username,
                        editor.get('login'),
                        self._graphql_timestamp(pr_data.get('lastEditedAt')),
                    ):
                        unread.add(key)
                        continue

                    next_entry = dict(entry)
                    edits = pr_data.get('userContentEdits')
                    if not entry.get('edits_done'):
                        if not edits:
                            unread.add(key)
                            continue
                        if any(
                            edit and self._activity_edit_is_other(edit, entry['since'], username)
                            for edit in edits.get('nodes', [])
                        ):
                            unread.add(key)
                            continue

                    if not self._advance_activity_page(
                        next_entry, connection, 'timeline_done', 'cursor'
                    ) or not self._advance_activity_page(
                        next_entry, edits, 'edits_done', 'edits_cursor'
                    ):
                        unread.add(key)
                        continue

                    if not next_entry.get('timeline_done') or not next_entry.get('edits_done'):
                        next_page.append(next_entry)

            pending = next_page

        return unread

    def _parse_pr_from_graphql(
        self, pr_data: dict, owner: str, name: str
    ) -> Optional[PullRequestInfo]:
        """Parse a single PR from GraphQL response into PullRequestInfo."""
        try:
            if not pr_data or not pr_data.get('author'):
                return None

            labels = [
                {'name': label['name'], 'color': label['color']}
                for label in pr_data.get('labels', {}).get('nodes', [])
            ]

            ci_status = self._parse_ci_status_from_graphql(pr_data)
            review_status = self._parse_review_status_from_graphql(pr_data)

            merged_at = None
            if pr_data.get('mergedAt'):
                merged_at = datetime.fromisoformat(pr_data['mergedAt'].replace('Z', '+00:00'))

            mergeable = pr_data.get('mergeable')
            cache_key = f"pr_mergeable:{owner}/{name}:{pr_data['number']}"
            if mergeable and mergeable != 'UNKNOWN':
                cache.set(cache_key, mergeable, 3600)
            elif mergeable is None or mergeable == 'UNKNOWN':
                mergeable = cache.get(cache_key)

            head_repo = pr_data.get('headRepository')
            head_repo_owner = owner
            head_repo_name = name
            if head_repo and head_repo.get('owner'):
                head_repo_owner = head_repo['owner']['login']
                head_repo_name = head_repo['name']

            auto_merge_request = pr_data.get('autoMergeRequest')
            auto_merge_enabled = auto_merge_request is not None and auto_merge_request.get('enabledAt') is not None
            auto_merge_enabled_by = None
            if auto_merge_enabled and auto_merge_request.get('enabledBy'):
                auto_merge_enabled_by = auto_merge_request['enabledBy'].get('login')
            is_queued = pr_data.get('mergeQueueEntry') is not None

            last_commit_at = None
            commit_nodes = pr_data.get('commits', {}).get('nodes') or []
            committed_date = commit_nodes[-1].get('commit', {}).get('committedDate') if commit_nodes else None
            if committed_date:
                last_commit_at = datetime.fromisoformat(committed_date.replace('Z', '+00:00'))

            linked_issues = [
                LinkedIssue(number=issue['number'], url=issue['url'])
                for issue in pr_data.get('closingIssuesReferences', {}).get('nodes', [])
                if issue
            ]
            mentioned_issues = self._parse_mentioned_issues(pr_data.get('body'), owner, name, linked_issues)
            stack = self._parse_pull_request_stack(pr_data)
            dependencies = self._parse_pull_request_dependencies(
                pr_data.get('body'), owner, name,
            )
            if stack:
                dependencies = without_stack_layers(dependencies, stack, owner, name)
            return PullRequestInfo(
                number=pr_data['number'],
                title=pr_data['title'],
                url=pr_data['url'],
                repo_owner=owner,
                repo_name=name,
                author=pr_data['author']['login'],
                author_avatar=pr_data['author']['avatarUrl'],
                created_at=datetime.fromisoformat(pr_data['createdAt'].replace('Z', '+00:00')),
                updated_at=datetime.fromisoformat(pr_data['updatedAt'].replace('Z', '+00:00')),
                labels=labels,
                ci_status=ci_status,
                review_status=review_status,
                draft=pr_data.get('isDraft', False),
                additions=pr_data.get('additions', 0),
                deletions=pr_data.get('deletions', 0),
                branch_name=pr_data.get('headRefName', ''),
                head_repo_owner=head_repo_owner,
                head_repo_name=head_repo_name,
                mergeable=mergeable,
                can_update_branch=(
                    pr_data.get('viewerCanUpdateBranch', False) and not merged_at and mergeable != 'CONFLICTING'
                ),
                merged_at=merged_at,
                auto_merge_enabled=auto_merge_enabled,
                auto_merge_enabled_by=auto_merge_enabled_by,
                is_queued=is_queued,
                linked_issues=linked_issues,
                mentioned_issues=mentioned_issues,
                dependencies=dependencies,
                stack=stack,
                last_commit_at=last_commit_at,
            )
        except Exception:
            return None

    @staticmethod
    def _drop_superseded_check_runs(contexts: list[dict]) -> list[dict]:
        """Remove CheckRuns from workflow runs that have been superseded by a re-run.

        When a workflow is re-run, GitHub keeps the CheckRuns from the old run
        attached to the commit's statusCheckRollup, but its PR UI only shows the
        latest run per workflow. Without this filtering a green PR whose earlier
        run failed/was cancelled would incorrectly report a failing CI status.

        Keeps StatusContexts untouched and CheckRuns lacking workflow metadata.
        """
        def workflow_key(ctx: dict) -> tuple[Optional[str], Optional[int]]:
            workflow = (ctx.get('checkSuite') or {}).get('workflowRun') or {}
            return (workflow.get('workflow') or {}).get('name'), workflow.get('runNumber')

        latest_run: dict[str, int] = {}
        for ctx in contexts:
            if 'conclusion' not in ctx:
                continue
            name, run_number = workflow_key(ctx)
            if name is None or run_number is None:
                continue
            if name not in latest_run or run_number > latest_run[name]:
                latest_run[name] = run_number

        if not latest_run:
            return contexts

        kept = []
        for ctx in contexts:
            if 'conclusion' not in ctx:
                kept.append(ctx)
                continue
            name, run_number = workflow_key(ctx)
            if name is not None and run_number is not None and run_number != latest_run[name]:
                continue
            kept.append(ctx)
        return kept

    def _parse_ci_status_from_graphql(self, pr_data: dict) -> CIStatus:
        """Parse CI status from GraphQL response."""
        try:
            commits = pr_data.get('commits', {}).get('nodes', [])
            if not commits:
                return CIStatus(state='unknown')

            commit = commits[0].get('commit') or {}
            rollup = commit.get('statusCheckRollup') or {}
            contexts_data = rollup.get('contexts', {})
            raw_nodes = contexts_data.get('nodes', [])
            # Unreadable checks come back as null and count as truncated below.
            checks_hidden = None in raw_nodes
            raw_nodes = [node for node in raw_nodes if node is not None]
            # If GitHub truncated the contexts page, a failing check may be
            # off-page; we can't recompute reliably, so trust rollup.state.
            truncated = contexts_data.get('totalCount', 0) > len(raw_nodes)
            contexts = self._drop_superseded_check_runs(raw_nodes)
            total_count = len(contexts)
            check_suites = commit.get('checkSuites', {}).get('nodes', [])
            checks_hidden = checks_hidden or None in check_suites
            check_suites = [suite for suite in check_suites if suite is not None]
            pending_approval = any(
                suite.get('status') == 'WAITING' or suite.get('conclusion') == 'ACTION_REQUIRED'
                for suite in check_suites
            )
            rollup_state = {
                'ERROR': 'error',
                'EXPECTED': 'pending',
                'FAILURE': 'failure',
                'PENDING': 'pending',
                'SUCCESS': 'success',
            }.get(rollup.get('state'))

            if truncated and rollup_state:
                return CIStatus(
                    state=rollup_state,
                    passed_count=sum(
                        1 for c in contexts
                        if c.get('conclusion') == 'SUCCESS' or c.get('state') == 'SUCCESS'
                    ),
                    total_count=contexts_data.get('totalCount', total_count),
                    pending_approval=pending_approval,
                    checks_hidden=checks_hidden,
                )

            if total_count == 0:
                return CIStatus(
                    state=rollup_state or ('pending' if pending_approval else 'unknown'),
                    pending_approval=pending_approval,
                    checks_hidden=checks_hidden,
                )

            success_count = 0
            failure_count = 0
            skipped_count = 0
            pending_count = 0
            failed_workflow_run_ids = set()

            for context in contexts:
                # Check if it's a CheckRun or StatusContext
                if 'conclusion' in context:  # CheckRun
                    conclusion = context.get('conclusion')

                    if conclusion == 'SUCCESS':
                        success_count += 1
                    elif conclusion in (
                        'FAILURE', 'CANCELLED', 'TIMED_OUT',
                        'ACTION_REQUIRED', 'STARTUP_FAILURE',
                    ):
                        failure_count += 1
                        workflow_run = (context.get('checkSuite') or {}).get('workflowRun') or {}
                        run_id = workflow_run.get('databaseId')
                        if conclusion != 'ACTION_REQUIRED' and isinstance(run_id, int):
                            failed_workflow_run_ids.add(run_id)
                    elif conclusion in ('SKIPPED', 'NEUTRAL', 'STALE'):
                        skipped_count += 1
                    elif conclusion is None:
                        # No conclusion yet: the check is still queued/running.
                        pending_count += 1

                elif 'state' in context:  # StatusContext
                    state_value = context.get('state')
                    if state_value == 'SUCCESS':
                        success_count += 1
                    elif state_value in ('FAILURE', 'ERROR'):
                        failure_count += 1
                    elif state_value in ('PENDING', 'EXPECTED'):
                        pending_count += 1

            # Derive state from the deduped checks rather than trusting
            # rollup.state: the rollup aggregates every workflow run, including
            # superseded re-runs, so a green PR whose earlier run failed still
            # reports FAILURE. GitHub's own PR UI only considers the latest run
            # per workflow, which is what the dedup above reproduces.
            if failure_count > 0:
                state = 'failure'
            elif pending_count > 0 or rollup_state == 'pending':
                state = 'pending'
            elif success_count > 0:
                state = 'success'
            elif skipped_count == total_count:
                state = 'success'
            else:
                state = rollup_state or 'unknown'

            return CIStatus(
                state=state,
                passed_count=success_count,
                total_count=total_count,
                pending_approval=pending_approval,
                checks_hidden=checks_hidden,
                failed_workflow_run_ids=tuple(sorted(failed_workflow_run_ids)),
            )
        except Exception:
            return CIStatus(state='unknown')

    def _parse_review_status_from_graphql(self, pr_data: dict) -> ReviewStatus:
        """Parse review status from GraphQL response."""
        try:
            reviews = pr_data.get('reviews', {}).get('nodes', [])
            comment_count = pr_data.get('comments', {}).get('totalCount', 0)
            comment_count += sum(
                thread.get('comments', {}).get('totalCount', 0)
                for thread in pr_data.get('reviewThreads', {}).get('nodes', [])
            )
            review_decision = pr_data.get('reviewDecision')

            latest_review_by_user = self._compute_latest_review_states(reviews)
            review_states = {user: state for user, (state, _) in latest_review_by_user.items()}
            last_reviewed_at = self._compute_last_reviewed_at(reviews)

            approvers = [user for user, state in review_states.items() if state == 'APPROVED']
            approval_count = len(approvers)
            changes_requested = any(state == 'CHANGES_REQUESTED' for state in review_states.values())

            if changes_requested:
                state = 'changes_requested'
            elif approval_count > 0:
                state = 'approved'
            else:
                state = 'not_reviewed'

            return ReviewStatus(
                state=state,
                approval_count=approval_count,
                comment_count=comment_count,
                review_decision=review_decision,
                approvers=approvers,
                review_states=review_states,
                last_reviewed_at=last_reviewed_at,
            )
        except Exception:
            return ReviewStatus(state='not_reviewed', approval_count=0, comment_count=0)

    def get_username(self) -> str | None:
        return self._username

    @cached_property
    def _username(self) -> str | None:
        """Share successful lookups across requests and keep failures local to this fetch."""
        cache_key = f'github_username:{self.user.id}'
        cached = cache.get(cache_key)
        if cached:
            return cached

        login = self._get_username_from_social_account() or self._get_username_from_api()
        if login:
            cache.set(cache_key, login, USERNAME_CACHE_TTL_SECONDS)
        return login

    def _get_username_from_social_account(self) -> Optional[str]:
        """Get username from SocialAccount.extra_data (stored at OAuth login)."""
        try:
            extra_data = SocialAccount.objects.filter(
                user=self.user,
                provider=GITHUB_PROVIDER
            ).only('extra_data').values_list('extra_data', flat=True).first()
            if extra_data:
                return extra_data.get('login')
        except Exception as e:
            logger.debug("Failed to get username from SocialAccount: %s", e)
        return None

    def _get_username_from_api(self) -> str | None:
        if not self._api:
            return None
        try:
            return self._api.get_json('user')['login']
        except GitHubError as error:
            self._report_failure(error)
        except KeyError:
            self._add_warning('GitHub returned an invalid user response')
        return None

    def _search_items(self, query, owner=None, name=None, *, fallback=None):
        """Keep earlier pages when a later search fails. Deduplicate before applying caller limits."""
        if not self._api:
            return

        seen = set()
        for page in range(1, MAX_SEARCH_RESULTS // SEARCH_PAGE_SIZE + 1):
            try:
                data = self._api.get_json(
                    'search/issues', timeout=30, attempts=2,
                    params={'q': query, 'sort': 'updated', 'order': 'desc', 'per_page': SEARCH_PAGE_SIZE, 'page': page},
                )
            except GitHubError as error:
                if page == 1 and error.status == 422 and fallback:
                    yield from self._search_items(fallback)
                else:
                    self._report_failure(error, owner, name, 'GitHub search')
                return

            items = data.get('items')
            label = self._repo_label(owner, name)
            if not isinstance(items, list):
                self._add_warning('GitHub returned an invalid search response', label)
                return
            if data.get('incomplete_results'):
                self._add_warning('GitHub returned incomplete search results', label)

            for item in items:
                if not isinstance(item, dict) or type(item.get('number')) is not int:
                    self._add_warning('GitHub returned an invalid search result', label)
                    continue
                repo = item.get('repository_url', '') if not owner else ''
                if not isinstance(repo, str) or (not owner and not repo):
                    self._add_warning('GitHub returned an invalid search result', label)
                    continue
                key = (repo.rstrip('/').casefold(), item['number'])
                if key not in seen:
                    seen.add(key)
                    yield item
            total = data.get('total_count')
            if len(items) < SEARCH_PAGE_SIZE or (isinstance(total, int) and page * SEARCH_PAGE_SIZE >= total):
                return

    def _search_prs(self, query: str, owner: str, name: str, limit: int | None = None) -> list[int]:
        numbers = []
        for item in self._search_items(query, owner, name):
            numbers.append(item['number'])
            if limit and len(numbers) >= limit:
                break
        return numbers

    def _search_assigned_issues_for_repo(
        self, owner: str, name: str, username: str, state: str
    ) -> list[IssueInfo]:
        """Search and parse assigned issues for one tracked repository."""
        repo_name = f'{owner}/{name}'
        query = f'repo:{repo_name} is:issue is:{state} assignee:{username}'
        issues = []
        for item in self._search_items(query, owner, name):
            if item.get('pull_request'):
                continue
            number = item['number']
            created_at = self._graphql_timestamp(item.get('created_at'))
            updated_at = self._graphql_timestamp(item.get('updated_at'))
            if not created_at or not updated_at:
                continue

            user = item.get('user') if isinstance(item.get('user'), dict) else {}
            labels = item.get('labels') if isinstance(item.get('labels'), list) else []
            assignees = item.get('assignees') if isinstance(item.get('assignees'), list) else []
            milestone = item.get('milestone') if isinstance(item.get('milestone'), dict) else {}
            issues.append(IssueInfo(
                number=number,
                title=str(item.get('title') or ''),
                url=str(item.get('html_url') or f'https://github.com/{repo_name}/issues/{number}'),
                repo_owner=owner,
                repo_name=name,
                author=str(user.get('login') or 'Unknown'),
                author_avatar=str(user.get('avatar_url') or ''),
                state=str(item.get('state') or state),
                created_at=created_at,
                updated_at=updated_at,
                labels=[
                    {
                        'name': str(label.get('name') or ''),
                        'color': label.get('color')
                        if isinstance(label.get('color'), str)
                        and len(label['color']) == 6
                        and all(char in '0123456789abcdefABCDEF' for char in label['color'])
                        else 'd0d7de',
                    }
                    for label in labels if isinstance(label, dict)
                ],
                assignees=[
                    str(assignee.get('login'))
                    for assignee in assignees
                    if isinstance(assignee, dict) and assignee.get('login')
                ],
                comment_count=item.get('comments') if isinstance(item.get('comments'), int) else 0,
                milestone=str(milestone.get('title') or ''),
                closed_at=self._graphql_timestamp(item.get('closed_at')),
            ))

        return issues

    def get_assigned_issues(
        self, repos: list[tuple[str, str]], state: str = 'open'
    ) -> list[IssueInfo]:
        """Get assigned issues in the requested state across tracked repositories."""
        if state not in {'open', 'closed'}:
            raise ValueError('Issue state must be open or closed')
        if not repos or not self._api:
            return []

        username = self.get_username()
        if not username:
            return []

        def fetch(repo):
            return self._search_assigned_issues_for_repo(*repo, username, state)

        issues = []
        for _, matches in self._fetch_concurrently(repos, fetch):
            issues.extend(matches)

        issues.sort(key=lambda issue: (issue.updated_at, issue.number), reverse=True)
        return issues

    def _resolve_author(self, author: Optional[str]) -> Optional[str]:
        """Default to the authenticated user when no explicit author is given."""
        if author is not None:
            return author
        return self.get_username()

    def _consolidated_search_and_fetch(
        self, repos: list[tuple[str, str]], query: str, sort_key, limit: Optional[int] = None
    ) -> list[PullRequestInfo]:
        """Shared tail for get_all_X: consolidated search, multi-repo fetch, and sort."""
        pr_data = self._search_prs_consolidated(query, repos, limit)
        all_prs = self._fetch_multi_repo_prs(pr_data)
        all_prs.sort(key=sort_key, reverse=True)
        return all_prs

    def get_user_prs_for_repo(self, owner: str, name: str, author: Optional[str] = None) -> list[PullRequestInfo]:
        return self.get_all_user_prs([(owner, name)], author=author)

    def get_all_user_prs(self, repos: list[tuple[str, str]], author: Optional[str] = None) -> list[PullRequestInfo]:
        """Get all open PRs authored by the specified user (or current user) across multiple repositories.

        Uses a single consolidated search query instead of one per repo to reduce API calls.
        """
        if not repos:
            return []

        author = self._resolve_author(author)
        if not author:
            return []

        # Single search for ALL open PRs by this author (1 API call instead of N)
        query = f"is:pr is:open author:{author}"
        return self._consolidated_search_and_fetch(repos, query, lambda pr: (pr.updated_at, pr.number))

    def get_all_open_prs(
        self, repos: list[tuple[str, str]], exclude_author: Optional[str] = None,
        updated_since: Optional[str] = None, search: Optional[dict] = None,
        progress: Optional[Callable[[str, int, int], None]] = None,
    ) -> list[PullRequestInfo]:
        """Get open PRs from every author across multiple repositories.

        Searches each repo separately: a consolidated query over all of GitHub
        would hit the 1000-result search cap long before reaching tracked repos.

        Args:
            exclude_author: If provided, drop PRs authored by this user.
            updated_since: If provided, an ISO date (YYYY-MM-DD) PRs must have been updated on or after.
            search: If provided, a PR search bar state to narrow to. The result can still hold PRs it does not match.
            progress: If provided, called as progress(phase, done, total) while searching and fetching.
        """
        qualifiers = 'is:pr is:open'
        if exclude_author:
            qualifiers += f' -author:{exclude_author}'
        if updated_since:
            qualifiers += f' updated:>={updated_since}'

        scopes = pr_search.fetch_scopes(search)
        searches = []
        for scope in scopes or ():
            scope_qualifiers = ''.join(f' {qualifier}' for qualifier in scope['qualifiers'])
            for owner, name in repos:
                if scope['repos'] is None or f'{owner}/{name}'.lower() in scope['repos']:
                    searches.append(((owner, name), f'repo:{owner}/{name} {qualifiers}{scope_qualifiers}'))
        if scopes is None or len(searches) > len(repos):
            # Narrowing must not cost more search requests (rate limited per minute) than not narrowing.
            searches = [((owner, name), f'repo:{owner}/{name} {qualifiers}') for owner, name in repos]
        if not searches:
            return []

        def search_repo(job):
            repo, query = job
            return self._search_prs(query, *repo)

        pr_data = {}
        if progress:
            progress('Searching repositories', 0, len(searches))
        for done, ((repo, _), numbers) in enumerate(self._fetch_concurrently(searches, search_repo), 1):
            pr_data.setdefault(repo, {}).update(dict.fromkeys(numbers))
            if progress:
                progress('Searching repositories', done, len(searches))
        pr_data = {repo: list(numbers) for repo, numbers in pr_data.items() if numbers}

        all_prs = self._fetch_multi_repo_prs(pr_data, progress=progress)
        all_prs.sort(key=lambda pr: (pr.updated_at, pr.number), reverse=True)
        return all_prs

    def _search_prs_consolidated(
        self, query: str, repos: list[tuple[str, str]], limit: int | None = None
    ) -> dict[tuple[str, str], list[int]]:
        """Search across tracked repositories, falling back to local filtering for rejected scopes."""
        qualifiers = ' '.join(f'repo:{owner}/{name}' for owner, name in repos)
        scoped = f'{query} {qualifiers}'
        if len(scoped) > SEARCH_QUERY_MAX_LENGTH:
            scoped = query

        tracked = {f'{owner}/{name}'.casefold() for owner, name in repos}
        result = {}
        found = 0
        for item in self._search_items(scoped, fallback=query if scoped != query else None):
            parts = item['repository_url'].rstrip('/').rsplit('/', 2)
            if len(parts) != 3:
                continue
            _, owner, name = parts
            if f'{owner}/{name}'.casefold() not in tracked:
                continue
            result.setdefault((owner, name), []).append(item['number'])
            found += 1
            if limit and found >= limit:
                break
        return result

    @staticmethod
    def _union_pr_data(
        *pr_data_dicts: dict[tuple[str, str], list[int]]
    ) -> dict[tuple[str, str], list[int]]:
        """Merge multiple (owner, name) -> [pr_numbers] dicts, deduplicating PR numbers."""
        result: dict[tuple[str, str], set[int]] = {}
        for pr_data in pr_data_dicts:
            for key, pr_numbers in pr_data.items():
                result.setdefault(key, set()).update(pr_numbers)
        return {key: list(pr_numbers) for key, pr_numbers in result.items()}

    def get_merged_prs_for_repo(self, owner: str, name: str, author: Optional[str] = None) -> list[PullRequestInfo]:
        return self.get_all_merged_prs([(owner, name)], author=author)

    def get_all_merged_prs(self, repos: list[tuple[str, str]], author: Optional[str] = None) -> list[PullRequestInfo]:
        """Get all recently merged PRs authored by the specified user (or current user) across multiple repositories.

        Uses a single consolidated search query instead of one per repo to reduce API calls.
        """
        if not repos:
            return []

        author = self._resolve_author(author)
        if not author:
            return []

        query = f"is:pr is:merged author:{author}"
        return self._consolidated_search_and_fetch(
            repos, query, lambda pr: (pr.merged_at or pr.updated_at, pr.number),
            limit=MERGED_PR_LIMIT,
        )

    def get_review_requests_for_repo(
        self, owner: str, name: str, approved_by_me: bool = False,
        reviewed_by_me: bool = False, include_all: bool = False,
        author: Optional[str] = None
    ) -> list[PullRequestInfo]:
        return self.get_all_review_requests(
            [(owner, name)], approved_by_me=approved_by_me, reviewed_by_me=reviewed_by_me,
            include_all=include_all, author=author,
        )

    def get_all_review_requests(
        self, repos: list[tuple[str, str]], approved_by_me: bool = False,
        reviewed_by_me: bool = False, include_all: bool = False,
        author: Optional[str] = None
    ) -> list[PullRequestInfo]:
        """Get all open PRs where the current user's review is requested across multiple repositories.

        Args:
            approved_by_me: If True, only return PRs that I have approved.
            reviewed_by_me: If True, return PRs that I have reviewed (any review state).
            include_all: If True, return all PRs where user is involved as reviewer
                (pending + reviewed + approved). Overrides other flags.
            author: If provided, filter PRs to only include those authored by this user.
        """
        if not repos:
            return []

        username = self.get_username()
        if not username:
            return []

        author_filter = f' author:{author}' if author else ''
        pending = f'is:pr is:open review-requested:{username}{author_filter}'
        reviewed = f'is:pr is:open reviewed-by:{username}{author_filter}'
        if include_all:
            def search(query):
                return self._search_prs_consolidated(query, repos)

            results = self._fetch_concurrently([pending, reviewed], search)
            pr_data = self._union_pr_data(*(matches for _, matches in results))
        else:
            query = reviewed if approved_by_me or reviewed_by_me else pending
            pr_data = self._search_prs_consolidated(query, repos)

        all_prs = self._fetch_multi_repo_prs(pr_data)

        # If approved_by_me, we need to filter PRs where we actually approved
        if not include_all and approved_by_me:
            all_prs = self.filter_prs_approved_by_user(all_prs, username)
        # If reviewed_by_me, filter to PRs where user has reviewed but NOT approved
        elif not include_all and reviewed_by_me:
            all_prs = self.filter_prs_reviewed_not_approved_by_user(all_prs, username)

        all_prs.sort(key=lambda pr: (pr.updated_at, pr.number), reverse=True)
        return all_prs

    def get_assigned_prs_for_repo(self, owner: str, name: str, author: Optional[str] = None) -> list[PullRequestInfo]:
        return self.get_all_assigned_prs([(owner, name)], author=author)

    def get_all_assigned_prs(self, repos: list[tuple[str, str]], author: Optional[str] = None) -> list[PullRequestInfo]:
        """Get all open PRs where the current user is assigned across multiple repositories.

        Uses a single consolidated search query instead of one per repo to reduce API calls.

        Args:
            author: If provided, filter PRs to only include those authored by this user.
        """
        if not repos:
            return []

        username = self.get_username()
        if not username:
            return []

        query = f"is:pr is:open assignee:{username}"
        if author:
            query += f" author:{author}"

        return self._consolidated_search_and_fetch(repos, query, lambda pr: (pr.updated_at, pr.number))

    def _filter_prs_by_user_review_state(
        self,
        prs: list[PullRequestInfo],
        username: str,
        state_predicate: callable,
    ) -> list[PullRequestInfo]:
        """Filter PRs based on a user's latest review state.

        Uses review_states already populated on each PR's review_status from the
        initial PR fetch, so this is a pure in-memory filter with no extra API calls.

        Args:
            prs: List of PRs to filter
            username: GitHub username to check review state for
            state_predicate: Function(state: str) -> bool that returns True if the state matches
        """
        return [pr for pr in prs if state_predicate(pr.review_status.review_states.get(username))]

    def filter_prs_approved_by_user(
        self, prs: list[PullRequestInfo], username: str
    ) -> list[PullRequestInfo]:
        """Filter PRs to only include those approved by the given user."""
        return self._filter_prs_by_user_review_state(
            prs, username, lambda state: state == 'APPROVED'
        )

    def filter_prs_reviewed_not_approved_by_user(
        self, prs: list[PullRequestInfo], username: str
    ) -> list[PullRequestInfo]:
        """Filter PRs to only include those reviewed (but not approved) by the given user."""
        return self._filter_prs_by_user_review_state(
            prs, username, lambda state: state in ('COMMENTED', 'CHANGES_REQUESTED')
        )

    def _stats_search(self, repos, qualifiers, fields):
        """Fetch compact PR rows, continuing past the search cap in creation order."""
        scope = ' '.join(f'repo:{owner}/{name}' for owner, name in repos.values())
        base = f'is:pr {qualifiers} {scope} sort:created-desc'
        rows = {}
        before = None
        while True:
            search_query = base if before is None else f'{base} created:<={before}'
            cursor = None
            count = 0
            while True:
                after = f', after: {json.dumps(cursor)}' if cursor else ''
                query = f'''
                    query {{
                        search(query: {json.dumps(search_query)}, type: ISSUE, first: {SEARCH_PAGE_SIZE}{after}) {{
                            issueCount
                            pageInfo {{ hasNextPage endCursor }}
                            nodes {{
                                ... on PullRequest {{
                                    number createdAt repository {{ nameWithOwner }}
                                    {fields}
                                }}
                            }}
                        }}
                    }}
                '''
                result = self._post_graphql(query, operation='PR statistics', ignore_error=_is_hidden_check)
                if not result or result.get('errors'):
                    raise GitHubError(' '.join(self.errors + self.warnings) or 'GitHub search failed')
                search = result['data'].get('search')
                if not search or not isinstance(search.get('nodes'), list):
                    raise GitHubError('GitHub returned an incomplete statistics page')
                for pr in search['nodes']:
                    if not pr:
                        raise GitHubError('GitHub returned an incomplete pull request')
                    repo = repos.get(pr['repository']['nameWithOwner'].casefold())
                    if repo:
                        rows[repo, pr['number']] = (pr, *repo)
                count += len(search['nodes'])
                if count >= search['issueCount']:
                    return list(rows.values())
                if count >= MAX_SEARCH_RESULTS:
                    break
                next_cursor = self._next_cursor(search)
                if not next_cursor or next_cursor == cursor or not search['nodes']:
                    raise GitHubError('GitHub returned an incomplete statistics page')
                cursor = next_cursor

            # Include ties at the boundary, deduplicating by repository and number.
            oldest = search['nodes'][-1]['createdAt']
            if before and oldest >= before:
                raise GitHubError('GitHub search could not return all statistics')
            before = oldest

    def _stats_queries(self, repos, queries):
        """Consolidate tracked repositories and run independent searches in parallel."""
        results = {kind: [] for kind in queries}
        if not repos:
            return results
        if not self._api:
            raise GitHubError('GitHub authentication required')
        tracked = {f'{owner}/{name}'.casefold(): (owner, name) for owner, name in repos}
        groups = []
        group = {}
        length = 0
        extra = len('is:pr  sort:created-desc created:<=2000-01-01T00:00:00Z')
        limit = SEARCH_QUERY_MAX_LENGTH - extra - max(len(qualifiers) for qualifiers, _ in queries.values())
        for key, repo in tracked.items():
            size = len(key) + len('repo: ')
            if group and length + size > limit:
                groups.append(group)
                group = {}
                length = 0
            group[key] = repo
            length += size
        if group:
            groups.append(group)

        def fetch(job):
            kind, group = job
            return self._stats_search(group, *queries[kind])

        jobs = [(kind, group) for group in groups for kind in queries]
        for (kind, _), rows in self._fetch_concurrently(jobs, fetch):
            results[kind].extend(rows)
        return results

    @staticmethod
    def _stats_cutoff(days):
        if days == -1:
            return None
        return datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)

    def get_prs_for_stats(self, repos: list[tuple[str, str]], days: int = 30) -> list[dict]:
        """Get current open PRs and possible open/merge events in the selected window."""
        if not repos:
            return []
        username = self.get_username()
        if not username:
            raise GitHubError('GitHub username unavailable')
        cutoff = self._stats_cutoff(days)
        closed_since = f' closed:>={cutoff.date()}' if cutoff else ''
        fields = 'state mergedAt updatedAt additions deletions title url'
        results = self._stats_queries(repos, {
            'closed': (f'author:{username} is:closed{closed_since}', fields),
            'open': (f'author:{username} is:open', f'{fields} {PR_CI_FIELDS}'),
        })

        # A PR can appear in both searches if its state changes. Prefer the
        # latest node, using the open query with CI details to break ties.
        latest = {}
        for rows in results.values():
            for pr, owner, name in rows:
                key = (owner, name, pr['number'])
                if key in latest and latest[key]['updatedAt'] > pr['updatedAt']:
                    continue
                latest[key] = pr

        prs = []
        for (owner, name, _), pr in latest.items():
            created = self._graphql_timestamp(pr['createdAt'])
            merged = self._graphql_timestamp(pr['mergedAt'])
            is_open = pr['state'] == 'OPEN'
            if not is_open and cutoff and created < cutoff and (not merged or merged < cutoff):
                continue
            row = {
                'repo_owner': owner, 'repo_name': name, 'created_at': created, 'merged_at': merged,
                'additions': pr['additions'], 'deletions': pr['deletions'], 'is_open': is_open,
            }
            if is_open:
                row.update(title=pr['title'], url=pr['url'], ci_status=self._parse_ci_status_from_graphql(pr).state)
            prs.append(row)
        return prs

    def get_reviews_for_stats(self, repos: list[tuple[str, str]], username: str, days: int = 30) -> dict:
        """Count each reviewer once per PR in the window, using submitted reviews only."""
        cutoff = self._stats_cutoff(days)
        updated = f' updated:>={cutoff.date()}' if cutoff else ''
        reviews = '''
            reviews(first: 100) {
                pageInfo { hasNextPage endCursor }
                nodes { author { login avatarUrl } state submittedAt }
            }
        '''
        if repos and not username:
            raise GitHubError('GitHub username unavailable')
        results = self._stats_queries(repos, {
            'received': (f'author:{username}{updated}', reviews),
            'given': (f'reviewed-by:{username} -author:{username}{updated}', 'author { login avatarUrl } ' + reviews),
        })
        rows = results['received'] + results['given']
        for pr, _, _ in rows:
            connection = pr.get('reviews') or {}
            if not isinstance(connection.get('nodes'), list) or (
                connection['pageInfo']['hasNextPage'] and not self._next_cursor(connection)
            ):
                raise GitHubError('GitHub returned an incomplete review page')
        self._paginate_pr_review_connections_batch(rows)
        if self.errors or self.warnings:
            raise GitHubError(' '.join(self.errors + self.warnings))

        def record(counts, author):
            key = author['login'].casefold()
            entry = counts.setdefault(key, {
                'username': author['login'], 'avatar_url': author.get('avatarUrl', ''), 'count': 0,
            })
            entry['count'] += 1

        def top(counts):
            return sorted(counts.values(), key=lambda row: (-row['count'], row['username'].casefold()))[:10]

        def submitted_reviews(pr):
            for review in pr['reviews']['nodes']:
                if review and review.get('author') and review.get('state') != 'PENDING':
                    submitted = self._graphql_timestamp(review.get('submittedAt'))
                    if submitted:
                        yield review['author'], submitted

        user = (username or '').casefold()
        received = {}
        given = {}
        turnarounds = []
        for pr, _, _ in results['received']:
            seen = set()
            first = None
            for author, submitted in submitted_reviews(pr):
                key = author['login'].casefold()
                if key == user:
                    continue
                first = min(first, submitted) if first else submitted
                if (not cutoff or submitted >= cutoff) and key not in seen:
                    seen.add(key)
                    record(received, author)
            if first and (not cutoff or first >= cutoff):
                created = self._graphql_timestamp(pr['createdAt'])
                turnarounds.append((first - created).total_seconds() / 3600)

        for pr, _, _ in results['given']:
            author = pr.get('author')
            if not author or author['login'].casefold() == user:
                continue
            for reviewer, submitted in submitted_reviews(pr):
                if reviewer['login'].casefold() == user and (not cutoff or submitted >= cutoff):
                    record(given, author)
                    break

        return {
            'reviews_given': sum(entry['count'] for entry in given.values()),
            'reviews_received': sum(entry['count'] for entry in received.values()),
            'turnaround_count': len(turnarounds),
            'avg_turnaround_hours': sum(turnarounds) / len(turnarounds) if turnarounds else 0.0,
            'top_reviewers': top(given),
            'top_reviewed_by': top(received),
        }
