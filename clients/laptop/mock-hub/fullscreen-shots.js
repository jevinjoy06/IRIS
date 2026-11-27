#!/usr/bin/env node
// Screenshots for docs/ui/fullscreen-fix.md. Usage: node mock-hub/fullscreen-shots.js before|after
// Needs `npm run build`; starts its own mock hub (:7951) and `vite preview` (:5951). Never touches the live hubs.
const { spawn } = require('child_process')
const fs = require('fs')
const path = require('path')
const { chromium } = require('playwright')
const LAPTOP = path.resolve(__dirname, '..')
const OUT = path.resolve(LAPTOP, '..', '..', 'docs', 'ui', 'fullscreen-fix')
const HUB = 7951, APP = 5951
const tag = process.argv[2] || 'after'
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
async function up(url) { for (let i = 0; i < 75; i++) { try { if ((await fetch(url)).status < 500) return } catch { /* wait */ } await sleep(200) } throw new Error('timeout ' + url) }

async function open(browser, { w, h, mode }) {
  const ctx = await browser.newContext({ viewport: { width: w, height: h }, colorScheme: 'dark' })
  const page = await ctx.newPage()
  await page.addInitScript(() => { window.irisWindow = { getMode: async () => null, setMode() {}, togglePin: async () => false, minimize() {}, close() {}, onToggleMode: () => () => {} } })
  await page.addInitScript((m) => { try { localStorage.setItem('iris.mode', m); localStorage.setItem('iris.onboarding.hidden', '1') } catch { /* ignore */ } }, mode)
  await page.goto(`http://localhost:${APP}/?hub=${encodeURIComponent(`ws://localhost:${HUB}/ws`)}`)
  await page.waitForTimeout(1500)
  return page
}
async function ask(page, text) {
  await page.keyboard.press('/')
  await page.waitForTimeout(200)
  await page.keyboard.type(text)
  await page.keyboard.press('Enter')
}
const shot = (page, name) => page.screenshot({ path: path.join(OUT, `${tag}-${name}.png`) })

;(async () => {
  fs.mkdirSync(OUT, { recursive: true })
  const kids = [
    spawn(process.execPath, [path.join(LAPTOP, 'mock-hub', 'server.js')], { env: { ...process.env, PORT: String(HUB), MOCK_SPEED: '2' }, stdio: 'ignore' }),
    spawn(process.execPath, [path.join(LAPTOP, 'node_modules', 'vite', 'bin', 'vite.js'), 'preview', '--port', String(APP), '--strictPort'], { cwd: LAPTOP, stdio: 'ignore' }),
  ]
  try {
    await up(`http://localhost:${HUB}/status`); await up(`http://localhost:${APP}/`)
    await fetch(`http://localhost:${HUB}/__mock/refresh?empty=1`, { method: 'POST' })
    const chrome = ['C:/Program Files/Google/Chrome/Application/chrome.exe', 'C:/Program Files (x86)/Google/Chrome/Application/chrome.exe'].find((p) => fs.existsSync(p))
    const browser = await chromium.launch({ executablePath: chrome })
    const sizes = [['1180x760', 1180, 760], ['1920x1080', 1920, 1080], ['900x600', 900, 600]]
    // Fullscreen: idle composer, then a streamed long reply, on Today and Ask.
    for (const [label, w, h] of sizes) {
      const page = await open(browser, { w, h, mode: 'command' })
      await shot(page, `full-${label}-idle`)
      await page.keyboard.press('/'); await page.keyboard.type('Summarise the budget review for me please'); await shot(page, `full-${label}-typing`)
      await page.keyboard.press('Enter'); await page.waitForTimeout(1300); await shot(page, `full-${label}-thinking`)
      await page.waitForTimeout(3500); await shot(page, `full-${label}-reply-long-today`)
      await page.close()
    }
    for (const kind of ['long', 'code', 'url', 'table', 'error']) {
      const page = await open(browser, { w: 1180, h: 760, mode: 'command' })
      await ask(page, `fixture:${kind}`)
      await page.waitForTimeout(kind === 'error' ? 2500 : 7000)
      await shot(page, `full-1180x760-${kind}`)
      await page.close()
    }
    // Multi-line composer
    { const page = await open(browser, { w: 1180, h: 760, mode: 'command' })
      await page.keyboard.press('/'); await page.keyboard.type('line one'); for (let i = 2; i < 9; i++) { await page.keyboard.press('Shift+Enter'); await page.keyboard.type(`line ${i} of a longer message`) }
      await shot(page, 'full-1180x760-multiline'); await page.close() }
    // Ambient
    for (const [label, w, h] of [['420x720', 420, 720], ['360x540', 360, 540]]) {
      let page = await open(browser, { w, h, mode: 'ambient' })
      await shot(page, `amb-${label}-idle`)
      await page.close()
      for (const kind of ['long', 'code', 'url', 'table', 'error']) {
        page = await open(browser, { w, h, mode: 'ambient' })
        await ask(page, `fixture:${kind}`)
        await page.waitForTimeout(kind === 'error' ? 2500 : 7500)
        await shot(page, `amb-${label}-${kind}`)
        await page.close()
      }
    }
    await browser.close()
  } finally { kids.forEach((k) => k.kill()) }
})().catch((e) => { console.error(e); process.exit(1) })
