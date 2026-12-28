"""HTTP transport for GitHub REST reads and GraphQL queries."""

import hashlib
import math
import random
import time
from contextlib import contextmanager
from queue import Empty, Full, LifoQueue

import requests
from django.core.cache import cache

from prdash.plugin_api import GITHUB_API_VERSION


API_URL = 'https://api.github.com'
CONNECT_TIMEOUT = 3
GRAPHQL_RETRY_ATTEMPTS = 4
RETRY_BACKOFF_SECONDS = 1.0
TRANSIENT_STATUS_CODES = {502, 503, 504}
RETRYABLE_ERRORS = (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError)
_IDLE_SESSIONS = LifoQueue(maxsize=10)


def _explicit_auth(request):
    """Keep Requests from looking up machine credentials for anonymous and bearer requests."""
    return request


@contextmanager
def _session():
    """Lease a session exclusively. Only connections should survive between requests."""
    try:
        session = _IDLE_SESSIONS.get_nowait()
    except Empty:
        session = requests.Session()
        session.auth = _explicit_auth
    try:
        yield session
    finally:
        session.cookies.clear()
        try:
            _IDLE_SESSIONS.put_nowait(session)
        except Full:
            session.close()


class GitHubError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class RateLimited(GitHubError):
    pass


class TransientError(GitHubError):
    """A smaller GraphQL query may succeed after a gateway failure or read timeout."""


def summarize_response(response: requests.Response) -> str:
    """Return a short error description without including HTML pages."""
    try:
        data = response.json()
    except ValueError:
        text = (response.text or '').strip()
        content_type = response.headers.get('Content-Type', '')
        sample = text[:500].lower()
        if 'html' in content_type.lower() or '<html' in sample or '<!doctype html' in sample:
            return 'HTML error page omitted'
        return ' '.join(text.split())[:200] or 'empty response body'

    if isinstance(data, dict):
        message = data.get('message') or data.get('error')
        if message:
            return str(message)[:200]
        errors = data.get('errors')
        if isinstance(errors, list) and errors:
            first = errors[0]
            return str(first.get('message', first) if isinstance(first, dict) else first)[:200]
    return 'JSON response without error message'


def _rate_limited(response):
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    return (
        response.headers.get('X-RateLimit-Remaining') == '0'
        or 'Retry-After' in response.headers
        or 'rate limit' in summarize_response(response).lower()
    )


def _json_object(response):
    if response.status_code != 200:
        error = TransientError if response.status_code in TRANSIENT_STATUS_CODES else GitHubError
        raise error(summarize_response(response), response.status_code)
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise GitHubError('Invalid JSON response')
    return data


class GitHubTransport:
    """Keep credentials local to one client, including when a fetch spans several threads."""

    def __init__(self, token=None):
        self._token = token
        self.credential_key = hashlib.sha256(token.encode()).hexdigest() if token else None

    def _cooldown_key(self, resource):
        return f'github:rate-limit:{resource}:{self.credential_key}'

    def limited(self, resource):
        return bool(self.credential_key and cache.get(self._cooldown_key(resource)))

    def _cooldown(self, resource, response):
        headers = response.headers
        try:
            if headers.get('Retry-After') is None and headers.get('X-RateLimit-Remaining') == '0':
                delay = math.ceil(int(headers.get('X-RateLimit-Reset')) - time.time())
            else:
                delay = int(headers.get('Retry-After', '0'))
        except (ValueError, TypeError):
            delay = 0
        cache.set(self._cooldown_key(resource), True, max(60, delay))

    def _request(self, path, *, timeout, attempts, resource, headers=None, api_version=GITHUB_API_VERSION,
                 query=None, **kwargs):
        request_headers = {
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': api_version,
            **(headers or {}),
        }
        if self._token:
            request_headers['Authorization'] = f'Bearer {self._token}'
        url = f'{API_URL}/{path}'
        timeout = (CONNECT_TIMEOUT, timeout)
        for attempt in range(attempts):
            if attempt:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt + random.uniform(0, RETRY_BACKOFF_SECONDS))
            if self.limited(resource):
                raise RateLimited('Rate limit hit')
            try:
                with _session() as session:
                    if query is None:
                        response = session.get(url, headers=request_headers, timeout=timeout, **kwargs)
                    else:
                        response = session.post(url, json={'query': query}, headers=request_headers, timeout=timeout)
            except requests.RequestException as exc:
                if attempt + 1 < attempts and isinstance(exc, RETRYABLE_ERRORS):
                    continue
                if isinstance(exc, requests.ReadTimeout):
                    raise TransientError('GitHub timed out') from exc
                if isinstance(exc, requests.Timeout):
                    raise GitHubError('GitHub timed out') from exc
                raise GitHubError('GitHub request failed') from exc

            if self._token and _rate_limited(response):
                self._cooldown(resource, response)
                raise RateLimited('Rate limit hit', response.status_code)
            if response.status_code not in TRANSIENT_STATUS_CODES or attempt + 1 == attempts:
                return response

    def get(self, path, *, timeout=10, attempts=1, **kwargs):
        resource = 'search' if path == 'search/issues' else 'core'
        return self._request(path, timeout=timeout, attempts=attempts, resource=resource, **kwargs)

    def get_json(self, path, **kwargs):
        return _json_object(self.get(path, **kwargs))

    def graphql(self, query, *, attempts=GRAPHQL_RETRY_ATTEMPTS):
        response = self._request('graphql', timeout=20, attempts=attempts, resource='graphql', query=query)
        payload = _json_object(response)
        errors = payload.get('errors') or []
        if not isinstance(errors, list) or not all(
            isinstance(error, dict) and isinstance(error.get('extensions') or {}, dict)
            and isinstance(error.get('path') or [], list) for error in errors
        ):
            raise GitHubError('Invalid GraphQL errors')
        for error in errors:
            code = error.get('type') or (error.get('extensions') or {}).get('code')
            if code == 'RATE_LIMITED' or 'rate limit' in str(error.get('message')).lower():
                self._cooldown('graphql', response)
                break
        if not isinstance(payload.get('data'), dict):
            if errors and payload.get('data') is None:
                payload['data'] = {}
            else:
                raise GitHubError('Invalid GraphQL response')
        return payload


def validate_token(token: str) -> str | None:
    """Return an error for a rejected or unverifiable candidate token."""
    api = GitHubTransport(token)
    try:
        response = api.get('user')
        if response.status_code == 403:
            response = api.get('rate_limit')
            expected = 'resources'
        else:
            expected = 'login'
        if response.status_code == 200 and not _json_object(response).get(expected):
            return 'Failed to validate token: Invalid GitHub response'
    except GitHubError as error:
        return f'Failed to validate token: {error}'
    if response.status_code == 401:
        return 'Invalid token: Bad credentials'
    if response.status_code != 200:
        return f'Failed to validate token: HTTP {response.status_code}'
    return None
