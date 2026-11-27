/* First-run wizard renderer (R2-12 W2): a resumable step machine (onboarding-steps.js). All privileged work happens
 * in the main process (shell.js); this file only draws steps and calls window.onboard. Progress (step name, role,
 * done steps; never a secret) is kept in localStorage so closing the window mid-way resumes where it stopped. */
const S = window.OnboardSteps
const $ = (id) => document.getElementById(id)
const text = (el, msg, cls) => {
  el.textContent = msg
  el.className = cls || ''
}

let state = S.sanitize(localStorage.getItem(S.KEY))
const save = () => {
  try {
    localStorage.setItem(S.KEY, S.serialize(state))
  } catch {
    /* storage unavailable: the wizard still works, it just will not resume */
  }
}

function renderSteps() {
  const ol = $('steps')
  ol.replaceChildren()
  for (const p of S.progress(state)) {
    const li = document.createElement('li')
    li.textContent = p.label + (p.optional ? ' (optional)' : '')
    li.className = p.current ? 'current' : p.done ? 'done' : ''
    if (p.current) li.setAttribute('aria-current', 'step')
    ol.append(li)
  }
}

const ENTER = {}
function render() {
  for (const sec of document.querySelectorAll('section')) sec.classList.toggle('hidden', sec.id !== `s-${state.step}`)
  renderSteps()
  const optional = ['devices', 'connectors', 'privacy', 'about', 'samples'].includes(state.step)
  $('n-back').classList.toggle('hidden', state.step === 'role' || state.step === 'done')
  $('n-skip').classList.toggle('hidden', !optional)
  $('n-next').classList.toggle('hidden', !optional)
  save()
  ENTER[state.step]?.()
  const h = document.querySelector(`#s-${state.step} > h2`)
  if (h) {
    h.tabIndex = -1
    h.focus({ preventScroll: true })
  }
}
const go = (fn) => {
  state = fn(state)
  render()
}

window.onboard.state().then((s) => {
  $('ver').textContent = `Version ${s.version}`
})

$('n-back').addEventListener('click', () => go(S.back))
$('n-next').addEventListener('click', () => go(S.next))
$('n-skip').addEventListener('click', () => go(S.skip))

// ---- role
for (const [id, role] of [['c-hub', 'hub'], ['c-remote', 'remote']]) {
  const el = $(id)
  el.tabIndex = 0
  el.setAttribute('role', 'button')
  const pick = () => {
    state = S.chooseRole(state, role)
    render()
  }
  el.addEventListener('click', pick)
  el.addEventListener('keydown', (e) => (e.key === 'Enter' || e.key === ' ') && (e.preventDefault(), pick()))
}

