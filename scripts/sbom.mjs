// Generate CycloneDX SBOMs (JSON) for the shipped dependency sets into dist/sbom/.
//   node scripts/sbom.mjs
// - client (production npm deps, from clients/laptop/package-lock.json): @cyclonedx/cyclonedx-npm
// - hub (hash-pinned lock): cyclonedx-bom (cyclonedx_py); `pip install cyclonedx-bom==9.0.0` first
// Tool versions are pinned. Arguments are constants (no user input reaches the shell).
import { spawnSync } from 'node:child_process'
import { mkdirSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const out = join(root, 'dist', 'sbom')
mkdirSync(out, { recursive: true })

function run(cmd, args, cwd) {
  const r = spawnSync(cmd, args, { cwd, stdio: 'inherit', shell: process.platform === 'win32' })
  if (r.status !== 0) {
    console.error(`sbom step failed: ${cmd} ${args.join(' ')}`)
    process.exit(r.status || 1)
  }
}

run(
  'npx',
  ['--yes', '@cyclonedx/cyclonedx-npm@7.0.1', '--omit', 'dev', '--output-format', 'JSON', '--output-file', join(out, 'iris-client.cdx.json')],
  join(root, 'clients', 'laptop'),
)
const py = process.platform === 'win32' ? 'python' : 'python3'
run(py, ['-m', 'cyclonedx_py', 'requirements', 'hub/requirements.lock.txt', '-o', join(out, 'iris-hub.cdx.json')], root)
console.log(`SBOMs written to ${out}`)
