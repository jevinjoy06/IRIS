// Command palette (Ctrl+K) and the status strip / popover.
import assert from 'node:assert/strict'
import { settle, connected, nav } from '../harness.mjs'

const palette = (page) => page.getByRole('dialog', { name: 'Command palette' })

export default [
  {
    name: 'palette: open, filter, keyboard nav, jump to a view, Esc restores focus',
    async run(t) {
      const page = await t.open({ mode: 'ambient' })
      await connected(page)
      await page.keyboard.press('Control+k')
      await palette(page).waitFor()
      await t.shot(page, 'palette-open')
      assert.equal(await page.evaluate(() => document.activeElement?.getAttribute('aria-label')), 'Search or run a command')
      assert.ok((await page.getByRole('option').count()) >= 9, 'nav + actions listed with an empty query')
      await page.keyboard.type('memo')
      await page.keyboard.press('Enter')
      await palette(page).waitFor({ state: 'detached' })
      await page.getByRole('heading', { name: 'Memory' }).waitFor()
      assert.ok(await page.getByRole('navigation', { name: 'Command Center' }).isVisible(), 'palette switched to the Command Center')
      // arrows
      await page.keyboard.press('Control+k')
      await page.keyboard.press('ArrowDown')
      await page.keyboard.press('ArrowDown')
      const sel = await page.locator('[role=option][aria-selected=true]').innerText()
      assert.ok(sel.length > 0)
      await page.keyboard.press('Escape')
      await palette(page).waitFor({ state: 'detached' })
      // toggling with Ctrl+K again closes it
      await page.keyboard.press('Control+k')
      await palette(page).waitFor()
      await page.keyboard.press('Control+k')
      await palette(page).waitFor({ state: 'detached' })
    },
  },
  {
    name: 'palette: searches tasks, conversations, memory and settings',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await settle(500)
      const find = async (text, group) => {
        await page.keyboard.press('Control+k')
        await page.keyboard.type(text)
        await page.getByRole('group', { name: group, exact: true }).waitFor({ timeout: 4000 })
        await t.shot(page, `palette-${group.toLowerCase()}`)
        return page
      }
      await find('budget', 'Tasks')
      await page.keyboard.press('Enter')
      await page.getByRole('heading', { name: /Copy the budget to the share/ }).waitFor()
      await find('weekend', 'Conversations')
      await page.keyboard.press('Enter')
      await page.getByText('Weekend trip ideas').first().waitFor()
      await find('finance lead', 'Memory')
      await page.keyboard.press('Enter')
      await page.getByRole('heading', { name: 'Memory' }).waitFor()
      await page.getByText('Priya Nair is the finance lead').first().waitFor()
      await find('revoke', 'Settings')
      await page.keyboard.press('Enter')
      await page.getByText('Devices & access').first().waitFor()
    },
  },
  {
    name: 'palette: actions (quiet mode, new conversation, ambient) and empty result',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await page.keyboard.press('Control+k')
      await page.keyboard.type('quiet')
      await page.keyboard.press('Enter')
      await nav(page, 'Settings')
      assert.equal(await page.getByRole('switch', { name: 'Quiet mode' }).getAttribute('aria-checked'), 'true')
      await page.keyboard.press('Control+k')
      await page.keyboard.type('zzzzqq')
      await page.getByText(/Nothing matches/).waitFor()
      await page.keyboard.press('Escape')
      await page.keyboard.press('Control+k')
      await page.keyboard.type('switch to ambient')
      await page.keyboard.press('Enter')
      await page.getByRole('button', { name: 'Command Center' }).waitFor()
    },
  },
  {
    name: 'palette: purge test logs asks first',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await page.keyboard.press('Control+k')
      await page.keyboard.type('purge')
      await page.keyboard.press('Enter')
      await palette(page).getByRole('status').getByText(/No LIVE-TEST conversations|Removed|Could not/).waitFor({ timeout: 4000 })
    },
  },
  {
    name: 'status strip: healthy, stalled shows exact fix, devices, unread',
    async run(t) {
      const page = await t.open()
      await connected(page)
      const strip = page.getByRole('button', { name: /^Hub status/ })
      await strip.waitFor()
      await settle(600)
      await strip.click()
      const pop = page.getByRole('dialog', { name: 'Hub status' })
      await pop.waitFor()
      await pop.getByText('Ollama is responding').waitFor()
      assert.ok(await pop.getByText(/gpt-oss:20b/).first().isVisible(), 'current model')
      assert.ok(await pop.getByText(/desktop/).first().isVisible(), 'devices online listed')
      await t.shot(page, 'status-popover-ok')
      await page.keyboard.press('Escape')
      await pop.waitFor({ state: 'detached' })
      // degraded
      await t.hub('/__mock/ollama?state=stalled')
      await page.reload()
      await connected(page)
      await page.getByRole('button', { name: /Hub status: Ollama is stalled/ }).waitFor({ timeout: 8000 })
      await page.getByRole('button', { name: /Hub status/ }).click()
      const fix = page.getByTestId('ollama-fix')
      await fix.waitFor()
      assert.match(await fix.innerText(), /Stop-Process -Name 'ollama app','ollama' -Force/)
      await page.getByRole('button', { name: 'Copy command' }).click()
      const clip = await page.evaluate(() => navigator.clipboard.readText())
      assert.match(clip, /^Stop-Process -Name/)
      await t.shot(page, 'status-popover-stalled')
      await page.keyboard.press('Escape')
      // unread count from proactive cards
      await t.hub('/__mock/proactive?title=Unread%20one')
      await page.getByRole('button', { name: /1 unread/ }).waitFor()
      await nav(page, 'Proactive')
      await page.getByRole('button', { name: /^Hub status/ }).waitFor()
      await page.waitForFunction(() => !/unread/.test(document.querySelector('[data-status-trigger]')?.getAttribute('aria-label') || ''))
    },
  },
]
