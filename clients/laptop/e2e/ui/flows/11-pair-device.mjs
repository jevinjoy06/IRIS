// Settings -> Devices & access -> Pair a device: code, hub addresses, QR, countdown, live status, revoke, close = cancel.
// Runs against the mock hub only (never the live hub); the mock mirrors hub/oauth/pair.py.
import assert from 'node:assert/strict'
import { connected, nav } from '../harness.mjs'

async function openDialog(t, page) {
  await nav(page, 'Settings')
  await page.getByRole('button', { name: 'Pair a device' }).click()
  const dialog = page.getByRole('dialog', { name: 'Pair a device' })
  await dialog.waitFor()
  return dialog
}

export default [
  {
    name: 'pair a device: code + address + QR + countdown, then "device connected: <name>"',
    async run(t) {
      const page = await t.open()
      await connected(page)
      const dialog = await openDialog(t, page)
      const code = (await dialog.getByTestId('pair-code').innerText()).trim()
      assert.match(code, /^[BCDFGHJKLMNPQRSTVWXZ]{4}-[BCDFGHJKLMNPQRSTVWXZ]{4}$/)
      await dialog.getByText('ws://100.64.0.2:7865/ws').waitFor()
      await dialog.getByTestId('pair-qr').waitFor()
      assert.match(await dialog.getByTestId('pair-countdown').innerText(), /expires in [45]:\d\d/)
      assert.match(await dialog.getByTestId('pair-status').innerText(), /Waiting for the device/)
      await dialog.getByTestId('pair-fingerprint').waitFor()
      await t.shot(page, 'flow-pair-waiting')
      // the other device redeems the code
      const out = JSON.parse(await t.hub('/__mock/pair_redeem?name=Alex%20laptop'))
      assert.equal(out.code, code.replace('-', ''))
      await dialog.getByText('Device connected: Alex laptop').waitFor({ timeout: 1500 }) // pushed by the hub, not the 2 s poll
      assert.equal(await dialog.getByTestId('pair-qr').count(), 0)
      assert.equal(await dialog.getByTestId('pair-code').count(), 0) // the code is gone once redeemed
      await t.shot(page, 'flow-pair-connected')
      await dialog.getByRole('button', { name: 'Close' }).click()
      await dialog.waitFor({ state: 'detached' })
      await page.getByText('Alex laptop').first().waitFor() // the new grant is in the list
      const row = page.getByRole('listitem').filter({ hasText: 'Pixel (Tailscale)' })
      assert.equal(await row.getByTestId('presence').innerText(), 'offline')
      const on = page.getByRole('listitem').filter({ hasText: 'DESKTOP-GPU agent' })
      assert.equal(await on.getByTestId('presence').innerText(), 'connected')
    },
  },
  {
    name: 'pair a device: cancel code revokes it; closing the dialog cancels it on the hub',
    async run(t) {
      const page = await t.open()
      await connected(page)
      let dialog = await openDialog(t, page)
      await dialog.getByRole('button', { name: 'Cancel code' }).click()
      await dialog.getByText('Code cancelled').waitFor()
      assert.equal(await dialog.getByTestId('pair-qr').count(), 0)
      assert.equal((await t.hub('/__mock/pair_redeem?name=x')).includes('no open code'), true) // nothing left to redeem
      await dialog.getByRole('button', { name: 'Make a new code' }).click()
      await dialog.getByTestId('pair-qr').waitFor()
      await dialog.getByRole('button', { name: 'Close' }).click()
      await dialog.waitFor({ state: 'detached' })
      await page.waitForTimeout(400)
      assert.equal((await t.hub('/__mock/pair_redeem?name=x')).includes('no open code'), true) // close = cancel
      dialog = await openDialog(t, page)
      await dialog.getByTestId('pair-qr').waitFor()
    },
  },
  {
    name: 'pair a device: an expired code says so and offers a new one',
    async run(t) {
      const page = await t.open()
      await connected(page)
      const dialog = await openDialog(t, page)
      await dialog.getByTestId('pair-qr').waitFor()
      await t.hub('/__mock/pair_skew?s=301')
      await dialog.getByText('This code expired').waitFor({ timeout: 6000 })
      assert.equal(await dialog.getByTestId('pair-qr').count(), 0)
      await dialog.getByRole('button', { name: 'Make a new code' }).click()
      await dialog.getByTestId('pair-qr').waitFor()
      assert.match(await dialog.getByTestId('pair-countdown').innerText(), /expires in \d+:\d\d/)
    },
  },
  {
    name: 'tailscale owner: one-click opt-in, never silent',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await nav(page, 'Settings')
      const btn = page.getByRole('button', { name: 'Use owner@example.com as the owner' })
      await btn.waitFor()
      await btn.click()
      await page.getByText('limited to owner@example.com').waitFor()
    },
  },
]
