let chartLibrary
let repoVersion = 0

document.addEventListener('repoToggled', () => { repoVersion++ }, true)

function loadCharts() {
    if (window.Chart) return Promise.resolve()
    if (!chartLibrary) {
        chartLibrary = new Promise((resolve, reject) => {
            const script = document.createElement('script')
            script.src = 'https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js'
            script.onload = resolve
            script.onerror = reject
            document.head.appendChild(script)
        })
    }
    return chartLibrary
}

class StatsPanel extends HTMLElement {
    connectedCallback() {
        if (this.repoVersion !== repoVersion || Date.now() >= this.expiresAt) {
            this.load(false)
        } else {
            this.drawCharts()
        }
    }

    disconnectedCallback() {
        this.destroyCharts()
        // Tabs moves a hidden panel into a document fragment.
        if (!this.parentNode) this.controller?.abort()
    }

    destroyCharts() {
        if (this.cleanup) this.cleanup()
        this.cleanup = null
    }

    async drawCharts() {
        if (!this.isConnected || !this.querySelector('canvas')) return
        try {
            await loadCharts()
        } catch {
            chartLibrary = null
            this.querySelectorAll('.chart-container').forEach(container => {
                container.textContent = 'Could not load charts. Try refreshing.'
            })
            return
        }
        if (!this.isConnected || this.cleanup || !this.querySelector('canvas')) return
        this.cleanup = initializeCharts(this)
    }

    async load(refresh) {
        this.repoVersion = repoVersion
        this.expiresAt = Date.now() + Number(this.dataset.ttl) * 1000
        this.controller?.abort()
        this.controller = new AbortController()
        const { signal } = this.controller
        const content = this.querySelector('#stats-content')
        const reviews = this.querySelector('#stats-reviews')
        this.destroyCharts()
        reviews.replaceChildren()
        const loadSection = async (target, url, label) => {
            target.innerHTML = `<div class="pr-loading" role="status"><div class="loading-spinner"></div>Loading ${label}...</div>`
            try {
                const response = await fetch(url + (refresh ? '&refresh=1' : ''), { signal })
                if (!response.ok || response.redirected) throw new Error()
                const html = await response.text()
                if (!signal.aborted) target.innerHTML = html
            } catch {
                if (!signal.aborted) {
                    target.innerHTML = `<p class="stats-error" role="alert">Could not load ${label}. Try refreshing.</p>`
                }
            }
        }
        await loadSection(content, this.dataset.content, 'PR statistics')
        if (signal.aborted || !this.parentNode || content.querySelector('.empty-state')) return
        this.drawCharts()
        await loadSection(reviews, this.dataset.reviews, 'review activity')
    }
}

customElements.define('prdash-stats', StatsPanel)

