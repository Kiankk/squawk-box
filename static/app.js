/**
 * ═══════════════════════════════════════════════════════════════
 * SQUAWK BOX v2.0 — Client-Side Application
 * WebSocket real-time headline feed + LLM trading dashboard
 * ═══════════════════════════════════════════════════════════════
 */

// ─── State ──────────────────────────────────────────────────────
const state = {
    ws: null,
    audioEnabled: true,
    audioQueue: [],
    isPlaying: false,
    headlineCount: 0,
    startingEquity: null,   // from /api/trading/status (executor.starting_equity)
    reconnectDelay: 1000,
    maxReconnectDelay: 30000,
    filters: {
        sources: new Set(['FIN_JUICE', 'WEB/RSS', 'TELEGRAM', 'SEC_EDGAR']),
        categories: new Set(['FED_SPEAK', 'MACRO_DATA', 'TRUMP_POLICY', 'GEO_RISK', 'COMMODITIES', 'MARKET_FLOW', 'EARNINGS', 'SEC_FILING', 'BREAKING',
                             'CRYPTO', 'CENTRAL_BANKS', 'TECH_AI', 'BANKING_CRISIS', 'ELECTION'])
    },
    stats: {
        'FIN_JUICE': 0,
        'WEB/RSS': 0,
        'TELEGRAM': 0,
        'SEC_EDGAR': 0
    },
    // Trading state
    currentView: 'signals',
    tradingEnabled: false,
    signalCount: 0,
};

// ─── DOM References ─────────────────────────────────────────────
const dom = {
    gate:          document.getElementById('audio-gate'),
    gateBtn:       document.getElementById('gate-btn'),
    app:           document.getElementById('app'),
    connStatus:    document.getElementById('conn-status'),
    connText:      document.querySelector('.conn-text'),
    clock:         document.getElementById('clock'),
    headlineCount: document.getElementById('headline-count'),
    feed:          document.getElementById('feed'),
    emptyState:    document.getElementById('empty-state'),
    audioToggle:   document.getElementById('audio-toggle'),
    clearBtn:      document.getElementById('clear-btn'),
    srcHealthBtn:  document.getElementById('src-health-btn'),
    srcHealthText: document.getElementById('src-health-text'),
    srcHealthPanel: document.getElementById('src-health-panel'),
    latencyBtn:    document.getElementById('latency-btn'),
    latencyText:   document.getElementById('latency-text'),
    latencyPanel:  document.getElementById('latency-panel'),
    calendarBtn:   document.getElementById('calendar-btn'),
    calendarText:  document.getElementById('calendar-text'),
    calendarPanel: document.getElementById('calendar-panel'),
    // Stats
    statFinjuice:  document.getElementById('stat-finjuice'),
    statRss:       document.getElementById('stat-rss'),
    statTelegram:  document.getElementById('stat-telegram'),
    statSec:       document.getElementById('stat-sec'),
    // Views
    signalsView:   document.getElementById('signals-view'),
    viewSignalsBtn: document.getElementById('view-signals-btn'),
    filterBar:     document.getElementById('filter-bar'),
    newsView:      document.getElementById('news-view'),
    tradingView:   document.getElementById('trading-view'),
    viewNewsBtn:   document.getElementById('view-news-btn'),
    viewTradingBtn: document.getElementById('view-trading-btn'),
    // Trading
    tradingToggleBtn: document.getElementById('trading-toggle-btn'),
    tradingToggleLabel: document.getElementById('trading-toggle-label'),
    tcMode:        document.getElementById('tc-mode'),
    tcLlm:         document.getElementById('tc-llm'),
    tcLlmText:     document.getElementById('tc-llm-text'),
    closeAllBtn:   document.getElementById('close-all-btn'),
    // P&L
    pnlEquity:     document.getElementById('pnl-equity'),
    pnlRealized:   document.getElementById('pnl-realized'),
    pnlUnrealized: document.getElementById('pnl-unrealized'),
    pnlTotal:      document.getElementById('pnl-total'),
    pnlWinrate:    document.getElementById('pnl-winrate'),
    pnlTrades:     document.getElementById('pnl-trades'),
    // Panels
    positionsContainer: document.getElementById('positions-container'),
    signalsContainer: document.getElementById('signals-container'),
    historyContainer: document.getElementById('history-container'),
    posCount:      document.getElementById('pos-count'),
    signalCountEl: document.getElementById('signal-count'),
    historyCount:  document.getElementById('history-count'),
};


// ═══════════════════════════════════════════════════════════════
//  AUDIO GATE
// ═══════════════════════════════════════════════════════════════

dom.gateBtn.addEventListener('click', () => {
    dom.gate.style.opacity = '0';
    dom.gate.style.transition = 'opacity 0.4s ease';
    setTimeout(() => {
        dom.gate.classList.add('hidden');
        dom.app.classList.remove('hidden');
        connectWebSocket();
        SignalsView.init();
        startClock();
        fetchTradingStatus();
        fetchSourceHealth();
        setInterval(fetchSourceHealth, 30000);
        fetchLatency();
        setInterval(fetchLatency, 30000);
        fetchCalendar();
        setInterval(fetchCalendar, 15000);
    }, 400);
});


// ═══════════════════════════════════════════════════════════════
//  VIEW SWITCHING
// ═══════════════════════════════════════════════════════════════

dom.viewSignalsBtn.addEventListener('click', () => switchView('signals'));
dom.viewNewsBtn.addEventListener('click', () => switchView('news'));
dom.viewTradingBtn.addEventListener('click', () => switchView('trading'));

// Every top-level view: its container and its button. Exactly one is visible.
function viewTable() {
    return {
        signals: [dom.signalsView, dom.viewSignalsBtn],
        news: [dom.newsView, dom.viewNewsBtn],
        trading: [dom.tradingView, dom.viewTradingBtn],
        ...(window.TrackView ? { track: [window.TrackView.container(), window.TrackView.button()] } : {}),
    };
}

