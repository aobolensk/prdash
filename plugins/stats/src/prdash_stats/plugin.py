from prdash.plugin_api import (
    HEAD_SLOT,
    PERMISSION_GITHUB_READ,
    PERMISSION_REPOS_READ,
    PLUGIN_API_VERSION,
    PluginMetadata,
    PluginRedirect,
    PluginSidebarPanel,
    PluginTemplateResponse,
    TemplateResource,
    UIContribution,
)

from .stats_service import StatsService


PACKAGE = 'prdash_stats'
PERIODS = ('7', '14', '30', '90', '180', '365', 'all')


def _period(request):
    value = request.query_params.get('days')
    return value if value in PERIODS else '30'


class StatsPlugin:
    metadata = PluginMetadata(
        plugin_id='stats',
        name='Stats',
        version='1.0.0',
        api_version=PLUGIN_API_VERSION,
        permissions=(PERMISSION_GITHUB_READ, PERMISSION_REPOS_READ),
        description='PR velocity, review, health, and collaboration analytics.',
    )

    def initialize(self, registrar):
        self.registrar = registrar
        registrar.register_ui(UIContribution(
            slot=HEAD_SLOT,
            template=TemplateResource(PACKAGE, 'templates/head.html'),
        ))
        registrar.register_route('page', self.page)
        registrar.register_route('panel', self.panel)
        registrar.register_sidebar_panel(PluginSidebarPanel(name='stats', title='Stats', route='panel'))
        registrar.register_route('content', self.content)
        registrar.register_route('reviews', self.reviews)

    def shutdown(self):
        pass

    def page(self, request, config):
        return PluginRedirect(url=f'/prs/_panels/stats/stats/?days={_period(request)}')

    def panel(self, request, config):
        return PluginTemplateResponse(
            template=TemplateResource(PACKAGE, 'templates/page.html'),
            context={'period': _period(request), 'periods': PERIODS, 'ttl': StatsService.CACHE_TTL},
        )

    def _stats(self, request, section):
        repos = self.registrar.list_tracked_repositories(request.user_id, enabled_only=True)
        period = _period(request)
        days = -1 if period == 'all' else int(period)
        context = {'days': days, 'repos': repos}
        if repos:
            service = StatsService(self.registrar, request.user_id)
            try:
                context.update(service.get_stats(
                    [(repo['owner'], repo['name']) for repo in repos], days, section,
                    refresh=request.query_params.get('refresh') == '1',
                ))
            except Exception as error:
                context['error'] = str(error) or error.__class__.__name__
        return PluginTemplateResponse(
            template=TemplateResource(PACKAGE, f'templates/{section}.html'),
            context=context,
        )

    def content(self, request, config):
        return self._stats(request, 'content')

    def reviews(self, request, config):
        return self._stats(request, 'reviews')


plugin = StatsPlugin()
