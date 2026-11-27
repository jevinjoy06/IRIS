#!/usr/bin/env node
// Screenshots + layout checks for docs/ui/polish2.md. Usage: node mock-hub/polish2-shots.js
// Needs `npm run build`; own mock hub (:7951) and `vite preview` (:5951). Never touches the live hubs.
const { spawn } = require('child_process')
const fs = require('fs')
const path = require('path')
const { chromium } = require('playwright')
const LAPTOP = path.resolve(__dirname, '..')
const OUT = path.resolve(LAPTOP, '..', '..', 'docs', 'ui', 'polish2')
const HUB = 7951, APP = 5951
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const post = (p) => fetch(`http://localhost:${HUB}${p}`, { method: 'POST' }).then((r) => r.json())
async function up(url) { for (let i = 0; i < 75; i++) { try { if ((await fetch(url)).status < 500) return } catch { /* wait */ } await sleep(200) } throw new Error('timeout ' + url) }
let failed = 0
const check = (name, ok, d = '') => { console.log(`  [${ok ? 'PASS' : 'FAIL'}] ${name}${d ? ' - ' + d : ''}`); if (!ok) failed++ }

async function open(browser, { w, h, mode, scenario = 'google_off' }) {
  await post(`/__mock/scenario?name=${scenario}`)
  const ctx = await browser.newContext({ viewport: { width: w, height: h }, colorScheme: 'dark' })
  const page = await ctx.newPage()
  await page.addInitScript(() => { window.irisWindow = { getMode: async () => null, setMode() {}, togglePin: async () => false, minimize() {}, close() {}, onToggleMode: () => () => {} } })
  await page.addInitScript((m) => { try { localStorage.setItem('iris.mode', m) } catch { /* ignore */ } }, mode)
  await page.goto(`http://localhost:${APP}/?hub=${encodeURIComponent(`ws://localhost:${HUB}/ws`)}`)
  await page.waitForTimeout(1500)
  return page
}
const shot = (page, name) => page.screenshot({ path: path.join(OUT, `after-${name}.png`) })

// Nothing may sit under the composer: the scrolling content area must end at or above the composer's top edge.
async function noOverlap(page, label, contentSel, composerSel) {
  const r = await page.evaluate(([c, k]) => {
    const a = document.querySelector(c), b = document.querySelector(k)
    if (!a || !b) return null
    return { contentBottom: a.getBoundingClientRect().bottom, composerTop: b.getBoundingClientRect().top }
  }, [contentSel, composerSel])
  check(`${label}: content ends above the composer`, r && r.contentBottom <= r.composerTop + 1, JSON.stringify(r))
}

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

    // 2. Composer never covers content: Getting started in Ambient and Command Center.
    await post('/__mock/empty_thread?on=1')
    for (const [label, w, h] of [['360x540', 360, 540], ['420x720', 420, 720]]) {
      const page = await open(browser, { w, h, mode: 'ambient' })
      console.log('   scrollTop', await page.evaluate(() => { const m = document.querySelector('[data-testid="ambient-main"]'); const r = (e) => { const b = e.getBoundingClientRect(); return [Math.round(b.top), Math.round(b.height)] }; const pr = document.querySelector('[data-testid="ambient-presence"]'); return [m.scrollTop, m.scrollHeight, m.clientHeight, 'main', r(m), 'pres', r(pr), 'fit', r(pr.parentElement)] }))
      await shot(page, `ambient-${label}-getting-started`)
      await noOverlap(page, `ambient ${label}`, '[data-testid="ambient-main"]', '[data-testid="ambient-composer"]')
      const scrolls = await page.evaluate(() => { const m = document.querySelector('main'); return m.scrollHeight > m.clientHeight })
      if (scrolls) { await page.evaluate(() => { const m = document.querySelector('main'); m.scrollTop = m.scrollHeight }); await page.waitForTimeout(200); await shot(page, `ambient-${label}-getting-started-scrolled`) }
      const tryIt = await page.getByText('Ask now').isVisible().catch(() => false)
      check(`ambient ${label}: "Ask now" reachable`, tryIt || scrolls)
      await page.close()
    }
    for (const [label, w, h] of [['900x600', 900, 600], ['1180x760', 1180, 760], ['1920x1080', 1920, 1080]]) {
      const page = await open(browser, { w, h, mode: 'command' })
      await page.getByRole('button', { name: 'Today' }).first().click().catch(() => {})
      await shot(page, `command-${label}-idle`)
      await noOverlap(page, `command ${label}`, 'main', '[data-testid="composer"]')
      await page.close()
    }

    await post('/__mock/empty_thread?on=0')
    // 1 + 4. An exchange with tool steps and a pile of approval cards.
    for (const [label, w, h] of [['1180x760', 1180, 760], ['900x600', 900, 600], ['1920x1080', 1920, 1080]]) {
      const page = await open(browser, { w, h, mode: 'command', scenario: 'ok' })
      await page.keyboard.press('/'); await page.keyboard.type('Delete the file iris-livetest-nothing.txt from the temp folder.'); await page.keyboard.press('Enter')
      await page.waitForTimeout(1200)
      await post('/__mock/confirm_web?n=1')
      await page.waitForTimeout(900)
      await shot(page, `exchange-1card-${label}`)
      await post('/__mock/confirm_web?n=3')
      await page.waitForTimeout(900)
      await shot(page, `exchange-4cards-${label}`)
      const user = await page.locator('[data-testid="exchange-user"]').boundingBox().catch(() => null)
      const scroll = await page.locator('[data-testid="exchange-scroll"]').boundingBox().catch(() => null)
      check(`exchange ${label}: question row sits above the scroller`, user && scroll && user.y + user.height <= scroll.y + 1, JSON.stringify({ user, scroll }))
      check(`exchange ${label}: pill is Outbound request, not Destructive`, (await page.getByText('Destructive', { exact: true }).count()) === 0 && (await page.getByText('Outbound request').count()) >= 1)
      check(`exchange ${label}: stacked with a counter`, (await page.locator('[data-testid="approval-collapsed"] li').count()) >= 3 && /more below/.test(await page.locator('[data-testid="approval-count"]').innerText()))
      check(`exchange ${label}: no "Can't undo" on a GET`, (await page.locator('[role="alertdialog"]').filter({ hasText: 'api.weatherapi.com' }).filter({ hasText: 'Can’t undo' }).count()) === 0)
      await page.close()
    }
    await browser.close()
  } finally { kids.forEach((k) => k.kill()) }
  if (failed) { console.log(`${failed} check(s) failed`); process.exit(1) }
})().catch((e) => { console.error(e); process.exit(1) })
