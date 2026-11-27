// First-run / error states. Every banner the user can hit, plus recovery.
import assert from 'node:assert/strict'
import { settle, connected } from '../harness.mjs'

const banner = (page, title) => page.getByRole('status', { name: title })

export default [
  {
    name: 'hub unreachable then recovered',
    allowErrors: true,
    async run(t) {
      const page = await t.open({ mode: 'ambient', hub: 'ws://localhost:7999/ws' })
      await banner(page, 'This device can’t reach the hub').waitFor({ timeout: 8000 })
      await t.shot(page, 'onb-hub-unreachable')
      assert.ok(await page.getByRole('button', { name: 'Retry now' }).isVisible())
      assert.ok(await page.getByText(/Retrying in|Retrying/).first().isVisible())
    },
  },
  {
    name: 'auth failed (4401)',
    allowErrors: true,
    async run(t) {
      // The mock hub with MOCK_TOKEN is a separate process; emulate by closing with 4401 through a stub WebSocket.
      const page = await t.open({
        mode: 'ambient',
        init: () => {
          const Real = window.WebSocket
          window.WebSocket = class extends Real {
            constructor(u, p) {
              super(u, p)
              this.addEventListener('open', () => setTimeout(() => this.close(4401, 'bad token'), 50))
            }
          }
        },
      })
      await banner(page, 'The hub didn’t recognize this device').waitFor({ timeout: 8000 })
      // the copy is plain-language now (no command line): it says to pair the device again
      assert.ok(await page.getByText(/Pair this device again/).first().isVisible())
      await t.shot(page, 'onb-auth-failed')
    },
  },
  {
    name: 'ollama down, model missing, google off, voice off, then ok',
    async run(t) {
      const page = await t.open({ mode: 'command' })
      await connected(page)
      await settle(600)
      assert.equal(await page.getByRole('status').count(), 0, 'no banners when everything is healthy')

      for (const [scenario, title] of [
        ['ollama_down', 'The hub is running, but Ollama isn’t'],
        ['model_missing', /language model/i],
        ['google_off', 'Google isn’t connected'],
        ['google_expired', 'Google needs you to sign in again'],
      ]) {
        await t.hub(`/__mock/scenario?name=${scenario}`)
        await page.reload()
        await banner(page, title).first().waitFor({ timeout: 8000 })
        await t.shot(page, `onb-${scenario}`)
      }
      // Voice: two replies without audio.
      await t.hub('/__mock/scenario?name=no_voice')
      for (let i = 0; i < 2; i++) {
        await t.hub('/__mock/reply')
        await settle(4600)
      }
      await banner(page, 'Replies are text only').waitFor({ timeout: 9000 })
      await t.shot(page, 'onb-voice-off')
      // Recovered.
      await t.hub('/__mock/scenario?name=ok')
      await page.reload()
      await connected(page)
      await page.waitForFunction(() => !document.querySelector('[role=status][aria-label]'), null, { timeout: 8000 })
    },
  },
  {
    name: 'dismissing a notice persists across reload',
    async run(t) {
      await t.hub('/__mock/scenario?name=google_off')
      const page = await t.open({ mode: 'command' })
      const b = banner(page, 'Google isn’t connected')
      await b.waitFor({ timeout: 8000 })
      await b.getByRole('button', { name: 'Dismiss' }).click()
      await page.reload()
      await connected(page)
      await settle(800)
      assert.equal(await b.count(), 0)
    },
  },
]
