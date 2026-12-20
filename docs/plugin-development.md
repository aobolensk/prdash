# Plugin development

A plugin is a Python object with metadata, `initialize`, and `shutdown`, loaded
inside its own worker subprocess from a local source manifest or an installed
wheel entry point. Set `PluginMetadata.api_version` to `3.3`. For source plugins,
set the manifest `api_version` to the same value.

## Minimal plugin

```python
from prdash.plugin_api import (
    PLUGIN_API_VERSION,
    PluginJsonResponse,
    PluginMetadata,
    RequestInfo,
)


class ExamplePlugin:
    metadata = PluginMetadata(
        plugin_id='example',
        name='Example',
        version='1.0.0',
        api_version=PLUGIN_API_VERSION,
        description='Small example plugin.',
    )

    def initialize(self, registrar):
        self.registrar = registrar
        registrar.register_route('hello', self.hello)
        registrar.register_service('message', self.message)

    def shutdown(self):
        pass

    def hello(self, request: RequestInfo, config):
        if request.user_id is None:
            return PluginJsonResponse({'error': 'Authentication required'}, status=401)
        return PluginJsonResponse({'message': 'hello', 'username': request.username})

    @staticmethod
    def message(args):
        return {'message': 'hello'}


plugin = ExamplePlugin()
```

Route callbacks receive `(request, config)`, where `request` is a `RequestInfo`
snapshot and `config` is the plugin configuration for the current user. They do
not receive Django request or response objects. Return a plugin API response such as
`PluginJsonResponse`, `PluginTemplateResponse`, `PluginRedirect`, or
`PluginNoContent`. Service handlers receive their JSON-compatible argument
mapping. Hook callbacks receive `(value, context, config)` and return the next
value. A hook failure leaves the previous value in place.
For pull request list hooks, `context` is a `PullRequestListContext`. Its
`request` field is also a `RequestInfo`; the other fields describe the active
tab, username, repository, query defaults, and current query.

`RequestInfo` contains:

| Field | Contents |
| --- | --- |
| `method`, `path` | HTTP method and path. |
| `query_params` | Query parameter values as strings. Repeated keys are collapsed to the last value. |
| `form_params` | POST form values as strings, with repeated keys collapsed to the last value. |
| `form_lists` | POST form values as lists, preserving repeated keys. |
| `body` | Decoded request body text for POST, PUT, or PATCH requests, otherwise an empty string. Use this to parse JSON request bodies. |
| `headers` | Only `HX-Request`, `HX-Target`, `HX-Trigger`, `Content-Type`, `Accept`, and `Sec-Fetch-Mode`. |
| `user_id`, `username`, `is_authenticated` | Basic user identity. `user_id` is `None` for unauthenticated requests. |

Cookies, sessions, arbitrary headers, and the live Django user object are not
included. Check `request.user_id` before calling registrar methods that take a
user id.

## Source layout

```text
my-plugin/
  prdash-plugin.json
  pyproject.toml
  src/
    my_prdash_plugin/
      __init__.py
      plugin.py
      templates/
```

`prdash-plugin.json`:

```json
{
  "id": "example",
  "name": "Example",
  "version": "1.0.0",
  "api_version": "3.3",
  "permissions": ["github.token"],
  "description": "Small example plugin.",
  "entrypoint": "my_prdash_plugin.plugin:plugin",
  "python_path": "src",
  "dependencies": ["other-plugin"],
  "dependency_versions": {"other-plugin": ">=1.2,<2"}
}
```

`dependency_versions` is optional. When present, keep each version specifier in
sync with the matching `PluginDependency` in plugin metadata. Settings can then
show the required and installed versions before the plugin is enabled.

Add the directory containing `my-plugin/` to `PRDASH_PLUGIN_PATHS`. Restart Django,
then enable Example under **Settings > Plugins**. Discovery reads only the JSON
manifest. The module is imported after activation.

## Wheel packaging

Add the matching entry point to `pyproject.toml`:

```toml
[build-system]
requires = ["setuptools>=77"]
build-backend = "setuptools.build_meta"

[project]
name = "my-prdash-plugin"
version = "1.0.0"
requires-python = ">=3.12"

[project.entry-points."prdash.plugins"]
example = "my_prdash_plugin.plugin:plugin"

[tool.setuptools.packages.find]
where = ["src"]

[tool.setuptools.package-data]
my_prdash_plugin = ["templates/*.html"]
```

Build and inspect the wheel:

```bash
python -m pip wheel --no-deps --wheel-dir dist .
unzip -l dist/my_prdash_plugin-1.0.0-py3-none-any.whl
```

