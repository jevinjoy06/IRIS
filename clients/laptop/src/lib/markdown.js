// Safe Markdown for assistant messages (UI-01). Pure functions, no DOM and no HTML anywhere:
// parseMarkdown() returns a plain tree that components/Markdown.jsx turns into React elements,
// so model output can never become markup. Raw HTML is just text. Links are http/https only,
// images are never loaded, math is shown as LaTeX source (no katex dependency yet).
//
// Cost model (SA-UI01 F1/F2/F5). Block parsing is a single forward pass (blank-line runs are
// skipped in one step). Inline parsing never searches forward for a closer one opener at a time:
// each delimiter kind gets one precomputed, sorted list of VALID closer positions (built in one
// pass, validity does not depend on the opener) and an opener finds its closer by binary search,
// so unmatched `*`, `_`, `~~`, `$` and backtick openers cost O(log n) each. On top of that every
// parse carries an operation budget (LIMITS.opBudget, charged per scanned character, per link
// scan and per list build); when it runs out the REST of the message is emitted as plain text
// instead of blocking the UI. Streaming re-parses only the last two top-level blocks
// (parseMarkdown opts.state), so a growing message costs O(new text) per tick.
import { sanitizeText } from './util.js'

export const LIMITS = {
  hardChars: 200000, // never parse more than this
  collapsedChars: 6000, // default "show more" threshold
  collapsedLines: 80,
  inlineChars: 20000, // per block; the rest renders as plain text
  opBudget: 1500000, // whole-message operation budget; the rest degrades to plain text
  listDepth: 6,
  quoteDepth: 4,
  inlineDepth: 5,
  urlChars: 2000,
  tableRows: 200,
  tableCols: 20,
  labelChars: 40, // image alt text / other untrusted labels shown in the UI
  langChars: 16, // fence language label
}

// --- URL policy ---------------------------------------------------------------------------

// Returns a normalised http(s) URL string or null. Never returns javascript:, data:, file:, etc.
export function safeHref(raw) {
  if (typeof raw !== 'string') return null
  const s = raw.trim()
  if (!s || s.length > LIMITS.urlChars) return null
  if (URL_BAD.test(s)) return null
  if (!/^https?:\/\//i.test(s)) return null
  let u
  try {
    u = new URL(s)
  } catch {
    return null
  }
  if (u.protocol !== 'http:' && u.protocol !== 'https:') return null
  if (!u.hostname) return null
  if (u.username || u.password) return null // user:pass@host is a classic spoof
  return u.href
}

export function hostOf(href) {
  try {
    const h = new URL(href).hostname
    return h.startsWith('xn--') || h.includes('.xn--') ? `${h} (punycode: check the address)` : h
  } catch {
    return ''
  }
}

// RFC 3492 decoder, only so the mixed-script check can look inside xn-- labels. null on bad input.
function punyDecode(input) {
  const base = 36, tMin = 1, tMax = 26, skew = 38, damp = 700
  const out = []
  let n = 128, i = 0, bias = 72
  let b = input.lastIndexOf('-')
  if (b < 0) b = 0
  for (let j = 0; j < b; j++) {
    if (input.charCodeAt(j) >= 128) return null
    out.push(input.charCodeAt(j))
  }
  const digit = (c) => (c >= 48 && c < 58 ? c - 22 : c >= 65 && c < 91 ? c - 65 : c >= 97 && c < 123 ? c - 97 : base)
  const adapt = (delta, num, first) => {
    let k = 0
    delta = first ? Math.floor(delta / damp) : delta >> 1
    delta += Math.floor(delta / num)
    for (; delta > ((base - tMin) * tMax) >> 1; k += base) delta = Math.floor(delta / (base - tMin))
    return Math.floor(k + ((base - tMin + 1) * delta) / (delta + skew))
  }
  for (let idx = b > 0 ? b + 1 : 0; idx < input.length; ) {
    const oldi = i
    for (let w = 1, k = base; ; k += base) {
      if (idx >= input.length) return null
      const d = digit(input.charCodeAt(idx++))
      if (d >= base) return null
      i += d * w
      const t = k <= bias ? tMin : k >= bias + tMax ? tMax : k - bias
      if (d < t) break
      w *= base - t
    }
    const len = out.length + 1
    bias = adapt(i - oldi, len, oldi === 0)
    n += Math.floor(i / len)
    i %= len
    if (n > 0x10ffff) return null
    out.splice(i++, 0, n)
  }
  try {
    return String.fromCodePoint(...out)
  } catch {
    return null
  }
}

const SCRIPTS = [/\p{Script=Latin}/u, /\p{Script=Cyrillic}/u, /\p{Script=Greek}/u, /\p{Script=Armenian}/u, /\p{Script=Hebrew}/u, /\p{Script=Arabic}/u, /\p{Script=Han}/u, /\p{Script=Hiragana}/u, /\p{Script=Katakana}/u, /\p{Script=Hangul}/u, /\p{Script=Thai}/u, /\p{Script=Devanagari}/u]
function mixedScripts(label) {
  let n = 0
  for (const re of SCRIPTS) if (re.test(label)) n++
  return n > 1
}

function v4Local(a, b) {
  return a === 0 || a === 10 || a === 127 || (a === 100 && b >= 64 && b <= 127) || (a === 169 && b === 254) || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168) || (a === 198 && (b === 18 || b === 19)) || a >= 224
}

