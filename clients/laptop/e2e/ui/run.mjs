// npm run e2e:ui [filter]  — runs every flow in e2e/ui/flows against the mock hub; exits 1 on any failure.
import fs from 'node:fs'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
import { startEnv, open, shot, shot3, LAPTOP } from './harness.mjs'

const filter = process.argv[2] || ''
const dir = path.join(LAPTOP, 'e2e', 'ui', 'flows')
const top = path.join(LAPTOP, 'e2e', 'ui')
// Flow files: flows/*.mjs plus any e2e/ui/*.spec.mjs
const files = [
  ...fs.readdirSync(dir).filter((x) => x.endsWith('.mjs')).sort().map((f) => [f, path.join(dir, f)]),
  ...fs.readdirSync(top).filter((x) => x.endsWith('.spec.mjs')).sort().map((f) => [f, path.join(top, f)]),
]
const env = await startEnv()
const results = []
try {
  for (const [f, file] of files) {
    const mod = await import(pathToFileURL(file).href)
    for (const flow of mod.default) {
      const id = `${f.replace(/(\.spec)?\.mjs$/, '')} :: ${flow.name}`
      if (filter && !id.toLowerCase().includes(filter.toLowerCase())) continue
      await env.hubFetch('/__mock/reset')
      const t0 = Date.now()
      const pages = []
      const t = {
        env,
        open: async (o) => {
          const p = await open(env, o)
          pages.push(p)
          return p
        },
        shot,
        shot3,
        hub: env.hubFetch,
      }
      try {
        await Promise.race([flow.run(t), new Promise((_, rej) => setTimeout(() => rej(new Error('flow timeout 60s')), 60000))])
        const errs = pages.flatMap((p) => p.errors)
        if (errs.length && !flow.allowErrors) throw new Error('page errors: ' + errs.slice(0, 3).join(' | '))
        results.push({ id, ok: true, ms: Date.now() - t0 })
        console.log(`  ok   ${id} (${Date.now() - t0}ms)`)
      } catch (e) {
        const msg = String(e.message).split('\n')[0].slice(0, 300)
        results.push({ id, ok: false, ms: Date.now() - t0, error: msg })
        console.log(`  FAIL ${id}: ${msg}`)
        try {
          if (pages[0]) await shot(pages[0], `fail-${f.replace('.mjs', '')}-${flow.name.replace(/\W+/g, '-').slice(0, 40)}`)
        } catch {
          /* page already closed */
        }
      } finally {
        await Promise.all(pages.map((p) => p.ctx.close().catch(() => {})))
      }
    }
  }
} finally {
  await env.stop()
}
const bad = results.filter((r) => !r.ok)
fs.writeFileSync(path.join(LAPTOP, 'e2e', 'ui', 'last-run.json'), JSON.stringify(results, null, 2))
console.log(`\n${results.length - bad.length}/${results.length} flows passed`)
process.exit(bad.length ? 1 : 0)
