// Service-worker registration for the installed web app. The worker (public/sw.js) only caches the static shell.
// Skipped in Electron / file:// (no worker support, nothing to install) and on insecure origins: iOS and Chrome both
// require HTTPS or localhost, so over plain http://<tailscale-ip> this quietly does nothing (see docs/runbooks/ios-install.md).
export function shouldRegister({ hasSW, secure, electron, protocol }) {
  return Boolean(hasSW && secure && !electron && protocol !== 'file:')
}

export function registerShell() {
  if (typeof window === 'undefined' || typeof navigator === 'undefined') return
  const ok = shouldRegister({
    hasSW: 'serviceWorker' in navigator,
    secure: window.isSecureContext,
    electron: Boolean(window.irisWindow || window.irisConfig),
    protocol: location.protocol,
  })
  if (!ok) return
  const go = () =>
    navigator.serviceWorker.register(new URL('sw.js', document.baseURI)).catch((e) => {
      console.warn('[iris] service worker not registered:', e?.message || e)
    })
  if (document.readyState === 'complete') go()
  else window.addEventListener('load', go, { once: true })
}
