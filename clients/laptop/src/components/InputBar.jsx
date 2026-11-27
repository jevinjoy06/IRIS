import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { applyChunk } from '../lib/keybuffer'
import Icon from './Icon'

// Voice is primary, so the field stays out of the way until summoned: it opens
// when the user starts typing anywhere, or presses "/". Esc closes it.
// `seed` is {id, text}: every captured key is appended, so nothing is lost on open.
// `hints`: the Command Center shows a key-hint row under the field; Ambient (small window) leaves it out.
export const COMPOSER_MAX_PX = 192 // the field grows with the text up to this, then scrolls inside itself

export default function InputBar({ open, seed, onOpen, onClose, onSend, disabled, connected, hints = false }) {
  const [value, setValue] = useState('')
  const ref = useRef(null)

  const lastSeed = useRef(0)

  // Append each captured chunk (never replace: keys typed before focus lands
  // must survive), then focus synchronously so later keys go to the field.
  useLayoutEffect(() => {
    if (!open) {
      lastSeed.current = seed.id
      setValue('')
      return
    }
    if (seed.id !== lastSeed.current) {
      lastSeed.current = seed.id
      setValue((v) => applyChunk(v, seed.text))
    }
    const el = ref.current
    if (el && document.activeElement !== el) el.focus()
  }, [open, seed])

  // Fallback if the field was not focusable yet (e.g. enabled on connect).
  useEffect(() => {
    if (!open) return
    const t = requestAnimationFrame(() => {
      const el = ref.current
      if (!el) return
      if (document.activeElement !== el) el.focus()
      el.setSelectionRange(el.value.length, el.value.length)
    })
    return () => cancelAnimationFrame(t)
  }, [open, seed])

  // Grow with the text (rows=1 does not). Height goes through the CSSOM, which the strict CSP allows.
  useLayoutEffect(() => {
    const el = ref.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, COMPOSER_MAX_PX)}px`
  }, [value, open])

  const send = () => {
    const text = value.trim()
    if (!text || disabled) return
    onSend(text)
    setValue('')
    onClose()
  }

  const canSend = !disabled && Boolean(value.trim())

  if (!open) {
    return (
      <button
        onClick={() => onOpen('')}
        aria-keyshortcuts="/"
        className="press group flex min-h-[52px] w-full items-center gap-3 rounded-card border border-[var(--line)] bg-ink-2/70 px-4 py-2.5 text-left text-body text-tx-3 hover:border-[var(--line-strong)] hover:text-tx-2 focus-visible:border-[color-mix(in_srgb,var(--accent)_55%,transparent)] [@media(pointer:coarse)]:min-h-11"
      >
        {connected ? (
          <Icon name="chat" size={16} className="shrink-0 text-tx-3" />
        ) : (
          <span className="spin inline-block h-3.5 w-3.5 shrink-0 rounded-full border-2 border-st-acting/30 border-t-st-acting motion-reduce:animate-none" aria-hidden="true" />
        )}
        <span className="min-w-0 flex-1 truncate">{connected ? 'Speak, or just start typing' : 'Connecting to hub…'}</span>
        <kbd className="shrink-0 rounded-md border border-[var(--line)] bg-ink-1 px-1.5 py-0.5 font-mono text-micro text-tx-3" aria-hidden="true">/</kbd>
      </button>
    )
  }

  const sendBtn = (
    <button
      onClick={send}
      disabled={!canSend}
      className="press grid h-9 w-9 shrink-0 place-items-center rounded-ctl bg-accent text-[var(--on-accent)] transition-colors disabled:bg-transparent disabled:text-tx-3 [@media(pointer:coarse)]:h-11 [@media(pointer:coarse)]:w-11"
      aria-label="Send"
      title="Send (Enter)"
    >
      <Icon name="send" size={15} />
    </button>
  )

  return (
    <div className="w-full rounded-card border border-[var(--line-strong)] bg-ink-2 focus-within:border-[color-mix(in_srgb,var(--accent)_60%,transparent)] focus-within:ring-2 focus-within:ring-accent/25">
      <div className={`flex w-full items-end gap-2 ${hints ? 'px-4 pt-2.5' : 'py-2 pl-4 pr-2'}`}>
        <textarea
          ref={ref}
          value={value}
          onChange={(e) => setValue(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault()
              send()
            } else if (e.key === 'Escape') {
              e.stopPropagation()
              onClose()
            }
          }}
          onBlur={() => !value && onClose()}
          rows={1}
          disabled={!connected}
          aria-label="Message IRIS"
          placeholder={disabled ? 'IRIS is busy…' : 'Ask IRIS'}
          data-bare className="min-w-0 flex-1 resize-none bg-transparent py-1.5 text-lead text-tx outline-none focus-visible:outline-none"
        />
        {!hints && sendBtn}
      </div>
      {hints && (
        <div className="flex items-center gap-2 px-3 pb-2 pt-1">
          <p className="min-w-0 flex-1 truncate pl-1 text-micro text-tx-3 max-sm:hidden">
            <kbd className="font-mono">Enter</kbd> to send · <kbd className="font-mono">Shift+Enter</kbd> for a new line · <kbd className="font-mono">Esc</kbd> to close
          </p>
          <span className="flex-1 sm:hidden" />
          {sendBtn}
        </div>
      )}
    </div>
  )
}