// Non-empty reason string when `host` (a URL.hostname, already WHATWG-normalised, so integer,
// hex and octal IPv4 spellings arrive as dotted quads) points at this machine or a private network.
export function localKind(host) {
  const h = String(host || '').toLowerCase().replace(/\.$/, '')
  if (!h) return 'empty host'
  if (h.startsWith('[')) {
    const v6 = h.slice(1, -1)
    if (v6 === '::' || v6 === '::1') return 'loopback'
    if (/^fe[89ab][0-9a-f]:/.test(v6)) return 'link-local'
    if (/^f[cd][0-9a-f]{2}:/.test(v6)) return 'private network'
    if (/^ff[0-9a-f]{2}:/.test(v6)) return 'multicast'
    const m = /^::(?:ffff:)?([0-9a-f]{1,4}):([0-9a-f]{1,4})$/.exec(v6)
    if (m && v4Local(Number.parseInt(m[1], 16) >> 8, Number.parseInt(m[1], 16) & 255)) return 'IPv4-mapped local address'
    return ''
  }
  const q = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(h)
  if (q) return v4Local(+q[1], +q[2]) ? 'private network' : ''
  if (!h.includes('.')) return 'bare hostname'
  if (/\.(local|localhost|internal|lan|home|intranet|corp|private)$/.test(h) || h.endsWith('.home.arpa')) return 'local network name'
  return ''
}

const TLDS = 'com|org|net|io|edu|gov|dev|app|ai|co|uk|de|fr|ru|cn|info|biz|xyz|me|us|ca|au|in|nl|jp|tv|cc|site|online'
const HOSTLIKE = new RegExp(`^(?:[\\p{L}\\p{N}-]+\\.)+(?:${TLDS})$`, 'iu')

