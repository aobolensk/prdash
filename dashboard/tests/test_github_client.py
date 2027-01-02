import time
from datetime import datetime, timedelta, timezone as dt_timezone
from threading import Barrier
from unittest.mock import MagicMock, patch

import requests
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from dashboard.client import CIStatus, LinkedIssue, PullRequestInfo, ReviewStatus
from dashboard.github_client import (
    GRAPHQL_INT_MAX,
    GRAPHQL_PR_BATCH_SIZE,
    MENTIONED_ISSUE_LIMIT,
    GitHubClient,
    _is_hidden_check,
    _is_unresolved_reference,
    resolve_github_token,
)
from dashboard.github_transport import (
    GRAPHQL_RETRY_ATTEMPTS, RETRY_BACKOFF_SECONDS, GitHubError, GitHubTransport, summarize_response,
)
from dashboard.models import PersonalAccessToken


class GitHubClientCIStatusTests(TestCase):
    """Tests for GitHub CI status parsing."""

    def _client(self):
        return GitHubClient(user=None)

    def _pr_data(self, rollup_state, contexts):
        return {
            'number': 123,
            'commits': {
                'nodes': [
                    {
                        'commit': {
                            'statusCheckRollup': {
                                'state': rollup_state,
                                'contexts': contexts,
                            }
                        }
                    }
                ]
            },
        }

    def test_rollup_failure_overrides_truncated_green_context_page(self):
        """GitHub rollup state is authoritative for a truncated contexts page."""
        contexts = {
            'totalCount': 174,
            'nodes': (
                [{'conclusion': 'SUCCESS', 'status': 'COMPLETED'} for _ in range(98)]
                + [{'conclusion': 'SKIPPED', 'status': 'COMPLETED'} for _ in range(2)]
            ),
        }

        ci_status = self._client()._parse_ci_status_from_graphql(
            self._pr_data('FAILURE', contexts)
        )

        self.assertEqual(ci_status.state, 'failure')
        self.assertEqual(ci_status.passed_count, 98)
        self.assertEqual(ci_status.total_count, 174)

    def _check_run(self, conclusion, workflow_name, run_number, database_id=None, status='COMPLETED'):
        workflow_run = {
            'runNumber': run_number,
            'workflow': {'name': workflow_name},
        }
        if database_id is not None:
            workflow_run['databaseId'] = database_id
        return {
            'conclusion': conclusion,
            'status': status,
            'checkSuite': {
                'workflowRun': workflow_run,
            },
        }

    def test_superseded_workflow_run_is_ignored(self):
        """A failed run superseded by a passing re-run should not fail the PR."""
        contexts = {
            'totalCount': 4,
            'nodes': [
                # Old run of "CI" (run #1) failed and was cancelled...
                self._check_run('FAILURE', 'CI', 1),
                self._check_run('CANCELLED', 'CI', 1),
                # ...but the latest run (#2) of the same workflow passed.
                self._check_run('SUCCESS', 'CI', 2),
                self._check_run('SUCCESS', 'CI', 2),
            ],
        }

        ci_status = self._client()._parse_ci_status_from_graphql(
            # rollup.state is FAILURE because it aggregates the stale run
            self._pr_data('FAILURE', contexts)
        )

        self.assertEqual(ci_status.state, 'success')
        self.assertEqual(ci_status.passed_count, 2)
        self.assertEqual(ci_status.total_count, 2)

    def test_latest_workflow_run_failure_is_reported(self):
        """A genuine failure in the latest run must still be reported."""
        contexts = {
            'totalCount': 3,
            'nodes': [
                self._check_run('SUCCESS', 'CI', 1),
                self._check_run('SUCCESS', 'CI', 2),
                self._check_run('FAILURE', 'CI', 2),
            ],
        }

        ci_status = self._client()._parse_ci_status_from_graphql(
            self._pr_data('FAILURE', contexts)
        )

        self.assertEqual(ci_status.state, 'failure')

    def test_latest_failed_workflow_run_id_is_exposed(self):
        contexts = {
            'totalCount': 3,
            'nodes': [
                self._check_run('FAILURE', 'CI', 1, database_id=12),
                self._check_run('SUCCESS', 'CI', 2, database_id=13),
                self._check_run('TIMED_OUT', 'CI', 2, database_id=13),
            ],
        }

        ci_status = self._client()._parse_ci_status_from_graphql(
            self._pr_data('FAILURE', contexts)
        )

        self.assertEqual(ci_status.failed_workflow_run_ids, (13,))

    def test_action_required_conclusion_is_a_failure(self):
        """A latest-run check with a failing-but-uncommon conclusion fails the PR."""
        contexts = {
            'totalCount': 2,
            'nodes': [
                self._check_run('SUCCESS', 'CI', 1),
                self._check_run('ACTION_REQUIRED', 'CI', 1),
            ],
        }

        ci_status = self._client()._parse_ci_status_from_graphql(
            self._pr_data('FAILURE', contexts)
        )

        self.assertEqual(ci_status.state, 'failure')

    def test_rollup_success_is_preserved(self):
        contexts = {
            'totalCount': 2,
            'nodes': [
                {'conclusion': 'SUCCESS', 'status': 'COMPLETED'},
                {'state': 'SUCCESS'},
            ],
        }

        ci_status = self._client()._parse_ci_status_from_graphql(
            self._pr_data('SUCCESS', contexts)
        )

        self.assertEqual(ci_status.state, 'success')
        self.assertEqual(ci_status.passed_count, 2)
        self.assertEqual(ci_status.total_count, 2)
        self.assertFalse(ci_status.checks_hidden)

    def test_unreadable_check_runs_fall_back_to_rollup(self):
        contexts = {
            'totalCount': 3,
            'nodes': [None, None, {'state': 'SUCCESS'}],
        }

        ci_status = self._client()._parse_ci_status_from_graphql(
            self._pr_data('FAILURE', contexts)
        )

        self.assertEqual(ci_status.state, 'failure')
        self.assertEqual(ci_status.passed_count, 1)
        self.assertEqual(ci_status.total_count, 3)
        self.assertTrue(ci_status.checks_hidden)

    def test_unreadable_check_suites_are_flagged(self):
        pr_data = self._pr_data('SUCCESS', {'totalCount': 1, 'nodes': [{'state': 'SUCCESS'}]})
        pr_data['commits']['nodes'][0]['commit']['checkSuites'] = {'nodes': [None, {'status': 'COMPLETED'}]}

        ci_status = self._client()._parse_ci_status_from_graphql(pr_data)

        self.assertEqual(ci_status.state, 'success')
        self.assertTrue(ci_status.checks_hidden)

    def test_card_links_to_checks_when_all_are_hidden(self):
        from django.template.loader import render_to_string

        ci_status = self._client()._parse_ci_status_from_graphql(
            self._pr_data('SUCCESS', {'totalCount': 2, 'nodes': [None, None]})
        )
        now = timezone.now()
        pr = PullRequestInfo(
            number=1, title='PR', url='https://github.com/o/r/pull/1', repo_owner='o', repo_name='r',
            author='a', author_avatar='', created_at=now, updated_at=now, labels=[], ci_status=ci_status,
            review_status=ReviewStatus(state='not_reviewed'), draft=False, additions=1, deletions=1,
        )
        html = render_to_string('dashboard/partials/_pr_card.html', {'pr': pr, 'guest_mode': True})

        self.assertEqual((ci_status.state, ci_status.passed_count, ci_status.total_count), ('success', 0, 2))
        self.assertIn('<a href="https://github.com/o/r/pull/1/checks"', html)

    def test_hidden_check_error_matches_only_check_nodes(self):
        rollup_path = ['commits', 'nodes', 0, 'commit', 'statusCheckRollup', 'contexts', 'nodes', 2]
        suite_path = ['commits', 'nodes', 0, 'commit', 'checkSuites', 'nodes', 3]
        error = {'type': 'FORBIDDEN', 'path': ['r6', 'pullRequest', *rollup_path]}

        self.assertTrue(_is_hidden_check(error))
        self.assertTrue(_is_hidden_check({**error, 'path': ['repository', 'pr0', *rollup_path]}))
        self.assertTrue(_is_hidden_check({**error, 'path': ['r1', 'pullRequest', *suite_path]}))
        self.assertFalse(_is_hidden_check({**error, 'type': 'NOT_FOUND'}))
        self.assertFalse(_is_hidden_check({**error, 'path': ['r6', 'pullRequest']}))

    def test_unresolved_reference_error_matches_only_missing_item_or_repo(self):
        error = {'type': 'NOT_FOUND', 'path': ['d2', 'issueOrPullRequest']}

        self.assertTrue(_is_unresolved_reference(error))
        self.assertTrue(_is_unresolved_reference({**error, 'path': ['d0']}))
        self.assertFalse(_is_unresolved_reference({**error, 'type': 'FORBIDDEN'}))
        self.assertTrue(_is_unresolved_reference({'type': 'FORBIDDEN', 'path': ['m2', 'issueOrPullRequest']}))
        self.assertFalse(_is_unresolved_reference({**error, 'path': ['d2', 'issueOrPullRequest', 'state']}))


