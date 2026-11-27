import { memo, useEffect, useMemo, useRef, useState } from 'react'
import { parseMarkdown, parseInline, collapse, showInvisibles, safeHref, hostOf, linkInfo, plainText, plainLabel, stripInvisibles, countInvisibles, LIMITS } from '../lib/markdown'

// Safe renderer for assistant messages (UI-01). React elements only: no raw HTML, no
// HTML-injection props, no remote images, http(s) links only. See src/lib/markdown.js.

const STREAM_MS = 60

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    return false
  }
}

// Copies exactly what is safe to paste: bidi, zero-width and control characters are removed
// (the block shows them as \u{XXXX} markers) and a note says how many were dropped (SA-UI01 F7).
function CopyButton({ text, label }) {
  const [state, setState] = useState('')
  const timer = useRef(null)
  useEffect(() => () => clearTimeout(timer.current), [])
  const clean = useMemo(() => stripInvisibles(text), [text])
  const hidden = useMemo(() => countInvisibles(text), [text])
  return (
    <span className="inline-flex items-center gap-1.5">
      {hidden > 0 && <span className="text-micro text-st-warn">{hidden} hidden {hidden === 1 ? 'character' : 'characters'} removed</span>}
      <button
        type="button"
        onClick={async () => {
          setState((await copyText(clean)) ? 'Copied' : 'Blocked')
          clearTimeout(timer.current)
          timer.current = setTimeout(() => setState(''), 1600)
        }}
        className="rounded px-1.5 py-0.5 text-micro text-tx-3 hover:text-tx focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-[var(--accent,#86adff)]"
      >
        {state || label}
      </button>
    </span>
  )
}

const CHIP = 'ml-1 rounded border border-[var(--line)] px-1 text-micro text-st-warn [overflow-wrap:anywhere]'

// Every link shows where it really goes (SA-UI01 F3/F4). The host chip is dropped only when the
// visible text already is that exact ASCII URL. Local-network targets are never a one-click link.
export function Link({ href, children, bare, label }) {
  const text = typeof label === 'string' ? label : typeof children === 'string' ? children : ''
  const info = linkInfo(href, text)
  if (!info) return <span>{children}</span>
  const sameAsUrl = text !== '' && text.replace(/\/$/, '') === info.href.replace(/\/$/, '')
  const warned = info.differs || info.idn || info.mixed
  const showHost = !sameAsUrl && !(bare && !warned)
  const chips = (
    <>
      {showHost && <span className={`ml-1 text-micro [overflow-wrap:anywhere] ${info.differs ? 'font-medium text-tx' : 'text-tx-3'}`}>({info.host})</span>}
      {info.differs && <span className={CHIP} data-link-warning="differs">text differs from destination</span>}
      {info.idn && <span className={CHIP} data-link-warning="idn">punycode/IDN host: check the address</span>}
      {info.mixed && <span className={CHIP} data-link-warning="mixed">mixed scripts in the host name: look-alike risk</span>}
    </>
  )
  if (info.local) {
    return (
      <>
        <span className="text-st-info [overflow-wrap:anywhere]" data-local-link="">{children}</span>
        {!showHost && <span className="ml-1 text-micro text-tx-3 [overflow-wrap:anywhere]">({info.host})</span>}
        {chips}
        <span className={CHIP} data-link-warning="local">local address ({info.local}): not opened from here</span>
        <CopyButton text={info.href} label="Copy link" />
      </>
    )
  }
  return (
    <>
      <a href={info.href} target="_blank" rel="noopener noreferrer" className="text-st-info underline decoration-dotted underline-offset-2 [overflow-wrap:anywhere] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-[var(--accent,#86adff)]">
        {children}
      </a>
      {chips}
    </>
  )
}

