// Copies hub/livecams/catalog.json to electron/lib/live_catalog.json (the client's page CSP and the main-process
// allow-list are generated from it). test/liveview.test.mjs fails when the copy drifts.
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const src = path.join(here, '../../../hub/livecams/catalog.json')
const dst = path.join(here, '../electron/lib/live_catalog.json')
fs.copyFileSync(src, dst)
console.log(`synced ${path.relative(process.cwd(), dst)}`)
