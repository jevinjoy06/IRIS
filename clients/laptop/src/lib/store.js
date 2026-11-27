import { useSyncExternalStore } from 'react'
import { HubClient } from './hub'
import { isElectron } from './config'
import { api } from './rest'
import { outcomeOfEvent, settleStep, stepStatusOf } from './outcome'
import { needsCount } from './orb'
import { AUTONOMY_TYPES, applyAutonomyMessage, initialSlices } from './autonomy'
import { applyPlanEvent, parseTtl, planAnswer } from './plan'
import { needsCount as badgeCount } from './needs'
import { showUndo, memoryToastText, UNDO_FAILED } from './undoToast'
import { forgetRequest } from './memoryChip'
import { addVisibleTime, expired, feedbackMessage, openAllowed, shouldToast } from './cards'

// Hand-rolled store: one immutable state object, subscribe/notify, plus a
// selector hook on useSyncExternalStore. All hub protocol handling lives here
// so views stay declarative.

export const hub = new HubClient()

const MAX_ACTIVITY = 400
const MAX_TASKS = 40
const AUDIO_WAIT_MS = 4000

const savedMode = (() => {
  try {
    const startIn = JSON.parse(localStorage.getItem('iris.prefs') || '{}').startIn
    if (startIn === 'ambient' || startIn === 'command') return startIn
    return localStorage.getItem('iris.mode') === 'command' ? 'command' : 'ambient'
  } catch {
    return 'ambient'
  }
})()

function loadPrefs() {
  const d = { theme: 'system', fontScale: 1, startIn: 'last', earcons: true }
  try {
    const p = JSON.parse(localStorage.getItem('iris.prefs') || '{}')
    return {
      theme: ['system', 'dark', 'light'].includes(p.theme) ? p.theme : d.theme,
      fontScale: [0.9, 1, 1.1, 1.25].includes(p.fontScale) ? p.fontScale : d.fontScale,
      startIn: ['last', 'ambient', 'command'].includes(p.startIn) ? p.startIn : d.startIn,
      earcons: p.earcons !== false,
    }
  } catch {
    return d
  }
}

// Theme ('system' follows the OS) and text size, applied to <html>.
export function applyPrefs(prefs) {
  if (typeof document === 'undefined') return
  const dark = typeof matchMedia === 'function' ? matchMedia('(prefers-color-scheme: dark)').matches : true
  const theme = prefs.theme === 'system' ? (dark ? 'dark' : 'light') : prefs.theme
  document.documentElement.dataset.theme = theme
  document.documentElement.style.setProperty('--ui-scale', String(prefs.fontScale))
}

let state = {
  connected: false,
  // connection health (drives the onboarding / error banner)
  everConnected: false,
  lastCloseCode: null, // 4401 etc. until the hub proves it accepted us
  retryAt: null, // epoch ms of the next automatic reconnect
  silentTurns: 0, // consecutive replies that arrived without audio
  hubState: 'idle', // from `state` events
  // local turn flags (preserved from the original client)
  sending: false,
  streaming: false,
  working: false,
  speaking: false,
  awaitingAudio: false,
  // caption
  utterance: '',
  replyText: '',
  replyReveal: false,
  replyError: false,
  // autonomy
  tasks: [], // newest first
  activity: [],
  cards: [], // visible proactive cards
  feed: [], // every proactive card seen (newest first)
  devices: [],
  deviceRequests: [], // pending 'new device wants access' cards (admin only)
  labsEnabled: false, // Labs switch (published by the shell from /api/labs): Labs-only routes are not polled while it is off
  pairRedeemed: null, // {ticket_id, device_name}: the hub's push when a Pair a device code is redeemed
  grantsRev: 0, // bumps when grants change so the access panel reloads
  confirmations: [],
  ...initialSlices(), // autonomy refresh: autonomy, goals, approvals, digest, quarantine, undo
  // conversation continuity: the hub's live thread, mirrored on every device
  conversation: null, // { sessionId, label, devices, resumed }
  thread: [], // [{ id, role, text, device, at }] oldest first
  conversationsRev: 0, // bumped when the list should refetch
  quiet: false,
  // hub + Ollama health (polled while connected; see startHealthPoll)
  health: { status: null, system: null, at: 0, error: null },
  // ui
  viewParam: { q: '', scrollTo: '', n: 0 }, // set by the palette so a view can open pre-filtered
  paletteOpen: false,
  statusOpen: false,
  prefs: loadPrefs(),
  mode: savedMode,
  view: 'tasks',
  selectedTaskId: null,
}

