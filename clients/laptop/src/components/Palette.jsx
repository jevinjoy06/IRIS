import { useEffect, useMemo, useRef, useState } from 'react'
import Icon from './Icon'
import { actions, deriveOrbState, getState, useStore } from '../lib/store'
import { api } from '../lib/rest'
import { asList } from '../lib/useApi'
import { rank, GROUP_ORDER, taskItems, conversationItems, factItems, settingItems, isTestSession } from '../lib/palette'
import { ollamaHealth, copyableFix } from '../lib/status'
import { sanitizeText } from '../lib/util'
import { paletteItems } from '../lib/nav'
import { config } from '../lib/config'
import { useLabs } from '../views/LabsSection'

const GROUP_ICON = { 'Go to': 'chevron', Actions: 'hash', Tasks: 'tasks', Conversations: 'chat', Memory: 'memory', Settings: 'settings' }

// Run a navigation target: always lands in the Command Center, optionally with a query for the view.
export function go(target) {
  if (getState().mode !== 'command') actions.setMode('command')
  actions.goto(target.view, { q: target.q || target.conversationTitle || '', scrollTo: target.scrollTo || '' })
  if (target.task) actions.selectTask(target.task)
}

function useActionItems({ onPurge }) {
  const connected = useStore((s) => s.connected)
  const quiet = useStore((s) => s.quiet)
  const mode = useStore((s) => s.mode)
  const theme = useStore((s) => s.prefs.theme)
  const orb = useStore(deriveOrbState)
  const busy = ['thinking', 'acting', 'speaking'].includes(orb)
  const health = useStore((s) => s.health.status)
  const o = ollamaHealth(health)
  return useMemo(() => {
    const items = [
      { id: 'act:new', group: 'Actions', title: 'New conversation', hint: connected ? 'Start a fresh thread' : 'Hub unreachable from this device', keywords: 'chat start thread', disabled: !connected, run: () => actions.newConversation() },
      { id: 'act:mode', group: 'Actions', title: mode === 'ambient' ? 'Switch to Command Center' : 'Switch to ambient', hint: 'Ctrl+Space', keywords: 'expand collapse orb window', run: () => actions.toggleMode() },
      { id: 'act:quiet', group: 'Actions', title: quiet ? 'Turn quiet mode off' : 'Turn quiet mode on', hint: quiet ? 'Resume proactive notes' : 'Pause proactive notes', keywords: 'mute notifications do not disturb toggle', run: () => actions.setQuiet(!quiet) },
      { id: 'act:status', group: 'Actions', title: 'Show hub and Ollama status', hint: 'Health, model, devices', keywords: 'restart hub health ollama gpu', run: () => actions.setStatusOpen(true) },
      { id: 'act:theme', group: 'Actions', title: 'Toggle light and dark theme', hint: theme === 'light' ? 'Light now' : theme === 'dark' ? 'Dark now' : 'Following the system', keywords: 'appearance color', run: () => actions.setPrefs({ theme: theme === 'light' ? 'dark' : 'light' }) },
      { id: 'act:reconnect', group: 'Actions', title: 'Reconnect to the hub', hint: connected ? 'Already connected' : 'Try again now', keywords: 'retry offline', disabled: connected, run: () => actions.reconnect() },
      { id: 'act:purge', group: 'Actions', title: 'Purge test logs', hint: 'Delete LIVE-TEST conversations', keywords: 'delete clean live-test', danger: true, run: onPurge },
    ]
    if (busy) items.unshift({ id: 'act:stop', group: 'Actions', title: 'Stop what IRIS is doing', hint: 'Esc', keywords: 'interrupt cancel', run: () => actions.interrupt() })
    if (o.level === 'degraded' && o.fix) items.push({ id: 'act:fix', group: 'Actions', title: 'Copy the Ollama restart command', hint: 'Fix a stalled Ollama', keywords: 'restart fix stalled degraded', run: () => navigator.clipboard?.writeText(copyableFix(o.fix)).catch(() => {}) })
    return items
  }, [connected, quiet, mode, theme, busy, o.level, o.fix, onPurge])
}

export default function Palette() {
  const open = useStore((s) => s.paletteOpen)
  return open ? <PaletteInner /> : null
}

