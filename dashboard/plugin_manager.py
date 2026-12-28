"""Discovery and process isolation for prdash plugins.

Each enabled plugin runs in its own subprocess (prdash/plugin_worker.py),
started here and driven over a small JSON-over-pipes protocol
(prdash/plugin_protocol.py). The worker entry point itself does not import
Django or the dashboard package. Plugin code can still import packages available to the worker and runs
with the host operating system account permissions, so the worker is not an OS
sandbox. The host enforces user scope through the callback surface below.
"""

from collections.abc import Mapping
from dataclasses import asdict
from functools import lru_cache
from importlib import metadata
import json
import logging
from pathlib import Path
import re
import subprocess
import sys
from threading import RLock, Thread
import time

from django.conf import settings
from django.db import OperationalError, ProgrammingError, transaction
from django.db.models import Max
from django.http import (
    Http404,
    HttpResponse,
    HttpResponsePermanentRedirect,
    HttpResponseRedirect,
    HttpResponseServerError,
    JsonResponse,
    RawPostDataException,
)
from django.template import engines
from django.utils.safestring import mark_safe
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from prdash.plugin_api import (
    PERMISSION_GITHUB_READ,
    PERMISSION_GITHUB_TOKEN,
    PERMISSION_PLUGINS_CALL,
    PERMISSION_REPOS_READ,
    PERMISSIONS,
    PLUGIN_API_VERSION,
    PR_LIST_PROCESS_HOOK,
    PR_LIST_QUERY_HOOK,
    PluginDependency,
    PluginMetadata,
    PluginUserData,
    PullRequestQuery,
)
from prdash.plugin_protocol import ProtocolError, read_message, write_message

logger = logging.getLogger(__name__)

ENTRY_POINT_GROUP = 'prdash.plugins'
SOURCE_MANIFEST = 'prdash-plugin.json'
IDENTIFIER_PATTERN = re.compile(r'^[a-z0-9][a-z0-9_-]*$')
ASSET_NAME_PATTERN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]*$')
MAX_SECRET_LENGTH = 1024

DEFAULT_CALL_TIMEOUT = getattr(settings, 'PRDASH_PLUGIN_CALL_TIMEOUT', 10.0)
DEFAULT_ROUTE_TIMEOUT = getattr(settings, 'PRDASH_PLUGIN_ROUTE_TIMEOUT', 120.0)
SHUTDOWN_TIMEOUT = 5.0

_SAFE_REQUEST_HEADERS = {
    'HX-Request', 'HX-Target', 'HX-Trigger', 'Content-Type', 'Accept', 'Sec-Fetch-Mode',
}
_USER_SCOPED_CALLBACKS = frozenset({
    'get_user_config', 'update_user_config',
    'list_user_data', 'get_user_data', 'set_user_data',
    'delete_user_data', 'reorder_user_data',
    'get_user_secret', 'set_user_secret', 'delete_user_secret',
    'resolve_github_token', 'list_tracked_repositories',
    'call_service', 'get_username', 'fetch_open_prs',
    'fetch_merged_prs', 'fetch_prs_for_stats', 'fetch_reviews_for_stats',
})
_CALLBACK_PERMISSIONS = {
    'resolve_github_token': PERMISSION_GITHUB_TOKEN,
    'get_username': PERMISSION_GITHUB_READ,
    'fetch_open_prs': PERMISSION_GITHUB_READ,
    'fetch_merged_prs': PERMISSION_GITHUB_READ,
    'fetch_prs_for_stats': PERMISSION_GITHUB_READ,
    'fetch_reviews_for_stats': PERMISSION_GITHUB_READ,
    'list_tracked_repositories': PERMISSION_REPOS_READ,
    'call_service': PERMISSION_PLUGINS_CALL,
}


@lru_cache(maxsize=256)
def _compile_template(source):
    """Keyed by source, so edited plugin templates miss the cache."""
    return engines['django'].from_string(source)


class PluginActivationError(RuntimeError):
    """A user-specific activation problem, such as a disabled dependency."""


class PluginCallError(RuntimeError):
    """A plugin worker failed to complete a call (crashed, timed out, or errored)."""


class PluginWorkerGone(PluginCallError):
    """The worker died before this call started, typically while it waited on the worker lock."""


class PluginDescriptor:
    """Metadata available without starting a plugin's worker process."""

    def __init__(
        self, plugin_id, name, version, description, entrypoint, source,
        *, api_version=None, python_path=None, asset_root=None, load_error=None,
        dependency_ids=(), dependency_versions=None, permissions=None,
    ):
        self.plugin_id = plugin_id
        self.name = name
        self.version = version
        self.description = description
        self.entrypoint = entrypoint
        self.source = source
        self.api_version = api_version
        self.python_path = python_path
        self.asset_root = asset_root
        self.load_error = load_error
        # From the manifest, so import paths exist before plugin code runs.
        self.dependency_ids = tuple(dependency_ids)
        self.dependency_versions = dict(dependency_versions or {})
        # None until known: entry point plugins declare permissions only once loaded.
        self.permissions = None if permissions is None else tuple(permissions)


class _WorkerHandle:
    """A running plugin worker process and its registration manifest."""

    def __init__(self, plugin_id, popen):
        self.plugin_id = plugin_id
        self.popen = popen
        self.lock = RLock()
        self.metadata = None
        self.manifest = None
        self.fingerprint = None
        self.fingerprint_checked_at = 0.0
        self.dead = False
        self._next_id = 0

    def next_call_id(self):
        self._next_id += 1
        return self._next_id