// ---- pairing (client PC)
// Show what the typed address resolves to (host AND port) before any code is sent.
function drawResolved() {
  const r = S.resolveAddress($('url').value, $('insecure').checked)
  const el = $('url-resolved')
  el.replaceChildren()
  el.className = 'resolved'
  if (r.empty) return
  if (!r.ok) {
    el.className = 'resolved warn'
    el.textContent = r.error
    return
  }
  el.append('Will connect to ')
  const m = document.createElement('span')
  m.className = 'm'
  m.textContent = r.hostPort
  el.append(m)
  el.append(r.defaulted ? ' (no port typed, so the default 7865 is used).' : '.')
  if (r.stagingPort) el.append(' Port 7866 is the staging hub.')
  if (r.plaintextRefused) {
    el.className = 'resolved warn'
    el.append(' This is not a Tailscale or local address: IRIS will refuse it unless you tick the plaintext option below.')
  }
}
// The same card the discovery list shows (name, environment badge, short key fingerprint) for a TYPED address, so a staging hub
// can never be mistaken for the live one. Read-only probe; failure just shows nothing (the six words still decide).
let probeTimer = null
let probeSeq = 0
function drawProbe() {
  const el = $('url-hub')
  const seq = ++probeSeq
  el.replaceChildren()
  clearTimeout(probeTimer)
  const r = S.resolveAddress($('url').value, $('insecure').checked)
  if (r.empty || !r.ok || r.plaintextRefused) return
  probeTimer = setTimeout(async () => {
    let got
    try { got = await window.onboard.probe({ hubUrl: $('url').value, insecure: $('insecure').checked }) } catch { return }
    if (seq !== probeSeq || !got || !got.ok) return
    const c = S.hubCard(got.hub)
    if (!c) return
    const badge = document.createElement('span')
    badge.className = `env ${c.env}`
    badge.textContent = c.badge
    const key = document.createElement('span')
    key.className = 'm'
    key.textContent = c.fingerprint
    el.append(`${c.name} `, badge, ' key ', key)
  }, 500)
}
$('url').addEventListener('input', () => { drawResolved(); drawProbe() })
$('insecure').addEventListener('change', () => { drawResolved(); drawProbe() })
window.onboard.onOAuthPrompt((p) => {
  if (p) text($('r-msg'), `Go to ${p.verificationUri} and enter code ${p.userCode} (or approve it in your Command Center). Waiting for approval…`, 'ok')
})
$('r-go').addEventListener('click', async () => {
  $('r-go').disabled = true
  text($('r-msg'), 'Connecting…')
  const args = { hubUrl: $('url').value, code: $('code').value, insecure: $('insecure').checked }
  let r = await window.onboard.remote(args)
  if (r.needsLinkConfirm) {
    // a pasted link chose the hub: show WHICH hub (name, address, key) and ask before anything is sent
    if (window.confirm(`${r.error}\n\nOnly continue if that is YOUR hub. Pair with ${r.host}?`)) r = await window.onboard.remote({ ...args, confirmedLink: r.fingerprint })
    else r = { ok: false, error: 'Pairing cancelled: the hub named by the link was not confirmed. Nothing was sent.' }
  }
  if (r.needsConfirm) {
    // typed address: the owner compares the SIX per-pairing words with the ones in the hub's Pair a device window
    if (window.confirm(`Hub at ${(S.resolveAddress($('url').value, $('insecure').checked).hostPort) || 'the address you typed'}${r.fingerprint ? ` (key ${r.fingerprint})` : ''}

${r.error}

Only continue if they are exactly the same.`)) r = await window.onboard.remote({ ...args, confirmedWords: r.words })
    else r = { ok: false, error: 'Pairing cancelled: the six words were not confirmed. Nothing was sent.' }
  }
  if (r.needsRepin) {
    // the hub's key differs from the one this PC pinned before: loud warning + typed confirmation, never a bare OK
    const typed = window.prompt(`HUB KEY CHANGED\n\n${r.error}\n\nOld fingerprint: ${r.oldFingerprint}\nNew fingerprint: ${r.newFingerprint}\n\nOnly if YOU rotated the hub key, type RE-PIN to accept the new key. Anything else cancels.`)
    if (typed === 'RE-PIN') r = await window.onboard.remote({ ...args, repin: typed })
    else r = { ok: false, error: 'Pairing cancelled: the hub key changed and the re-pin was not confirmed. The old pin was kept.' }
  }
  $('r-go').disabled = false
  if (!r.ok) return text($('r-msg'), r.error, 'err')
  if (r.compat && r.compat.level !== 'ok') text($('r-msg'), r.compat.message, r.compat.ok ? '' : 'err')
  go(S.next)
})

// ---- runtime (hub PC): disk check, then the private Python runtime
let rtStarted = false
async function startRuntime() {
  text($('rt-err'), '')
  $('rt-go').classList.add('hidden')
  const pre = await window.onboard.precheck()
  const disk = S.diskCheck(pre && pre.freeGb, S.NEED_GB.runtime + S.NEED_GB.models)
  text($('rt-disk'), disk.message, disk.ok ? 'ok' : 'err')
  if (!disk.ok) {
    rtStarted = false
    return $('rt-go').classList.remove('hidden')
  }
  const off = window.onboard.onProgress((p) => {
    $('bar').style.width = `${Math.round(p.pct * 100)}%`
    text($('h-msg'), p.message)
  })
  const r = await window.onboard.hubRuntime()
  off()
  if (!r.ok) {
    rtStarted = false
    $('rt-go').classList.remove('hidden')
    return text($('rt-err'), `${r.error}\nCheck your internet connection (and any proxy or antivirus), then press Check again.`, 'err')
  }
  $('bar').style.width = '100%'
  text($('h-msg'), r.skipped ? 'Already set up.' : 'Ready.', 'ok')
  go(S.next)
}
ENTER.runtime = () => {
  if (rtStarted) return
  rtStarted = true
  startRuntime()
}
$('rt-go').addEventListener('click', () => {
  rtStarted = true
  startRuntime()
})