Install the wheel into the prdash environment and restart Django. No source code
needs to be added to the main repository. Private package indexes, private wheel
files, and source-obscuring binary extensions are distribution choices outside
the framework.

Editable installs use the same wheel entry point:

```bash
python -m pip install -e /path/to/my-plugin
```

If a source manifest and an installed entry point have the same plugin id, the
configured source manifest takes precedence.

## UI resources

Package templates and register them by resource name:

```python
from prdash.plugin_api import TemplateResource, UIContribution

registrar.register_ui(UIContribution(
    slot='header.status',
    template=TemplateResource(
        package='my_prdash_plugin',
        path='templates/header.html',
    ),
))
```

Templates are rendered by the host and receive the normal Django template
context plus `plugin_id` and `plugin_config`. The optional `context_provider`
callback runs in the worker and receives `(request: RequestInfo, config)`. Public
slots are listed in `prdash.plugin_api` and the dashboard templates.

### Shared appearance

Plugin UI runs inside the host design system. Use shared classes such as `btn`,
`btn-primary`, `btn-secondary`, `input`, and `filter-select` for controls. Use
theme variables such as `--color-bg`, `--color-bg-secondary`, `--color-text`,
`--color-text-secondary`, `--color-border`, `--color-primary`,
`--color-success`, `--color-warning`, and `--color-danger` for plugin styles.
Use the matching `--color-*-soft` variables for tinted status backgrounds so
they adapt to light and dark themes. Avoid fixed page colors for plugin panels
and controls.

The core fuzzy search exposes a browser API after the
`prdash:pullRequestSearchReady` event:

```javascript
document.addEventListener('prdash:pullRequestSearchReady', function() {
    const search = window.prdash.pullRequestSearch;
    const state = search.getState();
    search.setState({
        open: true,
        include: {text: 'bug', pills: [{kind: 'label', value: 'urgent'}]},
        exclude: {text: '', pills: []},
        alternatives: [{
            include: {text: 'docs', pills: []},
            exclude: {text: '', pills: []}
        }]
    });
});
```

Each entry in the optional `alternatives` list is an extra include/exclude
pair, and a PR is shown when any pair matches. `getState()` returns this same
JSON-serializable structure. `setState()` returns `false` when the current page has no PR search UI. Plugins should store
this state unchanged and validate it again in their route handlers.

For request-specific UI data, pass a context provider when registering a
contribution. It receives `(request, config)` in the worker and returns a
mapping merged into the template context by the host:

```python
registrar.register_ui(UIContribution(
    slot='pr_list.filters',
    template=TemplateResource(package='my_prdash_plugin', path='templates/filters.html'),
    context_provider=lambda request, config: {'items': []},
))
```

`prdash.pr_search` applies the same search state on the server, for example to
filter PRs in a `pr_list.process` hook before ranking them:

```python
from prdash import pr_search

prs = [pr for pr in prs if pr_search.matches(pr, saved_state)]
```

`matches` follows the browser rules: free-text words match fuzzily, repo, label,
and author pills match exactly, and a state with `open` false matches every PR.

## PR list pages

A plugin can add its own PR list to the sidebar:

```python
from prdash.plugin_api import PR_SOURCE_OPEN_ALL, PluginPrListPage

registrar.register_pr_list_page(PluginPrListPage(
    name='triage',
    title='Triage',
    source=PR_SOURCE_OPEN_ALL,
))
```

The page is served at `/prs/_plugins/<plugin-id>/triage/` and its
`PullRequestListContext.active_tab` is `plugin:<plugin-id>:triage`. Hooks should
check the active tab before changing a page they do not own. The `open_all`
source lists open PRs of every author except the current user in the tracked
repositories. A `pr_list.query` hook can narrow it with
`fetch_options['updated_since']`, an ISO date such as `'2026-01-31'`, and should
add the same value to `cache_vary`. It can also narrow it to a search bar state
with `fetch_options['search']`. The GitHub search then only covers the repo and
label pills of the state, so the hook should add
`json.dumps(pr_search.fetch_scopes(state))` to `cache_vary`, and a
`pr_list.process` hook still applies `pr_search.matches` for free text and
author pills.

With `fetch_on_demand=True` the page does not query GitHub when it loads or
auto-refreshes. It renders the last fetched list, and a Fetch button (or the
refresh button) starts a background fetch whose progress the page shows. The
fetch request carries the page filter fields, so the `pr_list.query` hook sees
the same `query_params` and picks the same `fetch_options`. A fetch is kept per
`cache_vary`, and the browser dispatches `prdash:pullRequestsFetched` on
`document` when one completes.

A `pr_list.process` hook may reorder PRs and attach per-PR data under its own
plugin id:

