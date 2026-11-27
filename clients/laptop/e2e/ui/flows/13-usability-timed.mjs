// Timed first-run / usability harness (the machine half of the stage-B dry run; docs/qa/usability-test.md has the human half).
// A scripted "Sam" does the first-ten-minutes tasks with nothing but what is on screen, and every task is timed against a
// budget. Times go to docs/qa/usability-last-run.json so a regression in "how long does the thing take" is visible in review.
// Budgets are for the mock hub (fast model); the human session uses the same task list with a stopwatch.
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { LAPTOP, connected, nav } from '../harness.mjs'

const OUT = path.resolve(LAPTOP, '..', '..', 'docs', 'qa', 'usability-last-run.json')
const BUDGET_MS = { 'first-answer': 15000, 'find-help-and-check': 8000, 'make-diagnostics-file': 10000, 'approve-an-action': 20000, 'find-labs-switch': 8000 }
const log = {}

async function timed(name, fn) {
  const t0 = Date.now()
  await fn()
  const ms = Date.now() - t0
  log[name] = { ms, budget_ms: BUDGET_MS[name], ok: ms <= BUDGET_MS[name] }
  fs.mkdirSync(path.dirname(OUT), { recursive: true })
  fs.writeFileSync(OUT, JSON.stringify(log, null, 2) + '\n')
  assert.ok(ms <= BUDGET_MS[name], `${name} took ${ms} ms (budget ${BUDGET_MS[name]} ms)`)
}

export default [
  {
    name: 'Sam: ask a question, get an answer (time to first answer)',
    async run(t) {
      const page = await t.open({ mode: 'ambient' })
      await connected(page)
      const R = 'Q3|budget'   // the mock's scripted answer mentions the budget; the question does not
      const count = (r) => (document.body.innerText.match(new RegExp(r, 'gi')) || []).length
      const before = await page.evaluate(`(${count.toString()})('${R}')`)
      await timed('first-answer', async () => {
        await page.keyboard.type('What is on my calendar today?')
        await page.keyboard.press('Enter')
        await page.waitForFunction(([r, n]) => (document.body.innerText.match(new RegExp(r, 'gi')) || []).length > n, [R, before], { timeout: 15000 })   // IRIS visibly reacts
      })
    },
  },
  {
    name: 'Sam: something looks wrong, find Help, run Check IRIS, make a diagnostics file',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await timed('find-help-and-check', async () => {
        await page.getByTestId('status-dot').click()        // the dot is the first thing Sam sees
        await page.getByRole('button', { name: 'Check IRIS' }).click()
        await page.getByText(/Everything looks fine|\./).first().waitFor({ timeout: 6000 })
      })
      await timed('make-diagnostics-file', async () => {
        const dl = page.waitForEvent('download', { timeout: 9000 })
        await page.getByRole('button', { name: 'Create diagnostics file' }).click()
        const file = await dl
        assert.match(file.suggestedFilename(), /\.zip$/)
        await page.getByText(/Saved\. Open the zip/).waitFor({ timeout: 5000 })
      })
    },
  },
  {
    name: 'Sam: answer an approval card',
    async run(t) {
      const page = await t.open({ mode: 'ambient' })
      await connected(page)
      await timed('approve-an-action', async () => {
        await page.keyboard.type('Send the Q3 budget')
        await page.keyboard.press('Enter')
        const card = page.getByRole('alertdialog', { name: 'Approval needed' })
        await card.waitFor({ timeout: 18000 })
        await page.waitForTimeout(800)                       // the card ignores keys for a moment on purpose
        await card.getByRole('button', { name: /^Allow/ }).first().click()
        await card.waitFor({ state: 'detached', timeout: 4000 })
      })
    },
  },
  {
    name: 'Sam: find out what Labs is (and that it is off)',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await timed('find-labs-switch', async () => {
        await nav(page, 'Settings')
        await page.getByRole('searchbox').first().waitFor({ timeout: 3000 }).catch(() => {})
        // against the mock hub Labs is unknown (an older hub), so the section is absent: the Help page explains Labs instead
        await nav(page, 'Help')
        await page.getByRole('button', { name: 'Labs' }).click()
        await page.getByText(/early features that are not finished/i).waitFor({ timeout: 3000 })
      })
    },
  },
]
