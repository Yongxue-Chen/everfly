(() => {
    if (!window.isSecureContext || !('serviceWorker' in navigator)) return;
    navigator.serviceWorker.register('/service-worker.js', {updateViaCache:'none'})
        .catch(error => console.warn('Offline page unavailable', error));

    const standalone = matchMedia('(display-mode: standalone)');
    let promptEvent;
    window.addEventListener('beforeinstallprompt', event => {
        event.preventDefault();
        promptEvent = event;
    });
    document.addEventListener('DOMContentLoaded', () => {
        const button = document.getElementById('install-app');
        if (!button) return;
        const sync = () => { button.hidden = standalone.matches || Boolean(navigator.standalone); };
        sync();
        standalone.addEventListener('change', sync);
        window.addEventListener('appinstalled', () => {
            promptEvent = null;
            button.hidden = true;
        });
        button.onclick = async () => {
            setSettingsDropdown(false, {restoreFocus:true});
            if (promptEvent) {
                const event = promptEvent;
                promptEvent = null;
                try {
                    await event.prompt();
                    return;
                } catch (_) { /* Offer browser instructions if the prompt expired. */ }
            }
            openModal('Install everfly', () => {
                const info = document.createElement('div');
                info.className = 'install-guide';
                info.innerHTML = `
                    <img src="/static/images/app-180.png" width="76" height="76" alt="">
                    <h4>iPhone or iPad</h4>
                    <p>Open this page in Safari. Tap Share, then Add to Home Screen. Turn on Open as Web App if shown, then tap Add.</p>
                    <h4>Android or desktop</h4>
                    <p>Open your browser menu and look for Install or Add to Home screen. If unavailable, try opening this page in Chrome.</p>
                    <p>Flight records need an internet connection.</p>`;
                return info;
            });
        };
    });
})();
