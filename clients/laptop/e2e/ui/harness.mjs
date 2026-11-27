// UI e2e harness: mock hub + `vite preview` of the production build + one Chromium, a fresh context per flow.
// Never touches the live hub (:7865), hub/.env, real configs or Ollama: the mock hub is the only backend.
import { spawn } from 'node:child_process'
import { createRequire } from 'node:module'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { setTimeout as sleep } from 'node:timers/promises'

const require = createRequire(import.meta.url)
const { chromium } = require('playwright')
const HERE = path.dirname(fileURLToPath(import.meta.url))
export const LAPTOP = path.resolve(HERE, '..', '..')
export const SHOTS = path.resolve(LAPTOP, '..', '..', 'docs', 'qa', 'shots', 'ui2')
export const SHOTS3 = path.resolve(LAPTOP, '..', '..', 'docs', 'qa', 'shots', 'ui3')
export const HUB_PORT = Number(process.env.E2E_HUB_PORT || 7941)
export const APP_PORT = Number(process.env.E2E_APP_PORT || 5941)

async function waitFor(url, ms = 15000) {
  const end = Date.now() + ms
  while (Date.now() < end) {
    try {
      if ((await fetch(url)).status < 500) return
    } catch {
      /* not up yet */
    }
    await sleep(200)
  }
  throw new Error(`timeout waiting for ${url}`)
}

function findChrome() {
  const cands = [
    process.env.CHROME_PATH,
    'C:/Program Files/Google/Chrome/Application/chrome.exe',
    'C:/Program Files (x86)/Google/Chrome/Application/chrome.exe',
    '/usr/bin/google-chrome',
    '/usr/bin/chromium',
  ]
  return cands.find((p) => p && fs.existsSync(p))
}

export async function startEnv() {
  fs.mkdirSync(SHOTS, { recursive: true })
  fs.mkdirSync(SHOTS3, { recursive: true })
  const kids = []
  kids.push(
    spawn(process.execPath, [path.join(LAPTOP, 'mock-hub', 'server.js')], {
      env: { ...process.env, PORT: String(HUB_PORT), MOCK_SPEED: process.env.MOCK_SPEED || '4' },
      stdio: 'ignore',
    }),
  )
  kids.push(
    spawn(process.execPath, [path.join(LAPTOP, 'node_modules', 'vite', 'bin', 'vite.js'), 'preview', '--port', String(APP_PORT), '--strictPort'], {
      cwd: LAPTOP,
      stdio: 'ignore',
    }),
  )
  await waitFor(`http://localhost:${HUB_PORT}/status`)
  await waitFor(`http://localhost:${APP_PORT}/`)
  const browser = await chromium.launch({ executablePath: findChrome() })
  const hubUrl = `http://localhost:${HUB_PORT}`
  return {
    browser,
    hubUrl,
    // A throwaway second hub that a flow can kill and restart (offline / reconnect flows).
    async spawnHub(port) {
      const k = spawn(process.execPath, [path.join(LAPTOP, 'mock-hub', 'server.js')], { env: { ...process.env, PORT: String(port), MOCK_SPEED: '4' }, stdio: 'ignore' })
      await waitFor(`http://localhost:${port}/status`)
      kids.push(k)
      return { kill: () => k.kill() }
    },
    hubFetch: (p, method = 'POST') => fetch(hubUrl + p, { method }).then((r) => r.text()).catch(() => ''),
    async stop() {
      await browser.close().catch(() => {})
      kids.forEach((k) => k.kill())
    },
  }
}

