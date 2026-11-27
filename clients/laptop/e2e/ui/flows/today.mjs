// Today view: sections render, one timed-out source blanks only itself, headings are navigable.
import assert from 'node:assert/strict'
import { settle, connected, nav } from '../harness.mjs'

export default [
  {
    name: 'today: sections from every source',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await nav(page, 'Today')
      await page.getByRole('heading', { name: 'Schedule' }).waitFor()
      assert.ok(await page.getByText('Organic chemistry lecture').isVisible())
      assert.ok(await page.getByText('Lab report 4').isVisible())
      assert.ok(await page.getByText('Leave for class').isVisible())
      assert.ok(await page.getByText('Buy a lab notebook').isVisible())
      await t.shot(page, 'view-today')
    },
  },
  {
    name: 'today: one slow source does not hide the rest',
    async run(t) {
      await t.hub('/__mock/today?broken=calendar&status=timeout')
      const page = await t.open()
      await connected(page)
      await nav(page, 'Today')
      await page.getByText('Took too long to load').waitFor()
      assert.ok(await page.getByText('Lab report 4').isVisible(), 'other sections still shown')
      assert.ok(await page.getByText('Some sections could not load').isVisible())
      await t.hub('/__mock/today')
      await settle(200)
    },
  },
]
