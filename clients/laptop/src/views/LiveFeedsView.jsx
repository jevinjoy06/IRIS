import { useState } from 'react'
import { actions, useStore } from '../lib/store'
import { api } from '../lib/rest'
import { useApi } from '../lib/useApi'
import { config } from '../lib/config'
import { hubUnreachable, displayUrl } from '../lib/health'
import {
  STRICT_BADGE, STRICT_NOTE, KILL_TITLE, KILL_OFF, KILL_ON, KILL_OFF_EFFECT, KILL_UNKNOWN, COND_MAX, MAX_WATCHES_SHOWN,
  sideDown, normalizeStatus, normalizeFeeds, alertCards, minutesLeft, createError,
} from '../lib/liveIngest'
import { ViewHeader, Loading, ErrorNote, Empty, Chip, Switch, BTN, FIELD } from './parts'

// Live feeds: the owner's control surface for live ingest. Every string from the hub is rendered as plain React text
// (never as markup). Content derived from a video is badged as untrusted. See docs/plans/2026-11-20-live-ingest-design.md.

function Section({ title, id, children, note }) {
  return (
    <section aria-labelledby={id} className="mb-8">
      <h3 id={id} className="text-lead text-tx [overflow-wrap:anywhere]">{title}</h3>
      {note && <p className="mt-1 max-w-prose text-small text-tx-3">{note}</p>}
      <div className="mt-3">{children}</div>
    </section>
  )
}

export function KillSwitch({ enabled, known, busy, onChange }) {
  return (
    <div className="rounded-card border border-[var(--line-strong)] p-4" data-testid="kill-switch" data-state={!known ? 'unknown' : enabled ? 'on' : 'off'}>
      <div className="flex items-start gap-3">
        <div className="min-w-0 flex-1">
          <p className="text-body text-tx">{KILL_TITLE}</p>
          <p className="mt-1 max-w-prose text-small leading-relaxed text-tx-2" data-testid="kill-copy">{!known ? KILL_UNKNOWN : enabled ? KILL_ON : KILL_OFF}</p>
          {known && enabled && <p className="mt-1 max-w-prose text-small text-tx-3">{KILL_OFF_EFFECT}</p>}
        </div>
        <Switch on={known && enabled} onChange={onChange} label={KILL_TITLE} disabled={!known || busy} />
      </div>
    </div>
  )
}

export function StrictBadge() {
  return <span className="inline-block rounded-full border border-st-acting/35 px-2 py-[1px] align-middle text-micro text-st-acting" data-testid="strict-badge" title={STRICT_NOTE}>{STRICT_BADGE}</span>
}

export function AlertCard({ card }) {
  return (
    <li className="rounded-card border border-[var(--line)] p-3" data-testid="live-alert">
      <div className="flex flex-wrap items-center gap-2">
        <p className="min-w-0 flex-1 text-small text-tx-2 [overflow-wrap:anywhere]">{card.title}</p>
        <StrictBadge />
      </div>
      <p className="mt-1.5 text-body text-tx [overflow-wrap:anywhere]" dir="auto">{card.body}</p>
      <p className="mt-1 text-micro text-tx-3">{STRICT_NOTE}</p>
    </li>
  )
}

export function WatchRow({ w, now, onPause, onResume, onDelete, canWrite }) {
  const left = minutesLeft(w.until, now)
  const paused = w.status === 'paused'
  const live = w.status === 'active' || paused
  const state = paused ? `Paused${w.pausedReason ? `: ${w.pausedReason}` : ''}` : live ? 'Watching' : w.status === 'done' ? 'Finished' : 'Stopped'
  return (
    <li className="rounded-card border border-[var(--line)] p-3" data-testid="live-watch">
      <div className="flex flex-wrap items-start gap-x-3 gap-y-1">
        <div className="min-w-0 flex-1 basis-56">
          <p className="text-body text-tx [overflow-wrap:anywhere]" dir="auto">{w.feed}</p>
          <p className="text-small text-tx-2 [overflow-wrap:anywhere]" dir="auto">Waiting for: {w.condition}</p>
          <p className="mt-0.5 text-micro text-tx-3">
            {state}{live && left != null ? ` · ${left} min left` : ''} · {w.checks}{w.maxChecks ? ` of ${w.maxChecks}` : ''} checks · {w.alerts} alert{w.alerts === 1 ? '' : 's'}
          </p>
        </div>
        <div className="flex items-center gap-1.5">
          {live && (paused
            ? <button className={BTN} disabled={!canWrite} onClick={() => onResume(w.id)} aria-label={`Resume watch on ${w.feed}`}>Resume</button>
            : <button className={BTN} disabled={!canWrite} onClick={() => onPause(w.id)} aria-label={`Pause watch on ${w.feed}`}>Pause</button>)}
          <button className={BTN} disabled={!canWrite} onClick={() => onDelete(w.id)} aria-label={`Delete watch on ${w.feed}`}>Delete</button>
        </div>
      </div>
    </li>
  )
}

