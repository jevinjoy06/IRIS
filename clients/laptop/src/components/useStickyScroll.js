import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import { nearBottom } from '../lib/exchange'

// Keep a scroller pinned to its newest text while it grows, unless the reader scrolled up. `deps` change when content does;
// `resetKey` changes when a new message starts (pin again). Returns { ref, onScroll, away, jump }.
export default function useStickyScroll(deps, resetKey, busy) {
  const ref = useRef(null)
  const stuck = useRef(true)
  const last = useRef(resetKey)
  const [away, setAway] = useState(false)
  useLayoutEffect(() => {
    const el = ref.current
    if (!el) return
    if (last.current !== resetKey) { last.current = resetKey; stuck.current = true; setAway(false) }
    if (stuck.current) el.scrollTop = el.scrollHeight
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, resetKey])
  const onScroll = useCallback(() => {
    const at = nearBottom(ref.current)
    stuck.current = at
    setAway(!at && Boolean(busy))
  }, [busy])
  const jump = useCallback(() => {
    stuck.current = true
    setAway(false)
    if (ref.current) ref.current.scrollTop = ref.current.scrollHeight
  }, [])
  return { ref, onScroll, away: away && Boolean(busy), jump }
}