// Hosts the visible link text pretends to point at (lower-cased), e.g. "paypal.com" or
// "https://paypal.com/signin". Used to flag "text differs from destination".
function claimedHosts(label) {
  const res = []
  for (const tok of String(label || '').split(/\s+/).slice(0, 30)) {
    const m = /^(?:[a-z][a-z0-9+.-]*:\/\/)?(?:[^\s/?#@]*@)?([^\s/?#:]+)(?::\d+)?(?:[/?#]\S*)?$/iu.exec(tok.replace(/[.,;:!?'")\]]+$/, ''))
    if (!m) continue
    const hasScheme = /^[a-z][a-z0-9+.-]*:\/\//i.test(tok)
    if (hasScheme || /^www\./i.test(m[1]) || HOSTLIKE.test(m[1])) res.push(m[1].toLowerCase())
  }
  return res
}

// Everything the UI needs to show a link honestly, or null when the URL is not acceptable.
// host: the real (ASCII/punycode) host. idn: it has xn-- labels. mixed: a label mixes scripts.
// local: reason string when it is a loopback/LAN/link-local/bare-host target. differs: the
// visible text names a different host than the destination.
export function linkInfo(href, label = '') {
  const safe = safeHref(href)
  if (!safe) return null
  const host = new URL(safe).hostname
  const labels = host.split('.')
  const idn = labels.some((l) => l.startsWith('xn--'))
  const mixed = labels.some((l) => mixedScripts(l.startsWith('xn--') ? (punyDecode(l.slice(4)) ?? '') : l))
  return { href: safe, host, idn, mixed, local: localKind(host), differs: claimedHosts(label).some((c) => c !== host) }
}

// --- sanitising helpers -------------------------------------------------------------------

// Character ranges built from code points so this file holds no invisible characters.
const cc = (n) => '\\u' + n.toString(16).padStart(4, '0')
const klass = (r) => r.map(([a, b]) => (a === b ? cc(a) : cc(a) + '-' + cc(b))).join('')
const URL_BAD = new RegExp('[' + klass([[0, 0x20], [0x7f, 0x9f], [0x200b, 0x200f], [0x202a, 0x202e], [0x2060, 0x206f], [0xfeff, 0xfeff]]) + ']')
// Same character class as util.sanitizeText: controls except tab/newline, soft hyphen, zero-width, bidi, BOM, lone surrogates.
const SPOOFABLE = new RegExp('[' + klass([[0, 8], [0xb, 0x1f], [0x7f, 0x9f], [0xad, 0xad], [0x61c, 0x61c], [0x180e, 0x180e], [0x200b, 0x200f], [0x202a, 0x202e], [0x2060, 0x206f], [0xfeff, 0xfeff], [0xfff9, 0xfffb]]) + ']|[\\ud800-\\udbff](?![\\udc00-\\udfff])|(?<![\\ud800-\\udbff])[\\udc00-\\udfff]', 'g')

export const stripInvisibles = (s) => String(s ?? '').replace(SPOOFABLE, '')
export const countInvisibles = (s) => (String(s ?? '').match(SPOOFABLE) || []).length

// Untrusted label (image alt text, ...): single line, no hidden characters, hard length cap.
export function plainLabel(s, max = LIMITS.labelChars) {
  const t = stripInvisibles(s).replace(/\s+/g, ' ').trim()
  return t.length > max ? t.slice(0, max) + String.fromCharCode(0x2026) : t
}

// --- inline --------------------------------------------------------------------------------

const PUNCT = /[\\`*_{}[\]()#+\-.!~$|<>"'&]/

function isSpace(ch) {
  return ch === undefined || ch === '' || /\s/.test(ch)
}

export function newBudget() {
  return { used: 0, max: LIMITS.opBudget, exhausted: false }
}

// first index of a sorted array whose value is >= x
function lowerBound(arr, x) {
  let lo = 0
  let hi = arr.length
  while (lo < hi) {
    const mid = (lo + hi) >> 1
    if (arr[mid] < x) lo = mid + 1
    else hi = mid
  }
  return lo
}

// Per-block lookup tables: sorted valid-closer positions per delimiter, built lazily in one pass.
function makeCtx(s, bud) {
  const closers = new Map()
  let runs = null
  let nls = null
  const charge = (n) => { bud.used += n }
  const scan = (d, ok) => {
    const a = []
    for (let p = s.indexOf(d); p !== -1; p = s.indexOf(d, p + 1)) if (ok(p)) a.push(p)
    charge((s.length >> 4) + a.length + 1)
    return a
  }
  const first = (arr, from) => {
    charge(1 + (31 - Math.clz32(arr.length + 1)))
    const k = lowerBound(arr, from)
    return k < arr.length ? arr[k] : -1
  }
  return {
    // first valid emphasis/del closer for delimiter d at or after `from`
    closer(d, from) {
      let a = closers.get(d)
      if (!a) {
        const c = d[0]
        const n = d.length
        a = scan(d, (j) => !isSpace(s[j - 1]) && s[j + n] !== c && s[j - 1] !== c)
        closers.set(d, a)
      }
      return first(a, from)
    },
    mathCloser(from) {
      let a = closers.get('$')
      if (!a) {
        a = scan('$', (j) => !isSpace(s[j - 1]) && !/[0-9]/.test(s[j + 1] ?? ''))
        closers.set('$', a)
      }
      return first(a, from)
    },
    // closing backtick run of exactly n backticks at or after `from`
    tick(n, from) {
      if (!runs) {
        runs = new Map()
        for (let p = s.indexOf('`'); p !== -1; ) {
          let q = p
          while (s[q] === '`') q++
          const len = q - p
          if (!runs.has(len)) runs.set(len, [])
          runs.get(len).push(p)
          p = s.indexOf('`', q)
        }
        charge((s.length >> 4) + 1)
      }
      const a = runs.get(n)
      return a ? first(a, from) : -1
    },
    hasNewline(a, b) {
      if (!nls) nls = scan('\n', () => true)
      const k = lowerBound(nls, a)
      return k < nls.length && nls[k] < b
    },
  }
}

