// Notification center (group / snooze / why), onboarding checklist, Tasks outcome states.
import assert from 'node:assert/strict'
import { settle, connected, nav } from '../harness.mjs'

export default [
  {
    name: 'notification center: grouped, why, snooze and unsnooze',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await t.hub('/__mock/proactive?level=warn&title=Disk%20nearly%20full&reason=C%3A%20is%20at%2094%25')
      await t.hub('/__mock/proactive?level=info&title=Backup%20finished')
      await nav(page, 'Proactive')
      await page.getByRole('region', { name: 'Needs a look' }).waitFor()
      await page.getByRole('region', { name: 'For your information' }).waitFor()
      await page.getByRole('button', { name: 'Why am I seeing this?' }).first().click()
      assert.match(await page.getByTestId('why').innerText(), /because C: is at 94%/)
      await t.shot(page, 'notify-center')
      await page.getByRole('button', { name: 'Snooze 1h' }).first().click()
      await page.getByRole('button', { name: /Snoozed \(1\)/ }).click()
      // QA final round: since 6367118 (hub-side snooze) there is no manual Unsnooze button; the snoozed list says "Comes back later"
      await page.getByText('Comes back later').first().waitFor()
      await page.getByRole('button', { name: 'Back to notifications' }).click()
    },
  },
  {
    name: 'onboarding checklist on a fresh conversation, hide persists',
    async run(t) {
      const page = await t.open({ mode: 'ambient' })
      await connected(page)
      await page.evaluate(() => 0)
      await t.hub('/__mock/scenario?name=google_off')
      await page.reload()
      await connected(page)
      await page.keyboard.press('Control+k')
      await page.keyboard.type('new conversation')
      await page.keyboard.press('Enter')
      const card = page.getByRole('region', { name: 'Getting started' })
      await card.waitFor({ timeout: 8000 })
      assert.ok(await card.getByText('Connect Google').isVisible())
      await t.shot(page, 'onboarding-checklist')
      await card.getByRole('button', { name: 'Hide' }).click()
      await card.waitFor({ state: 'detached' })
      await page.reload()
      await connected(page)
      await settle(800)
      assert.equal(await page.getByRole('region', { name: 'Getting started' }).count(), 0)
    },
  },
]