export function FeedRow({ f, enabled, canWrite, onCreate, creating }) {
  const [open, setOpen] = useState(false)
  const [cond, setCond] = useState('')
  const can = enabled && f.frames && f.watchAllowed
  const fid = `watch-${f.id.replace(/[^a-z0-9_-]/gi, '_')}`
  const submit = (e) => {
    e.preventDefault()
    if (!cond.trim()) return
    onCreate(f.id, cond.trim()).then((ok) => { if (ok) { setCond(''); setOpen(false) } })
  }
  return (
    <li className="rounded-card border border-[var(--line)] p-3" data-testid="live-feed">
      <div className="flex flex-wrap items-start gap-x-3 gap-y-1">
        <div className="min-w-0 flex-1 basis-56">
          <p className="text-body text-tx [overflow-wrap:anywhere]" dir="auto">{f.name}</p>
          <p className="text-small text-tx-3 [overflow-wrap:anywhere]" dir="auto">{[f.place, f.provider].filter(Boolean).join(' · ')}</p>
          <div className="mt-1"><Chip tone={f.frames ? 'ok' : 'plain'}>{f.frames ? 'IRIS can look' : `View only${f.reason ? `: ${f.reason}` : ''}`}</Chip></div>
        </div>
        {f.frames && (
          <button className={BTN} aria-expanded={open} aria-controls={fid} disabled={!can || !canWrite} onClick={() => setOpen((o) => !o)}
            title={!enabled ? 'Turn on live feeds first' : !f.watchAllowed ? 'Watching this feed is switched off' : undefined}>
            Watch for…
          </button>
        )}
      </div>
      {open && can && (
        <form id={fid} className="mt-3 flex flex-wrap items-center gap-2" onSubmit={submit}>
          <label className="sr-only" htmlFor={`${fid}-in`}>What should IRIS watch for on {f.name}?</label>
          <input id={`${fid}-in`} className={`${FIELD} min-w-0 flex-1 basis-56`} maxLength={COND_MAX} value={cond} onChange={(e) => setCond(e.target.value)}
            placeholder="e.g. the rocket lifts off, it starts snowing" autoFocus />
          <button className={BTN} type="submit" disabled={creating || !cond.trim()}>{creating ? 'Starting…' : 'Start watch'}</button>
        </form>
      )}
    </li>
  )
}

function LinkNote({ side, error, onRetry }) {
  if (!side) return null
  if (side === 'link') {
    const d = hubUnreachable(config.hubUrl)
    return (
      <ErrorNote className="mb-4">
        {d.title}. {d.body} Whether live feeds are on is unknown until it is back; nothing here is shown as off.{' '}
        {onRetry && <button className={BTN} onClick={onRetry}>Retry</button>}
      </ErrorNote>
    )
  }
  return (
    <ErrorNote className="mb-4">
      The hub is reachable ({displayUrl(config.hubUrl)}) but could not load live feeds{error ? `: ${error}` : ''}. The problem is on the hub, not your connection.{' '}
      {onRetry && <button className={BTN} onClick={onRetry}>Retry</button>}
    </ErrorNote>
  )
}

