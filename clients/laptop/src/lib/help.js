// Tiny markdown for the Help view: headings, paragraphs, bullet and numbered lists, **bold**, `code`, [text](https://...).
// Pure and safe: output is a plain tree the view renders as React elements (never innerHTML).
export function parseInline(s) {
  const out = []
  const re = /\*\*([^*]+)\*\*|`([^`]+)`|\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g
  let last = 0
  let m
  while ((m = re.exec(s))) {
    if (m.index > last) out.push({ t: 'text', v: s.slice(last, m.index) })
    if (m[1] !== undefined) out.push({ t: 'b', v: m[1] })
    else if (m[2] !== undefined) out.push({ t: 'code', v: m[2] })
    else out.push({ t: 'a', v: m[3], href: m[4] })
    last = m.index + m[0].length
  }
  if (last < s.length) out.push({ t: 'text', v: s.slice(last) })
  return out
}

export function parseMarkdown(md) {
  const blocks = []
  let list = null
  let para = []
  const flushPara = () => {
    if (para.length) blocks.push({ t: 'p', inline: parseInline(para.join(' ')) })
    para = []
  }
  const flushList = () => {
    if (list) blocks.push(list)
    list = null
  }
  for (const raw of String(md).replace(/\r/g, '').split('\n')) {
    const line = raw.trimEnd()
    const h = /^(#{1,3})\s+(.*)$/.exec(line)
    const ul = /^\s*[-*]\s+(.*)$/.exec(line)
    const ol = /^\s*\d+[.)]\s+(.*)$/.exec(line)
    if (h) {
      flushPara()
      flushList()
      blocks.push({ t: 'h', level: h[1].length, inline: parseInline(h[2]) })
      continue
    }
    if (ul || ol) {
      flushPara()
      const kind = ul ? 'ul' : 'ol'
      if (!list || list.t !== kind) {
        flushList()
        list = { t: kind, items: [] }
      }
      list.items.push(parseInline((ul || ol)[1]))
      continue
    }
    if (!line.trim()) {
      flushPara()
      flushList()
      continue
    }
    flushList()
    para.push(line.trim())
  }
  flushPara()
  flushList()
  return blocks
}

// help/<order>-<id>.md; the first heading is the title.
export function topicsFromFiles(files) {
  return Object.entries(files)
    .map(([p, raw]) => {
      const base = p.split('/').pop().replace(/\.md(\?raw)?$/, '')
      const id = base.replace(/^\d+-/, '')
      const md = typeof raw === 'string' ? raw : raw?.default ?? ''
      const title = /^#\s+(.*)$/m.exec(md)?.[1]?.trim() || id
      return { order: base, id, title, blocks: parseMarkdown(md), text: md.toLowerCase() }
    })
    .sort((a, b) => a.order.localeCompare(b.order))
}

export function searchTopics(topics, q) {
  const s = q.trim().toLowerCase()
  return s ? topics.filter((t) => t.text.includes(s) || t.title.toLowerCase().includes(s)) : topics
}