function switchView(view) {
    state.currentView = view;
    const table = viewTable();
    Object.entries(table).forEach(([name, [container, button]]) => {
        if (!container || !button) return;
        container.classList.toggle('hidden', name !== view);
        button.classList.toggle('view-active', name === view);
    });
    if (dom.filterBar) dom.filterBar.classList.toggle('hidden', view !== 'news');
    if (view === 'trading') {
        fetchTradingStatus();
        if (typeof fetchPerformanceData === "function") {
            fetchPerformanceData();
        }
    }
    if (view === 'track' && window.TrackView) window.TrackView.refresh();
}


// ═══════════════════════════════════════════════════════════════
//  WEBSOCKET CONNECTION
// ═══════════════════════════════════════════════════════════════

function connectWebSocket() {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const wsUrl = `${protocol}//${window.location.host}/ws`;

    state.ws = new WebSocket(wsUrl);

    state.ws.onopen = () => {
        setConnectionStatus(true);
        state.reconnectDelay = 1000;
        // When the server requires the key for reads, the first message authenticates the socket (ignored otherwise).
        const wsKey = (window.squawkStoredKey && window.squawkStoredKey()) || '';
        if (wsKey) state.ws.send(JSON.stringify({ type: 'auth', key: wsKey }));
        console.log('[WS] Connected');
    };

    state.ws.onclose = () => {
        setConnectionStatus(false);
        console.log(`[WS] Disconnected. Reconnecting in ${state.reconnectDelay}ms...`);
        setTimeout(connectWebSocket, state.reconnectDelay);
        state.reconnectDelay = Math.min(state.reconnectDelay * 2, state.maxReconnectDelay);
    };

    state.ws.onerror = (err) => {
        console.error('[WS] Error:', err);
    };

    state.ws.onmessage = (event) => {
        try {
            const msg = JSON.parse(event.data);
            handleMessage(msg);
        } catch (e) {
            console.error('[WS] Parse error:', e);
        }
    };

    // Keep-alive ping
    setInterval(() => {
        if (state.ws && state.ws.readyState === WebSocket.OPEN) {
            state.ws.send('ping');
        }
    }, 30000);
}

function setConnectionStatus(connected) {
    const el = dom.connStatus;
    if (connected) {
        el.className = 'conn-badge connected';
        dom.connText.textContent = 'LIVE';
    } else {
        el.className = 'conn-badge disconnected';
        dom.connText.textContent = 'OFFLINE';
    }
}


// ═══════════════════════════════════════════════════════════════
//  MESSAGE HANDLER
// ═══════════════════════════════════════════════════════════════

function handleMessage(msg) {
    switch (msg.type) {
        case 'init':
            if (msg.headlines && msg.headlines.length > 0) {
                dom.emptyState?.remove();
                msg.headlines.reverse().forEach(h => addHeadline(h, false));
            }
            break;

        case 'headline':
            dom.emptyState?.remove();
            addHeadline(msg.data, true);
            break;

        case 'stats':
            if (msg.data) updateStatsFromServer(msg.data);
            break;

        case 'audio_ready':
            attachAudioToHeadline(msg.id, msg.audio_url);
            break;

        // ─── Trading Events ─────────────────────────────────
        case 'trading_status':
            updateTradingStatus(msg.data);
            break;

        case 'trade_signal':
            addSignalCard(msg.data);
            break;

        case 'trade_executed':
            handleTradeExecuted(msg.data);
            break;

        case 'trade_closed':
            handleTradeClosed(msg.data);
            break;

        case 'position_update':
            updatePositions(msg.data);
            break;

        case 'trading_toggle':
            updateTradingToggle(msg.data.enabled);
            break;

        case 'headline_update':
            applyHeadlineUpdate(msg.data);
            break;

        case 'data_release':
            handleDataRelease(msg.data);
            break;

        case 'cards_init':
        case 'card':
        case 'card_update':
            SignalsView.handle(msg);
            break;

        case 'pong':
            break;

        default:
            console.log('[WS] Unknown message type:', msg.type);
    }
}


// ═══════════════════════════════════════════════════════════════
//  HEADLINE RENDERING (unchanged logic)
// ═══════════════════════════════════════════════════════════════

function getSourceClass(source) {
    const map = {
        'FIN_JUICE': 'source-finjuice',
        'WEB/RSS':   'source-rss',
        'TELEGRAM':  'source-telegram',
        'SEC_EDGAR': 'source-sec'
    };
    return map[source] || 'source-rss';
}

function getSentimentIcon(sentiment) {
    const map = {
        'BULLISH':  '▲',
        'BEARISH':  '▼',
        'NEUTRAL':  '●'
    };
    return map[sentiment] || '●';
}

function addHeadline(data, isNew) {
    state.headlineCount++;
    dom.headlineCount.textContent = `${state.headlineCount} headlines`;

    if (state.stats[data.source] !== undefined) {
        state.stats[data.source]++;
    }
    updateStats();

    const visible = state.filters.sources.has(data.source) &&
                    state.filters.categories.has(data.category);

    const el = document.createElement('div');
    el.className = `headline priority-${data.priority || 0}`;
    el.dataset.source = data.source;
    el.dataset.category = data.category;
    el.dataset.id = data.id;
    if (data.source_label) {
        const rel = typeof data.reliability === 'number' ? ` (reliability ${(data.reliability * 100).toFixed(0)}%)` : '';
        el.title = `${data.source_label}${rel}`;
    }

    if (!visible) el.style.display = 'none';
    if (isNew) el.classList.add('headline-flash');

    const titleContent = data.url
        ? `<a href="${escapeHtml(data.url)}" target="_blank" rel="noopener">${escapeHtml(data.title)}</a>`
        : escapeHtml(data.title);

    el.innerHTML = `
        <span class="hl-time">${escapeHtml(data.timestamp)}</span>
        <span class="hl-source ${getSourceClass(data.source)}">${escapeHtml(data.source)}</span>
        <span class="hl-category cat-${data.category}">${escapeHtml(data.category)}</span>
        <span class="hl-sentiment sent-${data.sentiment}">${getSentimentIcon(data.sentiment)}</span>
        ${data.fast_lane ? '<span class="hl-fast" title="Fast lane: official / high-reliability source, shown before any analysis">&#9889;</span>' : ''}
        <span class="hl-title">${titleContent}${releaseHtml(data.releases)}</span>
        ${confirmationBadge(data.confirmations, data.confirmation_sources)}
        ${signalBadge(data.signal)}
        ${data.audio_url ? `<span class="hl-audio" data-audio="${escapeHtml(data.audio_url)}" title="Play audio">🔊</span>` : ''}
    `;

    const audioBtn = el.querySelector('.hl-audio');
    if (audioBtn) {
        audioBtn.addEventListener('click', () => {
            playAudio(audioBtn.dataset.audio, audioBtn);
        });
    }

    dom.feed.prepend(el);

    while (dom.feed.children.length > 300) {
        dom.feed.removeChild(dom.feed.lastChild);
    }

    if (isNew && visible && state.audioEnabled && data.priority > 0) {
        playAlertBeep(data.priority);
    }

    if (isNew && data.audio_url && state.audioEnabled && visible) {
        enqueueAudio(data.audio_url);
    }
}

