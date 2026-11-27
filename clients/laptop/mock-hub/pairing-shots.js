// Screenshots of the pairing screens (first-run wizard) with a stubbed window.onboard bridge. No hub, no Electron.
//   node mock-hub/pairing-shots.js <outdir> [--html <path to onboarding.html>] [--prefix after]
// Use --html with an older copy of onboarding.html (plus its scripts) to take the "before" shots.
const { chromium } = require('playwright')
const path = require('path')
const { pathToFileURL } = require('url')

const args = process.argv.slice(2)
const opt = (n, d) => (args.includes(n) ? args[args.indexOf(n) + 1] : d)
const OUT = path.resolve(args[0] && !args[0].startsWith('--') ? args[0] : path.join(__dirname, '..', '..', '..', 'docs', 'ui', 'pairing'))
const HTML = path.resolve(opt('--html', path.join(__dirname, '..', 'electron', 'onboarding.html')))
const PREFIX = opt('--prefix', 'after')

const HUBS = [
  { name: 'IRIS on DESKTOP-OWNER', url: 'ws://100.64.0.5:7865/ws', address: '100.64.0.5:7865', env: 'production', fingerprint: 'A1B2-C3D4-E5F6', pubkey: 'k1', words: ['amber', 'falcon'] },
  { name: 'IRIS on DESKTOP-OWNER', url: 'ws://100.64.0.5:7866/ws', address: '100.64.0.5:7866', env: 'staging', fingerprint: '9F8E-7D6C-5B4A', pubkey: 'k2', words: ['cedar', 'lotus'] },
]

const stub = (hubs) => `
  window.__hubs = ${JSON.stringify(hubs)}
  const noop = () => {}
  window.onboard = new Proxy({}, { get: (_t, k) => {
    if (k === 'state') return async () => ({ version: '1.0.0' })
    if (k === 'discover') return async () => ({ ok: true, tailscale: 'connected', hubs: window.__hubs })
    if (k === 'sasWords') return async () => ({ ok: true, words: ['amber', 'falcon', 'cedar', 'lotus', 'river', 'maple'] })
    if (k === 'onOAuthPrompt' || k === 'onProgress') return () => noop
    return async () => ({ ok: true })
  } })
  localStorage.setItem('iris.onboard.v2', JSON.stringify({ v: 2, role: 'remote', step: window.__step || 'role', done: [] }))
`

async function shot(browser, name, step, drive, hubs = HUBS) {
  const ctx = await browser.newContext({ viewport: { width: 640, height: 720 }, deviceScaleFactor: 1.5, colorScheme: process.env.SCHEME || 'dark' })
  const page = await ctx.newPage()
  const errs = []
  page.on('pageerror', (e) => errs.push(e.message))
  await page.addInitScript(`window.__step = ${JSON.stringify(step)};` + stub(hubs))
  await page.goto(pathToFileURL(HTML).href)
  await page.waitForTimeout(250)
  if (drive) await drive(page)
  await page.waitForTimeout(150)
  await page.screenshot({ path: path.join(OUT, `${PREFIX}-${name}.png`) })
  if (errs.length) console.log(`  page errors in ${name}: ${errs.join('; ')}`)
  await ctx.close()
}

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || undefined, channel: process.env.CHROME_PATH ? undefined : 'chrome' })
  await shot(browser, '1-welcome', 'role')
  await shot(browser, '2-find-hub', 'findhub')
  await shot(browser, '3-code', 'findhub', async (p) => {
    await p.locator('#f-list button').first().click().catch(() => {})
    await p.fill('#f-code-in', 'bcdfghjk').catch(() => {})
  })
  await shot(browser, '4-six-words', 'findhub', async (p) => {
    await p.locator('#f-list button').first().click().catch(() => {})
    await p.fill('#f-code-in', 'bcdfghjk').catch(() => {})
    await p.click('#f-check').catch(() => {})
  })
  await shot(browser, '5-address', 'pairing', async (p) => {
    await p.fill('#url', '100.64.0.5').catch(() => {})
    await p.fill('#code', 'BCDF-GHJK').catch(() => {})
  })
  await browser.close()
}
main().catch((e) => {
  console.error(e)
  process.exit(1)
})