// Presentational: everything arrives as props so it can be rendered (and tested) without a hub.
export function LiveFeedsPanel({ side = null, loading = false, status, feeds, alerts, now = Date.now(), busy = false, creating = false, error = null, notice = null, canWrite = true, onToggle, onCreate, onPause, onResume, onDelete, onStop, onRetry }) {
  const known = !side && !loading
  const enabled = known && status.enabled
  const watches = status.watches.slice(0, MAX_WATCHES_SHOWN)
  const running = status.watches.some((w) => w.status === 'active' || w.status === 'paused')
  return (
    <div className="fadein h-full overflow-y-auto pb-10">
      <ViewHeader title="Live feeds" note="Public live feeds IRIS can look at when you ask. Off by default." />
      <div className="max-w-col px-8">
        <LinkNote side={side} error={error} onRetry={onRetry} />
        {error && !side && <ErrorNote className="mb-4">{error}</ErrorNote>}
        {notice && <p role="status" className="mb-4 text-small text-tx-2 [overflow-wrap:anywhere]">{notice}</p>}
        <div className="mb-8">
          <KillSwitch enabled={enabled} known={known} busy={busy || !canWrite} onChange={onToggle} />
          {enabled && running && <button className={`${BTN} mt-2`} onClick={onStop}>Stop everything now</button>}
          {known && !status.enabled && status.reason && <p className="mt-2 text-small text-tx-3 [overflow-wrap:anywhere]">{status.reason}</p>}
        </div>

        <Section title="Feeds" id="live-feeds-h" note="Only feeds whose terms allow analysis can be looked at. Others can be viewed in Live but not analysed.">
          {loading ? <Loading /> : feeds.length === 0 ? (
            <Empty title="No feeds to show" body={side ? 'The feed list could not be loaded.' : 'This hub lists no live feeds yet.'} />
          ) : (
            <ul className="space-y-2" aria-label="Feeds">
              {feeds.map((f) => <FeedRow key={f.id} f={f} enabled={enabled} canWrite={canWrite} creating={creating} onCreate={onCreate} />)}
            </ul>
          )}
        </Section>

        <Section title="Active watches" id="live-watches-h" note="A watch tells you once when what you described shows up. It cannot do anything else. It ends by itself, and when the hub restarts.">
          {watches.length === 0 ? <p className="text-small text-tx-3">No watches.</p> : (
            <ul className="space-y-2" aria-label="Watches">
              {watches.map((w) => <WatchRow key={w.id} w={w} now={now} canWrite={canWrite} onPause={onPause} onResume={onResume} onDelete={onDelete} />)}
            </ul>
          )}
          {status.watches.length > MAX_WATCHES_SHOWN && <p className="mt-2 text-small text-tx-3">{status.watches.length - MAX_WATCHES_SHOWN} more not shown.</p>}
        </Section>

        <Section title="Recent alerts" id="live-alerts-h" note="Kept only while this window is open.">
          {alerts.length === 0 ? <p className="text-small text-tx-3">No alerts yet.</p> : (
            <ul className="space-y-2" aria-label="Alerts">{alerts.map((c) => <AlertCard key={c.id} card={c} />)}</ul>
          )}
        </Section>
      </div>
    </div>
  )
}

export default function LiveFeedsView() {
  const connected = useStore((s) => s.connected)
  const feedCards = useStore((s) => s.feed)
  const st = useApi('/api/live-ingest/status', { poll: 5000 })
  const fd = useApi('/api/live-ingest/feeds')
  const [busy, setBusy] = useState(false)
  const [creating, setCreating] = useState(false)
  const [msg, setMsg] = useState({ error: null, notice: null })
  const failed = st.error ? st : fd.error ? fd : null
  const side = sideDown({ connected, res: failed })
  const act = async (path, opts, done) => {
    setBusy(true)
    const r = await api(path, opts)
    setBusy(false)
    setMsg(r.ok ? { error: null, notice: done || null } : { error: createError(r), notice: null })
    await Promise.all([st.reload(), fd.reload()])
    return r.ok
  }
  const retry = () => { actions.reconnect(); st.reload(); fd.reload() }
  const patch = (on) => act('/api/settings', { method: 'PATCH', body: { live_ingest_enabled: !!on } }, on ? 'Live feeds are on.' : 'Live feeds are off. Watches stopped and pictures cleared.')
  return (
    <LiveFeedsPanel
      side={side} loading={st.loading && !st.data} status={normalizeStatus(st.data)} feeds={normalizeFeeds(fd.data)} alerts={alertCards(feedCards)}
      busy={busy} creating={creating} error={msg.error || (side === 'hub' ? failed.error : null)} notice={msg.notice}
      onToggle={patch}
      onCreate={async (feed, condition) => {
        setCreating(true)
        const ok = await act('/api/live-ingest/watches', { method: 'POST', body: { feed, condition } }, 'Watch started. IRIS will tell you once.')
        setCreating(false)
        return ok
      }}
      onPause={(id) => act(`/api/live-ingest/watches/${encodeURIComponent(id)}/pause`, { method: 'POST', body: {} })}
      onResume={(id) => act(`/api/live-ingest/watches/${encodeURIComponent(id)}/resume`, { method: 'POST', body: {} })}
      onDelete={(id) => act(`/api/live-ingest/watches/${encodeURIComponent(id)}`, { method: 'DELETE' }, 'Watch deleted.')}
      onStop={() => act('/api/live-ingest/stop', { method: 'POST', body: {} }, 'Everything stopped and pictures cleared.')}
      onRetry={retry}
    />
  )
}
