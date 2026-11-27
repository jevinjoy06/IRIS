// r7 W2-B visual check: Ambient + orb states (U10) and Today v2 (U11), 1280x800 and 360px, both themes,
// plus worst-case data (30 pending approvals, hostile text). Output: docs/ui/r7-build/*.png (or R7_OUT).
// Uses only the mock hub + vite preview (see harness.mjs); never the live hub. Set E2E_HUB_PORT / E2E_APP_PORT.
// Run (after `npm run build`): node e2e/ui/r7-w2b-shots.mjs
import fs from 'node:fs'
import path from 'node:path'
import assert from 'node:assert/strict'
import { startEnv, open, connected, settle, nav, LAPTOP } from './harness.mjs'

const OUT = process.env.R7_OUT || path.resolve(LAPTOP, '..', '..', 'docs', 'ui', 'r7-build')
fs.mkdirSync(OUT, { recursive: true })

// Self-contained (serialised into the page): hook WebSocket, and make narrow windows look like Electron.
// Narrow browser windows get the phone layout (U17); Ambient and Today at 360 px are what a narrow Electron window shows.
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
  if (window.innerWidth <= 640) window.irisWindow = { getMode: () => Promise.resolve(null), onToggleMode: () => () => {}, setMode() {}, togglePin: () => Promise.resolve(false), minimize() {}, close() {} }
}
// Phone width: the sidebar is a drawer behind the Menu button.
const go = async (page, name) => {
  const menu = page.getByRole('button', { name: 'Menu' })
  if (await menu.isVisible().catch(() => false)) await menu.click()
  await nav(page, name)
}
const inject = (page, msg) => page.evaluate((m) => window.__ws.at(-1).dispatchEvent(new MessageEvent('message', { data: JSON.stringify(m) })), msg)
const confirm = (i, extra = {}) => ({ type: 'confirm_required', request_id: `r7-${i}`, tool: 'send_email', risk: 'outbound', target_device: 'desktop', reason: 'This sends an email as you.', scopes: ['once'], command: `send_email --to priya${i}.nair@example.com --subject "Q3 budget ${i}" --attach Q3_Budget_v4.xlsx`, ...extra })
const HOSTILE = { ...confirm(999), request_id: 'r7-hostile', command: `send_email --to ${'a'.repeat(40)}@${'b'.repeat(30)}.example.com --subject "${'Quarterly '.repeat(30)}" --attach ${'F'.repeat(40)}.xlsx`, device_name: 'D'.repeat(80) }
const overflow = (page) => page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)

