// Long/hostile approval command: Allow must stay disabled until the whole command is shown.
//   PORT=7933 node mock-hub/server.js ; npx vite --port 5193 ; node mock-hub/approval-long-shots.js
const { chromium } = require('playwright')
const path = require('path')
const fs = require('fs')
const HUB_PORT = process.env.HUB_PORT || '7933'
const APP = `http://localhost:${process.env.APP_PORT || '5193'}/?hub=${encodeURIComponent(`ws://localhost:${HUB_PORT}/ws`)}`
const OUT = path.join(__dirname, '..', '..', '..', 'docs', 'qa', 'shots', 'ui')
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

;(async () => {
  fs.mkdirSync(OUT, { recursive: true })
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || undefined })
  let failed = false
  for (const mode of ['ambient', 'command']) {
    const ctx = await browser.newContext({ viewport: { width: mode === 'ambient' ? 900 : 1180, height: mode === 'ambient' ? 700 : 760 } })
    const page = await ctx.newPage()
    await page.addInitScript((m) => { try { localStorage.setItem('iris.mode', m) } catch { /* ignore */ } }, mode)
    await page.goto(APP)
    await sleep(1000)
    if (mode === 'command' && !(await page.getByRole('navigation', { name: 'Command Center' }).isVisible())) await page.keyboard.press('Control+Space')
    await fetch(`http://localhost:${HUB_PORT}/__mock/confirm_long`, { method: 'POST' })
    await page.getByRole('alertdialog').waitFor({ timeout: 8000 })
    await sleep(500)
    const allow = page.getByRole('button', { name: 'Allow once' })
    const deny = page.getByRole('button', { name: 'Deny' })
    const before = await allow.isDisabled()
    const denyOn = await deny.isEnabled()
    await page.screenshot({ path: path.join(OUT, `after-approval-long-${mode}-gated.png`) })
    await page.getByLabel('Full command').evaluate((el) => { el.scrollTop = el.scrollHeight })
    await sleep(300)
    const after = await allow.isDisabled()
    await page.screenshot({ path: path.join(OUT, `after-approval-long-${mode}-reviewed.png`) })
    console.log(mode, 'allow disabled before scroll:', before, '| deny enabled:', denyOn, '| allow disabled after scroll to end:', after)
    if (!before || !denyOn || after) failed = true
    await ctx.close()
  }
  await browser.close()
  if (failed) process.exit(1)
})().catch((e) => { console.error(e); process.exit(1) })
