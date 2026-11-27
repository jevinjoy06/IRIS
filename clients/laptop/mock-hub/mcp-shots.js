// Screenshot + smoke check of Settings > Integrations (MCP) against the mock hub.
// Requires the mock hub (PORT=7871 node mock-hub/server.js) and vite on APP_URL's port.
// Usage: APP_URL=http://127.0.0.1:5181/ HUB_HTTP=http://127.0.0.1:7871 node mock-hub/mcp-shots.js <outdir>
const { chromium } = require('playwright')
const path = require('path')

const APP = process.env.APP_URL || 'http://127.0.0.1:5181/'
const HUB_HTTP = process.env.HUB_HTTP || 'http://127.0.0.1:7871'
const OUT = path.resolve(process.argv[2] || path.join(__dirname, '..', 'docs', 'screenshots'))
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || undefined })
  const ctx = await browser.newContext({ viewport: { width: 1180, height: 900 }, deviceScaleFactor: 1.5 })
  const page = await ctx.newPage()
  const errors = []
  page.on('pageerror', (e) => errors.push(e.message))
  const hubWs = HUB_HTTP.replace('http', 'ws') + '/ws'
  await page.goto(`${APP}?hub=${encodeURIComponent(hubWs)}`)
  await sleep(1000)
  await page.keyboard.press('Control+Space')
  await sleep(800)
  await page.getByRole('button', { name: 'Settings' }).first().click()
  await sleep(1200)
  const files = page.getByTestId('mcp-server-files')
  await files.getByRole('button', { expanded: false }).first().click()
  await sleep(400)
  const github = page.getByTestId('mcp-server-github')
  await github.getByRole('button', { expanded: false }).first().click()
  await sleep(400)
  await page.getByRole('heading', { name: 'Integrations (MCP)' }).scrollIntoViewIfNeeded()
  await page.screenshot({ path: path.join(OUT, 'settings-mcp.png'), fullPage: false })

  let failed = 0
  const check = (name, ok) => { console.log(ok ? 'PASS' : 'FAIL', name); if (!ok) failed++ }
  check('failed server shows its error', await page.getByText("command 'uvx' not found").count() > 0)
  check('readonly tool shows auto', await files.getByText('auto', { exact: true }).count() === 3)
  check('write tool shows asks', await files.getByText('asks', { exact: true }).count() === 3)
  check('deny-listed tool shows blocked', await github.getByText('blocked', { exact: true }).count() === 1)
  await page.getByTestId('mcp-server-notes').getByRole('switch').click()
  await sleep(600)
  const view = await (await fetch(HUB_HTTP + '/api/mcp')).json()
  check('enable toggle PATCHes the hub', view.servers.find((s) => s.name === 'notes').enabled === true)
  check('no page errors', errors.length === 0)
  await browser.close()
  if (failed) process.exit(1)
}

main().catch((e) => { console.error(e); process.exit(1) })
