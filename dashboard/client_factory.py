"""Select the provider for each dashboard client interface."""

from .client import Client, StatsClient
from .github_client import GitHubClient


def get_client(user) -> Client:
    return GitHubClient(user)


def get_stats_client(user) -> StatsClient:
    return GitHubClient(user)
