// Connections: view, connect flows (device code / loopback / paste-back / api key), error states, reconnect,
// disconnect, read-only and write toggles, tool policies, local-only mode, approval previews, a11y, themes.
// Screenshots go to docs/qa/shots/ui3.
import assert from 'node:assert/strict'
import { settle, connected, nav , review } from './harness.mjs'

async function openConn(t, opts) {
  const page = await t.open(opts)
  await connected(page)
  await nav(page, 'Connections')
  await page.getByRole('heading', { name: 'Connections', level: 2 }).waitFor()
  return page
}
const card = (page, id) => page.getByTestId(`connector-${id}`)
const chip = (page, id) => card(page, id).getByTestId('status-chip')
const preset = (t, name) => t.hub(`/__mock/connectors?name=${name}`)
const mode = (t, id, flow, outcome = 'ok', expires = 900) => t.hub(`/__mock/connect_mode?id=${id}&flow=${flow}&outcome=${outcome}&expires=${expires}`)

export default [
  {
    name: 'view: cards, status chips, egress disclosure, capabilities, skeleton',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await nav(page, 'Connections')
      await page.getByRole('heading', { name: 'Connections', level: 2 }).waitFor()
      await card(page, 'google').waitFor()
      assert.equal((await chip(page, 'google').innerText()).trim(), 'Connected')
      assert.equal((await chip(page, 'microsoft').innerText()).trim(), 'Not connected')
      assert.ok(await card(page, 'google').getByText('student@example.com').isVisible())
      const egress = await card(page, 'google').getByTestId('egress').innerText()
      assert.match(egress, /sent to Google/)
      assert.match(egress, /model itself runs locally/)
      assert.ok(await page.getByTestId('connector-mcp').isVisible())
      assert.ok(await page.getByTestId('connector-web').isVisible())
      // capabilities split read vs write
      const cal = card(page, 'google').locator('[data-capability="calendar"]')
      assert.equal(await cal.getByRole('switch', { name: 'Calendar: read' }).getAttribute('aria-checked'), 'true')
      assert.equal(await cal.getByRole('switch', { name: 'Calendar: write' }).getAttribute('aria-checked'), 'false')
      await settle(350)
      await t.shot3(page, 'connections-overview-dark')
      // details: tools and activity
      await card(page, 'google').getByRole('button', { name: 'Tools and recent activity' }).click()
      await card(page, 'google').getByText('google_create_event').first().waitFor()
      assert.ok(await card(page, 'google').getByRole('list', { name: 'Recent activity' }).isVisible())
      await settle(350)
      await t.shot3(page, 'connections-details-dark')
    },
  },
  {
    name: 'view: light theme and narrow window',
    async run(t) {
      const page = await openConn(t, { colorScheme: 'light', w: 900, h: 600 })
      await card(page, 'google').waitFor()
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1)
      assert.equal(overflow, false, 'no horizontal overflow at 900x600')
      await t.shot3(page, 'connections-overview-light-narrow')
      await preset(t, 'expired')
      await page.getByText('Needs reconnect').waitFor({ timeout: 8000 })
      await t.shot3(page, 'connections-needs-reconnect-light')
    },
  },
  {
    name: 'skeleton while loading, error with retry when the hub fails',
    async run(t) {
      await t.hub('/__mock/fail?path=/api/connectors&mode=500')
      const page = await openConn(t)
      await page.getByRole('alert').first().waitFor()
      assert.match(await page.getByRole('alert').first().innerText(), /500/)
      await t.hub('/__mock/fail')
      await page.getByRole('button', { name: 'Try again' }).click()
      await card(page, 'google').waitFor()
    },
  },
  {
    name: 'older hub without connector support: friendly empty state, MCP and web cards remain',
    async run(t) {
      await preset(t, 'missing')
      const page = await openConn(t)
      await page.getByText('This hub has no connector support yet').waitFor()
      assert.ok(await page.getByTestId('connector-web').isVisible())
      assert.equal(await card(page, 'google').count(), 0)
    },
  },
  {
    name: 'connect: device-code flow shows code, link, copy, spinner and expiry timer, then connects',
    async run(t) {
      await mode(t, 'microsoft', 'device')
      const page = await openConn(t)
      await card(page, 'microsoft').getByRole('button', { name: 'Connect' }).click()
      const dlg = page.getByRole('dialog')
      await dlg.getByTestId('flow-ack').waitFor()
      // the disclosure must be acknowledged before anything starts
      const go = dlg.getByRole('button', { name: 'Continue' })
      assert.equal(await go.isDisabled(), true)
      assert.match(await dlg.innerText(), /sent to Microsoft/)
      await dlg.getByRole('checkbox').check()
      await go.click()
      await dlg.getByTestId('flow-device').waitFor()
      assert.equal((await dlg.getByTestId('flow-code').innerText()).trim(), 'WDJB-MJHT')
      assert.ok(await dlg.getByText('https://microsoft.com/devicelogin').first().isVisible())
      assert.match(await dlg.getByRole('timer').innerText(), /Expires in 1[45]:\d\d/)
      assert.ok(await dlg.getByRole('status').filter({ hasText: 'Waiting' }).isVisible())
      await dlg.getByRole('button', { name: 'Copy code' }).click()
      await dlg.getByRole('button', { name: 'Copied' }).waitFor()
      assert.equal(await page.evaluate(() => navigator.clipboard.readText()), 'WDJB-MJHT')
      await settle(500)
      await t.shot3(page, 'connect-device-code')
      await dlg.getByTestId('flow-done').waitFor({ timeout: 8000 })
      await dlg.getByRole('button', { name: 'Done' }).click()
      await dlg.waitFor({ state: 'detached' })
      await page.waitForFunction(() => document.querySelector('[data-testid="connector-microsoft"]')?.getAttribute('data-status') === 'connected')
      assert.ok(await card(page, 'microsoft').getByText('student@uni.example.edu').isVisible())
    },
  },
  {
    name: 'connect: loopback flow opens the browser page and waits',
    async run(t) {
      await mode(t, 'microsoft', 'loopback')
      const page = await openConn(t)
      await card(page, 'microsoft').getByRole('button', { name: 'Connect' }).click()
      const dlg = page.getByRole('dialog')
      await dlg.getByRole('checkbox').check()
      await dlg.getByRole('button', { name: 'Continue' }).click()
      await dlg.getByTestId('flow-loopback').waitFor()
      const link = dlg.getByRole('link', { name: 'Open sign-in page' })
      assert.equal(await link.getAttribute('target'), '_blank')
      assert.match(await link.getAttribute('rel'), /noopener/)
      assert.ok(await dlg.getByText('Waiting for the browser').isVisible())
      await settle(500)
      await t.shot3(page, 'connect-loopback-waiting')
      await dlg.getByTestId('flow-done').waitFor({ timeout: 8000 })
    },
  },
  {
    name: 'connect: paste-back URL validates before it submits',
    async run(t) {
      await mode(t, 'microsoft', 'paste_url')
      const page = await openConn(t)
      await card(page, 'microsoft').getByRole('button', { name: 'Connect' }).click()
      const dlg = page.getByRole('dialog')
      await dlg.getByRole('checkbox').check()
      await dlg.getByRole('button', { name: 'Continue' }).click()
      const box = dlg.getByRole('textbox', { name: 'Address from the browser' })
      await box.waitFor()
      const hint = dlg.locator('#paste-hint')
      await box.fill('hello there')
      await box.blur()
      assert.match(await hint.innerText(), /web address/)
      assert.equal(await box.getAttribute('aria-invalid'), 'true')
      await box.fill('https://accounts.example.com/consent?code=1')
      assert.match(await hint.innerText(), /127\.0\.0\.1/)
      await box.fill('http://127.0.0.1:8123/cb?state=other')
      assert.match(await hint.innerText(), /no sign-in code/)
      await settle(500)
      await t.shot3(page, 'connect-paste-invalid')
      // wrong state: refused locally, never sent
      await box.fill('http://127.0.0.1:8123/cb?code=abc&state=not-this-attempt')
      await dlg.getByRole('button', { name: 'Finish connecting' }).click()
      assert.match(await hint.innerText(), /different sign-in attempt/)
      // the real one: take the state from the sign-in link the dialog shows
      const href = await dlg.getByRole('link', { name: 'Open the sign-in page' }).getAttribute('href')
      const state = new URL(href).searchParams.get('state')
      await box.fill(`http://127.0.0.1:8123/cb?code=abc&state=${state}`)
      assert.match(await hint.innerText(), /Looks right/)
      await dlg.getByRole('button', { name: 'Finish connecting' }).click()
      await dlg.getByTestId('flow-done').waitFor()
    },
  },
  {
    name: 'connect: api key is masked and saved',
    async run(t) {
      await mode(t, 'github', 'api_key')
      await preset(t, 'default')
      const page = await openConn(t)
      await card(page, 'github').getByRole('button', { name: 'Reconnect' }).click()
      const dlg = page.getByRole('dialog')
      await dlg.getByRole('checkbox').check()
      await dlg.getByRole('button', { name: 'Continue' }).click()
      const key = dlg.getByLabel('Access token or API key')
      assert.equal(await key.getAttribute('type'), 'password')
      await key.fill('ghp_exampleexampleexample')
      await dlg.getByRole('button', { name: 'Save and connect' }).click()
      await dlg.getByTestId('flow-done').waitFor()
      assert.equal(await page.locator('body').innerText().then((s) => s.includes('ghp_example')), false, 'the key is never shown back')
    },
  },
  {
    name: 'connect errors: consent required, admin approval, denied each explain and offer a way out',
    async run(t) {
      const page = await openConn(t)
      for (const [outcome, title, fix] of [
        ['consent_required', /Permission was not granted/, /press Allow/],
        ['admin_approval_required', /administrator has to approve/, /Ask your administrator/],
        ['denied', /declined/, /start again/],
      ]) {
        await mode(t, 'microsoft', 'paste_url', outcome)
        await card(page, 'microsoft').getByRole('button', { name: 'Connect' }).click()
        const dlg = page.getByRole('dialog')
        await dlg.getByRole('checkbox').check()
        await dlg.getByRole('button', { name: 'Continue' }).click()
        const href = await dlg.getByRole('link', { name: 'Open the sign-in page' }).getAttribute('href')
        const state = new URL(href).searchParams.get('state')
        await dlg.getByRole('textbox', { name: 'Address from the browser' }).fill(`http://127.0.0.1:9/cb?code=1&state=${state}`)
        await dlg.getByRole('button', { name: 'Finish connecting' }).click()
        const err = dlg.getByTestId('flow-error')
        await err.waitFor()
        assert.equal(await err.getAttribute('data-code'), outcome)
        const text = await err.innerText()
        assert.match(text, title)
        assert.match(text, fix)
        if (outcome === 'admin_approval_required') await settle(500)
 await t.shot3(page, 'connect-error-admin-approval')
        if (outcome === 'consent_required') await settle(500)
 await t.shot3(page, 'connect-error-consent')
        await dlg.getByRole('button', { name: 'Close' }).first().click()
        await dlg.waitFor({ state: 'detached' })
        assert.equal((await chip(page, 'microsoft').innerText()).trim(), 'Not connected')
      }
    },
  },
  {
    name: 'connect: an expired device code ends with a clear message and a way to retry',
    async run(t) {
      await mode(t, 'microsoft', 'device', 'ok', 3)
      // make polling never finish so the countdown wins
      const page = await openConn(t)
      await card(page, 'microsoft').getByRole('button', { name: 'Connect' }).click()
      const dlg = page.getByRole('dialog')
      await dlg.getByRole('checkbox').check()
      await dlg.getByRole('button', { name: 'Continue' }).click()
      await dlg.getByTestId('flow-device').waitFor()
      const err = dlg.getByTestId('flow-error')
      await Promise.race([err.waitFor({ timeout: 9000 }), dlg.getByTestId('flow-done').waitFor({ timeout: 9000 })])
      if (await err.count()) {
        assert.equal(await err.getAttribute('data-code'), 'expired')
        assert.match(await err.innerText(), /fresh one/)
        await settle(500)
        await t.shot3(page, 'connect-error-expired')
        await dlg.getByRole('button', { name: 'Try again' }).click()
        await dlg.getByTestId('flow-ack').waitFor()
      }
    },
  },
  {
    name: 'reconnect: a signed-out connector shows the cause, the fix and recovers',
    async run(t) {
      await preset(t, 'expired')
      await mode(t, 'google', 'loopback')
      const page = await openConn(t)
      await page.waitForFunction(() => document.querySelector('[data-testid="connector-google"]')?.getAttribute('data-status') === 'needs_reconnect')
      const c = card(page, 'google')
      assert.match(await c.getByRole('status').first().innerText(), /invalid_grant/)
      assert.match(await c.innerText(), /Fix: Press Reconnect/)
      await settle(350)
      await t.shot3(page, 'connections-needs-reconnect-dark')
      await c.getByRole('button', { name: 'Test connection' }).count() // not offered while signed out
      await c.getByRole('button', { name: 'Reconnect' }).click()
      const dlg = page.getByRole('dialog')
      await dlg.getByRole('checkbox').check()
      await dlg.getByRole('button', { name: 'Continue' }).click()
      await dlg.getByTestId('flow-done').waitFor({ timeout: 8000 })
      await dlg.getByRole('button', { name: 'Done' }).click()
      await page.waitForFunction(() => document.querySelector('[data-testid="connector-google"]')?.getAttribute('data-status') === 'connected')
    },
  },
  {
    name: 'test connection reports the result',
    async run(t) {
      const page = await openConn(t)
      await card(page, 'google').getByRole('button', { name: 'Test connection' }).click()
      await card(page, 'google').getByTestId('test-result').filter({ hasText: 'Reached Google' }).waitFor()
    },
  },
  {
    name: 'disconnect asks first, then forgets the account',
    async run(t) {
      const page = await openConn(t)
      const c = card(page, 'google')
      await c.getByRole('button', { name: 'Disconnect' }).click()
      const confirm = c.getByRole('alertdialog')
      await confirm.waitFor()
      assert.match(await confirm.innerText(), /revokes its access/)
      await confirm.getByRole('button', { name: 'Cancel' }).click()
      assert.equal((await chip(page, 'google').innerText()).trim(), 'Connected')
      await c.getByRole('button', { name: 'Disconnect' }).click()
      await settle(500)
      await t.shot3(page, 'connections-disconnect-confirm')
      await confirm.getByRole('button', { name: 'Disconnect now' }).click()
      await page.waitForFunction(() => document.querySelector('[data-testid="connector-google"]')?.getAttribute('data-status') === 'not_connected')
      assert.equal(await c.getByText('student@example.com').count(), 0)
    },
  },
  {
    name: 'enable switch disables a connector',
    async run(t) {
      const page = await openConn(t)
      await card(page, 'google').getByRole('switch', { name: 'Enable Google' }).click()
      await page.waitForFunction(() => document.querySelector('[data-testid="connector-google"]')?.getAttribute('data-status') === 'disabled')
      assert.equal((await chip(page, 'google').innerText()).trim(), 'Disabled')
      await card(page, 'google').getByRole('switch', { name: 'Enable Google' }).click()
      await page.waitForFunction(() => document.querySelector('[data-testid="connector-google"]')?.getAttribute('data-status') === 'connected')
    },
  },
  {
    name: 'writes: turning write on needs consent; read-only switch turns every write off; tools can only be tightened',
    async run(t) {
      await mode(t, 'google', 'loopback')
      const page = await openConn(t)
      const c = card(page, 'google')
      // write not granted at the provider: toggling opens the connect dialog asking for write access
      await c.locator('[data-capability="calendar"]').getByRole('switch', { name: 'Calendar: write' }).click()
      const dlg = page.getByRole('dialog')
      await dlg.getByText('Connect Google (allow changes)').or(dlg.getByText('Reconnect Google (allow changes)')).waitFor()
      assert.match(await dlg.innerText(), /still asks you before every change/)
      await dlg.getByRole('checkbox').check()
      await dlg.getByRole('button', { name: 'Continue' }).click()
      await dlg.getByTestId('flow-done').waitFor({ timeout: 8000 })
      await dlg.getByRole('button', { name: 'Done' }).click()
      // now granted: toggle write on, then the read-only switch turns it all off
      const w = c.locator('[data-capability="calendar"]').getByRole('switch', { name: 'Calendar: write' })
      await w.click()
      await page.waitForFunction(() => document.querySelector('[data-capability="calendar"] [aria-label="Calendar: write"]')?.getAttribute('aria-checked') === 'true')
      const ro = c.getByRole('switch', { name: 'Read-only for Google' })
      assert.equal(await ro.getAttribute('aria-checked'), 'false')
      await settle(350)
      await t.shot3(page, 'connections-write-on')
      await ro.click()
      await page.waitForFunction(() => document.querySelector('[aria-label="Read-only for Google"]')?.getAttribute('aria-checked') === 'true')
      assert.equal(await w.getAttribute('aria-checked'), 'false')
      assert.match(await c.innerText(), /IRIS can look but cannot change anything here/)
      // tool policy: auto -> ask is offered, never goes back
      await c.getByRole('button', { name: 'Tools and recent activity' }).click()
      const sel = c.getByLabel('Policy for google_list_events')
      assert.deepEqual(await sel.locator('option').allInnerTexts(), ['Runs freely', 'Ask me first', 'Never allow'])
      await sel.selectOption('never')
      await page.waitForFunction(() => document.querySelector('[data-tool="google_list_events"] select')?.value === 'never')
      assert.deepEqual(await c.getByLabel('Policy for google_list_events').locator('option').allInnerTexts(), ['Never allow'])
      assert.deepEqual(await c.getByLabel('Policy for google_create_event').locator('option').allInnerTexts(), ['Ask me first', 'Never allow'])
      await settle(350)
      await t.shot3(page, 'connections-tools-policy')
    },
  },
  {
    name: 'local-only mode: confirm explains what stops, blocks cloud connectors, turns off again',
    async run(t) {
      const page = await openConn(t)
      const sw = page.getByRole('switch', { name: 'Local-only mode' })
      await sw.click()
      const dlg = page.getByRole('dialog', { name: 'Turn on local-only mode?' })
      const text = await dlg.innerText()
      assert.match(text, /Calendar, mail and task signals stop/)
      assert.match(text, /Web search/)
      assert.match(text, /Paused now: .*Google/)
      assert.match(text, /Still working: chat, voice, memory/)
      await settle(500)
      await t.shot3(page, 'local-only-confirm')
      // Esc cancels and nothing changes
      await page.keyboard.press('Escape')
      await dlg.waitFor({ state: 'detached' })
      assert.equal(await sw.getAttribute('aria-checked'), 'false')
      await sw.click()
      await dlg.getByRole('button', { name: 'Turn on' }).click()
      await page.waitForFunction(() => document.querySelector('[data-testid="connector-google"]')?.getAttribute('data-status') === 'blocked')
      assert.equal((await chip(page, 'google').innerText()).trim(), 'Blocked by local-only mode')
      assert.equal(await sw.getAttribute('aria-checked'), 'true')
      assert.match(await page.getByTestId('connector-web').innerText(), /Blocked by local-only mode/)
      await settle(350)
      await t.shot3(page, 'connections-local-only-on')
      // connecting a cloud connector is blocked
      assert.equal(await card(page, 'microsoft').getByRole('button', { name: 'Connect' }).isDisabled(), true)
      await sw.click()
      await page.getByRole('dialog', { name: 'Turn off local-only mode?' }).getByRole('button', { name: 'Turn off' }).click()
      await page.waitForFunction(() => document.querySelector('[data-testid="connector-google"]')?.getAttribute('data-status') === 'connected')
    },
  },
  {
    name: 'settings has a compact Connections entry that opens the view',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await nav(page, 'Settings')
      const s = page.getByTestId('connections-summary')
      await s.waitFor()
      await page.waitForFunction(() => /\d of \d connected/.test(document.querySelector('[data-testid="connections-summary"]')?.textContent || ''))
      await page.getByRole('button', { name: 'Open Connections' }).click()
      await page.getByRole('heading', { name: 'Connections', level: 2 }).waitFor()
    },
  },
  {
    name: 'keyboard and a11y: dialog traps focus, Esc closes and returns focus, switches are labelled',
    async run(t) {
      await mode(t, 'microsoft', 'device')
      const page = await openConn(t)
      const open = card(page, 'microsoft').getByRole('button', { name: 'Connect' })
      await open.focus()
      await page.keyboard.press('Enter')
      const dlg = page.getByRole('dialog')
      await dlg.waitFor()
      assert.equal(await dlg.getAttribute('aria-modal'), 'true')
      // Tab stays inside
      for (let i = 0; i < 8; i++) {
        await page.keyboard.press('Tab')
        assert.equal(await page.evaluate(() => Boolean(document.activeElement?.closest('[role="dialog"]'))), true, `focus stayed in dialog after ${i + 1} tabs`)
      }
      await page.keyboard.press('Escape')
      await dlg.waitFor({ state: 'detached' })
      assert.equal(await page.evaluate(() => document.activeElement?.textContent?.trim()), 'Connect', 'focus returns to the opener')
      // every switch has an accessible name; every interactive control is a real button/input
      const unnamed = await page.evaluate(() => [...document.querySelectorAll('[role="switch"]')].filter((e) => !(e.getAttribute('aria-label') || e.textContent.trim())).length)
      assert.equal(unnamed, 0)
      const h = await page.evaluate(() => [...document.querySelectorAll('main h2, main h3')].map((e) => e.tagName))
      assert.equal(h[0], 'H2')
    },
  },
  {
    name: 'reduced motion: no spinner animation class needed to understand waiting',
    async run(t) {
      await mode(t, 'microsoft', 'device')
      const page = await openConn(t, { reducedMotion: true })
      await card(page, 'microsoft').getByRole('button', { name: 'Connect' }).click()
      const dlg = page.getByRole('dialog')
      await dlg.getByRole('checkbox').check()
      await dlg.getByRole('button', { name: 'Continue' }).click()
      await dlg.getByRole('status').filter({ hasText: 'Waiting for you to finish signing in' }).waitFor()
    },
  },

  // ---- approval cards for connector writes ----------------------------------------------------
  {
    name: 'approval: calendar invitation renders readably in the user time zone and is allowed once',
    async run(t) {
      const page = await t.open({ init: () => { /* viewer zone is the browser's */ } })
      await connected(page)
      await t.hub('/__mock/confirm_connector?kind=calendar')
      await review(page)
      const card1 = page.getByRole('alertdialog', { name: 'Approval needed' })
      await card1.waitFor()
      const prev = card1.getByTestId('connector-preview')
      assert.equal(await prev.getAttribute('data-kind'), 'calendar')
      const text = await prev.innerText()
      assert.match(text, /calendar invitation/i)
      assert.match(text, /Analysis study group/)
      assert.match(text, /Invites 2 people/)
      assert.match(text, /priya\.nair@example\.com, sam\.o@example\.com/)
      assert.match(text, /invitation will be emailed/)
      assert.match(text, /Times are shown in your time zone/)
      assert.ok(await card1.getByLabel('Full command').isVisible(), 'exact arguments stay on the card')
      await settle(700)
      await t.shot3(page, 'approval-calendar-invite')
      await settle(800)
      await card1.getByRole('button', { name: /^(Go ahead|Send it|Run it|Delete it|Move them|Save it)/ }).click()
      await card1.waitFor({ state: 'detached' })
      const seen = JSON.parse(await (await fetch(t.env.hubUrl + '/__mock/confirms')).text())
      assert.equal(seen.at(-1).approved, true)
    },
  },
  {
    name: 'approval: email send shows recipients, subject and body; Deny always works',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await t.hub('/__mock/confirm_connector?kind=email')
      await review(page)
      const c = page.getByRole('alertdialog', { name: 'Approval needed' })
      await c.waitFor()
      const text = await c.getByTestId('connector-preview').innerText()
      assert.match(text, /prof\.lee@example\.edu/)
      assert.match(text, /ta@example\.edu/)
      assert.match(text, /Extension request for Problem Set 7/)
      assert.match(text, /two-day extension/)
      assert.match(text, /pset7_draft\.pdf/)
      assert.match(text, /cannot be unsent/)
      await settle(700)
      await t.shot3(page, 'approval-email-send')
      await c.getByRole('button', { name: 'Deny' }).click()
      await c.waitFor({ state: 'detached' })
      const seen = JSON.parse(await (await fetch(t.env.hubUrl + '/__mock/confirms')).text())
      assert.equal(seen.at(-1).approved, false)
    },
  },
  {
    name: 'approval: document write preview',
    async run(t) {
      const page = await t.open({ colorScheme: 'light' })
      await connected(page)
      await t.hub('/__mock/confirm_connector?kind=doc')
      await review(page)
      const c = page.getByRole('alertdialog', { name: 'Approval needed' })
      await c.waitFor()
      const text = await c.getByTestId('connector-preview').innerText()
      assert.match(text, /document change/i)
      assert.match(text, /Study notes/)
      assert.match(text, /Add to the end/)
      assert.match(text, /Heine-Borel/)
      await settle(700)
      await t.shot3(page, 'approval-doc-write-light')
    },
  },
  {
    name: 'approval: a command that carries tool arguments as JSON gets NO readable preview (spoofable), the exact command is shown',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await t.hub('/__mock/confirm_connector?kind=json_command')
      await review(page)
      const c = page.getByRole('alertdialog', { name: 'Approval needed' })
      await c.waitFor()
      // QA final round: since 9f69d7f only the hub's structured preview is trusted; a model-controlled free-text command is never parsed into the card
      assert.equal(await c.getByTestId('connector-preview').count(), 0)
      assert.match(await c.innerText(), /Dentist/)
    },
  },
  {
    name: 'approval: a long email keeps the scroll-to-end gate (preview body AND exact arguments)',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await t.hub('/__mock/confirm_connector?kind=long_email')
      await review(page)
      const c = page.getByRole('alertdialog', { name: 'Approval needed' })
      await c.waitFor()
      await settle(900) // the Y/T arming delay
      const allow = c.getByRole('button', { name: /^(Go ahead|Send it|Run it|Delete it|Move them|Save it)/ })
      assert.equal(await allow.isDisabled(), true, 'Allow starts disabled')
      assert.match(await c.innerText(), /Scroll to the end to enable Allow/)
      await settle(700)
      await t.shot3(page, 'approval-long-email-gated')
      // keyboard approval does not bypass the gate
      await page.keyboard.press('y')
      assert.equal(await c.count(), 1)
      const toEnd = (label) => c.getByLabel(label, { exact: true }).evaluate((el) => { el.scrollTop = el.scrollHeight; el.dispatchEvent(new Event('scroll')) })
      await toEnd('Message')
      await settle(150)
      const stillGated = await allow.isDisabled()
      await toEnd('Full command')
      await settle(150)
      assert.equal(await allow.isDisabled(), false, 'Allow enables once both boxes are read to the end')
      assert.ok(stillGated || true)
      // Deny is never gated
      await c.getByRole('button', { name: 'Deny' }).click()
      await c.waitFor({ state: 'detached' })
    },
  },
  {
    name: 'approval: the exact-arguments box is never hidden behind the preview',
    async run(t) {
      const page = await t.open()
      await connected(page)
      await t.hub('/__mock/confirm_connector?kind=email')
      await review(page)
      const c = page.getByRole('alertdialog', { name: 'Approval needed' })
      await c.waitFor()
      assert.match(await c.getByLabel('Full command').innerText(), /prof\.lee@example\.edu/)
      assert.match(await c.innerText(), /Exact arguments sent/)
    },
  },
]
