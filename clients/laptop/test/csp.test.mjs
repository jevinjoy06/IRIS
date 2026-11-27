// SE-04: the renderer CSP has no 'unsafe-inline' / eval in production, dev alone is relaxed, the runtime header
// pins connect-src, and nothing in the renderer relies on inline script or markup style.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { createRequire } from 'node:module'
import { fileURLToPath, pathToFileURL } from 'node:url'

const require = createRequire(import.meta.url)
const ROOT = path.join(path.dirname(fileURLToPath(import.meta.url)), '..')
const { buildPageCsp, buildHubCsp, applyHubCsp } = require('../electron/lib/csp.js')
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8')

// "a b; c d" -> Map(a -> ['b'], c -> ['d'])
function parseCsp(csp) {
  const out = new Map()
  for (const part of csp.split(';').map((s) => s.trim()).filter(Boolean)) {
    const [name, ...vals] = part.split(/\s+/)
    assert.ok(!out.has(name), `duplicate directive ${name}`)
    out.set(name, vals)
  }
  return out
}
const metaOf = (html) => /Content-Security-Policy"\s+content="([^"]*)"/.exec(html)[1]

function assertStrict(csp, label) {
  const d = parseCsp(csp)
  assert.deepEqual(d.get('script-src'), ["'self'"], `${label}: script-src`)
  assert.deepEqual(d.get('style-src'), ["'self'"], `${label}: style-src`)
  assert.ok(!d.has('style-src-attr'), `${label}: no style-src-attr (React styles go through the CSSOM)`)
  assert.deepEqual(d.get('img-src'), ["'self'", 'data:'], `${label}: no remote images`)
  assert.deepEqual(d.get('object-src'), ["'none'"])
  assert.deepEqual(d.get('base-uri'), ["'none'"])
  assert.deepEqual(d.get('form-action'), ["'none'"])
  assert.deepEqual(d.get('default-src'), ["'self'"])
  assert.deepEqual(d.get('worker-src'), ["'self'"])
  assert.doesNotMatch(csp, /unsafe-inline|unsafe-eval|wasm-unsafe-eval|\*/, `${label}: no inline, eval or wildcard`)
}

test('production page CSP is strict', () => {
  assertStrict(buildPageCsp(), 'prod')
  assertStrict(buildPageCsp({ dev: false }), 'prod explicit')
})

test('only the dev server relaxes script-src and style-src, and nothing else changes', () => {
  const prod = parseCsp(buildPageCsp())
  const dev = parseCsp(buildPageCsp({ dev: true }))
  assert.deepEqual(dev.get('script-src'), ["'self'", "'unsafe-inline'"])
  assert.deepEqual(dev.get('style-src'), ["'self'", "'unsafe-inline'"])
  assert.doesNotMatch(buildPageCsp({ dev: true }), /unsafe-eval/)
  for (const [k, v] of prod) if (k !== 'script-src' && k !== 'style-src') assert.deepEqual(dev.get(k), v, k)
  assert.deepEqual([...dev.keys()], [...prod.keys()])
})

test('index.html ships the strict policy as its default', () => {
  assert.equal(metaOf(read('index.html')), buildPageCsp())
  assertStrict(metaOf(read('index.html')), 'index.html')
})

test('both Vite builders: dev relaxed, build strict, live-view origins added in both', async () => {
  const { pageCsp } = await import(pathToFileURL(path.join(ROOT, 'vite-csp-plugin.js')).href)
  const plugin = pageCsp(ROOT)
  assert.match(read('vite.config.js'), /plugins: \[[^\]]*pageCsp\(__dirname\)/, 'vite.config.js registers the plugin')
  const html = read('index.html')
  const built = metaOf(plugin.transformIndexHtml(html, {}))
  assertStrict(built, 'vite build')
  const dev = parseCsp(metaOf(plugin.transformIndexHtml(html, { server: {} })))
  assert.deepEqual(dev.get('script-src'), ["'self'", "'unsafe-inline'"])
  assert.deepEqual(dev.get('style-src'), ["'self'", "'unsafe-inline'"])
  const b = parseCsp(built)
  assert.ok(b.get('media-src').includes('blob:'))
  assert.ok(b.get('frame-src').length >= 1)
  assert.ok(!/(^|;)\s*frame-src[^;]*frame-src/.test(built), 'frame-src once')
})

test('runtime header pins connect-src to the hub and forbids framing only on top-level documents', () => {
  const hub = parseCsp(buildHubCsp('wss://hub.example.ts.net:7865/ws'))
  assert.deepEqual(hub.get('connect-src'), ["'self'", 'wss://hub.example.ts.net:7865', 'https://hub.example.ts.net:7865'])
  assert.ok(!hub.has('frame-ancestors'))
  assert.deepEqual(parseCsp(buildHubCsp('ws://localhost:7865/ws', { frameAncestors: true })).get('frame-ancestors'), ["'none'"])
  let handler
  applyHubCsp({ webRequest: { onHeadersReceived: (fn) => { handler = fn } } }, 'ws://localhost:7865/ws')
  const run = (resourceType) => { let out; handler({ resourceType, responseHeaders: {} }, (r) => { out = r }); return out.responseHeaders['Content-Security-Policy'][0] }
  assert.match(run('mainFrame'), /frame-ancestors 'none'/)
  assert.doesNotMatch(run('subFrame'), /frame-ancestors/)
})

// The CSP is only safe to ship if the renderer really has no inline script or markup style.
const walk = (dir) => fs.readdirSync(dir, { withFileTypes: true }).flatMap((e) => (e.isDirectory() ? walk(path.join(dir, e.name)) : [path.join(dir, e.name)]))

test('renderer source has no style attributes in markup, <style> elements or eval', () => {
  const files = walk(path.join(ROOT, 'src')).filter((f) => /\.(jsx?|tsx?)$/.test(f) && !/\.test\./.test(f))
  for (const f of files) {
    const src = fs.readFileSync(f, 'utf8')
    const rel = path.relative(ROOT, f)
    assert.doesNotMatch(src, /<style[\s>]/, `${rel}: <style> element`)
    assert.doesNotMatch(src, /dangerouslySetInnerHTML|\.innerHTML\s*=|insertAdjacentHTML|\.outerHTML\s*=/, `${rel}: HTML injection`)
    assert.doesNotMatch(src, /setAttribute\(\s*['"]style['"]|\.cssText|\beval\(|new Function\(/, `${rel}: attribute style or eval`)
    assert.doesNotMatch(src, /['"`]<[a-z][^>]*\sstyle=/i, `${rel}: style attribute in an HTML string`)
  }
})

test('index.html and the Electron windows have no inline script, <style> or style attribute', () => {
  for (const rel of ['index.html', 'electron/capture.html', 'electron/onboarding.html']) {
    const html = read(rel)
    assert.doesNotMatch(html, /<style[\s>]/, `${rel}: <style>`)
    assert.doesNotMatch(html, /\sstyle\s*=/i, `${rel}: style attribute`)
    for (const m of html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)) {
      assert.match(m[1], /\ssrc=/, `${rel}: inline <script>`)
      assert.equal(m[2].trim(), '', `${rel}: script has a src and a body`)
    }
    assert.doesNotMatch(metaOf(html), /unsafe-inline|unsafe-eval/, `${rel}: CSP`)
  }
  assert.match(read('electron/capture.html'), /capture\.js/)
  assert.match(read('electron/onboarding.html'), /onboarding\.css/)
})

test('built dist/index.html (when a build exists) has no inline script and the strict CSP', { skip: !fs.existsSync(path.join(ROOT, 'dist', 'index.html')) }, () => {
  const html = fs.readFileSync(path.join(ROOT, 'dist', 'index.html'), 'utf8')
  for (const m of html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)) {
    assert.match(m[1], /\ssrc=/, 'inline script in dist')
    assert.equal(m[2].trim(), '')
  }
  assert.doesNotMatch(html, /<style[\s>]|\sstyle\s*=|\son[a-z]+\s*=/i)
  assertStrict(metaOf(html), 'dist/index.html')
})

test('first run: the hub CSP is re-applied after onboarding saves the paired hub_url (else the renderer is blocked until a restart)', () => {
  const src = fs.readFileSync(path.join(ROOT, 'electron', 'main.js'), 'utf8')
  const onboarded = src.indexOf('await shell.ensureOnboarded(')
  assert.ok(onboarded > 0, 'ensureOnboarded call not found')
  assert.match(src.slice(onboarded), /applyHubCsp\(session\.defaultSession/,
    'applyHubCsp must run again after ensureOnboarded so connect-src matches the hub the user just paired with')
})

test('a later applyHubCsp call replaces the earlier hub origin (latest handler wins)', () => {
  let handler = null
  const session = { webRequest: { onHeadersReceived: (h) => (handler = h) } }
  applyHubCsp(session, 'ws://localhost:7865/ws')
  applyHubCsp(session, 'ws://100.64.0.5:7865/ws')
  let out
  handler({ responseHeaders: {} }, (r) => (out = r))
  const csp = out.responseHeaders['Content-Security-Policy'].join(';')
  assert.match(csp, /100\.64\.0\.5:7865/)
  assert.doesNotMatch(csp, /localhost/)
})