// text -> [{t:'text'|'code'|'strong'|'em'|'del'|'link'|'image'|'math'|'br', ...}]
// opts.budget: shared operation budget (parseMarkdown passes one per message).
export function parseInline(src, opts = {}) {
  const text = String(src ?? '')
  const bud = opts.budget || newBudget()
  if (bud.used >= bud.max) {
    bud.exhausted = true
    return text ? [{ t: 'text', v: text }] : []
  }
  const limit = Math.min(text.length, LIMITS.inlineChars)
  const tail = text.length > limit ? text.slice(limit) : ''
  const s = text.slice(0, limit)
  const out = parseRange(s, 0, s.length, 0, makeCtx(s, bud), bud, opts)
  if (tail) out.push({ t: 'text', v: tail })
  return mergeText(out)
}

function mergeText(nodes) {
  const res = []
  for (const n of nodes) {
    const last = res[res.length - 1]
    if (n.t === 'text' && last && last.t === 'text') last.v += n.v
    else res.push(n)
  }
  return res
}

function parseRange(s, start, end, depth, ctx, bud, opts) {
  const out = []
  let buf = ''
  const flush = () => {
    if (buf) out.push({ t: 'text', v: buf })
    buf = ''
  }
  let i = start
  while (i < end) {
    if (++bud.used > bud.max) {
      // budget gone: the rest of this range (and, via the callers, of the message) is plain text
      bud.exhausted = true
      buf += s.slice(i, end)
      break
    }
    const c = s[i]
    if (c === '\\' && i + 1 < end) {
      if (PUNCT.test(s[i + 1])) {
        buf += s[i + 1]
        i += 2
        continue
      }
      if (s[i + 1] === '\n') {
        flush()
        out.push({ t: 'br' })
        i += 2
        continue
      }
    }
    if (c === '\n') {
      flush()
      out.push({ t: 'br' })
      i++
      continue
    }
    if (c === '`') {
      let n = 1
      while (s[i + n] === '`' && i + n < end) n++
      const fence = '`'.repeat(n)
      const j = ctx.tick(n, i + n)
      if (j !== -1 && j + n <= end) {
        flush()
        let v = s.slice(i + n, j).replace(/\n/g, ' ')
        if (v.length > 2 && v.startsWith(' ') && v.endsWith(' ') && v.trim()) v = v.slice(1, -1)
        out.push({ t: 'code', v })
        i = j + n
        continue
      }
      buf += fence
      i += n
      continue
    }
    if (depth < LIMITS.inlineDepth) {
      // images and links
      if ((c === '!' && s[i + 1] === '[') || c === '[') {
        const isImg = c === '!'
        const r = parseLink(s, isImg ? i + 1 : i, end, bud)
        if (r) {
          flush()
          if (isImg) out.push({ t: 'image', alt: s.slice(r.textStart, r.textEnd), href: r.href })
          else out.push({ t: 'link', href: r.href, children: parseRange(s, r.textStart, r.textEnd, depth + 1, ctx, bud, opts) })
          i = r.next
          continue
        }
      }
      // strong / del / em
      if (c === '*' || c === '_' || c === '~') {
        const double = s[i + 1] === c
        const d = double ? c + c : c
        if (!(c === '~' && !double)) {
          const after = s[i + d.length]
          const before = s[i - 1]
          // intraword underscores are literal (snake_case)
          const intra = c === '_' && before !== undefined && /[A-Za-z0-9]/.test(before)
          if (!isSpace(after) && after !== c && !intra) {
            const j = ctx.closer(d, i + d.length)
            if (j !== -1 && j < end && j > i + d.length) {
              flush()
              const t = c === '~' ? 'del' : double ? 'strong' : 'em'
              out.push({ t, children: parseRange(s, i + d.length, j, depth + 1, ctx, bud, opts) })
              i = j + d.length
              continue
            }
          }
        }
        buf += d
        i += d.length
        continue
      }
    }
    // inline math: $x$ (no spaces inside edges, closer not followed by a digit)
    if (c === '$' && s[i + 1] !== '$' && !isSpace(s[i + 1])) {
      const j = ctx.mathCloser(i + 1)
      if (j !== -1 && j < end && j - i <= 400 && !ctx.hasNewline(i + 1, j)) {
        flush()
        out.push({ t: 'math', v: s.slice(i + 1, j) })
        i = j + 1
        continue
      }
    }
    // bare http(s) URL
    if ((c === 'h' || c === 'H') && opts.autolink !== false && /^https?:\/\//i.test(s.slice(i, i + 8)) && !/[A-Za-z0-9]/.test(s[i - 1] ?? '')) {
      let j = i
      while (j < end && j - i < LIMITS.urlChars && !/[\s<>"]/.test(s[j])) j++
      bud.used += j - i
      let raw = s.slice(i, j)
      raw = raw.replace(/[.,;:!?'")\]]+$/, '')
      const href = safeHref(raw)
      if (href) {
        flush()
        out.push({ t: 'link', href, children: [{ t: 'text', v: raw }], bare: true })
        i += raw.length
        continue
      }
    }
    buf += c
    i++
  }
  flush()
  return out
}

// [text](url "title") starting at s[i] === '['. Returns null when it is not a well formed link.
function parseLink(s, i, end, bud) {
  let depth = 0
  let j = i
  const maxScan = Math.min(end, i + 1000)
  for (; j < maxScan; j++) {
    const ch = s[j]
    if (ch === '\\') { j++; continue }
    if (ch === '[') depth++
    else if (ch === ']') {
      depth--
      if (depth === 0) break
    }
  }
  bud.used += j - i
  if (j >= maxScan || s[j] !== ']' || s[j + 1] !== '(') return null
  const textStart = i + 1
  const textEnd = j
  let k = j + 2
  const urlMax = Math.min(end, k + LIMITS.urlChars + 200)
  let parens = 0
  let urlEnd = -1
  for (; k < urlMax; k++) {
    const ch = s[k]
    if (ch === '\n') break
    if (ch === '(') parens++
    else if (ch === ')') {
      if (parens === 0) { urlEnd = k; break }
      parens--
    }
  }
  bud.used += k - j
  if (urlEnd === -1) return null
  let rawUrl = s.slice(j + 2, urlEnd).trim()
  const sp = rawUrl.search(/\s/)
  if (sp !== -1) rawUrl = rawUrl.slice(0, sp) // drop the "title"
  if (rawUrl.startsWith('<') && rawUrl.endsWith('>')) rawUrl = rawUrl.slice(1, -1)
  return { textStart, textEnd, href: rawUrl, next: urlEnd + 1 }
}

// Visible text of an inline tree (used to compare link text with its destination).
export function plainText(nodes) {
  let t = ''
  for (const n of nodes || []) t += n.t === 'text' || n.t === 'code' || n.t === 'math' ? n.v : n.children ? plainText(n.children) : ''
  return t
}

// --- blocks --------------------------------------------------------------------------------

const FENCE_OPEN = /^( {0,3})(`{3,}|~{3,})\s*([^\s`]*)[^`]*$/
const HEADING = /^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$/
const HR = /^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$/
const LIST_ITEM = /^( *)([-*+]|\d{1,9}[.)])[ \t]+(.*)$/
const TABLE_SEP = /^ {0,3}\|?[ \t]*:?-{1,}:?[ \t]*(?:\|[ \t]*:?-{1,}:?[ \t]*)*\|?[ \t]*$/

function splitRow(line) {
  let l = line.trim()
  if (l.startsWith('|')) l = l.slice(1)
  if (l.endsWith('|') && !l.endsWith('\\|')) l = l.slice(0, -1)
  const cells = []
  let cur = ''
  for (let i = 0; i < l.length; i++) {
    if (l[i] === '\\' && l[i + 1] === '|') { cur += '|'; i++ } else if (l[i] === '|') { cells.push(cur.trim()); cur = '' } else cur += l[i]
  }
  cells.push(cur.trim())
  return cells.slice(0, LIMITS.tableCols)
}

// Parse a whole message. `streaming` only affects how an unclosed fence is flagged (open:true);
// the shape is otherwise identical so a growing message does not reshuffle already-rendered blocks.
// opts.state (a plain object the caller keeps between calls) makes a growing message incremental:
// when the new text extends the previous text only the last two top-level blocks are re-parsed and
// the earlier block objects are reused as-is (stable identity, so React can skip them).
// Returns {blocks, truncated, degraded, work}: degraded = the operation budget ran out and the rest
// of the message is plain text; work = budget units spent by THIS call (for tests and tuning).
export function parseMarkdown(src, opts = {}) {
  let text = String(src ?? '')
  let truncated = false
  if (text.length > LIMITS.hardChars) {
    text = text.slice(0, LIMITS.hardChars)
    truncated = true
  }
  const norm = text.replace(/\r\n?/g, '\n')
  const bud = newBudget()
  const st = opts.state
  let blocks = []
  let starts = []
  let opsAt = []
  let from = 0
  if (st && st.norm && st.blocks && st.blocks.length > 2 && norm.startsWith(st.norm)) {
    const keep = st.blocks.length - 2
    blocks = st.blocks.slice(0, keep)
    starts = st.starts.slice(0, keep)
    opsAt = st.opsAt.slice(0, keep)
    from = st.starts[keep]
    bud.used = st.opsAt[keep - 1]
  }
  const startUsed = bud.used
  const lines = norm.split('\n')
  const fresh = parseBlocks(from ? lines.slice(from) : lines, 0, { ...opts, budget: bud }, { starts, opsAt }, from)
  blocks = blocks.concat(fresh)
  if (st) {
    st.norm = norm
    st.blocks = blocks
    st.starts = starts
    st.opsAt = opsAt
  }
  return { blocks, truncated, degraded: bud.used >= bud.max || bud.exhausted, work: bud.used - startUsed }
}

// Fill in the parsed inline nodes of a block (shared message budget; plain text once it is spent).
function finishInline(node, bud) {
  if (!bud) return
  if (node.t === 'p' || node.t === 'h') node.inline = parseInline(node.text, { budget: bud })
  else if (node.t === 'table') {
    node.headInline = node.head.map((h) => parseInline(h, { budget: bud }))
    node.rowsInline = node.rows.map((r) => r.map((cell) => parseInline(cell, { budget: bud })))
  }
}

// `rec` (top level only) records each block's first line (+ base) and the budget spent so far,
// which is what lets parseMarkdown resume from an earlier block while streaming.
function parseBlocks(lines, depth, opts, rec, base = 0) {
  const res = []
  let i = 0
  let cur = 0
  let paraStart = 0
  let para = []
  const out = {
    push(node, st = cur) {
      finishInline(node, opts.budget)
      res.push(node)
      if (rec) {
        rec.starts.push(st + base)
        rec.opsAt.push(opts.budget ? opts.budget.used : 0)
      }
    },
  }
  const flushPara = () => {
    if (para.length) out.push({ t: 'p', text: para.join('\n') }, paraStart)
    para = []
  }
  while (i < lines.length) {
    cur = i
    const line = lines[i]
    if (!line.trim()) { flushPara(); i++; continue }

    const fm = FENCE_OPEN.exec(line)
    if (fm) {
      flushPara()
      const mark = fm[2]
      const indent = fm[1].length
      const body = []
      i++
      let closed = false
      while (i < lines.length) {
        const l = lines[i]
        const t = l.trim()
        if (t.startsWith(mark[0].repeat(mark.length)) && /^[`~]+$/.test(t) && t[0] === mark[0]) { closed = true; i++; break }
        body.push(indent ? l.replace(new RegExp(`^ {0,${indent}}`), '') : l)
        i++
      }
      out.push({ t: 'code', lang: cleanLang(fm[3]), text: body.join('\n'), open: !closed })
      continue
    }
    // $$ ... $$ display math (also single-line $$x$$)
    if (/^ {0,3}\$\$/.test(line)) {
      const one = /^ {0,3}\$\$(.+?)\$\$\s*$/.exec(line)
      if (one) { flushPara(); out.push({ t: 'math', text: one[1].trim() }); i++; continue }
      if (line.trim() === '$$') {
        let j = i + 1
        while (j < lines.length && lines[j].trim() !== '$$') j++
        if (j < lines.length) {
          flushPara()
          out.push({ t: 'math', text: lines.slice(i + 1, j).join('\n') })
          i = j + 1
          continue
        }
        // unclosed $$ while streaming (or malformed): plain paragraph until it closes
      }
    }
    const hm = HEADING.exec(line)
    if (hm) { flushPara(); out.push({ t: 'h', level: hm[1].length, text: hm[2] }); i++; continue }
    if (HR.test(line)) { flushPara(); out.push({ t: 'hr' }); i++; continue }

    if (/^ {0,3}>/.test(line)) {
      flushPara()
      const q = []
      while (i < lines.length && /^ {0,3}>/.test(lines[i])) { q.push(lines[i].replace(/^ {0,3}> ?/, '')); i++ }
      if (depth >= LIMITS.quoteDepth) out.push({ t: 'p', text: q.join('\n') })
      else out.push({ t: 'quote', children: parseBlocks(q, depth + 1, opts) })
      continue
    }

    if (LIST_ITEM.test(line)) {
      flushPara()
      const r = parseList(lines, i, depth, opts)
      out.push(r.node)
      i = r.next
      continue
    }

    // table: header row + separator row
    if (line.includes('|') && i + 1 < lines.length && lines[i + 1].includes('-') && TABLE_SEP.test(lines[i + 1]) && lines[i + 1].includes('|')) {
      flushPara()
      const head = splitRow(line)
      const sep = splitRow(lines[i + 1])
      if (sep.length === head.length || sep.length > 0) {
        const align = head.map((_, c) => {
          const s = sep[c] || ''
          return s.startsWith(':') && s.endsWith(':') ? 'center' : s.endsWith(':') ? 'right' : s.startsWith(':') ? 'left' : null
        })
        const rows = []
        i += 2
        while (i < lines.length && lines[i].trim() && lines[i].includes('|') && rows.length < LIMITS.tableRows) {
          const cells = splitRow(lines[i])
          rows.push(head.map((_, c) => cells[c] ?? ''))
          i++
        }
        out.push({ t: 'table', head, align, rows })
        continue
      }
    }
    if (!para.length) paraStart = i
    para.push(line)
    i++
  }
  flushPara()
  return res
}