applyPrefs(state.prefs)
if (typeof matchMedia === 'function') matchMedia('(prefers-color-scheme: dark)').addEventListener?.('change', () => applyPrefs(state.prefs))
const listeners = new Set()
function setState(patch) {
  state = { ...state, ...(typeof patch === 'function' ? patch(state) : patch) }
  listeners.forEach((l) => l())
}
const subscribe = (l) => {
  listeners.add(l)
  return () => listeners.delete(l)
}
const getState = () => state

export function useStore(selector) {
  return useSyncExternalStore(subscribe, () => selector(state))
}
// ---- helpers ---------------------------------------------------------------

const nowIso = () => new Date().toISOString()
const timers = new Map()
function later(key, ms, fn) {
  clearTimeout(timers.get(key))
  timers.set(key, setTimeout(fn, ms))
}
function cancel(key) {
  clearTimeout(timers.get(key))
  timers.delete(key)
}

function updateTask(id, fn) {
  setState((s) => ({ tasks: s.tasks.map((t) => (t.id === id ? fn(t) : t)) }))
}

function ensureTask(s, id, title, ts) {
  if (s.tasks.some((t) => t.id === id)) return s.tasks
  const task = {
    id,
    title: title || 'Working',
    status: 'running',
    startedAt: ts || nowIso(),
    finishedAt: null,
    plan: null,
    steps: [],
    thoughts: [],
  }
  return [task, ...s.tasks].slice(0, MAX_TASKS)
}

// ---- derived ---------------------------------------------------------------

// The Needs you badge: decisions only (r7 U8). Running plans and info cards do not count.
export const selectNeedsCount = (s) => badgeCount(s)

export function deriveOrbState(s) {
  if (!s.connected) return 'disconnected'
  // Any pending decision (approval, device request, unattended-task confirmation card, queued approval) is Needs you.
  if (needsCount(s) > 0) return 'attention'
  // The "speaking" visual stays reserved for audio that is actually audible.
  if (s.speaking) return 'speaking'
  if (s.hubState === 'attention') return 'attention'
  if (s.hubState === 'listening') return 'listening'
  const running = s.tasks.some((t) => t.status === 'running')
  if (s.hubState === 'acting' || s.working || (running && s.hubState !== 'idle')) return 'acting'
  if (
    s.hubState === 'thinking' ||
    s.hubState === 'speaking' ||
    s.sending ||
    s.streaming ||
    s.awaitingAudio ||
    running
  )
    return 'thinking'
  return 'idle'
}

export function currentTask(s) {
  return s.tasks.find((t) => t.status === 'running') || s.tasks[0] || null
}

// ---- hub event handlers ----------------------------------------------------

