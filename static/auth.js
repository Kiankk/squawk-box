/**
 * Read-route auth for the dashboard. When the server sets SQUAWK_API_KEY (or SQUAWK_REQUIRE_AUTH_READS) every GET /api/*
 * and the /ws feed need the key. The key lives in localStorage ('squawk_api_key'); on a 401 we ask once and store it.
 */
(function () {
    function storedKey() {
        try { return localStorage.getItem('squawk_api_key') || ''; } catch (e) { return ''; }
    }
    window.squawkStoredKey = storedKey;

    const nativeFetch = window.fetch.bind(window);
    window.fetch = async function (input, init) {
        const url = typeof input === 'string' ? input : (input && input.url) || '';
        const sameOriginApi = url.startsWith('/api/') || url.startsWith(window.location.origin + '/api/');
        if (!sameOriginApi) return nativeFetch(input, init);
        const withKey = (key) => {
            const next = Object.assign({}, init || {});
            const headers = new Headers(next.headers || {});
            if (key && !headers.has('X-API-Key')) headers.set('X-API-Key', key);
            next.headers = headers;
            return next;
        };
        let resp = await nativeFetch(input, withKey(storedKey()));
        if (resp.status === 401) {
            if (!window.__squawkPrompted) {
                window.__squawkPrompted = true;
                const entered = window.prompt('This server requires an API key (X-API-Key):');
                if (entered) {
                    try { localStorage.setItem('squawk_api_key', entered.trim()); } catch (e) { /* ignore */ }
                    resp = await nativeFetch(input, withKey(entered.trim()));
                }
                window.__squawkPrompted = false;
            }
        }
        return resp;
    };
})();