const env = await startEnv()
let failed = 0
try {
  for (const theme of ['dark', 'light']) {
    for (const [w, h, tag] of [[1280, 800, 'desktop'], [360, 740, 'phone']]) {
      const name = (s) => path.join(OUT, `${s}-${tag}-${theme}.png`)

      // ---- Ambient: one state per shot --------------------------------------------------------------------
      let page = await open(env, { w, h, mode: 'ambient', colorScheme: theme, init: hook })
      await connected(page)
      await settle(900)
      const label = page.locator('.orb-label')
      assert.equal((await label.textContent()).trim(), 'Ready')
      await page.screenshot({ path: name('ambient-idle') })
      for (const [state, text] of [['listening', 'Listening'], ['thinking', 'Thinking']]) {
        await inject(page, { type: 'state', state })
        await settle(700)
        assert.equal((await label.textContent()).trim(), text)
        await page.screenshot({ path: name(`ambient-${state}`) })
      }
      await inject(page, { type: 'state', state: 'idle' })
      // Needs you: one card in the slot, the rest counted.
      for (let i = 0; i < 3; i++) await inject(page, confirm(i))
      await settle(900)
      assert.equal((await label.textContent()).trim(), 'Needs you')
      assert.equal(await page.getByRole('alertdialog').count(), 1, 'Ambient shows exactly one card')
      assert.ok(await page.getByTestId('ambient-more').getByText('2 more things need you').isVisible())
      assert.ok((await overflow(page)) <= 1, 'no horizontal overflow (ambient, 3 pending)')
      await page.screenshot({ path: name('ambient-needs') })
      // Worst case: 30 pending + hostile text, still one card, counted as 99+ only beyond 99.
      for (let i = 3; i < 30; i++) await inject(page, confirm(i))
      await inject(page, HOSTILE)
      await settle(500)
      assert.equal(await page.getByRole('alertdialog').count(), 1)
      assert.ok(await page.getByTestId('ambient-more').getByText('30 more things need you').isVisible())
      assert.ok((await overflow(page)) <= 1, 'no horizontal overflow (ambient, 31 pending)')
      await page.screenshot({ path: name('ambient-worst') })
      assert.deepEqual(page.errors, [])
      await page.ctx.close()

      // Offline: the hub is not there. Grey orb, "Can't reach your hub", no caption.
      page = await open(env, { w, h, mode: 'ambient', colorScheme: theme, hub: 'ws://localhost:1/ws', init: hook })
      await settle(1500)
      assert.equal((await page.locator('.orb-label').textContent()).trim(), "Can't reach your hub")
      assert.ok((await overflow(page)) <= 1)
      await page.screenshot({ path: name('ambient-offline') })
      await page.ctx.close()

      // ---- Today v2 --------------------------------------------------------------------------------------
      page = await open(env, { w, h, colorScheme: theme, init: hook })
      await connected(page)
      await go(page, 'Today')
      await page.getByRole('heading', { name: 'Schedule' }).waitFor()
      await settle(500)
      assert.equal(await page.getByTestId('needs-strip').count(), 0, 'no strip with nothing pending')
      await inject(page, confirm(1))
      await inject(page, confirm(2, { risk: 'destructive', tool: 'file_delete', command: 'delete C:/Users/demo/Downloads/old.zip' }))
      await settle(500)
      const strip = page.getByTestId('needs-strip')
      assert.ok(await strip.getByText('2 things need you').isVisible())
      assert.equal(await strip.getByRole('button', { name: /^Review/ }).count(), 2)
      assert.ok(await page.getByTestId('away-line').isVisible(), 'away line present before dismissal')
      assert.ok(await page.getByRole('heading', { name: 'Done today' }).isVisible())
      assert.ok((await overflow(page)) <= 1, 'no horizontal overflow (today)')
      await page.screenshot({ path: name('today') })
      // Worst case: 30 pending, hostile text.
      for (let i = 3; i < 30; i++) await inject(page, confirm(i))
      await inject(page, HOSTILE)
      await settle(500)
      assert.ok(await strip.getByText('30 things need you').isVisible())
      assert.equal(await strip.getByRole('button', { name: /^Review/ }).count(), 3, 'rows are capped')
      assert.ok(await strip.getByText('27 more').isVisible())
      assert.ok((await overflow(page)) <= 1, 'no horizontal overflow (today, 30 pending)')
      await page.screenshot({ path: name('today-worst') })
      // Review opens the Needs you page (the full card lives there); it never approves anything.
      await strip.getByRole('button', { name: /^Review/ }).first().click()
      await page.getByRole('heading', { name: 'Needs you' }).first().waitFor()
      await go(page, 'Today')
      // The away line is shown once: dismiss it here, it is gone after a reload in Ambient too.
      await page.getByTestId('away-line').getByRole('button', { name: 'Got it' }).click()
      assert.equal(await page.getByTestId('away-line').count(), 0)
      await page.evaluate(() => localStorage.setItem('iris.mode', 'ambient'))
      await page.reload()
      await page.locator('.orb-label').waitFor()
      await settle(800)
      assert.equal(await page.getByTestId('away-line').count(), 0, 'away stays dismissed in Ambient')
      assert.deepEqual(page.errors, [])
      await page.ctx.close()
    }
  }

  // Reduced motion: the orb still reads state (label + hue), nothing spins in the page.
  const page = await open(env, { w: 1280, h: 800, mode: 'ambient', reducedMotion: true, init: hook })
  await connected(page)
  await inject(page, { type: 'state', state: 'listening' })
  await settle(600)
  assert.equal((await page.locator('.orb-label').textContent()).trim(), 'Listening')
  assert.equal(await page.evaluate(() => matchMedia('(prefers-reduced-motion: reduce)').matches), true)
  await page.screenshot({ path: path.join(OUT, 'ambient-listening-reduced-desktop-dark.png') })
  assert.deepEqual(page.errors, [])
  await page.ctx.close()

  console.log('r7-w2b shots ok ->', OUT)
} catch (e) {
  failed = 1
  console.error(e)
} finally {
  await env.stop()
}
process.exit(failed)
