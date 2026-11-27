// r7 W1-B visual check: approval cards (normal + worst case), 1280x800 and 360px, both themes.
// Output: docs/ui/r7-build/*.png. Uses only the mock hub + vite preview (see harness.mjs); never the live hub.
// Run (after `npm run build`): node e2e/ui/r7-w1b-shots.mjs
import fs from 'node:fs'
import path from 'node:path'
import assert from 'node:assert/strict'
import { startEnv, open, connected, settle, review, LAPTOP } from './harness.mjs'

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

const EMAIL = { type: 'confirm_required', request_id: 'r7-mail', tool: 'send_email', risk: 'outbound', target_device: 'desktop', reason: 'This sends an email as you to someone outside your devices.', scopes: ['once'], command: 'send_email --to priya.nair@example.com --subject "Q3 budget" --attach Q3_Budget_v4.xlsx' }
const DELETE = { type: 'confirm_required', request_id: 'r7-del', tool: 'file_delete', risk: 'destructive', target_device: 'laptop', forever_gated: true, reason: 'x', scopes: ['once'], command: 'delete C:/Users/demo/Downloads/' + 'N'.repeat(40) + '.xlsx' }
const WORST = { type: 'confirm_required', request_id: 'r7-worst', tool: 'send_email', risk: 'outbound', target_device: 'DESKTOP-' + 'X'.repeat(30), reason: 'r', scopes: ['once'], command: `send_email --to ${'a'.repeat(40)}@${'b'.repeat(30)}.example.com --subject "${'Quarterly '.repeat(30)}" --attach ${'F'.repeat(40)}.xlsx\n` + 'body line\n'.repeat(40) + 'END-OF-MESSAGE' }

const env = await startEnv()
let failed = 0
try {
  for (const theme of ['dark', 'light']) {
    for (const [w, h, tag] of [[1280, 800, 'desktop'], [360, 740, 'phone']]) {
      const name = (s) => path.join(OUT, `${s}-${tag}-${theme}.png`)
      const page = await open(env, { w, h, colorScheme: theme, init: hook })
      await connected(page)
      await settle(600)
      await inject(page, EMAIL)
      await review(page)
      const card = page.getByRole('alertdialog', { name: 'Approval needed' })
      await card.waitFor()
      await settle(400)
      assert.ok(await card.getByText('Send a message to priya.nair@example.com').isVisible(), 'sentence')
      assert.ok(await card.getByTestId('reversibility').getByText('Can’t undo').isVisible(), 'can\'t undo chip')
      assert.ok(await card.getByRole('button', { name: /Send it/ }).isEnabled(), 'verb button')
      await page.screenshot({ path: name('approval-email') })
      // the exact text is one click away
      await card.getByRole('button', { name: 'Exact details' }).click()
      assert.ok(await card.getByLabel('Full command').isVisible())
      await page.screenshot({ path: name('approval-email-exact') })
      await card.getByRole('button', { name: /^Deny/ }).click()
      await card.waitFor({ state: 'detached' })

      await inject(page, DELETE)
      await review(page)
      await settle(300)
      assert.ok(await page.getByText('Always asks').or(page.getByText('always asks')).first().isVisible(), 'always-confirm line')
      await page.screenshot({ path: name('approval-delete') })
      await page.getByRole('button', { name: /^Deny/ }).click()

      await inject(page, WORST)
      await review(page)
      await settle(300)
      const worst = page.getByRole('alertdialog', { name: 'Approval needed' })
      assert.ok(await worst.getByRole('button', { name: /Send it/ }).isDisabled(), 'long text gates Send until scrolled to the end')
      const over = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
      assert.ok(over <= 1, `no horizontal overflow, got ${over}`)
      await page.screenshot({ path: name('approval-worst') })
      await worst.getByLabel('Full command').evaluate((el) => { el.scrollTop = el.scrollHeight })
      await settle(200)
      assert.ok(await worst.getByRole('button', { name: /Send it/ }).isEnabled(), 'enabled after reading to the end')
      assert.deepEqual(page.errors, [])
      await page.ctx.close()
    }
  }
  console.log('r7-w1b shots ok ->', OUT)
} catch (e) {
  failed = 1
  console.error(e)
} finally {
  await env.stop()
}
process.exit(failed)
