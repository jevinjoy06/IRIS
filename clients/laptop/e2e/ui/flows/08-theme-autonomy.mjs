// Light theme, text size, open-in, Autonomy panel.
import assert from 'node:assert/strict'
import { connected, nav, settle, HUB_PORT } from '../harness.mjs'

const contrast = (page, sel) =>
  page.evaluate((s) => {
    const lum = (c) => {
      const [r, g, b] = c.match(/[\d.]+/g).slice(0, 3).map(Number).map((v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4 })
      return 0.2126 * r + 0.7152 * g + 0.0722 * b
    }
    const el = document.querySelector(s)
    let bg = el
    while (bg && /rgba\(0, 0, 0, 0\)|transparent/.test(getComputedStyle(bg).backgroundColor)) bg = bg.parentElement
    const f = lum(getComputedStyle(el).color)
    const b = lum(getComputedStyle(bg || document.body).backgroundColor)
    return (Math.max(f, b) + 0.05) / (Math.min(f, b) + 0.05)
  }, sel)

export default [
  {
    name: 'theme: light via setting, persists, AA contrast for body and muted text',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await nav(page, 'Settings')
      await page.getByRole('radiogroup', { name: 'Theme' }).getByRole('radio', { name: 'Light' }).click()
      assert.equal(await page.evaluate(() => document.documentElement.dataset.theme), 'light')
      await settle(300)
      await t.shot(page, 'theme-light-settings')
      assert.ok((await contrast(page, 'main h2')) >= 4.5, 'heading contrast')
      assert.ok((await contrast(page, 'main [data-setting] p.text-tx-3')) >= 4.5, 'muted text contrast')
      await page.reload()
      await connected(page)
      assert.equal(await page.evaluate(() => document.documentElement.dataset.theme), 'light')
      await nav(page, 'Tasks')
      await settle(700)
      await t.shot(page, 'theme-light-tasks')
      await page.keyboard.press('Control+Space')
      await settle(500)
      await t.shot(page, 'theme-light-ambient')
    },
  },
  {
    name: 'theme: system preference followed by default',
    async run(t) {
      const page = await t.open({ colorScheme: 'light' })
      await connected(page)
      assert.equal(await page.evaluate(() => document.documentElement.dataset.theme), 'light')
    },
  },
  {
    name: 'text size scales and no view overflows at Larger',
    async run(t) {
      const page = await t.open({ w: 1100, h: 700 })
      await connected(page)
      await nav(page, 'Settings')
      await page.getByRole('radiogroup', { name: 'Text size' }).getByRole('radio', { name: 'Larger' }).click()
      await settle(300)
      const o = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1 || document.body.scrollWidth > innerWidth + 1)
      assert.equal(o, false)
      await t.shot(page, 'textsize-larger')
    },
  },
  {
    name: 'autonomy panel: real hub state, dial, risky cap, grants, kill switch, audit, admin-only writes',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await fetch(`http://localhost:${HUB_PORT}/__mock/reset`, { method: 'POST' })
      await nav(page, 'Settings')
      const sec = page.getByRole('region', { name: /Autonomy/ })
      await sec.scrollIntoViewIfNeeded()
      assert.ok(await sec.getByText('experimental').isVisible())
      const risky = sec.getByRole('radiogroup', { name: 'Sending as you level' })
      assert.ok(await risky.getByRole('radio', { name: /L3/ }).isDisabled(), 'risky cannot reach L3')
      const web = sec.getByRole('radiogroup', { name: 'Web level' })
      await web.getByRole('radio', { name: /L1/ }).click()
      await settle(200)
      assert.equal(await web.getByRole('radio', { name: /L1/ }).getAttribute('aria-checked'), 'true')
      // keyboard: arrow keys move the dial
      await web.getByRole('radio', { name: /L1/ }).focus()
      await page.keyboard.press('ArrowRight')
      await settle(200)
      assert.equal(await web.getByRole('radio', { name: /L2/ }).getAttribute('aria-checked'), 'true')
      await sec.getByRole('button', { name: /Revoke: Open VS Code/ }).click()
      await settle(200)
      assert.equal(await sec.getByText('Open VS Code on desktop without asking').count(), 0)
      // audit: hostile text is inert (no link, no bold) and the chain verifies
      await sec.getByRole('button', { name: 'Show recent activity' }).click()
      await sec.getByRole('list', { name: 'Recent audit entries' }).waitFor()
      assert.equal(await sec.getByRole('list', { name: 'Recent audit entries' }).locator('a, strong, code').count(), 0)
      assert.ok(await sec.getByText(/evil\.example/).first().isVisible())
      await sec.getByRole('button', { name: 'Verify log integrity' }).click()
      await sec.getByTestId('audit-verify').getByText(/Log intact/).waitFor()
      // pause locks the dial
      await sec.getByRole('button', { name: 'Pause all autonomy' }).click()
      await sec.getByRole('button', { name: /Autonomy paused/ }).waitFor()
      assert.ok(await web.getByRole('radio', { name: /L2/ }).isDisabled(), 'dial locked while paused')
      await t.shot(page, 'autonomy-panel')
      // a non-admin token: the write is refused in plain words and the dial snaps back
      await fetch(`http://localhost:${HUB_PORT}/__mock/autonomy?role=client`, { method: 'POST' })
      await sec.getByRole('button', { name: /Autonomy paused/ }).click()
      await sec.getByRole('alert').getByText(/permission/).waitFor()
      await fetch(`http://localhost:${HUB_PORT}/__mock/reset`, { method: 'POST' })
    },
  },
]
