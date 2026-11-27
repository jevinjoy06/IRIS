import { useEffect, useState } from 'react'
import { useApi } from '../lib/useApi'
import { api } from '../lib/rest'
import { actions, getState, useStore } from '../lib/store'
import { sections, summary, visible, anyFailed, greeting, needsStrip, awayLine, awaySeen, markAwaySeen, workingOn, doneToday, setupRows } from '../lib/today'
import { sentenceFor, reversibility } from '../lib/approval'
import { undoOpen, writeError } from '../lib/refresh'
import { plainText } from '../lib/autonomy'
import { buildChecklist } from '../lib/onboarding'
import { sanitizeText, sanitizeForDisplay } from '../lib/util'
import { useFetch } from './autonomyParts'
import Icon from '../components/Icon'
import { Loading, RestNote, Empty, Chip, OutsideChip, BTN } from './parts'

// Today (R2-18): the owner's day in one read-only page. The hub fetches every source behind its own timeout, so a slow
// calendar only blanks its own section and says so.
function Section({ s }) {
  return (
    <section className="border-t border-[var(--line)] py-4" aria-labelledby={`today-${s.id}`} data-testid={`today-${s.id}`}>
      <h3 id={`today-${s.id}`} className="mb-2 text-small text-tx-3">{s.title}</h3>
      {s.rows.length > 0 ? (
        <ul className="space-y-1.5">
          {s.rows.filter((r) => r && (r.primary || r.secondary)).map((r) => (
            <li key={r.key} className="flex items-baseline gap-3 text-body">
              <span className="min-w-0 flex-1 text-tx [overflow-wrap:anywhere]">{sanitizeText(r.primary) || 'Untitled'}</span>
              {r.secondary && <span className="max-w-[45%] shrink-0 text-right text-small text-tx-3 tnum [overflow-wrap:anywhere]">{sanitizeText(r.secondary)}</span>}
            </li>
          ))}
        </ul>
      ) : (
        <p className="text-small text-tx-3" role={s.status === 'ok' ? undefined : 'status'}>{s.note || 'Nothing here.'}</p>
      )}
    </section>
  )
}

const DOT = { undo: 'bg-st-ok', no: 'bg-st-fail', unknown: 'bg-tx-3' }