class PluginManager:
    """Process-local registry backed by per-user activation state."""

    def __init__(self):
        self.descriptors: dict[str, PluginDescriptor] = {}
        self.discovery_errors: list[str] = []
        self._workers: dict[str, _WorkerHandle] = {}
        self._loading: set[str] = set()
        self._activation_errors: dict[tuple[frozenset[str], str], str] = {}
        self._lock = RLock()

    # -- Discovery -----------------------------------------------------

    def discover(self):
        """Discover source manifests and installed entry points without loading plugins."""
        with self._lock:
            self._shutdown_all()
            self.descriptors = {}
            self.discovery_errors = []
            self._activation_errors = {}
            self._discover_sources()
            self._discover_entry_points()
        return self.descriptors

    def _discover_sources(self):
        plugin_paths = getattr(settings, 'PRDASH_PLUGIN_PATHS', ())
        for configured_path in plugin_paths:
            root = Path(configured_path)
            if not root.exists():
                continue
            for manifest_path in sorted(root.glob(f'*/{SOURCE_MANIFEST}')):
                try:
                    data = json.loads(manifest_path.read_text(encoding='utf-8'))
                    descriptor = PluginDescriptor(
                        plugin_id=data['id'],
                        name=data['name'],
                        version=data['version'],
                        description=data.get('description', ''),
                        entrypoint=data['entrypoint'],
                        source=str(manifest_path.parent),
                        api_version=data.get('api_version'),
                        python_path=(manifest_path.parent / data.get('python_path', '.')).resolve(),
                        asset_root=self._package_path(
                            (manifest_path.parent / data.get('python_path', '.')).resolve(),
                            data['entrypoint'],
                        ),
                        dependency_ids=self._manifest_dependency_ids(data),
                        dependency_versions=self._manifest_dependency_versions(data),
                        permissions=self._manifest_permissions(data),
                    )
                    self._add_descriptor(descriptor)
                except (OSError, ValueError, KeyError, TypeError) as error:
                    message = f'Invalid plugin manifest {manifest_path}: {error}'
                    logger.warning(message)
                    self.discovery_errors.append(message)

    @staticmethod
    def _manifest_dependency_ids(data):
        dependency_ids = data.get('dependencies', [])
        if not isinstance(dependency_ids, list) or not all(
            isinstance(item, str) and IDENTIFIER_PATTERN.fullmatch(item) for item in dependency_ids
        ):
            raise ValueError('"dependencies" must be a list of plugin ids')
        return tuple(dependency_ids)

    @staticmethod
    def _manifest_dependency_versions(data):
        dependency_versions = data.get('dependency_versions', {})
        dependency_ids = data.get('dependencies', [])
        if (
            not isinstance(dependency_versions, dict)
            or not all(
                dependency_id in dependency_ids
                and isinstance(version, str)
                for dependency_id, version in dependency_versions.items()
            )
        ):
            raise ValueError('"dependency_versions" must map dependency ids to version specifiers')
        try:
            for version in dependency_versions.values():
                SpecifierSet(version)
        except InvalidSpecifier as error:
            raise ValueError(f'Invalid dependency version specifier: {error}') from error
        return dependency_versions

    @staticmethod
    def _manifest_permissions(data):
        permissions = data.get('permissions', [])
        if not isinstance(permissions, list) or not all(item in PERMISSIONS for item in permissions):
            raise ValueError(f'"permissions" must be a list of: {", ".join(PERMISSIONS)}')
        return tuple(permissions)

    def _dependency_python_paths(self, descriptor):
        paths = []
        for dependency_id in descriptor.dependency_ids:
            dependency = self.descriptors.get(dependency_id)
            if dependency is not None and dependency.python_path:
                paths.append(str(dependency.python_path))
        return paths

    def _discover_entry_points(self):
        for entry_point in metadata.entry_points(group=ENTRY_POINT_GROUP):
            distribution = entry_point.dist
            dist_metadata = distribution.metadata if distribution else {}
            descriptor = PluginDescriptor(
                plugin_id=entry_point.name,
                name=dist_metadata.get('Name', entry_point.name),
                version=distribution.version if distribution else '0',
                description=dist_metadata.get('Summary', ''),
                entrypoint=entry_point.value,
                source=f'Python distribution {dist_metadata.get("Name", entry_point.name)}',
                asset_root=self._distribution_package_path(distribution, entry_point.value),
            )
            self._add_descriptor(descriptor, source_precedence=False)

    def _add_descriptor(self, descriptor, *, source_precedence=True):
        if not IDENTIFIER_PATTERN.fullmatch(descriptor.plugin_id):
            raise ValueError(f'Invalid plugin id: {descriptor.plugin_id!r}')
        existing = self.descriptors.get(descriptor.plugin_id)
        if existing:
            if source_precedence:
                message = f'Duplicate plugin id {descriptor.plugin_id!r}'
                logger.warning(message)
                self.discovery_errors.append(message)
            return
        self.descriptors[descriptor.plugin_id] = descriptor

    @staticmethod
    def _package_name(entrypoint):
        module_name = entrypoint.partition(':')[0]
        return module_name.rpartition('.')[0] or module_name

    @classmethod
    def _package_path(cls, root, entrypoint):
        return Path(root).joinpath(*cls._package_name(entrypoint).split('.'))

    @classmethod
    def _distribution_package_path(cls, distribution, entrypoint):
        if distribution is None:
            return None
        return Path(distribution.locate_file(cls._package_name(entrypoint).replace('.', '/')))

    def asset_path(self, plugin_id, asset_name):
        if not ASSET_NAME_PATTERN.fullmatch(asset_name):
            raise Http404
        descriptor = self.descriptors.get(plugin_id)
        if descriptor is None or descriptor.asset_root is None:
            raise Http404
        static_root = (Path(descriptor.asset_root) / 'static').resolve()
        asset_path = (static_root / asset_name).resolve()
        if (
            asset_path.parent != static_root
            or asset_path.suffix.lower() != '.js'
            or not asset_path.is_file()
        ):
            raise Http404
        return asset_path

    FINGERPRINT_CHECK_INTERVAL = 1.0

    @staticmethod
    def _source_fingerprint(descriptor):
        if not descriptor.python_path:
            return None
        root = Path(descriptor.python_path)
        if not root.exists():
            return None
        latest = 0
        for pattern in ('*.py', '*.html', '*.js', '*.css'):
            for path in root.rglob(pattern):
                try:
                    latest = max(latest, path.stat().st_mtime_ns)
                except OSError:
                    continue
        return latest

    def _worker_stale(self, worker, descriptor):
        """Debounced dev-mode check: has the plugin source changed since this worker was
        spawned? Debounced per worker since load() runs on every hook/route/service dispatch,
        including recursively for each dependency. Skips the check (without consuming the
        debounce window) while the worker is mid-call, so a stale worker is never torn down
        while load() holds self._lock and the caller would otherwise block on worker.lock."""
        now = time.monotonic()
        if now - worker.fingerprint_checked_at < self.FINGERPRINT_CHECK_INTERVAL:
            return False
        if not worker.lock.acquire(blocking=False):
            return False
        worker.lock.release()
        worker.fingerprint_checked_at = now
        return self._source_fingerprint(descriptor) != worker.fingerprint

    @staticmethod
    def _api_compatible(required):
        if not required:
            return True
        return required.split('.', 1)[0] == PLUGIN_API_VERSION.split('.', 1)[0]

    # -- Worker process lifecycle ---------------------------------------

    @staticmethod
    def _spawn_worker(descriptor):
        popen = subprocess.Popen(
            [sys.executable, '-m', 'prdash.plugin_worker'],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        PluginManager._drain_stderr(descriptor.plugin_id, popen.stderr)
        return _WorkerHandle(descriptor.plugin_id, popen)

    @staticmethod
    def _drain_stderr(plugin_id, stderr):
        def run():
            for line in iter(stderr.readline, b''):
                logger.warning('Plugin %s stderr: %s', plugin_id, line.decode('utf-8', errors='replace').rstrip())
            stderr.close()

        Thread(target=run, daemon=True).start()

    def _terminate_worker(self, worker):
        if worker.popen.poll() is not None:
            return
        try:
            with worker.lock:
                try:
                    self._call(worker, 'shutdown', {}, timeout=SHUTDOWN_TIMEOUT)
                except PluginCallError:
                    pass
        finally:
            worker.dead = True
            worker.popen.terminate()
            try:
                worker.popen.wait(timeout=SHUTDOWN_TIMEOUT)
            except subprocess.TimeoutExpired:
                worker.popen.kill()
                worker.popen.wait(timeout=SHUTDOWN_TIMEOUT)

    def _call_loop(self, worker, call_id, timeout, callback_user_id=None, callback_profile_id=None):
        """Yield stream_chunks, result via StopIteration.value. Timeout resets per message: max-silence, not total."""
        while True:
            message = read_message(worker.popen.stdout, timeout=timeout)
            msg_type = message.get('type')
            if msg_type == 'result':
                if message.get('id') != call_id:
                    raise ProtocolError('Plugin worker response id mismatch')
                if not message.get('ok', False):
                    raise PluginCallError(message.get('error') or 'Plugin call failed')
                return message.get('result', {})
            if msg_type == 'callback':
                self._service_callback(worker, message, callback_user_id, callback_profile_id)
                continue
            if msg_type == 'stream_chunk':
                yield message.get('chunk', {})
                continue
            raise ProtocolError(f'Unexpected plugin worker message type: {msg_type!r}')

    def _call(
        self, worker, op, params, timeout=DEFAULT_CALL_TIMEOUT, callback_user_id=None,
        callback_profile_id=None,
    ):
        with worker.lock:
            if worker.dead:
                raise PluginWorkerGone('Plugin worker is no longer running')
            call_id = worker.next_call_id()
            try:
                write_message(worker.popen.stdin, {
                    'type': 'call', 'id': call_id, 'op': op, 'params': params,
                })
                loop = self._call_loop(worker, call_id, timeout, callback_user_id, callback_profile_id)
                while True:
                    try:
                        next(loop)
                    except StopIteration as stop:
                        return stop.value
            except (ProtocolError, OSError) as error:
                worker.dead = True
                raise PluginCallError(str(error)) from error

    def _call_streaming(
        self, worker, op, params, timeout=DEFAULT_CALL_TIMEOUT, callback_user_id=None,
        callback_profile_id=None,
    ):
        """Like _call, but yields ('chunk', dict) per chunk then ('result', dict); holds worker.lock until the
        caller fully consumes or closes it."""
        with worker.lock:
            if worker.dead:
                raise PluginWorkerGone('Plugin worker is no longer running')
            call_id = worker.next_call_id()
            try:
                write_message(worker.popen.stdin, {
                    'type': 'call', 'id': call_id, 'op': op, 'params': params,
                })
                loop = self._call_loop(worker, call_id, timeout, callback_user_id, callback_profile_id)
                while True:
                    try:
                        chunk = next(loop)
                    except StopIteration as stop:
                        yield ('result', stop.value)
                        return
                    yield ('chunk', chunk)
            except (ProtocolError, OSError) as error:
                worker.dead = True
                raise PluginCallError(str(error)) from error

    def _service_callback(self, worker, message, callback_user_id=None, callback_profile_id=None):
        callback_id = message.get('id')
        try:
            result = self._handle_callback(
                worker,
                message.get('op'),
                message.get('params') or {},
                callback_user_id,
                callback_profile_id,
            )
            write_message(worker.popen.stdin, {
                'type': 'callback_result', 'id': callback_id, 'ok': True, 'result': result,
            })
        except Exception as error:
            write_message(worker.popen.stdin, {
                'type': 'callback_result', 'id': callback_id, 'ok': False,
                'error': str(error) or error.__class__.__name__,
            })

    def _check_callback_permission(self, worker, op, params, user):
        required = _CALLBACK_PERMISSIONS.get(op)
        if required is None:
            return
        plugin_id = worker.plugin_id
        descriptor = self.descriptors.get(plugin_id)
        declared = worker.metadata.permissions if worker.metadata else (
            descriptor.permissions if descriptor and descriptor.permissions else ()
        )
        state = self._state_map(user).get(plugin_id)
        if required not in declared or required not in set(state.granted_permissions or () if state else ()):
            raise PermissionError(f'Plugin {plugin_id!r} lacks the {required!r} permission')
        if op == 'call_service' and params['plugin_id'] not in {
            dependency.plugin_id for dependency in (worker.metadata.dependencies if worker.metadata else ())
        }:
            raise PermissionError(
                f'Plugin {plugin_id!r} may only call services of plugins it depends on'
            )

    def _handle_callback(self, worker, op, params, callback_user_id=None, callback_profile_id=None):
        """Execute one callback for the active host user and this worker's plugin_id."""
        plugin_id = worker.plugin_id
        if op not in _USER_SCOPED_CALLBACKS:
            raise ValueError(f'Unknown plugin callback: {op}')
        if callback_user_id is None:
            raise PermissionError('User-scoped plugin callbacks require an active user')
        user = self._get_user(callback_user_id)
        self._check_callback_permission(worker, op, params, user)

        if op == 'get_user_config':
            return {'config': self.get_user_config(user, plugin_id)}
        if op == 'update_user_config':
            self.update_user_config(user, plugin_id, params['values'])
            return {}
        if op == 'list_user_data':
            items = self.list_user_data(user, plugin_id, params['collection'])
            return {'items': [self._user_data_to_dict(item) for item in items]}
        if op == 'get_user_data':
            item = self.get_user_data(user, plugin_id, params['collection'], params['key'])
            return {'item': self._user_data_to_dict(item) if item else None}
        if op == 'set_user_data':
            item = self.set_user_data(
                user, plugin_id, params['collection'], params['key'], params['value']
            )
            return {'item': self._user_data_to_dict(item)}
        if op == 'delete_user_data':
            deleted = self.delete_user_data(user, plugin_id, params['collection'], params['key'])
            return {'deleted': deleted}
        if op == 'reorder_user_data':
            self.reorder_user_data(user, plugin_id, params['collection'], params['keys'])
            return {}
        if op == 'get_user_secret':
            return {'value': self.get_user_secret(user, plugin_id, params['key'])}
        if op == 'set_user_secret':
            self.set_user_secret(user, plugin_id, params['key'], params['value'])
            return {}
        if op == 'delete_user_secret':
            return {'deleted': self.delete_user_secret(user, plugin_id, params['key'])}
        if op == 'resolve_github_token':
            from .github_client import GitHubClient
            return {'token': GitHubClient(user)._get_token()}
        if op == 'list_tracked_repositories':
            from .models import RepositoryProfile, TrackedRepository
            profile = RepositoryProfile.objects.filter(user=user, id=callback_profile_id).first()
            if profile is None:
                profile = RepositoryProfile.objects.filter(user=user).first()
            repos = TrackedRepository.objects.filter(user=user, profile=profile)
            if params.get('enabled_only'):
                repos = repos.filter(enabled=True)
            return {'repos': [
                {'owner': repo.owner, 'name': repo.name, 'enabled': repo.enabled}
                for repo in repos
            ]}
        if op == 'call_service':
            result = self.get_service(
                user, params['plugin_id'], params['name'], params.get('args', {}),
                callback_profile_id=callback_profile_id,
            )
            return {'result': result}
        if op == 'get_username':
            from .github_client import GitHubClient
            return {'username': GitHubClient(user).get_username()}
        if op == 'fetch_open_prs':
            from .github_client import GitHubClient
            repos = [tuple(repo) for repo in params['repos']]
            prs = GitHubClient(user).get_all_user_prs(repos, params.get('author'))
            return {'prs': [asdict(pr) for pr in prs]}
        if op == 'fetch_merged_prs':
            from .github_client import GitHubClient
            repos = [tuple(repo) for repo in params['repos']]
            prs = GitHubClient(user).get_all_merged_prs(repos, params.get('author'))
            return {'prs': [asdict(pr) for pr in prs]}
        if op == 'fetch_prs_for_stats':
            from .github_client import GitHubClient
            repos = [tuple(repo) for repo in params['repos']]
            return {'prs': GitHubClient(user).get_prs_for_stats(repos, params.get('days', 30))}
        if op == 'fetch_reviews_for_stats':
            from .github_client import GitHubClient
            repos = [tuple(repo) for repo in params['repos']]
            return GitHubClient(user).get_reviews_for_stats(repos, params['username'], params.get('days', 30))
        raise ValueError(f'Unknown plugin callback: {op}')

    @staticmethod
    def _callback_user_id(user):
        if user is None or not getattr(user, 'is_authenticated', False):
            return None
        return user.pk

    @staticmethod
    def _callback_profile_id(request):
        return getattr(getattr(request, 'repository_profile', None), 'pk', None)

    @staticmethod
    def _get_user(user_id):
        from django.contrib.auth.models import User
        return User.objects.get(pk=user_id)

    @staticmethod
    def _user_data_to_dict(item):
        return {
            'key': item.key,
            'value': item.value,
            'created_at': item.created_at,
            'updated_at': item.updated_at,
        }

    @staticmethod
    def _metadata_from_manifest(data):
        return PluginMetadata(
            plugin_id=data['plugin_id'],
            name=data['name'],
            version=data['version'],
            api_version=data['api_version'],
            description=data.get('description', ''),
            dependencies=tuple(
                PluginDependency(dep['plugin_id'], dep['version'])
                for dep in data.get('dependencies', ())
            ),
            permissions=tuple(data.get('permissions', ())),
        )

    def load(self, plugin_id, enabled_plugin_ids):
        """Load and initialize one explicitly enabled plugin."""
        with self._lock:
            descriptor = self.descriptors.get(plugin_id)
            if descriptor is None:
                return None
            activation_key = (frozenset(enabled_plugin_ids), plugin_id)
            if activation_key in self._activation_errors:
                return None
            if descriptor.load_error:
                return None
            if not self._api_compatible(descriptor.api_version):
                descriptor.load_error = (
                    f'Requires plugin API {descriptor.api_version}, '
                    f'but prdash provides {PLUGIN_API_VERSION}'
                )
                return None

            worker = self._workers.get(plugin_id)
            if worker is not None and (
                worker.dead or (settings.DEBUG and self._worker_stale(worker, descriptor))
            ):
                self.unload(plugin_id)
                worker = None
            if worker is not None:
                try:
                    self._validate_dependencies(worker.metadata, enabled_plugin_ids)
                    for dependency in worker.metadata.dependencies:
                        if self.load(dependency.plugin_id, enabled_plugin_ids) is None:
                            raise PluginActivationError(
                                f'Dependency {dependency.plugin_id!r} could not be loaded'
                            )
                    return worker
                except PluginActivationError as error:
                    self._activation_errors[activation_key] = str(error)
                    return None

            if plugin_id in self._loading:
                self._activation_errors[activation_key] = (
                    f'Dependency cycle includes {plugin_id!r}'
                )
                return None

            worker = None
            initialization_started = False
            self._loading.add(plugin_id)
            try:
                worker = self._spawn_worker(descriptor)
                initialization_started = True
                manifest = self._call(worker, 'initialize', {
                    'entrypoint': descriptor.entrypoint,
                    'python_path': str(descriptor.python_path) if descriptor.python_path else None,
                    'dependency_python_paths': self._dependency_python_paths(descriptor),
                    'deployment_config': dict(
                        getattr(settings, 'PRDASH_PLUGIN_CONFIG', {}).get(plugin_id, {})
                    ),
                })
                plugin_metadata = self._metadata_from_manifest(manifest['metadata'])
                self._validate_metadata(descriptor, plugin_metadata)
                descriptor.name = plugin_metadata.name
                descriptor.description = plugin_metadata.description
                descriptor.api_version = plugin_metadata.api_version
                descriptor.permissions = plugin_metadata.permissions
                descriptor.dependency_ids = tuple(
                    dependency.plugin_id for dependency in plugin_metadata.dependencies
                )
                descriptor.dependency_versions.update({
                    dependency.plugin_id: dependency.version
                    for dependency in plugin_metadata.dependencies
                    if dependency.version
                })
                self._validate_dependencies(plugin_metadata, enabled_plugin_ids)

                for dependency in plugin_metadata.dependencies:
                    dependency_worker = self.load(dependency.plugin_id, enabled_plugin_ids)
                    if dependency_worker is None:
                        raise PluginActivationError(
                            f'Dependency {dependency.plugin_id!r} could not be loaded'
                        )

                worker.metadata = plugin_metadata
                worker.manifest = manifest
                worker.fingerprint = self._source_fingerprint(descriptor)
                worker.fingerprint_checked_at = time.monotonic()
                self._workers[plugin_id] = worker
                return worker
            except PluginActivationError as error:
                self._activation_errors[activation_key] = str(error)
                return None
            except Exception as error:
                descriptor.load_error = str(error) or error.__class__.__name__
                logger.exception('Failed to load plugin %s', plugin_id)
                return None
            finally:
                self._loading.discard(plugin_id)
                if initialization_started and plugin_id not in self._workers and worker is not None:
                    self._terminate_worker(worker)

    def _validate_metadata(self, descriptor, plugin_metadata):
        if not isinstance(plugin_metadata, PluginMetadata):
            raise TypeError('Plugin metadata must use PluginMetadata')
        if plugin_metadata.plugin_id != descriptor.plugin_id:
            raise ValueError(
                f'Entry point id {descriptor.plugin_id!r} does not match '
                f'plugin id {plugin_metadata.plugin_id!r}'
            )
        try:
            versions_match = Version(plugin_metadata.version) == Version(descriptor.version)
        except InvalidVersion as error:
            raise ValueError(f'Invalid plugin version: {error}') from error
        if not versions_match:
            raise ValueError(
                f'Discovered version {descriptor.version!r} does not match '
                f'plugin version {plugin_metadata.version!r}'
            )
        for dependency in plugin_metadata.dependencies:
            manifest_version = descriptor.dependency_versions.get(dependency.plugin_id)
            if manifest_version is not None and manifest_version != dependency.version:
                raise ValueError(
                    f'Manifest dependency version for {dependency.plugin_id!r} does not match '
                    'plugin metadata'
                )
        if not self._api_compatible(plugin_metadata.api_version):
            raise RuntimeError(
                f'Requires plugin API {plugin_metadata.api_version}, '
                f'but prdash provides {PLUGIN_API_VERSION}'
            )
        unknown = [name for name in plugin_metadata.permissions if name not in PERMISSIONS]
        if unknown:
            raise ValueError(f'Unknown permissions: {", ".join(unknown)}')
        if (
            descriptor.permissions is not None
            and set(descriptor.permissions) != set(plugin_metadata.permissions)
        ):
            raise ValueError('Manifest permissions do not match the plugin metadata')

    def _validate_dependencies(self, plugin_metadata, enabled_plugin_ids):
        for dependency in plugin_metadata.dependencies:
            if dependency.plugin_id not in enabled_plugin_ids:
                raise PluginActivationError(
                    f'Dependency {dependency.plugin_id!r} must be enabled first'
                )
            dependency_descriptor = self.descriptors.get(dependency.plugin_id)
            if dependency_descriptor is None:
                raise RuntimeError(f'Dependency {dependency.plugin_id!r} is not installed')
            if dependency.version:
                try:
                    matches = Version(dependency_descriptor.version) in SpecifierSet(dependency.version)
                except (InvalidSpecifier, InvalidVersion) as error:
                    raise RuntimeError(
                        f'Invalid dependency version for {dependency.plugin_id!r}: {error}'
                    ) from error
                if not matches:
                    raise RuntimeError(
                        f'Dependency {dependency.plugin_id!r} {dependency.version} is required, '
                        f'but {dependency_descriptor.version} is installed'
                    )

    def unload(self, plugin_id):
        """Shut down a loaded plugin's worker process and forget it."""
        with self._lock:
            worker = self._workers.pop(plugin_id, None)
            if worker is None:
                return
            try:
                self._terminate_worker(worker)
            except Exception:
                logger.exception('Failed to shut down plugin %s', plugin_id)

    def _shutdown_all(self):
        for plugin_id in list(self._workers):
            self.unload(plugin_id)

    # -- Per-user configuration and data ---------------------------------

    @staticmethod
    def _state_model():
        from .models import PluginConfiguration
        return PluginConfiguration

    @staticmethod
    def _user_data_model():
        from .models import PluginUserData
        return PluginUserData

    @staticmethod
    def _validate_user_data_location(collection, key=None):
        if not isinstance(collection, str) or not IDENTIFIER_PATTERN.fullmatch(collection):
            raise ValueError('Plugin data collections require a simple name')
        if key is not None and (not isinstance(key, str) or not key or len(key) > 128):
            raise ValueError('Plugin data keys must be between 1 and 128 characters')

    @staticmethod
    def _user_secret_model():
        from .models import PluginUserSecret
        return PluginUserSecret

    @staticmethod
    def _validate_user_secret_key(key):
        if not isinstance(key, str) or len(key) > 64 or not IDENTIFIER_PATTERN.fullmatch(key):
            raise ValueError('Plugin secret keys require a simple name of at most 64 characters')

    def _state_map(self, user, request=None):
        cache_name = '_prdash_plugin_states'
        if request is not None and hasattr(request, cache_name):
            return getattr(request, cache_name)
        if not getattr(user, 'is_authenticated', False):
            states = {}
        else:
            try:
                state_rows = self._state_model().objects.filter(user=user)
                states = {row.plugin_id: row for row in state_rows}
            except (OperationalError, ProgrammingError):
                states = {}
        if request is not None:
            setattr(request, cache_name, states)
        return states

    def _missing_permissions(self, state, plugin_id):
        """Declared permissions the user has not approved, empty while still unknown."""
        descriptor = self.descriptors.get(plugin_id)
        if descriptor is None or not descriptor.permissions:
            return ()
        granted = set(state.granted_permissions or ()) if state else set()
        return tuple(name for name in descriptor.permissions if name not in granted)

    def _enabled_ids(self, user, request=None):
        return {
            plugin_id
            for plugin_id, state in self._state_map(user, request).items()
            if state.enabled and plugin_id in self.descriptors
            and not self._missing_permissions(state, plugin_id)
        }

    def _activate_user_plugins(self, user, request=None):
        """Return user state, enabled ids, and workers loaded for this activation."""
        states = self._state_map(user, request)
        enabled_ids = self._enabled_ids(user, request)
        active_workers = {}
        for plugin_id in enabled_ids:
            worker = self.load(plugin_id, enabled_ids)
            if worker is not None:
                active_workers[plugin_id] = worker
        # Entry point plugins reveal their permissions only after loading.
        enabled_ids = self._enabled_ids(user, request)
        active_workers = {
            plugin_id: worker for plugin_id, worker in active_workers.items()
            if plugin_id in enabled_ids
        }
        return states, enabled_ids, active_workers

    def configure_user(self, user, enabled_plugin_ids, approved_permissions=None):
        """Persist the explicit enabled set and approved permissions, and update this process registry."""
        approved_permissions = approved_permissions or {}
        selected = set(enabled_plugin_ids) & self.descriptors.keys()
        state_model = self._state_model()
        with transaction.atomic():
            enabled = self._enabled_ids(user)
            state_model.objects.filter(user=user).exclude(plugin_id__in=selected).update(enabled=False)
            for plugin_id in selected:
                state_model.objects.update_or_create(
                    user=user,
                    plugin_id=plugin_id,
                    defaults={
                        'enabled': True,
                        'granted_permissions': sorted(
                            set(approved_permissions.get(plugin_id, ())) & PERMISSIONS.keys()
                        ),
                    },
                )

        for descriptor in self.descriptors.values():
            descriptor.load_error = None
        self._activation_errors = {}
        active = self._enabled_ids(user)
        for plugin_id in active:
            self.load(plugin_id, active)

        for plugin_id in set(self._workers) - selected:
            if not state_model.objects.filter(plugin_id=plugin_id, enabled=True).exists():
                self.unload(plugin_id)

        return active != enabled

    def plugin_statuses(self, user, request=None):
        states, enabled_ids, active_workers = self._activate_user_plugins(user, request)

        statuses = []
        for descriptor in sorted(self.descriptors.values(), key=lambda item: item.name.lower()):
            state = states.get(descriptor.plugin_id)
            activation_error = self._activation_errors.get(
                (frozenset(enabled_ids), descriptor.plugin_id)
            )
            missing = self._missing_permissions(state, descriptor.plugin_id)
            requires = [
                self._requirement_status(
                    dependency_id,
                    descriptor.dependency_versions.get(dependency_id, ''),
                    states,
                    enabled_ids,
                )
                for dependency_id in descriptor.dependency_ids
            ]
            unmet = [item for item in requires if item['problem'] or item['version_problem']]
            error = descriptor.load_error or activation_error
            if unmet and error == activation_error:
                error = None
            worker = active_workers.get(descriptor.plugin_id)
            statuses.append({
                'id': descriptor.plugin_id,
                'name': descriptor.name,
                'version': descriptor.version,
                'description': descriptor.description,
                'source': descriptor.source,
                'enabled': bool(state and state.enabled),
                'loaded': descriptor.plugin_id in self._workers,
                'error': error,
                'permissions': [
                    {'name': name, 'description': PERMISSIONS[name]}
                    for name in descriptor.permissions or ()
                ],
                'needs_approval': bool(state and state.enabled and missing),
                'requires': requires,
                'unmet_requires': unmet if state and state.enabled else [],
                'has_settings': bool(worker and any(ui['slot'] == 'settings' for ui in worker.manifest['ui'])),
            })
        return statuses

    def _requirement_status(self, dependency_id, version_specifier, states, enabled_ids):
        descriptor = self.descriptors.get(dependency_id)
        state = states.get(dependency_id)
        installed_version = descriptor.version if descriptor else ''
        version_problem = ''
        problem_detail = ''
        dependency_failure = False
        if descriptor and version_specifier:
            try:
                matches = Version(installed_version) in SpecifierSet(version_specifier)
            except (InvalidSpecifier, InvalidVersion):
                version_problem = 'invalid version requirement'
            else:
                if not matches:
                    version_problem = 'version mismatch'
        if descriptor is None:
            problem = 'not installed'
        elif not (state and state.enabled):
            problem = 'disabled'
        elif dependency_id not in enabled_ids:
            problem = 'permissions not approved'
        elif descriptor.load_error or dependency_id not in self._workers:
            problem = 'failed to load'
            problem_detail, dependency_failure = self._activation_problem_detail(
                dependency_id, states, enabled_ids
            )
        else:
            problem = ''
        return {
            'id': dependency_id,
            'name': descriptor.name if descriptor else dependency_id,
            'version': version_specifier,
            'installed_version': installed_version,
            'problem': problem,
            'problem_detail': problem_detail,
            'dependency_failure': dependency_failure,
            'version_problem': version_problem,
        }

    def _activation_problem_detail(self, plugin_id, states, enabled_ids, seen=None):
        seen = set(seen or ())
        if plugin_id in seen:
            return 'A dependency cycle prevents it from loading.', False
        seen.add(plugin_id)

        descriptor = self.descriptors.get(plugin_id)
        if descriptor and descriptor.load_error:
            match = re.fullmatch(
                r"Dependency '([^']+)' (.+) is required, but (.+) is installed",
                descriptor.load_error,
            )
            if match:
                dependency_id, required_version, installed_version = match.groups()
                dependency = self.descriptors.get(dependency_id)
                dependency_name = dependency.name if dependency else dependency_id
                return (
                    f'{dependency_name} version {installed_version} does not meet '
                    f'required version {required_version}.',
                    True,
                )
            return descriptor.load_error, False

        error = self._activation_errors.get((frozenset(enabled_ids), plugin_id), '')
        match = re.fullmatch(r"Dependency '([^']+)' must be enabled first", error)
        if match:
            dependency_id = match.group(1)
            dependency = self.descriptors.get(dependency_id)
            dependency_name = dependency.name if dependency else dependency_id
            state = states.get(dependency_id)
            if dependency is None:
                return f'Install {dependency_name} first.', True
            if state and state.enabled and dependency_id not in enabled_ids:
                return f'Approve permissions for {dependency_name} first.', True
            return f'Enable {dependency_name} first.', True

        match = re.fullmatch(r"Dependency '([^']+)' could not be loaded", error)
        if match:
            dependency_id = match.group(1)
            dependency = self.descriptors.get(dependency_id)
            dependency_name = dependency.name if dependency else dependency_id
            detail, dependency_failure = self._activation_problem_detail(
                dependency_id, states, enabled_ids, seen
            )
            if detail:
                return f'{dependency_name} could not load: {detail}', dependency_failure
            return f'{dependency_name} could not load.', True

        return error, False

    def get_user_config(self, user, plugin_id):
        try:
            state = self._state_model().objects.filter(
                user=user,
                plugin_id=plugin_id,
            ).first()
        except (OperationalError, ProgrammingError):
            return {}
        return dict(state.config) if state else {}

    def update_user_config(self, user, plugin_id, values):
        if plugin_id not in self.descriptors:
            raise KeyError(f'Unknown plugin: {plugin_id}')
        state, _ = self._state_model().objects.get_or_create(
            user=user,
            plugin_id=plugin_id,
        )
        state.config = dict(values)
        state.save(update_fields=['config', 'updated_at'])

    def list_user_data(self, user, plugin_id, collection):
        self._validate_user_data_location(collection)
        rows = self._user_data_model().objects.filter(
            user=user,
            plugin_id=plugin_id,
            collection=collection,
        ).order_by('position', 'key')
        return tuple(
            PluginUserData(row.key, row.value, row.created_at, row.updated_at)
            for row in rows
        )

    def get_user_data(self, user, plugin_id, collection, key):
        self._validate_user_data_location(collection, key)
        row = self._user_data_model().objects.filter(
            user=user,
            plugin_id=plugin_id,
            collection=collection,
            key=key,
        ).first()
        if row is None:
            return None
        return PluginUserData(row.key, row.value, row.created_at, row.updated_at)

    def set_user_data(self, user, plugin_id, collection, key, value):
        self._validate_user_data_location(collection, key)
        try:
            json.dumps(value, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ValueError('Plugin data values must be JSON serializable') from error
        model = self._user_data_model()
        with transaction.atomic():
            rows = model.objects.filter(
                user=user,
                plugin_id=plugin_id,
                collection=collection,
            )
            last_position = rows.aggregate(max_position=Max('position'))['max_position']
            row, _ = model.objects.update_or_create(
                user=user,
                plugin_id=plugin_id,
                collection=collection,
                key=key,
                defaults={'value': value},
                create_defaults={
                    'value': value,
                    'position': (last_position if last_position is not None else -1) + 1,
                },
            )
        return PluginUserData(row.key, row.value, row.created_at, row.updated_at)

    def delete_user_data(self, user, plugin_id, collection, key):
        self._validate_user_data_location(collection, key)
        deleted, _ = self._user_data_model().objects.filter(
            user=user,
            plugin_id=plugin_id,
            collection=collection,
            key=key,
        ).delete()
        return bool(deleted)

    def get_user_secret(self, user, plugin_id, key):
        self._validate_user_secret_key(key)
        row = self._user_secret_model().objects.filter(user=user, plugin_id=plugin_id, key=key).first()
        return row.value if row else None

    def set_user_secret(self, user, plugin_id, key, value):
        self._validate_user_secret_key(key)
        if not isinstance(value, str) or not value or len(value) > MAX_SECRET_LENGTH:
            raise ValueError(f'Plugin secret values must be between 1 and {MAX_SECRET_LENGTH} characters')
        self._user_secret_model().objects.update_or_create(
            user=user, plugin_id=plugin_id, key=key, defaults={'value': value},
        )

    def delete_user_secret(self, user, plugin_id, key):
        self._validate_user_secret_key(key)
        deleted, _ = self._user_secret_model().objects.filter(user=user, plugin_id=plugin_id, key=key).delete()
        return bool(deleted)

    def reorder_user_data(self, user, plugin_id, collection, keys):
        self._validate_user_data_location(collection)
        if not isinstance(keys, (list, tuple)):
            raise ValueError('Plugin data order must be a list of keys')
        for key in keys:
            self._validate_user_data_location(collection, key)
        if len(keys) != len(set(keys)):
            raise ValueError('Plugin data order cannot contain duplicate keys')

        model = self._user_data_model()
        with transaction.atomic():
            rows = list(model.objects.select_for_update().filter(
                user=user,
                plugin_id=plugin_id,
                collection=collection,
            ))
            rows_by_key = {row.key: row for row in rows}
            if set(keys) != set(rows_by_key):
                raise ValueError('Plugin data order must include every collection key')
            changed_rows = []
            for position, key in enumerate(keys):
                row = rows_by_key[key]
                if row.position != position:
                    row.position = position
                    changed_rows.append(row)
            if changed_rows:
                model.objects.bulk_update(changed_rows, ['position'])

    # -- Request-facing serialization -------------------------------------

    @staticmethod
    def _request_info_dict(request):
        if request is None:
            return None
        cache_name = '_prdash_plugin_request_info'
        cached = getattr(request, cache_name, None)
        if cached is not None:
            return cached
        info = PluginManager._build_request_info_dict(request)
        setattr(request, cache_name, info)
        return info

    @staticmethod
    def _build_request_info_dict(request):
        user = getattr(request, 'user', None)
        authenticated = bool(user and getattr(user, 'is_authenticated', False))
        body = ''
        if request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
            try:
                body = request.body.decode('utf-8', errors='replace')
            except RawPostDataException:
                pass
        return {
            'method': request.method,
            'path': request.path,
            'query_params': {key: value for key, value in request.GET.items()},
            'form_params': {key: value for key, value in request.POST.items()},
            'form_lists': {key: values for key, values in request.POST.lists()},
            'body': body,
            'headers': {
                key: value for key, value in request.headers.items()
                if key in _SAFE_REQUEST_HEADERS
            },
            'user_id': user.id if authenticated else None,
            'username': getattr(user, 'username', '') if user else '',
            'is_authenticated': authenticated,
        }

    @staticmethod
    def _hook_value_to_json(name, value):
        if name == PR_LIST_QUERY_HOOK:
            return asdict(value)
        if name == PR_LIST_PROCESS_HOOK:
            return [asdict(pr) for pr in value]
        return value

    @staticmethod
    def _hook_value_from_json(name, value):
        if name == PR_LIST_QUERY_HOOK:
            return PullRequestQuery(**value)
        if name == PR_LIST_PROCESS_HOOK:
            from .github_client import (
                CIStatus, LinkedIssue, PullRequestDependency, PullRequestInfo, PullRequestStack, ReviewStatus,
                StackLayer,
            )

            def _build(item):
                item = dict(item)
                item['ci_status'] = CIStatus(**item['ci_status'])
                item['review_status'] = ReviewStatus(**item['review_status'])
                item['linked_issues'] = [
                    LinkedIssue(**linked) for linked in item.get('linked_issues', [])
                ]
                item['mentioned_issues'] = [
                    LinkedIssue(**mentioned) for mentioned in item.get('mentioned_issues') or []
                ]
                item['dependencies'] = [
                    PullRequestDependency(**dependency) for dependency in item.get('dependencies') or []
                ]
                if item.get('stack'):
                    stack = dict(item['stack'])
                    stack['layers'] = [StackLayer(**layer) for layer in stack.get('layers', [])]
                    item['stack'] = PullRequestStack(**stack)
                return PullRequestInfo(**item)

            return [_build(item) for item in value]
        return value

    def _hook_context_to_json(self, hook_context):
        current_repo = hook_context.current_repo
        return {
            'request': self._request_info_dict(hook_context.request),
            'active_tab': hook_context.active_tab,
            'current_username': hook_context.current_username,
            'current_repo': list(current_repo) if current_repo else None,
            'query_defaults': dict(hook_context.query_defaults),
            'query': asdict(hook_context.query) if hook_context.query is not None else None,
        }

    # -- Hook / route / UI / service dispatch ------------------------------

    def run_hook(self, name, value, hook_context, user, request=None):
        """Run enabled hook callbacks in order and isolate individual failures."""
        states, _, active_workers = self._activate_user_plugins(user, request)

        entries = []
        for plugin_id, worker in active_workers.items():
            config = dict(states[plugin_id].config)
            for hook in worker.manifest['hooks']:
                if hook['name'] == name:
                    entries.append((hook['priority'], plugin_id, config, worker))

        context_payload = self._hook_context_to_json(hook_context)
        payload_value = self._hook_value_to_json(name, value)
        current_value = value
        callback_user = getattr(request, 'user', None) if request is not None else user
        callback_user_id = self._callback_user_id(callback_user)
        callback_profile_id = self._callback_profile_id(request)
        for _priority, plugin_id, config, worker in sorted(entries, key=lambda item: item[:2]):
            try:
                result = self._call(worker, 'invoke_hook', {
                    'name': name,
                    'value': payload_value,
                    'context': context_payload,
                    'config': config,
                    '_callback_user_id': callback_user_id,
                }, callback_user_id=callback_user_id, callback_profile_id=callback_profile_id)
                new_value = result.get('value')
                if new_value is not None:
                    if name == PR_LIST_PROCESS_HOOK:
                        new_value = self._scope_plugin_annotations(plugin_id, payload_value, new_value)
                    current_value = self._hook_value_from_json(name, new_value)
                    payload_value = new_value
            except PluginCallError:
                logger.exception('Plugin %s failed in hook %s', plugin_id, name)
            except Exception:
                logger.exception(
                    'Plugin %s returned a malformed result in hook %s', plugin_id, name,
                )
        return current_value

    @staticmethod
    def _scope_plugin_annotations(plugin_id, previous, returned):
        """Let a pr_list.process callback change only its own plugin_annotations entry."""
        previous_annotations = {
            (pr['repo_owner'], pr['repo_name'], pr['number']): pr.get('plugin_annotations') or {}
            for pr in previous
        }
        scoped = []
        for item in returned:
            item = dict(item)
            key = (item['repo_owner'], item['repo_name'], item['number'])
            annotations = {
                owner: data for owner, data in previous_annotations.get(key, {}).items() if owner != plugin_id
            }
            own = (item.get('plugin_annotations') or {}).get(plugin_id)
            if own is not None:
                annotations[plugin_id] = own
            item['plugin_annotations'] = annotations
            scoped.append(item)
        return scoped

    def pr_list_pages(self, user, request=None):
        _, _, active_workers = self._activate_user_plugins(user, request)
        pages = []
        for plugin_id, worker in sorted(active_workers.items()):
            for page in worker.manifest.get('pr_list_pages', ()):
                pages.append({
                    'plugin_id': plugin_id,
                    'name': page['name'],
                    'title': page['title'],
                    'source': page['source'],
                    'fetch_on_demand': bool(page.get('fetch_on_demand')),
                    'tab': f'plugin:{plugin_id}:{page["name"]}',
                })
        return pages

    def pr_list_page(self, user, plugin_id, name, request=None):
        for page in self.pr_list_pages(user, request):
            if page['plugin_id'] == plugin_id and page['name'] == name:
                return page
        return None

    def sidebar_panels(self, user, request=None):
        _, _, active_workers = self._activate_user_plugins(user, request)
        return [
            {
                'plugin_id': plugin_id,
                'name': panel['name'],
                'title': panel['title'],
                'route': panel['route'],
                'tab': f'plugin:{plugin_id}:{panel["name"]}',
            }
            for plugin_id, worker in sorted(active_workers.items())
            for panel in worker.manifest.get('sidebar_panels', ())
        ]

    def sidebar_panel(self, user, plugin_id, name, request=None):
        for panel in self.sidebar_panels(user, request):
            if panel['plugin_id'] == plugin_id and panel['name'] == name:
                return panel
        return None

    def render_slot(self, slot, template_context, only_plugin_id=None, **extra_context):
        """Render enabled UI contributions for one template slot, optionally from a single plugin."""
        request = template_context.get('request')
        user = getattr(request, 'user', None)
        states, _, active_workers = self._activate_user_plugins(user, request)

        contributions = []
        for plugin_id, worker in active_workers.items():
            if only_plugin_id is not None and plugin_id != only_plugin_id:
                continue
            for index, ui in enumerate(worker.manifest['ui']):
                if ui['slot'] == slot:
                    contributions.append((ui['order'], plugin_id, index, ui, worker))

        base_context = template_context.flatten()
        base_context.update(extra_context)
        request_info = self._request_info_dict(request)
        callback_user_id = self._callback_user_id(user)
        callback_profile_id = self._callback_profile_id(request)
        rendered = []
        for _order, plugin_id, index, ui, worker in sorted(contributions, key=lambda item: item[:3]):
            config = dict(states[plugin_id].config)
            context = dict(base_context)
            context['plugin_id'] = plugin_id
            context['plugin_config'] = config
            if 'pr' in extra_context:
                annotations = getattr(extra_context['pr'], 'plugin_annotations', None) or {}
                context['plugin_annotation'] = annotations.get(plugin_id)
            try:
                if ui['has_context_provider']:
                    result = self._call(worker, 'invoke_ui_context', {
                        'index': index,
                        'request': request_info,
                        'config': config,
                        '_callback_user_id': callback_user_id,
                    }, callback_user_id=callback_user_id, callback_profile_id=callback_profile_id)
                    provided = result.get('context', {})
                    if not isinstance(provided, Mapping):
                        raise TypeError('Plugin UI context providers must return a mapping')
                    context.update(provided)
                template = _compile_template(ui['template_source'])
                rendered.append(template.render(context, request))
            except Exception:
                logger.exception('Plugin %s failed to render slot %s', plugin_id, slot)
        return mark_safe(''.join(rendered))

    def _load_for_route(self, plugin_id, enabled_ids, route):
        worker = self.load(plugin_id, enabled_ids)
        if worker is not None and route not in worker.manifest['routes']:
            raise Http404
        return worker

    def dispatch(self, request, plugin_id, route):
        """Dispatch a request to an enabled plugin route."""
        enabled_ids = self._enabled_ids(request.user, request)
        if plugin_id not in enabled_ids:
            raise Http404
        worker = self._load_for_route(plugin_id, enabled_ids, route)
        if worker is None:
            return HttpResponseServerError('')
        config = dict(self._state_map(request.user, request)[plugin_id].config)
        callback_user_id = self._callback_user_id(getattr(request, 'user', None))
        callback_profile_id = self._callback_profile_id(request)
        route_params = {
            'route': route,
            'request': self._request_info_dict(request),
            'config': config,
            '_callback_user_id': callback_user_id,
        }
        try:
            for attempt in range(2):
                try:
                    result = self._call(
                        worker,
                        'invoke_route',
                        route_params,
                        timeout=DEFAULT_ROUTE_TIMEOUT,
                        callback_user_id=callback_user_id,
                        callback_profile_id=callback_profile_id,
                    )
                    break
                except PluginWorkerGone:
                    # Another request killed this worker while we queued on its lock: retry on a fresh one.
                    if attempt:
                        raise
                    worker = self._load_for_route(plugin_id, enabled_ids, route)
                    if worker is None:
                        return HttpResponseServerError('')
            return self._response_from_payload(
                result.get('response', {}), plugin_id, config, request,
            )
        except Http404:
            raise
        except Exception:
            logger.exception('Plugin %s failed in route %s', plugin_id, route)
            return HttpResponseServerError('')

    def dispatch_stream(self, request, plugin_id, route):
        """Yield {'chunk': {...}} dicts, then exactly one {'final': True, 'response'/'error': ...} dict; all JSON
        serializable for SSE relay."""
        enabled_ids = self._enabled_ids(request.user, request)
        if plugin_id not in enabled_ids:
            raise Http404
        worker = self._load_for_route(plugin_id, enabled_ids, route)
        if worker is None:
            yield {'final': True, 'error': 'Plugin worker is not available'}
            return
        config = dict(self._state_map(request.user, request)[plugin_id].config)
        callback_user_id = self._callback_user_id(getattr(request, 'user', None))
        callback_profile_id = self._callback_profile_id(request)
        route_params = {
            'route': route,
            'request': self._request_info_dict(request),
            'config': config,
            '_callback_user_id': callback_user_id,
        }
        try:
            for attempt in range(2):
                try:
                    for kind, payload in self._call_streaming(
                        worker,
                        'invoke_route',
                        route_params,
                        timeout=DEFAULT_ROUTE_TIMEOUT,
                        callback_user_id=callback_user_id,
                        callback_profile_id=callback_profile_id,
                    ):
                        if kind == 'chunk':
                            yield {'chunk': payload}
                        else:
                            response = self._stream_final_payload(
                                payload.get('response', {}), plugin_id, config, request,
                            )
                            yield {'final': True, 'response': response}
                    return
                except PluginWorkerGone:
                    # Raised before any chunk is yielded, so a retry on a fresh worker is safe.
                    if attempt:
                        raise
                    worker = self._load_for_route(plugin_id, enabled_ids, route)
                    if worker is None:
                        yield {'final': True, 'error': 'Plugin worker is not available'}
                        return
        except Http404:
            raise
        except Exception:
            logger.exception('Plugin %s failed in stream route %s', plugin_id, route)
            yield {'final': True, 'error': 'stream_failed'}

    @staticmethod
    def _render_payload(response, plugin_id, config, request):
        """Shared by _response_from_payload and _stream_final_payload; headers are excluded here since they only
        apply to real HttpResponse objects."""
        response_type = response.get('type')
        if response_type == 'not_found':
            return {'type': 'not_found'}
        if response_type == 'template':
            context = dict(response.get('context', {}))
            for key, nested in response.get('nested', {}).items():
                nested_template = _compile_template(nested['source'])
                nested_context = dict(nested['context'])
                nested_context['plugin_id'] = plugin_id
                context[key] = nested_template.render(nested_context, request)
            context['plugin_id'] = plugin_id
            context['plugin_config'] = config
            template = _compile_template(response['source'])
            content = template.render(context, request)
            return {'type': 'html', 'content': content, 'status': response.get('status', 200)}
        if response_type == 'json':
            return {'type': 'json', 'data': response.get('data'), 'status': response.get('status', 200)}
        if response_type == 'redirect':
            return {
                'type': 'redirect', 'url': response['url'], 'permanent': response.get('permanent', False),
            }
        if response_type == 'no_content':
            return {'type': 'no_content', 'status': response.get('status', 204)}
        raise TypeError(f'Unknown plugin route response type: {response_type!r}')

    @classmethod
    def _stream_final_payload(cls, response, plugin_id, config, request):
        return cls._render_payload(response, plugin_id, config, request)

    @classmethod
    def _response_from_payload(cls, response, plugin_id, config, request):
        rendered = cls._render_payload(response, plugin_id, config, request)
        response_type = rendered['type']
        if response_type == 'not_found':
            raise Http404
        if response_type == 'html':
            return HttpResponse(rendered['content'], status=rendered['status'])
        if response_type == 'json':
            http_response = JsonResponse(rendered['data'], status=rendered['status'], safe=False)
            for key, value in response.get('headers', {}).items():
                http_response[key] = value
            return http_response
        if response_type == 'redirect':
            response_class = (
                HttpResponsePermanentRedirect if rendered['permanent'] else HttpResponseRedirect
            )
            return response_class(rendered['url'])
        if response_type == 'no_content':
            http_response = HttpResponse(status=rendered['status'])
            for key, value in response.get('headers', {}).items():
                http_response[key] = value
            return http_response

    def get_service(self, user, plugin_id, name, args=None, request=None, callback_profile_id=None):
        """Call an enabled plugin service by its scoped name and return its result."""
        enabled_ids = self._enabled_ids(user, request)
        if plugin_id not in enabled_ids:
            return None
        worker = self.load(plugin_id, enabled_ids)
        if worker is None:
            return None
        if name not in worker.manifest['services']:
            return None
        try:
            callback_user = getattr(request, 'user', None) if request is not None else user
            result = self._call(
                worker,
                'invoke_service',
                {
                    'name': name,
                    'args': args or {},
                    '_callback_user_id': self._callback_user_id(callback_user),
                },
                callback_user_id=self._callback_user_id(callback_user),
                callback_profile_id=callback_profile_id or self._callback_profile_id(request),
            )
            return result.get('result')
        except PluginCallError:
            logger.exception('Service %s on plugin %s failed', name, plugin_id)
            return None


plugin_manager = PluginManager()