// ---- ollama (hub PC)
async function checkOllama() {
  const m = await window.onboard.models()
  $('o-get').classList.add('hidden')
  $('o-check').classList.add('hidden')
  $('o-next').classList.add('hidden')
  if (!m.ok) {
    $('o-check').classList.remove('hidden')
    return text($('o-msg'), m.error, 'err')
  }
  if (m.ollama_installed) {
    text($('o-msg'), 'Ollama was found.', 'ok')
    $('o-next').classList.remove('hidden')
  } else {
    text($('o-msg'), 'Ollama was not found on this PC. Install it, then press Check again.', 'err')
    $('o-get').classList.remove('hidden')
    $('o-check').classList.remove('hidden')
    $('o-get').onclick = () => window.onboard.open(m.download_url)
  }
}
ENTER.ollama = checkOllama
$('o-check').addEventListener('click', checkOllama)
$('o-next').addEventListener('click', () => go(S.next))

// ---- hardware tier (hub PC)
let hwData = null
function drawTier(chosen) {
  const c = S.tierCard(hwData, chosen)
  if (!c) return
  text($('hw-machine'), `Detected: ${c.machine}`)
  $('hw-label').textContent = c.unsupported ? 'Not enough for a hub' : `${c.label} (${c.tier})`
  $('hw-note').textContent = c.note
  text($('hw-bench'), c.unbenchmarked ? 'This setting has not been tested on this class of graphics card yet.' : '', 'err')
  text($('hw-warn'), c.warning, 'err')
  text($('hw-total'), c.totalGb ? `Models to download for this setting: about ${c.totalGb} GB (you confirm before anything downloads).` : '')
}
ENTER.hardware = async () => {
  text($('hw-err'), '')
  const r = await window.onboard.hardware()
  if (!r.ok) return text($('hw-err'), r.error, 'err')
  hwData = r
  const pick = $('hw-pick')
  pick.replaceChildren()
  for (const t of ['T1', 'T2', 'T3', 'T4']) {
    const o = document.createElement('option')
    o.value = t
    o.textContent = `${r.tiers[t].label} (${t})${t === r.tier ? ' - detected' : ''}`
    pick.append(o)
  }
  pick.value = r.tier === 'unsupported' ? 'T4' : r.tier
  drawTier(r.tier === 'unsupported' ? null : r.tier)
  pick.onchange = () => drawTier(pick.value)
  $('hw-use').disabled = r.tier === 'unsupported'
  if (r.tier === 'unsupported') text($('hw-err'), 'This PC is too small to run the models IRIS uses. Go back and choose Connect to my hub, then use another PC as the hub.', 'err')
}
$('hw-use').addEventListener('click', async () => {
  $('hw-use').disabled = true
  const r = await window.onboard.tier({ tier: $('hw-pick').value })
  $('hw-use').disabled = false
  if (!r.ok) return text($('hw-err'), r.error, 'err')
  go(S.next)
})

