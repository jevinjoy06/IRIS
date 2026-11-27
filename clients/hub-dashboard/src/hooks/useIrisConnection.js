import { useState, useRef, useCallback, useEffect } from 'react'
import { nextBackoff } from '../lib/status.mjs'

// Shared connection: the orb's live state and the chat drawer's messages both
// come from one persistent WebSocket, so the orb reflects IRIS's real state
// (connected/thinking/streaming) whether or not the chat drawer is open.
// tokens: { get(): Promise<{token,error}>, invalidate() } (see lib/token.mjs), asked afresh on every (re)connect.
export default function useIrisConnection(hubWs, tokens) {
  const [messages, setMessages] = useState([])
  const [connected, setConnected] = useState(false)
  const [sending, setSending] = useState(false)
  const [streaming, setStreaming] = useState(false)
  const [working, setWorking] = useState(false)
  const [authFailed, setAuthFailed] = useState(false)
  const [tokenError, setTokenError] = useState(null)
  const attemptRef = useRef(0)
  const aliveRef = useRef(true)
  const wsRef = useRef(null)
  const streamingIdRef = useRef(null)
  const reconnectTimerRef = useRef(null)

  const connect = useCallback(async () => {
    if (!aliveRef.current) return
    if (wsRef.current?.readyState === WebSocket.CONNECTING || wsRef.current?.readyState === WebSocket.OPEN) return
    const { token, error } = tokens ? await tokens.get() : { token: '', error: null }
    if (!aliveRef.current) return
    setTokenError(error)
    let ws
    try {
      ws = new WebSocket(hubWs)
    } catch (e) {
      // malformed hub_ws in config.json: retry slowly instead of crashing the app
      setTokenError(`bad hub_ws "${hubWs}": ${e.message}`)
      reconnectTimerRef.current = setTimeout(connect, nextBackoff(attemptRef.current++))
      return
    }
    wsRef.current = ws

    ws.onopen = () => {
      // First frame authenticates (see hub/auth.py); ignored by a dev-mode hub.
      if (token) ws.send(JSON.stringify({ type: 'auth', token }))
      attemptRef.current = 0
      setAuthFailed(false)
      setConnected(true)
      clearTimeout(reconnectTimerRef.current)
    }

    ws.onclose = (ev) => {
      setConnected(false)
      setStreaming(false)
      setSending(false)
      setWorking(false)
      streamingIdRef.current = null
      if (!aliveRef.current) return
      if (ev && ev.code === 4401) {
        setAuthFailed(true)
        tokens?.invalidate() // the cached access token may be the stale part
      }
      reconnectTimerRef.current = setTimeout(connect, nextBackoff(attemptRef.current++))
    }

    ws.onerror = () => ws.close()

    ws.onmessage = (event) => {
      let msg
      try {
        msg = JSON.parse(event.data)
      } catch {
        return // a malformed frame must not take the dashboard down
      }
      if (!msg || typeof msg !== 'object') return
      if (msg.type === 'token') {
        setStreaming(true)
        setWorking(false)
        setMessages(prev => prev.map(m => m.id === streamingIdRef.current ? { ...m, text: m.text + String(msg.text ?? '') } : m))
      } else if (msg.type === 'tool_use') {
        setWorking(true)
        setMessages(prev => [...prev, { id: crypto.randomUUID(), role: 'tool', text: String(msg.tool ?? '') }])
      } else if (msg.type === 'done') {
        setStreaming(false)
        setSending(false)
        setWorking(false)
        streamingIdRef.current = null
      } else if (msg.type === 'error') {
        setStreaming(false)
        setSending(false)
        setWorking(false)
        setMessages(prev => prev.map(m => m.id === streamingIdRef.current ? { ...m, text: msg.text || m.text, error: true } : m))
        streamingIdRef.current = null
      }
    }
  }, [hubWs, tokens])

  useEffect(() => {
    aliveRef.current = true
    connect()
    return () => {
      aliveRef.current = false
      clearTimeout(reconnectTimerRef.current)
      wsRef.current?.close()
    }
  }, [connect])

  const send = useCallback((text) => {
    if (!text.trim() || !wsRef.current || wsRef.current.readyState !== WebSocket.OPEN) return
    const userMsg = { id: crypto.randomUUID(), role: 'user', text }
    const assistantMsg = { id: crypto.randomUUID(), role: 'assistant', text: '' }
    streamingIdRef.current = assistantMsg.id
    setSending(true)
    setMessages(prev => [...prev, userMsg, assistantMsg])
    wsRef.current.send(JSON.stringify({ type: 'message', text }))
  }, [])

  const orbState = !connected
    ? 'disconnected'
    : working
      ? 'working'
      : streaming
        ? 'streaming'
        : sending
          ? 'thinking'
          : 'idle'

  return { messages, connected, sending, streaming, working, orbState, send, authFailed, tokenError }
}
