// Playwright check + screenshot of Settings -> "Devices & access" against the mock hub.
// Needs: PORT=7871 node mock-hub/server.js   and   npx vite --port 5181
// Usage: APP_URL=http://127.0.0.1:5181/ HUB_HTTP=http://127.0.0.1:7871 node mock-hub/access-shots.js <outdir>
const { chromium } = require('playwright')
const path = require('path')

const APP = process.env.APP_URL || 'http://127.0.0.1:5181/'
const HUB_HTTP = process.env.HUB_HTTP || 'http://127.0.0.1:7871'
const OUT = path.resolve(process.argv[2] || path.join(__dirname, '..', '..', '..', 'docs', 'qa', 'shots'))
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || undefined })
  const ctx = await browser.newContext({ viewport: { width: 1180, height: 1500 }, deviceScaleFactor: 1.25 })
  await ctx.addInitScript(() => localStorage.setItem('iris.mode', 'command'))
  const page = await ctx.newPage()
  const errors = []
  page.on('pageerror', (e) => errors.push(e.message))
  await page.goto(`${APP}?hub=${encodeURIComponent(HUB_HTTP.replace('http', 'ws') + '/ws')}`)
  await sleep(1200)
  let failed = 0
  const check = (name, ok, detail = '') => {
    console.log(`  [${ok ? 'PASS' : 'FAIL'}] ${name}${detail ? ' - ' + detail : ''}`)
    if (!ok) failed++
  }

  await page.getByRole('button', { name: 'Settings' }).click()
  await page.getByText('Devices & access').waitFor({ timeout: 8000 })
  await sleep(500)
  check('grants listed', (await page.getByText('DESKTOP-GPU agent').count()) === 1 && (await page.getByText('Pixel (Tailscale)').count()) === 1)
  check('current device is marked', (await page.getByText('this device', { exact: false }).filter({ hasText: '✓' }).count()) === 1)

  await fetch(`${HUB_HTTP}/__mock/device_request?name=Kitchen%20laptop&code=BCDF-GHJK`, { method: 'POST' })
  await page.getByText('New device wants access').first().waitFor({ timeout: 8000 })
  check('approval card appears from the live event', (await page.getByText('BCDF-GHJK').count()) >= 1)
  await sleep(900) // let the card's entrance animation finish
  await page.screenshot({ path: path.join(OUT, 'oauth-devices-access.png') })

  await page.getByRole('button', { name: 'Approve', exact: true }).first().click()
  await sleep(900)
  check('approved device appears in the list and the card goes away', (await page.getByText('Kitchen laptop').count()) === 1 && (await page.getByText('New device wants access').count()) === 0)

  await page.locator('li', { hasText: 'Pixel' }).getByRole('button', { name: 'Revoke' }).click()
  await page.getByRole('button', { name: 'Revoke now' }).click()
  await sleep(900)
  check('revoke removes the grant', (await page.getByText('Pixel (Tailscale)').count()) === 0 && (await page.getByText('DESKTOP-GPU agent').count()) === 1)

  await fetch(`${HUB_HTTP}/__mock/device_request?name=Second&code=WXZB-CDFG`, { method: 'POST' })
  await sleep(400)
  await page.getByLabel('Have a code?').fill('wxzb-cdfg')
  await page.getByRole('button', { name: 'Approve device' }).click()
  await sleep(700)
  check('manual code entry approves', (await page.getByText('Approved Second').count()) === 1)
  await page.getByLabel('Have a code?').fill('NOPE-NOPE')
  await page.getByRole('button', { name: 'Approve device' }).click()
  await sleep(700)
  check('unknown code shows an error', (await page.getByText('No pending device has that code').count()) === 1)

  check('no page errors', errors.length === 0, errors.join('; '))
  await browser.close()
  process.exit(failed ? 1 : 0)
}
main().catch((e) => {
  console.error(e)
  process.exit(1)
})