class GitHubClientTokenTests(TestCase):
    """Tests for GitHubClient token retrieval."""

    def setUp(self):
        self.user = User.objects.create_user(username='testuser', password='testpass')

    def test_get_token_prefers_pat(self):
        """Verify PAT takes priority over OAuth."""
        PersonalAccessToken.objects.create(user=self.user, token='pat_token')

        token = resolve_github_token(self.user)

        self.assertEqual(token, 'pat_token')

    @patch('requests.Session.get')
    def test_failed_username_lookup_only_retries_on_a_new_client(self, get):
        cache.delete(f'github_username:{self.user.id}')
        self.addCleanup(cache.clear)
        PersonalAccessToken.objects.create(user=self.user, token='pat_token')
        get.side_effect = [
            requests.Timeout(),
            MagicMock(status_code=200, json=lambda: {'login': 'alice'}),
        ]
        client = GitHubClient(self.user)
        self.assertIsNone(client.get_username())
        self.assertIsNone(client.get_username())
        get.assert_called_once()
        self.assertEqual(GitHubClient(self.user).get_username(), 'alice')
        self.assertEqual(GitHubClient(self.user).get_username(), 'alice')
        self.assertEqual(get.call_count, 2)

    @patch('requests.Session.post')
    @patch('requests.Session.get')
    def test_parallel_search_and_detail_workers_share_one_token_lookup(self, get, post):
        PersonalAccessToken.objects.create(user=self.user, token='pat_token')
        get.return_value = MagicMock(status_code=200)
        get.return_value.json.return_value = {'items': [{'number': i} for i in range(1, 21)]}
        post.return_value = MagicMock(status_code=200)
        post.return_value.json.return_value = {'data': {}}
        client = GitHubClient(self.user)

        with self.assertNumQueries(1):
            client.get_all_open_prs([('org', 'first'), ('org', 'second')])
        self.assertEqual(get.call_count, 2)
        self.assertEqual(post.call_count, 2)
        for call in get.call_args_list + post.call_args_list:
            self.assertEqual(call.kwargs['headers']['Authorization'], 'Bearer pat_token')
        for call in post.call_args_list:
            query = call.kwargs['json']['query']
            self.assertEqual(query.count('fragment Details on PullRequest'), 1)
            self.assertLessEqual(query.count('repository(owner:'), 2)

    @patch('requests.Session.get')
    def test_validate_repo_and_username_use_the_same_credentials(self, get):
        PersonalAccessToken.objects.create(user=self.user, token='pat_token')
        get.side_effect = [
            MagicMock(status_code=200, json=lambda: {'full_name': 'Org/Repo'}),
            MagicMock(status_code=200, json=lambda: {'login': 'alice'}),
        ]
        client = GitHubClient(self.user)
        with self.assertNumQueries(1):
            self.assertEqual(client.validate_repo('org', 'repo'), (True, 'Found: Org/Repo'))
            self.assertEqual(client._get_username_from_api(), 'alice')
        self.assertEqual([call.args[0] for call in get.call_args_list], [
            'https://api.github.com/repos/org/repo', 'https://api.github.com/user',
        ])

    @patch('allauth.socialaccount.models.SocialToken')
    def test_get_token_falls_back_to_oauth(self, mock_social_token):
        """Verify OAuth used when no PAT."""
        mock_token = MagicMock()
        mock_token.token = 'oauth_token'
        mock_social_token.objects.filter.return_value.first.return_value = mock_token

        token = resolve_github_token(self.user)

        self.assertEqual(token, 'oauth_token')

    @patch('allauth.socialaccount.models.SocialToken')
    def test_get_token_returns_none_without_oauth_token(self, mock_social_token):
        mock_social_token.objects.filter.return_value.first.return_value = None

        token = resolve_github_token(self.user)

        self.assertIsNone(token)


class GitHubClientErrorHandlingTests(TestCase):
    """Tests for GitHubClient error handling."""

    def setUp(self):
        self.user = User.objects.create_user(username='testuser', password='testpass')
        self.client = GitHubClient(self.user)
        self.client._api = GitHubTransport('token')
        self.addCleanup(cache.clear)

    @patch('requests.Session.get')
    def test_handle_api_error_rate_limit(self, get):
        get.return_value = MagicMock(status_code=403, headers={'X-RateLimit-Remaining': '0'})

        self.client._search_prs('query', 'owner', 'repo')
        self.assertIn('owner/repo', self.client.warnings[0])

    @patch('requests.Session.get')
    def test_handle_api_error_404(self, get):
        get.return_value = MagicMock(status_code=404)
        self.client._search_prs('query', 'owner', 'repo')
        self.assertIn('Repository not found', self.client.errors[0])

    def test_grouped_errors_formatting(self):
        """Verify error grouping."""
        self.client._add_error('Access denied', 'org/repo1')
        self.client._add_error('Access denied', 'org/repo2')

        errors = self.client.errors
        self.assertEqual(len(errors), 1)
        self.assertIn('org/repo1', errors[0])
        self.assertIn('org/repo2', errors[0])

    @patch('requests.Session.get')
    def test_is_rate_limit_error_403(self, get):
        get.return_value = MagicMock(status_code=403, headers={})
        get.return_value.json.return_value = {'message': 'API rate limit exceeded'}

        self.client._search_prs('query', 'owner', 'repo')
        self.client._search_prs('query', 'owner', 'other')
        self.assertEqual(get.call_count, 1)
        self.assertEqual(self.client.warnings, ['Rate limit hit. Not loaded: owner/other, owner/repo'])

    @patch('dashboard.github_transport.time.sleep')
    @patch('requests.Session.post')
    def test_post_graphql_retries_truncated_response(self, mock_post, mock_sleep):
        response = MagicMock(status_code=200)
        response.json.return_value = {'data': {'viewer': {'login': 'testuser'}}}
        mock_post.side_effect = [
            requests.exceptions.ChunkedEncodingError('Response ended prematurely'),
            response,
        ]

        data = self.client._post_graphql('query { viewer { login } }')

        self.assertEqual(data, {'data': {'viewer': {'login': 'testuser'}}})
        self.assertEqual(mock_post.call_count, 2)
        mock_sleep.assert_called_once()
        delay = mock_sleep.call_args[0][0]
        self.assertGreaterEqual(delay, RETRY_BACKOFF_SECONDS)
        self.assertLess(delay, 2 * RETRY_BACKOFF_SECONDS)

    @patch('dashboard.github_transport.time.sleep')
    @patch('requests.Session.post')
    def test_fetch_prs_batch_graphql_splits_on_exhausted_retries(self, mock_post, mock_sleep):
        """A batch that keeps failing is split in half and retried, instead of dropping all PRs."""
        ok_response = MagicMock(status_code=200)
        ok_response.json.return_value = {
            'data': {'r0': {'pr0': {'number': 1, 'title': 'ok'}}},
        }
        transient_response = MagicMock(status_code=502)
        transient_response.text = 'bad gateway'
        transient_response.headers = {}
        # Whole batch of 2 fails every attempt; each half-batch of 1 succeeds immediately.
        mock_post.side_effect = [transient_response] * GRAPHQL_RETRY_ATTEMPTS + [ok_response, ok_response]

        with patch.object(self.client, '_parse_pr_from_graphql', side_effect=lambda data, o, n: data):
            with patch.object(self.client, '_resolve_body_references'):
                result = self.client._fetch_multi_repo_prs({('owner', 'repo'): [1, 2]})

        self.assertEqual(len(result), 2)
        self.assertEqual(self.client.warnings, [])

    @patch('dashboard.github_transport.time.sleep')
    @patch('requests.Session.post')
    def test_fetch_pr_batch_multi_repo_splits_on_exhausted_retries(self, mock_post, mock_sleep):
        """A multi-repo batch that keeps failing is split in half and retried."""
        ok_response = MagicMock(status_code=200)
        ok_response.json.return_value = {
            'data': {'r0': {'pr0': {'number': 1, 'title': 'ok'}}},
        }
        transient_response = MagicMock(status_code=504)
        transient_response.text = 'gateway timeout'
        transient_response.headers = {}
        mock_post.side_effect = [transient_response] * GRAPHQL_RETRY_ATTEMPTS + [ok_response, ok_response]

        with patch.object(self.client, '_parse_pr_from_graphql', side_effect=lambda data, o, n: data):
            result = self.client._fetch_pr_batch_multi_repo([
                ('owner', 'repo1', 1),
                ('owner', 'repo2', 2),
            ])

        self.assertEqual(len(result), 2)

    @patch('requests.Session.post')
    def test_grouped_query_maps_each_pull_request_to_its_repository(self, post):
        def pr(number):
            return {
                'number': number, 'title': 'test', 'url': 'https://github.com/',
                'author': {'login': 'alice', 'avatarUrl': ''},
                'createdAt': '2026-01-01T10:00:00Z', 'updatedAt': '2026-01-01T10:00:00Z',
            }

        post.return_value = MagicMock(status_code=200)
        post.return_value.json.return_value = {'data': {
            'r1': {'pr1': pr(1)}, 'r0': {'pr2': pr(2), 'pr0': pr(1)},
        }}
        result = self.client._fetch_pr_batch_multi_repo([('o', 'a', 1), ('o', 'b', 1), ('o', 'a', 2)])
        self.assertEqual([(pr.repo_name, pr.number) for pr in result], [('a', 1), ('b', 1), ('a', 2)])
        query = post.call_args.kwargs['json']['query']
        self.assertEqual(query.count('repository('), 2)
        self.assertEqual(query.count('pullRequest('), 3)
        self.assertEqual(self.client.warnings, [])

    @patch('requests.Session.post')
    def test_permanent_failures_never_split_batches(self, post):
        for status in (401, 403, 422, 429):
            with self.subTest(status=status):
                post.reset_mock()
                post.return_value = MagicMock(status_code=status, headers={}, json=lambda: {'message': 'denied'})
                result = self.client._fetch_multi_repo_prs({('org', 'repo'): [1, 2, 3]})
                self.assertEqual(result, [])
                post.assert_called_once()
        self.assertTrue(self.client.errors)
        self.assertTrue(self.client.warnings)

    @patch('dashboard.github_transport.time.sleep')
    @patch('requests.Session.post')
    def test_outage_cannot_repeatedly_subdivide_batches(self, post, sleep):
        post.return_value = MagicMock(status_code=504)
        result = self.client._fetch_multi_repo_prs({('org', 'repo'): list(range(1, 26))})
        self.assertEqual(result, [])
        self.assertEqual(post.call_count, GRAPHQL_RETRY_ATTEMPTS + 2)
        self.assertEqual(len(self.client.warnings), 1)

    @patch('requests.Session.post')
    def test_repeated_review_cursor_stops_without_appending_duplicate_reviews(self, post):
        reviews = {'nodes': [{'state': 'APPROVED'}], 'pageInfo': {'hasNextPage': True, 'endCursor': 'same'}}
        post.return_value = MagicMock(status_code=200)
        post.return_value.json.return_value = {'data': {'p0': {'pullRequest': {'reviews': reviews}}}}
        self.client._paginate_pr_review_connections_batch([({'number': 1, 'reviews': reviews}, 'org', 'repo')])
        post.assert_called_once()
        self.assertEqual(len(reviews['nodes']), 1)
        self.assertTrue(self.client.warnings)


