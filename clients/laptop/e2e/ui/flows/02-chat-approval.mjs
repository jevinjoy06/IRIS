// Ambient <-> Command Center, typing + streaming + step ribbon + interrupt, approval card flows.
import assert from 'node:assert/strict'
import { settle, connected , review } from '../harness.mjs'

const approvals = (page) => page.getByRole('alertdialog', { name: 'Approval needed' })

export default [
  {
    name: 'mode switch via Ctrl+Space and the button',
    async run(t) {
      const page = await t.open({ mode: 'ambient' })
      await connected(page)
      assert.ok(await page.getByRole('button', { name: 'Command Center' }).isVisible())
      await page.keyboard.press('Control+Space')
      await page.getByRole('navigation', { name: 'Command Center' }).waitFor()
      await t.shot(page, 'flow-command-center')
      await page.getByRole('button', { name: 'Ambient' }).click()
      await page.getByRole('button', { name: 'Command Center' }).waitFor()
      await t.shot(page, 'flow-ambient-idle')
    },
  },
  {
    name: 'type, send, stream, ribbon, approval allow',
    async run(t) {
      const page = await t.open({ mode: 'ambient' })
      await connected(page)
      await page.keyboard.type('Send the Q3 budget')
      const box = page.getByLabel('Message IRIS')
      assert.equal(await box.inputValue(), 'Send the Q3 budget', 'no keystroke lost when the field opens')
      await page.keyboard.press('Enter')
      await approvals(page).waitFor({ timeout: 20000 })
      await t.shot(page, 'flow-ambient-approval')
      assert.equal(await page.evaluate(() => document.activeElement?.getAttribute('aria-label')), 'Approval needed', 'card takes focus so Y/N/T work')
      await page.keyboard.press('y')
      await settle(150)
      assert.equal(await approvals(page).count(), 1, 'Y right after the card appears is ignored (arm delay)')
      await settle(700)
      await page.keyboard.press('y')
      await approvals(page).waitFor({ state: 'detached', timeout: 3000 })
      assert.equal(await page.getByLabel('Message IRIS').count(), 0, 'Y must not leak into the message box')
      const seen = JSON.parse(await t.hub('/__mock/confirms', 'GET'))
      assert.equal(seen.at(-1).approved, true)
      // reply text arrives
      await page.waitForFunction(() => /Q3|budget|sent|email/i.test(document.body.innerText), null, { timeout: 20000 })
    },
  },
  {
    name: 'deny with N and Escape; Allow for this task with T',
    async run(t) {
      const page = await t.open({ mode: 'command' })
      await connected(page)
      await t.hub('/__mock/confirm_task')
      await review(page)
      await approvals(page).waitFor()
      assert.ok(await page.getByRole('button', { name: 'Allow for this task' }).isVisible())
      await settle(800)
      await page.keyboard.press('t')
      await approvals(page).waitFor({ state: 'detached' })
      let seen = JSON.parse(await t.hub('/__mock/confirms', 'GET'))
      assert.equal(seen.at(-1).scope, 'task')
      await t.hub('/__mock/confirm_task')
      await review(page)
      await approvals(page).waitFor()
      await page.getByRole('alertdialog').focus()
      await page.keyboard.press('n')
      await approvals(page).waitFor({ state: 'detached' })
      seen = JSON.parse(await t.hub('/__mock/confirms', 'GET'))
      assert.equal(seen.at(-1).approved, false)
      await t.hub('/__mock/confirm_task')
      await review(page)
      await approvals(page).waitFor()
      await page.getByRole('alertdialog').focus()
      await page.keyboard.press('Escape')
      await approvals(page).waitFor({ state: 'detached' })
    },
  },
  {
    name: 'long command is gated until reviewed; Deny always works',
    async run(t) {
      const page = await t.open({ mode: 'ambient' })
      await connected(page)
      await t.hub('/__mock/confirm_long')
      await review(page)
      await approvals(page).waitFor()
      const allow = page.getByRole('button', { name: /^(Go ahead|Send it|Run it|Delete it|Move them|Save it)/ })
      assert.ok(await allow.isDisabled(), 'Allow disabled before reviewing')
      await page.getByRole('alertdialog').focus()
      await page.keyboard.press('y')
      assert.equal(await approvals(page).count(), 1, 'Y must not approve an unreviewed long command')
      await t.shot(page, 'flow-approval-long-gated')
      await page.getByRole('button', { name: /^Deny/ }).click()
      await approvals(page).waitFor({ state: 'detached' })
    },
  },
  {
    name: 'approval mirrored dismissal from another device',
    async run(t) {
      const page = await t.open({ mode: 'command' })
      await connected(page)
      const ids = []
      await t.hub('/__mock/confirm_task')
      await review(page)
      await approvals(page).waitFor()
      const id = JSON.parse(await (await fetch(`${t.env.hubUrl}/__mock/confirm_task`, { method: 'POST' })).text()).id
      await settle(300)
      assert.equal(await approvals(page).count(), 2)
      await t.hub(`/__mock/resolve_confirm?id=${id}`)
      await settle(300)
      assert.equal(await approvals(page).count(), 1)
      ids.push(id)
    },
  },
  {
    name: 'interrupt: Escape, and rapid double-send does not wedge',
    async run(t) {
      const page = await t.open({ mode: 'ambient' })
      await connected(page)
      await page.keyboard.type('first')
      await page.keyboard.press('Enter')
      await page.keyboard.press('Escape') // field closed already: interrupts the running turn
      await settle(400)
      await page.keyboard.type('second')
      await page.keyboard.press('Enter')
      await page.keyboard.press('Enter')
      await page.waitForFunction(() => /Thinking|Working|Acting|Listening|Attention/i.test(document.body.innerText), null, { timeout: 8000 })
      await page.keyboard.press('Escape')
      await page.waitForFunction(() => /Idle|Ready|Listening/i.test(document.body.innerText) || !!document.querySelector('[aria-label="Message IRIS"]') === false, null, { timeout: 8000 })
      // Still usable afterwards.
      await page.keyboard.type('third')
      assert.equal(await page.getByLabel('Message IRIS').inputValue(), 'third')
      await t.shot(page, 'flow-after-interrupt')
    },
  },
]
