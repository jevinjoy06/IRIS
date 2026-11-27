// Where the dashboard's hub credential comes from. cfg = window.irisConfig, auth = window.irisAuth (Electron main).
// Returns async get() -> { token, error }: error is informational (a dev-mode hub accepts token '' anyway).
export function makeTokenProvider(cfg = {}, auth = null) {
  if (cfg.hubToken) return { get: async () => ({ token: cfg.hubToken, error: null }), invalidate: async () => {} }
  if (auth && typeof auth.getToken === 'function') {
    return {
      get: async () => {
        try {
          const r = await auth.getToken()
          return { token: (r && r.token) || '', error: (r && r.error) || null }
        } catch (err) {
          return { token: '', error: String((err && err.message) || err) }
        }
      },
      invalidate: async () => { try { await auth.invalidate?.() } catch { /* nothing cached */ } },
    }
  }
  return { get: async () => ({ token: '', error: null }), invalidate: async () => {} }
}
