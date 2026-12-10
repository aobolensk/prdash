"""Find branches recently pushed by the signed-in GitHub user."""
import hashlib
import json
import re
from datetime import timedelta
from time import time
from urllib.parse import quote

import requests
from django.core.cache import cache
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from prdash.plugin_api import GITHUB_API_VERSION


PUSH_WINDOW = timedelta(minutes=15)
SNAPSHOT_CACHE_TTL = 86400
POLL_INTERVAL = 60
PULL_REQUEST_CACHE_TTL = 10
FORK_CACHE_TTL = 300
BRANCH_ACTIVITIES = {'push', 'force_push', 'branch_creation', 'branch_deletion'}
HEAD_REF_PREFIX = 'refs/heads/'


def _poll_delay(header):
    return max(POLL_INTERVAL, int(header)) if header and header.isascii() and header.isdecimal() else POLL_INTERVAL


def _recent_pushes(activities, username, since):
    seen = set()
    for activity in activities:
        activity_type = activity.get('activity_type')
        ref = activity.get('ref') or ''
        if (
            activity_type not in BRANCH_ACTIVITIES or not ref.startswith(HEAD_REF_PREFIX)
            or ref in seen or (activity.get('actor') or {}).get('login', '').lower() != username
        ):
            continue
        pushed_at = parse_datetime(activity.get('timestamp') or '')
        if not pushed_at or pushed_at < since:
            continue
        seen.add(ref)
        if activity_type == 'branch_deletion':
            continue
        branch = ref.removeprefix(HEAD_REF_PREFIX)
        head = activity.get('after') or ''
        if re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', head) and head.strip('0') and branch:
            yield pushed_at, branch, head


class _GitHubActivityAPI:
    def __init__(self, session, user_id, token):
        self.session = session
        self.session.headers.update({
            'Authorization': f'Bearer {token}',
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': GITHUB_API_VERSION,
        })
        self.cache_prefix = f'pr-suggestions:{user_id}:{hashlib.sha256(token.encode()).hexdigest()}'
        self.rate_limit_key = f'{self.cache_prefix}:rate-limited'
        self.remaining = 12

    def cache_key(self, *parts):
        digest = hashlib.sha256(repr(parts).encode()).hexdigest()
        return f'{self.cache_prefix}:{digest}'

    def get(self, path, **kwargs):
        if self.remaining <= 0 or cache.get(self.rate_limit_key):
            return None
        self.remaining -= 1
        try:
            response = self.session.get(f'https://api.github.com/{path}', timeout=4, **kwargs)
        except requests.RequestException:
            self.remaining = 0
            return None
        if response.status_code == 429 or (
            response.status_code == 403
            and (response.headers.get('Retry-After') or response.headers.get('X-RateLimit-Remaining') == '0')
        ):
            cache.set(self.rate_limit_key, True, _poll_delay(response.headers.get('Retry-After')))
        return response

    def _refresh_activity(self, key, repo, username, etag, activities):
        poll_key = f'{key}:poll'
        if not cache.add(poll_key, True, POLL_INTERVAL):
            return activities
        response = self.get(
            f'repos/{quote(repo, safe="/")}/activity',
            params={'actor': username, 'time_period': 'day', 'direction': 'desc', 'per_page': 100},
            headers={'If-None-Match': etag} if etag else {},
        )
        delay = POLL_INTERVAL
        if response is not None:
            delay = _poll_delay(response.headers.get('X-Poll-Interval'))
            if response.status_code == 200:
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
                if isinstance(payload, list):
                    activities = payload
                    etag = response.headers.get('ETag', '')
            elif response.status_code in (401, 403, 404) and not cache.get(self.rate_limit_key):
                etag, activities = '', []
        cache.set(key, (time() + delay, etag, activities), SNAPSHOT_CACHE_TTL)
        cache.set(poll_key, True, delay)
        return activities

    def activities_by_repo(self, repositories, username):
        keys = {repo: self.cache_key('activity', username, repo) for repo in repositories}
        snapshots = cache.get_many(keys.values())
        now = time()
        # Poll the oldest snapshots first and leave requests for branch comparisons.
        pending = sorted(keys, key=lambda repo: (snapshots.get(keys[repo], (0,))[0], repo))
        for repo in pending:
            key = keys[repo]
            due, etag, activities = snapshots.get(key, (0, '', []))
            if due <= now and self.remaining > 6 and not cache.get(self.rate_limit_key):
                activities = self._refresh_activity(key, repo, username, etag, activities)
            yield repo, activities

    def cached_json(self, path, *, ttl=POLL_INTERVAL, params=None, head=''):
        key = self.cache_key(path, params, head)
        result = cache.get(key)
        if result is not None:
            return result
        response = self.get(path, params=params)
        if response is None or response.status_code not in (200, 404):
            return None
        try:
            result = response.json() if response.status_code == 200 else False
        except ValueError:
            return None
        cache.set(key, result, ttl)
        return result


