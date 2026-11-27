import { useEffect, useRef, useState } from 'react'
import OrbHero from './OrbHero'
import Caption from './Caption'
import AmbientReply from './AmbientReply'
import { StepRibbon } from './Steps'
import { ThreadPreview } from '../views/ConversationsView'
import ConfirmCard from './ConfirmCard'
import DeviceRequestCard from './DeviceRequestCard'
import ProactiveCard from './ProactiveCard'
import InputBar from './InputBar'
import WindowBar from './WindowBar'
import HealthBanner from './HealthBanner'
import AlarmCard from './AlarmCard'
import HandoffCard from './HandoffCard'
import OnboardingCard from './OnboardingCard'
import LiveMini from './LiveMini'
import { sendWithLive } from '../lib/liveStore'
import { TodayCompact, AwayLine, useDigest } from '../views/TodayView'
import { useApi } from '../lib/useApi'
import { onboardingDone } from '../lib/today'
import { ambientReplyMode, ambientOrbSize } from '../lib/exchange'
import { orbPresentation, isNight, ambientSlot, moreLine, REST_AFTER_MS, FAIL_FLASH_MS } from '../lib/orb'
import { sanitizeText, STATE_COLOR } from '../lib/util'
import { actions, deriveOrbState, currentTask, getState, useStore } from '../lib/store'

const RIBBON_LINGER_MS = 9000
// Colour comes from the theme tokens so light draws the dark hue variants; failed is red.
const HUE_COLOR = { ...STATE_COLOR, failed: 'rgb(var(--st-fail))' }

function useLingeringTask() {
  const task = useStore(currentTask)
  const [, tick] = useState(0)
  const finished = task && task.status !== 'running'
  const age = finished ? Date.now() - Date.parse(task.finishedAt || 0) : 0
  useEffect(() => {
    if (!finished) return
    const left = RIBBON_LINGER_MS - age
    if (left <= 0) return
    const t = setTimeout(() => tick((n) => n + 1), left + 50)
    return () => clearTimeout(t)
  }, [finished, age, task?.id])
  if (!task || !task.steps.length) return null
  if (finished && age > RIBBON_LINGER_MS) return null
  return task
}

// Orb diameter follows the space the layout actually leaves it (232 px, smaller when the window is short), so the one
// card in the slot compresses the orb instead of overlapping it.
function useFit(ref) {
  const [size, setSize] = useState(180)
  useEffect(() => {
    const el = ref.current
    if (!el) return
    const ro = new ResizeObserver(([entry]) => {
      const h = entry.contentRect.height
      const cap = window.innerHeight < 720 ? 160 : 232
      setSize(Math.round(Math.max(88, Math.min(cap, h - 128))))
    })
    ro.observe(el)
    return () => ro.disconnect()
  }, [ref])
  return size
}

// Rest: after 60 s of Ready the orb stops breathing. Anything else, or new activity, wakes it.
function useRest(state, activityKey) {
  const [rest, setRest] = useState(false)
  useEffect(() => {
    setRest(false)
    if (state !== 'idle') return
    const t = setTimeout(() => setRest(true), REST_AFTER_MS)
    return () => clearTimeout(t)
  }, [state, activityKey])
  return rest
}

// A failed turn is red for two seconds, then the orb goes back to Ready.
function useFailFlash(replyError) {
  const [on, setOn] = useState(false)
  useEffect(() => {
    if (!replyError) return setOn(false)
    setOn(true)
    const t = setTimeout(() => setOn(false), FAIL_FLASH_MS)
    return () => clearTimeout(t)
  }, [replyError])
  return on
}

function useNight() {
  const connected = useStore((s) => s.connected)
  const settings = useApi('/api/settings', { poll: 300000, enabled: connected })
  const [, tick] = useState(0)
  useEffect(() => {
    const t = setInterval(() => tick((n) => n + 1), 60000) // quiet hours start and end on their own
    return () => clearInterval(t)
  }, [])
  return isNight(settings.data && !settings.missing ? settings.data : null)
}

