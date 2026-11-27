// R18: Goals, approvals, digest, memory review, automations against the mock hub.
import assert from 'node:assert/strict'
import { connected, nav, settle, HUB_PORT } from '../harness.mjs'

const hub = (p, m = 'POST') => fetch(`http://localhost:${HUB_PORT}${p}`, { method: m })
const HASH_B_TAIL = 'dee42f' // tail of the frozen args hash of the tainted approval in mock-hub/refresh.js
const overflow = (page) =>
  page.evaluate(() => {
    const out = []
    document.querySelectorAll('body *').forEach((el) => {
      if (el.closest('#cc-nav, .nav-scrim, [data-scroll-x]')) return
      const r = el.getBoundingClientRect()
      if (r.width && r.height && (r.right > innerWidth + 1 || r.left < -1)) out.push(`${el.tagName}.${String(el.className).slice(0, 40)} r=${Math.round(r.right)}`)
    })
    return out.slice(0, 4)
  })
const tab = (page, name) => page.getByRole('tab', { name: new RegExp('^' + name) }).last().click()
const inert = async (loc) => assert.equal(await loc.locator('a, strong, em, code, img, script').count(), 0, 'hostile text rendered as markup')

const start = async (t, opts) => {
  await hub('/__mock/reset')
  const page = await t.open(opts)
  await connected(page)
  await nav(page, 'Goals')
  await page.getByRole('tablist', { name: 'Goals sections' }).waitFor()
  return page
}

