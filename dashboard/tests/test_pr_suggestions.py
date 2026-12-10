from datetime import timedelta
from time import time
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from dashboard.models import RepositoryProfile, TrackedRepository


HEAD = 'a' * 40


def repository(owner, name, default_branch='main'):
    return {'full_name': f'{owner}/{name}', 'owner': {'login': owner}, 'default_branch': default_branch}


def activity(branch, *, minutes=0, kind='push', actor='alice', head=HEAD):
    return {
        'activity_type': kind,
        'actor': {'login': actor},
        'timestamp': (timezone.now() - timedelta(minutes=minutes)).isoformat(),
        'ref': f'refs/heads/{branch}',
        'after': head,
    }


def forks_page(nodes, cursor=None):
    return {'data': {'viewer': {
        'login': 'alice',
        'repositories': {'nodes': nodes, 'pageInfo': {'hasNextPage': bool(cursor), 'endCursor': cursor}},
    }}}


class PullRequestSuggestionTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create_user(username='alice')
        self.client.force_login(self.user)
        self.url = reverse('dashboard:pr_suggestions')

    def test_suggestions_require_login(self):
        self.assertEqual(Client().get(self.url).status_code, 302)

    @patch('dashboard.views.GitHubClient')
    def test_suggestions_can_be_disabled_in_preferences(self, github):
        github.return_value.get_username.return_value = 'alice'
        dashboard_url = reverse('dashboard:pr_list')
        settings_url = reverse('dashboard:settings')
        save_url = reverse('dashboard:save_preferences')
        panel = 'id="pr-suggestions"'
        checked = 'name="show_pr_suggestions" checked'
        self.assertContains(self.client.get(settings_url), checked)
        self.assertContains(self.client.get(dashboard_url), panel)

        self.client.post(save_url)
        self.assertNotContains(self.client.get(settings_url), checked)
        self.assertNotContains(self.client.get(dashboard_url), panel)
        self.assertNotContains(self.client.get(reverse('dashboard:assigned_issues_list')), panel)

        github.reset_mock()
        stale_poll = self.client.get(self.url, headers={'HX-Request': 'true'})
        self.assertEqual(stale_poll.status_code, 200)
        self.assertEqual(stale_poll['HX-Reswap'], 'delete')
        github.assert_not_called()

        self.client.post(save_url, {'show_pr_suggestions': 'on'})
        self.assertContains(self.client.get(dashboard_url), panel)

    @patch('dashboard.github_client.GitHubClient.get_username', return_value='alice')
    @patch('dashboard.github_client.GitHubClient._get_token', return_value='token')
    @patch('dashboard.github_client.requests.post')
    @patch('dashboard.pr_suggestions.requests.Session.get')
    def test_saml_blocked_parent_does_not_hide_accessible_forks(self, get, post, token, username):
        TrackedRepository.objects.create(user=self.user, owner='org', name='project')
        data = forks_page([
            {'nameWithOwner': 'alice/protected', 'parent': None},
            {'nameWithOwner': 'alice/fork', 'parent': {'nameWithOwner': 'org/project', 'isFork': False}},
        ])
        data['errors'] = [{
            'type': 'FORBIDDEN',
            'message': 'Resource protected by organization SAML enforcement.',
            'path': ['viewer', 'repositories', 'nodes', 0, 'parent'],
        }]
        post.return_value = Mock(status_code=200, json=lambda: data)
        project = repository('org', 'project')
        responses = {
            'repos/org/project/activity': [],
            'repos/alice/fork/activity': [activity('new')],
            'repos/alice/fork': {**repository('alice', 'fork'), 'parent': project},
            'repos/org/project/compare/org:main...alice:new': {'ahead_by': 1},
            'repos/org/project/pulls': [],
        }

        def github_get(url, **kwargs):
            payload = responses[url.removeprefix('https://api.github.com/')]
            return Mock(status_code=200, headers={}, json=lambda: payload)

        get.side_effect = github_get
        with patch('dashboard.github_client.logger.warning') as warning:
            response = self.client.get(self.url)
        self.assertContains(response, '/compare/org:main...alice:new?expand=1')
        warning.assert_not_called()

    @patch('dashboard.github_client.GitHubClient.get_username', return_value='alice')
    @patch('dashboard.github_client.GitHubClient._get_token', return_value='token')
    @patch('dashboard.github_client.GitHubClient._post_graphql')
    @patch('dashboard.pr_suggestions.requests.Session.get')
    def test_polls_enabled_repositories_and_their_forks(self, get, graphql, token, username):
        tracked = TrackedRepository.objects.create(user=self.user, owner='org', name='project')
        TrackedRepository.objects.create(user=self.user, owner='org', name='second')
        TrackedRepository.objects.create(user=self.user, owner='org', name='disabled', enabled=False)
        other = RepositoryProfile.objects.create(user=self.user, name='Other')
        TrackedRepository.objects.create(profile=other, owner='org', name='other')
        graphql.side_effect = [
            forks_page([{'nameWithOwner': 'Alice/Renamed', 'parent': {
                'nameWithOwner': 'org/project', 'isFork': False,
            }}], cursor='page-2'),
            forks_page([
                {'nameWithOwner': 'Alice/Nested', 'parent': {'nameWithOwner': 'someone/parent', 'isFork': True}},
                {'nameWithOwner': 'Alice/Unrelated', 'parent': {'nameWithOwner': 'org/disabled', 'isFork': False}},
            ]),
        ]
        project = repository('org', 'project', 'trunk')
        api_responses = {
            'repos/org/project/activity': [],
            'repos/alice/renamed/activity': [activity('feature/new', kind='branch_creation')],
            'repos/alice/nested/activity': [],
            'repos/org/second/activity': [activity('direct', minutes=1, kind='force_push')],
            'repos/someone/parent': {'source': project},
            'repos/alice/renamed': {**repository('Alice', 'Renamed'), 'parent': project},
            'repos/org/second': repository('org', 'second'),
            'repos/org/second/compare/main...direct': {'ahead_by': 2},
            'repos/org/project/compare/org:trunk...Alice:feature%2Fnew': {'ahead_by': 1},
            'repos/org/project/pulls': [],
            'repos/org/second/pulls': [],
        }

        def github_get(url, *, params, **kwargs):
            if url.endswith('/activity'):
                self.assertEqual(params['actor'], 'alice')
                self.assertEqual(params['time_period'], 'day')
            data = api_responses[url.removeprefix('https://api.github.com/')]
            return Mock(status_code=200, headers={}, json=lambda: data)

        get.side_effect = github_get
        response = self.client.get(self.url)
        self.assertEqual([item['branch'] for item in response.context['suggestions']], ['feature/new', 'direct'])
        self.assertContains(response, '/compare/org:trunk...Alice:feature%2Fnew?expand=1')
        self.assertContains(response, '/compare/main...direct?expand=1')
        self.assertIn('after: "page-2"', graphql.call_args.args[0])
        self.assertEqual(sum(call.args[0].endswith('/activity') for call in get.call_args_list), 4)

        response = self.client.get(self.url, headers={'X-PR-Suggestions-Hash': response.context['render_hash']})
        self.assertEqual(response.status_code, 204)
        self.assertEqual(sum(call.args[0].endswith('/activity') for call in get.call_args_list), 4)
        self.client.post(reverse('dashboard:toggle_repo', args=[tracked.id]), headers={'HX-Request': 'true'})
        response = self.client.get(self.url)
        self.assertEqual([item['branch'] for item in response.context['suggestions']], ['direct'])

    @patch('dashboard.github_client.GitHubClient.get_username', return_value='alice')
    @patch('dashboard.github_client.GitHubClient._get_token', return_value='token')
    @patch('dashboard.github_client.GitHubClient._post_graphql', return_value=forks_page([]))
    @patch('dashboard.pr_suggestions.requests.Session.get')
    def test_revalidates_activity_and_ignores_ineligible_branches(self, get, graphql, token, username):
        TrackedRepository.objects.create(user=self.user, owner='org', name='project')
        activities = [
            activity('deleted', kind='branch_deletion', head='0' * 40),
            activity('candidate', minutes=1),
            activity('candidate', minutes=2, head='b' * 40),
            activity('already-open', minutes=3),
            activity('already-merged', minutes=4),
            activity('deleted', minutes=5),
            activity('main', minutes=6),
            {**activity('tag', minutes=7), 'ref': 'refs/tags/v1'},
            activity('another-user', minutes=8, actor='bob'),
            activity('behind', minutes=9),
            activity('expired', minutes=16),
        ]
        api_responses = {
            'repos/org/project': repository('org', 'project'),
            'repos/org/project/compare/main...candidate': {'ahead_by': 1},
            'repos/org/project/compare/main...already-open': {'ahead_by': 1},
            'repos/org/project/compare/main...already-merged': {'ahead_by': 1},
            'repos/org/project/compare/main...behind': {'ahead_by': 0},
            'repos/org/project/compare/main...expired': {'ahead_by': 1},
            'repos/org/project/pulls': [],
        }
        activity_headers = []
        candidate_prs = []

        def github_get(url, *, params, headers=None, **kwargs):
            if url.endswith('/activity'):
                activity_headers.append(headers)
                status = 200 if len(activity_headers) == 1 else 304
                return Mock(status_code=status, headers={'ETag': '"activity"', 'X-Poll-Interval': '90'},
                            json=lambda: activities)
            data = api_responses[url.removeprefix('https://api.github.com/')]
            if url.endswith('/pulls'):
                data = {
                    'org:already-open': [{'number': 1, 'state': 'open'}],
                    'org:already-merged': [{'number': 2, 'state': 'closed'}],
                    'org:candidate': candidate_prs,
                }.get(params['head'], [])
                if params['state'] == 'open':
                    data = [pr for pr in data if pr['state'] == 'open']
            return Mock(status_code=200, headers={}, json=lambda: data)

        get.side_effect = github_get
        clock = time()
        with (
            patch('dashboard.pr_suggestions.time', side_effect=lambda: clock),
            patch('django.core.cache.backends.locmem.time.time', side_effect=lambda: clock),
        ):
            response = self.client.get(self.url)
            self.assertEqual([item['branch'] for item in response.context['suggestions']], ['candidate'])
            clock += 89
            self.assertEqual(self.client.get(self.url).context['suggestions'], response.context['suggestions'])
            self.assertEqual(activity_headers, [{}])
            clock += 1
            self.assertEqual(self.client.get(self.url).context['suggestions'], response.context['suggestions'])
            candidate_prs = [{'number': 3, 'state': 'open'}]
            clock += 10
            self.assertEqual(self.client.get(self.url).context['suggestions'], [])
        self.assertEqual(activity_headers, [{}, {'If-None-Match': '"activity"'}])