// ---- models (hub PC): sizes and a total before anything downloads, then start the hub
let missing = []
ENTER.models = async () => {
  $('h-finish').classList.add('hidden')
  await loadModels()
  $('h-finish').classList.remove('hidden')
}
async function loadModels() {
  const m = await window.onboard.models()
  if (!m.ok) return text($('h-err'), m.error, 'err')
  $('m-ollama').textContent = m.ollama_installed ? '' : 'Ollama was not found: go back one step to install it.'
  const t = $('m-table')
  t.replaceChildren()
  for (const it of m.models) {
    const tr = t.insertRow()
    tr.insertCell().textContent = it.name
    const c = tr.insertCell()
    c.className = 'r'
    c.textContent = it.installed ? 'installed' : it.approx_gb ? `~${it.approx_gb} GB to download` : 'size unknown'
  }
  missing = m.models.filter((x) => !x.installed)
  if (m.ollama_installed && missing.length) {
    text($('m-total'), `Missing: ${missing.length} model(s), about ${m.missing_gb} GB${m.unknown_size.length ? ' (+ unknown sizes)' : ''}. Nothing downloads until you confirm.`)
    $('m-pull').classList.remove('hidden')
  } else {
    text($('m-total'), 'All models are installed.', 'ok')
    $('m-pull').classList.add('hidden')
  }
}
$('m-pull').addEventListener('click', async () => {
  const gb = missing.reduce((a, x) => a + (x.approx_gb || 0), 0)
  const pre = await window.onboard.precheck()
  const disk = S.diskCheck(pre && pre.freeGb, Math.ceil(gb) + 2)
  if (!disk.ok) return text($('h-err'), disk.message, 'err')
  if (!window.confirm(`Download ${missing.length} model(s), about ${gb.toFixed(1)} GB in total? This can take a long time.`)) return
  $('m-pull').disabled = true
  for (const it of missing) {
    text($('m-total'), `Downloading ${it.name}… (this window stays open)`)
    const r = await window.onboard.pull({ model: it.name, confirmed: true })
    if (!r.ok) {
      $('m-pull').disabled = false
      return text($('h-err'), `${r.error}\nPress Download again to resume where it stopped.`, 'err')
    }
  }
  $('m-pull').disabled = false
  $('m-pull').classList.add('hidden')
  await loadModels()
})
$('h-go').addEventListener('click', async () => {
  $('h-go').disabled = true
  const r = await window.onboard.hubFinish({ startAtLogin: $('login').checked })
  if (!r.ok) {
    $('h-go').disabled = false
    return text($('h-err'), r.error, 'err')
  }
  checklist = null
  go(S.next)
})

// ---- health (hub PC): the hub's own checklist; a FAIL row blocks Continue
async function runHealth() {
  checklist = null
  text($('hc-msg'), 'Checking...')
  const c = await loadChecklist()
  const box = $('hc-groups')
  box.replaceChildren()
  if (!c) {
    text($('hc-msg'), 'IRIS could not read its own status yet. Press Check again in a few seconds.', 'err')
    $('hc-go').disabled = true
    return
  }
  const gate = S.healthGate(c)
  for (const g of gate.groups) {
    const h = document.createElement('h3')
    h.textContent = g.label
    const ul = document.createElement('ul')
    ul.className = 'rows'
    rows(ul, g.rows, '')
    box.append(h, ul)
  }
  $('hc-go').disabled = !gate.ok
  text($('hc-msg'), gate.ok ? 'Everything IRIS needs is working.' : `${gate.blocking.length} thing(s) need fixing before you continue. Follow the hint next to each, then press Check again.`, gate.ok ? 'ok' : 'err')
}
ENTER.health = runHealth
$('hc-recheck').addEventListener('click', runHealth)
$('hc-go').addEventListener('click', () => go(S.next))

