import { useEffect, useRef, useState } from 'react'
import useStickyScroll from './useStickyScroll'
import Markdown from './Markdown'
import { StepRibbon } from './Steps'
import Icon from './Icon'
import { actions, currentTask, useStore } from '../lib/store'
import { latestExchange } from '../lib/exchange'
import { sanitizeText } from '../lib/util'

// The exchange the owner just started, drawn where they typed it (docs/ui/fullscreen-fix.md): their message, the tool steps,
// approval cards (CommandCenter puts them directly above this), and her reply as it streams, with a typing indicator while
// she thinks and a readable message when the model is unavailable. Older turns sit above, scrollable.

// The hook lives apart from the panel so CommandCenter can also decide where approval cards go.
export function useLatestExchange() {
  const thread = useStore((s) => s.thread)
  const sending = useStore((s) => s.sending)
  const streaming = useStore((s) => s.streaming)
  const replyText = useStore((s) => s.replyText)
  const replyError = useStore((s) => s.replyError)
  const task = useStore(currentTask)
  const ex = latestExchange({ thread, sending, streaming, replyText, replyError })
  const [hidden, setHidden] = useState(false)
  const started = useRef(0)
  const was = useRef(false)
  const busy = Boolean(sending || streaming)
  useEffect(() => {
    if (busy && !was.current) { setHidden(false); started.current = Date.now() } // a new turn re-opens a dismissed panel
    was.current = busy
  }, [busy])
  const steps = task && task.steps.length && (task.status === 'running' || Date.parse(task.startedAt || 0) >= started.current - 5000) ? task : null
  return { ex, hidden, dismiss: () => setHidden(true), task: steps, busy }
}

function Dots() {
  return (
    <span className="inline-flex items-center gap-1" aria-hidden="true">
      {[0, 1, 2].map((i) => <span key={i} className={`h-1.5 w-1.5 animate-pulse rounded-full bg-tx-3 motion-reduce:animate-none ${['', '[animation-delay:180ms]', '[animation-delay:360ms]'][i]}`} />)}
    </span>
  )
}

const STATUS = { thinking: 'Thinking', streaming: 'Writing', done: 'Done', error: 'Could not finish' }

export default function LatestExchange({ model, compactDock = false }) {
  const { ex, dismiss, task, busy } = model
  const { ref, onScroll, away, jump } = useStickyScroll([ex.reply, ex.phase, task?.steps.length], ex.user, busy)
  const step = task?.status === 'running' ? [...task.steps].reverse().find((x) => x.status === 'running') : null
  const status = ex.phase === 'thinking' && step ? `Working: ${sanitizeText(step.title)}` : STATUS[ex.phase]
  const error = ex.phase === 'error'
  const showReply = ex.reply !== ''

  return (
    <section aria-label="Latest exchange" data-testid="latest-exchange" data-phase={ex.phase} className="relative rounded-card border border-[var(--line)] bg-ink-2/60">
      <header className="flex items-center gap-2 px-4 pt-2.5">
        <h2 className="text-micro font-medium text-tx-3">Latest exchange</h2>
        <p role="status" className={`flex min-w-0 items-center gap-1.5 truncate text-micro ${error ? 'text-st-fail' : 'text-tx-3'}`} data-testid="exchange-status">
          {busy && <span className="spin inline-block h-2.5 w-2.5 shrink-0 rounded-full border-2 border-st-idle/25 border-t-st-idle motion-reduce:animate-none" aria-hidden="true" />}
          <span className="truncate">{status}</span>
        </p>
        <span className="ml-auto flex shrink-0 items-center gap-1">
          <button type="button" onClick={() => actions.setView('conversations')} className="press hov rounded-ctl px-2 py-1 text-micro text-st-idle [@media(pointer:coarse)]:min-h-11">Open conversation</button>
          <button type="button" onClick={dismiss} aria-label="Hide latest exchange" title="Hide" className="press hov grid h-7 w-7 place-items-center rounded-full text-tx-3 hover:text-tx [@media(pointer:coarse)]:h-11 [@media(pointer:coarse)]:w-11">
            <Icon name="x" size={13} />
          </button>
        </span>
      </header>
      {/* The question is a fixed row above the scroller (never sticky inside it), so it can not draw over the steps or the reply. */}
      <p className="mx-4 mt-1.5 flex min-w-0 items-baseline gap-2 border-b border-[var(--line)] pb-1.5 text-body text-tx-2" data-role="user" title={sanitizeText(ex.user)} data-testid="exchange-user">
        <span className="shrink-0 text-micro font-medium uppercase tracking-wide text-tx-3">You</span>
        <span className="line-clamp-2 min-w-0 [overflow-wrap:anywhere]">{sanitizeText(ex.user)}</span>
      </p>
      <div
        ref={ref}
        onScroll={onScroll}
        tabIndex={0}
        aria-label="Conversation, newest at the bottom"
        aria-busy={busy || undefined}
        className={`${compactDock ? 'max-h-[16dvh] min-h-[4.5rem]' : 'max-h-[min(36dvh,20rem)]'} space-y-2.5 overflow-y-auto scroll-smooth px-4 pb-3 pt-2 motion-reduce:scroll-auto`}
        data-testid="exchange-scroll"
      >
        {ex.previous.length > 0 && !compactDock && (
          <ul className="space-y-1.5 border-b border-[var(--line)] pb-2.5" aria-label="Earlier in this conversation">
            {ex.previous.map((t) => (
              <li key={t.id} className="text-small leading-snug text-tx-3">
                <span className="mr-1.5 text-micro">{t.role === 'user' ? 'You' : 'IRIS'}</span>
                <span className="line-clamp-2 inline [overflow-wrap:anywhere]">{sanitizeText(t.text)}</span>
              </li>
            ))}
          </ul>
        )}
        {task && <div className="rounded-ctl border border-[var(--line)] bg-ink-1/60 p-2" data-testid="exchange-steps"><StepRibbon task={task} limit={3} /></div>}
        <div data-role="assistant" className="min-w-0">
          <span className="mr-1.5 text-micro font-medium uppercase tracking-wide text-tx-3">IRIS</span>
          {showReply && !error && <Markdown text={ex.reply} streaming={ex.phase !== 'done'} className="mt-0.5 text-body text-tx [&_td]:[overflow-wrap:normal] [&_th]:[overflow-wrap:normal]" />}
          {error && <p role="alert" className="mt-0.5 whitespace-pre-wrap text-body text-st-fail [overflow-wrap:anywhere]" data-testid="exchange-error">{sanitizeText(ex.reply)}</p>}
          {ex.phase === 'thinking' && !showReply && <span className="ml-1 align-middle" data-testid="typing-indicator"><Dots /></span>}
        </div>
      </div>
      {away && (
        <button type="button" onClick={jump} className="press absolute bottom-2 right-4 rounded-full border border-[var(--line-strong)] bg-ink-3 px-3 py-1 text-micro text-tx shadow-lift">
          Jump to latest
        </button>
      )}
    </section>
  )
}
