// Vite plugin: writes the page CSP into index.html's <meta>. Separate from vite.config.js so tests can import it.
// The policy comes from electron/lib/csp.js (production is strict: no 'unsafe-inline', no eval; the dev server alone
// relaxes script-src/style-src for the React refresh preamble and HMR style tags: `ctx.server` is set only by `vite`).
// Live view: frame-src / media-src for the player are generated from the catalog (electron/lib/live_catalog.json, a
// synced copy of hub/livecams/catalog.json). Only the catalog's https origins; no wildcard.
import { createRequire } from 'node:module'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { buildCsp, originsFromCatalog } from './src/lib/live.js'

const { buildPageCsp } = createRequire(import.meta.url)('./electron/lib/csp.js')

export const pageCsp = (root) => ({
  name: 'iris-page-csp',
  transformIndexHtml(html, ctx) {
    const cat = JSON.parse(readFileSync(resolve(root, 'electron/lib/live_catalog.json'), 'utf8'))
    const csp = buildCsp(buildPageCsp({ dev: Boolean(ctx && ctx.server) }), originsFromCatalog(cat.entries))
    return html.replace(/(Content-Security-Policy"\s+content=")([^"]*)(")/, (_m, a, _old, c) => `${a}${csp}${c}`)
  },
})
