// Phone-width layout (iPhone/iPad PWA over Tailscale): drawer nav, bottom composer, no overflow, 16px fields.
import assert from 'node:assert/strict'
import { settle, connected, PLACE_OF, navButton } from '../harness.mjs'

const VIEWS = ['Tasks', 'Conversations', 'Devices', 'Proactive', 'Memory', 'System', 'Models', 'Log', 'Settings']
// r7: the drawer lists places; an old view name maps to its place (and tab, which is clicked on the page afterwards).
const placeName = (v) => (PLACE_OF[v] || [v])[0]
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

const open = async (page) => {
  await page.getByRole('button', { name: 'Menu' }).click()
  await settle(350)
}

export default [
  {
    name: 'phone 390x844: drawer nav, bottom composer, no horizontal overflow',
    async run(t) {
      const page = await t.open({ w: 390, h: 844 })
      await connected(page)
      const menu = page.getByRole('button', { name: 'Menu' })
      assert.equal(await menu.getAttribute('aria-expanded'), 'false')
      assert.equal(await page.locator('#cc-nav').isVisible(), false, 'drawer hidden by default')
      // composer is reachable without opening the drawer
      await page.getByRole('button', { name: /Speak, or just start typing/ }).waitFor()
      for (const v of VIEWS) {
        await open(page)
        assert.equal(await menu.getAttribute('aria-expanded'), 'true')
        await (await navButton(page, placeName(v))).click()
        await settle(350)
        assert.equal(await page.locator('#cc-nav').isVisible(), false, `${v}: drawer closes after choosing`)
        const o = await overflow(page)
        assert.deepEqual(o, [], `${v} overflows at 390: ${o.join(', ')}`)
      }
      await t.shot(page, 'mobile-390-settings')
      // scrim and Esc both close the drawer
      await open(page)
      await page.keyboard.press('Escape')
      await settle(350)
      assert.equal(await page.locator('#cc-nav').isVisible(), false, 'Esc closes drawer')
      await open(page)
      await page.mouse.click(380, 400)
      await settle(350)
      assert.equal(await page.locator('#cc-nav').isVisible(), false, 'scrim click closes drawer')
    },
  },
  {
    name: 'phone: typing opens a 16px message box (no iOS zoom); widening restores the sidebar',
    async run(t) {
      const page = await t.open({ w: 390, h: 844 })
      await connected(page)
      await page.keyboard.press('/')
      const ta = page.getByRole('textbox', { name: 'Message IRIS' })
      await ta.waitFor()
      assert.equal(await ta.evaluate((el) => parseFloat(getComputedStyle(el).fontSize)) >= 16 || (await page.evaluate(() => !matchMedia('(pointer: coarse)').matches)), true)
      await page.setViewportSize({ width: 1100, height: 800 })
      await settle(350)
      assert.equal(await page.locator('#cc-nav').isVisible(), true, 'sidebar visible on desktop widths')
      assert.equal(await page.getByRole('button', { name: 'Menu' }).isVisible(), false, 'menu button hidden on desktop')
      assert.equal(await page.getByRole('textbox', { name: 'Message IRIS' }).count() <= 1, true, 'one composer only')
    },
  },
  {
    name: 'phone: huge counts and hostile text stay inside their boxes',
    async run(t) {
      const page = await t.open({ w: 360, h: 740 })
      await connected(page)
      await t.hub('/__mock/big?n=500')
      await t.hub('/__mock/proactive?level=info&title=' + encodeURIComponent('أطول عنوان ' + 'x'.repeat(120)) + '&reason=' + encodeURIComponent('日本語のとても長い理由 '.repeat(10)))
      await settle(600)
      await open(page)
      await page.getByRole('navigation', { name: 'Command Center' }).getByRole('button', { name: /^Today/ }).click()
      await page.getByRole('tab', { name: /^What IRIS noticed/ }).click()
      await settle(500)
      const o = await overflow(page)
      assert.deepEqual(o, [], `hostile proactive overflows at 360: ${o.join(', ')}`)
      await open(page)
      const badge = await page.locator('#cc-nav nav span.tnum').allInnerTexts()
      assert.ok(badge.every((b) => b.length <= 3), `badges capped: ${badge.join(',')}`)
    },
  },
]
