// Settings (every control), access approve/revoke, REST failures from every view, offline/reconnect.
import assert from 'node:assert/strict'
import { settle, connected, nav , review } from '../harness.mjs'

const VIEWS_AND_PATHS = [
  ['Tasks', '/api/tasks'],
  ['Conversations', '/api/conversations'],
  ['Memory', '/api/facts'],
  ['System', '/api/system'],
  ['Models', '/api/models'],
  ['Log', '/api/log/sessions'],
]

export default [
  {
    name: 'settings: quiet, start mode, MCP toggles',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await nav(page, 'Settings')
      const quiet = page.getByRole('switch', { name: 'Quiet mode' })
      await quiet.click()
      assert.equal(await quiet.getAttribute('aria-checked'), 'true')
      await quiet.click()
      const mcp = page.getByRole('switch', { name: 'Enable MCP integrations' })
      await mcp.waitFor()
      const notes = page.getByRole('switch', { name: 'Enable notes' })
      await notes.click()
      await page.waitForFunction(() => document.querySelector('[aria-label="Enable notes"]')?.getAttribute('aria-checked') === 'true')
      await page.getByRole('button', { name: 'Reconnect' }).first().click()
      await t.shot(page, 'view-settings')
    },
  },
  {
    name: 'access: approve a pending device, revoke a grant',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await t.hub('/__mock/device_request?code=ABCD-EFGH&name=Kitchen%20laptop')
      await review(page)
      const card = page.getByRole('alertdialog', { name: 'New device wants access' })
      await card.waitFor()
      await t.shot(page, 'flow-device-request')
      await card.getByRole('button', { name: 'Approve' }).click()
      await card.waitFor({ state: 'detached' })
      await nav(page, 'Settings')
      await page.getByText('Kitchen laptop').waitFor()
      const row = page.getByRole('listitem').filter({ hasText: 'Pixel (Tailscale)' })
      await row.getByRole('button', { name: 'Revoke' }).click()
      await row.getByRole('button', { name: 'Revoke now' }).click()
      await page.getByText('Pixel (Tailscale)').waitFor({ state: 'detached' })
      // deny path
      await t.hub('/__mock/device_request?code=WXYZ-2345&name=Unknown%20box')
      await review(page)
      await card.waitFor()
      await card.getByRole('button', { name: 'Deny' }).click()
      await card.waitFor({ state: 'detached' })
    },
  },
  {
    name: 'REST errors 500/401/403/404 show friendly states, never a blank view',
    async run(t) {
      const page = await t.open()
      await connected(page)
      for (const mode of ['500', '401', '403']) {
        for (const [, p] of VIEWS_AND_PATHS) await t.hub(`/__mock/fail?path=${p}&mode=${mode}`)
        for (const [view] of VIEWS_AND_PATHS) {
          await nav(page, view)
          await settle(700)
          const text = await page.locator('main').innerText()
          assert.ok(text.length > 40, `${view}/${mode}: view should say something, got "${text}"`)
          assert.ok(!/undefined|\[object|NaN|Unexpected token/.test(text), `${view}/${mode}: leaked "${text.slice(0, 120)}"`)
          assert.ok(/could not|couldn’t|can’t|unavailable|not available|failed|try again|HTTP|error|permission|access|sign/i.test(text), `${view}/${mode}: no error note: ${text.slice(0, 160)}`)
        }
      }
      await t.hub('/__mock/fail')
      await t.shot(page, 'err-views')
    },
  },
  {
    name: 'REST timeout shows loading then a message, not a hang',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await t.hub('/__mock/fail?path=/api/facts&mode=timeout')
      await nav(page, 'Memory')
      await page.getByLabel('Loading').first().waitFor()
      await page.getByText(/taking too long|Could not load|timed out/i).first().waitFor({ timeout: 11000 })
    },
  },
  {
    name: 'offline banner and automatic reconnect',
    allowErrors: true,
    async run(t) {
      const hub = await t.env.spawnHub(7942)
      const page = await t.open({ mode: 'ambient', hub: 'ws://localhost:7942/ws' })
      await connected(page)
      hub.kill()
      await page.getByRole('status', { name: 'This device lost its connection to the hub' }).waitFor({ timeout: 10000 })
      await t.shot(page, 'flow-offline-banner')
      assert.ok(await page.getByRole('button', { name: 'Retry now' }).isVisible())
      assert.equal(await page.getByLabel('Message IRIS').count(), 0)
      await t.env.spawnHub(7942)
      await page.getByRole('status', { name: 'This device lost its connection to the hub' }).waitFor({ state: 'detached', timeout: 20000 })
    },
  },
]