```python
def process(prs, context, config):
    for pr in prs:
        pr['plugin_annotations']['my-plugin'] = {'score': 0.8}
    return sorted(prs, key=lambda pr: -pr['plugin_annotations']['my-plugin']['score'])
```

Card slot templates, such as `pr_card.badges`, read it as `plugin_annotation`.
PRs also carry `last_commit_at` and `review_status.last_reviewed_at`, a mapping
from reviewer login to the time of their latest review of any state.

## Sidebar panels

A plugin can add a sidebar view that is not a PR list, such as a tool or a
notes pane:

```python
from prdash.plugin_api import PluginSidebarPanel

registrar.register_route('notes', self.notes)
registrar.register_sidebar_panel(PluginSidebarPanel(name='notes', title='Notes', route='notes'))
```

The panel is served at `/prs/_panels/<plugin-id>/notes/` and shows the HTML of
the `notes` route, called with `GET`, in place of the PR list. The route
returns a `PluginTemplateResponse` with a fragment, not a full page, and any
other response is returned as is. The fragment is swapped in by HTMX, so its
scripts run on every load and must not depend on `DOMContentLoaded`. The Tabs
plugin keeps an open panel live while another tab is shown.

## Statistics

`fetch_prs_for_stats(user_id, repos, days)` returns compact records for open PRs
and PRs created or merged in the selected UTC calendar days, including today.
Use `is_open` to distinguish open PRs from unmerged closed PRs. Only open PRs
include the title, URL and CI state. Pass `-1` for all time.

`fetch_reviews_for_stats(user_id, repos, username, days)` counts each reviewer
once per PR with a submitted review in the same window. Turnaround covers PRs
whose first external review falls in the window. Both callbacks report failed
searches to the plugin so it can display an error and retry.

## Permissions

Declare elevated access in metadata and, for source plugins, the manifest. The
two must match:

```python
from prdash.plugin_api import PERMISSION_GITHUB_TOKEN

permissions=(PERMISSION_GITHUB_TOKEN,)
```

| Permission | Allows |
| --- | --- |
| `github.token` | `resolve_github_token` |
| `github.read` | `get_username`, `fetch_open_prs`, `fetch_merged_prs`, `fetch_prs_for_stats`, `fetch_reviews_for_stats` |
| `repos.read` | `list_tracked_repositories` |
| `plugins.call` | `call_service`, only for plugins listed in `dependencies` |
| `network` | Disclosure for own network requests, not enforced |

The user must approve the permissions in Settings. Calls without an approved
permission raise `PermissionError`.

## Dependencies and configuration

Declare Python dependencies under `[project].dependencies`. Declare another
plugin dependency in metadata:

```python
from prdash.plugin_api import PluginDependency

dependencies=(PluginDependency('other-plugin', '>=1.2,<2'),)
```

The user must enable both plugins. prdash does not activate dependencies
implicitly.

A source plugin that imports modules of another source plugin also lists it in
its manifest, which puts the dependency `python_path` on the worker import path:

```json
"dependencies": ["other-plugin"]
```

Deployment configuration is read once during initialization:

```python
self.timeout = registrar.deployment_config.get('timeout', 5)
```

Per-user configuration remains plugin-owned. Registrar methods take the integer
user id from `RequestInfo`, not a Django user object. Merge values before saving
because `update_user_config` replaces the stored mapping:

```python
user_id = request.user_id
if user_id is not None:
    config = registrar.get_user_config(user_id)
    registrar.update_user_config(user_id, {**config, 'timeout': 10})
```

Validate user values before saving them. Never place secrets in template context
or logs.

Use named user-data collections for user-created records rather than packing a
growing list into plugin configuration:

```python
user_id = request.user_id
if user_id is not None:
    registrar.set_user_data(user_id, 'saved_views', 'daily', {'query': {'author': 'octocat'}})
    saved_views = registrar.list_user_data(user_id, 'saved_views')
```

Collection names are simple identifiers and values must be JSON serializable.
Each key is unique for a user, plugin, and collection.

Collections can also preserve a user-selected order. Pass every current key in
its desired order:

```python
user_id = request.user_id
if user_id is not None:
    registrar.reorder_user_data(user_id, 'saved_views', ('daily', 'weekly'))
```

Store user-provided credentials as secrets instead of in plugin configuration.
Secret keys are simple identifiers and values are strings of at most 1024
characters, encrypted at rest:

```python
user_id = request.user_id
if user_id is not None:
    registrar.set_user_secret(user_id, 'api_key', submitted_key)
    api_key = registrar.get_user_secret(user_id, 'api_key')
    registrar.delete_user_secret(user_id, 'api_key')
```

Read a secret only when it is needed and never render the stored value back
into a form.