export default [
  {
    name: 'goals: list, status, budgets, pause/resume by keyboard, evidence fenced, why',
    async run(t) {
      const page = await start(t)
      const live = page.getByRole('list', { name: 'Open goals' })
      await live.getByText('Watch the build and tell me when it passes').waitFor()
      assert.ok(await page.getByRole('list', { name: 'Finished goals' }).getByText('Tidy the downloads folder').isVisible())
      assert.ok(await live.getByText('Waiting for your approval').isVisible())
      const build = page.locator('[data-goal="g_build"]')
      assert.ok(await build.getByText('6 / 30').first().isVisible())
      const pause = build.getByRole('button', { name: /^Pause:/ })
      await pause.focus()
      await page.keyboard.press('Enter')
      await build.getByText('Paused', { exact: true }).waitFor()
      await build.getByRole('button', { name: /^Resume:/ }).waitFor()
      await build.getByRole('button', { name: /^Details/ }).click()
      const notes = build.getByRole('list', { name: 'Goal notes' })
      await notes.waitFor()
      assert.ok(await notes.getByText(/evil\.example/).first().isVisible(), 'hostile text shown as plain text')
      await inert(notes)
      await build.getByRole('button', { name: 'Why did you do that?' }).click()
      await build.getByTestId('why-text').waitFor()
      assert.ok(await build.getByRole('button', { name: 'Undo last action' }).isVisible())
      await t.shot(page, 'goals-list')
    },
  },
  {
    name: 'goals: a tainted proposal cannot be accepted without typing its token',
    async run(t) {
      const page = await start(t)
      const g = page.locator('[data-goal="g_mail"]')
      await g.getByText('from outside IRIS').first().waitFor()
      await g.getByRole('button', { name: /^Accept:/ }).click()
      const confirm = g.getByRole('button', { name: 'Accept goal' })
      assert.ok(await confirm.isDisabled(), 'no one-tap accept')
      await g.getByRole('textbox').fill('wrong')
      assert.ok(await confirm.isDisabled())
      await g.getByRole('textbox').fill('window') // tail of g_mail is "g_mail" -> "gmail"
      assert.ok(await confirm.isDisabled())
      await g.getByRole('textbox').fill('gmail')
      assert.ok(await confirm.isEnabled())
      await page.keyboard.press('Escape')
      assert.equal(await g.getByRole('button', { name: 'Accept goal' }).count(), 0, 'Esc cancels')
    },
  },
  {
    name: 'approvals: exact args + hash; untainted one tap; tainted needs the hash tail; deny',
    async run(t) {
      const page = await start(t)
      await tab(page, 'Approvals')
      const list = page.getByRole('list', { name: 'Pending approvals' })
      await list.waitFor()
      const mail = page.locator('[data-approval="ap_1"]')
      assert.ok(await mail.getByText('always asks').isVisible())
      assert.ok(await mail.getByTestId('args-hash').isVisible())
      assert.ok(await mail.getByText(/courier@example\.com/).isVisible())
      const dirty = page.locator('[data-approval="ap_2"]')
      assert.equal(await dirty.getByRole('button', { name: /^Approve/ }).count(), 0, 'no one-tap approve on a tainted approval')
      await inert(dirty.locator('pre'))
      await dirty.getByRole('button', { name: 'Review and approve' }).click()
      const go = dirty.getByRole('button', { name: 'Approve this action' })
      assert.ok(await go.isDisabled())
      await dirty.getByRole('textbox').fill(HASH_B_TAIL)
      assert.ok(await go.isEnabled())
      await t.shot(page, 'approvals-typed')
      await go.click()
      await dirty.waitFor({ state: 'detached' })
      await mail.getByRole('button', { name: 'Deny mail_send' }).click()
      await page.getByText('Nothing waiting on you').waitFor()
    },
  },
  {
    name: 'digest: sections, hostile line inert and flagged, undo inside its window',
    async run(t) {
      const page = await start(t)
      await tab(page, 'Digest')
      const card = page.getByRole('article', { name: 'Evening digest' })
      await card.waitFor()
      assert.ok(await card.getByRole('region', { name: 'What I did' }).isVisible())
      assert.ok(await card.getByText('from outside IRIS').first().isVisible())
      await inert(card)
      assert.ok(await card.getByText(/evil\.example/).first().isVisible())
      await card.getByRole('button', { name: 'Undo' }).click()
      await card.getByText(/Undone/).waitFor()
      await t.shot(page, 'digest-card')
    },
  },
  {
    name: 'memory review: source and confidence shown, text inert, promote and discard',
    async run(t) {
      const page = await start(t)
      await tab(page, 'Memory review')
      const list = page.getByRole('list', { name: 'Facts waiting for review' })
      await list.waitFor()
      assert.ok(await list.getByText(/confidence 62%/).isVisible())
      assert.ok(await list.getByText(/confidence unrated/).isVisible())
      assert.ok(await list.getByText(/email: msg 8841/).isVisible())
      await inert(list)
      await list.locator('[data-quarantine="11"]').getByRole('button', { name: 'Keep as a fact' }).click()
      await list.locator('[data-quarantine="11"]').waitFor({ state: 'detached' })
      await list.locator('[data-quarantine="12"]').getByRole('button', { name: 'Discard' }).click()
      await page.getByText('Nothing to review').waitFor()
    },
  },
  {
    name: 'automations: proposed vs enabled; enabling needs the exact name typed',
    async run(t) {
      const page = await start(t)
      await tab(page, 'Automations')
      await page.getByRole('list', { name: 'Proposed rules' }).waitFor()
      assert.ok(await page.locator('[data-rule="r_1"]').getByText('Enabled', { exact: true }).isVisible())
      const r2 = page.locator('[data-rule="r_2"]')
      assert.ok(await r2.getByText('Proposed', { exact: true }).isVisible())
      await inert(r2)
      await r2.getByRole('button', { name: /^Enable:/ }).click()
      const go = r2.getByRole('button', { name: 'Enable rule' })
      assert.ok(await go.isDisabled(), 'no one-tap enable')
      await r2.getByRole('textbox').fill('Archive newsletters')
      assert.ok(await go.isDisabled())
      await r2.getByRole('textbox').fill(`Archive newsletters from ${'a-very-long-sender-name'.repeat(4)}`)
      await go.click()
      await r2.getByText('Enabled', { exact: true }).waitFor()
    },
  },
  {
    name: 'non-admin: every write control is absent and the view says view-only',
    async run(t) {
      const page = await start(t)
      await hub('/__mock/autonomy?role=client')
      await page.reload()
      await connected(page)
      await nav(page, 'Goals')
      await page.getByTestId('view-only').waitFor()
      const build = page.locator('[data-goal="g_build"]')
      await build.waitFor()
      assert.equal(await build.getByRole('button', { name: /^(Pause|Cancel goal|Resume|Accept):/ }).count(), 0)
      await tab(page, 'Approvals')
      await page.getByText('Approvals are for admin devices').waitFor()
      await tab(page, 'Memory review')
      await page.getByText('Memory review is for admin devices').waitFor()
      await tab(page, 'Automations')
      await page.getByRole('list', { name: 'Proposed rules' }).waitFor()
      assert.equal(await page.getByRole('button', { name: /^(Enable|Disable)/ }).count(), 0)
      await hub('/__mock/reset')
    },
  },
  {
    name: 'empty states for every section',
    async run(t) {
      await hub('/__mock/reset')
      await hub('/__mock/refresh?empty=1')
      const page = await t.open()
      await connected(page)
      await nav(page, 'Goals')
      await page.getByText('No goals yet').waitFor()
      for (const [name, text] of [['Approvals', 'Nothing waiting on you'], ['Digest', 'No digest yet'], ['Memory review', 'Nothing to review'], ['Automations', 'No automations']]) {
        await tab(page, name)
        await page.getByText(text).waitFor()
      }
      await hub('/__mock/reset')
    },
  },
  {
    name: 'phone 390: worst-case data (long, RTL, emoji, 60 items) does not overflow in any section',
    async run(t) {
      await hub('/__mock/reset')
      await hub('/__mock/refresh?big=40')
      const page = await t.open({ w: 390, h: 844 })
      await connected(page)
      await page.getByRole('button', { name: 'Menu' }).click()
      await settle(350)
      await nav(page, 'Goals')
      await settle(500)
      for (const name of ['Goals', 'Approvals', 'Digest', 'Memory review', 'Automations']) {
        await tab(page, name)
        await settle(200)
        assert.deepEqual(await overflow(page), [], `${name} overflows at 390`)
      }
      await tab(page, 'Approvals')
      await page.locator('[data-approval="ap_2"]').scrollIntoViewIfNeeded().catch(() => {})
      await t.shot(page, 'goals-mobile-390')
      await hub('/__mock/reset')
    },
  },
]
