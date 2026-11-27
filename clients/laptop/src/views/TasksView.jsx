import { useEffect, useMemo, useState } from 'react'
import { actions, useStore } from '../lib/store'
import { useApi, asList } from '../lib/useApi'
import { fmtAgo, fmtDuration } from '../lib/util'
import { StepMark } from '../components/Icon'
import { StepTimeline, WhatChanged } from '../components/Steps'
import { outcomeMeta, outcomeOfRest, stepStatusOf, OUTCOME_GROUPS, filterTasks } from '../lib/outcome'
import OnboardingCard from '../components/OnboardingCard'
import { ViewHeader, Empty, Chip, ErrorNote, Loading, SearchField, pillToggle, usePaged, MoreButton } from './parts'

// REST tasks may differ in shape from the live ones; normalise the common fields.
function normalize(raw) {
  const status = outcomeOfRest(raw)
  return {
    id: String(raw.id ?? raw.task_id),
    title: raw.title || raw.goal || raw.name || 'Task',
    status,
    outcome: status === 'running' ? null : status,
    reason: raw.reason || null,
    startedAt: raw.started_at || raw.ts || raw.created_at || null,
    finishedAt: raw.finished_at || raw.ended_at || null,
    steps: Array.isArray(raw.steps)
      ? raw.steps.map((s, i) => ({
          id: s.id || `${raw.id}-${i}`,
          title: s.title || s.name || s.tool || 'Step',
          tool: s.tool,
          device: s.device,
          detail: s.detail,
          result: s.result,
          status: s.status === 'running' ? 'running' : s.status === 'fail' ? 'fail' : stepStatusOf({ ok: s.ok, detail: s.result }),
          startedAt: s.started_at,
          endedAt: s.ended_at,
        }))
      : [],
    thoughts: [],
    plan: raw.plan || null,
    summary: raw.summary || null,
  }
}

function useTaskList() {
  const live = useStore((s) => s.tasks)
  const rest = useApi('/api/tasks')
  const act = useApi('/api/activity?limit=300')

  // Replay stored activity into the store once so older tasks get timelines too.
  useEffect(() => {
    const events = asList(act.data, 'events', 'activity')
    if (events.length) actions.ingestActivity(events)
  }, [act.data])

  return useMemo(() => {
    const byId = new Map(live.map((t) => [t.id, t]))
    for (const raw of asList(rest.data, 'tasks')) {
      const t = normalize(raw)
      const l = byId.get(t.id)
      if (!l) byId.set(t.id, t)
      else if (!l.steps.length && t.steps.length) byId.set(t.id, { ...l, steps: t.steps })
    }
    const list = [...byId.values()].sort((a, b) => {
      if ((a.status === 'running') !== (b.status === 'running')) return a.status === 'running' ? -1 : 1
      return (Date.parse(b.startedAt) || 0) - (Date.parse(a.startedAt) || 0)
    })
    return { list, restMissing: rest.missing && act.missing, error: rest.error, loading: rest.loading && !rest.data, reload: rest.reload }
  }, [live, rest.data, rest.missing, act.missing, rest.error, rest.loading, rest.reload])
}