// ---- devices (hub PC, optional): the remote-access switch, Tailscale only
let dvTimer = null
async function loadDevices() {
  const r = await window.onboard.api({ method: 'GET', path: '/api/setup/remote_access' })
  const v = S.devicesView(r && r.ok ? r.body : null)
  text($('dv-text'), v.text)
  $('dv-get').classList.toggle('hidden', v.state !== 'missing')
  $('dv-get').onclick = () => window.onboard.open('https://tailscale.com/download')
  $('dv-row').classList.toggle('hidden', !v.canToggle)
  $('dv-apply').classList.toggle('hidden', !v.canToggle)
  if (v.canToggle) {
    $('dv-on').checked = v.on || !r.body.mode || r.body.mode === 'off'
    return clearInterval(dvTimer)
  }
  clearInterval(dvTimer)
  if (v.state === 'missing' || v.state === 'signed_out') dvTimer = setInterval(loadDevices, 3000) // moves forward by itself once Tailscale is up
}
ENTER.devices = () => {
  text($('dv-msg'), '')
  loadDevices()
}
$('dv-apply').addEventListener('click', async () => {
  $('dv-apply').disabled = true
  const mode = $('dv-on').checked ? 'tailscale' : 'off'
  const r = await window.onboard.api({ method: 'POST', path: '/api/setup/remote_access', body: { mode } })
  if (!r || !r.ok) {
    $('dv-apply').disabled = false
    return text($('dv-msg'), 'Could not change this right now. You can turn it on later in Settings.', 'err')
  }
  if (r.body && r.body.restart_needed !== false) {
    text($('dv-msg'), 'Applying... IRIS restarts for a moment.')
    await window.onboard.hubRestart()
  }
  $('dv-apply').disabled = false
  clearInterval(dvTimer)
  text($('dv-msg'), mode === 'tailscale' ? `Your laptop will find this PC as ${(r.body && r.body.display_name) || 'IRIS'}.` : 'Only this PC can reach IRIS.', 'ok')
  go(S.next)
})

