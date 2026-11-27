// hls.js loader that fetches through the Electron main process (window.irisLive.fetch) for streams whose CDN blocks
// cross-origin reads. The main process only fetches https URLs on an allow-listed catalog origin, streams the bytes
// back to this loader and keeps nothing: no disk, no hub, no other code. Used only for catalog entries flagged `proxy`.
export function makeProxyLoader(fetchViaMain) {
  return class ProxyLoader {
    constructor() {
      this.stats = { aborted: false, loaded: 0, total: 0, retry: 0, chunkCount: 0, bwEstimate: 0, loading: { start: 0, first: 0, end: 0 }, parsing: { start: 0, end: 0 }, buffering: { start: 0, first: 0, end: 0 } }
      this.context = null
      this._dead = false
    }

    destroy() { this._dead = true }
    abort() { this._dead = true; this.stats.aborted = true }

    load(context, _config, callbacks) {
      this.context = context
      this.stats.loading.start = performance.now()
      fetchViaMain(context.url)
        .then((res) => {
          if (this._dead) return
          if (!res || !res.ok) throw new Error(res?.error || `status ${res?.status || 0}`)
          const now = performance.now()
          this.stats.loading.first = this.stats.loading.end = now
          const bytes = res.body
          this.stats.loaded = this.stats.total = bytes.byteLength
          const data = context.responseType === 'arraybuffer' ? bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) : new TextDecoder().decode(bytes)
          callbacks.onSuccess({ url: context.url, data }, this.stats, context, res)
        })
        .catch((e) => {
          if (!this._dead) callbacks.onError({ code: 0, text: String(e?.message || e) }, context, null, this.stats)
        })
    }
  }
}
