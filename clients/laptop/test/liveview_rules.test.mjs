// HARD RULES for live view, enforced as a lint over the player code: IRIS never captures, samples, records or analyses a
// stream, never sends frames or pixels anywhere, and never uses OS picture-in-picture or screen/capture APIs.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const root = path.join(here, '..')
const FILES = [
  'src/components/LiveTile.jsx', 'src/components/LiveMini.jsx', 'src/views/LiveView.jsx',
  'src/lib/live.js', 'src/lib/liveStore.js', 'src/lib/liveLoader.js', 'electron/lib/liveGuard.js',
]
// Code only: comments may name the rules ("never draws to a canvas").
const strip = (s) => s.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '').replace(/\s\/\/ .*$/gm, '')
const FORBIDDEN = [
  'captureStream', 'createImageBitmap', 'getImageData', 'MediaRecorder', 'drawImage', 'toDataURL', 'toBlob', 'canvas', 'Canvas',
  'OffscreenCanvas', 'getDisplayMedia', 'desktopCapturer', 'requestPictureInPicture', 'ImageCapture', 'readPixels',
  'webContents.capturePage', 'capturePage', 'writeFile', 'createWriteStream', 'localStorage', 'indexedDB', 'WebCodecs', 'VideoFrame',
]

for (const f of FILES) {
  test(`${f}: no capture / recording / frame / persistence APIs`, () => {
    const code = strip(fs.readFileSync(path.join(root, f), 'utf8'))
    for (const bad of FORBIDDEN) assert.ok(!code.includes(bad), `${f} must not use ${bad}`)
  })
}

test('the hls player disables picture-in-picture and remote playback and downloads', () => {
  const code = fs.readFileSync(path.join(root, 'src/components/LiveTile.jsx'), 'utf8')
  assert.match(code, /disablePictureInPicture/)
  assert.match(code, /disableRemotePlayback/)
  assert.match(code, /nodownload/)
})

test('player code never sends frames or pixels to main or the hub: the only bridge calls are the narrow ones', () => {
  const code = strip(fs.readFileSync(path.join(root, 'src/lib/liveStore.js'), 'utf8') + fs.readFileSync(path.join(root, 'src/components/LiveTile.jsx'), 'utf8'))
  const bridge = [...code.matchAll(/irisLive\??\.(\w+)/g)].map((m) => m[1]).sort()
  assert.deepEqual([...new Set(bridge)], ['fetch', 'setActive'])
  const sends = [...code.matchAll(/hub\.send\(\{ type: '(\w+)'/g)].map((m) => m[1])
  assert.deepEqual(sends, ['live_view_state'])
  assert.ok(!/ArrayBuffer|base64|btoa|image_b64/.test(strip(fs.readFileSync(path.join(root, 'src/lib/liveStore.js'), 'utf8'))))
})

test('the preload bridge exposes only fetch, setActive and confirmHost', () => {
  const pre = fs.readFileSync(path.join(root, 'electron/preload.js'), 'utf8')
  const block = pre.slice(pre.indexOf("exposeInMainWorld('irisLive'"))
  const names = [...block.matchAll(/^\s{2}(\w+):/gm)].map((m) => m[1])
  assert.deepEqual(names, ['fetch', 'setActive', 'confirmHost'])
})

test('no autoplay on launch: nothing mounts a tile until the wall has an entry, and the wall starts empty', () => {
  const store = fs.readFileSync(path.join(root, 'src/lib/liveStore.js'), 'utf8')
  assert.match(store, /wall: emptyWall\(\)/)
  assert.ok(!/localStorage|sessionStorage/.test(store)) // the wall is never restored
})

test('no separate window, no webview, no generic page kind', () => {
  for (const f of FILES) {
    const code = strip(fs.readFileSync(path.join(root, f), 'utf8'))
    assert.ok(!/new BrowserWindow|<webview|window\.open|'page'/.test(code), f)
  }
})