// ---- find my hub (client PC)
let fh = S.findhub.init()
function drawFindHub() {
  const ul = $('f-list')
  ul.replaceChildren()
  const empty = $('f-empty')
  empty.classList.toggle('hidden', fh.phase === 'scanning' || fh.hubs.length > 0)
  if (fh.phase === 'scanning') return text($('f-msg'), 'Looking...')
  if (!fh.hubs.length) {
    const why = { missing: 'Tailscale is not installed on this PC. Install it from tailscale.com and sign in with the account you use on your desktop.', signed_out: 'Tailscale is off on this PC. Turn it on from the icon near the clock.', error: 'IRIS could not check Tailscale.' }[fh.tailscale] || 'IRIS did not find your hub. Is your desktop on, with IRIS running and "Let my other devices reach IRIS" ticked in its Devices settings?'
    text(empty, why)
    const retry = document.createElement('button')
    retry.textContent = 'Look again'
    retry.addEventListener('click', scan)
    empty.append(retry)
  }
  fh.hubs.forEach((h, i) => {
    const c = S.hubCard(h)
    const li = document.createElement('li')
    const b = document.createElement('button')
    b.type = 'button'
    b.className = 'hub'
    b.setAttribute('aria-pressed', String(i === fh.picked))
    const top = document.createElement('span')
    top.className = 'hub-top'
    const name = document.createElement('span')
    name.className = 'hub-name'
    name.textContent = c.name
    const badge = document.createElement('span')
    badge.className = `env ${c.env}`
    badge.textContent = c.badge
    top.append(name, badge)
    const meta = document.createElement('span')
    meta.className = 'hub-meta'
    const addr = document.createElement('span')
    addr.append('Address ')
    const am = document.createElement('span')
    am.className = 'm'
    am.textContent = c.address
    addr.append(am)
    const fp = document.createElement('span')
    fp.append('Key ')
    const fm = document.createElement('span')
    fm.className = 'm'
    fm.textContent = c.fingerprint
    fp.append(fm)
    meta.append(addr, fp)
    b.append(top, meta)
    b.addEventListener('click', () => {
      fh = S.findhub.pick(fh, i)
      drawFindHub()
    })
    li.append(b)
    ul.append(li)
  })
  const hub = fh.picked == null ? null : fh.hubs[fh.picked]
  // the six words need this hub's key AND the typed code, so no words are ever shown before a code exists
  $('f-code').classList.toggle('hidden', !hub)
  const card = hub && S.hubCard(hub)
  $('f-target').textContent = card ? `Connecting to ${card.name} at ${card.address} (${card.envLabel}, key ${card.fingerprint}).` : ''
  $('f-check').classList.toggle('hidden', fh.phase !== 'code')
  $('f-words').classList.toggle('hidden', !hub || fh.phase !== 'words')
  $('f-ready').classList.toggle('hidden', !fh.wordsOk)
  $('f-w').textContent = fh.sasWords ? fh.sasWords.join(' · ') : ''
  text($('f-msg'), '')
}
async function scan() {
  fh = S.findhub.init()
  drawFindHub()
  const r = await window.onboard.discover()
  fh = S.findhub.found(fh, r)
  drawFindHub()
}
ENTER.findhub = scan
$('f-check').addEventListener('click', async () => {
  const hub = fh.picked == null ? null : fh.hubs[fh.picked]
  const code = S.findhub.cleanCode($('f-code-in').value)
  if (!hub || !code) return text($('f-msg'), 'Type the 8 letters shown on your desktop.', 'err')
  const r = await window.onboard.sasWords({ pubkey: hub.pubkey, code }) // computed in the main process; nothing is sent to the hub
  fh = S.findhub.showWords(fh, r && r.ok ? r.words : null)
  drawFindHub()
  if (!(r && r.ok)) text($('f-msg'), 'Could not work out the words. Look again for your hub.', 'err')
})
$('f-yes').addEventListener('click', () => {
  fh = S.findhub.confirmWords(fh, true)
  drawFindHub()
})
$('f-no').addEventListener('click', () => {
  fh = S.findhub.confirmWords(fh, false)
  drawFindHub()
  text($('f-msg'), 'Stopped. Nothing was sent. If the words are different, this is not your hub.', 'err')
})
$('f-code-in').addEventListener('input', (e) => {
  if (fh.phase === 'words' || fh.phase === 'ready') { fh = { ...fh, sasWords: null, wordsOk: false, phase: 'code' }; drawFindHub() } // a changed code means different words
  e.target.value = S.findhub.formatCode(e.target.value)
})
$('f-addr').addEventListener('click', (e) => {
  e.preventDefault()
  go((st) => S.goTo(st, 'pairing'))
})
$('f-go').addEventListener('click', async () => {
  const args = S.findhub.args(fh, $('f-code-in').value) // null until the words were confirmed and the code is valid
  if (!args) return text($('f-msg'), 'Type the 8 letters shown on your desktop.', 'err')
  $('f-go').disabled = true
  text($('f-msg'), 'Connecting…')
  const r = await window.onboard.remote(args)
  $('f-go').disabled = false
  if (r.needsRepin) {
    const typed = window.prompt(`HUB KEY CHANGED\n\n${r.error}\n\nOld fingerprint: ${r.oldFingerprint}\nNew fingerprint: ${r.newFingerprint}\n\nOnly if YOU rotated the hub key, type RE-PIN to accept the new key. Anything else cancels.`)
    if (typed !== 'RE-PIN') return text($('f-msg'), 'Cancelled: the hub key changed and the re-pin was not confirmed. The old pin was kept.', 'err')
    const again = await window.onboard.remote({ ...args, repin: typed })
    if (!again.ok) return text($('f-msg'), again.error, 'err')
    return go(S.next)
  }
  if (!r.ok) return text($('f-msg'), r.error, 'err')
  go(S.next)
})

// ---- connectors / privacy: the hub's own checklist, read-only
let checklist = null
async function loadChecklist() {
  if (checklist) return checklist
  const r = await window.onboard.api({ method: 'GET', path: '/api/setup/checklist' })
  if (r && r.ok) checklist = r.body
  return checklist
}
function rows(ul, list, empty) {
  ul.replaceChildren()
  if (!list.length) {
    const li = document.createElement('li')
    li.textContent = empty
    return ul.append(li)
  }
  for (const c of list) {
    const li = document.createElement('li')
    li.textContent = `${c.ok ? 'OK' : 'To do'}: ${c.name}${c.text ? ` - ${c.text}` : ''}${!c.ok && c.hint ? ` (${c.hint})` : ''}`
    ul.append(li)
  }
}
ENTER.connectors = async () => {
  text($('k-msg'), '')
  const c = await loadChecklist()
  if (!c) return text($('k-msg'), 'Could not read the hub status right now. You can connect services later in Settings.', '')
  rows($('k-rows'), S.checklistRows(c, 'connectors'), 'Nothing is connected yet. That is fine.')
}
ENTER.privacy = async () => {
  const c = await loadChecklist()
  rows($('p-rows'), c ? S.checklistRows(c, 'privacy') : [], 'No privacy warnings.')
}

