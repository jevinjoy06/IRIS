import { useEffect, useMemo, useState } from 'react'
import { useApi, asList } from '../lib/useApi'
import { api } from '../lib/rest'
import { actions, useStore } from '../lib/store'
import { fmtAgo, sanitizeText, saveFile } from '../lib/util'
import { listConversations, loadPins, savePins, togglePin, titleOf, toMarkdown, toJson, safeFilename, promptBefore } from '../lib/convo'
import Icon from '../components/Icon'
import MemoryChip from '../components/MemoryChip'
import Markdown from '../components/Markdown'
import { factsUsedPath, forgetRequest, normalizeFactsUsed } from '../lib/memoryChip'
import { ViewHeader, Empty, Loading, RestNote, Chip, ErrorNote, BTN_PILL, BTN_SOLID, SearchField, usePaged, MoreButton } from './parts'

// Conversation continuity: every device shares one live thread; this lists the
// threads the hub remembers so any of them can be picked up from this device.

export function ThreadPreview({ thread, max = 6 }) {
  const turns = thread.slice(-max)
  if (!turns.length) return null
  return (
    <ul className="space-y-2" aria-label="Conversation so far">
      {turns.map((t) => (
        <li key={t.id} className="text-small leading-snug">
          <span className="mr-1.5 text-micro text-tx-3">
            {t.role === 'user' ? (t.device ? `You (${t.device})` : 'You') : 'IRIS'}
          </span>
          <span className={t.role === 'user' ? 'text-tx-2' : 'text-tx'}>{sanitizeText(t.text)}</span>
        </li>
      ))}
    </ul>
  )
}

function MiniBtn({ label, onClick, icon, disabled }) {
  return (
    <button onClick={onClick} disabled={disabled} aria-label={label} title={label} className="press grid h-7 w-7 place-items-center rounded-full text-tx-3 hover:text-tx disabled:opacity-40">
      <Icon name={icon} size={14} />
    </button>
  )
}

// The live thread with per-message copy / retry / edit-and-resend.
function ThreadList({ thread, connected, busy }) {
  const [note, setNote] = useState('')
  const flash = (t) => {
    setNote(t)
    setTimeout(() => setNote(''), 1800)
  }
  const copy = async (text) => {
    try {
      await navigator.clipboard.writeText(text)
      flash('Copied')
    } catch {
      flash('Clipboard is blocked here')
    }
  }
  const turns = thread.slice(-12)
  const offset = thread.length - turns.length
  // R3-07b: the facts the LAST answer used (the hub keeps receipts for the last answered turn only).
  const sessionId = useStore((s) => s.conversation?.sessionId)
  const [used, setUsed] = useState([])
  const lastId = thread.length ? thread[thread.length - 1].id : null
  useEffect(() => {
    let live = true
    if (!sessionId || busy) return undefined
    api(factsUsedPath(sessionId)).then((r) => live && setUsed(r.ok ? normalizeFactsUsed(r.data?.facts_used) : []))
    return () => { live = false }
  }, [sessionId, lastId, busy])
  const forget = async (id) => {
    const q = forgetRequest(id)
    const r = await api(q.path, { method: q.method, body: q.body })
    if (r.ok) setUsed((u) => u.filter((f) => f.id !== id))
    else flash(r.error || 'Could not forget that')
  }
  return (
    <section className="mx-8 mb-4 max-w-[calc(920px-4rem)] rounded-card border border-[var(--line)] bg-ink-1/70 p-4" aria-label="Current thread">
      <ul className="space-y-3">
        {turns.map((t, i) => {
          const idx = offset + i
          const user = t.role === 'user'
          const retryText = user ? t.text : promptBefore(thread, idx)
          return (
            <li key={t.id} className="group text-small leading-snug" data-role={t.role}>
              <span className="mr-1.5 text-micro text-tx-3">{user ? (t.device ? `You (${t.device})` : 'You') : 'IRIS'}</span>
              {user ? (
                <span className="whitespace-pre-wrap text-tx-2 [overflow-wrap:anywhere]">{sanitizeText(t.text)}</span>
              ) : (
                <Markdown text={t.text} streaming={busy && idx === thread.length - 1} className="mt-0.5 text-tx" />
              )}
              {!user && idx === thread.length - 1 && <MemoryChip factsUsed={used} onForget={forget} />}
              <span className="ml-2 inline-flex items-center align-middle opacity-60 transition-opacity focus-within:opacity-100 group-hover:opacity-100">
                <MiniBtn label="Copy message" icon="copy" onClick={() => copy(t.text)} />
                {retryText && !user && <MiniBtn label="Retry this answer" icon="retry" disabled={!connected || busy} onClick={() => actions.sendMessage(retryText)} />}
                {user && <MiniBtn label="Edit and resend" icon="edit" disabled={!connected || busy} onClick={() => window.dispatchEvent(new CustomEvent('iris:compose', { detail: { text: t.text } }))} />}
              </span>
            </li>
          )
        })}
      </ul>
      <p role="status" className="mt-2 h-4 text-micro text-st-ok/90">{note}</p>
    </section>
  )
}

