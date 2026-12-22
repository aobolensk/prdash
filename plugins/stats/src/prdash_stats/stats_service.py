"""PR activity uses UTC calendar days. Health includes every currently open PR."""
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from prdash.plugin_cache import cache_get, cache_set


@dataclass(slots=True)
class PeriodData:
    label: str
    opened: int = 0
    merged: int = 0
    added: int = 0
    removed: int = 0


@dataclass(slots=True)
class RepoData:
    full_name: str
    open_count: int = 0
    merged_count: int = 0

    @property
    def total(self):
        return self.open_count + self.merged_count


def _label(start, show_year):
    label = f'{start:%b} {start.day}'
    return f'{label}, {start.year}' if show_year else label


class StatsService:
    CACHE_TTL = 300

    def __init__(self, registrar, user_id):
        self.registrar = registrar
        self.user_id = user_id
        self.now = datetime.now(UTC)
        self.today = self.now.replace(hour=0, minute=0, second=0, microsecond=0)
        self.end = self.today + timedelta(days=1)

    def get_stats(self, repos, days, section, *, refresh=False):
        key = ('stats', self.user_id, tuple(sorted(repos)), self.today.date(), days, section)
        if not refresh:
            cached = cache_get(key)
            if cached is not None:
                return cached

        if section == 'reviews':
            username = self.registrar.get_username(self.user_id)
            data = self.registrar.fetch_reviews_for_stats(self.user_id, repos, username, days)
            stats = {'review_stats': data}
        else:
            prs = self.registrar.fetch_prs_for_stats(self.user_id, repos, days)
            stats = self._pr_stats(repos, days, prs)

        stats['expires_at'] = min(int(self.now.timestamp()) + self.CACHE_TTL, int(self.end.timestamp()))
        cache_set(key, stats, self.CACHE_TTL)
        return stats

    def _pr_stats(self, repos, days, prs):
        daily = 0 < days <= 14
        all_time = days == -1
        if all_time:
            end_date = self.end.date()
            earliest = min((pr['created_at'].date() for pr in prs), default=end_date)
            days = max(0, (end_date - earliest).days)
        cutoff = self.end - timedelta(days=days)

        # Weekly buckets start on Monday. The first label uses the cutoff date.
        first_period = cutoff
        if days and not daily:
            first_period -= timedelta(days=cutoff.weekday())
        period_days = 1 if daily else 7
        periods = [
            PeriodData(_label(max(cutoff, first_period + timedelta(days=offset)), show_year=all_time))
            for offset in range(0, (self.end - first_period).days, period_days)
        ]

        def period_for(timestamp):
            return periods[(timestamp - first_period).days // period_days]

        by_repo = {repo: RepoData('/'.join(repo)) for repo in repos}
        aging = []
        failing = []
        merge_time = timedelta()
        for pr in prs:
            repo = by_repo[pr['repo_owner'], pr['repo_name']]
            created = pr['created_at']
            merged = pr['merged_at']
            if cutoff <= created < self.end:
                period = period_for(created)
                period.opened += 1
                period.added += pr['additions']
                period.removed += pr['deletions']

            if pr['is_open']:
                repo.open_count += 1
                age = (self.now - created).days
                if age >= 14:
                    aging.append({'pr': pr, 'age_days': age})
                if pr['ci_status'] in ('failure', 'error'):
                    failing.append(pr)
            elif merged and cutoff <= merged < self.end:
                repo.merged_count += 1
                period_for(merged).merged += 1
                merge_time += merged - created

        repositories = sorted(by_repo.values(), key=lambda repo: (-repo.total, repo.full_name.casefold()))
        opened = sum(p.opened for p in periods)
        merged_count = sum(p.merged for p in periods)
        return {
            'open_count': sum(repo.open_count for repo in repositories),
            'merged_count': merged_count,
            'avg_merge_time_hours': merge_time.total_seconds() / 3600 / merged_count if merged_count else None,
            'avg_prs_per_day': opened / days if days else 0,
            'avg_prs_per_week': opened * 7 / days if days else 0,
            'total_lines_changed': sum(p.added + p.removed for p in periods),
            'periods': periods,
            'daily': daily,
            'repositories': repositories,
            'aging_prs': sorted(aging, key=lambda item: item['age_days'], reverse=True),
            'failing_ci_prs': failing,
        }