class GitHubClientCIStatusParsingTests(TestCase):
    """Additional tests for CI status parsing."""

    def _client(self):
        return GitHubClient(user=None)

    def _pr_data(self, rollup_state, contexts, check_suites=None):
        return {
            'number': 123,
            'commits': {
                'nodes': [
                    {
                        'commit': {
                            'statusCheckRollup': None if rollup_state is None else {
                                'state': rollup_state,
                                'contexts': contexts,
                            },
                            'checkSuites': check_suites or {'nodes': []},
                        }
                    }
                ]
            },
        }

    def test_parse_ci_status_pending(self):
        """Verify pending state detection."""
        contexts = {
            'totalCount': 2,
            'nodes': [
                {'conclusion': 'SUCCESS', 'status': 'COMPLETED'},
                {'conclusion': None, 'status': 'IN_PROGRESS'},
            ],
        }

        ci_status = self._client()._parse_ci_status_from_graphql(
            self._pr_data('PENDING', contexts)
        )

        self.assertEqual(ci_status.state, 'pending')

    def test_parse_ci_status_pending_approval(self):
        """Verify pending approval detection."""
        contexts = {
            'totalCount': 2,
            'nodes': [
                {'conclusion': 'SUCCESS', 'status': 'COMPLETED'},
                {'conclusion': 'SUCCESS', 'status': 'COMPLETED'},
            ],
        }
        check_suites = {
            'nodes': [
                {
                    'status': 'COMPLETED',
                    'conclusion': 'ACTION_REQUIRED',
                },
            ],
        }

        ci_status = self._client()._parse_ci_status_from_graphql(
            self._pr_data('SUCCESS', contexts, check_suites)
        )

        self.assertEqual(ci_status.state, 'success')
        self.assertTrue(ci_status.pending_approval)

    def test_parse_ci_status_pending_approval_without_rollup(self):
        check_suites = {'nodes': [{'status': 'COMPLETED', 'conclusion': 'ACTION_REQUIRED'}]}

        ci_status = self._client()._parse_ci_status_from_graphql(
            self._pr_data(None, None, check_suites)
        )

        self.assertEqual(ci_status, CIStatus(state='pending', pending_approval=True))

    def test_parse_ci_status_all_skipped(self):
        """Verify all skipped = success."""
        contexts = {
            'totalCount': 3,
            'nodes': [
                {'conclusion': 'SKIPPED', 'status': 'COMPLETED'},
                {'conclusion': 'SKIPPED', 'status': 'COMPLETED'},
                {'conclusion': 'NEUTRAL', 'status': 'COMPLETED'},
            ],
        }

        ci_status = self._client()._parse_ci_status_from_graphql(
            self._pr_data('SUCCESS', contexts)
        )

        self.assertEqual(ci_status.state, 'success')

    def test_parse_ci_status_no_contexts(self):
        """Verify empty contexts handling."""
        ci_status = self._client()._parse_ci_status_from_graphql({
            'number': 123,
            'commits': {'nodes': []},
        })

        self.assertEqual(ci_status.state, 'unknown')


class GitHubClientReviewStatusParsingTests(TestCase):
    """Tests for review status parsing."""

    def _client(self):
        return GitHubClient(user=None)

    def test_parse_review_status_approved(self):
        """Verify approval detection."""
        pr_data = {
            'reviews': {
                'nodes': [
                    {'author': {'login': 'reviewer1'}, 'state': 'APPROVED', 'submittedAt': '2024-01-01T10:00:00Z'},
                ]
            },
            'comments': {'totalCount': 0},
            'reviewThreads': {'totalCount': 0},
        }

        status = self._client()._parse_review_status_from_graphql(pr_data)

        self.assertEqual(status.state, 'approved')
        self.assertEqual(status.approval_count, 1)

    def test_parse_review_status_changes_requested(self):
        """Verify changes_requested."""
        pr_data = {
            'reviews': {
                'nodes': [{
                    'author': {'login': 'reviewer1'},
                    'state': 'CHANGES_REQUESTED',
                    'submittedAt': '2024-01-01T10:00:00Z',
                }]
            },
            'comments': {'totalCount': 0},
            'reviewThreads': {'totalCount': 0},
        }

        status = self._client()._parse_review_status_from_graphql(pr_data)

        self.assertEqual(status.state, 'changes_requested')

    def test_parse_review_status_commented_doesnt_override(self):
        """Verify COMMENTED doesn't override APPROVED."""
        pr_data = {
            'reviews': {
                'nodes': [
                    {'author': {'login': 'reviewer1'}, 'state': 'APPROVED', 'submittedAt': '2024-01-01T10:00:00Z'},
                    {'author': {'login': 'reviewer1'}, 'state': 'COMMENTED', 'submittedAt': '2024-01-01T12:00:00Z'},
                ]
            },
            'comments': {'totalCount': 0},
            'reviewThreads': {'totalCount': 0},
        }

        status = self._client()._parse_review_status_from_graphql(pr_data)

        self.assertEqual(status.state, 'approved')
        self.assertEqual(status.approval_count, 1)

    def test_parse_review_latest_per_user(self):
        """Verify latest review per user."""
        pr_data = {
            'reviews': {
                'nodes': [
                    {
                        'author': {'login': 'reviewer1'},
                        'state': 'CHANGES_REQUESTED',
                        'submittedAt': '2024-01-01T10:00:00Z',
                    },
                    {
                        'author': {'login': 'reviewer1'},
                        'state': 'APPROVED',
                        'submittedAt': '2024-01-01T12:00:00Z',
                    },
                ]
            },
            'comments': {'totalCount': 0},
            'reviewThreads': {'totalCount': 0},
        }

        status = self._client()._parse_review_status_from_graphql(pr_data)

        self.assertEqual(status.state, 'approved')