function renderInline(nodes, links = true, key = 'i') {
  return nodes.map((n, i) => {
    const k = `${key}.${i}`
    switch (n.t) {
      case 'text': return showInvisibles(n.v)
      case 'br': return <br key={k} />
      case 'code': return <code key={k} className="rounded bg-ink-2 px-1 py-px font-mono text-[0.92em]">{showInvisibles(n.v)}</code>
      case 'strong': return <strong key={k}>{renderInline(n.children, links, k)}</strong>
      case 'em': return <em key={k}>{renderInline(n.children, links, k)}</em>
      case 'del': return <del key={k}>{renderInline(n.children, links, k)}</del>
      case 'math': return <code key={k} className="math-inline rounded bg-ink-2 px-1 py-px font-mono text-[0.92em] italic" title="LaTeX">{showInvisibles(n.v)}</code>
      case 'image': {
        // alt text is untrusted: plain, <= 40 chars, one line, no hidden characters, fixed code-ish style
        const safe = safeHref(n.href)
        const alt = plainLabel(n.alt)
        return (
          <span key={k} className="rounded border border-dashed border-[var(--line)] px-1 font-mono text-micro text-tx-3" data-blocked-image="">
            [{safe ? `blocked remote image from ${hostOf(safe)}` : 'blocked image'}]{alt ? ` alt: ${alt}` : ''}
          </span>
        )
      }
      case 'link':
        if (!links || !safeHref(n.href)) return <span key={k}>{renderInline(n.children, links, k)}</span>
        return (
          <Link key={k} href={n.href} bare={n.bare} label={plainText(n.children)}>
            {n.children.length === 1 && n.children[0].t === 'text' ? showInvisibles(n.children[0].v) : renderInline(n.children, false, k)}
          </Link>
        )
      default: return null
    }
  })
}

// `nodes` are the pre-parsed inline nodes of a block (parseMarkdown shares one budget across the
// message); without them the text is parsed here (captions, tests).
export function Inline({ text, nodes, links = true }) {
  const parsed = useMemo(() => nodes ?? parseInline(text, { autolink: links }), [nodes, text, links])
  return <>{renderInline(parsed, links)}</>
}

function CodeBlock({ lang, text, open }) {
  const shown = showInvisibles(text)
  return (
    <figure className="my-2 overflow-hidden rounded-card border border-[var(--line)] bg-ink-2/60" data-open={open ? 'true' : undefined}>
      <figcaption className="flex items-center justify-between gap-2 border-b border-[var(--line)] px-2 py-0.5 text-micro text-tx-3">
        <span className="font-mono" data-lang="">{lang || 'code'}{open ? ' (still arriving)' : ''}</span>
        {!open && <CopyButton text={text} label="Copy code" />}
      </figcaption>
      <pre className="max-w-full overflow-x-auto p-2 font-mono text-[0.9em] leading-snug"><code>{shown}</code></pre>
    </figure>
  )
}

function MathBlock({ text }) {
  return (
    <figure className="my-2 rounded-card border border-[var(--line)] bg-ink-2/40" data-math="">
      <figcaption className="flex items-center justify-between gap-2 border-b border-[var(--line)] px-2 py-0.5 text-micro text-tx-3">
        <span>LaTeX</span>
        <CopyButton text={text} label="Copy LaTeX" />
      </figcaption>
      <pre className="max-w-full overflow-x-auto p-2 font-mono text-[0.95em] italic leading-snug"><code>{showInvisibles(text)}</code></pre>
    </figure>
  )
}

