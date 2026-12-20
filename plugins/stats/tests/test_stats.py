from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from unittest.mock import Mock, patch

from django.template import engines
from django.test import SimpleTestCase


SRC_DIR = Path(__file__).resolve().parents[1] / 'src'
sys.path.insert(0, str(SRC_DIR))

from prdash_stats.stats_service import (  # noqa: E402
    PeriodData,
    StatsService,
    VelocityStats,
)


class StatsServiceTests(SimpleTestCase):
    def setUp(self):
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
        stats = self.service.get_stats(self.repos, 7, 'content', refresh=True)
        self.registrar.fetch_prs_for_stats.assert_called_once_with(1, self.repos, 7)
        quick = stats['quick_stats']
        self.assertEqual(quick.open_count, 3)
        self.assertEqual(quick.merged_count, 1)
        self.assertEqual(quick.avg_merge_time_hours, 96)
        self.assertEqual(stats['repo_stats'].repos[0].merged_count, 1)
        self.assertEqual(len(stats['health_stats'].aging_prs), 1)
        self.assertEqual(len(stats['health_stats'].failing_ci_prs), 3)
        velocity = stats['velocity_stats']
        self.assertEqual(len(velocity.period_data), 7)
        self.assertEqual(velocity.period_data[0].merged, 1)
        self.assertEqual(velocity.period_data[0].opened, 1)
        self.assertEqual(velocity.total_lines_changed, 14)
        self.assertEqual(velocity.avg_prs_per_week, 2)

    def test_average_uses_days_instead_of_partial_weeks(self):
        self.registrar.fetch_prs_for_stats.return_value = [self._pr(0)] * 30
        stats = self.service.get_stats(self.repos, 30, 'content', refresh=True)
        self.assertEqual(stats['velocity_stats'].avg_prs_per_week, 7)

    def test_repo_chart_includes_activity_beyond_first_eight_repos(self):
        repos = [('org', str(i)) for i in range(12)]
        self.registrar.fetch_prs_for_stats.return_value = [
            dict(self._pr(1, is_open=True), repo_name=name) for _, name in repos
        ]
        stats = self.service.get_stats(repos, 7, 'content', refresh=True)
        chart = stats['repo_stats'].chart
        self.assertEqual(chart['labels'][-1], 'Other')
        self.assertEqual(chart['values'], [1] * 8 + [4])

    def test_empty_all_time_has_no_periods(self):
        self.registrar.fetch_prs_for_stats.return_value = []
        stats = self.service.get_stats(self.repos, -1, 'content', refresh=True)
        self.assertEqual(stats['velocity_stats'].period_data, [])

    def test_stats_window_stays_consistent_when_fetch_crosses_midnight(self):
        self.registrar.fetch_prs_for_stats.return_value = [self._pr(-1, merged=-1)]
        for days in (7, -1):
            with self.subTest(days=days):
                stats = self.service.get_stats(self.repos, days, 'content', refresh=True)
                self.assertEqual(stats['quick_stats'].merged_count, 0)
                self.assertEqual(stats['velocity_stats'].total_lines_changed, 0)

    @patch('prdash.plugin_cache._CACHE', {})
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


class StatsTemplateTests(SimpleTestCase):
    def test_velocity_labels_include_year_for_all_time(self):
        source = (
            Path(__file__).resolve().parents[1]
            / 'src'
            / 'prdash_stats'
            / 'templates'
            / 'content.html'
        ).read_text()
        template = engines['django'].from_string(source)
        velocity_stats = VelocityStats(period_data=[
            PeriodData(period_start=datetime(2020, 1, 6, tzinfo=timezone.utc)),
            PeriodData(period_start=datetime(2025, 1, 6, tzinfo=timezone.utc)),
        ])

        for days, labels in (
            (-1, ['Jan 6, 2020', 'Jan 6, 2025']),
            (30, ['Jan 6', 'Jan 6']),
        ):
            with self.subTest(days=days):
                rendered = template.render({'days': days, 'repos': ['repo'], 'velocity_stats': velocity_stats})
                chart_json = rendered.split('<script type="application/json" id="velocityData">', 1)[1]
                chart_data = json.loads(chart_json.split('</script>', 1)[0])
                self.assertEqual(chart_data['labels'], labels)