class GitHubClientReviewPaginationTests(TestCase):
    """Tests that review connections are not truncated at the first page."""

    @staticmethod
    def _review(login, state, submitted_at):
        return {
            'author': {'login': login},
            'state': state,
            'submittedAt': submitted_at,
        }

    @patch.object(GitHubClient, '_post_graphql')
    def test_pr_review_and_thread_connections_are_paginated(self, mock_post_graphql):
        client = GitHubClient(user=None)
        pr_data = {
            'number': 42,
            'reviews': {
                'nodes': [self._review('reviewer1', 'APPROVED', '2024-01-01T10:00:00Z')],
                'pageInfo': {'hasNextPage': True, 'endCursor': 'review_cursor_1'},
            },
            'comments': {'totalCount': 2},
            'reviewThreads': {
                'nodes': [{'comments': {'totalCount': 3}}],
                'pageInfo': {'hasNextPage': True, 'endCursor': 'thread_cursor_1'},
            },
        }
        mock_post_graphql.side_effect = [
            {
                'data': {
                    'p0': {
                        'pullRequest': {
                            'reviews': {
                                'nodes': [self._review(
                                    'reviewer2', 'CHANGES_REQUESTED', '2024-01-01T11:00:00Z'
                                )],
                                'pageInfo': {'hasNextPage': False, 'endCursor': None},
                            },
                            'reviewThreads': {
                                'nodes': [{'comments': {'totalCount': 4}}],
                                'pageInfo': {'hasNextPage': False, 'endCursor': None},
                            },
                        }
                    }
                }
            },
        ]

        client._paginate_pr_review_connections_batch([(pr_data, 'owner', 'repo')])
        status = client._parse_review_status_from_graphql(pr_data)

        self.assertEqual(status.state, 'changes_requested')
        self.assertEqual(status.comment_count, 9)
        query = mock_post_graphql.call_args.args[0]
        self.assertIn('after: "review_cursor_1"', query)
        self.assertIn('after: "thread_cursor_1"', query)

    @patch.object(GitHubClient, '_post_graphql')
    def test_overflow_pages_are_batched_across_prs(self, mock_post_graphql):
        client = GitHubClient(user=None)
        client._api = GitHubTransport('token')
        pr_nodes = [
            {
                'number': 41,
                'reviews': {
                    'nodes': [self._review('reviewer1', 'APPROVED', '2024-01-01T10:00:00Z')],
                    'pageInfo': {'hasNextPage': True, 'endCursor': 'review_cursor_41'},
                },
                'comments': {'totalCount': 2},
                'reviewThreads': {
                    'nodes': [{'comments': {'totalCount': 3}}],
                    'pageInfo': {'hasNextPage': True, 'endCursor': 'thread_cursor_41'},
                },
            },
            {
                'number': 42,
                'reviews': {
                    'nodes': [self._review('reviewer3', 'COMMENTED', '2024-01-01T10:00:00Z')],
                    'pageInfo': {'hasNextPage': True, 'endCursor': 'review_cursor_42'},
                },
                'comments': {'totalCount': 5},
                'reviewThreads': {
                    'nodes': [{'comments': {'totalCount': 6}}],
                    'pageInfo': {'hasNextPage': True, 'endCursor': 'thread_cursor_42'},
                },
            },
        ]
        overflow_response = {
            'data': {
                'p0': {
                    'pullRequest': {
                        'reviews': {
                            'nodes': [self._review('reviewer2', 'CHANGES_REQUESTED', '2024-01-01T11:00:00Z')],
                            'pageInfo': {'hasNextPage': False, 'endCursor': None},
                        },
                        'reviewThreads': {
                            'nodes': [{'comments': {'totalCount': 4}}],
                            'pageInfo': {'hasNextPage': False, 'endCursor': None},
                        },
                    }
                },
                'p1': {
                    'pullRequest': {
                        'reviews': {
                            'nodes': [self._review('reviewer4', 'APPROVED', '2024-01-01T11:00:00Z')],
                            'pageInfo': {'hasNextPage': False, 'endCursor': None},
                        },
                        'reviewThreads': {
                            'nodes': [{'comments': {'totalCount': 7}}],
                            'pageInfo': {'hasNextPage': False, 'endCursor': None},
                        },
                    }
                },
            }
        }
        mock_post_graphql.side_effect = [
            {
                'data': {
                    'r0': {'pr0': pr_nodes[0], 'pr1': pr_nodes[1]},
                }
            },
            overflow_response,
        ]

        with patch.object(client, '_parse_pr_from_graphql', side_effect=lambda data, owner, name: data), \
                patch.object(client, '_resolve_body_references'):
            results = client._fetch_multi_repo_prs({('owner', 'repo'): [41, 42]})

        self.assertEqual(len(results), 2)
        self.assertEqual(mock_post_graphql.call_count, 2)
        query = mock_post_graphql.call_args_list[1].args[0]
        for cursor in (
            'review_cursor_41', 'thread_cursor_41', 'review_cursor_42', 'thread_cursor_42'
        ):
            self.assertIn(f'after: "{cursor}"', query)
        first_status = client._parse_review_status_from_graphql(results[0])
        second_status = client._parse_review_status_from_graphql(results[1])
        self.assertEqual(len(results[0]['reviews']['nodes']), 2)
        self.assertEqual(len(results[1]['reviews']['nodes']), 2)
        self.assertEqual(first_status.comment_count, 9)
        self.assertEqual(second_status.comment_count, 18)
        self.assertEqual(first_status.state, 'changes_requested')
        self.assertEqual(second_status.state, 'approved')

    @patch.object(GitHubClient, '_post_graphql')
    def test_review_stats_include_reviews_after_first_page(self, mock_post_graphql):
        client = GitHubClient(user=None)
        client._api = GitHubTransport('token')

        def response_for_query(query, **kwargs):
            if 'reviewed-by:testuser' in query:
                nodes = []
            elif 'pullRequest(number: 1)' in query:
                return {
                    'data': {
                        'p0': {
                            'pullRequest': {
                                'reviews': {
                                    'nodes': [self._review(
                                        'reviewer2', 'APPROVED', '2024-01-01T02:00:00Z'
                                    )],
                                    'pageInfo': {'hasNextPage': False, 'endCursor': None},
                                },
                            }
                        }
                    }
                }
            else:
                nodes = [{
                    'number': 1,
                    'repository': {'nameWithOwner': 'owner/repo'},
                    'createdAt': '2024-01-01T00:00:00Z',
                    'reviews': {
                        'nodes': [self._review(
                            'reviewer1', 'COMMENTED', '2024-01-01T01:00:00Z'
                        )],
                        'pageInfo': {'hasNextPage': True, 'endCursor': 'stats_cursor'},
                    },
                }]
            return {
                'data': {
                    'search': {
                        'nodes': nodes,
                        'issueCount': len(nodes),
                        'pageInfo': {'hasNextPage': False, 'endCursor': None},
                    }
                }
            }

        mock_post_graphql.side_effect = response_for_query

        stats = client.get_reviews_for_stats([('owner', 'repo')], 'testuser', days=-1)

        self.assertEqual(stats['reviews_received'], 2)
        self.assertEqual(
            {reviewer['username'] for reviewer in stats['top_reviewed_by']},
            {'reviewer1', 'reviewer2'},
        )
        pagination_call = next(
            call for call in mock_post_graphql.call_args_list
            if 'pullRequest(number: 1)' in call.args[0]
        )
        self.assertIn('after: "stats_cursor"', pagination_call.args[0])


class GitHubClientStatsTests(TestCase):
    def setUp(self):
        self.github = GitHubClient(user=None)
        self.github._api = GitHubTransport('token')
        self.github.get_username = MagicMock(return_value='dev')
        self.repos = [('org', 'lib'), ('org', 'app')]
        self.cutoff = (timezone.now() - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)

    @staticmethod
    def _page(nodes, total=None, cursor=None):
        return {'data': {'search': {
            'nodes': nodes,
            'issueCount': len(nodes) if total is None else total,
            'pageInfo': {'hasNextPage': bool(cursor), 'endCursor': cursor},
        }}}

    def _pr(self, number, days=0, **extra):
        return {
            'number': number, 'repository': {'nameWithOwner': 'ORG/lib'},
            'createdAt': (self.cutoff + timedelta(days=days)).isoformat(),
            'updatedAt': self.cutoff.isoformat(), 'title': 'PR', 'url': 'https://github.com/org/lib/pull/1',
            'state': 'CLOSED', 'mergedAt': None, 'additions': 5, 'deletions': 2, **extra,
        }

    @patch.object(GitHubClient, '_post_graphql')
    def test_stats_searches_run_concurrently_across_repos_without_card_fetches(self, post):
        both = Barrier(2, timeout=3)

        def search(query, **kwargs):
            both.wait()
            self.assertIn('repo:org/lib repo:org/app', query)
            self.assertNotIn('reviewThreads', query)
            self.assertNotIn('reviews(', query)
            self.assertNotIn('body', query)
            if 'is:open' in query:
                self.assertIn('statusCheckRollup', query)
                commits = {'nodes': [{'commit': {'statusCheckRollup': {'state': 'FAILURE'}}}]}
                return self._page([self._pr(1, -60, state='OPEN', title='Old', url='url', commits=commits)])
            self.assertIn(f'is:closed closed:>={self.cutoff.date()}', query)
            self.assertNotIn('commits', query)
            return self._page([
                self._pr(2, -60, state='MERGED', mergedAt=self.cutoff.isoformat()),
                self._pr(3), self._pr(4, -10),
            ])

        post.side_effect = search
        prs = self.github.get_prs_for_stats(self.repos, 7)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(len(prs), 3)
        open_pr, = [pr for pr in prs if pr['is_open']]
        self.assertEqual(open_pr['ci_status'], 'failure')
        self.assertEqual(open_pr['repo_owner'], 'org')
        self.assertEqual([pr['merged_at'] for pr in prs if not pr['is_open']], [self.cutoff, None])

    @patch.object(GitHubClient, '_post_graphql')
    def test_stats_reconcile_prs_that_change_state_during_search(self, post):
        commits = {'nodes': [{'commit': {'statusCheckRollup': {'state': 'FAILURE'}}}]}
        later = (self.cutoff + timedelta(seconds=1)).isoformat()

        def search(query, **kwargs):
            if 'is:open' in query:
                return self._page([self._pr(1, state='OPEN', commits=commits), self._pr(3, state='OPEN')])
            return self._page([
                self._pr(1, state='OPEN'), self._pr(2, state='OPEN'), self._pr(3, updatedAt=later),
            ])

        post.side_effect = search
        prs = self.github.get_prs_for_stats(self.repos, 7)
        self.assertEqual(len(prs), 3)
        self.assertEqual([pr['ci_status'] for pr in prs if pr['is_open']], ['failure', 'unknown'])

    @patch.object(GitHubClient, '_post_graphql')
    def test_stats_do_not_stop_at_merged_list_limit(self, post):
        def search(query, **kwargs):
            if 'is:open' in query:
                return self._page([])
            start = 200 if 'after: "200"' in query else 100 if 'after: "100"' in query else 0
            prs = [self._pr(i, state='MERGED', mergedAt=self.cutoff.isoformat())
                   for i in range(start, min(start + 100, 201))]
            return self._page(prs, 201, str(start + 100) if start < 200 else None)

        post.side_effect = search
        self.assertEqual(len(self.github.get_prs_for_stats(self.repos)), 201)

    @patch('dashboard.github_client.MAX_SEARCH_RESULTS', 2)
    @patch.object(GitHubClient, '_post_graphql')
    def test_stats_continue_past_search_limit_without_counting_ties_twice(self, post):
        newest = self._pr(1, 2)
        middle = self._pr(2, 1)
        oldest = self._pr(3)
        pages = iter([
            self._page([newest], 3, 'next'),
            self._page([middle], 3),
            self._page([middle, oldest]),
        ])

        def search(query, **kwargs):
            return self._page([]) if 'is:open' in query else next(pages)

        post.side_effect = search
        prs = self.github.get_prs_for_stats(self.repos, -1)
        self.assertEqual(len(prs), 3)
        queries = [call.args[0] for call in post.call_args_list if 'is:closed' in call.args[0]]
        self.assertIn('after: "next"', queries[1])
        self.assertIn(f"created:<={middle['createdAt']}", queries[2])

    @patch.object(GitHubClient, '_post_graphql')
    def test_stats_count_submitted_reviews_in_window_once_per_reviewer_and_pr(self, post):
        def reviewed(number, author, *reviews):
            return self._pr(number, -2, author={'login': author}, reviews={
                'pageInfo': {'hasNextPage': False},
                'nodes': [{'author': {'login': login}, 'submittedAt': when} for login, when in reviews],
            })

        today = self.cutoff.isoformat()
        old = (self.cutoff - timedelta(seconds=1)).isoformat()

        def search(query, **kwargs):
            self.assertIn(f'updated:>={self.cutoff.date()}', query)
            self.assertIn('repo:org/lib repo:org/app', query)
            self.assertIn('submittedAt', query)
            if 'reviewed-by:dev' in query:
                return self._page([
                    reviewed(1, 'Sam', ('Dev', old), ('dev', today), ('Dev', today)),
                    reviewed(2, 'Lee', ('dev', old), ('dev', None), ('Sam', today)),
                    reviewed(3, 'DEV', ('dev', today)),
                ])
            pending = reviewed(6, 'dev', ('Pat', today))
            pending['reviews']['nodes'][0]['state'] = 'PENDING'
            return self._page([
                reviewed(4, 'dev', ('Sam', old), ('Lee', today), ('Lee', today), ('dev', today)),
                reviewed(5, 'dev', ('lee', today), ('Sam', None)),
                pending,
            ])

        post.side_effect = search
        stats = self.github.get_reviews_for_stats(self.repos, 'dev', 7)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(stats['reviews_given'], 1)
        self.assertEqual(stats['reviews_received'], 2)
        self.assertEqual(stats['top_reviewers'][0]['username'], 'Sam')
        self.assertEqual(stats['top_reviewed_by'][0]['count'], 2)
        self.assertEqual(stats['turnaround_count'], 1)
        self.assertEqual(stats['avg_turnaround_hours'], 48)

    @patch.object(GitHubClient, '_post_graphql')
    def test_incomplete_search_is_not_a_zero_count(self, post):
        for result in (None, self._page([], 10), {'data': {}, 'errors': [{'message': 'failed'}]}):
            with self.subTest(result=result), self.assertRaises(GitHubError):
                post.return_value = result
                self.github.get_reviews_for_stats(self.repos, 'dev')

    @patch.object(GitHubClient, '_post_graphql')
    def test_stats_reject_review_continuation_without_cursor(self, post):
        pr = self._pr(1, reviews={'nodes': [], 'pageInfo': {'hasNextPage': True, 'endCursor': 'next'}})

        def search(query, **kwargs):
            if 'pullRequest(number: 1)' in query:
                reviews = {'nodes': [], 'pageInfo': {'hasNextPage': True, 'endCursor': None}}
                return {'data': {'p0': {'pullRequest': {'reviews': reviews}}}}
            return self._page([] if 'reviewed-by:dev' in query else [pr])

        post.side_effect = search
        with self.assertRaisesMessage(GitHubError, 'incomplete review page'):
            self.github.get_reviews_for_stats(self.repos, 'dev')


