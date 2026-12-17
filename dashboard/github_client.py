"""GitHub API client for fetching PR information."""
import json
import logging
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from typing import Any, Callable, Optional

import requests
from allauth.socialaccount.models import SocialAccount
from django.core.cache import cache
from github import RateLimitExceededException
from urllib3.exceptions import MaxRetryError

from prdash import pr_search
from prdash.plugin_api import GITHUB_API_VERSION
from .pr_suggestions import find_pr_suggestions


logger = logging.getLogger(__name__)

GITHUB_GRAPHQL_URL = 'https://api.github.com/graphql'
GITHUB_PROVIDER = 'github'
MERGED_PR_LIMIT = 200
USERNAME_CACHE_TTL_SECONDS = 86400
GRAPHQL_PR_BATCH_SIZE = 25
GRAPHQL_REVIEW_PAGE_SIZE = 100
GRAPHQL_RETRY_ATTEMPTS = 4
GRAPHQL_RETRY_BACKOFF_SECONDS = 1.0
GRAPHQL_TIMEOUT_SECONDS = 20
GRAPHQL_TRANSIENT_STATUS_CODES = {502, 503, 504}
GRAPHQL_RATE_LIMIT_COOLDOWN_SECONDS = 60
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


def _is_unresolved_dependency(error: dict) -> bool:
    """Dependency references may point to issues or inaccessible repos, which resolve to no PR."""
    path = error.get('path') or []
    error_type = error.get('type') or (error.get('extensions') or {}).get('code')
    return error_type == 'NOT_FOUND' and path[1:] in ([], ['pullRequest'])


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
    dependencies: list[PullRequestDependency] = None
    stack: Optional[PullRequestStack] = None
    last_commit_at: Optional[datetime] = None
    # plugin_id -> JSON data from the pr_list.process hook of that plugin
    plugin_annotations: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if self.linked_issues is None:
            self.linked_issues = []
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
        self._client = None
        self._username = None  # Cached GitHub username
        self._grouped_errors = {}  # {(error_type, detail): [repo1, repo2, ...]}
        self._grouped_warnings = {}  # {(warning_type, detail): [repo1, repo2, ...]}
        self._rate_limited_repos = set()
        # Guards the collections above: multiple searches can run concurrently
        # (e.g. get_all_review_requests' include_all branch) and each may report
        # errors/warnings from its own thread.
        self._message_lock = threading.Lock()

    @property
    def client(self):
        """Lazily initialize the GitHub client with the user's OAuth token."""
        if self._client is None:
            token = self._get_token()
            if token:
                from github import Github
                # Disable automatic retries so we can handle rate limits ourselves
                self._client = Github(token, timeout=10, retry=0)
        return self._client

    def _get_token(self) -> Optional[str]:
        """Get the GitHub token for the user.

        Prefers Personal Access Token (PAT) if available, falls back to OAuth token.
        PAT is useful for accessing enterprise repos that require SSO authorization.
        """
        # First, try to get a Personal Access Token (preferred for enterprise repos)
        from .models import PersonalAccessToken
        try:
            pat = PersonalAccessToken.objects.get(user=self.user)
            if pat.token:
                return pat.token
        except PersonalAccessToken.DoesNotExist:
            pass

        # Fall back to OAuth token
        from allauth.socialaccount.models import SocialToken
        social_token = SocialToken.objects.filter(
            account__user=self.user,
            account__provider='github'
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
        return self._format_grouped_messages(self._grouped_errors)

    @property
    def warnings(self) -> list[str]:
        """Return formatted warning messages grouped by type."""
        return self._format_grouped_messages(self._grouped_warnings)

    @staticmethod
    def _repo_label(owner: Optional[str], name: Optional[str]) -> str:
        """Return a display name for a repo-scoped GitHub request."""
        return f"{owner}/{name}" if owner and name else "GitHub"

    @staticmethod
    def _iter_chunks(items: list, size: int):
        """Yield fixed-size chunks from a list."""
        for start in range(0, len(items), size):
            yield items[start:start + size]

    def _summarize_response(self, response: requests.Response) -> str:
        """Return a short, safe description of a GitHub error response."""
        try:
            data = response.json()
        except ValueError:
            text = (response.text or '').strip()
            headers = getattr(response, 'headers', {}) or {}
            content_type = headers.get('Content-Type', '')
            sample = text[:500].lower()

            if (
                'html' in content_type.lower()
                or '<html' in sample
                or '<!doctype html' in sample
            ):
                return 'HTML error page omitted'
            if not text:
                return 'empty response body'
            return ' '.join(text.split())[:200]

        if isinstance(data, dict):
            message = data.get('message') or data.get('error')
            if message:
                return str(message)[:200]

            errors = data.get('errors')
            if isinstance(errors, list) and errors:
                first_error = errors[0]
                if isinstance(first_error, dict):
                    message = first_error.get('message')
                    if message:
                        return str(message)[:200]
                return str(first_error)[:200]

        return 'JSON response without error message'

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

        # Log the error
        if status_code:
            logger.warning("%s failed for %s: HTTP %s; %s", operation, repo_name, status_code, message)
        else:
            logger.warning(
                "%s failed for %s: %s %s%s",
                operation,
                repo_name,
                error_type or 'Error',
                message,
                f" (path: {'.'.join(map(str, path))})" if path else '',
            )

        # Check for rate limiting
        if (
            (status_code == 403 and 'rate limit' in message_lower)
            or error_type == 'RATE_LIMITED'
            or 'rate limit' in message_lower
        ):
            self._rate_limited_repos.add(repo_name)
            return

        # Check for SAML enforcement (case-insensitive)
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
        elif status_code in GRAPHQL_TRANSIENT_STATUS_CODES:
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

    def _rate_limit_cooldown_key(self) -> str:
        return f"github_graphql_rate_limit_cooldown:{self.user.id}"

    def _rate_limit_cooldown_active(self) -> bool:
        return cache.get(self._rate_limit_cooldown_key()) is not None

    def _start_rate_limit_cooldown(self, retry_after: Optional[str]) -> None:
        """Pause further GraphQL calls until the secondary rate limit clears."""
        seconds = GRAPHQL_RATE_LIMIT_COOLDOWN_SECONDS
        if retry_after:
            try:
                seconds = max(seconds, int(retry_after))
            except ValueError:
                pass
        cache.set(self._rate_limit_cooldown_key(), True, seconds)

    @staticmethod
    def _retry_delay(attempt: int) -> float:
        """Backoff for retry `attempt`, jittered so parallel batches don't retry in lockstep."""
        return GRAPHQL_RETRY_BACKOFF_SECONDS * attempt + random.uniform(0, GRAPHQL_RETRY_BACKOFF_SECONDS)

    def _split_and_retry(self, items: list, fetch_fn) -> list:
        """Halve `items` and retry each half via `fetch_fn` in parallel.

        Used when a batched GraphQL call exhausts its retries, so a single bad
        batch only drops the smallest possible slice instead of the whole thing.
        """
        if len(items) == 1:
            return []
        halves = list(self._iter_chunks(items, -(-len(items) // 2)))
        result = []
        with ThreadPoolExecutor(max_workers=len(halves)) as executor:
            futures = [executor.submit(fetch_fn, half) for half in halves]
            for future in as_completed(futures):
                result.extend(future.result())
        return result

    def _post_graphql(
        self,
        query: str,
        owner: Optional[str] = None,
        name: Optional[str] = None,
        operation: str = 'GitHub GraphQL query',
        token: Optional[str] = None,
        max_attempts: int = GRAPHQL_RETRY_ATTEMPTS,
        ignore_error: Optional[Callable[[dict], bool]] = None,
    ) -> Optional[dict]:
        """Execute a GitHub GraphQL query with retries and safe error reporting."""
        token = token or self._get_token()
        if not token:
            return None

        repo_name = self._repo_label(owner, name)

        if self._rate_limit_cooldown_active():
            self._rate_limited_repos.add(repo_name)
            return None

        headers = {
            'Authorization': f'Bearer {token}',
            'Accept': 'application/vnd.github+json',
            'Content-Type': 'application/json',
            'X-GitHub-Api-Version': GITHUB_API_VERSION,
        }

        for attempt in range(1, max_attempts + 1):
            try:
                response = requests.post(
                    GITHUB_GRAPHQL_URL,
                    json={'query': query},
                    headers=headers,
                    timeout=GRAPHQL_TIMEOUT_SECONDS,
                )
            except requests.exceptions.RequestException as error:
                retryable = isinstance(error, (
                    requests.exceptions.Timeout,
                    requests.exceptions.ConnectionError,
                    requests.exceptions.ChunkedEncodingError,
                ))
                if retryable and attempt < max_attempts:
                    time.sleep(self._retry_delay(attempt))
                    continue

                if isinstance(error, requests.exceptions.Timeout):
                    logger.warning("%s timed out for %s", operation, repo_name)
                    self._add_warning("GitHub timed out. Try refreshing", repo_name)
                else:
                    logger.warning("%s request failed for %s", operation, repo_name, exc_info=True)
                    self._add_warning("GitHub request failed. Try refreshing", repo_name)
                return None

            if response.status_code == 200:
                try:
                    data = response.json()
                except ValueError:
                    summary = self._summarize_response(response)
                    logger.warning(
                        "%s returned non-JSON response for %s: %s",
                        operation,
                        repo_name,
                        summary,
                    )
                    self._add_warning("GitHub returned invalid response. Try refreshing", repo_name)
                    return None

                # Handle GraphQL errors from 200 response
                errors = data.get('errors')
                if errors and ignore_error is not None:
                    errors = [error for error in errors if not (isinstance(error, dict) and ignore_error(error))]
                    data['errors'] = errors
                if errors:
                    for error in errors:
                        if not isinstance(error, dict):
                            logger.warning("%s returned GraphQL error for %s: %s", operation, repo_name, error)
                            continue

                        error_type = error.get('type') or error.get('extensions', {}).get('code')
                        message = error.get('message', '')
                        self._handle_error(
                            owner or '',
                            name or '',
                            error_type=error_type,
                            message=message,
                            operation=operation,
                            path=error.get('path'),
                        )

                return data

            if response.status_code in GRAPHQL_TRANSIENT_STATUS_CODES and attempt < max_attempts:
                summary = self._summarize_response(response)
                logger.warning(
                    "%s returned transient HTTP %s for %s; retrying. %s",
                    operation,
                    response.status_code,
                    repo_name,
                    summary,
                )
                time.sleep(self._retry_delay(attempt))
                continue

            # Handle non-200 HTTP response
            summary = self._summarize_response(response)
            if response.status_code == 403 and 'rate limit' in summary.lower():
                self._start_rate_limit_cooldown(response.headers.get('Retry-After'))
            self._handle_error(
                owner or '',
                name or '',
                status_code=response.status_code,
                message=summary,
                operation=operation,
            )
            return None

        return None

    def get_notification_triggers(self) -> dict:
        """Get HX-Trigger dict for errors and warnings."""
        triggers = {}
        if self.errors:
            triggers['showErrors'] = self.errors
        if self.warnings:
            triggers['showWarnings'] = self.warnings
        return triggers

    def _is_rate_limit_error(self, e: Exception) -> bool:
        """Check if exception is a rate limit error."""
        if isinstance(e, RateLimitExceededException):
            return True
        if isinstance(e, MaxRetryError):
            return True
        if not (hasattr(e, 'status') and e.status == 403):
            return False
        if not (hasattr(e, 'data') and isinstance(e.data, dict)):
            return True
        api_msg = e.data.get('message', '').lower()
        return 'rate limit' in api_msg

    def _handle_api_error(self, e: Exception, owner: str, name: str) -> None:
        """Handle GitHub API errors from PyGithub exceptions."""
        if self._is_rate_limit_error(e):
            self._rate_limited_repos.add(f"{owner}/{name}")
            return

        status_code = e.status if hasattr(e, 'status') else None
        message = e.data.get('message', '') if hasattr(e, 'data') and isinstance(e.data, dict) else str(e)

        self._handle_error(owner, name, status_code=status_code, message=message)

    def get_pr_suggestions(self, enabled_repos: list[str]) -> list[dict]:
        if not enabled_repos:
            return []
        return find_pr_suggestions(
            self.user.id, self.get_username(), self._get_token(), enabled_repos, self._post_graphql,
        )

    def validate_repo(self, owner: str, name: str) -> tuple[bool, str]:
        """Validate that a repository exists and is accessible."""
        if not self.client:
            return False, "Not authenticated with GitHub"

        try:
            repo = self.client.get_repo(f"{owner}/{name}")
            return True, f"Found: {repo.full_name}"
        except Exception as e:
            # Handle GithubException without importing at module level
            if hasattr(e, 'status'):
                # Extract detailed message if available
                detailed_msg = ""
                if hasattr(e, 'data') and isinstance(e.data, dict):
                    detailed_msg = e.data.get('message', '')

                if e.status == 404:
                    error_msg = f"Repository {owner}/{name} not found"
                elif e.status == 403:
                    if 'SAML' in detailed_msg:
                        error_msg = f"Access denied to {owner}/{name}: SAML SSO enforcement. Re-authorize OAuth app."
                    elif detailed_msg:
                        error_msg = f"Access denied to {owner}/{name}: {detailed_msg}"
                    else:
                        error_msg = f"Access denied to {owner}/{name} (you may not have permission)"
                else:
                    if detailed_msg:
                        error_msg = f"Error accessing {owner}/{name}: {detailed_msg}"
                    else:
                        error_msg = f"Error accessing {owner}/{name}"
                return False, error_msg
            return False, f"Error accessing {owner}/{name}: {str(e)}"

    def _fetch_prs_batch_graphql(self, owner: str, name: str, pr_numbers: list[int]) -> list[PullRequestInfo]:
        """Fetch multiple PRs using GraphQL to minimize API calls.

        Batches are independent network calls, so they are fetched in parallel.
        """
        if not pr_numbers:
            return []

        if len(pr_numbers) > GRAPHQL_PR_BATCH_SIZE:
            batches = list(self._iter_chunks(pr_numbers, GRAPHQL_PR_BATCH_SIZE))
            result = []
            with ThreadPoolExecutor(max_workers=min(10, len(batches))) as executor:
                futures = [
                    executor.submit(self._fetch_prs_batch_graphql, owner, name, batch)
                    for batch in batches
                ]
                for future in as_completed(futures):
                    result.extend(future.result())
            return result

        try:
            # Build GraphQL query to fetch all PR data at once
            # Keep batches bounded so GitHub does not time out on large repos.
            pr_queries = []
            for i, pr_num in enumerate(pr_numbers):
                pr_queries.append(f'''
                    pr{i}: pullRequest(number: {pr_num}) {{
                        {PR_GRAPHQL_FIELDS}
                    }}
                ''')

            query = f'''
                query {{
                    repository(owner: "{owner}", name: "{name}") {{
                        {' '.join(pr_queries)}
                    }}
                }}
            '''

            # Execute GraphQL query
            data = self._post_graphql(
                query,
                owner=owner,
                name=name,
                operation='PR details GraphQL query',
                ignore_error=_is_hidden_check,
            )
            if data is None:
                return self._split_and_retry(
                    pr_numbers,
                    partial(self._fetch_prs_batch_graphql, owner, name),
                )

            # Parse results
            result = []
            repo_data = data.get('data', {}).get('repository', {})

            if not repo_data:
                return []

            pr_nodes = []
            for i, _ in enumerate(pr_numbers):
                pr_data = repo_data.get(f'pr{i}')
                if pr_data:
                    pr_nodes.append((pr_data, owner, name))
            self._paginate_pr_review_connections_batch(pr_nodes)

            for pr_data, _, _ in pr_nodes:
                pr_info = self._parse_pr_from_graphql(pr_data, owner, name)
                if pr_info:
                    result.append(pr_info)

            self._attach_dependency_statuses(result)
            return result

        except Exception:
            return []

    def _fetch_prs_multi_repo_graphql(
        self, pr_data: dict[tuple[str, str], list[int]],
        progress: Optional[Callable[[str, int, int], None]] = None,
    ) -> list[PullRequestInfo]:
        """Fetch PRs from multiple repos in a single GraphQL query.

        This reduces API calls from N (one per repo) to ceil(total_prs / batch_size).
        Batches are independent network calls, so they are fetched in parallel.
        `progress`, if provided, is called as progress(phase, done, total) in PRs.
        """
        if not pr_data:
            return []

        # Flatten to list of (owner, name, pr_number) for batching
        all_prs: list[tuple[str, str, int]] = []
        for (owner, name), pr_numbers in pr_data.items():
            for pr_num in pr_numbers:
                all_prs.append((owner, name, pr_num))

        if not all_prs:
            return []

        batches = list(self._iter_chunks(all_prs, GRAPHQL_PR_BATCH_SIZE))

        result = []
        done = 0
        if progress:
            progress('Fetching PR details', done, len(all_prs))
        with ThreadPoolExecutor(max_workers=min(10, len(batches))) as executor:
            futures = {executor.submit(self._fetch_pr_batch_multi_repo, batch): len(batch) for batch in batches}
            for future in as_completed(futures):
                result.extend(future.result())
                done += futures[future]
                if progress:
                    progress('Fetching PR details', done, len(all_prs))

        self._attach_dependency_statuses(result)
        return result

    def _fetch_pr_batch_multi_repo(
        self, prs: list[tuple[str, str, int]]
    ) -> list[PullRequestInfo]:
        """Fetch a batch of PRs from multiple repos in one GraphQL query."""
        if not prs:
            return []

        # Build query with aliased repository blocks
        pr_queries = []
        alias_map: dict[str, tuple[str, str]] = {}

        for i, (owner, name, pr_num) in enumerate(prs):
            alias = f"r{i}"
            alias_map[alias] = (owner, name)
            pr_queries.append(f'''
                {alias}: repository(owner: "{owner}", name: "{name}") {{
                    pullRequest(number: {pr_num}) {{
                        {PR_GRAPHQL_FIELDS}
                    }}
                }}
            ''')

        query = f'''
            query {{
                {' '.join(pr_queries)}
            }}
        '''

        data = self._post_graphql(
            query,
            operation='Multi-repo PR details GraphQL query',
            ignore_error=_is_hidden_check,
        )
        if data is None:
            return self._split_and_retry(prs, self._fetch_pr_batch_multi_repo)

        pr_nodes = []
        query_data = data.get('data', {})

        for alias, (owner, name) in alias_map.items():
            repo_data = query_data.get(alias)
            if not repo_data:
                continue

            pr_node = repo_data.get('pullRequest')
            if not pr_node:
                continue

            pr_nodes.append((pr_node, owner, name))

        self._paginate_pr_review_connections_batch(pr_nodes)

        result = []
        for pr_node, owner, name in pr_nodes:
            pr_info = self._parse_pr_from_graphql(pr_node, owner, name)
            if pr_info:
                result.append(pr_info)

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
            ref_owner = reference.group('url_owner') or reference.group('owner') or owner
            ref_name = reference.group('url_repo') or reference.group('repo') or name
            number = int(reference.group('url_number') or reference.group('number'))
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

    def _attach_dependency_statuses(self, prs: list[PullRequestInfo]) -> None:
        """Resolve referenced PRs in bounded GraphQL batches and omit issue references."""
        dependencies = {}
        for pr in prs:
            for dependency in pr.dependencies:
                dependencies.setdefault(dependency.key, dependency)

        if not dependencies:
            return

        dependency_items = list(dependencies.items())
        resolved = {}
        for batch in self._iter_chunks(dependency_items, GRAPHQL_PR_BATCH_SIZE):
            selections = []
            aliases = {}
            for index, (key, dependency) in enumerate(batch):
                alias = f'd{index}'
                aliases[alias] = key
                selections.append(f'''
                    {alias}: repository(
                        owner: {json.dumps(dependency.repo_owner)}
                        name: {json.dumps(dependency.repo_name)}
                    ) {{
                        pullRequest(number: {dependency.number}) {{
                            state
                            mergedAt
                        }}
                    }}
                ''')

            query = f'''
                query {{
                    {' '.join(selections)}
                }}
            '''
            try:
                data = self._post_graphql(
                    query,
                    operation='PR dependency status GraphQL query',
                    ignore_error=_is_unresolved_dependency,
                )
            except Exception:
                logger.exception('PR dependency status lookup failed')
                data = None
            if not isinstance(data, dict):
                for key, _ in batch:
                    resolved[key] = 'unknown'
                continue

            query_data = data.get('data')
            if not isinstance(query_data, dict):
                for key, _ in batch:
                    resolved[key] = 'unknown'
                continue
            for alias, key in aliases.items():
                pr_data = (query_data.get(alias) or {}).get('pullRequest')
                if not pr_data:
                    continue
                if pr_data.get('mergedAt'):
                    resolved[key] = 'merged'
                else:
                    state = (pr_data.get('state') or '').lower()
                    if state in {'open', 'closed'}:
                        resolved[key] = state

        for pr in prs:
            valid_dependencies = []
            for dependency in pr.dependencies:
                status = resolved.get(dependency.key)
                if status is not None:
                    dependency.status = status
                    valid_dependencies.append(dependency)
            pr.dependencies = valid_dependencies

    def _paginate_pr_review_connections(self, pr_data: dict, owner: str, name: str) -> None:
        """Append remaining review and review-thread pages to a PR response."""
        self._paginate_pr_review_connections_batch([(pr_data, owner, name)])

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

    def _fetch_pr_review_page_batch(
        self, pr_nodes: list[tuple[dict, str, str]]
    ) -> list[tuple[dict, str, str]]:
        """Fetch one remaining review page for each PR in a bounded query."""
        pr_queries = []
        for i, (pr_data, owner, name) in enumerate(pr_nodes):
            review_cursor = self._next_cursor(pr_data.get('reviews'))
            thread_cursor = self._next_cursor(pr_data.get('reviewThreads'))

            review_field = ''
            if review_cursor:
                review_field = f'''
                    reviews(first: {GRAPHQL_REVIEW_PAGE_SIZE}, after: "{review_cursor}") {{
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
                    reviewThreads(first: {GRAPHQL_REVIEW_PAGE_SIZE}, after: "{thread_cursor}") {{
                        pageInfo {{ hasNextPage endCursor }}
                        nodes {{
                            comments {{ totalCount }}
                        }}
                    }}
                '''

            pr_queries.append(f'''
                p{i}: repository(owner: "{owner}", name: "{name}") {{
                    pullRequest(number: {pr_data['number']}) {{
                        {review_field}
                        {thread_field}
                    }}
                }}
            ''')

        query = f'''
            query {{
                {' '.join(pr_queries)}
            }}
        '''
        repos = {(owner, name) for _, owner, name in pr_nodes}
        owner, name = next(iter(repos)) if len(repos) == 1 else (None, None)
        data = self._post_graphql(
            query,
            owner=owner,
            name=name,
            operation='PR review pagination GraphQL query',
        )
        if data is None:
            return self._split_and_retry(pr_nodes, self._fetch_pr_review_page_batch)

        query_data = data.get('data', {})
        next_pending = []
        for i, (pr_data, owner, name) in enumerate(pr_nodes):
            page_pr = query_data.get(f'p{i}', {}).get('pullRequest')
            if not page_pr:
                continue

            reviews = pr_data.get('reviews')
            if self._next_cursor(reviews):
                page = page_pr.get('reviews', {})
                reviews.setdefault('nodes', []).extend(page.get('nodes', []))
                reviews['pageInfo'] = page.get('pageInfo', {})

            review_threads = pr_data.get('reviewThreads')
            if self._next_cursor(review_threads):
                page = page_pr.get('reviewThreads', {})
                review_threads.setdefault('nodes', []).extend(page.get('nodes', []))
                review_threads['pageInfo'] = page.get('pageInfo', {})

            if (
                self._next_cursor(pr_data.get('reviews'))
                or self._next_cursor(pr_data.get('reviewThreads'))
            ):
                next_pending.append((pr_data, owner, name))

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
        if not cursor:
            return False
        entry[cursor_key] = cursor
        return True

    @staticmethod
    def _graphql_timestamp(value: Optional[str]) -> Optional[datetime]:
        if not value:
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

            rollup = commits[0].get('commit', {}).get('statusCheckRollup')
            if not rollup:
                return CIStatus(state='unknown')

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
            check_suites = commits[0].get('commit', {}).get('checkSuites', {}).get('nodes', [])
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
                    state=rollup_state or 'unknown',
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

    def get_username(self) -> Optional[str]:
        """Get the authenticated user's GitHub username (cached).

        Uses multiple layers of caching: instance -> Django cache -> SocialAccount -> API.
        """
        if self._username:
            return self._username

        cache_key = f"github_username:{self.user.id}"
        cached_username = cache.get(cache_key)
        if cached_username:
            self._username = cached_username
            return self._username

        login = self._get_username_from_social_account()
        if login:
            self._username = login
            cache.set(cache_key, login, USERNAME_CACHE_TTL_SECONDS)
            return self._username

        login = self._get_username_from_api()
        if login:
            self._username = login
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

    def _get_username_from_api(self) -> Optional[str]:
        """Get username from PyGithub API (fallback, can be sporadic)."""
        if not self.client:
            return None
        try:
            return self.client.get_user().login
        except Exception:
            return None

    def finalize_warnings(self) -> None:
        """Convert rate-limited repos into a single consolidated warning message."""
        if not self._rate_limited_repos:
            return

        count = len(self._rate_limited_repos)
        if count <= 3:
            repos_str = ', '.join(sorted(self._rate_limited_repos))
            self._add_warning(f"Rate limit hit. Not loaded: {repos_str}")
        else:
            self._add_warning(f"Rate limit hit. {count} repos not loaded.")

    def _search_prs(
        self, query: str, owner: str, name: str, limit: Optional[int] = None
    ) -> list[int]:
        """Search for PR numbers using REST API, paginating up to GitHub's 1000-result cap."""
        token = self._get_token()
        if not token:
            return []

        headers = {
            'Authorization': f'Bearer {token}',
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': GITHUB_API_VERSION,
        }

        seen: set[int] = set()
        pr_numbers: list[int] = []
        page = 1

        try:
            while True:
                response = requests.get(
                    'https://api.github.com/search/issues',
                    params={
                        'q': query,
                        'sort': 'updated',
                        'order': 'desc',
                        'per_page': 100,
                        'page': page,
                    },
                    headers=headers,
                    timeout=30,
                )

                if response.status_code == 403:
                    if 'rate limit' in response.text.lower():
                        self._rate_limited_repos.add(f"{owner}/{name}")
                    else:
                        self._handle_api_error_from_response(response, owner, name)
                    break

                if response.status_code != 200:
                    self._handle_api_error_from_response(response, owner, name)
                    break

                data = response.json()
                items = data.get('items', [])
                for item in items:
                    n = item['number']
                    if n not in seen:
                        seen.add(n)
                        pr_numbers.append(n)
                        if limit and len(pr_numbers) >= limit:
                            return pr_numbers

                # GitHub Search API caps at 1000 results; stop if this page wasn't full
                if len(items) < 100:
                    break

                page += 1

        except requests.exceptions.RequestException:
            pass

        return pr_numbers

    def _search_assigned_issues_for_repo(
        self, owner: str, name: str, username: str, state: str
    ) -> list[IssueInfo]:
        """Search and parse assigned issues for one tracked repository."""
        token = self._get_token()
        if not token:
            return []

        repo_name = f'{owner}/{name}'
        query = f'repo:{repo_name} is:issue is:{state} assignee:{username}'
        headers = {
            'Authorization': f'Bearer {token}',
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': GITHUB_API_VERSION,
        }
        issues = []
        page = 1

        try:
            while True:
                response = requests.get(
                    'https://api.github.com/search/issues',
                    params={
                        'q': query,
                        'sort': 'updated',
                        'order': 'desc',
                        'per_page': 100,
                        'page': page,
                    },
                    headers=headers,
                    timeout=30,
                )

                if response.status_code == 403 and 'rate limit' in response.text.lower():
                    self._add_warning('Rate limit hit. Some issues may not be loaded.', repo_name)
                    break
                if response.status_code != 200:
                    self._handle_api_error_from_response(response, owner, name)
                    break

                data = response.json()
                items = data.get('items', []) if isinstance(data, dict) else []
                if not isinstance(items, list):
                    self._add_warning('GitHub returned an unreadable issue response.', repo_name)
                    break

                for item in items:
                    if not isinstance(item, dict) or item.get('pull_request'):
                        continue
                    number = item.get('number')
                    created_at = self._graphql_timestamp(item.get('created_at'))
                    updated_at = self._graphql_timestamp(item.get('updated_at'))
                    if not isinstance(number, int) or not created_at or not updated_at:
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

                if len(items) < 100 or page >= 10:
                    break
                page += 1
        except requests.exceptions.RequestException as error:
            logger.warning('Issue search failed for %s: %s', repo_name, error)
            self._add_warning('GitHub request failed. Some issues may not be loaded.', repo_name)
        except (TypeError, ValueError) as error:
            logger.warning('Issue response could not be parsed for %s: %s', repo_name, error)
            self._add_warning('GitHub returned an unreadable issue response.', repo_name)

        return issues

    def get_assigned_issues(
        self, repos: list[tuple[str, str]], state: str = 'open'
    ) -> list[IssueInfo]:
        """Get assigned issues in the requested state across tracked repositories."""
        if state not in {'open', 'closed'}:
            raise ValueError('Issue state must be open or closed')
        if not repos or not self._get_token():
            return []

        username = self.get_username()
        if not username:
            return []

        issues = []
        with ThreadPoolExecutor(max_workers=min(10, len(repos))) as executor:
            futures = [
                executor.submit(self._search_assigned_issues_for_repo, owner, name, username, state)
                for owner, name in repos
            ]
            for future in as_completed(futures):
                issues.extend(future.result())

        issues.sort(key=lambda issue: (issue.updated_at, issue.number), reverse=True)
        return issues

    def _handle_api_error_from_response(
        self, response: requests.Response, owner: str, name: str
    ) -> None:
        """Handle errors from requests.Response objects."""
        message = self._summarize_response(response)
        self._handle_error(owner, name, status_code=response.status_code, message=message)

    def _resolve_author(self, author: Optional[str]) -> Optional[str]:
        """Default to the authenticated user when no explicit author is given."""
        if author is not None:
            return author
        return self.get_username()

    def _finalize_repo_prs(
        self, owner: str, name: str, pr_numbers: list[int], sort_key
    ) -> list[PullRequestInfo]:
        """Shared tail for get_X_for_repo: batch-fetch PR details and sort."""
        if not pr_numbers:
            return []
        result = self._fetch_prs_batch_graphql(owner, name, pr_numbers)
        result.sort(key=sort_key, reverse=True)
        return result

    def _search_and_finalize_repo_prs(
        self, owner: str, name: str, query: str, sort_key, limit: Optional[int] = None
    ) -> list[PullRequestInfo]:
        """Search a single repo, then run the shared get_X_for_repo tail."""
        pr_numbers = self._search_prs(query, owner, name, limit)
        return self._finalize_repo_prs(owner, name, pr_numbers, sort_key)

    def _consolidated_search_and_fetch(
        self, repos: list[tuple[str, str]], query: str, sort_key, limit: Optional[int] = None
    ) -> list[PullRequestInfo]:
        """Shared tail for get_all_X: consolidated search, multi-repo fetch, and sort."""
        pr_data = self._search_prs_consolidated(query, repos, limit)
        all_prs = self._fetch_multi_repo_prs(pr_data)
        all_prs.sort(key=sort_key, reverse=True)
        return all_prs

    def get_user_prs_for_repo(self, owner: str, name: str, author: Optional[str] = None) -> list[PullRequestInfo]:
        """Get open PRs authored by the specified user (or current user) for a specific repository."""
        if not self.client:
            return []

        try:
            author = self._resolve_author(author)
            if not author:
                return []

            query = f"repo:{owner}/{name} is:pr is:open author:{author}"
            return self._search_and_finalize_repo_prs(
                owner, name, query, lambda pr: (pr.updated_at, pr.number)
            )
        except Exception as e:
            self._handle_api_error(e, owner, name)
            return []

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

        def search_repo(repo, query):
            return repo, self._search_prs(query, *repo)

        pr_data = {}
        if progress:
            progress('Searching repositories', 0, len(searches))
        with ThreadPoolExecutor(max_workers=min(10, len(searches))) as executor:
            futures = [executor.submit(search_repo, repo, query) for repo, query in searches]
            for done, future in enumerate(as_completed(futures), 1):
                repo, numbers = future.result()
                # Dedupes PRs found by several scopes, in search order.
                pr_data.setdefault(repo, {}).update(dict.fromkeys(numbers))
                if progress:
                    progress('Searching repositories', done, len(searches))
        pr_data = {repo: list(numbers) for repo, numbers in pr_data.items() if numbers}

        all_prs = self._fetch_multi_repo_prs(pr_data, progress=progress)
        all_prs.sort(key=lambda pr: (pr.updated_at, pr.number), reverse=True)
        return all_prs

    def _fetch_multi_repo_prs(
        self, pr_data: dict[tuple[str, str], list[int]],
        progress: Optional[Callable[[str, int, int], None]] = None,
    ) -> list[PullRequestInfo]:
        """Shared tail for the get_all_* multi-repo fetchers.

        Guards the empty-result case, runs the batched GraphQL fetch, and
        finalizes rate-limit warnings either way. Callers apply their own
        sort key (and, for review requests, extra filtering) afterwards.
        """
        if not pr_data:
            self.finalize_warnings()
            return []

        all_prs = self._fetch_prs_multi_repo_graphql(pr_data, progress=progress)
        self.finalize_warnings()
        return all_prs

    def _search_prs_consolidated(
        self, query: str, repos: list[tuple[str, str]], limit: Optional[int] = None
    ) -> dict[tuple[str, str], list[int]]:
        """Search for PRs across all repos with one query, paginating like _search_prs.

        Filters results down to tracked repos. Returns dict mapping
        (owner, name) -> [pr_numbers] for matching repos. Any results already
        gathered from earlier pages are kept even if a later page errors out.
        """
        token = self._get_token()
        if not token:
            return {}

        headers = {
            'Authorization': f'Bearer {token}',
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': GITHUB_API_VERSION,
        }

        # Scoping to tracked repos saves pages of untracked results. Past the
        # URL length GitHub accepts, search everything and filter instead.
        unscoped_query = query
        repo_qualifiers = ' '.join(f'repo:{owner}/{name}' for owner, name in repos)
        if len(query) + len(repo_qualifiers) < SEARCH_QUERY_MAX_LENGTH:
            query = f'{query} {repo_qualifiers}'

        tracked_repos = {(owner.lower(), name.lower()) for owner, name in repos}
        result: dict[tuple[str, str], list[int]] = {}
        found = 0
        page = 1

        try:
            while True:
                response = requests.get(
                    'https://api.github.com/search/issues',
                    params={
                        'q': query,
                        'sort': 'updated',
                        'order': 'desc',
                        'per_page': 100,
                        'page': page,
                    },
                    headers=headers,
                    timeout=30,
                )

                if response.status_code == 422 and page == 1 and query != unscoped_query:
                    # GitHub rejects repo qualifiers when none of the repos are accessible
                    query = unscoped_query
                    continue

                if response.status_code == 403:
                    if 'rate limit' in response.text.lower():
                        self._add_warning("Rate limit hit. Some PRs may not be loaded.")
                    else:
                        self._add_error("Access denied", detail=self._summarize_response(response))
                    return result

                if response.status_code != 200:
                    self._add_warning(
                        f"GitHub returned HTTP {response.status_code}. Some PRs may not be loaded."
                    )
                    return result

                data = response.json()
                items = data.get('items', [])

                for item in items:
                    repo_url = item.get('repository_url', '')
                    parts = repo_url.rstrip('/').split('/')
                    if len(parts) >= 2:
                        owner, name = parts[-2], parts[-1]
                        if (owner.lower(), name.lower()) in tracked_repos:
                            result.setdefault((owner, name), []).append(item['number'])
                            found += 1
                            if limit and found >= limit:
                                return result

                # GitHub Search API caps at 1000 results; stop if this page wasn't full
                if len(items) < 100:
                    break
                page += 1

            return result

        except requests.exceptions.Timeout:
            self._add_warning("GitHub search timed out. Try refreshing.")
            return result
        except requests.exceptions.RequestException:
            self._add_warning("GitHub search failed. Try refreshing.")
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
        """Get recently merged PRs authored by the specified user (or current user) for a specific repository."""
        if not self.client:
            return []

        try:
            author = self._resolve_author(author)
            if not author:
                return []

            query = f"repo:{owner}/{name} is:pr is:merged author:{author}"
            return self._search_and_finalize_repo_prs(
                owner, name, query, lambda pr: (pr.merged_at or pr.updated_at, pr.number),
                limit=MERGED_PR_LIMIT,
            )
        except Exception as e:
            self._handle_api_error(e, owner, name)
            return []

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
        """Get open PRs where the current user's review is requested for a specific repository.

        Args:
            approved_by_me: If True, only return PRs that I have approved.
            reviewed_by_me: If True, return PRs that I have reviewed (any review state).
            include_all: If True, return all PRs where user is involved as reviewer
                (pending + reviewed + approved). Overrides other flags.
            author: If provided, filter PRs to only include those authored by this user.
        """
        if not self.client:
            return []

        try:
            username = self.get_username()
            if not username:
                return []

            if include_all:
                # Fetch both pending requests and reviewed PRs in parallel
                pending_query = f"repo:{owner}/{name} is:pr is:open review-requested:{username}"
                reviewed_query = f"repo:{owner}/{name} is:pr is:open reviewed-by:{username}"

                if author:
                    pending_query += f" author:{author}"
                    reviewed_query += f" author:{author}"

                # Run searches in parallel to reduce latency
                with ThreadPoolExecutor(max_workers=2) as executor:
                    pending_future = executor.submit(self._search_prs, pending_query, owner, name)
                    reviewed_future = executor.submit(self._search_prs, reviewed_query, owner, name)
                    pending_numbers = pending_future.result()
                    reviewed_numbers = reviewed_future.result()

                # Combine and deduplicate using set (order doesn't matter as results are sorted later)
                pr_numbers = list(set(pending_numbers) | set(reviewed_numbers))
            else:
                if approved_by_me or reviewed_by_me:
                    # Search for PRs where I was a reviewer
                    query = f"repo:{owner}/{name} is:pr is:open reviewed-by:{username}"
                else:
                    # Search for PRs where review is requested from me
                    query = f"repo:{owner}/{name} is:pr is:open review-requested:{username}"

                # Add author filter if provided
                if author:
                    query += f" author:{author}"

                pr_numbers = self._search_prs(query, owner, name)

            return self._finalize_repo_prs(owner, name, pr_numbers, lambda pr: (pr.updated_at, pr.number))
        except Exception as e:
            self._handle_api_error(e, owner, name)
            return []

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

        if include_all:
            pending_query = f"is:pr is:open review-requested:{username}"
            reviewed_query = f"is:pr is:open reviewed-by:{username}"
            if author:
                pending_query += f" author:{author}"
                reviewed_query += f" author:{author}"

            with ThreadPoolExecutor(max_workers=2) as executor:
                pending_future = executor.submit(self._search_prs_consolidated, pending_query, repos)
                reviewed_future = executor.submit(self._search_prs_consolidated, reviewed_query, repos)
                pending_data = pending_future.result()
                reviewed_data = reviewed_future.result()

            pr_data = self._union_pr_data(pending_data, reviewed_data)
        else:
            if approved_by_me or reviewed_by_me:
                query = f"is:pr is:open reviewed-by:{username}"
            else:
                query = f"is:pr is:open review-requested:{username}"
            if author:
                query += f" author:{author}"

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
        """Get open PRs where the current user is assigned for a specific repository.

        Args:
            author: If provided, filter PRs to only include those authored by this user.
        """
        if not self.client:
            return []

        try:
            username = self.get_username()
            if not username:
                return []

            # Use GitHub Search API
            query = f"repo:{owner}/{name} is:pr is:open assignee:{username}"

            # Add author filter if provided
            if author:
                query += f" author:{author}"

            return self._search_and_finalize_repo_prs(
                owner, name, query, lambda pr: (pr.updated_at, pr.number)
            )
        except Exception as e:
            self._handle_api_error(e, owner, name)
            return []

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

    def get_reviews_for_stats(self, repos: list[tuple[str, str]], username: str, days: int = 30) -> dict:
        """Get review statistics for a user across repos.

        Returns dict with:
        - reviews_given: count of reviews the user has given
        - reviews_received: count of reviews received on user's PRs
        - avg_turnaround_hours: average time to first review
        - top_reviewers: list of {username, avatar_url, count} for PRs user reviewed
        - top_reviewed_by: list of {username, avatar_url, count} for who reviews user's PRs
        """
        empty_result = {
            'reviews_given': 0,
            'reviews_received': 0,
            'avg_turnaround_hours': 0.0,
            'top_reviewers': [],
            'top_reviewed_by': [],
        }
        if not repos or not username:
            return empty_result

        token = self._get_token()
        if not token:
            return empty_result

        from datetime import datetime, timedelta, timezone
        from collections import defaultdict

        if days == -1:
            cutoff_iso = '2000-01-01T00:00:00Z'
        else:
            cutoff = datetime.now(timezone.utc) - timedelta(days=days)
            cutoff_iso = cutoff.strftime('%Y-%m-%dT%H:%M:%SZ')

        reviews_given_to = defaultdict(lambda: {'count': 0, 'avatar': ''})  # username -> {count, avatar}
        reviews_received_from = defaultdict(lambda: {'count': 0, 'avatar': ''})  # username -> {count, avatar}
        reviews_given_count = 0
        reviews_received_count = 0
        total_turnaround = 0.0
        turnaround_count = 0

        # GitHub Search API caps results at 1000; page through in batches of 100.
        SEARCH_PAGE_SIZE = 100
        MAX_SEARCH_RESULTS = 1000

        def _paginate_search(
            owner: str, name: str, search_query: str, node_fields: str, operation: str
        ) -> list:
            """Page through a GraphQL search, returning all PullRequest nodes."""
            nodes: list = []
            cursor = None
            while len(nodes) < MAX_SEARCH_RESULTS:
                after = f', after: "{cursor}"' if cursor else ''
                query = f'''
                    query {{
                        search(
                            query: "{search_query}",
                            type: ISSUE, first: {SEARCH_PAGE_SIZE}{after}
                        ) {{
                            pageInfo {{ hasNextPage endCursor }}
                            nodes {{
                                ... on PullRequest {{
                                    {node_fields}
                                }}
                            }}
                        }}
                    }}
                '''
                data = self._post_graphql(
                    query, owner=owner, name=name, operation=operation, token=token,
                )
                if data is None:
                    break
                search = data.get('data', {}).get('search', {})
                nodes.extend(search.get('nodes', []))
                page_info = search.get('pageInfo', {})
                if not page_info.get('hasNextPage'):
                    break
                cursor = page_info.get('endCursor')
                if not cursor:
                    break
            if len(nodes) >= MAX_SEARCH_RESULTS:
                logger.warning(
                    "%s hit the %d-result cap for %s/%s; review stats may be truncated",
                    operation, MAX_SEARCH_RESULTS, owner, name,
                )
            for pr in nodes:
                self._paginate_pr_review_connections(pr, owner, name)
            return nodes

        received_fields = '''
            number
            createdAt
            reviews(first: 100) {
                pageInfo {
                    hasNextPage
                    endCursor
                }
                nodes {
                    author { login avatarUrl }
                    submittedAt
                }
            }
        '''

        given_fields = '''
            number
            author { login avatarUrl }
            reviews(first: 100) {
                pageInfo {
                    hasNextPage
                    endCursor
                }
                nodes {
                    author { login }
                }
            }
        '''

        def _fetch_received(owner: str, name: str) -> list:
            return _paginate_search(
                owner, name,
                f"repo:{owner}/{name} is:pr author:{username} updated:>{cutoff_iso[:10]}",
                received_fields,
                'Review stats received GraphQL query',
            )

        def _fetch_given(owner: str, name: str) -> list:
            return _paginate_search(
                owner, name,
                f"repo:{owner}/{name} is:pr reviewed-by:{username} updated:>{cutoff_iso[:10]}",
                given_fields,
                'Review stats given GraphQL query',
            )

        # Fetch both searches for every repo in parallel (network-bound); aggregate
        # single-threaded below so the shared counters/dicts stay race-free.
        received_by_repo: dict[tuple[str, str], list] = {}
        given_by_repo: dict[tuple[str, str], list] = {}
        with ThreadPoolExecutor(max_workers=min(10, len(repos) * 2)) as executor:
            future_map = {}
            for owner, name in repos:
                future_map[executor.submit(_fetch_received, owner, name)] = ('received', owner, name)
                future_map[executor.submit(_fetch_given, owner, name)] = ('given', owner, name)
            for future in as_completed(future_map):
                kind, owner, name = future_map[future]
                try:
                    result = future.result()
                except Exception:
                    result = []
                if kind == 'received':
                    received_by_repo[(owner, name)] = result
                else:
                    given_by_repo[(owner, name)] = result

        # Aggregate reviews received (PRs the user authored)
        for prs in received_by_repo.values():
            for pr in prs:
                if not pr:
                    continue
                reviews = pr.get('reviews', {}).get('nodes', [])
                pr_created = pr.get('createdAt')

                seen_reviewers = set()
                first_review_time = None

                for review in reviews:
                    if not review or not review.get('author'):
                        continue
                    reviewer = review['author']['login']
                    avatar = review['author'].get('avatarUrl', '')
                    submitted = review.get('submittedAt')

                    if reviewer == username:
                        continue  # Skip self-reviews

                    if reviewer not in seen_reviewers:
                        seen_reviewers.add(reviewer)
                        reviews_received_from[reviewer]['count'] += 1
                        if avatar:
                            reviews_received_from[reviewer]['avatar'] = avatar

                    # Track first review time
                    if submitted and (first_review_time is None or submitted < first_review_time):
                        first_review_time = submitted

                reviews_received_count += len(seen_reviewers)

                # Calculate turnaround
                if pr_created and first_review_time:
                    try:
                        created_dt = datetime.fromisoformat(pr_created.replace('Z', '+00:00'))
                        review_dt = datetime.fromisoformat(first_review_time.replace('Z', '+00:00'))
                        turnaround_hours = (review_dt - created_dt).total_seconds() / 3600
                        if turnaround_hours > 0:
                            total_turnaround += turnaround_hours
                            turnaround_count += 1
                    except Exception:
                        pass

        # Aggregate reviews given (PRs the user reviewed)
        for prs in given_by_repo.values():
            for pr in prs:
                if not pr:
                    continue
                author_data = pr.get('author')
                if not author_data:
                    continue
                pr_author = author_data['login']
                pr_avatar = author_data.get('avatarUrl', '')

                if pr_author == username:
                    continue  # Skip own PRs

                reviews = pr.get('reviews', {}).get('nodes', [])
                user_reviewed = False

                for review in reviews:
                    if not review or not review.get('author'):
                        continue
                    reviewer = review['author']['login']
                    if reviewer == username:
                        user_reviewed = True
                        break

                if user_reviewed:
                    reviews_given_count += 1
                    reviews_given_to[pr_author]['count'] += 1
                    if pr_avatar:
                        reviews_given_to[pr_author]['avatar'] = pr_avatar

        # Build top reviewers (authors of PRs that user reviewed)
        top_reviewers = [
            {'username': author, 'count': data['count'], 'avatar_url': data['avatar']}
            for author, data in sorted(reviews_given_to.items(), key=lambda x: -x[1]['count'])[:10]
        ]

        # Build top reviewed by
        top_reviewed_by = [
            {'username': reviewer, 'count': data['count'], 'avatar_url': data['avatar']}
            for reviewer, data in sorted(reviews_received_from.items(), key=lambda x: -x[1]['count'])[:10]
        ]

        avg_turnaround = total_turnaround / turnaround_count if turnaround_count > 0 else 0.0

        return {
            'reviews_given': reviews_given_count,
            'reviews_received': reviews_received_count,
            'avg_turnaround_hours': avg_turnaround,
            'top_reviewers': top_reviewers,
            'top_reviewed_by': top_reviewed_by,
        }
