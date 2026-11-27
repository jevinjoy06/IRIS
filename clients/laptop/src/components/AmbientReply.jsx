import Markdown from './Markdown'
import useStickyScroll from './useStickyScroll'
import { actions, getState, useStore } from '../lib/store'
import { sanitizeText } from '../lib/util'

// Ambient (the small window): a long reply is read here, not shown as a giant caption. The panel has a bounded height with
// its own smooth scroll (so streaming text never resizes the window layout), wraps long words/URLs/code, can expand to give
// the text the room the orb was using, and follows the newest text until the reader scrolls up. docs/ui/fullscreen-fix.md.
const toAsk = () => {
  if (getState().mode !== 'command') actions.setMode('command')
  actions.setView('conversations')
}

export default function AmbientReply({ expanded, onToggle }) {
  const text = useStore((s) => s.replyText)
  const error = useStore((s) => s.replyError)
  const streaming = useStore((s) => Boolean(s.streaming || s.sending))
  const { ref, onScroll, away, jump } = useStickyScroll([text], '', streaming)
  return (
    <section aria-label="IRIS's reply" data-testid="ambient-reply" data-expanded={expanded ? 'true' : 'false'} className="relative flex min-h-0 w-full max-w-[380px] flex-1 flex-col overflow-hidden rounded-card border border-[var(--line)] bg-ink-1/70">
      <div
        ref={ref}
        onScroll={onScroll}
        tabIndex={0}
        aria-label="Reply text"
        aria-busy={streaming || undefined}
        data-testid="ambient-reply-scroll"
        className="min-h-0 flex-1 overflow-y-auto scroll-smooth px-4 py-3 text-left text-body text-tx [overflow-wrap:anywhere] motion-reduce:scroll-auto"
      >
        {error ? <p role="alert" className="whitespace-pre-wrap text-st-fail">{sanitizeText(text)}</p> : <Markdown text={text} streaming={streaming} className="text-body [&_td]:[overflow-wrap:normal] [&_th]:[overflow-wrap:normal]" />}
      </div>
      {away && (
        <button type="button" onClick={jump} className="press absolute bottom-11 right-3 rounded-full border border-[var(--line-strong)] bg-ink-3 px-3 py-1 text-micro text-tx shadow-lift">Jump to latest</button>
      )}
      <div className="flex shrink-0 items-center gap-1 border-t border-[var(--line)] px-2 py-1">
        <button type="button" onClick={onToggle} aria-expanded={expanded} className="press hov rounded-ctl px-2 py-1 text-small text-st-idle [@media(pointer:coarse)]:min-h-11">{expanded ? 'Show less' : 'Show more'}</button>
        <button type="button" onClick={toAsk} className="press hov ml-auto rounded-ctl px-2 py-1 text-small text-st-idle [@media(pointer:coarse)]:min-h-11">Open in Ask</button>
      </div>
    </section>
  )
}