function onActivity(msg) {
  const ev = msg.event
  if (!ev || typeof ev !== 'object') return
  // Replays (REST history, reconnects) must not double-apply step events.
  if (ev.id && state.activity.some((a) => a.id === ev.id)) return
  setState((s) => ({ activity: [...s.activity, ev].slice(-MAX_ACTIVITY) }))
  const tid = ev.task_id
  switch (ev.kind) {
    case 'memory_saved':
    case 'memory_quarantined': {
      // r7 5.5: one toast for a memory save. A held write names nothing; Undo exists only for a saved fact.
      if (Date.now() - (Date.parse(ev.ts) || Date.now()) > 15000) break // a replayed event is history, not news
      const saved = ev.kind === 'memory_saved'
      const id = ev.data?.fact_id
      showUndo({
        text: memoryToastText({ ...ev.data, held: !saved }),
        onUndo: saved && id != null ? async () => {
          const r = await api(forgetRequest(id).path, { method: 'PATCH', body: forgetRequest(id).body })
          return r.ok ? undefined : { ok: false, text: UNDO_FAILED } // a view-only device or a missing fact must not look undone
        } : undefined,
      })
      break
    }
    case 'task_started':
      if (!tid) break
      setState((s) => {
        const tasks = ensureTask(s, tid, ev.title, ev.ts)
        return { tasks: tasks.map((t) => (t.id === tid ? { ...t, title: ev.title || t.title, device: ev.device } : t)) }
      })
      break
    case 'plan':
      if (!tid) break
      setState((s) => ({ tasks: ensureTask(s, tid, ev.title, ev.ts) }))
      updateTask(tid, (t) => ({
        ...t,
        plan: ev.detail || ev.title || null,
        planSteps: Array.isArray(ev.data?.steps) ? ev.data.steps : t.planSteps,
      }))
      break
    case 'step_started':
      if (!tid) break
      setState((s) => ({ tasks: ensureTask(s, tid, null, ev.ts) }))
      updateTask(tid, (t) => ({
        ...t,
        steps: [
          ...t.steps,
          {
            id: ev.id,
            title: ev.title,
            detail: ev.detail,
            device: ev.device,
            tool: ev.tool,
            status: 'running',
            startedAt: ev.ts || nowIso(),
            endedAt: null,
          },
        ],
      }))
      break
    case 'step_result':
      if (!tid) break
      setState((s) => ({ tasks: ensureTask(s, tid, null, ev.ts) }))
      updateTask(tid, (t) => {
        const steps = [...t.steps]
        const ref = ev.data?.step_id
        let idx = ref ? steps.findIndex((x) => x.id === ref) : -1
        if (idx < 0 && ev.tool) idx = steps.map((x) => x.status === 'running' && x.tool === ev.tool).lastIndexOf(true)
        if (idx < 0) idx = steps.map((x) => x.status === 'running').lastIndexOf(true)
        const status = stepStatusOf(ev)
        if (idx >= 0) {
          steps[idx] = {
            ...steps[idx],
            status,
            result: ev.detail || (status === 'ok' ? undefined : ev.title),
            device: ev.device || steps[idx].device,
            endedAt: ev.ts || nowIso(),
            title: steps[idx].title || ev.title,
          }
        } else {
          steps.push({
            id: ev.id,
            title: ev.title,
            detail: ev.detail,
            device: ev.device,
            tool: ev.tool,
            status,
            startedAt: ev.ts || nowIso(),
            endedAt: ev.ts || nowIso(),
          })
        }
        return { ...t, steps }
      })
      break
    case 'thought':
      if (!tid) break
      setState((s) => ({ tasks: ensureTask(s, tid, null, ev.ts) }))
      updateTask(tid, (t) => ({ ...t, thoughts: [...t.thoughts, ev.title || ev.detail].slice(-6) }))
      break
    case 'task_finished':
    case 'task_failed': {
      if (!tid) break
      const outcome = outcomeOfEvent(ev)
      updateTask(tid, (t) => ({
        ...t,
        status: outcome,
        outcome,
        reason: ev.data?.reason || null,
        summary: ev.detail || ev.title,
        finishedAt: ev.ts || nowIso(),
        // Only what the hub itself reported; used to cross-check which snapshot is this task's (lib/checkpoints.js).
        ...(ev.data?.checkpoint?.id != null ? { checkpointId: ev.data.checkpoint.id } : {}),
        ...(Number.isFinite(ev.data?.checkpoint?.files) ? { changedFiles: ev.data.checkpoint.files } : {}),
        steps: t.steps.map((x) => ({ ...x, status: settleStep(x.status, outcome) })),
      }))
      break
    }
    default:
      break // proactive / signal / unknown kinds live in the activity log only
  }
}

function pushCard(card) {
  if (!card || !card.id) return
  setState((s) => {
    if (s.feed.some((c) => c.id === card.id)) return {}
    const entry = { ...card, receivedAt: Date.now(), visibleMs: 0 }
    // Pending confirmations must never be pushed off screen by newer cards.
    const all = [entry, ...s.cards]
    const pending = all.filter((c) => c.kind === 'confirmation')
    const keep = [...pending, ...all.filter((c) => c.kind !== 'confirmation')]
    return { cards: keep.slice(0, Math.max(4, pending.length)), feed: [entry, ...s.feed].slice(0, 100) }
  })
  // Info cards no longer vanish 9 s after arrival: the clock only runs while the card is visible AND the window is
  // focused (tickCards below); sticky / toast / warn / suggest cards stay until the user acts.
  if (shouldToast(card, windowFocused()) && typeof window !== 'undefined') {
    try {
      window.irisNotify?.show({ id: card.id, title: card.title, body: card.body })
    } catch {
      /* notifications are best effort */
    }
  }
}

