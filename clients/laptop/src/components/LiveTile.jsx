import { forwardRef, useEffect, useImperativeHandle, useRef, useState } from 'react'
import { FRAME_ALLOW, FRAME_REFERRER, frameSandbox, kindDispatch, playable, youtubeCommand, YOUTUBE_EMBED_ORIGIN } from '../lib/live'
import { makeProxyLoader } from '../lib/liveLoader'
import { tileMounted, tileUnmounted } from '../lib/liveStore'

// One live tile. VIEW ONLY: the stream is only ever shown. This component never draws it to a canvas, never reads
// pixels, never records or captures it, and never sends anything about it to the main process, the hub or a model.
// Playback kinds: hls (hls.js into a <video>), youtube (chromeless, sandboxed, origin-restricted iframe), embed
// (the provider's own embed page in a sandboxed iframe). Unmounting stops it completely.
const LiveTile = forwardRef(function LiveTile({ entry, muted, paused, onStatus }, ref) {
  const box = useRef(null)
  const video = useRef(null)
  const frame = useRef(null)
  const [status, setStatus] = useState('loading')
  const kind = kindDispatch(entry)
  const ok = playable(entry)

  // The hub's live_view_active flag follows what is mounted, not what is merely "selected".
  useEffect(() => {
    if (!ok) return undefined
    tileMounted(entry.id)
    return () => tileUnmounted(entry.id)
  }, [ok, entry?.id])

  const say = (s) => { setStatus(s); onStatus?.(s) }

  // hls: direct stream, hls.js
  useEffect(() => {
    if (!ok || kind !== 'hls') return undefined
    let hls = null
    let dead = false
    ;(async () => {
      try {
        const { default: Hls } = await import('hls.js')
        if (dead || !video.current) return
        if (!Hls.isSupported()) return say('unsupported')
        const cfg = { lowLatencyMode: true, enableWorker: true }
        if (entry.proxy && window.irisLive?.fetch) cfg.loader = makeProxyLoader((url) => window.irisLive.fetch(url))
        hls = new Hls(cfg)
        hls.on(Hls.Events.ERROR, (_e, d) => { if (d.fatal) say('error') })
        hls.on(Hls.Events.MANIFEST_PARSED, () => say('playing'))
        hls.attachMedia(video.current)
        hls.loadSource(entry.url)
      } catch {
        if (!dead) say('error')
      }
    })()
    const el = video.current
    return () => {
      dead = true
      try { hls?.destroy() } catch { /* already gone */ }
      if (el) { el.removeAttribute('src'); el.load() } // release the media pipeline: nothing keeps running
    }
  }, [ok, kind, entry?.url, entry?.proxy])

  // play/pause + mute follow props
  useEffect(() => {
    const v = video.current
    if (v) {
      v.muted = !!muted
      if (paused) v.pause()
      else v.play().catch(() => {})
    }
    if (kind === 'youtube') {
      const w = frame.current?.contentWindow
      for (const a of [muted ? 'mute' : 'unmute', paused ? 'pause' : 'play']) {
        const m = youtubeCommand(a)
        if (w && m) w.postMessage(m, YOUTUBE_EMBED_ORIGIN)
      }
    }
  }, [muted, paused, kind, status])

  useImperativeHandle(ref, () => ({
    fullscreen: () => box.current?.requestFullscreen?.().catch(() => {}),
    canControl: kind !== 'embed',
  }), [kind])

  if (!ok) return <div className="grid h-full w-full place-items-center bg-ink-1 text-small text-tx-3">This stream cannot be played.</div>
  return (
    <div ref={box} className="relative h-full w-full overflow-hidden bg-black" data-testid="live-tile" data-kind={kind}>
      {kind === 'hls' ? (
        <video ref={video} className="h-full w-full object-contain" playsInline muted={!!muted} autoPlay
          disablePictureInPicture disableRemotePlayback controlsList="nodownload noremoteplayback" onPlaying={() => say('playing')} />
      ) : (
        <iframe ref={frame} title={entry.name} src={entry.play_url} sandbox={frameSandbox()} allow={FRAME_ALLOW}
          referrerPolicy={FRAME_REFERRER} className="h-full w-full border-0" loading="eager" onLoad={() => say('playing')} />
      )}
      {status === 'loading' && <div className="pointer-events-none absolute inset-0 grid place-items-center text-small text-tx-3">Connecting…</div>}
      {(status === 'error' || status === 'unsupported') && (
        <div className="absolute inset-0 grid place-items-center bg-ink-1/90 px-3 text-center text-small text-tx-2">This stream is not available right now.</div>
      )}
    </div>
  )
})

export default LiveTile
