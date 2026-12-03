/* Standalone sensitive pages: no analytics, CDN, storage or URL query secrets. */
(() => {
    'use strict';
    const exchange = document.querySelector('#bis_exchange');
    if (exchange && location.hash.length > 1) {
        const invitation = location.hash.slice(1);
        history.replaceState(null, '', location.pathname);
        if (invitation.length <= 180 && /^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(invitation)) {
            exchange.elements.invitation.value = invitation;
            exchange.requestSubmit();
        }
    }
    document.querySelectorAll('form').forEach(form => form.addEventListener('submit', () => {
        form.querySelectorAll('button[type="submit"]').forEach(button => { button.disabled = true; });
        form.setAttribute('aria-busy', 'true');
    }));
    document.querySelectorAll('time[datetime]').forEach(time => {
        const value = new Date(time.dateTime);
        if (!Number.isNaN(value.getTime())) {
            time.textContent = value.toLocaleString(undefined, { timeZoneName: 'short' });
        }
    });
    document.querySelectorAll('[data-expires]').forEach(timer => {
        const expires = Date.parse(timer.dataset.expires);
        const server = Date.parse(timer.dataset.serverNow);
        const started = performance.now();
        const update = () => {
            const seconds = Math.max(0, Math.ceil((expires - server - (performance.now() - started)) / 1000));
            const days = Math.floor(seconds / 86400);
            const hours = Math.floor(seconds % 86400 / 3600);
            const minutes = Math.floor(seconds % 3600 / 60);
            const rest = seconds % 60;
            timer.textContent = seconds ? `${days ? days + 'd ' : ''}${hours}h ${minutes}m ${rest}s` : timer.dataset.expiredLabel;
            if (!seconds) {
                timer.closest('main').querySelectorAll('form button').forEach(b => { b.disabled = true; });
            }
        };
        update();
        const interval = setInterval(update, 1000);
        addEventListener('pagehide', () => clearInterval(interval), { once: true });
        document.addEventListener('visibilitychange', update);
    });
})();
