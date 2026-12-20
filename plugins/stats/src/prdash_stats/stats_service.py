"""Stats computation service for PR analytics."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone as dt_timezone

from prdash.plugin_cache import cache_get, cache_set


@dataclass
class QuickStats:
    """Quick summary stats."""
    open_count: int = 0
    merged_count: int = 0
    avg_merge_time_hours: float = 0.0


@dataclass
class PeriodData:
    """Data for a single time period (day or week)."""
    period_start: datetime
    opened: int = 0
    merged: int = 0
    lines_added: int = 0
    lines_removed: int = 0


@dataclass
class VelocityStats:
    """PR velocity over time."""
    period_data: list[PeriodData] = field(default_factory=list)
    avg_prs_per_period: float = 0.0
    total_lines_changed: int = 0
    granularity: str = "week"  # "day" or "week"

    @property
    def avg_prs_per_week(self) -> float:
        """Convert avg PRs per period to weekly rate."""
        if self.granularity == "day":
            return self.avg_prs_per_period * 7
        return self.avg_prs_per_period


@dataclass
class AgingPR:
    """A PR with age info."""
    pr: dict
    age_days: int = 0


@dataclass
class HealthStats:
    """PR health metrics."""
    aging_prs: list[AgingPR] = field(default_factory=list)
    failing_ci_prs: list[dict] = field(default_factory=list)


@dataclass
class RepoData:
    """Stats for a single repo."""
    owner: str
    name: str
    open_count: int = 0
    merged_count: int = 0

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass
class RepoStats:
    """Repository breakdown stats."""
    repos: list[RepoData] = field(default_factory=list)
    total_open: int = 0
    total_merged: int = 0

    @property
    def chart(self) -> dict:
        labels = [repo.full_name for repo in self.repos[:8]]
        values = [repo.open_count + repo.merged_count for repo in self.repos[:8]]
        other = self.total_open + self.total_merged - sum(values)
        if other:
            labels.append('Other')
            values.append(other)
        return {'labels': labels, 'values': values}


class StatsService:
    """Cache each data source as a unit so its totals and breakdowns agree."""

    CACHE_TTL = 300

    def __init__(self, registrar, user_id):
        self.registrar = registrar
        self.user_id = user_id
        self.now = datetime.now(dt_timezone.utc)
        self.today = self.now.replace(hour=0, minute=0, second=0, microsecond=0)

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
        cache_set(key, stats, self.CACHE_TTL)
        return stats

    def _pr_stats(self, repos, days, prs):
        cutoff = self.today - timedelta(days=days - 1) if days != -1 else None
        end = self.today + timedelta(days=1)
        by_repo = {repo: RepoData(*repo) for repo in repos}
        health = HealthStats()
        merge_time = timedelta()
        for pr in prs:
            repo = by_repo[pr['repo_owner'], pr['repo_name']]
            if pr['is_open']:
                repo.open_count += 1
                age = (self.now - pr['created_at']).days
                if age >= 14:
                    health.aging_prs.append(AgingPR(pr=pr, age_days=age))
                if pr['ci_status'] in ('failure', 'error'):
                    health.failing_ci_prs.append(pr)
            elif pr['merged_at'] and pr['merged_at'] < end and (not cutoff or pr['merged_at'] >= cutoff):
                repo.merged_count += 1
                merge_time += pr['merged_at'] - pr['created_at']

        open_count = sum(repo.open_count for repo in by_repo.values())
        merged_count = sum(repo.merged_count for repo in by_repo.values())
        health.aging_prs.sort(key=lambda item: item.age_days, reverse=True)
        return {
            'quick_stats': QuickStats(
                open_count=open_count,
                merged_count=merged_count,
                avg_merge_time_hours=merge_time.total_seconds() / 3600 / merged_count if merged_count else 0.0,
            ),
            'health_stats': health,
            'repo_stats': RepoStats(
                repos=sorted(by_repo.values(), key=lambda repo: repo.open_count + repo.merged_count, reverse=True),
                total_open=open_count,
                total_merged=merged_count,
            ),
            'velocity_stats': self._velocity(prs, cutoff, end, days),
        }

    def _velocity(self, prs, cutoff, end, days):
        daily = 0 < days <= 14
        stats = VelocityStats(granularity='day' if daily else 'week')
        if cutoff is None:
            if not prs:
                return stats
            earliest = min(pr['created_at'] for pr in prs)
            cutoff = min(earliest, self.today).replace(hour=0, minute=0, second=0, microsecond=0)
            days = (self.today - cutoff).days + 1

        def period_start(dt):
            start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
            return start if daily else start - timedelta(days=start.weekday())

        periods = {}
        current = period_start(cutoff)
        step = timedelta(days=1 if daily else 7)
        while current <= self.today:
            periods[current] = PeriodData(period_start=current)
            current += step

        for pr in prs:
            if cutoff <= pr['created_at'] < end:
                period = periods[period_start(pr['created_at'])]
                period.opened += 1
                period.lines_added += pr['additions']
                period.lines_removed += pr['deletions']
                stats.total_lines_changed += pr['additions'] + pr['deletions']
            if pr['merged_at'] and cutoff <= pr['merged_at'] < end:
                periods[period_start(pr['merged_at'])].merged += 1

        stats.period_data = list(periods.values())
        stats.avg_prs_per_period = sum(p.opened for p in stats.period_data) * step.days / days
        return stats
