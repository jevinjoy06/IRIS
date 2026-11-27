// Captures ambient + Command Center screenshots against the mock hub.
// Requires: `npm run mock` and `npx vite` (port 5173) running.  Usage: npm run shots
const { chromium } = require('playwright')
const path = require('path')

const APP = process.env.APP_URL || 'http://localhost:5173/'
const HUB_HTTP = process.env.HUB_HTTP || 'http://localhost:7865'
const OUT = path.join(__dirname, '..', 'docs', 'screenshots')
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

async function launch() {
  return chromium.launch({
    executablePath: process.env.CHROME_PATH || undefined,
    args: ['--autoplay-policy=no-user-gesture-required'],
  })
}

async function ambient(browser) {
  const ctx = await browser.newContext({ viewport: { width: 420, height: 720 }, deviceScaleFactor: 2 })
  const page = await ctx.newPage()
  page.on('pageerror', (e) => console.error('[pageerror]', e.message))
  await page.goto(APP)
  await sleep(1200)
  await page.screenshot({ path: path.join(OUT, 'ambient-1-idle.png') })

  await page.keyboard.type('Send the Q3 budget to Priya', { delay: 15 })
  await sleep(250)
  await page.screenshot({ path: path.join(OUT, 'ambient-2-typing.png') })
  await page.keyboard.press('Enter')
  await sleep(1500)
  await page.screenshot({ path: path.join(OUT, 'ambient-3-thinking.png') })
  await sleep(3600)
  await page.screenshot({ path: path.join(OUT, 'ambient-4-acting-recovery.png') })
  await page.getByRole('alertdialog').waitFor({ timeout: 12000 })
  await sleep(1800)
  await page.screenshot({ path: path.join(OUT, 'ambient-5-approval-and-card.png') })
  await page.getByRole('button', { name: 'Approve' }).click()
  await sleep(1800)
  await page.screenshot({ path: path.join(OUT, 'ambient-6-sending.png') })
  await sleep(4200)
  await page.screenshot({ path: path.join(OUT, 'ambient-7-speaking.png') })
  await ctx.close()
}

async function command(browser) {
  const ctx = await browser.newContext({ viewport: { width: 1180, height: 760 }, deviceScaleFactor: 1.5 })
  const page = await ctx.newPage()
  page.on('pageerror', (e) => console.error('[pageerror]', e.message))
  await page.goto(APP)
  await sleep(800)
  await fetch(`${HUB_HTTP}/__mock/run`, { method: 'POST' })
  await sleep(500)
  await page.keyboard.press('Control+Space')
  await sleep(5200)
  await page.screenshot({ path: path.join(OUT, 'command-1-tasks.png') })
  for (const [name, file] of [
    ['Devices', 'command-2-devices'],
    ['Proactive', 'command-3-proactive'],
    ['Memory', 'command-4-memory'],
    ['System', 'command-5-system'],
    ['Models', 'command-6-models'],
    ['Settings', 'command-7-settings'],
  ]) {
    await page.getByRole('button', { name }).first().click()
    await sleep(900)
    await page.screenshot({ path: path.join(OUT, `${file}.png`) })
  }
  await ctx.close()
}

;(async () => {
  const browser = await launch()
  try {
    await ambient(browser)
    await command(browser)
  } finally {
    await browser.close()
  }
  console.log('screenshots written to', OUT)
})().catch((e) => {
  console.error(e)
  process.exit(1)
})
