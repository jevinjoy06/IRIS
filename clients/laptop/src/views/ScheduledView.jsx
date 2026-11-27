import { useCallback, useEffect, useMemo, useState } from 'react'
import { api } from '../lib/rest'
import { useApi } from '../lib/useApi'
import { useStore, actions } from '../lib/store'
import { adminFromProbe, canWrite, writeError } from '../lib/refresh'
import { EMPTY, TAB_OF, protectionPausedAny, WATCH_NOTE, fromAggregate, fromModules, kindLabel, pauseAction, sortRows, whenLine } from '../lib/scheduled'
import { BTN, Col, Chip, Empty, ErrorNote, Loading, ViewHeader } from './parts'
import { ViewOnlyNote } from './autonomyParts'
import WatchesSection from './WatchesSection'
import AutomationsSection from './AutomationsSection'

// Admin probe shared by the tab bodies that change things (same rule as Goals: the hub enforces, this only hides controls).
function useWritable() {
  const [admin, setAdmin] = useState(null)
  const rev = useStore((s) => s.autonomy.rev)
  useEffect(() => {
    let live = true
    api('/api/approvals?status=pending&limit=1').then((r) => { if (live) setAdmin((a) => adminFromProbe(r) ?? a) })
    return () => { live = false }
  }, [rev])
  const onDenied = useCallback((res) => { if (res?.status === 403 || res?.status === 401) setAdmin(false) }, [])
  return { admin, writable: canWrite(admin), onDenied }
}

// Scheduled > Upcoming: one list of everything IRIS does on its own. Uses /api/scheduled when the hub has it.
export default function ScheduledView() {
  const agg = useApi('/api/scheduled', { poll: 30000 })
  const useModules = agg.missing
  const sch = useApi('/api/schedules', { enabled: useModules })
  const wat = useApi('/api/watches', { enabled: useModules })
  const aut = useApi('/api/automations', { enabled: useModules })
  const { admin, writable, onDenied } = useWritable()
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState('')
  const [asking, setAsking] = useState(null) // `${kind}:${id}` of the protected row waiting for an explicit yes

  const rows = useMemo(() => {
    if (!useModules) return agg.data ? sortRows(fromAggregate(agg.data)) : []
    return sortRows(fromModules({ schedules: sch.data, watches: wat.data, automations: aut.data }))
  }, [useModules, agg.data, sch.data, wat.data, aut.data])
  const loading = useModules ? sch.loading && wat.loading && aut.loading : agg.loading && !agg.data

  const reload = () => { agg.reload(); if (useModules) { sch.reload(); wat.reload(); aut.reload() } }
  const act = async (r, a, confirmed = false) => {
    if (a.confirm && !confirmed) { setAsking(`${r.kind}:${r.id}`); return } // protected: nothing is sent before the owner says yes
    setAsking(null)
    setBusy(`${r.kind}:${r.id}`)
    setErr('')
    const res = await api(a.path, { method: a.method, body: confirmed && a.confirmBody ? a.confirmBody : a.body })
    setBusy('')
    if (!res.ok) { onDenied(res); setErr(writeError(res)) }
    reload()
  }

  return (
    <div className="h-full overflow-y-auto pb-10" data-testid="scheduled">
      <ViewHeader title="Scheduled" note="Everything IRIS does on its own or on a cue, in one place. Pause or resume what you can here." />
      <Col>
        {admin === false && <ViewOnlyNote />}
        <div aria-live="polite">{err && <ErrorNote className="mb-3">{err}</ErrorNote>}</div>
        {!useModules && protectionPausedAny(agg.data) && <p role="status" data-testid="protection-paused" className="mb-3 rounded-card border border-st-acting/35 px-4 py-2.5 text-small text-st-acting">Protection is paused. Resume it below when you are ready.</p>}
        {agg.error && !useModules && <ErrorNote>{agg.error}</ErrorNote>}
        {loading ? <Loading /> : rows.length === 0 ? (
          <Empty flush title={EMPTY.title} body={EMPTY.body} />
        ) : (
          <ul className="space-y-2" aria-label="Scheduled items">
            {rows.slice(0, 200).map((r) => {
              const a = writable ? pauseAction(r) : null
              const key = `${r.kind}:${r.id}`
              return (
                <li key={key} className="flex flex-wrap items-center gap-x-3 gap-y-2 rounded-card border border-[var(--line)] bg-ink-1 px-4 py-3">
                  <div className="min-w-0 flex-1 basis-56">
                    <p dir="auto" className="text-body text-tx [overflow-wrap:anywhere]">{r.title}</p>
                    <p className="mt-0.5 flex flex-wrap items-center gap-1.5 text-small text-tx-3">
                      <Chip tone={r.proposed ? 'warn' : 'plain'}>{kindLabel(r)}</Chip>
                      {r.protected && <Chip tone={r.protectionPaused || r.paused ? 'warn' : 'info'}>{r.protectionPaused || r.paused ? 'Protection paused' : 'Protected'}</Chip>}
                      <span>{whenLine(r)}</span>
                    </p>
                  </div>
                  {r.kind !== 'schedule' && r.kind !== 'alarm' && (
                    <button type="button" onClick={() => actions.setView(TAB_OF[r.kind])} className={`${BTN} [@media(pointer:coarse)]:min-h-11`} aria-label={`Open ${kindLabel(r)}: ${r.title}`}>Open</button>
                  )}
                  {a && <button type="button" disabled={busy === key} onClick={() => act(r, a)} className={`${BTN} [@media(pointer:coarse)]:min-h-11`} aria-label={`${a.verb}: ${r.title}`}>{a.verb}</button>}
                  {a?.confirm && asking === key && (
                    <div role="alertdialog" aria-label={a.confirm.title} data-testid="protected-confirm" className="basis-full rounded-ctl border border-st-acting/35 bg-st-acting/[0.05] p-3" onKeyDown={(e) => { if (e.key === 'Escape') { e.stopPropagation(); setAsking(null) } }}>
                      <p className="text-body font-medium text-tx">{a.confirm.title}</p>
                      <p className="mt-1 text-small text-tx-2">{a.confirm.body}</p>
                      <div className="mt-2 flex flex-wrap gap-2">
                        <button type="button" autoFocus onClick={() => setAsking(null)} className={`${BTN} [@media(pointer:coarse)]:min-h-11`}>{a.confirm.no}</button>
                        <button type="button" disabled={busy === key} onClick={() => act(r, a, true)} className={`${BTN} [@media(pointer:coarse)]:min-h-11`}>{a.confirm.yes}</button>
                      </div>
                    </div>
                  )}
                </li>
              )
            })}
          </ul>
        )}
        {rows.length > 200 && <p className="mt-2 text-small text-tx-3">Showing 200 of {rows.length}.</p>}
      </Col>
    </div>
  )
}

function TabBody({ title, note, children, admin }) {
  return (
    <div className="h-full overflow-y-auto pb-10">
      <ViewHeader title={title} note={note} />
      <Col>
        {admin === false && <ViewOnlyNote />}
        {children}
      </Col>
    </div>
  )
}

export function WatchesTab() {
  const { admin, writable, onDenied } = useWritable()
  return (
    <TabBody title="Watches" note={WATCH_NOTE} admin={admin}>
      <WatchesSection writable={writable} onDenied={onDenied} />
    </TabBody>
  )
}

export function AutomationsTab() {
  const { admin, writable, onDenied } = useWritable()
  return (
    <TabBody title="Automations" note="Rules that start something when an event happens. A rule only runs after you switch it on." admin={admin}>
      <AutomationsSection writable={writable} onDenied={onDenied} />
    </TabBody>
  )
}