function confirmationBadge(count, sources) {
    if (!count || count < 2) return '';
    const tip = (sources || []).join(', ');
    return `<span class="hl-conf" title="Confirmed by: ${escapeHtml(tip)}">&times;${count}</span>`;
}

function releaseHtml(releases) {
    if (!releases || !releases.length) return '';
    return releases.map(r => {
        const arrows = (r.impact || []).map(i => `${escapeHtml(i.instrument)}${i.direction === 'UP' ? '&#9650;' : '&#9660;'}`).join(' ');
        const tip = `rules-based DATA_RELEASE (no LLM); surprise ${r.surprise} ${r.unit}, z ${r.z}; ` +
                    `forecast from ${r.forecast_source}. Equities/gold/BTC/oil reactions are regime-dependent.`;
        return `<div class="hl-release rel-${escapeHtml(r.bias)}${r.duplicate ? ' rel-dup' : ''}" title="${escapeHtml(tip)}">` +
               `<span class="rel-tag">DATA ${escapeHtml(r.magnitude)}</span> ${escapeHtml(r.line)}` +
               `${arrows ? ` <span class="rel-impact">${arrows}</span>` : ''}</div>`;
    }).join('');
}

function handleDataRelease(data) {
    // Releases parsed from a headline are already embedded in it. One without a headline (a calendar
    // feed that published an actual) gets its own row.
    if (!data || !data.release) return;
    if (data.headline_id && document.querySelector(`.headline[data-id="${data.headline_id}"]`)) return;
    dom.emptyState?.remove();
    const now = new Date();
    addHeadline({
        id: `rel-${now.getTime()}`, timestamp: now.toLocaleTimeString('en-US', { hour12: false }),
        source: 'WEB/RSS', category: 'MACRO_DATA', sentiment: 'NEUTRAL', title: data.release.name + ' released',
        priority: 3, releases: [data.release], source_label: 'Economic calendar',
    }, true);
}

function signalBadge(sig) {
    if (!sig) return '';
    const dir = sig.direction || 'NO_TRADE';
    const label = dir === 'NO_TRADE' ? 'NO TRADE' : `${dir} ${sig.instrument || ''}`;
    const conf = typeof sig.confidence === 'number' ? ` ${Math.round(sig.confidence * 100)}%` : '';
    const tip = [sig.signal_source === 'rules_fallback' ? 'rules fallback (LLM unavailable)' : 'LLM signal',
                 sig.reasoning || ''].filter(Boolean).join(': ');
    return `<span class="hl-signal sig-${escapeHtml(dir)}" title="${escapeHtml(tip)}">${escapeHtml(label)}${conf}</span>`;
}

function applyHeadlineUpdate(data) {
    if (!data || !data.id) return;
    const el = document.querySelector(`.headline[data-id="${data.id}"]`);
    if (!el) return;
    if (data.confirmations !== undefined) {
        const old = el.querySelector('.hl-conf');
        if (old) old.remove();
        const html = confirmationBadge(data.confirmations, data.confirmation_sources);
        if (html) el.querySelector('.hl-title')?.insertAdjacentHTML('afterend', html);
    }
    if (data.signal) {
        el.querySelector('.hl-signal')?.remove();
        el.insertAdjacentHTML('beforeend', signalBadge(data.signal));
    }
    if (typeof data.priority === 'number') {
        el.className = el.className.replace(/priority-\d/, `priority-${data.priority}`);
    }
}

function attachAudioToHeadline(id, url) {
    const el = document.querySelector(`.headline[data-id="${id}"]`);
    if (!el) return;
    if (el.querySelector('.hl-audio')) return;

    const audioBtn = document.createElement('span');
    audioBtn.className = 'hl-audio';
    audioBtn.dataset.audio = url;
    audioBtn.title = 'Play audio';
    audioBtn.textContent = '🔊';
    
    audioBtn.addEventListener('click', () => {
        playAudio(url, audioBtn);
    });
    
    el.appendChild(audioBtn);

    if (state.audioEnabled && el.style.display !== 'none') {
        enqueueAudio(url);
    }
}


// ═══════════════════════════════════════════════════════════════
//  TRADING — Signal Cards
// ═══════════════════════════════════════════════════════════════

function addSignalCard(data) {
    state.signalCount++;
    dom.signalCountEl.textContent = state.signalCount;

    // Remove empty state
    const empty = dom.signalsContainer.querySelector('.empty-panel');
    if (empty) empty.remove();

    const dirClass = data.direction === 'LONG' ? 'long' :
                     data.direction === 'SHORT' ? 'short' : 'no-trade';

    const confClass = data.confidence >= 0.85 ? 'high' :
                      data.confidence >= 0.70 ? 'medium' : 'low';

    const urgClass = data.urgency === 'IMMEDIATE' ? 'immediate' : '';

    const timeStr = data.timestamp ? new Date(data.timestamp).toLocaleTimeString('en-US', { hour12: false }) : '';

    const el = document.createElement('div');
    el.className = `signal-card signal-${dirClass}`;

    el.innerHTML = `
        <div class="signal-top">
            <span class="signal-dir ${dirClass}">${escapeHtml(data.direction)}</span>
            <span class="signal-inst">${escapeHtml(data.instrument)}</span>
            <span class="signal-conf ${confClass}">${(data.confidence * 100).toFixed(0)}%</span>
            <span class="signal-urgency ${urgClass}">${escapeHtml(data.urgency)}</span>
            ${data.is_tradeable ? '<span style="color:var(--bullish);font-size:10px">⚡ TRADEABLE</span>' : ''}
            <span class="signal-time">${timeStr}</span>
        </div>
        <div class="signal-reasoning">${escapeHtml(data.reasoning)}</div>
        <div class="signal-headline-ref">📰 ${escapeHtml(data.headline || '')}</div>
    `;

    dom.signalsContainer.prepend(el);

    // Limit signal cards
    while (dom.signalsContainer.children.length > 50) {
        dom.signalsContainer.removeChild(dom.signalsContainer.lastChild);
    }

    // Play alert for tradeable signals
    if (data.is_tradeable && state.audioEnabled) {
        playTradeBeep();
    }
}

