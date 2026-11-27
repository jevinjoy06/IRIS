// BUG-16 regression check: type right after a completed turn, with 0-50 ms between
// keys, and assert no characters are lost (in the input and in the sent ws frame).
// Needs the mock hub and vite:
//   PORT=7871 MOCK_SPEED=8 node mock-hub/server.js
//   npx vite --port 5181 --host 127.0.0.1
// Usage: APP_URL=http://127.0.0.1:5181/ HUB_WS=ws://127.0.0.1:7871/ws RUNS=10 node mock-hub/typing-check.js [outdir]
const { chromium } = require('playwright')
const path = require('path')

const APP = process.env.APP_URL || 'http://127.0.0.1:5181/'
const HUB_WS = process.env.HUB_WS || 'ws://127.0.0.1:7871/ws'
const RUNS = Number(process.env.RUNS || 10)
const OUT = process.argv[2] ? path.resolve(process.argv[2]) : null
const TEXT = 'Delete the file notes.txt'
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

async function once(browser, i) {
  const ctx = await browser.newContext({ viewport: { width: 420, height: 720 } })
  const page = await ctx.newPage()
  const sent = []
  const received = []
  page.on('websocket', (ws) => {
    ws.on('framesent', (f) => { try { sent.push(JSON.parse(f.payload)) } catch {} })
    ws.on('framereceived', (f) => { try { received.push(JSON.parse(f.payload)) } catch {} })
  })
  await page.goto(`${APP}?hub=${encodeURIComponent(HUB_WS)}`)
  await page.waitForFunction(() => !/Connecting/.test(document.body.innerText), null, { timeout: 10000 })

  // Turn 1: complete a whole turn first.
  await page.keyboard.type('hello', { delay: 5 })
  await page.keyboard.press('Enter')
  const t0 = Date.now()
  while (!received.some((m) => m.type === 'done') && Date.now() - t0 < 30000) await sleep(50)
  await sleep(300)
  const doneSeen = received.some((m) => m.type === 'done')
  const before = sent.filter((m) => m.type === 'message').length

  // Turn 2: type immediately, jittered 0-50 ms per key, focus on the page body.
  await page.evaluate(() => document.activeElement && document.activeElement.blur())
  await page.keyboard.type(TEXT.slice(0, 4), { delay: 0 }) // tight burst while the box is opening
  let n = 4
  for (const ch of TEXT.slice(4)) {
    await page.keyboard.press(ch === ' ' ? 'Space' : ch)
    await sleep(Math.floor(Math.random() * (n++ < 4 ? 9 : 51))) // tight burst first (the open window), then 0-50 ms
  }
  const field = page.getByLabel('Message IRIS')
  const inputValue = await field.inputValue()
  if (OUT && i === 0) await page.screenshot({ path: path.join(OUT, 'typing-after-turn-input.png') })
  await page.keyboard.press('Enter')
  await sleep(400)
  const msgs = sent.filter((m) => m.type === 'message')
  const lastSent = msgs.length > before ? msgs[msgs.length - 1] : null
  const sentText = lastSent && (lastSent.text ?? lastSent.content ?? lastSent.message)
  if (OUT && i === 0) await page.screenshot({ path: path.join(OUT, 'typing-after-turn-sent.png') })
  await ctx.close()
  return { doneSeen, inputValue, sentText }
}

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || undefined })
  let pass = 0
  for (let i = 0; i < RUNS; i++) {
    const r = await once(browser, i)
    const ok = r.doneSeen && r.inputValue === TEXT && r.sentText === TEXT
    if (ok) pass++
    console.log(`run ${i + 1}: ${ok ? 'PASS' : 'FAIL'} done=${r.doneSeen} input=${JSON.stringify(r.inputValue)} sent=${JSON.stringify(r.sentText)}`)
  }
  await browser.close()
  console.log(`${pass}/${RUNS} passed`)
  process.exit(pass === RUNS ? 0 : 1)
}
main().catch((e) => { console.error(e); process.exit(2) })
