// r7 W2-A visual check: Needs you queue (U8) and plan card v2 (U9), 1280x800 and 360px, both themes.
// Output: docs/ui/r7-build/*.png. Uses only the mock hub + vite preview (see harness.mjs); never the live hub.
// Run (after `npm run build`), on spare ports:  E2E_HUB_PORT=7951 E2E_APP_PORT=5951 node e2e/ui/r7-w2a-shots.mjs
import fs from 'node:fs'
import path from 'node:path'
import assert from 'node:assert/strict'
import { startEnv, open, connected, settle, nav, LAPTOP } from './harness.mjs'

const OUT = path.resolve(LAPTOP, '..', '..', 'docs', 'ui', 'r7-build')
fs.mkdirSync(OUT, { recursive: true })

const hook = () => {
  const Orig = window.WebSocket
  window.__ws = []
  window.WebSocket = function (...a) {
    const w = new Orig(...a)
    window.__ws.push(w)
    return w
  }
  window.WebSocket.prototype = Orig.prototype
  Object.assign(window.WebSocket, { CONNECTING: 0, OPEN: 1, CLOSING: 2, CLOSED: 3 })
}
const inject = (page, msg) => page.evaluate((m) => window.__ws.at(-1).dispatchEvent(new MessageEvent('message', { data: JSON.stringify(m) })), msg)

const call = (id, coverage, summary, detail = '{}') => ({ id, summary, detail, coverage })
const PLAN = {
  type: 'confirm_required', request_id: 'w2a-plan', kind: 'plan', tool: 'plan', risk: 'destructive', target_device: 'DESK', reason: 'plan', scopes: ['once'],
  command: 'PLAN: tidy downloads',
  plan: {
    plan_id: 'p_w2a000000001', goal: 'Tidy the Downloads folder: sort 38 files into folders by type.', ttl_options: [5, 15, 60], default_ttl: 15, taint: 'none',
    steps: [
      { step: 1, tool: 'file_list', note: '', calls: [call('1.0', 'free', 'List what is in Downloads')] },
      { step: 2, tool: 'file_move', note: '', calls: [call('2.0', 'approved_ac', 'Make 4 folders: Documents, Images, Installers, Archives', '{"make":["Documents","Images","Installers","Archives"]}')] },
      { step: 3, tool: 'file_move', note: '', calls: [call('3.0', 'approved_ac', 'Move 37 files into those folders', '{"moves":37}')] },
      { step: 4, tool: 'file_delete', note: '', calls: [call('4.0', 'asks', 'Delete setup_old.exe (412 MB)')] },
    ],
  },
}
const EMAIL = { type: 'confirm_required', request_id: 'w2a-mail', tool: 'send_email', risk: 'outbound', target_device: 'DESK', reason: 'This sends an email as you.', scopes: ['once'], command: 'send_email --to priya.nair@example.com --subject "Q3 budget" --attach Q3_Budget_v4.xlsx' }
const MOVE = { type: 'confirm_required', request_id: 'w2a-move', tool: 'file_move', risk: 'none', undoable: true, undo_hours: 24, target_device: 'DESK', reason: 'x', scopes: ['once'], command: 'move C:/Users/demo/a.pdf to C:/Users/demo/Documents' }
const DEVICE = { type: 'device_request', request: { user_code: 'ABCD-EFGH', device_name: 'Priya iPhone', kind: 'phone', scope: 'chat', ip: '100.64.0.9' } }
const SUGGEST = { type: 'proactive', card: { id: 'w2a-s1', level: 'suggest', title: 'Your 3 pm meeting moved to 4 pm', reason: 'your calendar changed', body: 'Want me to tell the group?', actions: [{ id: 'ok', label: 'Tell them' }, { id: 'no', label: 'Not now' }] } }
const DEVIATION = {
  type: 'confirm_required', request_id: 'w2a-dev', tool: 'file_move', risk: 'destructive', target_device: 'DESK', reason: 'off plan', scopes: ['once'],
  command: JSON.stringify({ source: 'a.pdf', destination: 'C:/Windows/System32' }),
  plan_context: { header: 'Not in your approved plan', reason: 'The plan moved a.pdf to Documents.', suspended: false, nearest: { call_id: '3.0', tool: 'file_move', args: { source: 'a.pdf', destination: 'Documents' } } },
}
const N = 'N'.repeat(40)
const WORST_PLAN = {
  ...PLAN, request_id: 'w2a-worst-plan',
  plan: {
    plan_id: 'p_w2a000000002', goal: `Reorganise ${'Q'.repeat(60)} ${'thesis '.repeat(30)} for שלום 😀`, ttl_options: [5, 15, 60], default_ttl: 15, taint: 'low',
    steps: Array.from({ length: 12 }, (_, i) => ({
      step: i + 1, tool: 't', note: '',
      calls: Array.from({ length: 5 }, (_, j) => call(`${i}.${j}`, j === 0 ? 'approved_ac' : j === 1 ? 'asks' : j === 2 ? 'free' : 'covered', `Move ${N}${i}${j}.xlsx \u202efdp.exe 😀`)),
    })),
  },
}