function playTradeBeep() {
    if (!state.audioEnabled) return;
    if (audioCtx.state === 'suspended') audioCtx.resume();
    
    const osc = audioCtx.createOscillator();
    const gainNode = audioCtx.createGain();
    osc.connect(gainNode);
    gainNode.connect(audioCtx.destination);
    
    // Double beep for trade signals
    osc.type = 'sine';
    osc.frequency.setValueAtTime(1047, audioCtx.currentTime); // C6
    osc.frequency.setValueAtTime(1319, audioCtx.currentTime + 0.08); // E6
    gainNode.gain.setValueAtTime(0.12, audioCtx.currentTime);
    gainNode.gain.exponentialRampToValueAtTime(0.01, audioCtx.currentTime + 0.2);
    osc.start();
    osc.stop(audioCtx.currentTime + 0.2);
}


// ═══════════════════════════════════════════════════════════════
//  TRADING — Position Management
// ═══════════════════════════════════════════════════════════════

function handleTradeExecuted(data) {
    if (data.action === 'OPEN' && data.position) {
        renderPosition(data.position);
    }
}

function handleTradeClosed(data) {
    // Remove position card
    const posCard = document.querySelector(`.position-card[data-id="${data.position_id}"]`);
    if (posCard) {
        posCard.classList.add(data.pnl >= 0 ? 'trade-flash-win' : 'trade-flash-loss');
        setTimeout(() => posCard.remove(), 1000);
    }

    // Update P&L
    updatePnlValue(dom.pnlEquity, data.equity, false);
    updatePnlValue(dom.pnlRealized, data.pnl, true);

    // Add to history
    addHistoryRow(data);

    // Update position count
    const posCards = dom.positionsContainer.querySelectorAll('.position-card');
    dom.posCount.textContent = Math.max(0, posCards.length - 1); // -1 for the one being removed
}

function renderPosition(pos) {
    // Remove empty state
    const empty = dom.positionsContainer.querySelector('.empty-panel');
    if (empty) empty.remove();

    const el = document.createElement('div');
    el.className = 'position-card';
    el.dataset.id = pos.id;

    const pnlClass = pos.unrealized_pnl >= 0 ? 'positive' : 'negative';
    const pnlStr = formatPnl(pos.unrealized_pnl);

    el.innerHTML = `
        <span class="pos-direction ${pos.direction.toLowerCase()}">${pos.direction}</span>
        <span class="pos-instrument">${escapeHtml(pos.instrument)}</span>
        <div class="pos-info">
            <span class="pos-prices">Entry: $${pos.entry_price.toLocaleString(undefined, {minimumFractionDigits:2})} | SL: <span class="pos-sl-val">$${pos.stop_loss.toLocaleString()}</span> | TP: $${pos.take_profit.toLocaleString()} <span class="trailing-tag" style="display:${pos.trailing_active ? 'inline-block' : 'none'}; background:#2563eb; color:white; padding: 2px 6px; border-radius:4px; font-size:10px; margin-left:8px;">[TRAILING]</span></span>
            <span class="pos-headline">${escapeHtml(pos.headline_text || '')}</span>
        </div>
        <span class="pos-pnl ${pnlClass}">${pnlStr}</span>
        <button class="pos-close-btn" onclick="closePosition('${pos.id}')">CLOSE</button>
    `;

    dom.positionsContainer.prepend(el);
    dom.posCount.textContent = dom.positionsContainer.querySelectorAll('.position-card').length;
}

function updatePositions(data) {
    if (!data || !data.positions) return;

    // Update P&L strip
    updatePnlValue(dom.pnlEquity, data.equity, false);
    updatePnlValue(dom.pnlUnrealized, data.unrealized_pnl, true);
    if (typeof data.starting_equity === 'number') state.startingEquity = data.starting_equity;
    if (typeof state.startingEquity === 'number') {
        updatePnlValue(dom.pnlTotal, data.equity - state.startingEquity, true);
    }

    // Update each position's P&L and Trailing states
    data.positions.forEach(pos => {
        const card = document.querySelector(`.position-card[data-id="${pos.id}"]`);
        if (card) {
            const pnlEl = card.querySelector('.pos-pnl');
            if (pnlEl) {
                const pnlClass = pos.unrealized_pnl >= 0 ? 'positive' : 'negative';
                pnlEl.className = `pos-pnl ${pnlClass}`;
                pnlEl.textContent = formatPnl(pos.unrealized_pnl);
            }
            const slEl = card.querySelector('.pos-sl-val');
            if (slEl) slEl.textContent = '$' + pos.stop_loss.toLocaleString();
            const trailingTag = card.querySelector('.trailing-tag');
            if (trailingTag) trailingTag.style.display = pos.trailing_active ? 'inline-block' : 'none';
        }
    });
}

