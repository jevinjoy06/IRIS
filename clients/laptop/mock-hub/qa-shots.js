// UI QA sweep: every view/state at 4 window sizes against the mock hub.
//   PORT=7933 [MOCK_WORST=1] node mock-hub/server.js ; npx vite --port 5193
//   TAG=before|after [WORST=1] HUB_PORT=7933 APP_PORT=5193 node mock-hub/qa-shots.js
const { chromium } = require('playwright')
const path = require('path')
const fs = require('fs')

const HUB_PORT = process.env.HUB_PORT || '7933'
const APP = `http://localhost:${process.env.APP_PORT || '5193'}/?hub=${encodeURIComponent(`ws://localhost:${HUB_PORT}/ws`)}`
const HUB_HTTP = `http://localhost:${HUB_PORT}`
const TAG = process.env.TAG || 'before'
const WORST = process.env.WORST === '1' ? 'worst-' : ''
const OUT = path.join(__dirname, '..', '..', '..', 'docs', 'qa', 'shots', 'ui')
const SIZES = (process.env.SIZES || '1180x760,1440x900,1920x1080,900x600').split(',').map((s) => s.split('x').map(Number))
const VIEWS = ['Tasks', 'Conversations', 'Devices', 'Proactive', 'Memory', 'System', 'Models', 'Log', 'Settings']
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const post = (p) => fetch(`${HUB_HTTP}${p}`, { method: 'POST' }).catch(() => {})

;(async () => {
  fs.mkdirSync(OUT, { recursive: true })
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || undefined })
  for (const [w, h] of SIZES) {
    const ctx = await browser.newContext({ viewport: { width: w, height: h }, deviceScaleFactor: 1 })
    const page = await ctx.newPage()
    const errors = []
    page.on('pageerror', (e) => errors.push(e.message))
    const shot = (n) => page.screenshot({ path: path.join(OUT, `${TAG}-${WORST}${w}x${h}-${n}.png`) })
    const overflow = () => page.evaluate(() => {
      const out = []
      document.querySelectorAll('body *').forEach((el) => {
        const r = el.getBoundingClientRect()
        if (r.width && r.height && (r.right > innerWidth + 1 || r.left < -1) && !el.closest('[data-scroll-x]')) out.push(`${el.tagName}.${String(el.className).slice(0, 40)} r=${Math.round(r.right)}`)
      })
      return out.slice(0, 4)
    })
    const report = {}
    await post('/__mock/scenario?name=ok')
    await page.goto(APP)
    await sleep(1200)
    await shot('ambient-idle')
    await post('/__mock/run')
    await sleep(9000)
    await shot('ambient-running')
    await page.keyboard.press('Control+Space')
    await sleep(900)
    await shot('cc-tasks-live')
    for (const v of VIEWS) {
      await page.getByRole('button', { name: new RegExp('^' + v) }).first().click()
      await sleep(900)
      await shot(`cc-${v.toLowerCase()}`)
      const o = await overflow()
      if (o.length) report[v] = o
      if (v === 'Settings') {
        await page.evaluate(() => document.querySelectorAll('main *').forEach((el) => { if (el.scrollHeight > el.clientHeight + 40 && /auto|scroll/.test(getComputedStyle(el).overflowY)) el.scrollTop = 99999 }))
        await sleep(300)
        await shot('cc-settings-bottom')
      }
    }
    await post('/__mock/scenario?name=ollama_down')
    await sleep(500)
    await page.reload()
    await sleep(1500)
    if (!(await page.getByRole('navigation', { name: 'Command Center' }).isVisible())) await page.keyboard.press('Control+Space')
    await sleep(700)
    await shot('cc-ollama-down')
    await page.getByRole('button', { name: /^Models/ }).first().click()
    await sleep(900)
    await shot('cc-models-down')
    await post('/__mock/scenario?name=ok')
    console.log(`${w}x${h} horizontal overflow:`, Object.keys(report).length ? JSON.stringify(report) : 'none', 'pageerrors:', errors.length, errors[0] || '')
    await ctx.close()
  }
  await browser.close()
})().catch((e) => { console.error(e); process.exit(1) })
