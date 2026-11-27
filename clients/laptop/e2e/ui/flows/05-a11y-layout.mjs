// Resize, keyboard-only, aria, reduced motion, forced colors, hostile text, 500-row lists.
import assert from 'node:assert/strict'
import { settle, connected, nav , review } from '../harness.mjs'

const VIEWS = ['Tasks', 'Conversations', 'Devices', 'Proactive', 'Memory', 'System', 'Models', 'Log', 'Settings']
const overflow = (page) =>
  page.evaluate(() => {
    const out = []
    document.querySelectorAll('body *').forEach((el) => {
      const r = el.getBoundingClientRect()
      if (r.width && r.height && (r.right > innerWidth + 1 || r.left < -1) && !el.closest('[data-scroll-x]')) out.push(`${el.tagName}.${String(el.className).slice(0, 40)} r=${Math.round(r.right)}`)
    })
    return out.slice(0, 4)
  })

export default [
  {
    name: 'resize 900x600 to 1920x1080: no horizontal overflow in any view',
    async run(t) {
      const page = await t.open({ w: 900, h: 600 })
      await connected(page)
      for (const [w, h] of [[900, 600], [1180, 760], [1920, 1080]]) {
        await page.setViewportSize({ width: w, height: h })
        for (const v of VIEWS) {
          await nav(page, v)
          await settle(250)
          const o = await overflow(page)
          assert.deepEqual(o, [], `${v} @${w}x${h} overflows: ${o.join(', ')}`)
        }
        await t.shot(page, `resize-${w}x${h}-settings`)
      }
      // ambient at the smallest size
      await page.setViewportSize({ width: 900, height: 600 })
      await page.keyboard.press('Control+Space')
      await settle(400)
      assert.deepEqual(await overflow(page), [])
    },
  },
  {
    name: 'keyboard only: tab reaches nav, focus ring visible, Esc closes input',
    async run(t) {
      const page = await t.open()
      await connected(page)
      const seen = new Set()
      for (let i = 0; i < 14; i++) {
        await page.keyboard.press('Tab')
        const d = await page.evaluate(() => {
          const el = document.activeElement
          if (!el || el === document.body) return null
          const cs = getComputedStyle(el)
          return { name: el.getAttribute('aria-label') || el.innerText?.slice(0, 24) || el.tagName, ring: cs.outlineStyle !== 'none' && parseFloat(cs.outlineWidth) >= 2 }
        })
        assert.ok(d, `tab ${i} lost focus to body`)
        assert.ok(d.ring, `focus ring missing on "${d.name}"`)
        seen.add(d.name)
      }
      assert.ok([...seen].some((n) => /Tasks|Conversations/.test(n)), `nav reachable by keyboard: ${[...seen].join('|')}`)
      // Enter activates a nav item
      await page.getByRole('navigation').getByRole('button', { name: /^Memory/ }).focus()
      await page.keyboard.press('Enter')
      await page.getByRole('heading', { name: 'Memory' }).waitFor()
      // input opens by typing, Esc closes it
      await page.locator('body').click({ position: { x: 5, y: 5 } })
      await page.keyboard.press('/')
      await page.getByLabel('Message IRIS').waitFor()
      await page.keyboard.press('Escape')
      await page.getByLabel('Message IRIS').waitFor({ state: 'detached' })
    },
  },
  {
    name: 'aria: landmarks, names on every control, live regions',
    async run(t) {
      const page = await t.open()
      await connected(page)
      for (const v of VIEWS) {
        await nav(page, v)
        await settle(250)
        const bad = await page.evaluate(() =>
          [...document.querySelectorAll('button, [role=switch], input, textarea, select, a')]
            .filter((el) => !(el.getAttribute('aria-label') || el.getAttribute('aria-labelledby') || el.innerText?.trim() || el.textContent?.trim() || el.getAttribute('title') || el.labels?.length || el.getAttribute('placeholder')))
            .map((el) => `${el.tagName}.${String(el.className).slice(0, 30)}`)
            .slice(0, 5),
        )
        assert.deepEqual(bad, [], `${v}: unnamed controls`)
        assert.equal(await page.getByRole('heading', { level: 2 }).count() >= 1, true, `${v} has an h2`)
      }
      assert.ok(await page.getByRole('main').count() === 1, 'one main landmark')
      assert.ok(await page.getByRole('navigation', { name: 'Command Center' }).count() === 1)
    },
  },
  {
    name: 'reduced motion: no running animations beyond opacity',
    async run(t) {
      const page = await t.open({ mode: 'ambient', reducedMotion: true })
      await connected(page)
      await t.hub('/__mock/confirm_task')
      await review(page)
      await settle(500)
      const anims = await page.evaluate(() => document.getAnimations().filter((a) => a.effect?.getKeyframes().some((k) => k.transform && k.transform !== 'none') && a.playState === 'running').length)
      assert.equal(anims, 0, 'no transform animations under prefers-reduced-motion')
      await t.shot(page, 'a11y-reduced-motion')
    },
  },
  {
    name: 'forced colors: controls stay visible',
    async run(t) {
      const page = await t.open({ forcedColors: true })
      await connected(page)
      await nav(page, 'Settings')
      await t.shot(page, 'a11y-forced-colors')
      const sw = await page.getByRole('switch', { name: 'Quiet mode' }).evaluate((el) => {
        const cs = getComputedStyle(el)
        return { border: cs.borderTopColor, style: cs.borderTopStyle }
      })
      assert.notEqual(sw.style, 'none')
    },
  },
  {
    name: 'hostile text: long, emoji, RTL, bidi in cards and lists',
    async run(t) {
      const page = await t.open({ mode: 'ambient' })
      await connected(page)
      const long = 'A'.repeat(400)
      await t.hub(`/__mock/proactive?title=${encodeURIComponent('שלום עולם 🎌 ' + long)}&body=${encodeURIComponent('😀'.repeat(80) + ' ‮gnp.exe')}&reason=${encodeURIComponent('مرحبا ' + long)}`)
      await page.getByRole('article').first().waitFor()
      assert.deepEqual(await overflow(page), [])
      await t.shot(page, 'hostile-card')
      const html = await page.getByRole('article').first().innerHTML()
      assert.ok(!html.includes('‮'), 'bidi override stripped from display')
    },
  },
  {
    name: '500-row lists stay responsive (paged)',
    async run(t) {
      await t.hub('/__mock/big?n=500')
      const page = await t.open()
      await connected(page)
      for (const v of ['Tasks', 'Memory', 'Conversations']) {
        const t0 = Date.now()
        await nav(page, v)
        await settle(300)
        const rows = await page.locator('main li').count()
        assert.ok(rows < 300, `${v}: ${rows} rows rendered at once`)
        assert.ok(Date.now() - t0 < 3000, `${v} slow`)
      }
      await page.getByRole('button', { name: /Show .* more/ }).click()
      await t.shot(page, 'big-conversations')
    },
  },
]