function addHistoryRow(data) {
    const empty = dom.historyContainer.querySelector('.empty-panel');
    if (empty) empty.remove();

    const pnlClass = data.pnl >= 0 ? 'positive' : 'negative';
    const el = document.createElement('div');
    el.className = `history-row ${data.pnl >= 0 ? 'trade-flash-win' : 'trade-flash-loss'}`;

    el.innerHTML = `
        <span class="hist-time">${new Date().toLocaleTimeString('en-US', { hour12: false })}</span>
        <span class="hist-dir ${data.direction?.toLowerCase() || ''}">${data.direction || ''}</span>
        <span class="hist-inst">${escapeHtml(data.instrument || '')}</span>
        <span class="hist-prices">Entry: $${(data.entry_price || 0).toLocaleString(undefined, {minimumFractionDigits:2})} → Exit: $${(data.exit_price || 0).toLocaleString(undefined, {minimumFractionDigits:2})}</span>
        <span class="hist-pnl ${pnlClass}">${formatPnl(data.pnl)}</span>
        <span class="hist-reason">${escapeHtml(data.reason || '')}</span>
    `;

    dom.historyContainer.prepend(el);
    const count = dom.historyContainer.querySelectorAll('.history-row').length;
    dom.historyCount.textContent = count;
}


// ═══════════════════════════════════════════════════════════════
//  TRADING — Controls
// ═══════════════════════════════════════════════════════════════

// Mutating endpoints need X-API-Key when the server has SQUAWK_API_KEY set.
// The key is read from localStorage ('squawk_api_key'); on 401 we ask once and store it.
function storedApiKey() {
    try { return localStorage.getItem('squawk_api_key') || ''; } catch (e) { return ''; }
}

async function apiPost(url, body) {
    const send = () => {
        const key = storedApiKey();
        // X-Requested-With is a custom header a cross-site HTML form cannot send: the server requires it.
        const headers = { 'X-Requested-With': 'squawkbox' };
        if (key) headers['X-API-Key'] = key;
        const init = { method: 'POST', headers };
        if (body !== undefined) {
            headers['Content-Type'] = 'application/json';
            init.body = JSON.stringify(body);
        }
        return fetch(url, init);
    };
    let resp = await send();
    if (resp.status === 401) {
        const entered = window.prompt('This server requires an API key (X-API-Key):');
        if (entered) {
            try { localStorage.setItem('squawk_api_key', entered.trim()); } catch (e) { /* ignore */ }
            resp = await send();
        }
    }
    return resp;
}

dom.tradingToggleBtn.addEventListener('click', async () => {
    try {
        const resp = await apiPost('/api/trading/toggle', { enabled: !state.tradingEnabled });
        const data = await resp.json();
        if (resp.ok) updateTradingToggle(data.trading_enabled);
        else console.warn('Toggle trading rejected:', data.detail || resp.status);
    } catch (e) {
        console.error('Toggle trading failed:', e);
    }
});

dom.closeAllBtn.addEventListener('click', async () => {
    if (!confirm('⚠️ Close ALL open positions?')) return;
    try {
        const resp = await apiPost('/api/trading/close-all');
        const data = await resp.json();
        console.log('Close all result:', data);
    } catch (e) {
        console.error('Close all failed:', e);
    }
});

async function closePosition(posId) {
    try {
        const resp = await apiPost(`/api/trading/close/${posId}`);
        const data = await resp.json();
        console.log('Close position result:', data);
    } catch (e) {
        console.error('Close position failed:', e);
    }
}

function updateTradingToggle(enabled) {
    state.tradingEnabled = enabled;
    const btn = dom.tradingToggleBtn;
    const label = dom.tradingToggleLabel;

    if (enabled) {
        btn.classList.remove('trading-off');
        btn.classList.add('trading-on');
        label.textContent = 'AUTO-TRADE ON';
    } else {
        btn.classList.remove('trading-on');
        btn.classList.add('trading-off');
        label.textContent = 'AUTO-TRADE OFF';
    }
}

function updateTradingStatus(data) {
    if (!data) return;

    updateTradingToggle(data.enabled);

    if (data.mode) {
        dom.tcMode.textContent = data.mode === 'PAPER' ? '📝 PAPER MODE' : data.mode === 'TESTNET' ? '🧪 TESTNET MODE' : '🔴 LIVE MODE';
    }

    if (data.executor) {
        if (typeof data.executor.starting_equity === 'number') state.startingEquity = data.executor.starting_equity;
        updatePnlValue(dom.pnlEquity, data.executor.equity, false);
        updatePnlValue(dom.pnlRealized, data.executor.realized_pnl, true);
        updatePnlValue(dom.pnlUnrealized, data.executor.unrealized_pnl, true);
        updatePnlValue(dom.pnlTotal, data.executor.total_pnl, true);

        // Render existing positions
        if (data.executor.positions) {
            data.executor.positions.forEach(pos => renderPosition(pos));
        }
    }
}

async function fetchTradingStatus() {
    try {
        const resp = await fetch('/api/trading/status');
        const data = await resp.json();

        updateTradingToggle(data.trading_enabled);
        
        if (data.mode) {
            dom.tcMode.textContent = data.mode === 'PAPER' ? '📝 PAPER MODE' : data.mode === 'TESTNET' ? '🧪 TESTNET MODE' : '🔴 LIVE MODE';
        }

        // LLM status
        const llmDot = dom.tcLlm.querySelector('.llm-dot');
        if (data.llm_healthy) {
            llmDot.className = 'llm-dot online';
            dom.tcLlmText.textContent = 'LLM ONLINE';
        } else {
            llmDot.className = 'llm-dot offline';
            dom.tcLlmText.textContent = 'LLM OFFLINE';
        }

        if (data.executor) {
            if (typeof data.executor.starting_equity === 'number') state.startingEquity = data.executor.starting_equity;
            updatePnlValue(dom.pnlEquity, data.executor.equity, false);
            updatePnlValue(dom.pnlRealized, data.executor.realized_pnl, true);
            updatePnlValue(dom.pnlUnrealized, data.executor.unrealized_pnl, true);
            updatePnlValue(dom.pnlTotal, data.executor.total_pnl, true);
        }

        if (data.signal_manager) {
            dom.pnlTrades.textContent = data.signal_manager.daily_trade_count || 0;
        }

    } catch (e) {
        console.error('Fetch trading status failed:', e);
    }
}

// Auto-refresh trading status every 10s when on trading view
setInterval(() => {
    if (state.currentView === 'trading') {
        fetchTradingStatus();
        fetchPerformanceData();
    }
}, 10000);