function PaletteInner() {
  const [q, setQ] = useState('')
  const [active, setActive] = useState(0)
  const [remote, setRemote] = useState({ convs: [], facts: [], tasks: [] })
  const [confirm, setConfirm] = useState(null) // { title, body, run }
  const [msg, setMsg] = useState('')
  const inputRef = useRef(null)
  const listRef = useRef(null)
  const tasks = useStore((s) => s.tasks)
  const labs = useLabs()
  const returnTo = useRef(document.activeElement)

  // Conversations and facts are fetched when the palette opens (cheap, capped by the hub).
  useEffect(() => {
    let alive = true
    Promise.all([api('/api/conversations'), api('/api/facts'), api('/api/tasks')]).then(([c, f, k]) => {
      if (alive) setRemote({ convs: c.ok ? asList(c.data, 'conversations') : [], facts: f.ok ? asList(f.data, 'facts') : [], tasks: k.ok ? asList(k.data, 'tasks').map((t) => ({ id: String(t.id ?? t.task_id), title: t.title || t.goal || 'Task', status: t.outcome || t.status })) : [] })
    })
    return () => {
      alive = false
    }
  }, [])
  useEffect(() => {
    inputRef.current?.focus()
    const back = returnTo.current
    return () => {
      if (back && typeof back.focus === 'function' && document.contains(back)) back.focus({ preventScroll: true })
    }
  }, [])

  const purge = async () => {
    const r = await api('/api/log/sessions?limit=200&q=LIVE-TEST')
    const found = r.ok ? (r.data?.sessions || []).filter(isTestSession) : []
    if (!r.ok) return setMsg(r.missing ? 'This hub has no log to purge.' : `Could not look for test logs. ${r.error}`)
    if (found.length === 0) return setMsg('No LIVE-TEST conversations found.')
    setConfirm({
      title: `Delete ${found.length} test conversation${found.length === 1 ? '' : 's'}?`,
      body: 'Only conversations whose label starts with LIVE-TEST. This cannot be undone.',
      run: async () => {
        let n = 0
        for (const s of found) if ((await api(`/api/conversations/${encodeURIComponent(s.session_id)}`, { method: 'DELETE' })).ok) n += 1
        actions.bumpConversations()
        setMsg(`Removed ${n} of ${found.length} test conversations.`)
      },
    })
  }
  const actionItems = useActionItems({ onPurge: purge })
  const all = useMemo(
    () => [...paletteItems({ admin: true, hasCourses: true, hasMail: true, isHub: config.isHub, labs: labs.enabled }), ...actionItems, ...taskItems([...tasks, ...remote.tasks.filter((r) => !tasks.some((t) => t.id === r.id))]), ...conversationItems(remote.convs), ...factItems(remote.facts), ...settingItems()],
    [actionItems, tasks, remote, labs.enabled],
  )
  const results = useMemo(() => rank(q, all), [q, all])
  useEffect(() => setActive(0), [q])
  useEffect(() => {
    listRef.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: 'nearest' })
  }, [active])

  const choose = (it) => {
    if (!it || it.disabled) return
    if (typeof it.run === 'function') {
      const keep = it.id === 'act:purge'
      if (!keep) actions.closePalette()
      it.run()
    } else {
      actions.closePalette()
      go(it.run)
    }
  }
  const onKey = (e) => {
    if (confirm) {
      if (e.key === 'Enter') { e.preventDefault(); const c = confirm; setConfirm(null); c.run() }
      else if (e.key === 'Escape') { e.preventDefault(); setConfirm(null) }
      return
    }
    if (e.key === 'ArrowDown') { e.preventDefault(); setActive((a) => Math.min(results.length - 1, a + 1)) }
    else if (e.key === 'ArrowUp') { e.preventDefault(); setActive((a) => Math.max(0, a - 1)) }
    else if (e.key === 'Home') { e.preventDefault(); setActive(0) }
    else if (e.key === 'End') { e.preventDefault(); setActive(Math.max(0, results.length - 1)) }
    else if (e.key === 'Enter') { e.preventDefault(); choose(results[active]) }
    else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); actions.closePalette() }
    else if (e.key === 'Tab') e.preventDefault()
  }

  // Group headings in display order, options numbered across groups.
  const groups = GROUP_ORDER.map((g) => [g, results.filter((r) => r.group === g)]).filter(([, l]) => l.length)
  let n = -1
  return (
    <div className="fixed inset-0 z-50 flex items-start justify-center bg-black/55 px-4 pt-[11dvh]" onMouseDown={(e) => e.target === e.currentTarget && actions.closePalette()}>
      <div role="dialog" aria-modal="true" aria-label="Command palette" onKeyDown={onKey} className="flex max-h-[70dvh] w-full max-w-[580px] flex-col overflow-hidden rounded-card border border-[var(--line-strong)] bg-ink-2 shadow-raise">
        <div className="flex items-center gap-3 border-b border-[var(--line)] px-4">
          <Icon name="search" size={15} className="text-tx-3" />
          <input
            ref={inputRef}
            value={q}
            onChange={(e) => { setQ(e.target.value); setMsg('') }}
            role="combobox"
            aria-expanded="true"
            aria-controls="palette-list"
            aria-activedescendant={results[active] ? `pal-${active}` : undefined}
            aria-label="Search or run a command"
            placeholder="Search tasks, conversations, memory, settings, or run a command"
            data-bare
            className="h-12 flex-1 bg-transparent text-lead text-tx outline-none placeholder:text-tx-3"
          />
          <kbd className="rounded border border-[var(--line)] px-1.5 font-mono text-micro text-tx-3">Esc</kbd>
        </div>
        {confirm ? (
          <div className="px-5 py-5" role="alertdialog" aria-label={confirm.title}>
            <p className="text-lead text-tx">{confirm.title}</p>
            <p className="mt-1 text-small text-tx-3">{confirm.body}</p>
            <div className="mt-4 flex gap-2">
              <button onClick={() => { const c = confirm; setConfirm(null); c.run() }} className="press rounded-full bg-st-fail/90 px-4 py-1.5 text-small font-medium text-ink-0 hover:bg-st-fail">Delete them</button>
              <button onClick={() => setConfirm(null)} className="press rounded-full border border-[var(--line-strong)] px-4 py-1.5 text-small text-tx-2 hover:text-tx">Cancel</button>
              <span className="ml-auto self-center text-micro text-tx-3">Enter confirms, Esc cancels</span>
            </div>
          </div>
        ) : (
          <div ref={listRef} id="palette-list" role="listbox" aria-label="Results" className="min-h-0 flex-1 overflow-y-auto py-1.5">
            {results.length === 0 && <p className="px-5 py-8 text-center text-body text-tx-3">Nothing matches “{q}”.</p>}
            {groups.map(([g, list]) => (
              <div key={g} role="group" aria-label={g}>
                <p className="px-5 pb-1 pt-2.5 text-micro text-tx-3" aria-hidden="true">{g}</p>
                {list.map((it) => {
                  n += 1
                  const i = n
                  const sel = i === active
                  return (
                    <div
                      key={it.id}
                      id={`pal-${i}`}
                      role="option"
                      aria-selected={sel}
                      aria-disabled={it.disabled || undefined}
                      onMouseMove={() => setActive(i)}
                      onClick={() => choose(it)}
                      className={`mx-1.5 flex cursor-pointer items-center gap-3 rounded-ctl px-3.5 py-2 ${sel ? 'bg-wash/[0.07]' : ''} ${it.disabled ? 'opacity-45' : ''}`}
                    >
                      <Icon name={GROUP_ICON[it.group] || 'chevron'} size={14} className={it.danger ? 'text-st-fail' : 'text-tx-3'} />
                      <span className={`min-w-0 flex-1 truncate text-body ${it.danger ? 'text-st-fail' : 'text-tx'}`}>{sanitizeText(it.title)}</span>
                      {it.hint && <span className="max-w-[40%] shrink-0 truncate text-micro text-tx-3">{sanitizeText(String(it.hint))}</span>}
                    </div>
                  )
                })}
              </div>
            ))}
          </div>
        )}
        <div className="flex items-center gap-4 border-t border-[var(--line)] px-5 py-2 text-micro text-tx-3">
          <span><kbd className="font-mono">↑↓</kbd> move</span>
          <span><kbd className="font-mono">Enter</kbd> open</span>
          <span role="status" className="ml-auto truncate text-st-ok/90" aria-live="polite">{msg}</span>
        </div>
      </div>
    </div>
  )
}