class GitHubClientReviewStateFilterTests(TestCase):
    """Tests for filtering PRs by a user's review state."""

    def _review_requests(self, prs, **options):
        client = GitHubClient(user=None)
        client.get_username = MagicMock(return_value='reviewer')
        client._search_prs_consolidated = MagicMock(return_value={('owner', 'repo'): [pr.number for pr in prs]})
        client._fetch_multi_repo_prs = MagicMock(return_value=prs)
        return client.get_all_review_requests([('owner', 'repo')], **options)

    def _pr(self, number, review_states):
        now = timezone.now()
        return PullRequestInfo(
            number=number,
            title=f'PR {number}',
            url=f'https://github.com/owner/repo/pull/{number}',
            repo_owner='owner',
            repo_name='repo',
            author='author',
            author_avatar='',
            created_at=now,
            updated_at=now,
            labels=[],
            ci_status=CIStatus(state='success'),
            review_status=ReviewStatus(state='approved', review_states=review_states),
            draft=False,
            additions=1,
            deletions=1,
        )

    @patch.object(GitHubClient, '_post_graphql')
    def test_filter_prs_approved_by_user_uses_cached_review_states(self, mock_post_graphql):
        """Verify filtering by approval doesn't issue a GraphQL request."""
        prs = [
            self._pr(1, {'reviewer': 'APPROVED'}),
            self._pr(2, {'reviewer': 'CHANGES_REQUESTED'}),
        ]

        result = self._review_requests(prs, approved_by_me=True)

        self.assertEqual([pr.number for pr in result], [1])
        mock_post_graphql.assert_not_called()

    @patch.object(GitHubClient, '_post_graphql')
    def test_filter_prs_reviewed_not_approved_by_user_excludes_approved(self, mock_post_graphql):
        """Verify the not-approved filter excludes approvers but keeps other review states."""
        prs = [
            self._pr(1, {'reviewer': 'APPROVED'}),
            self._pr(2, {'reviewer': 'CHANGES_REQUESTED'}),
            self._pr(3, {'reviewer': 'COMMENTED'}),
            self._pr(4, {'someone_else': 'APPROVED'}),
        ]

        result = self._review_requests(prs, reviewed_by_me=True)

        self.assertEqual([pr.number for pr in result], [3, 2])
        mock_post_graphql.assert_not_called()


class GitHubClientResponseSummarizationTests(TestCase):
    """Tests for response summarization."""

    def test_summarize_response_json_error(self):
        """Verify JSON error extraction."""
        response = MagicMock()
        response.json.return_value = {'message': 'Bad credentials'}

        summary = summarize_response(response)

        self.assertEqual(summary, 'Bad credentials')

    def test_summarize_response_html_page(self):
        """Verify HTML error page handling."""
        response = MagicMock()
        response.json.side_effect = ValueError('Not JSON')
        response.text = '<html><body>Error</body></html>'
        response.headers = {'Content-Type': 'text/html'}

        summary = summarize_response(response)

        self.assertEqual(summary, 'HTML error page omitted')

    def test_summarize_response_empty(self):
        """Verify empty response handling."""
        response = MagicMock()
        response.json.side_effect = ValueError('Not JSON')
        response.text = ''
        response.headers = {}

        summary = summarize_response(response)

        self.assertEqual(summary, 'empty response body')


