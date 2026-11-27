#!/usr/bin/env node
// V1-13: checks the bundled Help pages. The app bundles clients/laptop/help/*.md at build time (Vite import.meta.glob,
// no network at run time), so a page that is missing or malformed would ship silently; this fails the build first.
//   node tools/build-help.mjs        validate (exit 1 on a problem)
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const dir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', 'help')

export function checkHelp(root = dir) {
  const problems = []
  const files = fs.existsSync(root) ? fs.readdirSync(root).filter((f) => f.endsWith('.md')).sort() : []
  if (!files.length) problems.push('no help pages found')
  const ids = new Set()
  for (const f of files) {
    const md = fs.readFileSync(path.join(root, f), 'utf8')
    if (!/^\d\d-[a-z0-9-]+\.md$/.test(f)) problems.push(`${f}: name must look like 01-topic.md`)
    if (!/^#\s+\S/m.test(md)) problems.push(`${f}: needs a "# Title" line`)
    if (md.length > 20000) problems.push(`${f}: longer than 20 KB; split it`)
    if (/<script|javascript:|!\[[^\]]*\]\(https?:/i.test(md)) problems.push(`${f}: no scripts or remote images (Help works offline)`)
    const id = f.replace(/^\d+-/, '')
    if (ids.has(id)) problems.push(`${f}: duplicate topic id`)
    ids.add(id)
  }
  return { files, problems }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const { files, problems } = checkHelp()
  for (const p of problems) console.error(`help: ${p}`)
  if (problems.length) process.exit(1)
  console.log(`help ok: ${files.length} page(s)`)
}