// ═══════════════════════════════════════════════════════════════
//  HELPERS
// ═══════════════════════════════════════════════════════════════

function formatPnl(value) {
    if (value === undefined || value === null) return '$0.00';
    const prefix = value >= 0 ? '+$' : '-$';
    return `${prefix}${Math.abs(value).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function updatePnlValue(el, value, colorize) {
    if (!el) return;
    if (colorize) {
        el.className = `pnl-value ${value > 0 ? 'positive' : value < 0 ? 'negative' : 'neutral'}`;
    }
    if (typeof value === 'number') {
        el.textContent = colorize ? formatPnl(value) : `$${value.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
    }
}


// ═══════════════════════════════════════════════════════════════
//  AUDIO ENGINE
// ═══════════════════════════════════════════════════════════════

const audioCtx = new (window.AudioContext || window.webkitAudioContext)();

function playAlertBeep(priority) {
    if (!state.audioEnabled) return;
    if (audioCtx.state === 'suspended') audioCtx.resume();
    
    const osc = audioCtx.createOscillator();
    const gainNode = audioCtx.createGain();
    
    osc.connect(gainNode);
    gainNode.connect(audioCtx.destination);
    
    if (priority >= 2) {
        osc.type = 'square';
        osc.frequency.setValueAtTime(880, audioCtx.currentTime);
        osc.frequency.exponentialRampToValueAtTime(440, audioCtx.currentTime + 0.15);
        gainNode.gain.setValueAtTime(0.15, audioCtx.currentTime);
        gainNode.gain.exponentialRampToValueAtTime(0.01, audioCtx.currentTime + 0.15);
        osc.start();
        osc.stop(audioCtx.currentTime + 0.15);
    } else {
        osc.type = 'sine';
        osc.frequency.setValueAtTime(660, audioCtx.currentTime);
        gainNode.gain.setValueAtTime(0.1, audioCtx.currentTime);
        gainNode.gain.exponentialRampToValueAtTime(0.01, audioCtx.currentTime + 0.1);
        osc.start();
        osc.stop(audioCtx.currentTime + 0.1);
    }
}

function enqueueAudio(url) {
    state.audioQueue.push(url);
    if (!state.isPlaying) {
        playNextInQueue();
    }
}

function playNextInQueue() {
    if (state.audioQueue.length === 0) {
        state.isPlaying = false;
        return;
    }

    state.isPlaying = true;
    const url = state.audioQueue.shift();
    playAudio(url);
}

function playAudio(url, btn) {
    const audio = new Audio(url);

    if (btn) {
        btn.classList.add('playing');
    }

    audio.onended = () => {
        if (btn) btn.classList.remove('playing');
        playNextInQueue();
    };

    audio.onerror = () => {
        console.warn('[Audio] Playback failed:', url);
        if (btn) btn.classList.remove('playing');
        playNextInQueue();
    };

    audio.play().catch(err => {
        console.warn('[Audio] Play blocked:', err.message);
        if (btn) btn.classList.remove('playing');
        playNextInQueue();
    });
}


// ═══════════════════════════════════════════════════════════════
//  FILTER SYSTEM
// ═══════════════════════════════════════════════════════════════

document.querySelectorAll('.filter-chip').forEach(chip => {
    chip.addEventListener('click', () => {
        const type = chip.dataset.filterType;
        const value = chip.dataset.value;
        const filterSet = type === 'source' ? state.filters.sources : state.filters.categories;

        if (chip.classList.contains('active')) {
            chip.classList.remove('active');
            filterSet.delete(value);
        } else {
            chip.classList.add('active');
            filterSet.add(value);
        }

        applyFilters();
    });
});

function applyFilters() {
    document.querySelectorAll('.headline').forEach(el => {
        const source = el.dataset.source;
        const category = el.dataset.category;
        const visible = state.filters.sources.has(source) &&
                        state.filters.categories.has(category);
        el.style.display = visible ? '' : 'none';
    });
}


// ═══════════════════════════════════════════════════════════════
//  CONTROLS
// ═══════════════════════════════════════════════════════════════

dom.audioToggle.addEventListener('click', () => {
    state.audioEnabled = !state.audioEnabled;
    const btn = dom.audioToggle;
    const label = btn.querySelector('.btn-label');

    if (state.audioEnabled) {
        btn.classList.remove('audio-off');
        btn.classList.add('audio-on');
        label.textContent = '🔊 SQUAWK';
    } else {
        btn.classList.remove('audio-on');
        btn.classList.add('audio-off');
        label.textContent = '🔇 MUTED';
        state.audioQueue = [];
    }
});

dom.clearBtn.addEventListener('click', () => {
    dom.feed.innerHTML = '';
    state.headlineCount = 0;
    dom.headlineCount.textContent = '0 headlines';
});

// Keyboard shortcuts
document.addEventListener('keydown', (e) => {
    if (e.key === 'm' || e.key === 'M') {
        dom.audioToggle.click();
    }
    if (e.key === 't' || e.key === 'T') {
        switchView(state.currentView === 'news' ? 'trading' : 'news');
    }
});


// ═══════════════════════════════════════════════════════════════
//  STATS
// ═══════════════════════════════════════════════════════════════

function updateStats() {
    dom.statFinjuice.textContent = state.stats['FIN_JUICE'] || 0;
    dom.statRss.textContent      = state.stats['WEB/RSS'] || 0;
    dom.statTelegram.textContent  = state.stats['TELEGRAM'] || 0;
    dom.statSec.textContent       = state.stats['SEC_EDGAR'] || 0;
}

function updateStatsFromServer(data) {
    if (data.by_source) {
        Object.assign(state.stats, data.by_source);
        updateStats();
    }
    if (data.total) {
        state.headlineCount = data.total;
        dom.headlineCount.textContent = `${data.total} headlines`;
    }
}


// ═══════════════════════════════════════════════════════════════
//  SOURCE HEALTH
// ═══════════════════════════════════════════════════════════════

async function fetchSourceHealth() {
    try {
        const resp = await fetch('/api/sources');
        if (!resp.ok) return;
        renderSourceHealth(await resp.json());
    } catch (e) {
        console.warn('Fetch source health failed:', e);
    }
}