// ---- about me
$('a-save').addEventListener('click', async () => {
  const facts = S.factsFromText($('about-text').value)
  const name = S.cleanName($('about-name').value)
  if (!name.ok) return text($('a-msg'), name.error, 'err')
  if (!facts.length && !name.value) return text($('a-msg'), 'Nothing to save. Add a name or one fact per line, or skip this step.', '')
  $('a-save').disabled = true
  if (name.value) {
    const n = await window.onboard.api({ method: 'PATCH', path: '/api/settings', body: { owner_name: name.value } })
    if (!n || !n.ok) {
      $('a-save').disabled = false
      return text($('a-msg'), (n && n.error) || 'Could not save your name right now. You can set it later in Settings.', 'err')
    }
    if (!facts.length) { $('a-save').disabled = false; return text($('a-msg'), 'Saved your name.', 'ok') }
  }
  const r = await window.onboard.api({ method: 'POST', path: '/api/setup/facts', body: { facts, source: 'onboarding' } })
  $('a-save').disabled = false
  if (!r || !r.ok) return text($('a-msg'), (r && r.error) || 'Could not save right now. You can tell IRIS these things later.', 'err')
  const skipped = (r.body && r.body.skipped && r.body.skipped.length) || 0
  text($('a-msg'), `Saved ${r.body ? r.body.saved : facts.length}.${skipped ? ` ${skipped} line(s) were not saved (too long or not a fact).` : ''}`, 'ok')
  $('about-text').value = ''
})

// ---- samples
ENTER.samples = () => {
  const box = $('sm-list')
  box.replaceChildren()
  for (const s of S.SAMPLES) {
    const b = document.createElement('button')
    b.className = 'sample'
    b.textContent = s
    b.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(s)
        text($('sm-msg'), 'Copied.', 'ok')
      } catch {
        text($('sm-msg'), 'Select the text and copy it yourself.', '')
      }
    })
    box.append(b)
  }
}

// ---- done
// R4-01c: on the hub PC the last screen shows a code for the next device (and the words to compare), not a pointer.
let pcTimer = null
async function showPairCode() {
  clearInterval(pcTimer)
  $('d-pair').classList.add('hidden')
  if (state.role !== 'hub') return
  const r = await window.onboard.pairCode()
  if (!r || !r.ok) return // optional: Settings > Devices still makes one
  $('d-pair').classList.remove('hidden')
  text($('d-code'), r.code)
  text($('d-words'), r.words.join(' · '))
  text($('d-pmsg'), r.reachable ? '' : 'Other devices can only find this PC after you turn on "Let my other devices reach IRIS" in Settings.', r.reachable ? '' : 'err')
  pcTimer = setInterval(async () => {
    const c = await window.onboard.pairCodeCheck()
    if (c && c.status === 'connected') {
      clearInterval(pcTimer)
      text($('d-pmsg'), c.device ? `${c.device} is connected.` : 'Your laptop is connected.', 'ok')
    } else if (c && (c.status === 'expired' || c.status === 'cancelled')) {
      clearInterval(pcTimer)
      text($('d-pmsg'), 'This code ran out. Press New code.', 'err')
    }
  }, 5000)
}
$('d-newcode').addEventListener('click', showPairCode)
ENTER.done = () => {
  state = { ...state, done: S.progress(state).map((p) => p.id) }
  save()
  showPairCode()
}
$('d-go').addEventListener('click', () => {
  clearInterval(pcTimer)
  try {
    localStorage.removeItem(S.KEY)
  } catch {
    /* nothing stored */
  }
  window.onboard.done()
})

render()