function cleanLang(l) {
  const m = new RegExp(`^[A-Za-z0-9_+#.-]{1,${LIMITS.langChars}}`).exec(l || '')
  return m ? m[0].toLowerCase() : ''
}

function parseList(lines, start, depth, opts) {
  const first = LIST_ITEM.exec(lines[start])
  const baseIndent = first[1].length
  const ordered = /\d/.test(first[2][0])
  const startNum = ordered ? Number.parseInt(first[2], 10) : 1
  const items = []
  let i = start
  while (i < lines.length) {
    const m = LIST_ITEM.exec(lines[i])
    if (!m || m[1].length !== baseIndent || /\d/.test(m[2][0]) !== ordered) break
    const content = [m[3]]
    i++
    // continuation: lines indented deeper than the marker (nested lists / wrapped text)
    while (i < lines.length) {
      const l = lines[i]
      if (!l.trim()) {
        // Blank run: find the next non-blank line ONCE and jump to it (linear, SA-UI01 F1). The run
        // continues the item only if that line is indented deeper than the marker; one '' is kept.
        let k = i + 1
        while (k < lines.length && !lines[k].trim()) k++
        if (k < lines.length && /^ */.exec(lines[k])[0].length > baseIndent) { content.push(''); i = k; continue }
        break
      }
      const ind = /^ */.exec(l)[0].length
      if (ind > baseIndent) { content.push(l.slice(Math.min(ind, baseIndent + 2))); i++; continue }
      if (LIST_ITEM.test(l)) break
      if (HEADING.test(l) || FENCE_OPEN.test(l) || /^ {0,3}>/.test(l)) break
      content.push(l) // lazy continuation
      i++
    }
    const tight = content.slice()
    const children = depth >= LIMITS.listDepth ? [{ t: 'p', text: tight.join('\n') }] : parseBlocks(tight, depth + 1, opts)
    items.push(children)
    if (items.length >= 2000) break
  }
  return { node: { t: ordered ? 'ol' : 'ul', start: startNum, items }, next: Math.max(i, start + 1) }
}