// Open the app in a fresh context.
// opts: { w, h, mode: 'ambient'|'command', colorScheme, reducedMotion, forcedColors, hub: ws url, init, query, ls }
export async function open(env, opts = {}) {
  const { w = 1280, h = 800, mode = 'command', colorScheme, reducedMotion, forcedColors, init, query = '', hub, ls = {} } = opts
  const ctx = await env.browser.newContext({
    viewport: { width: w, height: h },
    colorScheme: colorScheme || 'dark',
    reducedMotion: reducedMotion ? 'reduce' : 'no-preference',
    forcedColors: forcedColors ? 'active' : 'none',
    acceptDownloads: true,
    permissions: ['clipboard-read', 'clipboard-write'],
  })
  const page = await ctx.newPage()
  page.errors = []
  page.on('pageerror', (e) => page.errors.push(e.message))
  page.on('console', (m) => {
    if (m.type() === 'error' && !/Failed to load resource|WebSocket|ERR_|net::/.test(m.text())) page.errors.push(m.text())
  })
  await page.addInitScript(
    ({ mode, ls }) => {
      try {
        if (!sessionStorage.getItem('__e2e_seeded')) {
          sessionStorage.setItem('__e2e_seeded', '1')
          localStorage.setItem('iris.mode', mode)
          for (const [k, v] of Object.entries(ls)) localStorage.setItem(k, v)
        }
      } catch {
        /* ignore */
      }
    },
    { mode, ls },
  )
  if (init) await page.addInitScript(init)
  const ws = hub || `ws://localhost:${HUB_PORT}/ws`
  await page.goto(`http://localhost:${APP_PORT}/?hub=${encodeURIComponent(ws)}${query}`)
  page.ctx = ctx
  return page
}

// r7: the sidebar lists places; older flows still name the old views. Each old name maps to a place (+ tab).
export const PLACE_OF = {
  Today: ['Today'], Proactive: ['Today', 'What IRIS noticed'], Conversations: ['Ask'], Tasks: ['Tasks'], Goals: ['Tasks', 'Goals'],
  Scenes: ['Scheduled', 'Routines'], Skills: ['Scheduled', 'Skills'], Memory: ['Memory'], Inbox: ['Memory', 'Captured'], Privacy: ['Memory', 'Privacy'],
  Devices: ['Home & devices'], Health: ['Home & devices', 'Health'], Connections: ['Connections'], Live: ['Live'], Mail: ['Mail'],
  Assignments: ['School'], Courses: ['School', 'Courses'], Cards: ['School', 'Flashcards'],
  System: ['Health'], Models: ['Models & access'], Log: ['Models & access', 'Activity'], Settings: ['Settings'], Help: ['Settings', 'Help'], About: ['Settings', 'About'],
}
// The sidebar button for a place. Menu cleanup: rarely used places sit under the collapsed "More", admin/labs places under
// "Advanced" (which only appears after the hub probe says so), so expand whichever disclosure is present until the button shows.
export async function navButton(page, place) {
  const navEl = page.getByRole('navigation', { name: 'Command Center' })
  const btn = navEl.getByRole('button', { name: new RegExp('^' + place.replace(/[&]/g, '\$&')) }).first()
  const end = Date.now() + 8000
  while (Date.now() < end) {
    if (await btn.isVisible().catch(() => false)) return btn
    for (const group of [/^More/, /^Advanced/]) {
      const toggle = navEl.getByRole('button', { name: group })
      if ((await toggle.isVisible().catch(() => false)) && (await toggle.getAttribute('aria-expanded')) !== 'true') await toggle.click()
    }
    await sleep(150)
  }
  return btn
}

export const nav = async (page, name) => {
  const [place, tab] = PLACE_OF[name] || [name]
  await (await navButton(page, place)).click()
  if (tab) await page.getByRole('tab', { name: new RegExp('^' + tab) }).click()
}

// r7: on views other than Today/Ask/Needs you a pending decision is one amber bar. Open the full card from it (no-op when the
// card is already on screen). Safe to call after any mock call that raises an approval or a device request.
export async function review(page) {
  const bar = page.getByTestId('approval-bar')
  const card = page.getByRole('alertdialog').first()
  await bar.or(card).first().waitFor({ timeout: 10000 })
  if (await bar.isVisible().catch(() => false)) await bar.getByRole('button', { name: 'Review' }).click()
}

export async function shot(page, name) {
  await page.screenshot({ path: path.join(SHOTS, `${name}.png`) })
}

// Screenshots for the connections work (docs/qa/shots/ui3).
export async function shot3(page, name) {
  await page.screenshot({ path: path.join(SHOTS3, `${name}.png`) })
}

export async function connected(page) {
  await page.waitForFunction(() => !document.body.innerText.includes('Connecting to hub'), null, { timeout: 8000 })
}

export const settle = (ms = 300) => sleep(ms)