const windowFocused = () => typeof document === 'undefined' || (document.hasFocus() && document.visibilityState !== 'hidden')

const TICK_MS = 1000
function tickCards() {
  const focused = windowFocused()
  const gone = []
  setState((s) => {
    if (!s.cards.length) return {}
    const cards = s.cards.map((c) => ({ ...c, visibleMs: addVisibleTime(c.visibleMs, { focused }, TICK_MS) }))
    for (const c of cards) if (expired(c, c.visibleMs)) gone.push(c.id)
    return { cards: cards.filter((c) => !gone.includes(c.id)) }
  })
}
if (typeof window !== 'undefined') {
  setInterval(tickCards, TICK_MS)
  // R3-02a: a toast answer. Deny always honoured; Approve only while that request is still the ONLY pending card.
  window.irisConfirmToast?.onAnswer?.((a) => {
    const cards = getState().confirmations
    if (!a || typeof a.requestId !== 'string' || !cards.some((c) => c.requestId === a.requestId)) return
    const only = cards[0]
    // Defence in depth (main already withholds the buttons): a toast may only approve an ordinary, not always-confirm card.
    const approve = a.approved === true && cards.length === 1 && only.foreverGated !== true && ['none', 'low', 'medium'].includes(only.risk)
    actions.respondToConfirmation(a.requestId, approve)
  })
  window.irisNotify?.onClick?.(() => setState({ view: 'proactive', mode: 'command' }))
}

function sendFeedback(card, verdict, until) {
  const msg = feedbackMessage(card, verdict, until)
  if (msg) hub.send(msg)
}

function onAudio(msg) {
  setState({ awaitingAudio: false, replyReveal: true, silentTurns: 0 })
  cancel('audioWait')
  try {
    const binary = atob(msg.data)
    const bytes = new Uint8Array(binary.length)
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i)
    const blob = new Blob([bytes], { type: `audio/${msg.format || 'wav'}` })
    const url = URL.createObjectURL(blob)
    stopAudio()
    const audio = new Audio(url)
    currentAudio = audio
    audio.onplay = () => setState({ speaking: true, replyReveal: true })
    audio.onended = () => {
      setState({ speaking: false })
      URL.revokeObjectURL(url)
    }
    audio.onerror = () => {
      setState({ speaking: false })
      URL.revokeObjectURL(url)
    }
    audio.play().catch(() => setState({ speaking: false }))
  } catch (err) {
    console.error('[audio] decode failed', err)
    setState({ speaking: false })
  }
}

let currentAudio = null
function stopAudio() {
  if (currentAudio) {
    currentAudio.onended = null
    currentAudio.pause()
    currentAudio = null
  }
}

let threadSeq = 0
function pushThread(thread, turn) {
  return [...thread, { id: `t${threadSeq++}`, at: nowIso(), ...turn }].slice(-60)
}

function endLegacyTurnTask() {
  setState((s) => ({
    tasks: s.tasks.map((t) =>
      t.id === '__turn' && t.status === 'running'
        ? { ...t, status: 'done', finishedAt: nowIso(), steps: t.steps.map((x) => ({ ...x, status: x.status === 'running' ? 'ok' : x.status })) }
        : t
    ),
  }))
}

