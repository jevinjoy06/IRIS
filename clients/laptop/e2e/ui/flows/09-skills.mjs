// Skills view (R2-15 K3): review before approve, typed-name approval, changed skill diff, disable/enable, delete, keyboard.
import assert from 'node:assert/strict'
import { connected, nav, settle } from '../harness.mjs'

const card = (page, name) => page.getByTestId(`skill-${name}`)

export default [
  {
    name: 'skills: new skill is pending and the review shows steps, risk, domains, hash; approval needs the typed name',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await nav(page, 'Skills')
      assert.ok(await page.getByRole('status').filter({ hasText: /2 skills need your review/ }).isVisible())
      assert.ok(await card(page, 'study-setup').getByText('Needs review').isVisible())
      await card(page, 'study-setup').getByRole('button', { name: /Review/ }).click()
      const rv = page.getByRole('region', { name: 'Review study-setup' })
      await rv.waitFor()
      assert.equal(await rv.getByTestId('skill-step').count(), 2)
      assert.ok(await rv.getByText('Runs without asking').first().isVisible())
      assert.ok(await rv.getByText(/files under/).isVisible())
      assert.equal((await rv.getByTestId('skill-sha').textContent()).length, 64)
      await t.shot(page, 'skills-review')
      const approve = rv.getByRole('button', { name: 'Approve' })
      assert.ok(await approve.isDisabled(), 'approve disabled until the name is typed')
      await rv.getByLabel(/Type study-setup to approve/).fill('study')
      assert.ok(await approve.isDisabled())
      await rv.getByLabel(/Type study-setup to approve/).fill('study-setup')
      await rv.getByLabel(/Type study-setup to approve/).press('Enter')
      await card(page, 'study-setup').getByText('Approved', { exact: true }).waitFor()
      const log = JSON.parse(await t.hub('/__mock/skills/log', 'GET'))
      assert.deepEqual(log.map((l) => l.op), ['approve'])
    },
  },
  {
    name: 'skills: changed skill shows a diff and the cloud/outbound warning; invalid cannot be approved',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await nav(page, 'Skills')
      await card(page, 'weekly-review').getByRole('button', { name: /Review/ }).click()
      const rv = page.getByRole('region', { name: 'Review weekly-review' })
      assert.ok(await rv.getByText('Changed since you approved it').isVisible())
      assert.ok(await rv.getByLabel('Changes since the version you approved').getByText(/^\+.*web_fetch/).isVisible())
      assert.ok(await rv.getByText('Asks first: sends something out').isVisible())
      assert.ok(await rv.getByText(/sends data to outside services/).first().isVisible())
      await card(page, 'broken').getByRole('button', { name: /Details/ }).click()
      const bad = page.getByRole('region', { name: 'Review broken' })
      assert.ok(await bad.getByText(/unknown tool/).first().isVisible())
      assert.equal(await bad.getByRole('button', { name: 'Approve' }).count(), 0)
      await t.shot(page, 'skills-diff-invalid')
    },
  },
  {
    name: 'skills: disable, enable and delete an approved skill; keyboard reachable',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await nav(page, 'Skills')
      const btn = card(page, 'lab-mode').getByRole('button', { name: /Details/ })
      await btn.focus()
      await page.keyboard.press('Enter')
      const rv = page.getByRole('region', { name: 'Review lab-mode' })
      await rv.waitFor()
      assert.ok(await card(page, 'lab-mode').getByText('1 failed run').isVisible())
      await rv.getByRole('button', { name: 'Disable' }).click()
      await card(page, 'lab-mode').getByText('Disabled', { exact: true }).waitFor()
      await rv.getByRole('button', { name: 'Enable' }).click()
      await card(page, 'lab-mode').getByText('Approved', { exact: true }).waitFor()
      await rv.getByRole('button', { name: 'Delete skill' }).click()
      await settle(300)
      assert.equal(await card(page, 'lab-mode').count(), 0)
    },
  },
]
