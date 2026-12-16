import functools
import json
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlparse

import requests

from prdash.plugin_api import (
    PERMISSION_GITHUB_TOKEN,
    PERMISSION_NETWORK,
    GITHUB_API_VERSION,
    HEAD_SLOT,
    PLUGIN_API_VERSION,
    PR_CARD_ACTIONS_SLOT,
    NestedTemplate,
    PluginJsonResponse,
    PluginMetadata,
    PluginNoContent,
    PluginTemplateResponse,
    TemplateResource,
    UIContribution,
)
from prdash.plugin_cache import cache_get, cache_set


PACKAGE = 'prdash_github_pr_preview'
REPOSITORY_PART_PATTERN = re.compile(r'^[A-Za-z0-9_.-]+$')
GITHUB_API_URL = 'https://api.github.com'
ETAG_CACHE_TTL = 3600
PAGE_SIZE = 100


class GitHubPRPreviewPlugin:
    metadata = PluginMetadata(
        plugin_id='github-pr-preview',
        name='GitHub PR Preview',
        version='1.0.0',
        api_version=PLUGIN_API_VERSION,
        permissions=(PERMISSION_GITHUB_TOKEN, PERMISSION_NETWORK,),
        description='Review pull request diffs and publish inline comments.',
    )

    def initialize(self, registrar):
        self.registrar = registrar
        registrar.register_ui(UIContribution(
            slot=HEAD_SLOT,
            template=TemplateResource(PACKAGE, 'templates/head.html'),
        ))
        registrar.register_ui(UIContribution(
            slot=PR_CARD_ACTIONS_SLOT,
            template=TemplateResource(PACKAGE, 'templates/review_button.html'),
        ))
        registrar.register_route('preview', self.preview)
        registrar.register_route('comment', self.comment)
        registrar.register_route('reply', self.reply)
        registrar.register_route('update-branch', self.update_branch)
        registrar.register_route('merge', self.merge)
        registrar.register_route('enable-auto-merge', self.enable_auto_merge)

    def shutdown(self):
        pass

    @staticmethod
    def _request_values(request):
        values = request.form_params if request.method == 'POST' else request.query_params
        owner = values.get('owner', '')
        repository = values.get('repository', '')
        number = values.get('number', '')
        if (
            not REPOSITORY_PART_PATTERN.fullmatch(owner)
            or not REPOSITORY_PART_PATTERN.fullmatch(repository)
            or not number.isdigit()
            or int(number) < 1
        ):
            return None
        return owner, repository, int(number)

    @staticmethod
    def _headers(token):
        return {
            'Accept': 'application/vnd.github+json',
            'Authorization': f'Bearer {token}',
            'X-GitHub-Api-Version': GITHUB_API_VERSION,
        }

    @staticmethod
    def _get_json(url, headers, params=None):
        """Returns (response, data, links), data None unless the request succeeded. A 304 is free on the rate limit.

        Links are cached with the data because GitHub omits the Link header from 304 responses.
        """
        key = ('github_pr_preview:etag', headers.get('Authorization'), url, tuple(sorted((params or {}).items())))
        cached = cache_get(key)
        if cached is not None:
            headers = {**headers, 'If-None-Match': cached[0]}
        response = requests.get(url, params=params, headers=headers, timeout=15)
        if response.status_code == 304 and cached is not None:
            return response, cached[1], cached[2]
        if response.status_code != 200:
            return response, None, {}
        data = response.json()
        etag = response.headers.get('ETag')
        if etag:
            cache_set(key, (etag, data, response.links), ETAG_CACHE_TTL)
        return response, data, response.links

    @staticmethod
    def _error_message(response, fallback):
        try:
            message = response.json().get('message')
        except ValueError:
            message = None
        return message or fallback

    @staticmethod
    def _parse_patch(patch):
        lines = []
        old_line = new_line = None
        for source_line in patch.splitlines():
            if source_line.startswith('@@'):
                match = re.match(r'^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@', source_line)
                if match:
                    old_line, new_line = int(match.group(1)), int(match.group(2))
                lines.append({'kind': 'hunk', 'text': source_line})
                continue
            if new_line is not None and source_line.startswith('+'):
                lines.append({
                    'kind': 'addition',
                    'old_number': '',
                    'new_number': new_line,
                    'text': source_line[1:],
                    'line_number': new_line,
                    'side': 'RIGHT',
                })
                new_line += 1
                continue
            if old_line is not None and source_line.startswith('-'):
                lines.append({
                    'kind': 'removal',
                    'old_number': old_line,
                    'new_number': '',
                    'text': source_line[1:],
                    'line_number': old_line,
                    'side': 'LEFT',
                })
                old_line += 1
                continue
            if source_line.startswith(' '):
                lines.append({
                    'kind': 'context',
                    'old_number': old_line,
                    'new_number': new_line,
                    'text': source_line[1:],
                    'line_number': new_line,
                    'side': 'RIGHT',
                })
                old_line = old_line + 1 if old_line is not None else None
                new_line = new_line + 1 if new_line is not None else None
                continue
            lines.append({'kind': 'meta', 'text': source_line})
        return lines

    @staticmethod
    def _comment_locations(comments):
        locations = {}
        unmatched = {}
        display_comments = {}
        for comment in comments:
            path = comment.get('path', '')
            line = comment.get('line')
            side = comment.get('side')
            display_comment = {
                'id': comment.get('id'),
                'author': (comment.get('user') or {}).get('login', 'Unknown'),
                'avatar_url': (comment.get('user') or {}).get('avatar_url', ''),
                'body': comment.get('body', ''),
                'created_at': comment.get('created_at', ''),
                'html_url': comment.get('html_url', ''),
                'can_reply': isinstance(comment.get('id'), int) and not comment.get('in_reply_to_id'),
                'replies': [],
            }
            if isinstance(comment.get('id'), int):
                display_comments[comment['id']] = display_comment
            if not path or not isinstance(line, int) or side not in {'LEFT', 'RIGHT'}:
                if path:
                    unmatched.setdefault(path, []).append(display_comment)
                continue
            locations.setdefault((path, line, side), []).append(display_comment)

        for comment in comments:
            parent_id = comment.get('in_reply_to_id')
            comment_id = comment.get('id')
            if not isinstance(parent_id, int) or not isinstance(comment_id, int):
                continue
            parent = display_comments.get(parent_id)
            reply = display_comments.get(comment_id)
            if parent and reply:
                parent['replies'].append(reply)
                for location_comments in locations.values():
                    if reply in location_comments:
                        location_comments.remove(reply)
                for path_comments in unmatched.values():
                    if reply in path_comments:
                        path_comments.remove(reply)
        return locations, unmatched

    @staticmethod
    def _last_page(links):
        pages = parse_qs(urlparse(links.get('last', {}).get('url', '')).query).get('page', [''])
        return int(pages[0]) if pages[0].isdigit() else None

    def _load_pages(self, url, headers, fallback):
        def load(page):
            return self._get_json(url, headers, {'per_page': PAGE_SIZE, 'page': page})

        def is_full(result):
            return result[1] is not None and len(result[1]) == PAGE_SIZE

        try:
            results = [load(1)]
            last_page = self._last_page(results[0][2]) if is_full(results[0]) else None
            if last_page and last_page > 1:
                with ThreadPoolExecutor(max_workers=min(10, last_page - 1)) as executor:
                    results += executor.map(load, range(2, last_page + 1))
            while is_full(results[-1]):
                results.append(load(len(results) + 1))
        except requests.exceptions.RequestException:
            return None, fallback
        items = []
        for response, page_items, _ in results:
            if page_items is None:
                return None, self._error_message(response, fallback)
            items.extend(page_items)
        return items, None

    def preview(self, request, config):
        if request.method != 'GET':
            return PluginJsonResponse({'error': 'Method not allowed'}, status=405)
        fragment_only = request.headers.get('Sec-Fetch-Mode') != 'navigate'
        respond = functools.partial(self._preview_response, fragment_only)
        values = self._request_values(request)
        if values is None:
            return respond({'error': 'Could not determine this pull request.'})
        owner, repository, number = values
        token = self.registrar.resolve_github_token(request.user_id)
        if not token:
            return respond({'error': 'GitHub authentication is unavailable.'})

        headers = self._headers(token)
        pull_url = f'{GITHUB_API_URL}/repos/{owner}/{repository}/pulls/{number}'
        with ThreadPoolExecutor(max_workers=3) as executor:
            pull_future = executor.submit(self._get_json, pull_url, headers)
            files_future = executor.submit(
                self._load_pages, f'{pull_url}/files', headers, 'GitHub could not load the changed files.',
            )
            comments_future = executor.submit(
                self._load_pages, f'{pull_url}/comments', headers, 'GitHub could not load the inline comments.',
            )
            changed_files, files_error = files_future.result()
            comments, comments_error = comments_future.result()
            try:
                pull_response, pull_request, _ = pull_future.result()
            except requests.exceptions.RequestException:
                return respond({'error': 'GitHub could not load this pull request.'})
        if pull_request is None:
            return respond({
                'error': self._error_message(pull_response, 'GitHub could not load this pull request.'),
            })
        if files_error:
            return respond({'error': files_error})
        if comments_error:
            return respond({'error': comments_error})

        files = []
        for changed_file in changed_files:
            files.append({
                'filename': changed_file.get('filename', ''),
                'status': changed_file.get('status', ''),
                'additions': changed_file.get('additions', 0),
                'deletions': changed_file.get('deletions', 0),
                'lines': self._parse_patch(changed_file['patch'])
                if changed_file.get('patch') else (),
                'has_patch': bool(changed_file.get('patch')),
            })

        comment_locations, unmatched_comments = self._comment_locations(comments)
        for changed_file in files:
            matched_locations = set()
            for line in changed_file['lines']:
                location = (changed_file['filename'], line.get('line_number'), line.get('side'))
                line['comments'] = comment_locations.get(location, ())
                if line['comments']:
                    matched_locations.add(location)
            changed_file['unmatched_comments'] = unmatched_comments.get(changed_file['filename'], []) + [
                comment
                for location, location_comments in comment_locations.items()
                if location[0] == changed_file['filename'] and location not in matched_locations
                for comment in location_comments
            ]

        return respond({
            'owner': owner,
            'repository': repository,
            'number': number,
            'pull_request': pull_request,
            'commit_id': pull_request.get('head', {}).get('sha', ''),
            'files': files,
        })

    def comment(self, request, config):
        if request.method != 'POST':
            return PluginJsonResponse({'error': 'Method not allowed'}, status=405)
        values = self._request_values(request)
        path = request.form_params.get('path', '')
        body = request.form_params.get('body', '').strip()
        line = request.form_params.get('line', '')
        side = request.form_params.get('side', '')
        commit_id = request.form_params.get('commit_id', '')
        if (
            values is None or not path or not body or not line.isdigit()
            or int(line) < 1 or side not in {'LEFT', 'RIGHT'} or not commit_id
        ):
            return self._toast('Enter a comment for a changed line.')
        owner, repository, number = values
        token = self.registrar.resolve_github_token(request.user_id)
        if not token:
            return self._toast('GitHub authentication is unavailable.')
        try:
            response = requests.post(
                f'{GITHUB_API_URL}/repos/{owner}/{repository}/pulls/{number}/comments',
                headers=self._headers(token),
                json={
                    'body': body,
                    'commit_id': commit_id,
                    'path': path,
                    'line': int(line),
                    'side': side,
                },
                timeout=15,
            )
        except requests.exceptions.RequestException:
            return self._toast('GitHub could not publish the inline comment.')
        if response.status_code != 201:
            return self._toast(
                self._error_message(response, 'GitHub could not publish the inline comment.')
            )
        return self._toast('Inline comment published.', 'success')

    def reply(self, request, config):
        if request.method != 'POST':
            return PluginJsonResponse({'error': 'Method not allowed'}, status=405)
        values = self._request_values(request)
        comment_id = request.form_params.get('comment_id', '')
        body = request.form_params.get('body', '').strip()
        if values is None or not comment_id.isdigit() or int(comment_id) < 1 or not body:
            return self._toast('Enter a reply to this comment.')
        owner, repository, number = values
        token = self.registrar.resolve_github_token(request.user_id)
        if not token:
            return self._toast('GitHub authentication is unavailable.')
        try:
            response = requests.post(
                f'{GITHUB_API_URL}/repos/{owner}/{repository}/pulls/{number}/comments/{comment_id}/replies',
                headers=self._headers(token),
                json={'body': body},
                timeout=15,
            )
        except requests.exceptions.RequestException:
            return self._toast('GitHub could not publish the reply.')
        if response.status_code != 201:
            return self._toast(self._error_message(response, 'GitHub could not publish the reply.'))
        return self._toast('Reply published.', 'success')

    def _authorize_action(self, request):
        """Returns ((owner, repository, number), token, None) or (None, None, toast_response)."""
        if request.method != 'POST':
            return None, None, PluginJsonResponse({'error': 'Method not allowed'}, status=405)
        values = self._request_values(request)
        if values is None:
            return None, None, self._toast('Could not determine this pull request.')
        token = self.registrar.resolve_github_token(request.user_id)
        if not token:
            return None, None, self._toast('GitHub authentication is unavailable.')
        return values, token, None

    def _put_action(self, request, path_suffix, expected_status, error_message, success_message):
        values, token, error_response = self._authorize_action(request)
        if error_response is not None:
            return error_response
        owner, repository, number = values
        try:
            response = requests.put(
                f'{GITHUB_API_URL}/repos/{owner}/{repository}/pulls/{number}/{path_suffix}',
                headers=self._headers(token),
                timeout=15,
            )
        except requests.exceptions.RequestException:
            return self._toast(error_message)
        if response.status_code != expected_status:
            return self._toast(self._error_message(response, error_message))
        return self._toast(success_message, 'success')

    def update_branch(self, request, config):
        return self._put_action(
            request, 'update-branch', 202,
            'GitHub could not update the branch.', 'Branch update started.',
        )

    def merge(self, request, config):
        values, token, error_response = self._authorize_action(request)
        if error_response is not None:
            return error_response
        commit_id = request.form_params.get('commit_id', '').strip()
        if not commit_id:
            return self._prompt_reload('The previewed commit is unavailable. Reload the preview?')
        owner, repository, number = values
        error_message = 'GitHub could not merge this pull request.'
        try:
            response = requests.put(
                f'{GITHUB_API_URL}/repos/{owner}/{repository}/pulls/{number}/merge',
                headers=self._headers(token),
                json={'sha': commit_id},
                timeout=15,
            )
        except requests.exceptions.RequestException:
            return self._toast(error_message)
        if response.status_code == 409:
            return self._prompt_reload('The pull request changed. Reload the preview?')
        if response.status_code != 200:
            return self._toast(self._error_message(response, error_message))
        return self._toast('Pull request merged.', 'success')

    def enable_auto_merge(self, request, config):
        values, token, error_response = self._authorize_action(request)
        if error_response is not None:
            return error_response
        node_id = request.form_params.get('node_id', '')
        if not node_id:
            return self._toast('Could not determine this pull request.')
        try:
            graphql_response = requests.post(
                f'{GITHUB_API_URL}/graphql',
                headers=self._headers(token),
                json={
                    'query': (
                        'mutation($pullRequestId: ID!) { '
                        'enablePullRequestAutoMerge(input: {pullRequestId: $pullRequestId}) { '
                        'clientMutationId } }'
                    ),
                    'variables': {'pullRequestId': node_id},
                },
                timeout=15,
            )
        except requests.exceptions.RequestException:
            return self._toast('GitHub could not enable auto-merge.')
        try:
            payload = graphql_response.json()
        except ValueError:
            payload = {}
        errors = payload.get('errors')
        if graphql_response.status_code != 200 or errors:
            message = errors[0].get('message') if errors else 'GitHub could not enable auto-merge.'
            return self._toast(message)
        return self._toast('Auto-merge enabled.', 'success')

    def _preview_response(self, fragment_only, context):
        if fragment_only:
            return PluginTemplateResponse(
                template=TemplateResource(PACKAGE, 'templates/preview.html'),
                context=context,
            )
        return PluginTemplateResponse(
            template=TemplateResource(PACKAGE, 'templates/page.html'),
            context={'pull_request': context.get('pull_request')},
            nested={
                'head': NestedTemplate(TemplateResource(PACKAGE, 'templates/head.html')),
                'body': NestedTemplate(TemplateResource(PACKAGE, 'templates/preview.html'), context),
            },
        )

    @staticmethod
    def _prompt_reload(message):
        return PluginNoContent(headers={
            'HX-Trigger': json.dumps({'githubPRPreviewReload': {'message': message}}),
        })

    @staticmethod
    def _toast(message, toast_type='error'):
        return PluginNoContent(headers={
            'HX-Trigger': json.dumps({
                'githubPRPreviewToast': {'message': message, 'type': toast_type},
            }),
        })


plugin = GitHubPRPreviewPlugin()
