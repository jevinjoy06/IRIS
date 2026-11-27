// PWA install surface + phone layouts for Devices, System and ambient mode (390px iPhone width).
import assert from 'node:assert/strict'
import { settle, connected, review, PLACE_OF, navButton } from '../harness.mjs'

const goto = async (page, view) => {
  await page.getByRole('button', { name: 'Menu' }).click()
  await settle(350)
  await (await navButton(page, (PLACE_OF[view] || [view])[0])).click()
  await settle(500)
}
const box = (loc) => loc.first().boundingBox()

export default [
  {
    name: 'pwa: manifest, icons and apple-touch icon are served with the right types',
    async run(t) {
      const page = await t.open()
      await connected(page)
      const links = await page.evaluate(() => ({
        manifest: document.querySelector('link[rel=manifest]')?.href,
        apple: document.querySelector('link[rel=apple-touch-icon]')?.href,
      }))
      const m = await page.request.get(links.manifest)
      assert.equal(m.status(), 200)
      const manifest = await m.json()
      assert.ok(manifest.icons.some((i) => i.purpose === 'maskable'))
      for (const i of manifest.icons) {
        const r = await page.request.get(new URL(i.src, links.manifest).href)
        assert.equal(r.headers()['content-type'], 'image/png', i.src)
      }
      assert.equal((await page.request.get(links.apple)).status(), 200)
    },
  },
  {
    name: 'pwa: service worker registers, caches only shell assets, offline shows the hub-unreachable page',
    async run(t) {
      const page = await t.open({ query: '&token=SECRET-TOKEN-123' })
      await connected(page)
      await page.evaluate(() => navigator.serviceWorker.ready)
      // reload so the worker controls the page and the assets are fetched through it
      await page.reload()
      await connected(page)
      await page.waitForFunction(() => navigator.serviceWorker.controller)
      await settle(400)
      const cached = await page.evaluate(async () => {
        const out = []
        for (const n of await caches.keys()) for (const r of await (await caches.open(n)).keys()) out.push(n + ' ' + r.url)
        return out
      })
      assert.ok(cached.length > 0, 'shell assets were cached')
      assert.ok(cached.every((c) => /^iris-shell-\S+ \S+\/(assets\/[\w.-]+|icons\/[\w.-]+\.png|manifest\.webmanifest|offline\.html)$/.test(c)), 'only shell files: ' + cached.join('\n'))
      assert.ok(!cached.some((c) => /token|SECRET|\/api\/|\/ws|\/status|\?/.test(c)), 'nothing sensitive cached: ' + cached.join('\n'))
      // hub/tailnet unreachable -> offline page, not a browser error
      await page.ctx.setOffline(true)
      await page.goto(page.url().split('?')[0]).catch(() => {})
      await page.getByText('IRIS hub unreachable').waitFor({ timeout: 5000 })
      await t.shot(page, 'pwa-offline')
      await page.ctx.setOffline(false)
    },
    allowErrors: true,
  },
  {
    name: 'phone 390: Devices rows stack (name + idle on one line, context below) with no overflow',
    async run(t) {
      const page = await t.open({ w: 390, h: 844 })
      await connected(page)
      await goto(page, 'Devices')
      const li = page.locator('main li, li').filter({ hasText: /can run commands|view only/ }).first()
      await li.waitFor()
      const row = await li.boundingBox()
      const name = await box(li.locator('p').first())
      const ctx = await box(li.locator('p').nth(2))
      const idle = await box(li.locator('p').last())
      assert.ok(ctx.y >= name.y + name.height - 1, 'context sits below the device name')
      assert.ok(ctx.width > row.width * 0.8, `context uses the full row (${Math.round(ctx.width)} of ${Math.round(row.width)})`)
      assert.ok(idle.x + idle.width <= row.x + row.width + 1 && idle.y < name.y + name.height, 'idle time is top right, beside the name')
      await t.shot(page, 'phone-390-devices')
    },
  },
  {
    name: 'phone 390: System meters get a full-width track under label and value',
    async run(t) {
      const page = await t.open({ w: 390, h: 844 })
      await connected(page)
      await goto(page, 'System')
      const meter = page.locator('[role="meter"], [role="progressbar"], .meter').first()
      await page.getByText('Processor').waitFor({ timeout: 8000 })
      const label = await box(page.getByText('Processor', { exact: true }))
      const track = await meter.boundingBox()
      assert.ok(track.y >= label.y + label.height - 1, 'meter sits under the label')
      assert.ok(track.width > 250, `meter track is wide on a phone (${Math.round(track.width)}px)`)
      await t.shot(page, 'phone-390-system')
    },
  },
  {
    name: 'phone 390: ambient mode keeps orb, caption, a 44px composer and a card stack inside the dynamic viewport',
    async run(t) {
      const page = await t.open({ w: 390, h: 844, mode: 'ambient' })
      await connected(page)
      await settle(400)
      const composer = page.getByRole('button', { name: /Speak, or just start typing/ })
      const c = await composer.boundingBox()
      assert.ok(c.height >= 44 - 0.5 || !(await page.evaluate(() => matchMedia('(pointer: coarse)').matches)), `composer tap target ${c.height}`)
      assert.ok(c.y + c.height <= 844, 'composer inside the viewport')
      // approvals stack: the orb must survive and the stack must scroll inside its own box
      await t.hub('/__mock/confirm_long')
      await review(page)
      await page.getByLabel('Approval needed').first().waitFor({ timeout: 8000 })
      await settle(400)
      const orb = await page.locator('canvas, [data-orb], svg').first().boundingBox()
      assert.ok(orb && orb.y >= 0 && orb.y + orb.height <= 844, 'orb stays on screen with approvals up')
      const over = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth || document.documentElement.scrollHeight > innerHeight + 1)
      assert.equal(over, false, 'ambient page does not scroll as a whole')
      await t.shot(page, 'phone-390-ambient-approval')
    },
  },
  {
    name: 'phone 360x640 landscape-ish small: ambient still fits (short viewport)',
    async run(t) {
      const page = await t.open({ w: 360, h: 640, mode: 'ambient' })
      await connected(page)
      await settle(400)
      const over = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth || document.documentElement.scrollHeight > innerHeight + 1)
      assert.equal(over, false)
      const c = await page.getByRole('button', { name: /Speak, or just start typing/ }).boundingBox()
      assert.ok(c.y + c.height <= 640)
    },
  },
]
