import { useState } from 'react'
import { api } from '../lib/rest'
import { useApi } from '../lib/useApi'
import { sanitizeText } from '../lib/util'
import { addBody, dueText, groups, sourceLabel, statusBody, toneOf, urgency } from '../lib/assignments'
import { ViewHeader, Loading, RestNote, Empty, Chip, ErrorNote, BTN, BTN_SOLID, FIELD } from './parts'

// Assignments (R2-05): one deduplicated list from calendar feeds, courses, tasks and anything you add. Marking one done
// or dismissing it only changes this list; nothing is sent anywhere and no calendar is touched.
function Row({ r, busy, onStatus }) {
  const u = urgency(r.due)
  return (
    <li className="flex items-start gap-3 border-t border-[var(--line)] py-3" data-testid="assignment-row">
      <div className="min-w-0 flex-1">
        <p className="text-body text-tx [overflow-wrap:anywhere]">{sanitizeText(r.title)}</p>
        <p className="mt-1 flex flex-wrap items-center gap-2 text-small text-tx-3">
          <Chip tone={toneOf(u)}>{dueText(r.due)}</Chip>
          {r.course && <span>{sanitizeText(r.course)}</span>}
          <span>{sourceLabel(r.source)}</span>
        </p>
        {r.notes && <p className="mt-1 text-small text-tx-2 [overflow-wrap:anywhere]">{sanitizeText(r.notes)}</p>}
      </div>
      <button className={BTN} disabled={busy} onClick={() => onStatus(r.id, 'done')} aria-label={`Mark done: ${sanitizeText(r.title)}`}>Done</button>
      <button className={BTN} disabled={busy} onClick={() => onStatus(r.id, 'dismissed')} aria-label={`Dismiss: ${sanitizeText(r.title)}`}>Dismiss</button>
    </li>
  )
}

export default function AssignmentsView() {
  const res = useApi('/api/study/assignments', { poll: 60000 })
  const [form, setForm] = useState({ title: '', course: '', date: '', time: '' })
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState(null)
  const set = (k) => (e) => setForm((f) => ({ ...f, [k]: e.target.value }))

  const add = async (e) => {
    e.preventDefault()
    const built = addBody(form)
    if (built.error) return setMsg(built.error)
    setBusy(true)
    setMsg(null)
    const r = await api('/api/study/assignments', { method: 'POST', body: built.body })
    setBusy(false)
    if (!r.ok) return setMsg(r.error || 'That did not work.')
    setForm({ title: '', course: '', date: '', time: '' })
    res.reload?.()
  }
  const setStatus = async (id, status) => {
    const body = statusBody(status)
    if (!body) return
    setBusy(true)
    setMsg(null)
    const r = await api(`/api/study/assignments/${id}`, { method: 'POST', body })
    setBusy(false)
    if (!r.ok) setMsg(r.error || 'That did not work.')
    res.reload?.()
  }

  const list = groups(res.data?.assignments)
  return (
    <div className="h-full overflow-y-auto pb-10">
      <ViewHeader title="Assignments" note="Everything due, merged from your calendar feeds, courses and tasks. Done and Dismiss only change this list." />
      <form className="flex max-w-col flex-wrap items-end gap-2 px-8 pb-4" onSubmit={add} aria-label="Add an assignment">
        <div className="min-w-[12rem] flex-1">
          <label htmlFor="as-title" className="mb-1 block text-micro text-tx-3">Title</label>
          <input id="as-title" className={FIELD} value={form.title} maxLength={160} onChange={set('title')} autoComplete="off" />
        </div>
        <div className="w-28">
          <label htmlFor="as-course" className="mb-1 block text-micro text-tx-3">Course</label>
          <input id="as-course" className={FIELD} value={form.course} maxLength={60} onChange={set('course')} autoComplete="off" />
        </div>
        <div>
          <label htmlFor="as-date" className="mb-1 block text-micro text-tx-3">Due date</label>
          <input id="as-date" type="date" className={FIELD} value={form.date} onChange={set('date')} />
        </div>
        <div>
          <label htmlFor="as-time" className="mb-1 block text-micro text-tx-3">Time (optional)</label>
          <input id="as-time" type="time" className={FIELD} value={form.time} onChange={set('time')} />
        </div>
        <button type="submit" className={BTN_SOLID} disabled={busy}>Add</button>
      </form>
      {msg && <div className="max-w-col px-8" role="alert"><ErrorNote className="mb-2">{msg}</ErrorNote></div>}
      {res.loading && !res.data ? (
        <Loading />
      ) : res.missing || res.error ? (
        <RestNote res={res} what="Assignments" />
      ) : list.length === 0 ? (
        <Empty title="Nothing due" body="Add an assignment above, or connect a calendar feed or Canvas in Connections." />
      ) : (
        <div className="max-w-col px-8">
          {list.map(([id, title, rows]) => (
            <section key={id} className="mb-5" aria-labelledby={`as-${id}`}>
              <h3 id={`as-${id}`} className="mb-1 text-small text-tx-3">{title} <span className="tnum">{rows.length}</span></h3>
              <ul>{rows.map((r) => <Row key={r.id} r={r} busy={busy} onStatus={setStatus} />)}</ul>
            </section>
          ))}
        </div>
      )}
    </div>
  )
}
