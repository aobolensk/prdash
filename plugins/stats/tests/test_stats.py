from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sys
from unittest.mock import Mock, patch

from django.template import engines
from django.test import SimpleTestCase

from prdash.plugin_api import RequestInfo
from prdash.plugin_worker import _serialize_response


SRC_DIR = Path(__file__).resolve().parents[1] / 'src'
sys.path.insert(0, str(SRC_DIR))

from prdash_stats.plugin import StatsPlugin  # noqa: E402
from prdash_stats.stats_service import StatsService  # noqa: E402


class StatsServiceTests(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch('prdash.plugin_cache._CACHE', {}))
        self.clock = self.enterContext(patch('prdash_stats.stats_service.datetime'))
        self.clock.now.return_value = datetime(2026, 1, 7, 12, tzinfo=UTC)
        self.registrar = Mock()
        self.service = StatsService(self.registrar, user_id=1)
        self.repos = [('org', 'lib')]

    def _pr(self, age, *, merged=None, is_open=False):
        return {
            'repo_owner': 'org', 'repo_name': 'lib', 'additions': 5, 'deletions': 2,
            'created_at': self.service.today - timedelta(days=age),
            'merged_at': self.service.today - timedelta(days=merged) if merged is not None else None,
            'is_open': is_open, 'ci_status': 'failure',
        }

    def test_open_health_and_windowed_events_use_the_same_data(self):
        self.registrar.fetch_prs_for_stats.return_value = [
            self._pr(15, is_open=True), self._pr(9, is_open=True),
            self._pr(10, merged=6), self._pr(6), self._pr(0, is_open=True),
        ]
        stats = self.service.get_stats(self.repos, 7, 'content')
        self.registrar.fetch_prs_for_stats.assert_called_once_with(1, self.repos, 7)
        self.assertEqual(stats['open_count'], 3)
        self.assertEqual(stats['merged_count'], 1)
        self.assertEqual(stats['avg_merge_time_hours'], 96)
        self.assertEqual(stats['repositories'][0].merged_count, 1)
        self.assertEqual(len(stats['aging_prs']), 1)
        self.assertEqual(len(stats['failing_ci_prs']), 3)
        self.assertEqual(len(stats['periods']), 7)
        self.assertEqual(stats['periods'][0].merged, 1)
        self.assertEqual(stats['periods'][0].opened, 1)
        self.assertEqual(stats['total_lines_changed'], 14)
        self.assertEqual(stats['avg_prs_per_week'], 2)

    def test_weekly_counts_clip_partial_weeks_and_include_empty_weeks(self):
        self.registrar.fetch_prs_for_stats.return_value = [
            self._pr(30, merged=29), self._pr(29), self._pr(24), self._pr(23), self._pr(0),
        ]
        stats = self.service.get_stats(self.repos, 30, 'content')
        periods = stats['periods']
        self.assertEqual([p.label for p in periods], ['Dec 9', 'Dec 15', 'Dec 22', 'Dec 29', 'Jan 5'])
        self.assertEqual([p.opened for p in periods], [2, 1, 0, 0, 1])
        self.assertEqual([p.merged for p in periods], [1, 0, 0, 0, 0])
        self.assertEqual(stats['total_lines_changed'], 28)
        self.assertEqual(stats['avg_prs_per_week'], 4 * 7 / 30)

    def test_repo_breakdown_keeps_all_repos_in_activity_order(self):
        repos = [('org', str(i)) for i in range(12)]
        self.registrar.fetch_prs_for_stats.return_value = [
            dict(self._pr(1, is_open=True), repo_name=name) for _, name in repos[:-1]
        ] + [dict(self._pr(2, merged=1), repo_name='9')]
        stats = self.service.get_stats(repos, 7, 'content')
        rows = stats['repositories']
        self.assertEqual({row.full_name for row in rows}, {f'org/{i}' for i in range(12)})
        self.assertEqual((rows[0].full_name, rows[0].total), ('org/9', 2))
        self.assertEqual(rows[-1].total, 0)
        self.assertEqual(sum(row.total for row in rows), 12)

    def test_empty_all_time_has_no_periods(self):
        self.registrar.fetch_prs_for_stats.return_value = []
        stats = self.service.get_stats(self.repos, -1, 'content')
        self.assertEqual(stats['periods'], [])
        self.assertEqual(stats['avg_prs_per_week'], 0)

    def test_stats_window_stays_consistent_when_fetch_crosses_midnight(self):
        self.registrar.fetch_prs_for_stats.return_value = [self._pr(-1, merged=-1)]
        for days in (7, -1):
            with self.subTest(days=days):
                stats = self.service.get_stats(self.repos, days, 'content')
                self.assertEqual(stats['merged_count'], 0)
                self.assertEqual(stats['total_lines_changed'], 0)

    def test_cached_data_expires_at_utc_midnight_and_refresh_bypasses_cache(self):
        self.clock.now.return_value = datetime(2026, 1, 7, 23, 59, tzinfo=UTC)
        fetch = self.registrar.fetch_prs_for_stats
        fetch.return_value = [self._pr(1)]
        service = StatsService(self.registrar, 1)
        repos = self.repos + [('org', 'app')]
        first = service.get_stats(repos, 7, 'content')
        self.assertEqual(first['expires_at'], datetime(2026, 1, 8, tzinfo=UTC).timestamp())
        self.assertEqual(service.get_stats(repos[::-1], 7, 'content'), first)
        fetch.assert_called_once()
        service.get_stats(repos, 7, 'content', refresh=True)
        service.get_stats(repos, 14, 'content')
        self.clock.now.return_value += timedelta(minutes=1)
        StatsService(self.registrar, 1).get_stats(repos, 7, 'content')
        self.assertEqual(fetch.call_count, 4)

    def test_review_cache_is_scoped_and_errors_are_retried(self):
        fetch = self.registrar.fetch_reviews_for_stats
        fetch.side_effect = [RuntimeError('failed'), {'reviews_given': 1}, {'reviews_given': 2}, {}]
        with self.assertRaises(RuntimeError):
            self.service.get_stats(self.repos, 7, 'reviews')
        first = self.service.get_stats(self.repos, 7, 'reviews')
        self.assertEqual(self.service.get_stats(self.repos, 7, 'reviews'), first)
        other = StatsService(self.registrar, user_id=2).get_stats(self.repos, 7, 'reviews')
        self.assertNotEqual(first, other)
        self.service.get_stats([('org', 'app')], 7, 'reviews')
        self.assertEqual(fetch.call_count, 4)

    def _render(self, route, days):
        plugin = StatsPlugin()
        plugin.initialize(self.registrar)
        self.registrar.list_tracked_repositories.return_value = [{'owner': 'org', 'name': 'lib'}]
        request = RequestInfo(method='GET', path='/', user_id=1, query_params={'days': days})
        response = _serialize_response(route(plugin, request, {}))
        return engines['django'].from_string(response['source']).render(response['context'])

    def test_rendered_chart_uses_utc_labels_and_year_for_all_time(self):
        self.registrar.fetch_prs_for_stats.return_value = [self._pr(12), self._pr(1, merged=0)]
        for days, labels in (
            ('all', ['Dec 26, 2025', 'Dec 29, 2025', 'Jan 5, 2026']),
            ('invalid', ['Dec 9', 'Dec 15', 'Dec 22', 'Dec 29', 'Jan 5']),
        ):
            with self.subTest(days=days):
                rendered = self._render(StatsPlugin.content, days)
                chart_json = rendered.split('<script id="stats-periods" type="application/json">', 1)[1]
                periods = json.loads(chart_json.split('</script>', 1)[0])
                self.assertEqual([p['label'] for p in periods], labels)
                self.assertEqual(periods[-1], {'label': labels[-1], 'opened': 1, 'merged': 1, 'added': 5, 'removed': 2})

    def test_rendered_reviews_distinguish_reviewers_from_authors(self):
        self.registrar.fetch_reviews_for_stats.return_value = {
            'reviews_given': 1, 'reviews_received': 2, 'turnaround_count': 1, 'avg_turnaround_hours': 0.5,
            'top_reviewed_by': [{'username': 'reviewer', 'count': 2}],
            'top_reviewers': [{'username': 'author', 'count': 1}],
        }
        html = self._render(StatsPlugin.reviews, '7')
        self.assertIn('30m', html)
        reviewers, authors = html.split('Authors you reviewed')
        self.assertIn('reviewer', reviewers)
        self.assertIn('2 PRs', reviewers)
        self.assertIn('author', authors)
        self.assertIn('1 PR', authors)
        self.registrar.fetch_prs_for_stats.assert_not_called()