// 360 px in a browser is pocket mode (PocketView opens on Needs you); 680 px is the Command Center with the drawer nav.
const goNeeds = async (page, tag) => {
  if (tag === 'phone') return
  if (tag === 'narrow') await page.getByRole('button', { name: 'Menu' }).click()
  await nav(page, 'Needs you')
  await settle(300)
}

const env = await startEnv()
let failed = 0
try {
  for (const theme of ['dark', 'light']) {
    for (const [w, h, tag] of [[1280, 800, 'desktop'], [680, 900, 'narrow'], [360, 740, 'phone']]) {
      const name = (s) => path.join(OUT, `${s}-${tag}-${theme}.png`)
      const overflow = (page) => page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
      let page = await open(env, { w, h, colorScheme: theme, init: hook })
      await connected(page)
      await settle(600)
      await goNeeds(page, tag)
      await settle(400)
      // 1. empty
      if (tag !== 'phone') assert.ok(await page.getByText('Nothing needs you').first().isVisible(), 'empty state title') // pocket mode lists the mock hub's own held approvals
      if (tag !== 'phone') assert.ok(await page.getByText('When IRIS wants to send, delete or buy something').isVisible(), 'empty state body')
      await page.screenshot({ path: name('needs-empty') })

      // 2. a mixed queue: order is can't-undo first, then undo, then suggestion
      await inject(page, MOVE)
      await inject(page, EMAIL)
      await inject(page, PLAN)
      await inject(page, DEVICE)
      await inject(page, SUGGEST)
      await settle(900)
      if (tag !== 'phone') {
        const kinds = await page.locator('[data-needs-kind]').evaluateAll((els) => els.map((e) => e.getAttribute('data-needs-kind')))
        assert.deepEqual(kinds, ['approval', 'plan', 'device', 'approval'], `order: ${kinds}`)
        const first = await page.locator('[data-needs-kind]').first().innerText()
        assert.match(first, /Can.t undo/, 'can\'t undo decision first')
        assert.ok(await page.getByText('IRIS suggests').isVisible(), 'suggestions group')
        assert.ok(await page.getByText(/4 decisions are waiting|5 decisions are waiting/).first().isVisible(), 'count note')
        const badge = await page.getByRole('navigation', { name: 'Command Center' }).getByLabel(/waiting for you/).first().innerText().catch(() => (tag === 'phone' ? '5' : ''))
        if (tag === 'desktop') assert.equal(badge.trim(), '5', 'amber badge counts decisions')
      }
      assert.ok((await overflow(page)) <= 1, 'no horizontal overflow in the queue')
      await page.screenshot({ path: name('needs-queue') })

      // 3. plan card behaviour: Approve is gated by scrolling, Enter never approves
      const plan = page.getByTestId('plan-card')
      await plan.scrollIntoViewIfNeeded()
      const approve = plan.getByRole('button', { name: /^Approve/ })
      assert.match(await approve.innerText(), /Approve 2 steps/)
      await plan.getByText('Exact details').first().click()
      await settle(100)
      await page.screenshot({ path: name('plan-card') })
      await plan.getByRole('radio', { name: '1 hour' }).click()
      assert.equal(await plan.getByRole('radio', { name: '1 hour' }).getAttribute('aria-checked'), 'true')
      await plan.getByRole('checkbox', { name: /Make 4 folders/ }).uncheck()
      assert.match(await plan.getByRole('button', { name: /^Approve/ }).innerText(), /Approve 1 step/, 'label follows ticks')
      assert.ok((await plan.getByTestId('plan-summary').innerText()).includes('1 run when you approve'), 'chips follow ticks')
      await settle(200)
      await page.screenshot({ path: name('plan-card-edited') })
      await plan.getByRole('button', { name: 'Cancel' }).click()
      await plan.waitFor({ state: 'detached' })
      assert.deepEqual(page.errors, [])
      await page.ctx.close()

      // 4. deviation card, side by side
      page = await open(env, { w, h, colorScheme: theme, init: hook })
      await connected(page)
      await settle(500)
      await goNeeds(page, tag)
      await inject(page, DEVIATION)
      await settle(500)
      const dev = page.getByTestId('plan-deviation')
      await dev.waitFor()
      assert.ok(await dev.getByText('In your plan').isVisible())
      assert.ok(await dev.getByText('Asking now').isVisible())
      assert.equal(await dev.getByText('(differs)').count(), 2)
      await page.screenshot({ path: name('plan-deviation') })
      await page.ctx.close()

      // 5. worst case: 30 approvals + a 60-call hostile plan + a device
      page = await open(env, { w, h, colorScheme: theme, init: hook })
      await connected(page)
      await settle(500)
      await goNeeds(page, tag)
      await inject(page, WORST_PLAN)
      for (let i = 0; i < 30; i++) await inject(page, { ...EMAIL, request_id: `w2a-m${i}`, command: `send_email --to ${'a'.repeat(40)}${i}@${'b'.repeat(30)}.example.com --subject "S${i}" --attach ${N}.xlsx` })
      await inject(page, DEVICE)
      await settle(1200)
      assert.ok((await overflow(page)) <= 1, `no horizontal overflow in the worst case, got ${await overflow(page)}`)
      if (tag !== 'phone') assert.equal(await page.locator('[data-needs-kind]').count(), 32)
      const worst = page.getByTestId('plan-card')
      assert.ok(await worst.getByRole('button', { name: /^Approve/ }).isDisabled(), 'amber rows not yet seen: Approve is off')
      await page.screenshot({ path: name('needs-worst') })
      await worst.scrollIntoViewIfNeeded()
      await page.screenshot({ path: name('plan-worst') })
      // scrolling the step list to its end shows every amber row and arms the button
      await worst.getByRole('list', { name: 'Plan steps' }).evaluate((el) => { el.scrollTop = el.scrollHeight })
      await settle(400)
      const stepsEl = worst.getByRole('list', { name: 'Plan steps' })
      await stepsEl.scrollIntoViewIfNeeded()
      for (let top = 0; top < 20000; top += 60) {
        const done = await stepsEl.evaluate((el, t) => { el.scrollTop = t; return t > el.scrollHeight }, top)
        await settle(25)
        if (done) break
      }
      await settle(300)
      assert.ok(await worst.getByRole('button', { name: /^Approve/ }).isEnabled(), 'enabled after every amber row was shown')
      assert.deepEqual(page.errors, [])
      await page.ctx.close()
    }
  }
  console.log('r7-w2a shots ok ->', OUT)
} catch (e) {
  failed = 1
  console.error(e)
} finally {
  await env.stop()
}
process.exit(failed)
