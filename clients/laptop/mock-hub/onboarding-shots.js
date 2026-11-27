// First-run / error-state screenshots + assertions against mock hubs.
//   PORT=7872 node mock-hub/server.js                       (open hub)
//   PORT=7873 MOCK_TOKEN=right-token-value node mock-hub/server.js   (token-protected hub)
//   npx vite --port 5181
//   APP_URL=http://127.0.0.1:5181/ node mock-hub/onboarding-shots.js <outdir>
// Port 7890 must have nothing listening (the "hub unreachable" case).
const { chromium } = require('playwright')
const path = require('path')

const APP = process.env.APP_URL || 'http://127.0.0.1:5181/'
const OPEN = process.env.OPEN_HUB || 'http://127.0.0.1:7872'
const LOCKED = process.env.LOCKED_HUB || 'http://127.0.0.1:7873'
const DEAD_WS = 'ws://127.0.0.1:7890/ws'
const OUT = path.resolve(process.argv[2] || path.join(__dirname, '..', '..', '..', 'docs', 'qa', 'shots'))
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const ws = (http) => http.replace('http', 'ws') + '/ws'
let failed = 0
const check = (name, ok, detail = '') => {
  console.log(`  [${ok ? 'PASS' : 'FAIL'}] ${name}${detail ? ' - ' + detail : ''}`)
  if (!ok) failed++
}

async function open(browser, query, { w = 420, h = 720 } = {}) {
  const ctx = await browser.newContext({ viewport: { width: w, height: h }, deviceScaleFactor: 1.5 })
  const page = await ctx.newPage()
  const errors = []
  page.on('pageerror', (e) => errors.push(e.message))
  await page.addInitScript(() => {
    if (!sessionStorage.getItem('shots-init')) {
      sessionStorage.setItem('shots-init', '1')
      localStorage.removeItem('iris.health.dismissed')
    }
  })
  await page.goto(`${APP}?${query}`)
  return { page, errors, ctx }
}
const scenario = (name) => fetch(`${OPEN}/__mock/scenario?name=${name}`, { method: 'POST' })
const shot = (page, name) => page.screenshot({ path: path.join(OUT, name) })

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || undefined })

  // 1. hub unreachable
  let t = await open(browser, `hub=${encodeURIComponent(DEAD_WS)}`)
  await t.page.getByText('Can’t reach the IRIS hub').waitFor({ timeout: 8000 })
  await t.page.getByText(/Retrying/).waitFor({ timeout: 8000 })
  let txt = await t.page.locator('body').innerText()
  check('unreachable: shows URL tried', txt.includes('ws://127.0.0.1:7890/ws'))
  check('unreachable: shows start hint', txt.includes('npm run hub'))
  check('unreachable: countdown visible', /Retrying (in \d+s|…)/.test(txt), txt.match(/Retrying[^\n]*/)?.[0])
  await shot(t.page, 'onboarding-1-hub-unreachable.png')
  check('unreachable: no page errors', t.errors.length === 0, t.errors.join(';'))
  await t.ctx.close()

  // 2. token mismatch (4401)
  t = await open(browser, `hub=${encodeURIComponent(ws(LOCKED))}&token=wrong-token-wrong-token-wrong-token`)
  await t.page.getByText(/did not accept this app/).waitFor({ timeout: 12000 })
  await sleep(400)
  txt = await t.page.locator('body').innerText()
  check('auth: explains token mismatch + setup command', /hub_token/.test(txt) && txt.includes('python scripts/setup.py'))
  check('auth: token is never displayed', !txt.includes('wrong-token'))
  await shot(t.page, 'onboarding-2-auth-failed.png')
  await t.ctx.close()

  // 3. Ollama down, 4. model missing, 5. google off/expired
  for (const [name, text, file] of [
    ['ollama_down', /Ollama isn’t/, 'onboarding-3-ollama-down.png'],
    ['model_missing', /language model is missing/, 'onboarding-4-model-missing.png'],
    ['google_off', /Google isn’t connected/, 'onboarding-5-google-off.png'],
  ]) {
    await scenario(name)
    t = await open(browser, `hub=${encodeURIComponent(ws(OPEN))}`)
    await t.page.getByText(text).waitFor({ timeout: 8000 })
    await sleep(500)
    check(`${name}: banner appears`, true)
    if (name === 'model_missing') check('model_missing: pull hint', (await t.page.locator('body').innerText()).includes('ollama pull gpt-oss:20b'))
    await shot(t.page, file)
    if (name === 'google_off') {
      await t.page.getByRole('button', { name: 'Dismiss' }).click()
      await sleep(300)
      check('google_off: dismissible', (await t.page.getByText(/Google isn’t connected/).count()) === 0)
      await t.page.reload()
      await sleep(1500)
      check('google_off: dismissal persists across reload', (await t.page.getByText(/Google isn’t connected/).count()) === 0)
    }
    await t.ctx.close()
  }

  // 6. command center with a blocking issue
  await scenario('ollama_down')
  t = await open(browser, `hub=${encodeURIComponent(ws(OPEN))}`, { w: 1180, h: 760 })
  await t.page.getByText(/Ollama isn’t/).waitFor({ timeout: 8000 })
  await t.page.getByRole('button', { name: 'Command Center' }).click()
  await sleep(900)
  await shot(t.page, 'onboarding-6-command-center.png')
  check('command center shows the banner', (await t.page.getByText(/Ollama isn’t/).count()) >= 1)
  await t.ctx.close()

  // 7. healthy hub shows no banner
  await scenario('ok')
  t = await open(browser, `hub=${encodeURIComponent(ws(OPEN))}`)
  await sleep(2000)
  check('healthy hub: no banner', (await t.page.locator('section[role=status]').count()) === 0)
  await shot(t.page, 'onboarding-0-healthy.png')
  await t.ctx.close()

  // 8. voice silent after two replies
  await scenario('no_voice')
  t = await open(browser, `hub=${encodeURIComponent(ws(OPEN))}`)
  await sleep(1200)
  const reply = () => fetch(`${OPEN}/__mock/reply`, { method: 'POST' })
  await reply()
  await sleep(5500) // the client waits 4 s for audio before counting a silent reply
  check('voice: not shown after one silent reply', (await t.page.getByText(/Replies are text only/).count()) === 0)
  await reply()
  await t.page.getByText(/Replies are text only/).waitFor({ timeout: 9000 }).catch(() => {})
  const voiceShown = (await t.page.getByText(/Replies are text only/).count()) === 1
  check('voice: shown after two silent replies', voiceShown)
  await shot(t.page, 'onboarding-7-voice-off.png')
  await t.ctx.close()

  await browser.close()
  process.exit(failed ? 1 : 0)
}
main().catch((e) => {
  console.error(e)
  process.exit(2)
})