class GitHubClientConsolidatedSearchTests(TestCase):
    """Verify multi-repo fetchers issue one search call per query, not one per repo."""

    def setUp(self):
        self.client = GitHubClient(user=None)
        self.repos = [('org', 'repo1'), ('org', 'repo2'), ('org', 'repo3')]
        self.client._api = GitHubTransport('token')
        self.client.get_username = MagicMock(return_value='testuser')

    @staticmethod
    def _empty_search_response():
        response = MagicMock(status_code=200)
        response.json.return_value = {'items': []}
        return response

    @patch.object(GitHubClient, '_search_prs_consolidated')
    @patch.object(GitHubClient, '_fetch_multi_repo_prs')
    def test_authored_prs_sort_by_update_or_merge_time(self, fetch, search):
        now = timezone.now()
        earlier = now - timedelta(days=1)
        first = MagicMock(number=1, updated_at=now, merged_at=earlier)
        second = MagicMock(number=2, updated_at=earlier, merged_at=now)
        fetch.side_effect = [[second, first], [first, second]]

        self.assertEqual(self.client.get_all_user_prs(self.repos), [first, second])
        self.assertEqual(self.client.get_all_merged_prs(self.repos, author='alice'), [second, first])
        self.assertEqual([call.args[0] for call in search.call_args_list], [
            'is:pr is:open author:testuser', 'is:pr is:merged author:alice',
        ])

    @patch('requests.Session.get')
    def test_get_all_merged_prs_issues_one_search_call(self, mock_get):
        mock_get.return_value = self._empty_search_response()

        result = self.client.get_all_merged_prs(self.repos, author='testuser')

        self.assertEqual(result, [])
        self.assertEqual(mock_get.call_count, 1)

    @patch('requests.Session.get')
    def test_get_all_assigned_prs_issues_one_search_call(self, mock_get):
        mock_get.return_value = self._empty_search_response()

        result = self.client.get_all_assigned_prs(self.repos)

        self.assertEqual(result, [])
        self.assertEqual(mock_get.call_count, 1)

    @patch('requests.Session.get')
    def test_get_all_review_requests_issues_one_search_call(self, mock_get):
        mock_get.return_value = self._empty_search_response()

        result = self.client.get_all_review_requests(self.repos)

        self.assertEqual(result, [])
        self.assertEqual(mock_get.call_count, 1)

    @patch('requests.Session.get')
    def test_get_all_review_requests_include_all_issues_two_search_calls(self, mock_get):
        mock_get.return_value = self._empty_search_response()

        result = self.client.get_all_review_requests(self.repos, include_all=True)

        self.assertEqual(result, [])
        self.assertEqual(mock_get.call_count, 2)

    @patch('requests.Session.get')
    def test_get_all_review_requests_include_all_unions_pending_and_reviewed(self, mock_get):
        def fake_get(url, params=None, headers=None, timeout=None):
            response = MagicMock(status_code=200)
            if 'review-requested' in params['q']:
                items = [{'number': 1, 'repository_url': 'https://api.github.com/repos/org/repo1'}]
            else:
                items = [{'number': 2, 'repository_url': 'https://api.github.com/repos/org/repo1'}]
            response.json.return_value = {'items': items}
            return response

        mock_get.side_effect = fake_get
        self.client._fetch_multi_repo_prs = MagicMock(return_value=[])

        self.client.get_all_review_requests(self.repos, include_all=True)

        self.client._fetch_multi_repo_prs.assert_called_once_with(
            {('org', 'repo1'): [1, 2]}
        )

    @patch('requests.Session.get')
    def test_search_prs_consolidated_paginates_past_first_page(self, mock_get):
        """A full first page must not silently truncate results at 100."""
        full_page = MagicMock(status_code=200)
        full_page.json.return_value = {
            'items': [
                {'number': i, 'repository_url': 'https://api.github.com/repos/org/repo1'}
                for i in range(100)
            ]
        }
        second_page = MagicMock(status_code=200)
        second_page.json.return_value = {
            'items': [{'number': 100, 'repository_url': 'https://api.github.com/repos/org/repo1'}]
        }
        mock_get.side_effect = [full_page, second_page]

        result = self.client._search_prs_consolidated('is:pr is:open author:testuser', self.repos)

        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(result[('org', 'repo1')], list(range(101)))

    @patch('requests.Session.get')
    def test_search_prs_consolidated_scopes_query_to_tracked_repos(self, mock_get):
        mock_get.return_value = self._empty_search_response()

        self.client._search_prs_consolidated('is:pr is:open author:testuser', self.repos)

        self.assertEqual(
            mock_get.call_args.kwargs['params']['q'],
            'is:pr is:open author:testuser repo:org/repo1 repo:org/repo2 repo:org/repo3',
        )

    @patch('dashboard.github_client.SEARCH_QUERY_MAX_LENGTH', 50)
    @patch('requests.Session.get')
    def test_search_prs_consolidated_skips_repo_scope_for_long_queries(self, mock_get):
        mock_get.return_value = self._empty_search_response()

        self.client._search_prs_consolidated('is:pr is:open author:testuser', self.repos)

        self.assertEqual(mock_get.call_args.kwargs['params']['q'], 'is:pr is:open author:testuser')

    @patch('requests.Session.get')
    def test_search_prs_consolidated_retries_unscoped_when_repo_scope_rejected(self, mock_get):
        mock_get.side_effect = [MagicMock(status_code=422), self._empty_search_response()]

        self.client._search_prs_consolidated('is:pr is:open author:testuser', self.repos)

        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(mock_get.call_args.kwargs['params']['q'], 'is:pr is:open author:testuser')
        self.assertEqual(self.client.warnings, [])

    @patch('requests.Session.get')
    def test_search_prs_consolidated_non_rate_limit_403_reports_error(self, mock_get):
        response = MagicMock(status_code=403, text='SAML SSO enforcement required')
        response.json.side_effect = ValueError
        mock_get.return_value = response

        result = self.client._search_prs_consolidated('is:pr is:open author:testuser', self.repos)

        self.assertEqual(result, {})
        self.assertTrue(self.client.errors)

    @patch('requests.Session.get')
    def test_full_pages_stop_at_the_search_cap(self, get):
        def page(url, params, **kwargs):
            start = (params['page'] - 1) * 100
            self.assertLess(start, 1000)
            return MagicMock(status_code=200, json=lambda: {'items': [{'number': start + i} for i in range(100)]})

        get.side_effect = page
        self.assertEqual(self.client._search_prs('query', 'org', 'repo'), list(range(1000)))
        self.assertEqual(get.call_count, 10)

    @patch('requests.Session.get')
    def test_duplicate_search_hits_do_not_count_toward_limit(self, get):
        def item(repo, number):
            return {'number': number, 'repository_url': f'https://api.github.com/repos/org/{repo}'}

        get.return_value = MagicMock(status_code=200)
        get.return_value.json.return_value = {'items': [
            item('other', 1), item('repo1', 42), item('Repo1', 42), item('repo2', 42), item('repo2', 43),
        ]}
        result = self.client._search_prs_consolidated('query', self.repos, limit=2)
        self.assertEqual(result, {('org', 'repo1'): [42], ('org', 'repo2'): [42]})

    @patch('requests.Session.get')
    def test_unreadable_later_page_keeps_rows_and_warns(self, get):
        get.side_effect = [
            MagicMock(status_code=200, json=lambda: {'items': [{'number': i} for i in range(100)]}),
            MagicMock(status_code=200, json=lambda: {'items': None}),
        ]
        self.assertEqual(self.client._search_prs('query', 'org', 'repo'), list(range(100)))
        self.assertIn('org/repo', self.client.warnings[0])

    @patch('requests.Session.get')
    def test_assigned_issue_search_uses_the_same_pagination_and_filters_pull_requests(self, get):
        issue = {'number': 1, 'created_at': '2026-01-01T10:00:00Z', 'updated_at': '2026-01-01T10:01:00Z'}
        get.return_value = MagicMock(status_code=200)
        pr = {**issue, 'number': 2, 'pull_request': {'id': 2}}
        get.return_value.json.return_value = {'items': [issue, issue, pr]}
        issues = self.client.get_assigned_issues([('org', 'repo')], state='closed')
        self.assertEqual([issue.number for issue in issues], [1])
        self.assertEqual(get.call_args.kwargs['params']['q'], 'repo:org/repo is:issue is:closed assignee:testuser')


class GitHubClientBatchFetchConcurrencyTests(TestCase):
    """Verify PR-detail batches are fetched in parallel, not one after another."""

    SLEEP_SECONDS = 0.2

    def setUp(self):
        self.client = GitHubClient(user=None)
        self.client._api = GitHubTransport('token')

    def test_fetch_prs_multi_repo_graphql_runs_batches_concurrently(self):
        pr_data = {('org', 'repo1'): list(range(GRAPHQL_PR_BATCH_SIZE * 3))}  # 3 batches
        sleep_seconds = self.SLEEP_SECONDS

        def slow_batch(prs):
            time.sleep(sleep_seconds)
            return []

        self.client._fetch_pr_batch_multi_repo = MagicMock(side_effect=slow_batch)

        start = time.monotonic()
        self.client._fetch_multi_repo_prs(pr_data)
        elapsed = time.monotonic() - start

        self.assertEqual(self.client._fetch_pr_batch_multi_repo.call_count, 3)
        self.assertLess(elapsed, sleep_seconds * 2)

    def test_fetch_prs_batch_graphql_runs_batches_concurrently(self):
        pr_numbers = list(range(GRAPHQL_PR_BATCH_SIZE * 3))  # 3 batches
        sleep_seconds = self.SLEEP_SECONDS

        def slow_fetch(batch):
            time.sleep(sleep_seconds)
            return []

        self.client._search_prs_consolidated = MagicMock(return_value={('org', 'repo1'): pr_numbers})
        with patch.object(self.client, '_fetch_pr_batch_multi_repo', side_effect=slow_fetch) as fetch:
            start = time.monotonic()
            self.client.get_all_user_prs([('org', 'repo1')], author='alice')
            elapsed = time.monotonic() - start

        self.assertEqual(fetch.call_count, 3)
        self.assertLess(elapsed, sleep_seconds * 2)


def search_rows(*rows):
    def row(pills):
        return {'include': {'text': '', 'pills': [{'kind': kind, 'value': value} for kind, value in pills]},
                'exclude': {'text': '', 'pills': []}}
    return {'open': True, **row(rows[0]), 'alternatives': [row(pills) for pills in rows[1:]]}


