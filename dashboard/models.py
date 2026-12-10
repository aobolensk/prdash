from django.db import models
from django.contrib.auth.models import User

from .fields import EncryptedCharField


class PersonalAccessToken(models.Model):
    """A GitHub Personal Access Token for API access.

    Supports both fine-grained tokens (github_pat_...) and classic PATs (ghp_...).
    Fine-grained tokens are recommended as they allow scoping to specific repos.
    """
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='github_pat')
    token = EncryptedCharField(max_length=512, help_text="GitHub fine-grained or classic token")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"PAT for {self.user.username}"

    def get_masked_token(self):
        """Return a masked version of the token for display."""
        if len(self.token) > 8:
            return f"{self.token[:4]}...{self.token[-4:]}"
        return "****"


class RepositoryProfile(models.Model):
    """A named repository list belonging to one user account."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='repository_profiles')
    name = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'name'], name='unique_user_repository_profile_name'),
        ]
        ordering = ['name', 'id']

    def __str__(self):
        return f"{self.name} for {self.user.username}"


class BrowserAccount(models.Model):
    """A GitHub identity available to switch to from one trusted browser."""

    browser_key_hash = models.CharField(max_length=64)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='browser_accounts')
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['browser_key_hash', 'user'],
                name='unique_browser_account_user',
            ),
        ]
        ordering = ['-last_used_at', 'id']

    def __str__(self):
        return f"{self.user.username} on browser {self.browser_key_hash[:8]}"


class TrackedRepository(models.Model):
    """A GitHub repository tracked by a user."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='tracked_repos')
    profile = models.ForeignKey(
        RepositoryProfile,
        on_delete=models.CASCADE,
        related_name='repositories',
    )
    owner = models.CharField(max_length=255, help_text="GitHub username or organization")
    name = models.CharField(max_length=255, help_text="Repository name")
    enabled = models.BooleanField(default=True, help_text="Whether to include in PR fetching")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name_plural = "Tracked repositories"
        constraints = [
            models.UniqueConstraint(
                fields=['profile', 'owner', 'name'],
                name='unique_profile_tracked_repository',
            ),
        ]
        ordering = ['owner', 'name']

    def save(self, *args, **kwargs):
        if self.profile_id is None and self.user_id is not None:
            self.profile, _ = RepositoryProfile.objects.get_or_create(
                user_id=self.user_id,
                name='Default',
            )
        elif self.profile_id is not None:
            profile_user_id = self.profile.user_id
            if self.user_id is not None and self.user_id != profile_user_id:
                raise ValueError('Tracked repository user must own its profile')
            self.user_id = profile_user_id
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.owner}/{self.name}"

    @property
    def full_name(self):
        return f"{self.owner}/{self.name}"


class PluginConfiguration(models.Model):
    """Per-user activation and settings for a discovered plugin."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='plugin_configurations')
    plugin_id = models.CharField(max_length=128)
    enabled = models.BooleanField(default=False)
    config = models.JSONField(default=dict, blank=True)
    granted_permissions = models.JSONField(default=list, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'plugin_id'],
                name='unique_user_plugin_configuration',
            ),
        ]
        ordering = ['plugin_id']

    def __str__(self):
        return f"{self.plugin_id} for {self.user.username}"


class PluginUserData(models.Model):
    """A plugin-owned JSON value scoped to a user and named collection."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='plugin_user_data')
    plugin_id = models.CharField(max_length=128)
    collection = models.CharField(max_length=64)
    key = models.CharField(max_length=128)
    value = models.JSONField()
    position = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'plugin_id', 'collection', 'key'],
                name='unique_plugin_user_data_key',
            ),
        ]
        ordering = ['collection', 'position', 'key']

    def __str__(self):
        return f"{self.plugin_id}:{self.collection}:{self.key} for {self.user.username}"


class PluginUserSecret(models.Model):
    """A plugin-owned secret string scoped to a user, encrypted at rest."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='plugin_user_secrets')
    plugin_id = models.CharField(max_length=128)
    key = models.CharField(max_length=64)
    value = EncryptedCharField(max_length=2048)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'plugin_id', 'key'],
                name='unique_plugin_user_secret_key',
            ),
        ]

    def __str__(self):
        return f"{self.plugin_id}:{self.key} for {self.user.username}"


class PullRequestReadState(models.Model):
    """Per-user read state for a pull request."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='pr_read_states')
    repo_full_name = models.CharField(max_length=511)
    pr_number = models.PositiveIntegerField()
    first_seen_updated_at = models.DateTimeField()
    read_updated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'repo_full_name', 'pr_number'],
                name='unique_user_pr_read_state',
            ),
        ]

    def __str__(self):
        return f"{self.repo_full_name}#{self.pr_number} for {self.user.username}"