function initializeCharts(panel) {
    // Get theme-aware colors
    function getChartColors() {
        const style = getComputedStyle(document.documentElement);
        return {
            primary: style.getPropertyValue('--color-primary').trim() || '#0969da',
            success: style.getPropertyValue('--color-success').trim() || '#1a7f37',
            danger: style.getPropertyValue('--color-danger').trim() || '#cf222e',
            text: style.getPropertyValue('--color-text').trim() || '#24292f',
            textSecondary: style.getPropertyValue('--color-text-secondary').trim() || '#57606a',
            border: style.getPropertyValue('--color-border').trim() || '#d0d7de',
        };
    }

    const colors = getChartColors();
    const charts = [];

    // Common chart options
    const commonOptions = {
        animation: false,
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
            legend: {
                labels: {
                    color: colors.text,
                    font: { size: 12 }
                }
            }
        },
        scales: {
            x: {
                ticks: { color: colors.textSecondary },
                grid: { color: colors.border, drawBorder: false }
            },
            y: {
                ticks: { color: colors.textSecondary },
                grid: { color: colors.border, drawBorder: false },
                beginAtZero: true
            }
        }
    };

    const velocitySource = panel.querySelector('#velocityData');
    const velocityData = velocitySource && JSON.parse(velocitySource.textContent);

    // Velocity Chart (PRs over time)
    const velocityCtx = panel.querySelector('#velocityChart');
    if (velocityCtx) {
        const velocityChart = new Chart(velocityCtx, {
            type: 'line',
            data: {
                labels: velocityData.labels,
                datasets: [
                    {
                        label: 'Opened',
                        data: velocityData.opened,
                        borderColor: colors.primary,
                        backgroundColor: colors.primary + '20',
                        tension: 0.3,
                        fill: true
                    },
                    {
                        label: 'Merged',
                        data: velocityData.merged,
                        borderColor: colors.success,
                        backgroundColor: colors.success + '20',
                        tension: 0.3,
                        fill: true
                    }
                ]
            },
            options: {
                ...commonOptions,
                plugins: {
                    ...commonOptions.plugins,
                    title: {
                        display: true,
                        text: 'PR Activity Over Time',
                        color: colors.text
                    }
                }
            }
        });
        charts.push(velocityChart);
    }

    // Lines Changed Chart
    const linesCtx = panel.querySelector('#linesChart');
    if (linesCtx) {
        const linesChart = new Chart(linesCtx, {
            type: 'bar',
            data: {
                labels: velocityData.labels,
                datasets: [
                    {
                        label: 'Lines Added',
                        data: velocityData.linesAdded,
                        backgroundColor: colors.success + '80',
                        borderColor: colors.success,
                        borderWidth: 1
                    },
                    {
                        label: 'Lines Removed',
                        data: velocityData.linesRemoved,
                        backgroundColor: colors.danger + '80',
                        borderColor: colors.danger,
                        borderWidth: 1
                    }
                ]
            },
            options: {
                ...commonOptions,
                plugins: {
                    ...commonOptions.plugins,
                    title: {
                        display: true,
                        text: 'Lines Changed Over Time',
                        color: colors.text
                    }
                },
                scales: {
                    ...commonOptions.scales,
                    x: { ...commonOptions.scales.x, stacked: false },
                    y: { ...commonOptions.scales.y, stacked: false }
                }
            }
        });
        charts.push(linesChart);
    }

    // Repo Distribution Pie Chart
    const repoCtx = panel.querySelector('#repoChart');
    if (repoCtx) {
        const repoData = JSON.parse(panel.querySelector('#repoData').textContent);
        const repoChart = new Chart(repoCtx, {
            type: 'doughnut',
            data: {
                labels: repoData.labels,
                datasets: [{
                    data: repoData.values,
                    backgroundColor: [
                        colors.primary,
                        colors.success,
                        colors.danger,
                        colors.textSecondary,
                        '#bf8700',
                        '#0550ae',
                        '#1a7f37',
                        '#cf222e',
                        '#8250df',
                    ],
                    borderWidth: 0
                }]
            },
            options: {
                animation: false,
                responsive: true,
                maintainAspectRatio: false,
                plugins: {
                    legend: {
                        position: 'right',
                        labels: {
                            color: colors.text,
                            font: { size: 11 },
                            generateLabels(chart) {
                                return Chart.overrides.doughnut.plugins.legend.labels.generateLabels(chart).map(item => {
                                    if (item.text.length > 20) item.text = item.text.slice(0, 17) + '...'
                                    return item
                                })
                            },
                            boxWidth: 12,
                            padding: 8
                        }
                    }
                }
            }
        });
        charts.push(repoChart);
    }

    const observer = new MutationObserver(() => {
        panel.destroyCharts()
        panel.drawCharts()
    })
    observer.observe(document.documentElement, { attributeFilter: ['data-theme'] })
    return () => {
        observer.disconnect()
        charts.forEach(chart => chart.destroy())
    }
}

document.addEventListener('click', function(event) {
    const panel = event.target.closest('prdash-stats')
    if (!panel) return
    if (event.target.closest('#pr-refresh-btn')) {
        panel.load(true)
        return
    }
    const button = event.target.closest('.health-stat[data-toggle]')
    if (!button) return
    const target = panel.querySelector('#' + button.dataset.toggle)
    const opening = target.style.display === 'none'
    target.style.display = opening ? 'block' : 'none'
    button.querySelector('.health-stat-icon').textContent = opening ? '\u2212' : '+'
    button.classList.toggle('active', opening)
    button.setAttribute('aria-expanded', opening)
})