class GitHubClientOpenPrsTests(TestCase):

    def _client(self):
        client = GitHubClient(user=None)
        client._api = GitHubTransport('token')
        return client

    def test_get_all_open_prs_searches_each_repo_with_qualifiers(self):
        client = self._client()
        client._search_prs = MagicMock(side_effect=lambda query, owner, name: [1] if name == 'a' else [])
        client._fetch_multi_repo_prs = MagicMock(return_value=[])

        client.get_all_open_prs([('org', 'a'), ('org', 'b')], exclude_author='me', updated_since='2026-01-31')

        queries = sorted(call.args[0] for call in client._search_prs.call_args_list)
        self.assertEqual(queries, [
            'repo:org/a is:pr is:open -author:me updated:>=2026-01-31',
            'repo:org/b is:pr is:open -author:me updated:>=2026-01-31',
        ])
        client._fetch_multi_repo_prs.assert_called_once_with({('org', 'a'): [1]}, progress=None)

    def test_get_all_open_prs_searches_only_the_scopes_of_a_search(self):
        client = self._client()
        client._search_prs = MagicMock(side_effect=lambda query, owner, name: [2, 1] if 'label' in query else [1])
        client._fetch_multi_repo_prs = MagicMock(return_value=[])
        repos = [('org', 'a'), ('org', 'b'), ('org', 'c')]

        client.get_all_open_prs(repos, exclude_author='me', search=search_rows(
            [('repo', 'org/A')], [('repo', 'org/a'), ('label', 'Bug')], [('repo', 'org/b'), ('label', 'Bug')],
        ))

        queries = sorted(call.args[0] for call in client._search_prs.call_args_list)
        self.assertEqual(queries, [
            'repo:org/a is:pr is:open -author:me',
            'repo:org/a is:pr is:open -author:me label:"bug"',
            'repo:org/b is:pr is:open -author:me label:"bug"',
        ])
        pr_data = client._fetch_multi_repo_prs.call_args.args[0]
        self.assertEqual(sorted(pr_data[('org', 'a')]), [1, 2])
        self.assertEqual(pr_data[('org', 'b')], [2, 1])

    def test_get_all_open_prs_does_not_narrow_when_it_costs_more_searches(self):
        client = self._client()
        client._search_prs = MagicMock(return_value=[])

        client.get_all_open_prs([('org', 'a'), ('org', 'b')], search=search_rows([('label', 'bug')], [('label', 'x')]))

        queries = sorted(call.args[0] for call in client._search_prs.call_args_list)
        self.assertEqual(queries, ['repo:org/a is:pr is:open', 'repo:org/b is:pr is:open'])

    def test_get_all_open_prs_skips_search_when_no_tracked_repo_is_in_scope(self):
        client = self._client()
        client._search_prs = MagicMock()
        search = {'open': True, 'include': {'text': '', 'pills': [{'kind': 'repo', 'value': 'org/c'}]}}

        self.assertEqual(client.get_all_open_prs([('org', 'a')], search=search), [])
        client._search_prs.assert_not_called()

    def test_get_all_open_prs_without_repos_skips_search(self):
        client = self._client()
        client._search_prs = MagicMock()

        self.assertEqual(client.get_all_open_prs([]), [])
        client._search_prs.assert_not_called()

    def test_last_reviewed_at_keeps_latest_review_of_any_state(self):
        pr_data = {
            'reviews': {
                'nodes': [
                    {'author': {'login': 'reviewer1'}, 'state': 'APPROVED', 'submittedAt': '2024-01-01T10:00:00Z'},
                    {'author': {'login': 'reviewer1'}, 'state': 'COMMENTED', 'submittedAt': '2024-01-02T10:00:00Z'},
                    {'author': {'login': 'reviewer2'}, 'state': 'COMMENTED', 'submittedAt': '2024-01-01T08:00:00Z'},
                ]
            },
            'comments': {'totalCount': 0},
            'reviewThreads': {'totalCount': 0},
        }

        status = self._client()._parse_review_status_from_graphql(pr_data)

        self.assertEqual(status.last_reviewed_at, {
            'reviewer1': datetime(2024, 1, 2, 10, tzinfo=dt_timezone.utc),
            'reviewer2': datetime(2024, 1, 1, 8, tzinfo=dt_timezone.utc),
        })
        self.assertEqual(status.state, 'approved')

    def test_last_commit_at_comes_from_latest_commit(self):
        pr_data = {
            'number': 7,
            'title': 'Change',
            'url': 'https://github.com/org/a/pull/7',
            'author': {'login': 'someone', 'avatarUrl': ''},
            'createdAt': '2024-01-01T00:00:00Z',
            'updatedAt': '2024-01-03T00:00:00Z',
            'commits': {'nodes': [{'commit': {'committedDate': '2024-01-02T12:00:00Z'}}]},
            'reviews': {'nodes': []},
            'comments': {'totalCount': 0},
            'reviewThreads': {'totalCount': 0},
        }

        pr = self._client()._parse_pr_from_graphql(pr_data, 'org', 'a')

        self.assertEqual(pr.last_commit_at, datetime(2024, 1, 2, 12, tzinfo=dt_timezone.utc))
        self.assertEqual(pr.plugin_annotations, {})

    def test_can_update_branch_needs_viewer_permission_on_open_mergeable_pr(self):
        pr_data = {
            'number': 7,
            'title': 'Change',
            'url': 'https://github.com/org/update-branch/pull/7',
            'author': {'login': 'someone', 'avatarUrl': ''},
            'createdAt': '2024-01-01T00:00:00Z',
            'updatedAt': '2024-01-03T00:00:00Z',
            'mergeable': 'MERGEABLE',
            'reviews': {'nodes': []},
            'comments': {'totalCount': 0},
            'reviewThreads': {'totalCount': 0},
        }
        cases = (
            ({}, False),
            ({'viewerCanUpdateBranch': True}, True),
            ({'viewerCanUpdateBranch': True, 'mergedAt': '2024-01-02T00:00:00Z'}, False),
            ({'viewerCanUpdateBranch': True, 'mergeable': 'CONFLICTING'}, False),
        )
        for overrides, expected in cases:
            with self.subTest(overrides=overrides):
                pr = self._client()._parse_pr_from_graphql({**pr_data, **overrides}, 'org', 'update-branch')
                self.assertIs(pr.can_update_branch, expected)


class GitHubClientPRUnreadTests(TestCase):
    def _entry(self):
        key = ('owner/repo', 1)
        return key, {
            'key': key,
            'pr': self._pr(),
            'since': datetime(2024, 1, 1, tzinfo=dt_timezone.utc),
        }

    def _pr(self):
        now = datetime(2024, 1, 3, tzinfo=dt_timezone.utc)
        return PullRequestInfo(
            number=1,
            title='Change',
            url='https://github.com/owner/repo/pull/1',
            repo_owner='owner',
            repo_name='repo',
            author='me',
            author_avatar='',
            created_at=datetime(2024, 1, 1, tzinfo=dt_timezone.utc),
            updated_at=now,
            labels=[],
            ci_status=CIStatus(state='success'),
            review_status=ReviewStatus(state='approved'),
            draft=False,
            additions=1,
            deletions=1,
        )

    def _response(self, timeline_nodes, edits):
        return {
            'data': {
                'repo0': {
                    'pr0': {
                        'timelineItems': {
                            'nodes': timeline_nodes,
                            'pageInfo': {'hasNextPage': False},
                        },
                        'userContentEdits': {
                            'nodes': edits,
                            'pageInfo': {'hasNextPage': False},
                        },
                    }
                }
            }
        }

    def test_mixed_timeline_activity_is_unread_in_either_order(self):
        key, entry = self._entry()
        own_event = {'__typename': 'AssignedEvent', 'actor': {'login': 'me'}}
        other_event = {'__typename': 'AssignedEvent', 'actor': {'login': 'someone-else'}}
        client = GitHubClient(user=None)

        for events in ([other_event, own_event], [own_event, other_event]):
            with self.subTest(events=events), patch.object(
                client,
                '_post_graphql',
                return_value=self._response(events, []),
            ):
                unread = client.pull_requests_with_other_activity([entry], 'ME')

            self.assertEqual(unread, {key})

    @patch.object(GitHubClient, '_post_graphql')
    def test_external_activity_on_later_timeline_page_is_unread(self, mock_post_graphql):
        key, entry = self._entry()
        first_page = self._response(
            [{'__typename': 'AssignedEvent', 'actor': {'login': 'me'}}],
            [],
        )
        first_page['data']['repo0']['pr0']['timelineItems']['pageInfo'] = {
            'hasNextPage': True,
            'endCursor': 'timeline-cursor',
        }
        mock_post_graphql.side_effect = [
            first_page,
            self._response(
                [{'__typename': 'AssignedEvent', 'actor': {'login': 'someone-else'}}],
                [],
            ),
        ]

        unread = GitHubClient(user=None).pull_requests_with_other_activity([entry], 'me')

        self.assertEqual(unread, {key})
        self.assertEqual(mock_post_graphql.call_count, 2)
        self.assertIn('after: "timeline-cursor"', mock_post_graphql.call_args.args[0])

    @patch.object(GitHubClient, '_post_graphql')
    def test_other_pr_description_edit_stays_unread_after_user_edit(self, mock_post_graphql):
        key, entry = self._entry()
        mock_post_graphql.return_value = self._response([], [
            {'editedAt': '2024-01-02T00:00:00Z', 'editor': {'login': 'someone-else'}},
            {'editedAt': '2024-01-03T00:00:00Z', 'editor': {'login': 'me'}},
        ])

        unread = GitHubClient(user=None).pull_requests_with_other_activity([entry], 'me')

        self.assertEqual(unread, {key})
        self.assertIn('userContentEdits', mock_post_graphql.call_args.args[0])

    @patch.object(GitHubClient, '_post_graphql')
    def test_inaccessible_activity_node_is_unread(self, mock_post_graphql):
        key, entry = self._entry()
        mock_post_graphql.return_value = self._response(
            [{'__typename': 'AssignedEvent', 'actor': {'login': 'me'}}, None],
            [],
        )

        unread = GitHubClient(user=None).pull_requests_with_other_activity([entry], 'me')

        self.assertEqual(unread, {key})

    @patch.object(GitHubClient, '_post_graphql')
    def test_activity_caused_only_by_user_stays_read(self, mock_post_graphql):
        key, entry = self._entry()
        mock_post_graphql.return_value = self._response(
            [{'__typename': 'AssignedEvent', 'actor': {'login': 'me'}}],
            [{'editedAt': '2024-01-02T00:00:00Z', 'editor': {'login': 'me'}}],
        )

        unread = GitHubClient(user=None).pull_requests_with_other_activity([entry], 'me')

        self.assertEqual(unread, set())