const openNeedsYou = () => {
  if (getState().mode !== 'command') actions.setMode('command')
  actions.setView('needs')
}

export default function Ambient({ input }) {
  const baseOrb = useStore(deriveOrbState)
  const connected = useStore((s) => s.connected)
  const sending = useStore((s) => s.sending)
  const confirmations = useStore((s) => s.confirmations)
  const deviceRequests = useStore((s) => s.deviceRequests)
  const cards = useStore((s) => s.cards)
  const utterance = useStore((s) => s.utterance)
  const replyText = useStore((s) => s.replyText)
  const replyError = useStore((s) => s.replyError)
  const lingering = useLingeringTask()
  const replyShown = useStore((s) => Boolean(s.replyReveal && s.replyText))
  const failed = useFailFlash(replyError)
  const orb = baseOrb === 'idle' && failed ? 'failed' : baseOrb
  const night = useNight()
  const rest = useRest(orb, `${replyText}|${utterance}`)
  const pres = orbPresentation(orb, { night })
  const digest = useDigest()

  // One slot, one card: the oldest pending decision; anything else waits in Needs you.
  const approvals = useStore((st) => st.approvals)
  const quarantine = useStore((st) => st.quarantine)
  const slot = ambientSlot({ confirmations, deviceRequests, cards, approvals, quarantine })
  const hasStack = slot.kind !== null || slot.more > 0
  // The step line yields to an approval (which carries its own story) and to a finished task whose answer is on screen.
  const task = lingering && confirmations.length === 0 && (lingering.status === 'running' || !replyShown) ? lingering : null
  const runningStep = task?.status === 'running' ? [...task.steps].reverse().find((s) => s.status === 'running') || task.steps[task.steps.length - 1] : null
  const fitRef = useRef(null)
  const fit = useFit(fitRef)
  const [expanded, setExpanded] = useState(false)
  const sticky = useRef(false) // a turn that went to the reading panel stays there while it streams
  const thread = useStore((s) => s.thread)
  const resumed = useStore((s) => Boolean(s.conversation?.resumed))
  // A resumed conversation shows where it left off until the next exchange begins.
  const showHistory = resumed && thread.length > 0 && !replyShown && !sending && !hasStack
  const showEmpty = thread.length === 0 && !replyShown && !sending && !hasStack && !task
  const offline = orb === 'disconnected'
  if (!replyText) sticky.current = false
  const mode = offline ? 'none' : ambientReplyMode(replyText, { sticky: sticky.current })
  if (mode === 'reading') sticky.current = true
  const reading = mode === 'reading'
  useEffect(() => { if (!reading) setExpanded(false) }, [reading])
  const size = ambientOrbSize(fit, { reading, expanded })

  return (
    <div className="relative flex h-full flex-col bg-ink-0" data-orb-state-root={orb}>
      <div
        className="orb-wash pointer-events-none absolute inset-x-0 top-0 h-[60%]"
        style={{ '--orb-wash': HUE_COLOR[orb], opacity: night ? 0.5 : 1 }}
        aria-hidden="true"
      />
      <WindowBar />
      <HealthBanner className="relative mx-auto w-full max-w-[380px] shrink-0 px-5" />

      <main className="relative flex min-h-0 flex-1 flex-col items-center overflow-y-auto px-6 max-md:px-4" data-testid="ambient-main">
        <div ref={fitRef} className={`flex w-full flex-1 flex-col items-center gap-3 pb-3 ${reading ? 'min-h-0 justify-start pt-1' : 'min-h-fit justify-center pt-6'}`}>
          <div className={`flex shrink-0 items-center gap-3 ${reading ? 'flex-row' : 'flex-col'}`} data-testid="ambient-presence">
            <OrbHero orbState={orb} size={size} night={night} rest={rest} />
            <div className="flex h-5 items-center gap-2 text-small font-medium" aria-live="polite">
              <span className="orb-label transition-colors duration-200" style={{ color: HUE_COLOR[orb] }} data-orb-hue={pres.hue}>{pres.label}</span>
            </div>
          </div>
          {!offline && !reading && replyShown && !replyError && utterance && (
            <p className="max-w-[360px] text-center text-body text-tx-3 [overflow-wrap:anywhere]" data-testid="ambient-heard">You said: {'“'}{sanitizeText(utterance).slice(0, 120)}{'”'}</p>
          )}
          {reading ? (
            <AmbientReply expanded={expanded} onToggle={() => setExpanded((e) => !e)} />
          ) : (
            <div className="mt-1 flex min-h-[64px] w-full max-w-[360px] items-start justify-center">
              {!offline && <Caption night={night} />}
            </div>
          )}
          {runningStep && (
            <p className="flex max-w-[360px] items-center gap-2 text-small text-tx-2 [overflow-wrap:anywhere]" data-testid="ambient-stepline">
              <span className="spin inline-block h-3 w-3 shrink-0 rounded-full border-2 border-st-idle/25 border-t-st-idle" aria-hidden="true" />
              {sanitizeText(runningStep.title)}
            </p>
          )}
          {showEmpty && (onboardingDone() ? <TodayCompact className="w-full max-w-[360px]" /> : <OnboardingCard compact className="w-full max-w-[360px]" />)}
          {showHistory && (
            <div className="fadein w-full max-w-[360px] rounded-card border border-[var(--line)] bg-ink-1/60 px-4 py-3">
              <p className="mb-2 text-micro text-tx-3">Picking up where you left off</p>
              <ThreadPreview thread={thread} max={3} />
            </div>
          )}
        </div>

        {task && task.status !== 'running' && (
          <div className="mb-3 w-full max-w-[380px] shrink-0 rounded-card border border-[var(--line)] bg-ink-1/70 p-3">
            <StepRibbon task={task} limit={2} />
          </div>
        )}
      </main>

      <footer data-testid="ambient-composer" className="relative z-10 flex shrink-0 flex-col bg-ink-0 items-center gap-2.5 pb-[max(1.25rem,env(safe-area-inset-bottom))] pt-1 pl-[max(1.25rem,env(safe-area-inset-left))] pr-[max(1.25rem,env(safe-area-inset-right))]">
        <div className="w-full max-w-[380px] empty:hidden"><AlarmCard /></div>
        <div className="w-full max-w-[380px] empty:hidden"><HandoffCard /></div>
        {hasStack && (
          <div className="flex max-h-[46dvh] w-full max-w-[380px] flex-col gap-2 overflow-y-auto" data-testid="ambient-slot">
            {slot.kind === 'confirm' && <ConfirmCard key={confirmations[slot.index].requestId} c={confirmations[slot.index]} compact />}
            {slot.kind === 'device' && <DeviceRequestCard key={deviceRequests[slot.index].user_code} r={deviceRequests[slot.index]} />}
            {slot.kind === 'proactive' && <ProactiveCard key={cards[slot.index].id} card={cards[slot.index]} />}
            {(slot.more > 0 || slot.updates > 0) && (
              <p className="text-center text-small text-tx-3" data-testid="ambient-more">
                {moreLine(slot.more, slot)} · <button className="press hov text-st-idle" onClick={openNeedsYou}>Open Needs you</button>
              </p>
            )}
          </div>
        )}
        <LiveMini />
        <AwayLine digest={digest} className="w-full max-w-[380px] justify-center" />
        <div className="w-full max-w-[380px]">
          <InputBar
            open={input.open}
            seed={input.seed}
            onOpen={input.openWith}
            onClose={input.close}
            onSend={sendWithLive}
            disabled={!connected || sending}
            connected={connected}
          />
        </div>
      </footer>
    </div>
  )
}
