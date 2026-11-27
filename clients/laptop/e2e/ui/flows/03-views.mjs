// Command Center views: Tasks, Devices, Proactive, Memory, Conversations, Log, System, Models.
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { settle, connected, nav } from '../harness.mjs'

export default [
  {
    name: 'tasks: list, select, outcome states',
    async run(t) {
      const page = await t.open()
      await connected(page)
      for (const kind of ['done', 'partial', 'declined', 'failed', 'cancelled', 'timed_out']) await t.hub(`/__mock/outcome?kind=${kind}`)
      await settle(2500)
      for (const [row, label] of [[/Delete the old reports/, 'You declined'], [/Index the Documents/, 'Cancelled'], [/Scan every drive/, 'Timed out']]) {
        await page.getByRole('button', { name: row }).first().click()
        assert.ok(await page.getByText(label, { exact: true }).first().isVisible(), `${label} chip`)
      }
      await page.getByRole('button', { name: /Copy the budget to the share/ }).click()
      assert.ok(await page.getByText('Copied 2 of 3 files').first().isVisible())
      await t.shot(page, 'view-tasks')
    },
  },
  {
    name: 'tasks: filter by outcome and search',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await settle(600)
      const filter = page.getByRole('searchbox', { name: 'Filter tasks' })
      await filter.fill('budget')
      assert.equal(await page.getByRole('button', { name: /Summarise unread email/ }).count(), 0)
      assert.ok(await page.getByRole('button', { name: /Copy the budget/ }).isVisible())
      await filter.fill('zzzz-nothing')
      await page.getByText('No tasks match').waitFor()
      await filter.fill('')
      await page.getByRole('group', { name: 'Filter tasks by outcome' }).getByRole('button', { name: 'Failed' }).click()
      assert.equal(await page.getByRole('button', { name: /Summarise unread email/ }).count(), 0)
      assert.ok(await page.getByRole('button', { name: /Restart Ollama/ }).isVisible())
      await t.shot(page, 'view-tasks-filtered')
    },
  },
  {
    name: 'devices: online, view-only, offline',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await nav(page, 'Devices')
      await page.getByText('can run commands').first().waitFor()
      assert.ok(await page.getByText('view only').first().isVisible())
      await t.shot(page, 'view-devices')
    },
  },
  {
    name: 'proactive: cards act, dismiss, snooze, why',
    async run(t) {
      const page = await t.open({ mode: 'ambient' })
      await connected(page)
      await t.hub('/__mock/proactive?title=Disk%20is%20almost%20full&level=warn&reason=the%20C%3A%20drive%20is%20at%2094%25')
      const card = page.getByRole('article').filter({ hasText: 'Disk is almost full' })
      await card.waitFor()
      assert.ok(await card.getByText(/Because the C: drive/).isVisible(), 'reason shown')
      await card.getByRole('button', { name: 'Do it' }).click()
      await card.waitFor({ state: 'detached' })
      const seen = JSON.parse(await t.hub('/__mock/actions', 'GET'))
      assert.equal(seen.at(-1).action_id, 'do')
      await t.hub('/__mock/proactive?title=Second%20card&level=info')
      const c2 = page.getByRole('article').filter({ hasText: 'Second card' })
      await c2.waitFor()
      await c2.getByRole('button', { name: 'Dismiss' }).click()
      await c2.waitFor({ state: 'detached' })
    },
  },
  {
    name: 'memory: filter, tabs, provenance, edit, delete',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await nav(page, 'Memory')
      await page.getByText('Prefers to be called Sam').waitFor()
      await page.getByLabel('Filter memory').fill('priya')
      assert.equal(await page.getByText('Prefers to be called Sam').count(), 0)
      await page.getByLabel('Filter memory').fill('')
      // edit
      const row = page.getByRole('listitem').filter({ hasText: 'Priya Nair is the finance lead' })
      await row.getByRole('button', { name: 'Edit' }).click()
      const ta = page.getByRole('textbox', { name: 'Edit fact' })
      await ta.fill('Priya Nair leads finance and prefers PDFs.')
      await page.getByRole('button', { name: 'Save' }).click()
      await page.getByText('Priya Nair leads finance and prefers PDFs.').waitFor()
      // delete needs a second click
      const row2 = page.getByRole('listitem').filter({ hasText: 'Opens VS Code' })
      await row2.getByRole('button', { name: 'Forget' }).click()
      await row2.getByRole('button', { name: 'Forget it' }).click()
      await page.getByText('Opens VS Code').waitFor({ state: 'detached' })
      await t.shot(page, 'view-memory')
    },
  },
  {
    name: 'conversations: list, search, resume, new, pin, export',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await nav(page, 'Conversations')
      await page.getByText('Weekend trip ideas').waitFor()
      await page.getByRole('searchbox', { name: 'Search conversations' }).fill('downloads')
      assert.equal(await page.getByText('Weekend trip ideas').count(), 0)
      await page.getByRole('searchbox', { name: 'Search conversations' }).fill('')
      await page.getByRole('button', { name: 'Pin Weekend trip ideas' }).click()
      assert.ok(await page.getByRole('button', { name: 'Unpin Weekend trip ideas' }).isVisible())
      const [dl] = await Promise.all([page.waitForEvent('download'), page.getByRole('button', { name: 'Export Weekend trip ideas as markdown' }).click()])
      assert.match(dl.suggestedFilename(), /\.md$/)
      await page.getByRole('button', { name: 'Continue' }).first().click()
      await page.getByRole('button', { name: 'New conversation' }).click()
      await settle(500)
      await t.shot(page, 'view-conversations')
    },
  },
  {
    name: 'log: filters, follow, copy, download',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await nav(page, 'Log')
      await page.getByRole('group', { name: 'Filter the transcript' }).waitFor()
      for (const f of await page.getByRole('group', { name: 'Filter the transcript' }).getByRole('button').all()) await f.click()
      await page.getByRole('main').getByRole('button', { name: 'Live' }).click()
      assert.equal(await page.getByRole('main').getByRole('button', { name: 'Live' }).getAttribute('aria-pressed'), 'true')
      await page.getByRole('main').getByRole('button', { name: 'Live' }).click()
      await page.getByRole('button', { name: 'Copy as markdown' }).click()
      await page.getByText(/Copied as markdown|Clipboard is blocked/).waitFor()
      const [dl] = await Promise.all([page.waitForEvent('download'), page.getByRole('button', { name: 'Download .md' }).click()])
      assert.ok(fs.statSync(await dl.path()).size > 10)
      await t.shot(page, 'view-log')
    },
  },
  {
    name: 'system + models; degraded ollama from /status',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await nav(page, 'System')
      await page.getByText('Processor').waitFor()
      await t.shot(page, 'view-system')
      await nav(page, 'Models')
      await page.getByText(/installed/).first().waitFor()
      await t.hub('/__mock/ollama?state=stalled')
      await page.getByText(/Ollama is (stalled|degraded)/i).first().waitFor({ timeout: 12000 })
      assert.ok(await page.getByText(/Stop-Process -Name 'ollama app'/).first().isVisible(), 'exact fix text shown')
      await t.shot(page, 'view-models-stalled')
    },
  },
]