function renderSourceHealth(sources) {
    if (!dom.srcHealthBtn) return;
    const enabled = sources.filter(s => s.enabled && s.health);
    const ok = enabled.filter(s => s.health.status === 'ok').length;
    const down = enabled.filter(s => s.health.status === 'down').length;
    dom.srcHealthText.textContent = `SOURCES ${ok}/${enabled.length}`;
    dom.srcHealthBtn.className = 'src-health-btn ' + (down > 0 ? 'bad' : (ok < enabled.length ? 'warn' : 'good'));

    const rows = enabled.map(s => {
        const h = s.health;
        const when = h.last_ok ? new Date(h.last_ok).toLocaleTimeString('en-US', { hour12: false }) : '-';
        const err = h.last_error && h.consecutive_failures ? ` - ${escapeHtml(h.last_error)}` : '';
        return `<div class="src-row"><span class="src-dot ${h.status}"></span>` +
               `<span class="src-name">${escapeHtml(s.label)}</span>` +
               `<span class="src-meta">${(s.reliability * 100).toFixed(0)}% | ${h.items_emitted}/${h.items_seen} | ${when}${err}</span></div>`;
    }).join('');
    dom.srcHealthPanel.innerHTML = rows || '<div class="src-row">No sources</div>';
}

if (dom.srcHealthBtn) {
    dom.srcHealthBtn.addEventListener('click', () => dom.srcHealthPanel.classList.toggle('hidden'));
}


// ═══════════════════════════════════════════════════════════════
//  LATENCY (detection lag per source, pipeline time)
// ═══════════════════════════════════════════════════════════════

