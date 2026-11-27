/**
 * Track record view (GET /api/track-record). Honest by construction: every cell shows its sample size, groups under
 * 30 samples are greyed and labelled, all four horizons are always shown.
 */
const TrackView = (() => {
    const el = (tag, cls, text) => {
        const n = document.createElement(tag);
        if (cls) n.className = cls;
        if (text !== undefined && text !== null) n.textContent = text;
        return n;
    };
    const HORIZONS = ['1', '5', '15', '60'];
    const SECTIONS = [
        ['by_category', 'By category'], ['by_source', 'By source'], ['by_confidence', 'By confidence bucket'],
        ['by_asset', 'By asset'], ['by_origin', 'By origin'],
    ];
    let includeInvalidated = true;

    const fmtPct = (v, d = 2) => (v === null || v === undefined ? '-' : `${v > 0 ? '+' : ''}${v.toFixed(d)}%`);

    function cell(stats) {
        const td = el('td', 'tr-cell');
        if (!stats || !stats.n) { td.textContent = 'n=0'; td.classList.add('tr-empty'); return td; }
        const top = el('div', 'tr-hit', `${Math.round(stats.hit_rate * 100)}%`);
        const ci = stats.hit_rate_ci95;
        const sub = el('div', 'tr-sub',
            `${stats.n} cards (${stats.n_legs} legs, not independent) · 95% ${Math.round(ci[0] * 100)}-${Math.round(ci[1] * 100)}%`);
        const ret = el('div', 'tr-sub', `mean ${fmtPct(stats.mean_return_pct)} · median ${fmtPct(stats.median_return_pct)}`);
        td.append(top, sub, ret);
        if (stats.insufficient) {
            td.classList.add('tr-insufficient');
            td.appendChild(el('div', 'tr-flag', stats.flag));
        }
        return td;
    }

    function table(title, groups) {
        const wrap = el('section', 'tr-section');
        wrap.appendChild(el('h3', null, title));
        const keys = Object.keys(groups);
        if (!keys.length) { wrap.appendChild(el('p', 'tr-none', 'No resolved samples yet.')); return wrap; }
        const t = el('table', 'tr-table');
        const head = el('tr');
        head.appendChild(el('th', null, ''));
        HORIZONS.forEach(h => head.appendChild(el('th', null, `+${h} min`)));
        t.appendChild(head);
        keys.forEach(k => {
            const row = el('tr');
            row.appendChild(el('th', 'tr-key', k));
            HORIZONS.forEach(h => row.appendChild(cell(groups[k][h])));
            t.appendChild(row);
        });
        wrap.appendChild(t);
        return wrap;
    }

    function render(report) {
        const root = document.getElementById('track-body');
        root.textContent = '';
        const cov = report.coverage || {};
        const legs = cov.legs || {};
        const covLine = `${cov.cards || 0} cards · legs: ${legs.done || 0} resolved, ${legs.pending || 0} pending, ` +
            `${legs.failed || 0} failed (no price at signal time), ${legs.unpriced || 0} unpriced (no free feed, excluded), ` +
            `${legs.untracked || 0} without direction (excluded)`;
        root.appendChild(el('p', 'tr-cov', covLine));
        const unpriced = Object.keys(cov.unpriced_assets || {});
        if (unpriced.length) root.appendChild(el('p', 'tr-cov', `Unpriced assets: ${unpriced.join(', ')}`));
        root.appendChild(table('Overall', { 'all legs': report.overall }));
        SECTIONS.forEach(([key, title]) => root.appendChild(table(title, report[key] || {})));
        const notes = el('ul', 'tr-notes');
        (report.method || []).forEach(m => notes.appendChild(el('li', null, m)));
        root.appendChild(notes);
    }

    async function refresh() {
        try {
            const r = await fetch(`/api/track-record?include_invalidated=${includeInvalidated}`);
            if (r.ok) render(await r.json());
        } catch (e) { console.warn('track record load failed', e); }
    }

    document.addEventListener('DOMContentLoaded', () => {
        const box = document.getElementById('track-invalidated');
        if (box) box.addEventListener('change', () => { includeInvalidated = box.checked; refresh(); });
        const btn = document.getElementById('view-track-btn');
        if (btn) btn.addEventListener('click', () => switchView('track'));
    });

    return {
        refresh,
        container: () => document.getElementById('track-view'),
        button: () => document.getElementById('view-track-btn'),
    };
})();
window.TrackView = TrackView;
