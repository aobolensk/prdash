# Plugin architecture

prdash has a subprocess-based plugin API. Discovery is separate from loading:
installed code is visible in Settings, but it is not imported or executed until a
user explicitly enables it. The Django host communicates with each plugin worker
over a JSON protocol on standard input and output.

## Components

- `prdash.plugin_api` is the public, versioned author interface.
- `dashboard.plugin_manager` owns discovery, registrations, isolation, and dispatch.
- `PluginConfiguration` stores per-user activation and plugin-owned JSON settings.
- `PluginUserData` stores plugin-owned, named collections of per-user JSON values.
- `PluginUserSecret` stores plugin-owned, per-user secret strings encrypted at rest.
- `plugins/` contains the reference implementations. It is not core code.

The current API version is `3.3`. A plugin API with the same major version is
compatible. A future incompatible contract will use a new major version.

## Lifecycle

| Phase | Behavior |
| --- | --- |
| Discovery | Every Django process scans configured source manifests and the `prdash.plugins` entry-point group during startup. Plugin implementation modules are not imported. |
| Loading | The first request that activates an enabled plugin, or the Settings save that enables it, starts a worker subprocess and imports the entry point there. |
| Validation | prdash checks plugin identity and version against discovered metadata, API major version, installed dependencies, dependency versions, and explicit activation of plugin dependencies. |
| Initialization | The worker calls `initialize(registrar)`, then reports its metadata, hooks, UI contributions, routes, and services to the host. |
| Execution | Only plugins enabled for the current user participate. Calls and results cross the worker protocol as JSON. Hook order is priority first and plugin id second. |
| Shutdown | When a Settings save leaves no users with a plugin enabled, the handling Django process calls `shutdown()` and terminates its worker. A process restart also ends its workers. |
| Unloading | The worker process exits, so its imported plugin modules and registrations are discarded. |

If a plugin is removed from source paths or uninstalled, the next Django restart no
longer discovers or loads it. A stale user configuration is ignored.

## Capabilities

Plugins register through the scoped registrar passed to `initialize`:

- Hooks transform a value at a documented hook such as `pr_list.query` or
  `pr_list.process`.
- UI contributions render packaged Django templates in documented slots such as
  `head`, `header.status`, `pr_list.filters`, `pr_card.actions`, `pr_card.meta`,
  `pr_card.badges`, or `settings`. A contribution can provide request-specific
  template context without adding a core view contract.
- Routes are reached through the core dispatcher at
  `/plugins/<plugin-id>/<route>/`; a disabled plugin route returns 404.
- Services expose plugin-owned operations under names scoped by plugin id.
  Arguments and results cross the worker boundary as JSON-compatible values.
- PR list pages add a sidebar view served by the core PR list at
  `/prs/_plugins/<plugin-id>/<name>/`. The page runs the usual `pr_list` hooks
  with active tab `plugin:<plugin-id>:<name>` and has its own auto-refresh
  setting. The page `source` picks the core fetcher, currently `open_all`.
  A `fetch_on_demand` page renders a cached snapshot and only fetches when the
  user asks, in a host background thread whose progress the page polls at
  `/prs/_plugins/<plugin-id>/<name>/fetch/`.
- Sidebar panels add a sidebar view at `/prs/_panels/<plugin-id>/<name>/` that
  shows the HTML of a plugin route in place of a PR list, with active tab
  `plugin:<plugin-id>:<name>`.
- A `pr_list.process` hook may attach JSON data to a PR under
  `plugin_annotations[<plugin-id>]`. The host keeps only the calling plugin key.
  Annotations are part of the PR render hash, so a changed annotation re-renders
  the list on the next poll.

Commands are not a plugin runtime capability. Lazy, per-user activation
does not fit Django command discovery through `INSTALLED_APPS`. A plugin that needs
a standalone command can publish a standard Python console script. A generic
plugin-command dispatcher can be added later without changing the current
interfaces.

## Activation and configuration

Activation is per user and defaults to disabled. The enabled set is stored in the
database and therefore gates execution consistently across Django workers. A
worker starts when Settings enables a plugin or a request first needs it.

There are two configuration scopes:

- Deployment values live in `PRDASH_PLUGIN_CONFIG` and are exposed as
  `registrar.deployment_config`.
- Per-user values live in `PluginConfiguration.config`. A plugin reads and
  validates them through `registrar.get_user_config(user_id)` and
  `registrar.update_user_config(user_id, values)`. The user id comes from the
  request snapshot. A plugin can contribute its own form to the `settings` slot
  and handle it through a registered route. The form renders on the plugin
  settings subpage at `/settings/plugins/<plugin-id>/`.
