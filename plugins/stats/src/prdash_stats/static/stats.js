let repoVersion = 0

document.addEventListener('repoToggled', () => { repoVersion++ }, true)

function isFresh(section) {
    const expires = section.querySelector('[data-expires]')?.dataset.expires
    return Number(expires) * 1000 > Date.now()
}

class StatsPanel extends HTMLElement {
    connectedCallback() {
        this.querySelector('#pr-refresh-btn').onclick = () => this.load(true)
        this.load(false)
    }

    disconnectedCallback() {
        // Tabs keeps hidden panels in a document fragment, including pending requests.
        if (!this.parentNode) {
            this.controller?.abort()
            this.controller = null
        }
    }

    async load(refresh) {
        const reload = refresh || this.repoVersion !== repoVersion
        if (!reload && this.controller) return
        this.controller?.abort()
        const controller = new AbortController()
        this.controller = controller
        const { signal } = controller
        this.repoVersion = repoVersion
        const content = this.querySelector('#stats-content')
        const reviews = this.querySelector('#stats-reviews')
        try {
            if (reload) reviews.replaceChildren()
            if (reload || !isFresh(content)) {
                await this.loadSection(content, this.dataset.content, 'PR statistics', refresh, signal)
                if (signal.aborted) return
                if (content.querySelector('[data-no-repos]')) {
                    reviews.replaceChildren()
                    return
                }
                const periods = content.querySelector('#stats-periods')
                if (periods) {
                    const data = JSON.parse(periods.textContent)
                    content.querySelectorAll('figure').forEach(figure => drawChart(figure, data))
                }
            }
            if (reload || !isFresh(reviews)) {
                await this.loadSection(reviews, this.dataset.reviews, 'review activity', refresh, signal)
            }
        } finally {
            if (this.controller === controller) this.controller = null
        }
    }

    async loadSection(target, url, label, refresh, signal) {
        target.innerHTML = `<div class="pr-loading" role="status">
            <div class="loading-spinner"></div>Loading ${label}...
        </div>`
        let html
        try {
            const response = await fetch(url + (refresh ? '&refresh=1' : ''), { signal })
            if (!response.ok || response.redirected) throw new Error()
            html = await response.text()
        } catch {
            html = `<p class="stats-error" role="alert">Could not load ${label}. Try refreshing.</p>`
        }
        if (!signal.aborted) target.innerHTML = html
    }
}

customElements.define('prdash-stats', StatsPanel)

function position(index, count) {
    return `${100 * (index + 0.5) / count}%`
}

function drawAxes(figure, periods, peak) {
    const scale = figure.querySelector('.stats-scale')
    const unit = 10 ** Math.max(0, Math.floor(Math.log10(peak / 4)))
    const step = Math.max(1, Math.ceil(peak / (4 * unit)) * unit)
    for (let i = 4; i >= 0; i--) {
        const tick = document.createElement('span')
        tick.textContent = (step * i).toLocaleString()
        scale.append(tick)
    }

    const dates = figure.querySelector('.stats-dates')
    const count = periods.length
    const ticks = Math.min(count, 5)
    for (let i = 0; i < ticks; i++) {
        const index = Math.round(i * (count - 1) / Math.max(ticks - 1, 1))
        const tick = document.createElement('span')
        tick.textContent = periods[index].label
        tick.style.setProperty('--position', position(index, count))
        if (tick.textContent.includes(',')) tick.className = 'stats-year'
        dates.append(tick)
    }
    return step * 4
}

function drawSeries(svg, { key, values, button }, max, index) {
    const path = document.createElementNS(svg.namespaceURI, 'path')
    path.dataset.series = key
    if (key === 'added' || key === 'removed' || values.length === 1) {
        const offset = index ? 0.53 : 0.17
        path.setAttribute('d', values.map((value, i) => `M${i + offset},${max}v-${value}h0.3v${value}Z`).join(''))
    } else {
        const points = values.map((value, i) => `${i + 0.5},${max - value}`)
        path.setAttribute('d', 'M' + points.join('L'))
        path.classList.add('stats-line')
    }
    svg.append(path)
    button.onclick = () => {
        const hidden = path.classList.toggle('stats-hidden')
        button.setAttribute('aria-pressed', String(!hidden))
    }
}

function drawChart(figure, periods) {
    const plot = figure.querySelector('.stats-plot')
    const svg = plot.querySelector('svg')
    const slider = plot.querySelector('input')
    const date = figure.querySelector('.stats-date')
    const series = Array.from(figure.querySelectorAll('button'), button => {
        const key = button.dataset.series
        const values = periods.map(period => period[key])
        const total = values.reduce((sum, value) => sum + value, 0)
        return { key, values, total, button, output: button.querySelector('strong') }
    })

    const count = periods.length
    const peak = Math.max(...series.flatMap(line => line.values))
    const max = drawAxes(figure, periods, peak)
    svg.setAttribute('viewBox', `0 0 ${count} ${max}`)
    series.forEach((line, index) => drawSeries(svg, line, max, index))

    function show(index) {
        const period = periods[index]
        date.textContent = period ? period.label : 'Total'
        for (const { key, output, total } of series) {
            output.textContent = (period ? period[key] : total).toLocaleString()
        }
        plot.classList.toggle('inspecting', Boolean(period))
        if (period) {
            slider.value = index
            const values = series.map(({ key }) => `${period[key]} ${key}`)
            slider.setAttribute('aria-valuetext', [period.label, ...values].join(', '))
            plot.style.setProperty('--cursor', position(index, count))
        }
    }

    slider.max = count - 1
    slider.value = slider.max
    slider.onfocus = slider.oninput = () => show(slider.valueAsNumber)
    slider.onpointermove = event => {
        const index = Math.floor(event.offsetX * count / slider.clientWidth)
        show(Math.min(count - 1, Math.max(0, index)))
    }
    slider.onblur = slider.onpointerleave = () => show()
    show()
}