export default function TasksView() {
  const { list: all, error, loading, reload } = useTaskList()
  const cps = useApi('/api/checkpoints?limit=50')
  const [q, setQ] = useState('')
  const [group, setGroup] = useState('all')
  const list = useMemo(() => filterTasks(all, { q, group }), [all, q, group])
  const pg = usePaged(list, `${q}|${group}`)
  const selectedId = useStore((s) => s.selectedTaskId)
  const selected = list.find((t) => t.id === selectedId) || list[0]
  const dur = selected
    ? (selected.finishedAt ? Date.parse(selected.finishedAt) : Date.now()) - Date.parse(selected.startedAt)
    : null

  return (
    <div className="flex h-full min-h-0 flex-col">
      <ViewHeader wide title="Tasks" note="What IRIS is doing and what it did, step by step.">
        <SearchField value={q} onChange={setQ} label="Filter tasks" />
      </ViewHeader>
      {all.length > 0 && (
        <div className="flex flex-wrap gap-1.5 px-8 pb-3 max-md:flex-nowrap max-md:overflow-x-auto max-md:[&>button]:shrink-0" role="group" aria-label="Filter tasks by outcome">
          {OUTCOME_GROUPS.map((g) => (
            <button
              key={g.id}
              onClick={() => setGroup(g.id)}
              aria-pressed={group === g.id}
              className={pillToggle(group === g.id)}
            >
              {g.label}
            </button>
          ))}
        </div>
      )}
      {error && (
        <div className="max-w-col px-8 pb-3">
          <ErrorNote>
            Could not load earlier tasks. {error}{' '}
            <button onClick={reload} className="press underline underline-offset-2">Try again</button>
          </ErrorNote>
        </div>
      )}
      {all.length === 0 && loading ? (
        <Loading />
      ) : all.length === 0 ? (
        <>
          <Empty title="Nothing has run yet" body="Ask IRIS to do something, or wait for it to notice something worth doing. Tasks and their steps show up here live." />
          <div className="max-w-col px-8"><OnboardingCard className="max-w-prose-card" /></div>
        </>
      ) : list.length === 0 ? (
        <Empty title="No tasks match" body="Try a different word or clear the outcome filter." action={<button onClick={() => { setQ(''); setGroup('all') }} className="press rounded-full border border-[var(--line-strong)] px-3.5 py-1.5 text-small text-tx-2 hover:text-tx">Clear filters</button>} />
      ) : (
        <div className="grid min-h-0 flex-1 grid-cols-[minmax(220px,300px)_minmax(0,1fr)] border-t max-md:grid-cols-1 max-md:grid-rows-[minmax(0,40%)_minmax(0,1fr)] border-[var(--line)]">
          <ul className="min-h-0 overflow-y-auto border-r border-[var(--line)] py-2 max-md:border-b max-md:border-r-0">
            {pg.shown.map((t) => (
              <li key={t.id}>
                <button
                  onClick={() => actions.selectTask(t.id)}
                  aria-current={selected?.id === t.id}
                  className={`press hov flex w-full items-start gap-3 px-6 py-3 text-left ${selected?.id === t.id ? 'bg-wash/[0.045]' : ''}`}
                >
                  <span className="mt-[3px] shrink-0">
                    <StepMark status={outcomeMeta(t.status).mark} />
                  </span>
                  <span className="min-w-0">
                    <span className="block truncate text-body text-tx" title={t.title || undefined}>{t.title || 'Untitled task'}</span>
                    <span className="mt-0.5 block text-micro text-tx-3">
                      <span className="tnum">{t.steps.length}</span> step{t.steps.length === 1 ? '' : 's'} · {fmtAgo(t.startedAt)}
                    </span>
                  </span>
                </button>
              </li>
            ))}
            <li><MoreButton rest={pg.rest} onMore={pg.more} className="px-6" /></li>
          </ul>
          <section className="min-h-0 overflow-y-auto px-8 py-6">
            {selected && (
              <>
                <div className="flex items-start gap-3">
                  <h3 className="min-w-0 flex-1 text-title text-tx [overflow-wrap:anywhere]">{selected.title || 'Untitled task'}</h3>
                  <span className="shrink-0 self-start pt-1.5"><Chip tone={outcomeMeta(selected.status).tone}>{outcomeMeta(selected.status).label}</Chip></span>
                  <span className="shrink-0 self-start pt-2 font-mono text-small text-tx-3 tnum">{dur > 0 ? fmtDuration(dur) : ''}</span>
                </div>
                {selected.plan && <p className="mt-3 max-w-[64ch] text-body leading-relaxed text-tx-2 [overflow-wrap:anywhere]">{selected.plan}</p>}
                {selected.summary && selected.status !== 'running' && (
                  <p className={`mt-2 text-body [overflow-wrap:anywhere] ${selected.status === 'failed' ? 'text-st-fail/90' : selected.status === 'partial' ? 'text-st-acting/90' : 'text-tx-3'}`}>{selected.summary}</p>
                )}
                {selected.reason && ['failed', 'partial'].includes(selected.status) && !/^(model_error|no_action|self_assessment|budget|time|error|step_failed)$/.test(selected.reason) && (
                  <p className="mt-1 text-small text-tx-3 [overflow-wrap:anywhere]">Reason: {selected.reason}</p>
                )}
                <div className="mt-6">
                  <StepTimeline task={selected} />
                </div>
                <WhatChanged key={selected.id} task={selected} checkpoints={cps.data?.checkpoints} />
              </>
            )}
          </section>
        </div>
      )}
    </div>
  )
}