// The one warm thing on the page: every decision waiting, one row each. Review only opens the Needs you page, where the
// full card (exact details, arming, scroll rules) lives; nothing is decided from this strip.
export function NeedsStrip() {
  const confirmations = useStore((s) => s.confirmations)
  const deviceRequests = useStore((s) => s.deviceRequests)
  const cards = useStore((s) => s.cards)
  const approvals = useStore((s) => s.approvals)
  const quarantine = useStore((s) => s.quarantine)
  const strip = needsStrip({ confirmations, deviceRequests, cards, approvals, quarantine }, { clean: sanitizeForDisplay, sentence: sentenceFor, reversibility })
  if (strip.count === 0) return null
  return (
    <section aria-labelledby="today-needs-h" data-testid="needs-strip" className="mt-5 overflow-hidden rounded-card border border-attn/35 bg-ink-alert">
      <div id="today-needs-h" className="flex items-center gap-2 px-4 py-3 text-small font-semibold text-attn">
        <span className="h-1.5 w-1.5 rounded-full bg-attn" aria-hidden="true" />
        {strip.label}
      </div>
      <ul>
        {strip.rows.map((r) => (
          <li key={r.key} className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-4 border-t border-attn/20 px-4 py-3">
            <div className="min-w-0">
              <p className="text-body text-tx [overflow-wrap:anywhere]">{r.title}</p>
              {r.meta && (
                <p className="mt-0.5 flex items-center gap-2 text-micro text-tx-3">
                  <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${DOT[r.level] || DOT.unknown}`} aria-hidden="true" />
                  {r.meta}
                </p>
              )}
            </div>
            <button className={`${BTN} tap`} onClick={() => actions.setView('needs')} aria-label={`Review: ${r.title}`}>Review</button>
          </li>
        ))}
      </ul>
      {strip.more > 0 && (
        <button className="press hov tap block w-full border-t border-attn/20 px-4 py-3 text-left text-small text-st-idle" onClick={() => actions.setView('needs')}>
          {strip.more > 99 ? '99+' : strip.more} more · Open Needs you
        </button>
      )}
    </section>
  )
}

// Latest digest for the away line and Done today (pushed over the 'digest' topic, REST as the fallback).
export function useDigest() {
  const pushed = useStore((s) => s.digest)
  const [res] = useFetch('/api/digest/latest', pushed?.id)
  return pushed || res?.data?.digest || null
}

// "While you were away": shown once. Dismissing it here or in Ambient marks the digest as seen for both.
export function AwayLine({ digest, className = '' }) {
  const line = awayLine(digest)
  const [, bump] = useState(0)
  useEffect(() => {
    const on = () => bump((n) => n + 1)
    window.addEventListener('iris:away-seen', on)
    return () => window.removeEventListener('iris:away-seen', on)
  }, [])
  if (!line || awaySeen(line.id)) return null
  const dismiss = () => {
    markAwaySeen(line.id)
    window.dispatchEvent(new Event('iris:away-seen'))
  }
  return (
    <p className={`flex flex-wrap items-baseline gap-x-2 gap-y-1 text-small text-tx-2 ${className}`} data-testid="away-line">
      <span className="min-w-0 [overflow-wrap:anywhere]">{line.text}</span>
      <button className={`${BTN} tap`} onClick={dismiss}>Got it</button>
    </p>
  )
}

function WorkingOn() {
  const tasks = useStore((s) => s.tasks)
  const running = workingOn(tasks)
  return (
    <section aria-labelledby="today-working-h">
      <h3 id="today-working-h" className="mb-3 text-lead text-tx">IRIS is working on</h3>
      {running.length === 0 ? (
        <p className="text-small text-tx-3">Nothing right now. Ask for something and it shows up here.</p>
      ) : (
        <ul className="space-y-3">
          {running.map((t) => (
            <li key={t.id} className="rounded-card border border-[var(--line)] bg-ink-1 p-4">
              <p className="flex items-center gap-2 text-body text-tx [overflow-wrap:anywhere]">
                <span className="spin inline-block h-3.5 w-3.5 shrink-0 rounded-full border-2 border-st-idle/25 border-t-st-idle" aria-hidden="true" />
                {sanitizeText(t.title)}
              </p>
              {t.steps.length > 0 && (
                <ol className="mt-3 space-y-1 text-small">
                  {t.steps.map((st) => (
                    <li key={st.id} className={`flex items-center gap-2 [overflow-wrap:anywhere] ${st.state === 'now' ? 'text-tx' : 'text-tx-2'}`}>
                      <Icon name={st.state === 'failed' ? 'x' : st.state === 'now' ? 'min' : 'check'} size={12} className={st.state === 'failed' ? 'shrink-0 text-st-fail' : st.state === 'done' ? 'shrink-0 text-st-ok' : 'shrink-0 text-tx-3'} />
                      {sanitizeText(st.title)}
                    </li>
                  ))}
                </ol>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}

function DoneToday({ digest }) {
  const tasks = useStore((s) => s.tasks)
  const [msg, setMsg] = useState('')
  const [undone, setUndone] = useState(() => new Set())
  const { rows, more } = doneToday({ tasks, digest }, undoOpen)
  const undo = async (r) => {
    const res = await api('/api/undo', { method: 'POST', body: { journal_id: r.undo.journal_id } })
    if (res.ok) setUndone((u) => new Set(u).add(r.key))
    setMsg(res.ok ? plainText(res.data?.text || 'Undone.', 200) : res.missing ? 'This hub cannot undo from here yet.' : writeError(res))
  }
  return (
    <section aria-labelledby="today-done-h" className="mt-8">
      <h3 id="today-done-h" className="mb-2 text-lead text-tx">Done today</h3>
      <div aria-live="polite">{msg && <p className="mb-2 text-small text-tx-2">{msg}</p>}</div>
      {rows.length === 0 ? (
        <p className="text-small text-tx-3">Nothing finished yet today.</p>
      ) : (
        <ul>
          {rows.map((r) => (
            <li key={r.key} className="flex items-center gap-3 border-t border-[var(--line)] py-2 text-small">
              <Icon name="check" size={14} className="shrink-0 text-st-ok" />
              <span dir="auto" className="min-w-0 flex-1 truncate text-tx-2" title={plainText(r.text, 300)}>{plainText(r.text, 200)}</span>
              {r.tainted && <OutsideChip />}
              {r.undo && !undone.has(r.key) && <button className={`${BTN} tap`} onClick={() => undo(r)} aria-label={`Undo: ${plainText(r.text, 80)}`}>Undo</button>}
              {undone.has(r.key) && <span className="text-micro text-tx-3">Undone</span>}
            </li>
          ))}
        </ul>
      )}
      {more > 0 && <p className="mt-2 text-micro text-tx-3">{more > 99 ? '99+' : more} more</p>}
    </section>
  )
}

// Finish setting up: one row per unfinished step; the whole block disappears when there is nothing left.
function SetupRows() {
  const connected = useStore((s) => s.connected)
  const devices = useStore((s) => s.devices)
  const hasSpoken = useStore((s) => s.thread.some((t) => t.role === 'user'))
  const doctor = useApi('/api/doctor', { enabled: connected })
  const google = useApi('/api/google/status', { enabled: connected })
  if (!connected) return null
  const rows = setupRows(buildChecklist({ doctor: doctor.data && !doctor.missing ? doctor.data : null, google: google.data && !google.missing ? google.data : null, devices, connected, hasSpoken }))
  if (rows.length === 0) return null
  const run = (a) => {
    if (a.id === 'goto') actions.goto(a.view, { scrollTo: a.scrollTo })
    else if (a.id === 'send') actions.sendMessage(a.text)
  }
  return (
    <section aria-labelledby="today-setup-h" className="mt-8" data-testid="setup-rows">
      <h3 id="today-setup-h" className="mb-2 text-lead text-tx">Finish setting up</h3>
      <ul>
        {rows.map((r) => (
          <li key={r.id} className="flex items-center gap-3 border-t border-[var(--line)] py-2.5">
            <span className="h-4 w-4 shrink-0 rounded-full border border-[var(--line-strong)]" aria-hidden="true" />
            <div className="min-w-0 flex-1">
              <p className="text-body text-tx [overflow-wrap:anywhere]">{r.title}</p>
              <p className="text-micro text-tx-3 [overflow-wrap:anywhere]">{r.body}</p>
            </div>
            {r.action && <button className={`${BTN} tap`} disabled={r.action.disabled} onClick={() => run(r.action)}>{r.action.label}</button>}
          </li>
        ))}
      </ul>
    </section>
  )
}

export default function TodayView() {
  const res = useApi('/api/today', { poll: 60000 })
  const settings = useApi('/api/settings', { poll: 300000 })
  const digest = useDigest()
  const secs = sections(res.data)
  const shown = secs.filter(visible)
  const hidden = secs.filter((s) => !visible(s) && s.status === 'ok')
  const iso = typeof res.data?.date === 'string' ? res.data.date : ''
  const dateLabel = /^\d{4}-\d{2}-\d{2}$/.test(iso)
    ? new Date(`${iso}T12:00:00`).toLocaleDateString(undefined, { weekday: 'long', day: 'numeric', month: 'long' })
    : ''
  const owner = typeof settings.data?.owner_name === 'string' ? sanitizeText(settings.data.owner_name).slice(0, 30) : ''
  return (
    <div className="h-full overflow-y-auto pb-10">
      <div className="flex max-w-col flex-wrap items-end gap-x-4 gap-y-3 px-8 pb-2 pt-2 max-md:px-4">
        <div className="min-w-0 flex-1 basis-64">
          {dateLabel && <p className="text-small text-tx-3">{dateLabel}</p>}
          <h2 className="mt-1 text-display text-tx [overflow-wrap:anywhere]">{greeting(new Date(), owner)}</h2>
        </div>
        <button className={`${BTN} tap`} onClick={() => res.reload?.()} disabled={res.loading}>{res.loading ? 'Refreshing…' : 'Refresh'}</button>
      </div>
      <div className="max-w-col px-8 max-md:px-4">
        <NeedsStrip />
        <AwayLine digest={digest} className="mt-4" />
      </div>
      {res.loading && !res.data ? (
        <Loading />
      ) : res.missing || res.error ? (
        <RestNote res={res} what="Today" />
      ) : (
        <div className="max-w-col px-8 max-md:px-4">
          {anyFailed(res.data) && <p className="mt-4 text-small text-tx-3" role="status">Some sections could not load; the rest are current.</p>}
          <div className="mt-6 grid gap-x-8 gap-y-6 md:grid-cols-[1.15fr_1fr]">
            <div className="min-w-0">
              {shown.length === 0 ? (
                <Empty flush title="Nothing on for today" body="No events, deadlines or alarms. Capture something with Ctrl+Shift+Space." />
              ) : (
                shown.map((s) => <Section key={s.id} s={s} />)
              )}
              {shown.length > 0 && hidden.length > 0 && <p className="mt-3 flex flex-wrap items-center gap-2 text-small text-tx-3">Clear: {hidden.map((s) => <Chip key={s.id}>{s.title}</Chip>)}</p>}
            </div>
            <div className="min-w-0">
              <WorkingOn />
              <DoneToday digest={digest} />
            </div>
          </div>
          <SetupRows />
          <div className="mt-6 flex flex-wrap gap-2">
            <button className={`${BTN} tap`} onClick={() => actions.setView('inbox')}>Open Inbox</button>
          </div>
        </div>
      )}
    </div>
  )
}

// Compact card for the Ambient empty state: one line of counts, a link to the full view.
export function TodayCompact({ className = '' }) {
  const res = useApi('/api/today', { poll: 120000 })
  if (res.missing || res.error || !res.data) return null
  const line = summary(res.data)
  return (
    <div className={`fadein rounded-card border border-[var(--line)] bg-ink-1/60 px-4 py-3 ${className}`} aria-label="Today at a glance">
      <p className="text-micro text-tx-3">Today</p>
      <p className="mt-1 text-body text-tx">{line || 'Nothing on for today.'}</p>
      <button className="press hov mt-2 text-small text-st-idle" onClick={() => { if (getState().mode !== 'command') actions.setMode('command'); actions.setView('today') }}>Open Today</button>
    </div>
  )
}