- User-owned collections live in `PluginUserData`. A plugin uses
  `list_user_data`, `get_user_data`, `set_user_data`, `delete_user_data`, and
  `reorder_user_data` with a plugin-defined collection name and key. The core
  stores opaque JSON and does not impose a schema, so this supports saved views,
  rules, bookmarks, and similar user-created plugin data.
- User-owned secrets, such as third-party API keys, live in `PluginUserSecret`.
  A plugin uses `get_user_secret`, `set_user_secret`, and `delete_user_secret`
  with a plugin-defined key. Values are encrypted with a key derived from the
  Django `SECRET_KEY`, so plugins never handle encryption keys themselves.

The framework intentionally does not interpret arbitrary plugin schemas.

## Dependencies and compatibility

Python library dependencies belong in wheel metadata and are resolved by `pip`.
Dependencies on other plugins use `PluginDependency(plugin_id, version_specifier)`.
The dependency must be installed and explicitly enabled for the same user. Version
specifiers use the standard Python packaging syntax.

A source manifest may list plugin ids under `"dependencies"`. Their `python_path`
directories are added to the worker import path after the plugin own path, so the
plugin can import modules of a dependency. Wheel plugins share the environment
and do not need this.

Source manifests expose compatibility metadata without importing implementation
code. Wheel plugins are checked again when their entry point is loaded.

## Permissions

Callbacks that expose GitHub credentials or data, tracked repositories, or other
plugins require a permission declared in `PluginMetadata.permissions` (and in the
source manifest) and approved by the user in Settings. A plugin whose declared
permissions are not all approved is treated as disabled until the user approves
them again, for example after an update adds one. A plugin may call services only
of plugins it lists in `dependencies`. The `network` permission is disclosure
only, because the worker is not an OS sandbox.

Settings shows each plugin permissions, and for a plugin with unmet dependencies
shows which dependency is disabled, missing, or failed. Approved permissions are
stored in `PluginConfiguration.granted_permissions`.

## Failure boundaries

Discovery, loading, initialization, shutdown, each hook call, each UI contribution,
and each route dispatch have separate exception boundaries. A failure is logged,
the broken contribution is skipped, and the main request continues where a safe
fallback exists. Route failures return an empty 500 response. Load failures appear
in Settings.

These boundaries protect availability, not confidentiality. The host does not
pass live Django objects through the plugin API. Plugin code may still import
packages available to the worker, and subprocesses run with the host operating
system account permissions. The worker boundary is not an operating system
sandbox.

## Worker process and callbacks

Each enabled plugin has a worker process managed by the Django host. Plugin code
uses the versioned `prdash.plugin_api` objects. The host sends calls to the worker
and services registrar operations, such as reading plugin configuration,
accessing plugin-owned user data, looking up tracked repositories, or fetching
GitHub data. These operations return JSON-compatible values rather than Django
model instances.

Routes and UI context providers receive a `RequestInfo` snapshot with the HTTP
method, path, query and form values, selected headers, body text, and basic user
identity. They do not receive the Django request, session, cookies, or response
objects. Route handlers return API response objects such as
`PluginJsonResponse` or `PluginTemplateResponse`. UI templates are packaged with
the plugin and rendered by the host Django process.

## Testing

Core tests cover discovery without import, explicit activation, compatibility
rejection, worker dispatch, hook and route isolation, service lookup, shutdown,
and settings integration. Each plugin should additionally test:

1. Metadata and registration.
2. Every hook with plain contract objects.
3. Packaged templates and routes through Django integration tests.
4. Both source-manifest loading and a built wheel containing entry-point metadata
   and template resources.

## Initial migration

The extraction was performed in these increments:

1. Add the public API, discovery registry, user activation model, generic route,
   and UI slots.
2. Replace core filter parsing and sorting with the `pr_list.query` and
   `pr_list.process` hooks.
3. Move filter HTML and behavior into `prdash-pull-request-filters`.
4. Replace the fixed header endpoint with a plugin UI slot and route.
5. Move status polling, templates, and styles into `prdash-github-status`.
6. Remove the core `show_github_status` field. Both plugins now start disabled so
   existing users must make the requested explicit activation choice.
7. Move the Stats page, its HTMX partials, and `StatsService` into `prdash-stats`,
   contributing its header nav icon through the existing `header.status` slot.

The old reviewed and approved review-request URLs remain as redirects to the
filter query form.
