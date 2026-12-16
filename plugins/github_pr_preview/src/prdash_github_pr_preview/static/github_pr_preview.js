(function() {
    function dialog() {
        let element = document.getElementById('github-pr-preview-dialog');
        if (element) return element;
        element = document.createElement('dialog');
        element.id = 'github-pr-preview-dialog';
        element.className = 'github-pr-preview-dialog';
        element.innerHTML = '<div class="github-pr-preview-shell"><button type="button" class="btn btn-secondary btn-icon-square github-pr-preview-close" title="Close" aria-label="Close"><svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 6 6 18"></path><path d="m6 6 12 12"></path></svg></button><div class="github-pr-preview-content"></div></div>';
        document.body.appendChild(element);
        return element;
    }

    function formatDates(container) {
        container.querySelectorAll('[data-github-pr-preview-date]').forEach(function(element) {
            const date = new Date(element.dateTime);
            if (!Number.isNaN(date.valueOf())) {
                element.textContent = new Intl.DateTimeFormat(undefined, {
                    dateStyle: 'medium', timeStyle: 'short'
                }).format(date);
            }
        });
    }

    const PREFETCH_DELAY_MS = 100;
    const PREFETCH_MAX_AGE_MS = 30000;
    const prefetched = new Map();
    let prefetchTimer = null;

    function fetchPreview(url) {
        return fetch(url, {credentials: 'same-origin'}).then(function(response) { return response.text(); });
    }

    function prefetch(url) {
        if (prefetched.has(url)) return;
        const promise = fetchPreview(url);
        const forget = function() { if (prefetched.get(url) === promise) prefetched.delete(url); };
        promise.catch(forget);
        setTimeout(forget, PREFETCH_MAX_AGE_MS);
        prefetched.set(url, promise);
    }

    function takePrefetched(url) {
        const promise = prefetched.get(url);
        prefetched.delete(url);
        return promise || fetchPreview(url);
    }

    function schedulePrefetch(event) {
        const openLink = event.target.closest && event.target.closest('.github-pr-preview-open');
        if (!openLink) return;
        clearTimeout(prefetchTimer);
        prefetchTimer = setTimeout(function() { prefetch(openLink.href); }, PREFETCH_DELAY_MS);
    }

    function cancelPrefetch(event) {
        if (event.target.closest && event.target.closest('.github-pr-preview-open')) clearTimeout(prefetchTimer);
    }

    document.addEventListener('pointerover', schedulePrefetch);
    document.addEventListener('focusin', schedulePrefetch);
    document.addEventListener('pointerout', cancelPrefetch);
    document.addEventListener('focusout', cancelPrefetch);

    function loadPreview(content, url, fresh) {
        content.dataset.previewUrl = url;
        content.textContent = 'Loading diff...';
        (fresh ? fetchPreview(url) : takePrefetched(url))
            .then(function(html) { content.innerHTML = html; formatDates(content); window.htmx.process(content); })
            .catch(function() { content.textContent = 'Could not load the pull request diff.'; });
    }

    document.addEventListener('click', function(event) {
        const openLink = event.target.closest('.github-pr-preview-open');
        if (openLink) {
            if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
            event.preventDefault();
            clearTimeout(prefetchTimer);
            const element = dialog();
            loadPreview(element.querySelector('.github-pr-preview-content'), openLink.href);
            element.showModal();
            return;
        }
        const element = event.target.closest('#github-pr-preview-dialog');
        if (!element) return;
        if (event.target.closest('.github-pr-preview-close')) element.close();
        const commentButton = event.target.closest('.github-pr-preview-comment-button');
        if (commentButton) commentButton.nextElementSibling.classList.add('is-open');
        const cancelButton = event.target.closest('.github-pr-preview-cancel');
        if (cancelButton) cancelButton.closest('form').classList.remove('is-open');
        const replyButton = event.target.closest('.github-pr-preview-reply-button');
        if (replyButton) replyButton.nextElementSibling.classList.add('is-open');
    });

    document.addEventListener('click', function(event) {
        const toggle = event.target.closest('.github-pr-preview-merge-dropdown-toggle');
        if (toggle) {
            const menu = toggle.closest('.github-pr-preview-merge-dropdown').querySelector('.github-pr-preview-merge-menu');
            const wasOpen = !menu.hidden;
            menu.hidden = wasOpen;
            toggle.setAttribute('aria-expanded', String(!wasOpen));
            return;
        }
        if (event.target.closest('.github-pr-preview-merge-menu-item')) {
            event.target.closest('.github-pr-preview-merge-menu').hidden = true;
            return;
        }
        const dropdown = event.target.closest('.github-pr-preview-merge-dropdown');
        if (!dropdown) {
            const menu = document.querySelector('.github-pr-preview-merge-menu');
            if (menu) menu.hidden = true;
        }
    });

    document.addEventListener('githubPRPreviewToast', function(event) {
        const toast = event.detail.value || event.detail;
        window.showToast(toast.message, toast.type);
    });

    document.addEventListener('githubPRPreviewReload', function(event) {
        const element = event.target.closest('#github-pr-preview-dialog');
        if (!element) return;
        const content = element.querySelector('.github-pr-preview-content');
        if (content && !element.open) return;
        if (!window.confirm(event.detail.message)) return;
        if (content) {
            loadPreview(content, content.dataset.previewUrl, true);
        } else {
            window.location.reload();
        }
    });

    formatDates(document);
})();
