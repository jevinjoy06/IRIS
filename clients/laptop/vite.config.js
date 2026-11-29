import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import { resolve } from 'path'
import { createHash } from 'node:crypto'
import { existsSync, readFileSync, writeFileSync } from 'node:fs'
import { pageCsp } from './vite-csp-plugin.js'

// Stamp the service worker's cache name with a hash of this build's emitted files, so every build gets a fresh
// cache and the worker's activate step deletes the previous one (hashed assets would otherwise pile up).
let build = ''
const stampServiceWorker = () => ({
  name: 'iris-stamp-sw',
  apply: 'build',
  generateBundle(_o, bundle) {
    build = createHash('sha256').update(Object.keys(bundle).sort().join('|')).digest('hex').slice(0, 10)
  },
  closeBundle() {
    const file = resolve(__dirname, 'dist', 'sw.js')
    if (!existsSync(file) || !build) return
    writeFileSync(file, readFileSync(file, 'utf8').replace('__IRIS_BUILD__', build))
  },
})

export default defineConfig({
  plugins: [react(), pageCsp(__dirname), stampServiceWorker()],
  base: './',
  // Electron loads exactly http://localhost:5173: if the port is taken, stop with that message instead of moving to the next
  // one and leaving the app showing whatever else is on 5173.
  server: { port: 5173, strictPort: true },
  build: {
    outDir: 'dist',
  },
  resolve: {
    alias: {
      '@': resolve(__dirname, 'src'),
    },
  },
})
