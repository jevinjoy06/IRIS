// Screenshots of the Command Center Log view against the mock hub.
// Start first (NOT on the real hub's port 7865):
//   PORT=7932 node mock-hub/server.js     and     npx vite --port 5191
// Usage: HUB_PORT=7932 APP_PORT=5191 node mock-hub/log-shots.js
const { chromium } = require('playwright')
const path = require('path')
const fs = require('fs')

const HUB_PORT = process.env.HUB_PORT || '7932'
const APP = `http://localhost:${process.env.APP_PORT || '5191'}/?hub=${encodeURIComponent(`ws://localhost:${HUB_PORT}/ws`)}`
const OUT = path.join(__dirname, '..', '..', '..', 'docs', 'qa', 'shots')
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

;(async () => {
  fs.mkdirSync(OUT, { recursive: true })
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || undefined })
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 820 }, deviceScaleFactor: 1.5 })
  await ctx.grantPermissions(['clipboard-read', 'clipboard-write'])
  const page = await ctx.newPage()
  const errors = []
  page.on('pageerror', (e) => errors.push(e.message))
  await page.goto(APP)
  await sleep(900)
  await page.keyboard.press('Control+Space')
  await sleep(700)
  await page.getByRole('button', { name: 'Log' }).click()
  await sleep(900)
  await page.getByRole('button', { name: /Clean up old files/ }).click()
  await sleep(700)
  await page.screenshot({ path: path.join(OUT, 'log-1-overview.png') })

  // expand the failed tool call
  await page.getByRole('button', { name: /execute_command · failed/ }).click()
  await sleep(300)
  await page.screenshot({ path: path.join(OUT, 'log-2-failed-tool-expanded.png') })

  await page.getByRole('button', { name: 'Permission prompts' }).click()
  await sleep(300)
  await page.screenshot({ path: path.join(OUT, 'log-3-permission-prompts.png') })

  await page.getByRole('button', { name: 'Errors only' }).click()
  await sleep(300)
  await page.screenshot({ path: path.join(OUT, 'log-4-errors-only.png') })

  await page.getByRole('button', { name: '+ Thoughts' }).click()
  await page.getByRole('button', { name: 'Copy as markdown' }).click()
  await sleep(400)
  const clip = await page.evaluate(() => navigator.clipboard.readText()).catch(() => '')
  console.log('clipboard markdown starts with:', JSON.stringify(clip.slice(0, 50)))
  await page.screenshot({ path: path.join(OUT, 'log-5-all-copied.png') })

  await page.getByPlaceholder('Search conversations').fill('zzzz')
  await sleep(700)
  await page.screenshot({ path: path.join(OUT, 'log-6-empty-search.png') })
  console.log('page errors:', errors.length ? errors : 'none')
  await browser.close()
})().catch((e) => { console.error(e); process.exit(1) })
