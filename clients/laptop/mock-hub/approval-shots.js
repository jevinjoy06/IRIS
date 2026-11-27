// Mock-hub scenario: an unattended task's confirmation delivered as a `proactive`
// card (kind 'confirmation', Approve/Deny). Verifies the UI renders it with the
// command sanitized and answers with `proactive_action`; also shots the Models view.
// Requires the mock hub (PORT=7870 node mock-hub/server.js) and vite on APP_URL's port.
// Usage: APP_URL=http://127.0.0.1:5180/ HUB_HTTP=http://127.0.0.1:7870 node mock-hub/approval-shots.js <outdir>
const { chromium } = require('playwright')
const path = require('path')

const APP = process.env.APP_URL || 'http://127.0.0.1:5180/'
const HUB_HTTP = process.env.HUB_HTTP || 'http://127.0.0.1:7870'
const OUT = path.resolve(process.argv[2] || path.join(__dirname, '..', 'docs', 'screenshots'))
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const post = (p) => fetch(HUB_HTTP + p, { method: 'POST' }).then((r) => r.json())
const get = (p) => fetch(HUB_HTTP + p).then((r) => r.json())

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || undefined })
  const ctx = await browser.newContext({ viewport: { width: 420, height: 720 }, deviceScaleFactor: 1.5 })
  const page = await ctx.newPage()
  const errors = []
  page.on('pageerror', (e) => errors.push(e.message))
  const hubWs = HUB_HTTP.replace('http', 'ws') + '/ws'
  await page.goto(`${APP}?hub=${encodeURIComponent(hubWs)}`)
  await sleep(1500)
  let failed = 0
  const check = (name, ok, detail = '') => {
    console.log(`  [${ok ? 'PASS' : 'FAIL'}] ${name}${detail ? ' - ' + detail : ''}`)
    if (!ok) failed++
  }

  // --- deny path
  const a = await post('/__mock/approval')
  await page.getByText('Approve this action?').waitFor({ timeout: 8000 })
  await sleep(600)
  const body = await page.locator('article pre').innerText()
  check('confirmation card shows sanitized command (bidi/zero-width escaped)', body.includes('\\u{202E}') && body.includes('\\u{200B}') && !body.includes('‮'), body)
  check('card has Approve and Deny buttons', (await page.getByRole('button', { name: 'Approve' }).count()) === 1 && (await page.getByRole('button', { name: 'Deny', exact: true }).count()) >= 1)
  await page.screenshot({ path: path.join(OUT, 'mock-proactive-confirm-card.png') })
  await page.getByRole('article').getByRole('button', { name: 'Deny', exact: true }).click()
  await sleep(500)
  let seen = await get('/__mock/actions')
  check('Deny sends proactive_action {card_id, action_id: deny}', seen.some((x) => x.card_id === a.id && x.action_id === 'deny'), JSON.stringify(seen))
  check('card is removed after answering', (await page.getByText('Approve this action?').count()) === 0)

  // --- approve path
  const b = await post('/__mock/approval')
  await page.getByText('Approve this action?').waitFor({ timeout: 8000 })
  await page.getByRole('button', { name: 'Approve' }).click()
  await sleep(500)
  seen = await get('/__mock/actions')
  check('Approve sends proactive_action {action_id: approve}', seen.some((x) => x.card_id === b.id && x.action_id === 'approve'))

  // --- close (x) on a confirmation = explicit deny (fail closed)
  const c = await post('/__mock/approval')
  await page.getByText('Approve this action?').waitFor({ timeout: 8000 })
  await page.getByLabel('Close and deny').first().click()
  await sleep(500)
  seen = await get('/__mock/actions')
  check('closing a confirmation card sends deny', seen.some((x) => x.card_id === c.id && x.action_id === 'deny'))

  // --- confirmation card is not auto-dismissed like info cards
  await post('/__mock/approval')
  await page.getByText('Approve this action?').waitFor({ timeout: 8000 })
  await sleep(1500)
  check('pending confirmation card stays visible', (await page.getByText('Approve this action?').count()) >= 1)
  await page.getByRole('button', { name: 'Deny', exact: true }).first().click()

  // --- Command Center: models + proactive feed
  await page.setViewportSize({ width: 1180, height: 760 })
  await sleep(500)
  await page.getByRole('button', { name: 'Command Center' }).click()
  await sleep(500)
  await page.getByRole('navigation', { name: 'Command Center' }).getByRole('button', { name: 'Models' }).click()
  await sleep(1200)
  await page.screenshot({ path: path.join(OUT, 'mock-cc-models.png') })
  const txt = await page.locator('body').innerText()
  check('Models view lists roles with primary + fallback', /Primary/.test(txt) && /Fallback 1/.test(txt) && /gpt-oss:20b/.test(txt), txt.slice(0, 200).replace(/\n/g, ' | '))
  check('Models view shows loaded + VRAM', /loaded/.test(txt) && /VRAM/.test(txt))
  check('Models view no longer shows unassigned/unknown', !/unassigned/.test(txt) && !/unknown/.test(txt))
  check('no page errors', errors.length === 0, errors.join(';'))
  await browser.close()
  process.exit(failed ? 1 : 0)
}
main().catch((e) => { console.error(e); process.exit(2) })
