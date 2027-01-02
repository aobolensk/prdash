"""Shared presentation and refresh handling for pull requests and assigned issues."""

from dataclasses import asdict
import hashlib
import json

from django.core.paginator import Paginator
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import patch_vary_headers

from .models import TrackedRepository


def sidebar_links(current_tab, repo, counts, pages, panels):
    selected = {'merged': 'my_prs', 'author_merged': 'author_prs'}.get(current_tab, current_tab)
    for tab, label, route in [
        ('my_prs', 'My PRs', 'pr_list'),
        ('author_prs', 'PRs by Author', 'author_pr_list'),
        ('review_requests', 'Review Requests', 'review_requests_list'),
        ('assigned', 'Assigned', 'assigned_list'),
        ('issues', 'Assigned Issues', 'assigned_issues_list'),
    ]:
        all_url = reverse(f'dashboard:{route}')
        url = all_url
        if repo and tab != selected and tab != 'author_prs':
            url = reverse(f'dashboard:repo_{route}', args=[repo.owner, repo.name])
        yield {
            'tab': tab, 'label': label, 'active': tab == selected, 'url': url, 'all_url': all_url,
            'show_count': tab in counts, 'count': counts.get(tab),
        }

    for items, route in [(pages, 'plugin_pr_list'), (panels, 'plugin_panel')]:
        for item in items:
            url = reverse(f'dashboard:{route}', args=[item['plugin_id'], item['name']])
            yield {
                'tab': item['tab'], 'label': item['title'], 'active': item['tab'] == selected,
                'url': url, 'all_url': url, 'panel': route == 'plugin_panel',
            }


def _state_links(tab, repo):
    if tab == 'issues':
        routes = [('Open', 'assigned_issues_list'), ('Closed', 'closed_assigned_issues_list')]
    elif tab in ('author', 'author_merged'):
        routes = [('Open', 'author_pr_list'), ('Merged', 'author_merged_pr_list')]
    elif tab in ('open', 'merged'):
        routes = [('Open', 'pr_list'), ('Merged', 'merged_pr_list')]
    else:
        return []

    prefix = 'dashboard:repo_' if repo else 'dashboard:'
    args = [repo.owner, repo.name] if repo else []
    return [(label, reverse(prefix + route, args=args)) for label, route in routes]


def list_context(request, prefs, tab, title, owner=None, repo=None):
    repos = TrackedRepository.objects.filter(user=request.user, profile=request.repository_profile)
    current_repo = get_object_or_404(repos, owner=owner, name=repo) if owner and repo else None
    state_query = request.GET.copy()
    state_query.pop('page', None)
    if current_repo:
        title = f'{title} - {current_repo.full_name}'
    return {
        'repos': repos,
        'current_repo': current_repo,
        'active_tab': tab,
        'current_tab': {'open': 'my_prs', 'author': 'author_prs'}.get(tab, tab),
        'current_url': request.path,
        'state_links': _state_links(tab, current_repo),
        'state_query': state_query.urlencode(),
        'page_title': f'{title} - PR Dashboard',
        'auto_refresh_enabled': prefs.is_auto_refresh_enabled_for_tab(tab),
        'auto_refresh_interval': prefs.get_auto_refresh_interval_seconds_for_tab(tab),
        'auto_refresh_interval_mins': prefs.get_auto_refresh_interval_for_tab(tab),
    }


def paginate(request, items, page_size):
    if not page_size:
        return items, None
    paginator = Paginator(items, page_size)
    try:
        number = int(request.GET.get('page', 1))
    except ValueError:
        number = 1
    page = paginator.page(max(1, min(number, paginator.num_pages)))
    return page.object_list, page


def list_render_hash(request, context, items, **extra):
    page = context['page_obj']
    payload = {
        'path': request.get_full_path(),
        'items': [asdict(item) for item in items],
        'total': context['total_count'],
        'page': (page.number, page.paginator.num_pages) if page else None,
        'refresh': (context['auto_refresh_enabled'], context['auto_refresh_interval']),
        **extra,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def render_list_partial(request, context):
    repo = context['current_repo']
    triggers = {
        'tabChanged': context['current_tab'],
        'pageTitle': context['page_title'],
        'repoChanged': repo.full_name if repo else '',
    }
    if context.get('issue_page'):
        template = 'dashboard/partials/_issue_content.html'
        content_hash = context['issue_render_hash']
        triggers['issueStateChanged'] = context['issue_state']
    else:
        template = 'dashboard/partials/_pr_content.html'
        content_hash = context['pr_render_hash']
        triggers['staleData'] = context['stale_data']
        triggers['prCounts'] = context['pr_counts']
    if not context.get('stale_data') and not context.get('pr_fetch'):
        triggers['refreshedAt'] = timezone.now().isoformat()
    if context['errors']:
        triggers['showErrors'] = context['errors']
    if context['warnings']:
        triggers['showWarnings'] = context['warnings']

    # Navigation always needs a body, even if a different tab rendered the same items.
    poll = request.headers.get('HX-Trigger') == 'auto-refresh-container'
    if poll and request.headers.get('X-PR-Render-Hash') == content_hash:
        response = HttpResponse(status=204)
        response['HX-Reswap'] = 'none'
    else:
        response = render(request, template, context)
    patch_vary_headers(response, ['HX-Request'])
    response['HX-Trigger'] = json.dumps(triggers)
    return response
