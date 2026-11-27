// Screenshot of the Log view against a REAL hub (used by scripts/e2e_log.py --shot).
// Env: HUB_PORT (never 7865), HUB_TOKEN, APP_PORT (vite dev server, default 5191).
const { chromium } = require('playwright')
const path = require('path')
const fs = require('fs')

const port = process.env.HUB_PORT
if (!port || port === '7865') throw new Error('refusing to run without an own HUB_PORT (not 7865)')
const q = new URLSearchParams({ hub: `ws://127.0.0.1:${port}/ws`, token: process.env.HUB_TOKEN || '' })
const APP = `http://localhost:${process.env.APP_PORT || '5191'}/?${q}`
const OUT = path.join(__dirname, '..', '..', '..', 'docs', 'qa', 'shots')
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

;(async () => {
  fs.mkdirSync(OUT, { recursive: true })
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe' })
  const page = await (await browser.newContext({ viewport: { width: 1280, height: 820 }, deviceScaleFactor: 1.5 })).newPage()
  await page.goto(APP)
  await sleep(1200)
  await page.keyboard.press('Control+Space')
  await sleep(700)
  await page.getByRole('button', { name: 'Log' }).click()
  await sleep(1200)
  await page.getByRole('button', { name: '+ Thoughts' }).click()
  await sleep(500)
  await page.screenshot({ path: path.join(OUT, 'log-live-hub.png') })
  await browser.close()
})().catch((e) => { console.error(e); process.exit(1) })