class GitHubClientStackTests(TestCase):

    def _pr_data(self, body=''):
        def layer(position, number, state='OPEN', draft=False):
            return {'position': position, 'pullRequest': {
                'number': number, 'title': f'Layer {number}', 'url': f'https://github.com/org/a/pull/{number}',
                'state': state, 'isDraft': draft,
            }}
        return {
            'number': 11,
            'title': 'Middle',
            'body': body,
            'url': 'https://github.com/org/a/pull/11',
            'author': {'login': 'someone', 'avatarUrl': ''},
            'createdAt': '2024-01-01T00:00:00Z',
            'updatedAt': '2024-01-03T00:00:00Z',
            'stack': {'number': 3, 'size': 3, 'baseRefName': 'main', 'entries': {'nodes': [
                layer(3, 12, draft=True), layer(1, 10, state='MERGED'), layer(2, 11),
            ]}},
            'stackEntry': {'position': 2},
            'reviews': {'nodes': []},
            'comments': {'totalCount': 0},
            'reviewThreads': {'totalCount': 0},
        }

    def test_stack_layers_are_ordered_from_the_base_with_statuses(self):
        pr = GitHubClient(user=None)._parse_pr_from_graphql(self._pr_data(), 'org', 'a')

        self.assertEqual((pr.stack.number, pr.stack.size, pr.stack.position, pr.stack.base_ref), (3, 3, 2, 'main'))
        self.assertEqual(
            [(layer.number, layer.status) for layer in pr.stack.layers],
            [(10, 'merged'), (11, 'open'), (12, 'draft')],
        )

    def test_pr_outside_a_stack_has_no_stack(self):
        pr_data = self._pr_data()
        pr_data['stack'] = pr_data['stackEntry'] = None

        pr = GitHubClient(user=None)._parse_pr_from_graphql(pr_data, 'org', 'a')

        self.assertIsNone(pr.stack)

    def test_dependencies_on_stack_layers_are_dropped(self):
        pr = GitHubClient(user=None)._parse_pr_from_graphql(
            self._pr_data('Depends on #10 and other/repo#10 and #42'), 'org', 'a',
        )

        self.assertEqual(
            [(dependency.repo_full_name, dependency.number) for dependency in pr.dependencies],
            [('other/repo', 10), ('org/a', 42)],
        )

    def test_card_shows_stack_map_with_current_layer(self):
        from django.template.loader import render_to_string

        pr = GitHubClient(user=None)._parse_pr_from_graphql(self._pr_data(), 'org', 'a')
        html = render_to_string('dashboard/partials/_pr_stack.html', {'stack': pr.stack})

        self.assertIn('layer 2 of 3', html)
        self.assertIn('<span class="pr-stack-position">(2/3)</span>', html)
        self.assertIn('class="pr-stack-layer pr-stack-layer-merged"', html)
        self.assertIn('<span class="pr-stack-layer pr-stack-layer-current" aria-current="true">#11</span>', html)
        self.assertIn('href="https://github.com/org/a/pull/12"', html)
        self.assertNotIn('href="https://github.com/org/a/pull/11"', html)

    def test_stack_survives_plugin_hook_round_trip(self):
        from dashboard.plugin_manager import PR_LIST_PROCESS_HOOK, PluginManager

        pr = GitHubClient(user=None)._parse_pr_from_graphql(self._pr_data(), 'org', 'a')
        payload = PluginManager._hook_value_to_json(PR_LIST_PROCESS_HOOK, [pr])

        restored = PluginManager._hook_value_from_json(PR_LIST_PROCESS_HOOK, payload)

        self.assertEqual(restored[0].stack, pr.stack)


class GitHubClientMentionedIssueTests(TestCase):

    def _pr(self, body):
        return GitHubClient(user=None)._parse_pr_from_graphql({
            'number': 5,
            'title': 'Change',
            'body': body,
            'url': 'https://github.com/org/a/pull/5',
            'author': {'login': 'someone', 'avatarUrl': ''},
            'createdAt': '2024-01-01T00:00:00Z',
            'updatedAt': '2024-01-03T00:00:00Z',
            'closingIssuesReferences': {'nodes': [{'number': 1, 'url': 'https://github.com/Org/A/issues/1'}]},
            'reviews': {'nodes': []},
            'comments': {'totalCount': 0},
            'reviewThreads': {'totalCount': 0},
        }, 'org', 'a')

    def test_mentions_skip_closing_issues_code_comments_and_non_references(self):
        pr = self._pr(
            'Fixes #1, see #2 and other/repo#3 and https://github.com/org/b/issues/4#issuecomment-9.\n'
            'Also #2 again, `#6`, <!-- #7 -->, a#8, https://example.com/x#9, &#39;\n'
            'and [link](https://github.com/org/a/pull/10) and [#12](https://github.com/other/x/issues/12)\n'
            '```\nstep #11\n```'
        )

        self.assertEqual([issue.url for issue in pr.mentioned_issues], [
            'https://github.com/org/a/issues/2',
            'https://github.com/other/repo/issues/3',
            'https://github.com/org/b/issues/4',
            'https://github.com/other/x/issues/12',
        ])

    def test_mentions_are_capped(self):
        pr = self._pr(' '.join(f'#{number}' for number in range(2, 30)))

        self.assertEqual(len(pr.mentioned_issues), MENTIONED_ISSUE_LIMIT)

    def test_mentions_skip_numbers_beyond_graphql_int(self):
        pr = self._pr(f'See #{"9" * 5000}, #{GRAPHQL_INT_MAX + 1} and #2')

        self.assertEqual([issue.url for issue in pr.mentioned_issues], ['https://github.com/org/a/issues/2'])

    def test_resolution_keeps_issues_as_mentions_and_pull_requests_as_dependencies(self):
        client = GitHubClient(user=None)
        client._api = GitHubTransport('token')
        pr = self._pr('Depends on #2 and #3. Related: #4, #5')
        response = {'data': {
            'd0': {'issueOrPullRequest': {'__typename': 'PullRequest', 'state': 'OPEN', 'mergedAt': None}},
            'd1': {'issueOrPullRequest': {
                '__typename': 'Issue', 'number': 3, 'url': 'https://github.com/Org/A/issues/3',
            }},
            'm2': {'issueOrPullRequest': {
                '__typename': 'Issue', 'number': 4, 'url': 'https://github.com/Org/A/issues/4',
            }},
            'm3': {'issueOrPullRequest': {'__typename': 'PullRequest', 'state': 'OPEN', 'mergedAt': None}},
        }}

        with patch.object(client, '_post_graphql', return_value=response) as post:
            client._resolve_body_references([pr])

        self.assertEqual(post.call_count, 1)
        self.assertEqual([(dependency.number, dependency.status) for dependency in pr.dependencies], [(2, 'open')])
        self.assertEqual(
            [(issue.number, issue.url) for issue in pr.mentioned_issues],
            [(3, 'https://github.com/Org/A/issues/3'), (4, 'https://github.com/Org/A/issues/4')],
        )

    def test_failed_resolution_drops_mentions_but_keeps_dependencies(self):
        client = GitHubClient(user=None)
        client._api = GitHubTransport('token')
        pr = self._pr('Depends on #2. See #3')

        with patch.object(client, '_post_graphql', return_value=None):
            client._resolve_body_references([pr])

        self.assertEqual([(dependency.number, dependency.status) for dependency in pr.dependencies], [(2, 'unknown')])
        self.assertEqual(pr.mentioned_issues, [])

    def test_card_distinguishes_mentioned_from_closing_issues(self):
        from django.template.loader import render_to_string

        pr = self._pr('See #3')
        pr.mentioned_issues = [
            LinkedIssue(number=3, url='https://github.com/Org/A/issues/3'),
            LinkedIssue(number=4, url='https://github.com/other/x/issues/4'),
        ]
        html = render_to_string('dashboard/partials/_pr_card.html', {'pr': pr})

        self.assertIn('title="Closes #1 on merge">#1</a>', html)
        self.assertIn('<span class="pr-mentioned-issues" aria-label="Mentioned issues">', html)
        self.assertIn('title="Mentions #3, merging does not close it">#3</a>', html)
        self.assertIn('title="Mentions other/x#4, merging does not close it">other/x#4</a>', html)

    def test_mentions_survive_plugin_hook_round_trip(self):
        from dashboard.plugin_manager import PR_LIST_PROCESS_HOOK, PluginManager

        pr = self._pr('See #3')
        payload = PluginManager._hook_value_to_json(PR_LIST_PROCESS_HOOK, [pr])

        restored = PluginManager._hook_value_from_json(PR_LIST_PROCESS_HOOK, payload)

        self.assertEqual(restored[0].mentioned_issues, pr.mentioned_issues)


class GuestStackTests(TestCase):

    def test_public_stacks_map_each_member_to_its_position(self):
        from dashboard import guest_service

        payload = [
            {'number': 5, 'open': True, 'base': {'ref': 'main'}, 'pull_requests': [
                {'number': 20, 'state': 'closed', 'draft': False, 'merged_at': '2026-11-01T00:00:00Z'},
                {'number': 21, 'state': 'open', 'draft': True, 'merged_at': None},
            ]},
            {'number': 4, 'open': False, 'base': {'ref': 'main'}, 'pull_requests': [
                {'number': 30, 'state': 'closed', 'draft': False, 'merged_at': None},
            ]},
        ]
        with patch.object(guest_service, '_cached_public_json', return_value=payload) as fetch:
            stacks = guest_service._fetch_public_stacks('org', 'a')

        self.assertEqual(fetch.call_args.kwargs['api_version'], guest_service.GITHUB_STACKS_API_VERSION)
        self.assertEqual(sorted(stacks), [20, 21])
        self.assertEqual((stacks[21].number, stacks[21].position, stacks[21].size), (5, 2, 2))
        self.assertEqual([layer.status for layer in stacks[21].layers], ['merged', 'draft'])
