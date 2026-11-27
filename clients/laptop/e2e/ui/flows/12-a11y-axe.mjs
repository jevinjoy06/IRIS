// V1-35: accessibility audit. axe-core on the wizard, Today, Tasks, Settings, Help, Health and the approval card, plus a
// keyboard-only pass over the approval card (the safety surface). Fails on any serious or critical finding.
// Every run writes docs/qa/a11y-last-run.json (all findings, any impact) so the report can be updated from facts.
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { createRequire } from 'node:module'
import { pathToFileURL } from 'node:url'
import { LAPTOP, settle, connected, nav } from '../harness.mjs'

const require = createRequire(import.meta.url)
const AXE_SRC = fs.readFileSync(require.resolve('axe-core/axe.min.js'), 'utf8')   // evaluated over CDP: the app's CSP blocks script tags
const OUT = path.resolve(LAPTOP, '..', '..', 'docs', 'qa', 'a11y-last-run.json')
const results = {}

async function audit(page, name) {
  if (!(await page.evaluate(() => Boolean(window.axe)))) await page.evaluate(AXE_SRC)
  const r = await page.evaluate(async () => {
    const res = await window.axe.run(document, { resultTypes: ['violations'] })
    return res.violations.map((v) => ({ id: v.id, impact: v.impact, help: v.help, nodes: v.nodes.slice(0, 4).map((n) => n.target.join(' ')) }))
  })
  results[name] = r
  fs.mkdirSync(path.dirname(OUT), { recursive: true })
  fs.writeFileSync(OUT, JSON.stringify(results, null, 2) + '\n')
  const bad = r.filter((v) => v.impact === 'serious' || v.impact === 'critical')
  return bad.map((v) => `${name} ${v.id}: ${v.nodes.join(' | ')}`)
}

const VIEWS = ['Today', 'Tasks', 'Settings', 'Help', 'Health']

export default [
  {
    name: 'axe: Command Center views have no serious or critical findings',
    async run(t) {
      const page = await t.open({ w: 1280, h: 800 })
      await connected(page)
      const bad = []
      for (const v of VIEWS) {
        await nav(page, v)
        await settle(500)
        bad.push(...(await audit(page, `view:${v}`)))
      }
      assert.deepEqual(bad, [], 'serious/critical accessibility findings')
    },
  },
  {
    name: 'axe: the status dot says its state in words and opens Help',
    async run(t) {
      const page = await t.open({ w: 1280, h: 800 })
      await connected(page)
      const dot = page.getByTestId('status-dot')
      await dot.waitFor()
      assert.match(await dot.getAttribute('aria-label'), /IRIS status: (All good|Needs attention|Problem|Not connected)/)
      assert.ok((await dot.innerText()).trim().length > 2, 'the state is a word, not only a colour')
      await dot.click()
      assert.ok(await page.getByRole('button', { name: 'Check IRIS' }).isVisible())
    },
  },
  {
    name: 'axe + keyboard: approval card is announced, focused and fully operable without a mouse',
    async run(t) {
      const page = await t.open({ mode: 'ambient' })
      await connected(page)
      await page.keyboard.type('Send the Q3 budget')
      await page.keyboard.press('Enter')
      const card = page.getByRole('alertdialog', { name: 'Approval needed' })
      await card.waitFor({ timeout: 20000 })
      assert.equal(await page.evaluate(() => document.activeElement?.getAttribute('aria-label')), 'Approval needed', 'focus moves to the card')
      assert.deepEqual(await audit(page, 'approval-card'), [])
      // every button reachable by Tab with a visible focus ring
      const seen = []
      for (let i = 0; i < 6; i++) {
        await page.keyboard.press('Tab')
        const d = await page.evaluate(() => {
          const el = document.activeElement
          const cs = getComputedStyle(el)
          return { name: (el.getAttribute('aria-label') || el.innerText || '').trim().slice(0, 30), inCard: Boolean(el.closest('[role="alertdialog"]')), ring: cs.outlineStyle !== 'none' && parseFloat(cs.outlineWidth) >= 2 }
        })
        if (d.inCard) {
          assert.ok(d.ring, `focus ring missing on "${d.name}"`)
          seen.push(d.name)
        }
      }
      assert.ok(seen.some((n) => /^(Allow|Go ahead|Send it|Run it|Delete it|Move them|Save it)/i.test(n)) && seen.some((n) => /^Deny/i.test(n)), `Allow and Deny reachable by Tab: ${seen.join('|')}`)
      // and the keyboard shortcut path answers it
      await settle(800)
      await card.focus()
      await page.keyboard.press('n')
      await card.waitFor({ state: 'detached', timeout: 4000 })
    },
  },
  {
    name: 'axe: first-run wizard',
    allowErrors: true,
    async run(t) {
      const page = await t.open({ w: 900, h: 700 })
      await page.addInitScript(() => {
        const noop = async () => ({ version: '1.0.0', ok: true })
        window.onboard = new Proxy({}, { get: () => noop })
      })
      await page.goto(pathToFileURL(path.join(LAPTOP, 'electron', 'onboarding.html')).href)
      await settle(600)
      assert.deepEqual(await audit(page, 'wizard:welcome'), [])
    },
  },
]