def _is_saml_blocked_parent(error):
    path = error.get('path') or []
    error_type = error.get('type') or (error.get('extensions') or {}).get('code')
    return (
        error_type == 'FORBIDDEN'
        and 'saml' in (error.get('message') or '').lower()
        and len(path) == 5 and path[:3] == ['viewer', 'repositories', 'nodes']
        and isinstance(path[3], int) and path[4] == 'parent'
    )


def _owned_forks(api, username, token, post_graphql):
    key = api.cache_key('owned-forks', username)
    cached = cache.get(key, [])
    if not cache.add(f'{key}:poll', True, FORK_CACHE_TTL):
        return cached

    forks = []
    after = None
    while True:
        response = post_graphql(f'''
            query {{
                viewer {{
                    login
                    repositories(first: 100, affiliations: [OWNER], isFork: true, isArchived: false,
                                 after: {json.dumps(after)}) {{
                        pageInfo {{ hasNextPage endCursor }}
                        nodes {{ nameWithOwner parent {{ nameWithOwner isFork }} }}
                    }}
                }}
            }}
        ''', token=token, operation='Repository fork discovery', max_attempts=1, ignore_error=_is_saml_blocked_parent)
        if not response or response.get('errors'):
            return cached
        viewer = (response.get('data') or {}).get('viewer') or {}
        if viewer.get('login', '').lower() != username:
            return cached
        repositories = viewer['repositories']
        forks.extend(fork for fork in repositories['nodes'] if fork and fork.get('parent'))
        page = repositories['pageInfo']
        if not page['hasNextPage']:
            cache.set(key, forks, SNAPSHOT_CACHE_TTL)
            return forks
        cursor = page['endCursor']
        if not cursor or cursor == after:
            return cached
        after = cursor


def _repositories_to_poll(api, enabled_repos, forks):
    repositories = set(enabled_repos)
    for fork in forks:
        parent = fork['parent']
        upstream = parent['nameWithOwner'].lower()
        if upstream not in enabled_repos and parent['isFork']:
            metadata = api.cached_json(f'repos/{quote(upstream, safe="/")}', ttl=FORK_CACHE_TTL)
            root = (metadata or {}).get('source') or {}
            upstream = root.get('full_name', '').lower()
        if upstream in enabled_repos:
            repositories.add(fork['nameWithOwner'].lower())
    return repositories


def _suggestion(api, repository, branch, head, enabled_repos):
    source = api.cached_json(f'repos/{quote(repository, safe="/")}', ttl=300)
    if not source or source.get('archived'):
        return None
    base = next((
        repo for repo in (source.get('parent'), source.get('source'), source)
        if repo and repo['full_name'].lower() in enabled_repos and not repo.get('archived')
    ), None)
    if not base:
        return None

    fork = source['full_name'] != base['full_name']
    base_branch = base['default_branch']
    if not fork and branch == base_branch:
        return None
    head_filter = f"{source['owner']['login']}:{branch}"
    compare_base = f"{base['owner']['login']}:{base_branch}" if fork else base_branch
    compare_head = head_filter if fork else branch
    compare = f'{quote(compare_base, safe=":")}...{quote(compare_head, safe=":")}'
    repo_path = quote(base['full_name'], safe='/')
    comparison = api.cached_json(f'repos/{repo_path}/compare/{compare}', params={'per_page': 1}, head=head)
    if not comparison or not comparison['ahead_by']:
        return None
    pull_requests = api.cached_json(
        f'repos/{repo_path}/pulls', ttl=PULL_REQUEST_CACHE_TTL, head=head,
        params={'state': 'all', 'head': head_filter, 'per_page': 1},
    )
    if pull_requests != []:
        return None
    return {
        'base': base['full_name'],
        'source': source['full_name'],
        'branch': branch,
        'url': f'https://github.com/{repo_path}/compare/{compare}?expand=1',
    }


def find_pr_suggestions(user_id, username, token, enabled_repos, post_graphql):
    if not username or not token or not enabled_repos:
        return []
    since = timezone.now() - PUSH_WINDOW
    username = username.lower()
    enabled_repos = {repo.lower() for repo in enabled_repos}
    with requests.Session() as session:
        api = _GitHubActivityAPI(session, user_id, token)
        forks = _owned_forks(api, username, token, post_graphql)
        repositories = _repositories_to_poll(api, enabled_repos, forks)
        pushes = [
            (pushed_at, repo, branch, head)
            for repo, activities in api.activities_by_repo(repositories, username)
            for pushed_at, branch, head in _recent_pushes(activities, username, since)
        ]
        suggestions = []
        for _, repository, branch, head in sorted(pushes, reverse=True):
            suggestion = _suggestion(api, repository, branch, head, enabled_repos)
            if suggestion:
                suggestions.append(suggestion)
    return suggestions