// --- size caps / display helpers ----------------------------------------------------------

// Cut `text` for the collapsed view. Returns {text, cut}; cut=true means "show more" applies.
export function collapse(text, { chars = LIMITS.collapsedChars, lines = LIMITS.collapsedLines } = {}) {
  const s = String(text ?? '')
  let end = s.length
  if (end > chars) end = chars
  // line cap
  let nl = -1
  for (let n = 0; n < lines; n++) {
    nl = s.indexOf('\n', nl + 1)
    if (nl === -1) break
  }
  if (nl !== -1 && nl < end) end = nl
  if (end >= s.length) return { text: s, cut: false }
  const brk = s.lastIndexOf('\n', end)
  if (brk > end * 0.5) end = brk
  return { text: s.slice(0, end), cut: true }
}

// Bidi / zero-width / control characters become visible \u{XXXX} markers (same rule as lists).
export const showInvisibles = (s) => sanitizeText(String(s ?? ''))

// Ambient caption: inline only, code blocks collapse to a short pointer.
export function captionSource(text) {
  const s = String(text ?? '').slice(0, 2000)
  const { blocks } = parseMarkdown(s)
  const parts = []
  const walk = (bs) => {
    for (const b of bs) {
      if (b.t === 'code') parts.push('code on screen (open Conversations)')
      else if (b.t === 'math') parts.push(b.text)
      else if (b.t === 'table') parts.push('table on screen')
      else if (b.t === 'hr') continue
      else if (b.t === 'quote') walk(b.children)
      else if (b.t === 'ul' || b.t === 'ol') for (const it of b.items) walk(it)
      else if (b.text) parts.push(b.text)
    }
  }
  walk(blocks)
  return parts.join(' ').replace(/\s+/g, ' ').trim()
}