function fmtMs(ms) {
    if (ms === null || ms === undefined) return '-';
    if (ms < 1000) return `${Math.round(ms)}ms`;
    if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`;
    return `${(ms / 60000).toFixed(1)}m`;
}

async function fetchLatency() {
    try {
        const resp = await fetch('/api/latency');
        if (!resp.ok) return;
        renderLatency(await resp.json());
    } catch (e) {
        console.warn('Fetch latency failed:', e);
    }
}

function renderLatency(data) {
    if (!dom.latencyBtn) return;
    const pipe = data.overall.pipeline.median_ms;
    const lag = data.overall.detect_lag.median_ms;
    dom.latencyText.textContent = `LAT ${fmtMs(lag)} detect | ${fmtMs(pipe)} pipe`;
    dom.latencyBtn.className = 'src-health-btn ' + (pipe === null ? '' : (pipe > 1000 ? 'bad' : (pipe > 250 ? 'warn' : 'good')));

    const head = `<div class="src-row lat-row lat-head"><span class="src-name">Source</span>` +
        `<span>median</span><span>p90</span><span>1st rate</span><span>n</span></div>`;
    const rows = data.sources.map(s => {
        const rate = s.first_to_report_rate === null ? '-' : `${Math.round(s.first_to_report_rate * 100)}%`;
        const flag = s.low_sample ? ' title="Fewer than 10 samples: treat as indicative only"' : '';
        return `<div class="src-row lat-row${s.low_sample ? ' lat-low' : ''}"${flag}>` +
               `<span class="src-name">${escapeHtml(s.source_id)}</span>` +
               `<span>${fmtMs(s.median_detect_lag_ms)}</span><span>${fmtMs(s.p90_detect_lag_ms)}</span>` +
               `<span>${rate}</span><span>${s.detect_lag.n}</span></div>`;
    }).join('');
    const note = `<div class="src-row lat-note">Detect lag = first seen minus the source's published time (includes the source's own delay and our poll interval). ` +
                 `Pipeline = our time from first seen to broadcast, LLM excluded. ${data.overall.headlines} headlines in window.</div>`;
    dom.latencyPanel.innerHTML = head + (rows || '<div class="src-row">No data yet</div>') + note;
}

if (dom.latencyBtn) {
    dom.latencyBtn.addEventListener('click', () => dom.latencyPanel.classList.toggle('hidden'));
}


// ═══════════════════════════════════════════════════════════════
//  ECONOMIC CALENDAR (upcoming high-impact releases, burst polling state)
// ═══════════════════════════════════════════════════════════════

function fmtCountdown(sec) {
    const a = Math.abs(sec);
    const text = a >= 3600 ? `${Math.floor(a / 3600)}h ${Math.floor((a % 3600) / 60)}m`
               : a >= 60 ? `${Math.floor(a / 60)}m ${a % 60}s` : `${a}s`;
    return sec < 0 ? `${text} ago` : `in ${text}`;
}

async function fetchCalendar() {
    try {
        const resp = await fetch('/api/calendar?hours=48');
        if (!resp.ok) return;
        renderCalendar(await resp.json());
    } catch (e) {
        console.warn('Fetch calendar failed:', e);
    }
}

function renderCalendar(data) {
    if (!dom.calendarBtn) return;
    const activeBurst = (data.burst.windows || []).find(w => w.state === 'active');
    const next = data.events.find(e => e.seconds_until >= -60);
    if (activeBurst) {
        dom.calendarText.textContent = `BURST ${activeBurst.label}`;
        dom.calendarBtn.className = 'src-health-btn bad';
    } else if (next) {
        dom.calendarText.textContent = `${next.country} ${next.title} ${fmtCountdown(next.seconds_until)}`;
        dom.calendarBtn.className = 'src-health-btn ' + (next.seconds_until < 900 ? 'warn' : 'good');
    } else {
        dom.calendarText.textContent = data.status.stale ? 'CALENDAR stale' : 'CALENDAR none';
        dom.calendarBtn.className = 'src-health-btn' + (data.status.stale ? ' warn' : '');
    }

    const rows = data.events.map(e => {
        const live = (data.burst.windows || []).find(w => w.event_id === e.id);
        const state = live ? ` <span class="cal-state cal-${live.state}">${live.state.replace('_', ' ')}</span>` : '';
        const when = new Date(e.time_utc).toLocaleString('en-US', { weekday: 'short', hour: '2-digit', minute: '2-digit', hour12: false });
        return `<div class="src-row cal-row"><span class="cal-ccy">${escapeHtml(e.country)}</span>` +
               `<span class="src-name" title="${escapeHtml((e.burst_sources || []).join(', '))}">${escapeHtml(e.title)}${state}</span>` +
               `<span class="cal-when">${escapeHtml(when)} (${fmtCountdown(e.seconds_until)})</span>` +
               `<span class="cal-nums">f ${escapeHtml(e.forecast || '-')} / p ${escapeHtml(e.previous || '-')}</span></div>`;
    }).join('');
    const st = data.status;
    const note = `<div class="src-row lat-note">${data.min_impact}-impact, ${data.currencies.join('/')}. Forecast and previous only: ` +
                 `the free calendar does not publish actuals. Burst polling starts ${data.burst.lead_sec}s before a release and ends when it is seen ` +
                 `or ${data.burst.timeout_sec}s after. Calendar ${st.last_status === null ? 'not fetched yet' : 'fetched ' + (st.last_fetch_age_sec ?? '?') + 's ago'}` +
                 `${st.last_error ? ' (' + escapeHtml(st.last_error) + ')' : ''}.</div>`;
    dom.calendarPanel.innerHTML = (rows || '<div class="src-row">No upcoming events</div>') + note;
}

if (dom.calendarBtn) {
    dom.calendarBtn.addEventListener('click', () => dom.calendarPanel.classList.toggle('hidden'));
}


// ═══════════════════════════════════════════════════════════════
//  CLOCK
// ═══════════════════════════════════════════════════════════════

function startClock() {
    function tick() {
        const now = new Date();
        dom.clock.textContent = now.toLocaleTimeString('en-US', { hour12: false });
    }
    tick();
    setInterval(tick, 1000);
}


// ═══════════════════════════════════════════════════════════════
//  CHARTING & PERFORMANCE
// ═══════════════════════════════════════════════════════════════

let equityChartInstance = null;
let sentimentChartInstance = null;

async function fetchPerformanceData() {
    try {
        const resp = await fetch('/api/trading/performance');
        const data = await resp.json();
        
        if (data.equity_history && data.equity_history.length > 0) {
            updateEquityChart(data.equity_history);
        }
        if (data.sentiment_distribution) {
            updateSentimentChart(data.sentiment_distribution);
        }
    } catch (e) {
        console.error('Failed to fetch performance data:', e);
    }
}

function updateEquityChart(historyData) {
    const ctx = document.getElementById('equityChart');
    if (!ctx) return;

    // Sort ascending by time
    const sorted = [...historyData].sort((a, b) => new Date(a.timestamp) - new Date(b.timestamp));
    
    const labels = sorted.map(row => {
        const d = new Date(row.timestamp + 'Z');
        return `${d.getHours().toString().padStart(2, '0')}:${d.getMinutes().toString().padStart(2, '0')}`;
    });
    const dataPoints = sorted.map(row => row.equity);

    const isProfitable = dataPoints[dataPoints.length - 1] >= dataPoints[0];
    const lineColor = isProfitable ? '#10b981' : '#ef4444'; 
    const bgColor = isProfitable ? 'rgba(16, 185, 129, 0.1)' : 'rgba(239, 68, 68, 0.1)';

    if (equityChartInstance) {
        equityChartInstance.data.labels = labels;
        equityChartInstance.data.datasets[0].data = dataPoints;
        equityChartInstance.data.datasets[0].borderColor = lineColor;
        equityChartInstance.data.datasets[0].backgroundColor = bgColor;
        equityChartInstance.update('none'); // Update without animation for smooth streaming
    } else {
        equityChartInstance = new Chart(ctx, {
            type: 'line',
            data: {
                labels: labels,
                datasets: [{
                    label: 'Equity ($)',
                    data: dataPoints,
                    borderColor: lineColor,
                    backgroundColor: bgColor,
                    borderWidth: 2,
                    fill: true,
                    tension: 0.2,
                    pointRadius: 0,
                    pointHoverRadius: 4
                }]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                animation: false,
                interaction: {
                    intersect: false,
                    mode: 'index',
                },
                scales: {
                    x: {
                        grid: { display: false, drawBorder: false },
                        ticks: { color: '#888', maxTicksLimit: 6 }
                    },
                    y: {
                        grid: { color: '#2a2a2a' },
                        ticks: {
                            color: '#888',
                            callback: function(value) {
                                return '$' + value.toLocaleString();
                            }
                        }
                    }
                },
                plugins: {
                    legend: { display: false },
                    tooltip: {
                        theme: 'dark',
                        backgroundColor: 'rgba(0,0,0,0.8)',
                        callbacks: {
                            label: function(context) {
                                return '$' + context.parsed.y.toLocaleString(undefined, {minimumFractionDigits: 2});
                            }
                        }
                    }
                }
            }
        });
    }
}

function updateSentimentChart(dist) {
    const ctx = document.getElementById('sentimentChart');
    if (!ctx) return;

    const dataPoints = [dist.BULLISH || 0, dist.NEUTRAL || 0, dist.BEARISH || 0];

    if (sentimentChartInstance) {
        sentimentChartInstance.data.datasets[0].data = dataPoints;
        sentimentChartInstance.update('none');
    } else {
        sentimentChartInstance = new Chart(ctx, {
            type: 'doughnut',
            data: {
                labels: ['Bullish', 'Neutral', 'Bearish'],
                datasets: [{
                    data: dataPoints,
                    backgroundColor: [
                        'rgba(16, 185, 129, 0.8)',
                        'rgba(156, 163, 175, 0.8)',
                        'rgba(239, 68, 68, 0.8)'
                    ],
                    borderWidth: 0,
                    hoverOffset: 4
                }]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                cutout: '70%',
                plugins: {
                    legend: {
                        position: 'bottom',
                        labels: { color: '#888', usePointStyle: true, boxWidth: 6 }
                    }
                }
            }
        });
    }
}


// ═══════════════════════════════════════════════════════════════
//  UTILITIES
// ═══════════════════════════════════════════════════════════════

function escapeHtml(str) {
    if (!str) return '';
    const div = document.createElement('div');
    div.textContent = str;
    return div.innerHTML;
}