function Table({ b }) {
  return (
    <div className="my-2 max-w-full overflow-x-auto" role="region" aria-label="Table" tabIndex={0}>
      <table className="w-full border-collapse text-small">
        <thead>
          <tr>
            {b.head.map((h, c) => (
              <th key={c} scope="col" style={b.align[c] ? { textAlign: b.align[c] } : undefined} className="border border-[var(--line)] px-2 py-1 text-left font-medium"><Inline nodes={b.headInline?.[c]} text={h} /></th>
            ))}
          </tr>
        </thead>
        <tbody>
          {b.rows.map((r, ri) => (
            <tr key={ri}>
              {r.map((cell, c) => (
                <td key={c} style={b.align[c] ? { textAlign: b.align[c] } : undefined} className="border border-[var(--line)] px-2 py-1 align-top"><Inline nodes={b.rowsInline?.[ri]?.[c]} text={cell} /></td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

const HEAD_CLASS = ['', 'text-title', 'text-lead', 'text-lead', 'text-small', 'text-small', 'text-small']

// Block objects keep their identity while a message streams (parseMarkdown opts.state), so the
// memo skips every finished block and only the tail re-renders (SA-UI01 F5).
function renderBlock(b) {
  {
    switch (b.t) {
      case 'p': return <p className="my-1.5 [overflow-wrap:anywhere]"><Inline nodes={b.inline} text={b.text} /></p>
      case 'h': {
        const H = `h${Math.min(6, Math.max(1, b.level))}`
        return <H className={`mb-1 mt-3 font-medium ${HEAD_CLASS[b.level]}`}><Inline nodes={b.inline} text={b.text} /></H>
      }
      case 'hr': return <hr className="my-3 border-[var(--line)]" />
      case 'code': return <CodeBlock lang={b.lang} text={b.text} open={b.open} />
      case 'math': return <MathBlock text={b.text} />
      case 'quote': return <blockquote className="my-2 border-l-2 border-[var(--line)] pl-3 text-tx-2"><Blocks blocks={b.children} /></blockquote>
      case 'table': return <Table b={b} />
      case 'ul':
      case 'ol': {
        const L = b.t
        return (
          <L start={b.t === 'ol' && b.start !== 1 ? b.start : undefined} className={`my-1.5 pl-5 ${b.t === 'ol' ? 'list-decimal' : 'list-disc'}`}>
            {b.items.map((it, j) => <li key={j} className="my-0.5"><Blocks blocks={it} /></li>)}
          </L>
        )
      }
      default: return null
    }
  }
}

const Block = memo(function Block({ b }) {
  return renderBlock(b)
})

function Blocks({ blocks }) {
  return blocks.map((b, i) => <Block key={i} b={b} />)
}

// Throttle a fast-changing string: at most one update every STREAM_MS while `active`.
function useThrottled(value, active) {
  const [v, setV] = useState(value)
  const latest = useRef(value)
  latest.current = value
  useEffect(() => {
    if (!active) { setV(value); return undefined }
    const t = setTimeout(() => setV(latest.current), STREAM_MS)
    return () => clearTimeout(t)
  }, [value, active])
  return active ? v : value
}

export default function Markdown({ text, streaming = false, className = '' }) {
  const [expanded, setExpanded] = useState(false)
  const throttled = useThrottled(String(text ?? ''), streaming)
  const { shown, cut } = useMemo(() => {
    if (expanded) return { shown: throttled, cut: false }
    const c = collapse(throttled)
    return { shown: c.text, cut: c.cut }
  }, [throttled, expanded])
  const parseState = useRef({})
  const tree = useMemo(() => parseMarkdown(shown, { streaming, state: parseState.current }), [shown, streaming])
  return (
    <div className={`iris-md min-w-0 max-w-full [overflow-wrap:anywhere] ${className}`} data-streaming={streaming ? 'true' : undefined}>
      <Blocks blocks={tree.blocks} />
      {tree.degraded && <p className="text-micro text-tx-3" data-degraded="">This answer is unusually complex, so the rest is shown as plain text.</p>}
      {tree.truncated && <p className="text-micro text-tx-3">Showing the first {Math.round(LIMITS.hardChars / 1000)} KB of a very long answer.</p>}
      {cut && (
        <button type="button" onClick={() => setExpanded(true)} className="mt-1 rounded text-micro text-st-info underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-[var(--accent,#86adff)]">
          Show more
        </button>
      )}
      {expanded && throttled.length > LIMITS.collapsedChars && (
        <button type="button" onClick={() => setExpanded(false)} className="mt-1 block rounded text-micro text-st-info underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-[var(--accent,#86adff)]">
          Show less
        </button>
      )}
    </div>
  )
}
