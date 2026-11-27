/**
 * Signals view: fundamental signal cards (GET /api/cards, WebSocket card / card_update / cards_init).
 * Every string that came from a feed or a model is written with textContent (no HTML injection).
 */
const SignalsView = (() => {
    const cards = new Map();                 // id -> card (latest state)
    const view = { minConf: 0, category: '', asset: '', showInvalidated: true };
    let feed = null, empty = null, alertBox = null;

    const el = (tag, cls, text) => {
        const n = document.createElement(tag);
        if (cls) n.className = cls;
        if (text !== undefined && text !== null) n.textContent = text;
        return n;
    };

    const fmtTime = (ms) => new Date(ms).toLocaleTimeString([], { hour12: false });
    const pct = (v) => `${Math.round((v || 0) * 100)}%`;
    const ARROW = { UP: '▲', DOWN: '▼', WATCH: '◆' };
    const ORIGIN = { data_release: 'DATA', llm: 'LLM', rules: 'RULES', filing: 'FILING', watchlist: 'WATCHLIST' };

    function chip(leg) {
        const c = el('span', `fc-asset fc-${leg.direction.toLowerCase()} fc-${leg.conviction === 'core' ? 'core' : 'soft'}`);
        c.appendChild(el('span', 'fc-arrow', ARROW[leg.direction] || '?'));
        c.appendChild(el('span', 'fc-asset-name', leg.label || leg.asset));
        const tips = [leg.conviction === 'core' ? 'first-order effect' : leg.conviction === 'model' ? 'model call' : 'regime-dependent'];
        if (!leg.priced) tips.push('no free price feed: not in the track record');
        if (leg.direction === 'WATCH') tips.push('affected, direction unknown');
        c.title = tips.join(' · ');
        if (!leg.priced || leg.direction === 'WATCH') c.classList.add('fc-unpriced');
        return c;
    }

    function render(card) {
        const art = el('article', 'fcard');
        art.dataset.id = card.id;
        if (card.status === 'invalidated') art.classList.add('fc-invalidated');
        if ((card.conflicts || []).length) art.classList.add('fc-conflicted');

        if (card.status === 'invalidated') {
            const by = card.invalidated_by || {};
            const ban = el('div', 'fc-banner');
            ban.appendChild(el('strong', null, by.kind === 'retraction' ? 'RETRACTED' : 'CONTRADICTED'));
            ban.appendChild(el('span', null, ` by ${by.source || 'a later headline'}: ${by.headline || ''}`));
            art.appendChild(ban);
        }

        const head = el('div', 'fc-head');
        head.appendChild(el('span', 'fc-time', fmtTime(card.created_ms)));
        head.appendChild(el('span', 'fc-cat', (card.category || '').replace(/_/g, ' ')));
        head.appendChild(el('span', `fc-origin fc-origin-${card.origin}`, ORIGIN[card.origin] || card.origin));
        head.appendChild(el('span', 'fc-horizon', card.horizon));
        const conf = el('span', 'fc-conf', `conf ${pct(card.confidence)}`);
        conf.title = 'Confidence is a heuristic or model estimate, not a measured hit rate. See the Track record tab.';
        head.appendChild(conf);
        art.appendChild(head);

        const title = el('div', 'fc-headline');
        if (card.url && /^https?:\/\//i.test(card.url)) {
            const a = el('a', null, card.headline);
            a.href = card.url; a.target = '_blank'; a.rel = 'noopener noreferrer';
            title.appendChild(a);
        } else {
            title.textContent = card.headline;
        }
        art.appendChild(title);

        const assets = el('div', 'fc-assets');
        (card.assets || []).forEach(l => assets.appendChild(chip(l)));
        art.appendChild(assets);

        const why = el('div', 'fc-row');
        why.appendChild(el('span', 'fc-label', 'WHY'));
        why.appendChild(el('span', 'fc-text', card.thesis));
        art.appendChild(why);

        const inv = el('div', 'fc-row fc-wrong');
        inv.appendChild(el('span', 'fc-label', 'WRONG IF'));
        inv.appendChild(el('span', 'fc-text', (card.invalidation || {}).text || ''));
        art.appendChild(inv);

        (card.conflicts || []).forEach(c => {
            const row = el('div', 'fc-row fc-conflict');
            row.appendChild(el('span', 'fc-label', 'CONFLICT'));
            row.appendChild(el('span', 'fc-text',
                `${c.asset} ${c.direction} (${pct(c.confidence)}): ${c.headline}`));
            art.appendChild(row);
        });
        (card.challenges || []).forEach(c => {
            const row = el('div', 'fc-row fc-conflict');
            row.appendChild(el('span', 'fc-label', 'CHALLENGED'));
            row.appendChild(el('span', 'fc-text', `${c.source}: ${c.headline}`));
            art.appendChild(row);
        });

        const foot = el('div', 'fc-foot');
        const n = card.confirmations || 1;
        foot.appendChild(el('span', null, `${card.source_label || card.source} · reliability ${pct(card.source_reliability)} · ${n} source${n === 1 ? '' : 's'}`));
        if (card.playbook) foot.appendChild(el('span', 'fc-rule', `playbook: ${card.playbook.theme} (rule of thumb)`));
        art.appendChild(foot);
        return art;
    }

    function passes(card) {
        if (!view.showInvalidated && card.status === 'invalidated') return false;
        if ((card.confidence || 0) < view.minConf) return false;
        if (view.category && card.category !== view.category) return false;
        if (view.asset && !(card.assets || []).some(a => a.asset === view.asset)) return false;
        return true;
    }

    function redraw() {
        if (!feed) return;
        feed.textContent = '';
        const list = [...cards.values()].sort((a, b) => b.created_ms - a.created_ms).filter(passes);
        if (!list.length) { feed.appendChild(empty); return; }
        list.slice(0, 200).forEach(c => feed.appendChild(render(c)));
    }

    function showAlert(card) {
        if (!alertBox) return;
        const by = card.invalidated_by || {};
        const box = el('div', 'fc-alert');
        box.appendChild(el('strong', null, 'CARD INVALIDATED '));
        box.appendChild(el('span', null, `${card.headline} — ${by.kind || ''} by ${by.source || 'a later headline'}`));
        alertBox.prepend(box);
        setTimeout(() => box.remove(), 20000);
    }

    function put(card, isUpdate) {
        const prev = cards.get(card.id);
        cards.set(card.id, card);
        if (isUpdate && card.status === 'invalidated' && (!prev || prev.status !== 'invalidated')) showAlert(card);
        const mount = feed && feed.querySelector(`[data-id="${CSS.escape(card.id)}"]`);
        if (mount && passes(card)) mount.replaceWith(render(card));
        else redraw();
    }

    function handle(msg) {
        if (msg.type === 'cards_init') {
            (msg.cards || []).forEach(c => cards.set(c.id, c));
            redraw();
        } else if (msg.type === 'card') {
            put(msg.data, false);
        } else if (msg.type === 'card_update') {
            put(msg.data, true);
        }
    }

    async function load() {
        try {
            const r = await fetch('/api/cards?limit=200');
            if (r.ok) (await r.json()).forEach(c => cards.set(c.id, c));
        } catch (e) { console.warn('cards load failed', e); }
        refreshFilters();
        redraw();
    }

    function refreshFilters() {
        const cat = document.getElementById('sig-category');
        if (!cat) return;
        const seen = new Set([...cards.values()].map(c => c.category));
        const keep = cat.value;
        cat.textContent = '';
        cat.appendChild(Object.assign(el('option', null, 'All categories'), { value: '' }));
        [...seen].sort().forEach(c => cat.appendChild(Object.assign(el('option', null, c.replace(/_/g, ' ')), { value: c })));
        cat.value = keep;
    }

    function init() {
        feed = document.getElementById('signals-feed');
        alertBox = document.getElementById('signals-alerts');
        empty = el('div', 'empty-state');
        empty.appendChild(el('div', 'empty-icon', '🧭'));
        empty.appendChild(el('p', 'empty-title', 'No signal cards yet'));
        empty.appendChild(el('p', 'empty-sub', 'A card appears when a headline or data release moves identifiable assets.'));
        const bind = (id, fn) => { const n = document.getElementById(id); if (n) n.addEventListener('input', () => { fn(n); redraw(); }); };
        bind('sig-conf', n => { view.minConf = parseFloat(n.value) || 0; });
        bind('sig-category', n => { view.category = n.value; });
        bind('sig-asset', n => { view.asset = n.value.trim().toUpperCase(); });
        bind('sig-invalidated', n => { view.showInvalidated = n.checked; });
        load();
    }

    return { init, handle, redraw };
})();
