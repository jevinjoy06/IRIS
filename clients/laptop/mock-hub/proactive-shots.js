// Screenshots of the proactive play cards (briefing, pre-class, battery, task done) against the mock hub.
// Start first:  PORT=7871 node mock-hub/server.js   and   npx vite --port 5199
// Run:          HUB_HTTP=http://localhost:7871 APP_URL="http://localhost:5199/?hub=ws://localhost:7871/ws" node mock-hub/proactive-shots.js
const { chromium } = require('playwright')
const path = require('path')
const fs = require('fs')

const APP = process.env.APP_URL || 'http://localhost:5199/?hub=ws://localhost:7871/ws'
const HUB = process.env.HUB_HTTP || 'http://localhost:7871'
const OUT = process.env.OUT || path.join(__dirname, '..', '..', '..', 'docs', 'qa', 'shots', 'proactive')
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const post = (card) => fetch(`${HUB}/__mock/card`, { method: 'POST', body: JSON.stringify(card) })

const CARDS = [
  {
    play: 'morning', key: '2026-11-19', level: 'info', sticky: true, title: 'Good morning',
    body: '2 events today, first Linear algebra at 10:00.\n2 unread emails, from Prof Lee, Ann.\n1 task finished overnight, 1 failed.\nHeads up: disk is low (7% free).',
    why: 'You are at your computer for the first time today and a morning briefing is turned on.',
    actions: [{ id: 'read', label: 'Read it to me' }, { id: 'dismiss', label: 'Got it' }],
  },
  {
    play: 'premeeting', key: 'pre:e1', level: 'info', sticky: true, toast: true, title: 'MATH101 lecture at 10:00',
    body: 'Room 204. Leave by 9:50 for Science hall. 2 files that may help: MATH101-notes.pdf, problem-set-6.pdf.',
    why: 'It is on your calendar and starts at 10:00; IRIS shows this shortly before so you can get ready.',
    actions: [{ id: 'open', label: 'Join', url: 'https://meet.google.com/abc-defg-hij' }, { id: 'dismiss', label: 'Got it' }],
  },
  {
    play: 'battery_low', key: 'laptop', level: 'warn', toast: true, title: 'Laptop battery low', body: '12 percent and not charging.',
    why: 'Laptop reported 12 percent battery while unplugged; IRIS warns under 15 percent.',
    actions: [{ id: 'dismiss', label: 'Got it' }],
  },
  {
    play: 'taskdone', key: 'done:t1', level: 'info', toast: true, title: 'Finished: run tests', body: 'Took 4 minutes. 2 steps failed along the way.',
    why: 'A task you started ran for 30 seconds or more and just ended while you were away from IRIS.',
    actions: [{ id: 'dismiss', label: 'Got it' }],
  },
]

;(async () => {
  fs.mkdirSync(OUT, { recursive: true })
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || undefined })
  const ctx = await browser.newContext({ viewport: { width: 1180, height: 760 }, deviceScaleFactor: 1.5 })
  const page = await ctx.newPage()
  page.on('pageerror', (e) => console.error('[pageerror]', e.message))
  await page.goto(APP)
  await sleep(1500)
  for (const c of CARDS) await post(c)
  await sleep(600)
  await page.screenshot({ path: path.join(OUT, '1-ambient-cards.png') })
  await sleep(10000) // past the old 9 s TTL: sticky play cards must still be there
  await page.screenshot({ path: path.join(OUT, '2-cards-after-10s.png') })
  const stillThere = await page.getByText('Good morning').count()
  console.log('briefing still visible after 10 s:', stillThere > 0)
  await page.keyboard.press('Control+Space').catch(() => {})
  await sleep(500)
  const nav = page.getByRole('button', { name: /Proactive/ })
  if (await nav.count()) {
    await nav.first().click()
    await sleep(600)
    const why = page.getByText('Why am I seeing this?').first()
    if (await why.count()) await why.click()
    await sleep(300)
    await page.screenshot({ path: path.join(OUT, '3-notification-center.png') })
  }
  await browser.close()
})().catch((e) => {
  console.error(e)
  process.exit(1)
})