function wire() {
  hub.on('__open', () => setState({ connected: true, everConnected: true, retryAt: null }))
  hub.on('__retry', (msg) => setState({ retryAt: msg.at }))
  // Any real frame from the hub proves the token was accepted.
  hub.on('*', (msg) => {
    if (!msg.type.startsWith('__') && state.lastCloseCode != null) setState({ lastCloseCode: null })
  })
  hub.on('__close', (msg) => {
    stopAudio()
    cancel('audioWait')
    setState((s) => ({
      connected: false,
      lastCloseCode: msg.code ?? s.lastCloseCode,
      sending: false,
      streaming: false,
      working: false,
      speaking: false,
      awaitingAudio: false,
      hubState: 'idle',
      confirmations: [],
      replyText: s.sending || s.streaming ? s.replyText || 'Connection lost' : s.replyText,
      replyError: s.sending || s.streaming ? true : s.replyError,
      replyReveal: s.sending || s.streaming ? true : s.replyReveal,
      tasks: s.tasks.map((t) => (t.status === 'running' ? { ...t, status: 'failed', summary: 'Connection lost', finishedAt: nowIso() } : t)),
    }))
  })

  hub.on('token', (msg) => {
    setState((s) => ({ streaming: true, working: false, replyText: (s.replyText || '') + (msg.text || '') }))
  })
  hub.on('tool_use', (msg) => {
    setState((s) => {
      const hubTask = s.tasks.find((t) => t.status === 'running' && t.id !== '__turn')
      if (hubTask) return { working: true }
      const tasks = ensureTask(s, '__turn', 'Working', nowIso())
      return {
        working: true,
        tasks: tasks.map((t) =>
          t.id === '__turn'
            ? {
                ...t,
                steps: [
                  ...t.steps.map((x) => (x.status === 'running' ? { ...x, status: 'ok' } : x)),
                  { id: crypto.randomUUID(), title: msg.tool, tool: msg.tool, status: 'running', startedAt: nowIso() },
                ],
              }
            : t
        ),
      }
    })
  })
  hub.on('conversation', (msg) => {
    const history = Array.isArray(msg.history) ? msg.history : []
    setState((s) => ({
      conversation: { sessionId: msg.session_id, label: msg.label || null, devices: msg.devices || [], resumed: Boolean(msg.resumed) },
      thread: history.map((h, i) => ({ id: `h${i}`, role: h.role, text: h.text, device: h.device || null, at: h.at })),
      conversationsRev: s.conversationsRev + 1,
      // a fresh thread starts with a clean caption
      ...(history.length === 0 ? { replyText: '', utterance: '', replyReveal: false } : {}),
    }))
  })
  // Another device said something: show it here and wait for the shared reply.
  hub.on('user_message', (msg) => {
    cancel('audioWait')
    setState((s) => ({
      sending: true,
      replyText: '',
      replyReveal: false,
      replyError: false,
      utterance: msg.text || '',
      thread: pushThread(s.thread, { role: 'user', text: msg.text || '', device: msg.device || null }),
    }))
  })
  // Approved/denied on another device: dismiss the card here too.
  hub.on('confirm_resolved', (msg) => {
    setState((s) => ({ confirmations: s.confirmations.filter((c) => c.requestId !== msg.request_id) }))
  })
  hub.on('done', () => {
    endLegacyTurnTask()
    setState((s) => ({
      thread: s.replyText && !s.replyError ? pushThread(s.thread, { role: 'assistant', text: s.replyText, device: null }) : s.thread,
    }))
    setState({ streaming: false, working: false, sending: false, awaitingAudio: true })
    // Bridge text-finished -> audio-arrives. If no audio shows up in time
    // (TTS disabled or failed) reveal the text on its own.
    later('audioWait', AUDIO_WAIT_MS, () =>
      setState((s) => ({ awaitingAudio: false, replyReveal: true, silentTurns: s.silentTurns + 1 })),
    )
  })
  hub.on('error', (msg) => {
    cancel('audioWait')
    endLegacyTurnTask()
    setState((s) => ({
      streaming: false,
      working: false,
      sending: false,
      awaitingAudio: false,
      replyReveal: true,
      replyError: true,
      replyText: msg.text || s.replyText || 'Something went wrong',
    }))
  })
  hub.on('audio', onAudio)
  // The voice pipeline answered a correction without a model turn ("stop", "put that on screen").
  hub.on('repair', (msg) => {
    if (msg.action === 'stop') stopAudio()
    if (msg.action === 'show' && typeof msg.text === 'string' && msg.text) {
      setState({ replyText: msg.text, replyReveal: true, replyError: false })
    }
  })
  hub.on('session_closed', () => setState({ sending: false, streaming: false }))
  hub.on('confirm_required', (msg) => {
    setState((s) => ({
      confirmations: [
        ...s.confirmations.filter((c) => c.requestId !== msg.request_id),
        {
          requestId: msg.request_id,
          command: msg.command,
          targetDevice: msg.target_device,
          risk: msg.risk || null,
          reason: msg.reason || null,
          kindLabel: typeof msg.kind_label === 'string' && msg.kind_label ? msg.kind_label.slice(0, 40) : null,
          whyHuman: typeof msg.why_human === 'string' && msg.why_human ? msg.why_human.slice(0, 300) : null,
          tool: typeof msg.tool === 'string' ? msg.tool : null,
          preview: msg.preview && typeof msg.preview === 'object' ? msg.preview : null,
          // plan-then-approve: a `plan` card (one approval for a whole plan) or a normal card raised off-plan
          kind: typeof msg.kind === 'string' ? msg.kind : null,
          plan: msg.plan && typeof msg.plan === 'object' ? msg.plan : null,
          planContext: msg.plan_context && typeof msg.plan_context === 'object' ? msg.plan_context : null,
          // Only a literal 'task' in the hub's list offers the "this task" choice.
          canScopeTask: Array.isArray(msg.scopes) && msg.scopes.includes('task'),
          foreverGated: msg.forever_gated === true, // always-confirm: shown as such, never batched (lib/approval.js isBatchable)
          undoable: msg.undoable === true ? true : undefined, // only an explicit hub claim ever says "Can undo"
          undoHours: Number.isFinite(msg.undo_hours) ? msg.undo_hours : undefined,
          at: Date.now(),
        },
      ],
    }))
  })
  // Plan events (hub `autonomy` topic): fold into the plan card that is still on screen.
  for (const t of ['plan_step', 'plan_decided', 'plan_closed']) {
    hub.on(t, (msg) =>
      setState((s) => ({
        confirmations: s.confirmations.map((c) => (c.running && c.plan?.plan_id === msg.plan_id ? { ...c, run: applyPlanEvent(c.run, msg) } : c)),
      }))
    )
  }
  hub.on('confirm_required', (msg) => {
    // R3-02a: OS toast (Approve/Deny only when this is the single pending card; the main process also
    // withholds the buttons for risky classes). Shown only while the window is in the background.
    if (typeof document !== 'undefined' && document.hasFocus?.()) return
    const cards = getState().confirmations
    window.irisConfirmToast?.show({
      requestId: msg.request_id, tool: msg.tool, risk: msg.risk, pendingCount: cards.length,
      foreverGated: msg.forever_gated === true,
    })
  })
  hub.on('presence_result', (msg) => setState({ presenceResult: { ok: msg.ok === true, reason: typeof msg.reason === 'string' ? msg.reason : '' } }))
  if (typeof window !== 'undefined') window.irisPresence?.onKey?.(() => hub.send({ type: 'presence_approve' })) // R3-02b: the hub decides; no card id is sent
  hub.on('state', (msg) => {
    if (typeof msg.state === 'string') setState({ hubState: msg.state })
  })
  hub.on('activity', onActivity)
  hub.on('proactive', (msg) => pushCard(msg.card))
  hub.on('alarm_sync', (msg) => window.irisAlarms?.sync(msg.alarms)) // NF-09: the local copy lives in the Electron main process
  hub.on('device_requests', (msg) => setState({ deviceRequests: Array.isArray(msg.requests) ? msg.requests : [] }))
  hub.on('device_request', (msg) => {
    const r = msg.request
    if (!r || !r.user_code) return
    setState((s) => ({ deviceRequests: [r, ...s.deviceRequests.filter((x) => x.user_code !== r.user_code)].slice(0, 20) }))
  })
  hub.on('device_request_resolved', (msg) =>
    setState((s) => ({ deviceRequests: s.deviceRequests.filter((x) => x.user_code !== msg.user_code), grantsRev: s.grantsRev + 1 }))
  )
  hub.on('pair_redeemed', (msg) => setState({ pairRedeemed: { ticket_id: msg.ticket_id, device_name: msg.device_name || null, at: Date.now() } }))
  for (const t of AUTONOMY_TYPES) hub.on(t, (msg) => setState((s) => applyAutonomyMessage(s, msg)))
  hub.on('grants_changed', () => setState((s) => ({ grantsRev: s.grantsRev + 1 })))
  hub.on('devices', (msg) => {
    if (Array.isArray(msg.devices)) setState({ devices: msg.devices })
  })
}
wire()

