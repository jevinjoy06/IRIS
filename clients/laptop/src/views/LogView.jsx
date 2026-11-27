import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import Icon from '../components/Icon'
import { useApi } from '../lib/useApi'
import { api, apiText } from '../lib/rest'
import { outcomeMeta } from '../lib/outcome'
import {
  FILTERS, OUTCOME_DOT, applyTail, clip, cleanText, flagOf, fmtClock, fmtSpan, followTarget,
  groupSessionsByDay, outcomeDots, permissionSummary, prettyJson, sessionTitle, toolHeadline, visibleBlocks, toMarkdown,
} from '../lib/logview'
import { ViewHeader, Empty, Loading, Chip, BTN, pillToggle } from './parts'

const FLAG_TEXT = { error: 'text-st-fail', warn: 'text-st-acting' }
const FLAG_DOT = { error: 'bg-st-fail', warn: 'bg-st-acting' }

function useDebounced(value, ms = 250) {
  const [v, setV] = useState(value)
  useEffect(() => {
    const t = setTimeout(() => setV(value), ms)
    return () => clearTimeout(t)
  }, [value, ms])
  return v
}

function save(name, text, mime) {
  const url = URL.createObjectURL(new Blob([text], { type: mime }))
  const a = document.createElement('a')
  a.href = url
  a.download = name
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

// ---- left: sessions ---------------------------------------------------------

function SessionRow({ s, active, onPick }) {
  const dots = outcomeDots(s.outcomes)
  const perm = s.permissions?.prompts || 0
  return (
    <li>
      <button
        onClick={() => onPick(s.session_id)}
        aria-current={active}
        className={`press hov block w-full px-6 py-3 text-left ${active ? 'bg-wash/[0.045]' : ''}`}
      >
        <span className="flex items-baseline gap-2">
          <span className="min-w-0 flex-1 truncate text-body text-tx">{sessionTitle(s)}</span>
          <span className="shrink-0 text-micro text-tx-3 tnum">{fmtClock(s.last_active).slice(0, 5)}</span>
        </span>
        {s.label && s.preview && <span className="mt-0.5 block truncate text-small text-tx-3">{clip(s.preview, 70)}</span>}
        <span className="mt-1.5 flex items-center gap-2.5 text-micro text-tx-3 tnum">
          <span>{s.messages} msg</span>
          {s.tool_calls > 0 && <span>{s.tool_calls} tool{s.tool_calls === 1 ? '' : 's'}</span>}
          {s.tasks > 0 && <span>{s.tasks} task{s.tasks === 1 ? '' : 's'}</span>}
          {perm > 0 && <span title={permissionSummary(s.permissions)}>{perm} asked</span>}
          <span className="ml-auto flex items-center gap-1" aria-label={dots.map((d) => `${d.count} ${d.outcome}`).join(', ')}>
            {dots.map((d) => (
              <span key={d.outcome} title={`${d.count} ${outcomeMeta(d.outcome).label}`} className={`h-1.5 w-1.5 rounded-full ${OUTCOME_DOT[d.outcome]}`} />
            ))}
            {s.failed_steps > 0 && <span className="text-st-fail/90">{s.failed_steps} failed</span>}
          </span>
        </span>
      </button>
    </li>
  )
}

// ---- right: transcript pieces -----------------------------------------------

function Bubble({ item }) {
  const mine = item.type === 'user'
  const flag = flagOf(item)
  const meta = item.meta || {}
  return (
    <div className={`flex flex-col ${mine ? 'items-end' : 'items-start'}`}>
      <div className={`max-w-[78%] whitespace-pre-wrap rounded-card border px-4 py-2.5 text-lead leading-relaxed [overflow-wrap:anywhere] ${
        mine
          ? 'rounded-br-md border-st-idle/20 bg-st-idle/[0.09] text-tx'
          : `rounded-bl-md border-[var(--line)] bg-wash/[0.035] ${flag ? 'text-tx-2' : 'text-tx'}`
      }`}>
        {item.text || <span className="text-tx-3">(empty)</span>}
      </div>
      <p className="mt-1 flex gap-2 px-1 text-micro text-tx-3 tnum">
        <span>{mine ? 'You' : 'IRIS'}</span>
        <span>{fmtClock(item.ts)}</span>
        {!mine && meta.triage && <span>{meta.triage}</span>}
        {!mine && meta.served_by && <span className="font-mono">{meta.served_by}</span>}
        {item.interrupted && <span className="text-st-acting">interrupted</span>}
      </p>
    </div>
  )
}

function ToolRow({ item }) {
  const [open, setOpen] = useState(false)
  const [full, setFull] = useState(null)
  const [loading, setLoading] = useState(false)
  const flag = flagOf(item)
  const loadFull = async () => {
    setLoading(true)
    const r = await api(`/api/log/turns/${item.turn_id}`)
    setLoading(false)
    setFull(r.ok ? r.data.content : `Could not load the full result: ${r.error || 'not available'}`)
  }
  const result = full ?? item.result
  return (
    <div>
      <button
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        className="press hov flex w-full items-center gap-2.5 rounded-md px-4 py-1.5 text-left"
      >
        <Icon name="chevron" size={12} className={`shrink-0 text-tx-3 transition-transform duration-150 ${open ? 'rotate-90' : ''}`} />
        <span className={`min-w-0 flex-1 truncate font-mono text-small ${flag ? FLAG_TEXT[flag] : 'text-tx-2'}`}>{toolHeadline(item)}</span>
        <span className="shrink-0 text-micro text-tx-3 tnum">{fmtClock(item.ts)}</span>
      </button>
      {open && (
        <div className="fadein space-y-2 pb-2 pl-11 pr-4">
          {item.title && <p className="text-small text-tx-3">{item.title}</p>}
          {item.args && Object.keys(item.args).length > 0 && (
            <pre className="max-h-40 overflow-auto rounded-ctl bg-ink-2 px-3 py-2 font-mono text-micro leading-relaxed text-tx-2">{JSON.stringify(item.args, null, 2)}</pre>
          )}
          {result ? (
            <pre className="max-h-64 overflow-auto whitespace-pre-wrap rounded-ctl bg-ink-2 px-3 py-2 font-mono text-micro leading-relaxed text-tx-2 [overflow-wrap:anywhere]">{prettyJson(result)}</pre>
          ) : (
            <p className="text-small text-tx-3">No result was recorded.</p>
          )}
          {item.result_truncated && full == null && item.turn_id && (
            <button onClick={loadFull} disabled={loading} className="press hov rounded-md border border-[var(--line-strong)] px-2.5 py-1 text-micro text-tx-2">
              {loading ? 'Loading' : `Load full result (${item.result_chars.toLocaleString()} chars)`}
            </button>
          )}
        </div>
      )}
    </div>
  )
}

function EventRow({ item }) {
  const flag = flagOf(item)
  const perm = item.tag === 'permission' || item.tag === 'confirmation'
  return (
    <div className="flex items-start gap-3 px-4 py-1.5">
      <span className={`mt-[7px] h-1.5 w-1.5 shrink-0 rounded-full ${flag ? FLAG_DOT[flag] : perm ? 'bg-st-idle' : 'bg-tx-3/60'}`} />
      <div className="min-w-0 flex-1">
        <p className={`text-small leading-snug [overflow-wrap:anywhere] ${flag ? FLAG_TEXT[flag] : 'text-tx-2'}`}>
          {perm && <span className="mr-1.5 text-tx-3">Permission</span>}
          {(item.tag === 'retry' || item.tag === 'fallback') && <span className="mr-1.5 text-micro text-st-acting">{item.tag}</span>}
          {item.title}
        </p>
        {item.detail && item.tag !== 'task_started' && (
          <p className={`mt-0.5 whitespace-pre-wrap text-small leading-snug [overflow-wrap:anywhere] ${perm ? 'font-mono text-tx-3' : 'text-tx-3'}`}>{item.detail.length > 400 ? `${item.detail.slice(0, 399)}…` : item.detail}</p>
        )}
      </div>
      <span className="shrink-0 pt-px text-micro text-tx-3 tnum">{fmtClock(item.ts)}</span>
    </div>
  )
}

function Row({ item }) {
  if (item.type === 'tool') return <ToolRow item={item} />
  return <EventRow item={item} />
}

function TaskBlock({ block }) {
  const meta = outcomeMeta(block.outcome || 'running')
  // The header already says what the task was and how it ended; keep the closing
  // row only when it carries a reason of its own.
  const body = block.items.filter((i) => !(i.type === 'event' && (i.tag === 'task_started' || (i.tag === 'task_finished' && !i.detail))))
  const finished = block.items.find((i) => i.tag === 'task_finished')
  const served = finished?.data?.model
  const sec = block.endedAt ? (Date.parse(block.endedAt) - Date.parse(block.startedAt)) / 1000 : null
  return (
    <section className="my-4 rounded-card border border-[var(--line)] bg-ink-1/70">
      <header className="flex items-center gap-3 border-b border-[var(--line)] px-4 py-2.5">
        <p className="min-w-0 flex-1 truncate text-body text-tx-2">
          <span className="mr-2 text-tx-3">Task</span>
          {block.goal}
        </p>
        {served && <span className="hidden font-mono text-micro text-tx-3 sm:inline">{served}</span>}
        {sec != null && <span className="text-micro text-tx-3 tnum">{fmtSpan(sec)}</span>}
        <Chip tone={meta.tone}>{meta.label}</Chip>
      </header>
      <div className="py-1.5">
        {body.map((it) => <Row key={it.seq} item={it} />)}
      </div>
    </section>
  )
}

function Timeline({ items, filter }) {
  const blocks = useMemo(() => visibleBlocks(items, filter), [items, filter])
  if (!blocks.length) {
    return <p className="py-10 text-body text-tx-3">{filter === 'errors' ? 'No errors, declines or retries in this conversation.' : filter === 'permissions' ? 'IRIS did not ask for permission in this conversation.' : 'Nothing to show with this filter.'}</p>
  }
  return (
    <div className="space-y-3">
      {blocks.map((b, i) => {
        if (b.kind === 'message') return <Bubble key={b.item.seq} item={b.item} />
        if (b.kind === 'task') return <TaskBlock key={`${b.id}-${i}`} block={b} />
        return (
          <div key={`l${i}`} className="rounded-card border border-dashed border-[var(--line)] py-1.5">
            {b.items.map((it) => <Row key={it.seq} item={it} />)}
          </div>
        )
      })}
    </div>
  )
}

function Transcript({ sid, tr, filter, setFilter }) {
  const [note, setNote] = useState('')
  const flash = (t) => {
    setNote(t)
    setTimeout(() => setNote(''), 2200)
  }
  const fetchExport = async (fmt) => {
    const r = await apiText(`/api/log/export/${encodeURIComponent(sid)}?format=${fmt}`)
    if (r.ok) return cleanText(r.text)
    if (fmt === 'md' && tr.data) return toMarkdown(tr.data)
    flash(r.missing ? 'This hub cannot export yet.' : `Export failed: ${r.error}`)
    return null
  }
  const copy = async () => {
    const t = await fetchExport('md')
    if (t == null) return
    try {
      await navigator.clipboard.writeText(t)
      flash('Copied as markdown')
    } catch {
      flash('Clipboard is blocked here; use Download .md')
    }
  }
  const download = async (fmt) => {
    const t = await fetchExport(fmt)
    if (t != null) save(`iris-${sid.slice(0, 8)}.${fmt}`, t, fmt === 'md' ? 'text/markdown' : 'application/json')
  }
  const d = tr.data
  const perm = permissionSummary(d?.permissions)
  const btn = BTN
  return (
    <section className="flex min-h-0 min-w-0 flex-col">
      <div className="shrink-0 border-b border-[var(--line)] px-8 pb-3 pt-5">
        <div className="flex flex-wrap items-start gap-x-3 gap-y-2">
          <h3 className="min-w-0 flex-1 basis-56 text-title text-tx [overflow-wrap:anywhere]">{d ? sessionTitle(d) : 'Conversation'}</h3>
          <div className="flex flex-wrap items-center gap-2 pt-1">
            <button className={btn} onClick={copy} disabled={!d}>Copy as markdown</button>
            <button className={btn} onClick={() => download('md')} disabled={!d}>Download .md</button>
            <button className={btn} onClick={() => download('json')} disabled={!d}>Download .json</button>
          </div>
        </div>
        {d && (
          <p className="mt-1.5 text-small text-tx-3 tnum">
            {new Date(d.started_at).toLocaleString()} · {fmtSpan(d.duration_s) || 'under a minute'} · {d.counts.messages} message{d.counts.messages === 1 ? '' : 's'} · {d.counts.tool_calls} tool call{d.counts.tool_calls === 1 ? '' : 's'}
            {d.counts.failed_tool_calls > 0 && <span className="text-st-fail/90"> ({d.counts.failed_tool_calls} failed)</span>}
            {d.counts.tasks > 0 && ` · ${d.counts.tasks} task${d.counts.tasks === 1 ? '' : 's'}`}
            {perm && ` · ${perm}`}
          </p>
        )}
        <div className="mt-3 flex flex-wrap items-center gap-1.5" role="group" aria-label="Filter the transcript">
          {FILTERS.map((f) => (
            <button
              key={f.id}
              onClick={() => setFilter(f.id)}
              aria-pressed={filter === f.id}
              className={pillToggle(filter === f.id)}
            >
              {f.label}
            </button>
          ))}
          <span role="status" className="ml-3 text-small text-st-ok/90">{note}</span>
        </div>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto px-8 py-5">
        {tr.loading && !d ? <Loading /> : tr.missing ? (
          <Empty title="That conversation is gone" body="It may have been deleted or purged." />
        ) : tr.error ? (
          <Empty title="Could not load this conversation" body={tr.error} />
        ) : d ? (
          <div className="mx-auto max-w-[760px]"><Timeline items={d.items} filter={filter} /></div>
        ) : null}
      </div>
    </section>
  )
}

// ---- view -------------------------------------------------------------------

export default function LogView() {
  const [q, setQ] = useState('')
  const dq = useDebounced(q.trim())
  const [selected, setSelected] = useState(null)
  const [filter, setFilter] = useState('tools')
  const [live, setLive] = useState(false)
  const list = useApi(`/api/log/sessions?limit=80${dq ? `&q=${encodeURIComponent(dq)}` : ''}`)
  const sessions = list.data?.sessions || []
  const sid = selected || sessions[0]?.session_id || null
  const tr = useApi(sid ? `/api/log/sessions/${encodeURIComponent(sid)}` : '/api/log/sessions/none', { enabled: !!sid })
  const groups = useMemo(() => groupSessionsByDay(sessions), [sessions])

  // Live: poll the tail cursor; follow the newest session; reload what changed.
  const follow = useRef({ state: null, sid })
  follow.current.sid = sid
  const { reload: reloadTr } = tr
  const { reload: reloadList } = list
  const poll = useCallback(async () => {
    const f = follow.current
    const r = await api(`/api/log/tail${f.state?.cursor ? `?since_id=${encodeURIComponent(f.state.cursor)}` : ''}`)
    if (!r.ok) return
    f.state = applyTail(f.state, r.data)
    const t = followTarget(f.state, f.sid)
    if (!t.reload) return
    reloadList()
    if (t.switched) setSelected(t.id)
    else reloadTr()
  }, [reloadList, reloadTr])
  useEffect(() => {
    if (!live) {
      follow.current.state = null
      return undefined
    }
    poll()
    const t = setInterval(poll, 2000)
    return () => clearInterval(t)
  }, [live, poll])

  const header = (
    <ViewHeader wide title="Log" note="Every conversation, what IRIS called, and what happened. Stored on this machine only.">
      <button
        onClick={() => setLive((v) => !v)}
        aria-pressed={live}
        className={`press flex items-center gap-2 rounded-full border px-3 py-1.5 text-small ${live ? 'border-st-ok/40 text-st-ok' : 'border-[var(--line-strong)] text-tx-2 hov'}`}
      >
        <span className={`h-1.5 w-1.5 rounded-full ${live ? 'bg-st-ok sheen' : 'bg-tx-3'}`} />
        Live
      </button>
    </ViewHeader>
  )

  if (list.missing) {
    return (
      <div className="h-full">
        {header}
        <Empty title="This hub does not keep a viewable log yet" body="The hub you are connected to is an older build without /api/log. Update the hub (git pull, then restart it) and the conversations it records will appear here." />
      </div>
    )
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      {header}
      <div className="grid min-h-0 flex-1 grid-cols-[minmax(240px,330px)_minmax(0,1fr)] border-t border-[var(--line)] max-md:grid-cols-1 max-md:grid-rows-[minmax(0,40%)_minmax(0,1fr)]">
        <div className="flex min-h-0 flex-col border-r border-[var(--line)] max-md:border-b max-md:border-r-0">
          <label className="relative mx-5 my-3 block">
            <Icon name="search" size={14} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-tx-3" />
            <input
              value={q}
              onChange={(e) => setQ(e.target.value)}
              placeholder="Search conversations"
              aria-label="Search conversations"
              className="w-full rounded-ctl border border-[var(--line-strong)] bg-transparent py-2 pl-9 pr-3 text-body text-tx outline-none focus:border-st-idle/50"
            />
          </label>
          <div className="min-h-0 flex-1 overflow-y-auto pb-4">
            {list.loading && !list.data ? <Loading /> : list.error ? (
              <Empty title="Could not load the log" body={list.error} />
            ) : sessions.length === 0 ? (
              <Empty title={dq ? 'No conversation matches' : 'Nothing recorded yet'} body={dq ? 'Try a different word.' : 'Talk to IRIS and the conversation shows up here, with every tool it used.'} />
            ) : (
              groups.map((g) => (
                <div key={g.label}>
                  <p className="px-6 pb-1 pt-3 text-micro text-tx-3">{g.label}</p>
                  <ul>
                    {g.sessions.map((s) => (
                      <SessionRow key={s.session_id} s={s} active={s.session_id === sid} onPick={(id) => { setSelected(id); setLive(false) }} />
                    ))}
                  </ul>
                </div>
              ))
            )}
          </div>
        </div>
        {sid ? <Transcript sid={sid} tr={tr} filter={filter} setFilter={setFilter} /> : (
          <div className="px-8 py-10 text-body text-tx-3">Select a conversation.</div>
        )}
      </div>
    </div>
  )
}
