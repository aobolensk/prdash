from time import time
from unittest.mock import Mock, patch

import requests
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from dashboard.github_transport import GitHubError, GitHubTransport, RateLimited
from dashboard.guest_service import GITHUB_STACKS_API_VERSION, _request_public_api
from prdash.plugin_api import GITHUB_API_VERSION


class GitHubTransportTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    @override_settings(SOCIALACCOUNT_PROVIDERS={'github': {'APP': {'client_id': 'app', 'secret': 'secret'}}})
    @patch('requests.Session.send', autospec=True)
    def test_connections_reused_without_sharing_auth_cookies_or_headers(self, send):
        responses = iter([200, 401, 200, 200])
        sessions = []
        headers = []

        def respond(session, request, **kwargs):
            sessions.append(session)
            headers.append(request.headers)
            session.cookies.set('session', 'private')
            return Mock(status_code=next(responses))

        send.side_effect = respond
        GitHubTransport('first').get('user', headers={'If-None-Match': '"abc"'})
        _request_public_api('repos/org/project/stacks', api_version=GITHUB_STACKS_API_VERSION)
        GitHubTransport('second').get('user')

        self.assertEqual(len(set(sessions)), 1)
        self.assertEqual(headers[0]['Authorization'], 'Bearer first')
        self.assertTrue(headers[1]['Authorization'].startswith('Basic '))
        self.assertNotIn('Authorization', headers[2])
        self.assertEqual(headers[3]['Authorization'], 'Bearer second')
        for outgoing in headers[1:]:
            self.assertNotIn('Cookie', outgoing)
            self.assertNotIn('If-None-Match', outgoing)
        self.assertEqual(headers[2]['X-GitHub-Api-Version'], GITHUB_STACKS_API_VERSION)
        self.assertEqual(headers[3]['X-GitHub-Api-Version'], GITHUB_API_VERSION)

    @patch('requests.Session.get')
    def test_retry_after_applies_only_to_the_limited_resource_and_token(self, get):
        get.side_effect = [
            Mock(status_code=429, headers={'Retry-After': '120'}),
            Mock(status_code=200), Mock(status_code=200), Mock(status_code=200),
        ]
        now = time()
        with patch('django.core.cache.backends.locmem.time.time', side_effect=lambda: now):
            with self.assertRaises(RateLimited):
                GitHubTransport('first').get('search/issues', attempts=2)
            now += 90
            with self.assertRaises(RateLimited):
                GitHubTransport('first').get('search/issues')
            GitHubTransport('first').get('user')
            GitHubTransport('second').get('search/issues')
            now += 31
            GitHubTransport('first').get('search/issues')
        self.assertEqual(get.call_count, 4)

    @patch('requests.Session.get')
    def test_exhausted_quota_waits_until_reset(self, get):
        now = time()
        get.side_effect = [
            Mock(status_code=403, headers={'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': str(int(now) + 600)}),
            Mock(status_code=200),
        ]
        with patch('django.core.cache.backends.locmem.time.time', side_effect=lambda: now):
            with self.assertRaises(RateLimited):
                GitHubTransport('token').get('user')
            now += 590
            with self.assertRaises(RateLimited):
                GitHubTransport('token').get('user')
            now += 11
            GitHubTransport('token').get('user')
        self.assertEqual(get.call_count, 2)

    @patch('requests.Session.post')
    def test_graphql_rate_limit_preserves_partial_data_and_stops_further_calls(self, post):
        payload = {'data': {'r0': {'name': 'repo'}}, 'errors': [{'extensions': {'code': 'RATE_LIMITED'}}]}
        post.return_value = Mock(status_code=200, headers={}, json=lambda: payload)
        client = GitHubTransport('token')
        self.assertEqual(client.graphql('query')['data'], payload['data'])
        with self.assertRaises(RateLimited):
            client.graphql('query')
        post.assert_called_once()

    @patch('requests.Session.post')
    def test_malformed_graphql_responses_fail_without_retrying(self, post):
        for payload in (None, [], {}, {'data': []}, {'errors': ['invalid']}):
            with self.subTest(payload=payload):
                post.return_value = Mock(status_code=200, json=lambda: payload)
                with self.assertRaises(GitHubError):
                    GitHubTransport('token').graphql('query')
        self.assertEqual(post.call_count, 5)

    @patch('dashboard.github_transport.time.sleep')
    @patch('requests.Session.get')
    def test_retries_transient_search_failures_with_the_same_parameters(self, get, sleep):
        get.side_effect = [requests.ConnectionError(), Mock(status_code=200, json=lambda: {'items': []})]
        result = GitHubTransport('token').get_json('search/issues', attempts=2, params={'q': 'is:pr'})
        self.assertEqual(result, {'items': []})
        self.assertEqual(get.call_args_list[0], get.call_args_list[1])
        sleep.assert_called_once()