function Row({ c, current, connected, pinned, onPin, onExport }) {
  const title = sanitizeText(titleOf(c))
  const devices = Array.isArray(c.devices) ? c.devices : []
  return (
    <li className="flex items-start gap-3 border-t border-[var(--line)] py-4">
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-2">
          <p className="truncate text-lead text-tx">{title}</p>
          {current && <Chip tone="ok">this thread</Chip>}
          {!current && c.live && <Chip tone="info">live</Chip>}
        </div>
        <div className="mt-1.5 flex flex-wrap items-center gap-2 text-micro text-tx-3">
          <span className="tnum">{c.turn_count} turns</span>
          <span aria-hidden="true">·</span>
          <span>{c.last_at ? fmtAgo(c.last_at) : 'no activity'}</span>
          {devices.map((d) => (
            <Chip key={d}>{d}</Chip>
          ))}
        </div>
      </div>
      <div className="flex shrink-0 items-center gap-0.5">
        <button
          onClick={onPin}
          aria-pressed={pinned}
          aria-label={`${pinned ? 'Unpin' : 'Pin'} ${titleOf(c)}`}
          title={pinned ? 'Unpin' : 'Pin to the top'}
          className={`press grid h-8 w-8 place-items-center rounded-full ${pinned ? 'text-st-idle' : 'text-tx-3 hover:text-tx'}`}
        >
          <Icon name="pin" size={14} />
        </button>
        <MiniBtn label={`Export ${titleOf(c)} as markdown`} icon="download" onClick={() => onExport(c, 'md')} />
        <button onClick={() => onExport(c, 'json')} aria-label={`Export ${titleOf(c)} as JSON`} className="press rounded-full px-1.5 py-1 font-mono text-micro text-tx-3 hover:text-tx">
          json
        </button>
        {!current && (
          <button onClick={() => actions.resumeConversation(c.session_id)} disabled={!connected} className={`${BTN_PILL} ml-1.5`}>
            Continue
          </button>
        )}
      </div>
    </li>
  )
}

export default function ConversationsView() {
  const res = useApi('/api/conversations')
  const rev = useStore((s) => s.conversationsRev)
  const current = useStore((s) => s.conversation?.sessionId)
  const connected = useStore((s) => s.connected)
  const sending = useStore((s) => s.sending)
  const thread = useStore((s) => s.thread)
  const vp = useStore((s) => s.viewParam)
  const [q, setQ] = useState(vp.q || '')
  const [pins, setPins] = useState(() => loadPins(typeof localStorage === 'undefined' ? null : localStorage))
  const [msg, setMsg] = useState(null)
  // Refetch whenever the hub tells us the live conversation changed.
  useEffect(() => {
    if (rev) res.reload()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [rev])
  const items = asList(res.data, 'conversations')
  const { pinned, rest } = useMemo(() => listConversations(items, { q, pins }), [items, q, pins])
  const pg = usePaged(rest, q)

  const pin = (id) =>
    setPins((p) => {
      const next = togglePin(p, id)
      savePins(typeof localStorage === 'undefined' ? null : localStorage, next)
      return next
    })
  const exportConv = async (c, fmt) => {
    setMsg(null)
    const r = await api(`/api/conversations/${encodeURIComponent(c.session_id)}`)
    if (!r.ok) return setMsg({ ok: false, text: r.missing ? 'This hub cannot export that conversation.' : `Export failed. ${r.error}` })
    const turns = asList(r.data, 'turns')
    const title = titleOf(c)
    const ok = fmt === 'md' ? saveFile(safeFilename(title, 'md'), toMarkdown(title, turns), 'text/markdown') : saveFile(safeFilename(title, 'json'), toJson(c, turns), 'application/json')
    setMsg(ok ? { ok: true, text: `Saved ${safeFilename(title, fmt)}` } : { ok: false, text: 'The browser blocked the download.' })
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <ViewHeader title="Conversations" note="One conversation follows you across devices. Start something here, pick it up on another machine.">
        <SearchField value={q} onChange={setQ} label="Search conversations" placeholder="Search" />
        <button onClick={() => actions.newConversation()} disabled={!connected} className={BTN_SOLID}>
          New conversation
        </button>
      </ViewHeader>
      <div className="min-h-0 flex-1 overflow-y-auto pb-10">
        {thread.length > 0 && !q && <ThreadList thread={thread} connected={connected} busy={sending} />}
        {msg && (
          <div className="max-w-col px-8 pb-3" role="status">
            {msg.ok ? <p className="text-small text-st-ok/90">{msg.text}</p> : <ErrorNote>{msg.text}</ErrorNote>}
          </div>
        )}
        {res.loading && !res.data ? (
          <Loading />
        ) : res.missing || res.error ? (
          <RestNote res={res} what="Conversations" />
        ) : items.length === 0 ? (
          <Empty title="No conversations yet" body="Say something to IRIS and it shows up here, on every device." />
        ) : pinned.length + rest.length === 0 ? (
          <Empty title="No conversation matches" body="Try a different word, or a device name." />
        ) : (
          <div className="max-w-col px-8">
            {pinned.length > 0 && (
              <>
                <h3 className="pb-1 pt-2 text-micro text-tx-3">Pinned</h3>
                <ul>
                  {pinned.map((c) => (
                    <Row key={c.session_id} c={c} current={c.session_id === current} connected={connected} pinned onPin={() => pin(c.session_id)} onExport={exportConv} />
                  ))}
                </ul>
                <h3 className="pb-1 pt-5 text-micro text-tx-3">Recent</h3>
              </>
            )}
            <ul>
              {pg.shown.map((c) => (
                <Row key={c.session_id} c={c} current={c.session_id === current} connected={connected} pinned={false} onPin={() => pin(c.session_id)} onExport={exportConv} />
              ))}
            </ul>
            <MoreButton rest={pg.rest} onMore={pg.more} />
          </div>
        )}
      </div>
    </div>
  )
}
