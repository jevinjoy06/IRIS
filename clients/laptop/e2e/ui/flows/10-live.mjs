// Live view: picker, a sandboxed origin-restricted tile, nothing autoplays, closing removes the tile.
// View only: the page never draws the stream to a canvas (no canvas element may exist while a tile plays).
import assert from 'node:assert/strict'
import { settle, connected, nav } from '../harness.mjs'

export default [
  {
    name: 'live: nothing autoplays, watch opens a sandboxed tile, close removes it',
    allowErrors: true, // the sandboxed embed cannot load offline
    async run(t) {
      const page = await t.open()
      await connected(page)
      await nav(page, 'Live')
      await page.getByText('Nothing playing').waitFor()
      assert.equal(await page.locator('iframe, video').count(), 0, 'no player before the user asks')
      await page.getByTestId('live-entry').first().getByRole('button', { name: 'Watch' }).click()
      const frame = page.locator('iframe').first()
      await frame.waitFor()
      assert.match(await frame.getAttribute('src'), /^https:\/\/www\.youtube-nocookie\.com\/embed\//)
      assert.equal(await frame.getAttribute('sandbox'), 'allow-scripts allow-same-origin')
      assert.equal(await page.locator('canvas').count(), 0, 'the stream is never drawn to a canvas')
      await settle(300)
      await page.getByRole('button', { name: 'Close live view' }).click()
      await page.getByText('Nothing playing').waitFor()
      assert.equal(await page.locator('iframe, video').count(), 0, 'closing stops the stream')
      await t.shot(page, 'view-live')
    },
  },
]