// Poll /status (Ollama health, model) and /api/system (GPU) while the hub is reachable. Cheap; one timer for the app.
let healthTimer = null
async function pollHealth() {
  if (!state.connected) return
  const [st, sys] = await Promise.all([api('/status'), api('/api/system')])
  setState((s) => ({
    health: {
      status: st.ok ? st.data : st.missing ? s.health.status : s.health.status,
      system: sys.ok && sys.data?.ok !== false ? sys.data : null,
      at: Date.now(),
      error: st.ok || st.missing ? null : st.error,
    },
  }))
}
function startHealthPoll() {
  if (healthTimer) return
  pollHealth()
  healthTimer = setInterval(pollHealth, 10000)
  hub.on('__open', () => pollHealth())
}

// ---- actions ---------------------------------------------------------------

export const actions = {
  connect: () => {
    hub.connect()
    startHealthPoll()
  },
  refreshHealth: () => pollHealth(),
  /** Replace the pending approvals with what the hub says is pending now (it sends no snapshot when a client connects). */
  syncApprovals: (list) => setState((s) => applyAutonomyMessage(s, { type: 'approvals', approvals: list })),
  openPalette: () => setState({ paletteOpen: true, statusOpen: false }),
  closePalette: () => setState({ paletteOpen: false }),
  setStatusOpen: (statusOpen) => setState({ statusOpen }),
  setPrefs(patch) {
    const prefs = { ...state.prefs, ...patch }
    try {
      localStorage.setItem('iris.prefs', JSON.stringify(prefs))
    } catch {
      /* storage unavailable */
    }
    setState({ prefs })
    applyPrefs(prefs)
  },
  markFeedSeen: () => setState((s) => (s.feed.some((c) => !c.seen) ? { feed: s.feed.map((c) => (c.seen ? c : { ...c, seen: true })) } : {})),

  // Approve or deny a pending device (REST; the hub also accepts an `oauth_decision` frame).
  // confirmAdmin: the owner typed ADMIN for a request that asks for administrator access (SA-AUTH-09; the hub refuses without it).
  async decideDevice(userCode, approve, confirmAdmin = false) {
    const r = await api(approve ? '/api/oauth/approve' : '/api/oauth/deny', { method: 'POST', body: { user_code: userCode, ...(approve && confirmAdmin ? { confirm_admin: 'ADMIN' } : {}) } })
    if (r.ok || r.status === 404) setState((s) => ({ deviceRequests: s.deviceRequests.filter((x) => x.user_code !== userCode), grantsRev: s.grantsRev + 1 }))
    return r
  },
  reconnect: () => hub.reconnectNow(),

  sendMessage(text) {
    if (!hub.open) return false
    cancel('audioWait')
    setState((s) => ({
      sending: true,
      replyText: '',
      replyReveal: false,
      replyError: false,
      utterance: text,
      thread: pushThread(s.thread, { role: 'user', text, device: null }),
    }))
    hub.send({ type: 'message', text })
    return true
  },

  // Continue a conversation from the list (hello resume), or start fresh ('new').
  resumeConversation(sessionId) {
    if (!hub.open) return false
    hub.send({ type: 'hello', resume: sessionId })
    return true
  },
  newConversation() {
    if (!hub.open) return false
    hub.send({ type: 'hello', resume: 'new' })
    return true
  },

  // scope: 'once' (default) | 'task'. 'task' is only ever sent with approved === true.
  // rows (batch cards only): the ids left ticked; the hub only ever narrows its own frozen list with them.
  respondToConfirmation(requestId, approved, scope = 'once', rows = null) {
    const msg = { type: 'confirm_response', request_id: requestId, approved }
    if (approved === true && scope === 'task') msg.scope = 'task'
    if (approved === true && Array.isArray(rows)) msg.rows = rows.filter((r) => typeof r === 'string').slice(0, 100)
    hub.send(msg)
    setState((s) => ({ confirmations: s.confirmations.filter((c) => c.requestId !== requestId) }))
  },

  // Plan card answers. 'approve' keeps the SAME card on screen as the running view (expiry countdown, Stop plan);
  // 'stepwise' declines the grant and asks again per call; anything else is a plain deny.
  answerPlan(requestId, plan, kind, { rows = [], ttl } = {}) {
    const a = planAnswer(kind, { rows, ttl })
    const msg = { type: 'confirm_response', request_id: requestId, approved: a.approved }
    if (a.approved === true) {
      msg.rows = a.rows.filter((r) => typeof r === 'string').slice(0, 100)
      msg.ttl_min = a.ttl_min
    } else if (a.scope === 'stepwise') msg.scope = 'stepwise'
    hub.send(msg)
    if (a.approved === true) {
      setState((s) => ({
        confirmations: s.confirmations.map((c) =>
          c.requestId === requestId ? { ...c, running: true, ticked: msg.rows, run: { states: {}, status: 'approved', suspended: false }, expiresAt: Date.now() + parseTtl(a.ttl_min) * 60000 } : c
        ),
      }))
    } else {
      setState((s) => ({ confirmations: s.confirmations.filter((c) => c.requestId !== requestId) }))
    }
  },

  dismissPlan(requestId) {
    setState((s) => ({ confirmations: s.confirmations.filter((c) => c.requestId !== requestId) }))
  },

  // Stop plan: the hub supersedes every remaining pre-approval first (needs a writer credential on this device).
  async stopPlan(planId) {
    const res = await api(`/api/plans/${encodeURIComponent(planId)}/cancel`, { method: 'POST', body: {} })
    if (!res.ok && !res.missing) setState({ replyText: res.error || 'Could not stop the plan.', replyError: true })
    return res.ok
  },

  interrupt() {
    hub.send({ type: 'interrupt', task_id: null })
    stopAudio()
    setState({ speaking: false, awaitingAudio: false })
  },

  setQuiet(quiet) {
    setState({ quiet })
    hub.send({ type: 'set_mode', quiet })
  },

  proactiveAction(cardId, actionId) {
    const card = state.cards.find((c) => c.id === cardId) || state.feed.find((c) => c.id === cardId)
    const act = card?.actions?.find((a) => a.id === actionId)
    if (act?.url) {
      actions.openCardLink(act.url)
      if (card.play) sendFeedback(card, 'acted')
    } else if (card?.play && actionId === 'dismiss') sendFeedback(card, 'dismiss')
    else if (card?.play && actionId !== 'read') sendFeedback(card, 'acted')
    hub.send({ type: 'proactive_action', card_id: cardId, action_id: actionId })
    if (actionId === 'read') return // "Read it to me" keeps the card on screen
    cancel('card:' + cardId)
    setState((s) => ({
      cards: s.cards.filter((c) => c.id !== cardId),
      feed: s.feed.map((c) => (c.id === cardId ? { ...c, handled: actionId } : c)),
    }))
  },

  dismissCard: (id) => {
    const card = state.cards.find((c) => c.id === id) || state.feed.find((c) => c.id === id)
    if (card && card.play) sendFeedback(card, 'dismiss') // the user's x, not an auto-dismiss: the hub learns from it
    dismissCard(id)
  },

  // Feedback row on a card: 'snooze' (hub-side; re-delivered at `until`), 'less', 'never', 'useful'.
  nudgeFeedback(card, verdict, until) {
    sendFeedback(card, verdict, until)
    setState((s) => ({
      feed: s.feed.map((c) =>
        c.id === card.id ? { ...c, feedback: verdict, snoozedUntil: verdict === 'snooze' ? until || Date.now() + 3600_000 : c.snoozedUntil } : c,
      ),
    }))
    if (verdict === 'snooze' || verdict === 'less' || verdict === 'never') dismissCard(card.id)
  },

  // 'open' actions carry a link; only allow-listed https hosts are ever opened (the others stay text).
  openCardLink(url) {
    if (!openAllowed(url)) return false
    if (typeof window !== 'undefined') window.open(url, '_blank', 'noopener,noreferrer')
    return true
  },

  ingestActivity(events) {
    const sorted = [...events].sort((a, b) => (Date.parse(a.ts) || 0) - (Date.parse(b.ts) || 0))
    sorted.forEach((ev) => onActivity({ event: ev }))
  },

  setLabsEnabled: (on) => setState({ labsEnabled: on === true }),
  setView: (view) => setState({ view }),
  goto: (view, p = {}) => setState((s) => ({ view, viewParam: { q: p.q || '', scrollTo: p.scrollTo || '', n: s.viewParam.n + 1 } })),
  bumpConversations: () => setState((s) => ({ conversationsRev: s.conversationsRev + 1 })),
  selectTask: (id) => setState({ selectedTaskId: id }),

  setMode(mode) {
    try {
      localStorage.setItem('iris.mode', mode)
    } catch {
      /* storage unavailable */
    }
    setState({ mode })
    if (isElectron) window.irisWindow.setMode(mode)
  },
  toggleMode() {
    actions.setMode(state.mode === 'ambient' ? 'command' : 'ambient')
  },
}

function dismissCard(id) {
  cancel(`card:${id}`)
  setState((s) => ({ cards: s.cards.filter((c) => c.id !== id) }))
}

export { getState, subscribe }
