// UI-01 safe Markdown: pure parser tests plus rendered-markup tests (esbuild bundles the JSX, react-dom/server renders).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL, fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const esbuild = require('esbuild')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const M = await import(pathToFileURL(path.join(ROOT, 'src/lib/markdown.js')).href)

async function loadNs(rel) {
  const out = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'iris-md-')), 'bundle.mjs')
  await esbuild.build({
    entryPoints: [path.join(ROOT, rel)], outfile: out, bundle: true, format: 'esm', platform: 'node', jsx: 'automatic',
    external: ['react', 'react-dom', 'react/jsx-runtime'], logLevel: 'silent',
    define: { 'import.meta.env': '{"DEV":false}' }, loader: { '.js': 'jsx' },
  })
  fs.writeFileSync(out, fs.readFileSync(out, 'utf8').replace(/from "(react|react-dom|react\/jsx-runtime)"/g, (_, m) => `from "${pathToFileURL(require.resolve(m)).href}"`))
  return import(pathToFileURL(out).href)
}
const MD = await loadNs('src/components/Markdown.jsx')
const render = (text, props = {}) => renderToStaticMarkup(React.createElement(MD.default, { text, ...props }))

// A rendered page must not contain live markup from the input: only tags our components emit.
const ALLOWED = new Set(['div', 'p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'hr', 'figure', 'figcaption', 'pre', 'code', 'span', 'a', 'strong', 'em', 'del', 'br', 'ul', 'ol', 'li', 'blockquote', 'table', 'thead', 'tbody', 'tr', 'th', 'td', 'button'])
function assertInert(h) {
  for (const m of h.matchAll(/<\/?([a-zA-Z][a-zA-Z0-9]*)/g)) assert.ok(ALLOWED.has(m[1].toLowerCase()), `unexpected tag <${m[1]}> in ${h.slice(0, 300)}`)
  assert.ok(!/<img|<script|<svg|<iframe|<style|<form|<input|<object|<embed|<link|<meta/i.test(h))
  const tags = h.match(/<[^>]*>/g) || []
  assert.ok(!tags.some((t) => /\son[a-z]+=/i.test(t)), 'event handler attribute')
  for (const m of h.matchAll(/href="([^"]*)"/g)) assert.match(m[1], /^https?:\/\//, `bad href ${m[1]}`)
  assert.ok(!tags.some((t) => /\ssrc=/i.test(t)), 'no src attributes at all')
}

const HOSTILE = [
  '<script>alert(1)</script>',
  '<img src=x onerror=alert(1)>',
  '<svg onload=alert(1)><circle/></svg>',
  '[x](javascript:alert(1))',
  '[x](JaVaScRiPt:alert(1))',
  '[x](  javascript:alert(1))',
  '[x](data:text/html;base64,PHNjcmlwdD4=)',
  '[x](vbscript:msgbox(1))',
  '[x](file:///C:/Windows/win.ini)',
  '[x](//evil.example/a)',
  '[x](https://user:pw@evil.example/)',
  '[x](java\tscript:alert(1))',
  '![x](https://evil.example/track.png)',
  '![x](data:image/svg+xml;base64,PHN2Zz4=)',
  '![x](javascript:alert(1))',
  '[![x](https://evil.example/t.png)](https://evil.example/)',
  '<a href="javascript:alert(1)">x</a>',
  '&lt;script&gt;alert(1)&lt;/script&gt; &#60;img src=x&#62;',
  '**<img src=x onerror=alert(1)>**',
  '*[x](javascript:alert(1))*',
  '[[x](javascript:alert(1))](https://ok.example)',
  '```\n<script>alert(1)</script>\n```',
  '`<img src=x onerror=alert(1)>`',
  '> <script>alert(1)</script>',
  '- <script>alert(1)</script>\n  - <img src=x onerror=alert(1)>',
  '| a | b |\n|---|---|\n| <script>x</script> | [x](javascript:1) |',
  '$\\href{javascript:alert(1)}{x}$',
  '$$\n\\includegraphics{https://evil.example/x.png}\n$$',
  '<!-- comment --><iframe src="https://evil.example"></iframe>',
  '<style>body{display:none}</style>',
  '[a](<javascript:alert(1)>)',
  'javascript:alert(1)',
  '<https://evil.example/>',
  '<div style="position:fixed">overlay</div>',
]

test('hostile corpus renders inert', () => {
  for (const h of HOSTILE) {
    const out = render(h)
    assertInert(out.replace(/<code[^>]*>[\s\S]*?<\/code>/g, '<code></code>'))
    assert.ok(!/href="javascript/i.test(out))
  }
})

test('raw HTML is escaped to visible text', () => {
  const out = render('<script>alert(1)</script> and <b>bold</b>')
  assert.ok(out.includes('&lt;script&gt;alert(1)&lt;/script&gt;'))
  assert.ok(out.includes('&lt;b&gt;'))
  assert.ok(!out.includes('<script'))
})

test('HTML entities stay literal text, not decoded into markup', () => {
  const out = render('&lt;img src=x onerror=alert(1)&gt; &#60;script&#62;')
  assertInert(out)
  assert.ok(out.includes('&amp;lt;img'))
})

test('link policy: http/https only, rel and host visible', () => {
  assert.equal(M.safeHref('https://example.com/a?b=1'), 'https://example.com/a?b=1')
  assert.equal(M.safeHref('http://example.com'), 'http://example.com/')
  const bads = ['javascript:alert(1)', 'data:text/html,x', 'file:///x', 'ftp://x.example', '//x.example', 'https://u:p@x.example', 'https://', 'https://a b.example', '', null, undefined, 'https://x.example/\u202e', 'https://x.example/' + 'a'.repeat(3000)]
  for (const bad of bads) assert.equal(M.safeHref(bad), null, String(bad).slice(0, 40))
  const out = render('[docs](https://example.com/path)')
  assert.match(out, /<a href="https:\/\/example\.com\/path" target="_blank" rel="noopener noreferrer"[^>]*>docs<\/a>/)
  assert.ok(out.includes('(example.com)'), 'host is visible when the label differs from the URL')
  const bare = render('see https://example.com/x, ok')
  assert.match(bare, /href="https:\/\/example\.com\/x"/)
  assert.ok(!bare.includes('(example.com)'))
  assert.ok(render('[x](https://xn--pple-43d.example/)').includes('punycode'))
  const unsafe = render('[click](javascript:alert(1))')
  assert.ok(!unsafe.includes('<a '))
  assert.ok(unsafe.includes('click'))
})

test('remote images never load: alt text plus a blocked note', () => {
  const out = render('![a cat](https://evil.example/cat.png) and ![d](data:image/png;base64,AAAA)')
  assert.ok(!/<img/i.test(out) && !/src=/i.test(out))
  assert.ok(out.includes('a cat'))
  assert.ok(out.includes('blocked remote image from evil.example'))
  assert.ok(out.includes('blocked image'))
  assert.ok(out.includes('data-blocked-image'))
})

test('normal markdown: headings, lists, emphasis, inline code', () => {
  const out = render('# Title\n\nSome **bold**, *italic*, ~~gone~~ and `code`.\n\n1. one\n2. two\n\n- a\n- b\n  - nested\n\n---\n\n> quote')
  assert.match(out, /<h1[^>]*>Title<\/h1>/)
  assert.match(out, /<strong>bold<\/strong>/)
  assert.match(out, /<em>italic<\/em>/)
  assert.match(out, /<del>gone<\/del>/)
  assert.match(out, /<code[^>]*>code<\/code>/)
  assert.match(out, /<ol[^>]*>.*<li[^>]*>.*one.*<\/li>.*<li/s)
  assert.match(out, /<ul[^>]*>.*<ul[^>]*>.*nested/s)
  assert.match(out, /<hr/)
  assert.match(out, /<blockquote[^>]*>.*quote/s)
  assert.ok(render('snake_case_name and 2*3*4').includes('snake_case_name'))
  assert.ok(render('5 $ and 7 $ later').includes('5 $ and 7 $'))
})

test('tables render with header cells, alignment, and escaped pipes', () => {
  const out = render('| Name | Qty |\n|:--|--:|\n| a \\| b | **3** |\n| c | 4 |')
  assert.match(out, /<table/)
  assert.equal((out.match(/<th /g) || []).length, 2)
  assert.equal((out.match(/<td /g) || []).length, 4)
  assert.ok(out.includes('a | b'))
  assert.ok(out.includes('text-align:right'))
  assert.match(out, /<strong>3<\/strong>/)
  assertInert(out)
})

test('code fence: language label, copy button, content as text, invisibles escaped', () => {
  const bidi = String.fromCodePoint(0x202e)
  const zw = String.fromCodePoint(0x200b)
  const out = render('```python\nprint("hi")  # <b>x</b>\nx = "a' + bidi + 'b' + zw + '"\n```')
  assert.ok(out.includes('>python<'))
  assert.ok(out.includes('Copy code'))
  assert.ok(out.includes('&lt;b&gt;x&lt;/b&gt;'))
  assert.ok(out.includes('\\u{202E}') && out.includes('\\u{200B}'))
  assert.ok(!out.includes(bidi) && !out.includes(zw))
  assertInert(out)
  const tilde = M.parseMarkdown('~~~js\nlet a = 1\n~~~').blocks[0]
  assert.deepEqual([tilde.t, tilde.lang, tilde.text, tilde.open], ['code', 'js', 'let a = 1', false])
  const nested = M.parseMarkdown('````md\n```\ninner\n```\n````').blocks
  assert.equal(nested.length, 1)
  assert.equal(nested[0].text, '```\ninner\n```')
  assert.equal(M.parseMarkdown('```<script>\nx\n```').blocks[0].lang, '')
})

test('code copy button hands the raw code to the clipboard', () => {
  const src = fs.readFileSync(path.join(ROOT, 'src/components/Markdown.jsx'), 'utf8')
  assert.match(src, /navigator\.clipboard\.writeText\(text\)/)
  assert.match(src, /<CopyButton text=\{text\} label="Copy code" \/>/)
  assert.match(src, /<CopyButton text=\{text\} label="Copy LaTeX" \/>/)
  assert.match(src, /focus-visible:outline/)
})

test('math: LaTeX is shown as source with Copy LaTeX; no KaTeX trust surface', () => {
  const out = render('Inline $x^2 + 1$ here.\n\n$$\n\\int_0^1 x\\,dx = \\tfrac12\n$$')
  assert.ok(out.includes('x^2 + 1'))
  assert.ok(out.includes('Copy LaTeX'))
  assert.ok(out.includes('\\int_0^1'))
  const evil = render('$\\href{javascript:alert(1)}{x}$')
  assertInert(evil)
  assert.ok(!/<a /.test(evil))
  assert.equal(M.parseMarkdown('$$x$$').blocks[0].t, 'math')
})

test('streaming partials: every prefix of a rich message stays inert and valid', () => {
  const full = 'Intro **bold** [link](https://example.com/x) `c`\n\n```py\nprint(1)\n```\n\n$$\nx^2\n$$\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n![i](https://evil.example/i.png) <script>1</script>'
  for (let i = 0; i <= full.length; i++) assertInert(render(full.slice(0, i), { streaming: true }).replace(/<code[^>]*>[\s\S]*?<\/code>/g, '<code></code>'))
  const open = M.parseMarkdown('```py\nprint(1)').blocks[0]
  assert.deepEqual([open.t, open.open, open.text], ['code', true, 'print(1)'])
  const o = render('```py\nprint(1)', { streaming: true })
  assert.ok(o.includes('still arriving') && !o.includes('Copy code'))
  assert.equal(M.parseMarkdown('$$\nx^2').blocks[0].t, 'p')
  assert.equal(M.parseMarkdown('| a | b |').blocks[0].t, 'p')
  const a = M.parseMarkdown('# T\n\npara one\n\npara tw').blocks
  const b = M.parseMarkdown('# T\n\npara one\n\npara two').blocks
  assert.deepEqual(a.slice(0, 2), b.slice(0, 2))
  assert.ok(render('**unclosed bold and [half link](https://exa').includes('**unclosed bold'))
})

test('size caps: show more, hard cap, 100 KB strings stay bounded', () => {
  const big = 'word '.repeat(20000)
  let t0 = performance.now()
  const out = render(big)
  assert.ok(performance.now() - t0 < 2000)
  assert.ok(out.includes('Show more'))
  assert.ok(out.length < 40000)
  const lines = Array.from({ length: 500 }, (_, i) => `line ${i}`).join('\n\n')
  assert.ok(render(lines).includes('Show more'))
  const c = M.collapse('a\n'.repeat(500))
  assert.equal(c.cut, true)
  assert.ok(c.text.split('\n').length <= M.LIMITS.collapsedLines)
  assert.equal(M.collapse('short').cut, false)
  assert.equal(M.parseMarkdown('x'.repeat(M.LIMITS.hardChars + 5000)).truncated, true)
  t0 = performance.now()
  M.parseInline('a'.repeat(100000))
  assert.ok(performance.now() - t0 < 1000)
})

test('deep nesting is capped, not recursed without bound', () => {
  const lists = Array.from({ length: 300 }, (_, i) => `${'  '.repeat(i)}- item ${i}`).join('\n')
  const quotes = '> '.repeat(500) + 'deep'
  const emph = '*'.repeat(2000) + 'x' + '*'.repeat(2000)
  const links = '['.repeat(3000) + 'x' + '](https://a.example)'.repeat(5)
  for (const s of [lists, quotes, emph, links, '('.repeat(5000), '`'.repeat(5000)]) {
    const t0 = performance.now()
    const out = render(s)
    assert.ok(performance.now() - t0 < 3000, 'time budget')
    assertInert(out)
  }
  const depth = (bs, d = 0) => Math.max(d, ...bs.map((b) => (b.children ? depth(b.children, d + 1) : b.items ? Math.max(...b.items.map((it) => depth(it, d + 1))) : d)))
  assert.ok(depth(M.parseMarkdown(lists).blocks) <= M.LIMITS.listDepth + 2)
  assert.ok(depth(M.parseMarkdown(quotes).blocks) <= M.LIMITS.quoteDepth + 2)
})

test('regex-DoS style inputs finish inside a time budget', () => {
  const N = 20000
  const cases = [
    '*a '.repeat(N), '_a '.repeat(N), '**a '.repeat(N / 2), '[a '.repeat(N), '[a](b '.repeat(N / 2), '![a]('.repeat(N / 3),
    '`a '.repeat(N), '$a '.repeat(N), '~~a '.repeat(N / 2), '*a* '.repeat(N / 2), 'http://'.repeat(N / 4), '| a '.repeat(N),
    '- '.repeat(N), '1. '.repeat(N), '# '.repeat(N), '* * '.repeat(N / 2), 'a'.repeat(N * 4) + '*', '*'.repeat(N) + ' a ' + '*'.repeat(N),
  ]
  for (const s of cases) {
    const t0 = performance.now()
    M.parseMarkdown(s)
    const ms = performance.now() - t0
    assert.ok(ms < 1500, `${s.slice(0, 12)}... took ${ms | 0} ms`)
  }
})

test('typed user text path stays plain: user turns are not Markdown-rendered', () => {
  const src = fs.readFileSync(path.join(ROOT, 'src/views/ConversationsView.jsx'), 'utf8')
  assert.match(src, /user \? \(\s*<span[^>]*whitespace-pre-wrap[^>]*>\{sanitizeText\(t\.text\)\}<\/span>\s*\) : \(\s*<Markdown/)
})

test('caption: inline markdown only, code collapses, links are not clickable', async () => {
  const src = M.captionSource('Here: **done**\n\n```py\nprint(1)\n```\n\n| a | b |\n|---|---|\n| 1 | 2 |')
  assert.ok(src.includes('code on screen') && src.includes('table on screen') && !src.includes('print(1)'))
  const C = await loadNs('src/components/Caption.jsx')
  assert.equal(typeof C.default, 'function')
  const inline = renderToStaticMarkup(React.createElement(MD.Inline, { text: 'see [x](https://a.example) **b**', links: false }))
  assert.ok(!inline.includes('<a ') && inline.includes('<strong>b</strong>'))
})

test('no new file uses innerHTML, dangerouslySetInnerHTML, eval or new Function', () => {
  for (const f of ['src/lib/markdown.js', 'src/components/Markdown.jsx', 'src/components/Caption.jsx', 'src/views/ConversationsView.jsx']) {
    const s = fs.readFileSync(path.join(ROOT, f), 'utf8')
    for (const bad of [/dangerouslySetInnerHTML/, /innerHTML/, /outerHTML/, /insertAdjacentHTML/, /\beval\s*\(/, /new\s+Function/, /document\.write/, /<img\b/i]) {
      assert.ok(!bad.test(s), `${f} contains ${bad}`)
    }
  }
})