AUTO_REFRESH_INTERVAL_CHOICES = [
    (1, '1 minute'), (2, '2 minutes'), (5, '5 minutes'), (10, '10 minutes'),
    (15, '15 minutes'), (30, '30 minutes'), (60, '1 hour'),
]

AUTO_REFRESH_CATEGORIES = [
    ('open', 'Open'),
    ('merged', 'Merged'),
    ('review_requests', 'Review Requests'),
    ('assigned', 'Assigned'),
    ('issues', 'Assigned Issues'),
]

PR_LIST_PAGE_SIZE_CHOICES = [
    (25, '25'), (50, '50'), (100, '100'), (0, 'All'),
]


class UserPreferences(models.Model):
    """User preferences for dashboard behavior."""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='preferences')
    auto_refresh_open = models.BooleanField(default=False)
    auto_refresh_merged = models.BooleanField(default=False)
    auto_refresh_review_requests = models.BooleanField(default=False)
    auto_refresh_assigned = models.BooleanField(default=False)
    auto_refresh_issues = models.BooleanField(default=False)
    auto_refresh_interval_open = models.PositiveIntegerField(
        default=5, choices=AUTO_REFRESH_INTERVAL_CHOICES
    )
    auto_refresh_interval_merged = models.PositiveIntegerField(
        default=5, choices=AUTO_REFRESH_INTERVAL_CHOICES
    )
    auto_refresh_interval_review_requests = models.PositiveIntegerField(
        default=5, choices=AUTO_REFRESH_INTERVAL_CHOICES
    )
    auto_refresh_interval_assigned = models.PositiveIntegerField(
        default=5, choices=AUTO_REFRESH_INTERVAL_CHOICES
    )
    auto_refresh_interval_issues = models.PositiveIntegerField(
        default=5, choices=AUTO_REFRESH_INTERVAL_CHOICES
    )
    pr_list_page_size = models.PositiveIntegerField(
        default=25, choices=PR_LIST_PAGE_SIZE_CHOICES
    )
    highlight_unread_prs = models.BooleanField(default=True)
    show_pr_suggestions = models.BooleanField(default=True)
    # Plugin PR list page tab id -> {'enabled': bool, 'interval': minutes}
    plugin_auto_refresh = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "User preferences"

    def __str__(self):
        return f"Preferences for {self.user.username}"

    TAB_CATEGORIES = {
        'open': 'open',
        'merged': 'merged',
        'review_requests': 'review_requests',
        'assigned': 'assigned',
        'issues': 'issues',
    }

    def _plugin_auto_refresh_for_tab(self, tab):
        entry = (self.plugin_auto_refresh or {}).get(tab)
        return entry if isinstance(entry, dict) else {}

    def _plugin_auto_refresh_interval(self, tab):
        interval = self._plugin_auto_refresh_for_tab(tab).get('interval')
        valid_intervals = [value for value, _ in AUTO_REFRESH_INTERVAL_CHOICES]
        return interval if interval in valid_intervals else 5

    def is_auto_refresh_enabled_for_tab(self, tab):
        """Check if auto-refresh is enabled for a specific tab."""
        category = self.TAB_CATEGORIES.get(tab)
        if category is None:
            return bool(self._plugin_auto_refresh_for_tab(tab).get('enabled'))
        return getattr(self, f'auto_refresh_{category}')

    def get_auto_refresh_interval_for_tab(self, tab):
        """Return the auto-refresh interval in minutes for a specific tab."""
        category = self.TAB_CATEGORIES.get(tab)
        if category is None:
            return self._plugin_auto_refresh_interval(tab)
        return getattr(self, f'auto_refresh_interval_{category}')

    def get_auto_refresh_interval_seconds_for_tab(self, tab):
        return self.get_auto_refresh_interval_for_tab(tab) * 60

    def get_auto_refresh_rows(self, plugin_pages=()):
        """Return per-tab-category auto-refresh settings for rendering in the preferences form."""
        rows = [
            {
                'category': category,
                'label': label,
                'enabled': getattr(self, f'auto_refresh_{category}'),
                'interval': getattr(self, f'auto_refresh_interval_{category}'),
                'interval_choices': AUTO_REFRESH_INTERVAL_CHOICES,
            }
            for category, label in AUTO_REFRESH_CATEGORIES
        ]
        rows.extend(
            {
                'category': page['tab'],
                'label': page['title'],
                'enabled': self.is_auto_refresh_enabled_for_tab(page['tab']),
                'interval': self.get_auto_refresh_interval_for_tab(page['tab']),
                'interval_choices': AUTO_REFRESH_INTERVAL_CHOICES,
            }
            for page in plugin_pages
        )
        return rows
