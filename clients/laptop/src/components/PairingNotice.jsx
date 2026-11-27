import { useEffect, useState } from 'react'
import { isElectron } from '../lib/config'
import { oauthEnabled } from '../lib/auth'

// Shown on a device that is waiting to be approved by the owner (OAuth device flow):
// "Go to <url> and enter code XXXX-XXXX". Disappears once approved.
export default function PairingNotice() {
  const [prompt, setPrompt] = useState(null)

  useEffect(() => {
    if (!isElectron || !oauthEnabled()) return
    window.irisAuth.getPrompt().then((p) => p && setPrompt(p))
    return window.irisAuth.onPrompt(setPrompt)
  }, [])

  if (!prompt) return null
  return (
    <div role="status" aria-live="polite" className="pointer-events-auto fixed inset-x-3 top-3 z-50 mx-auto max-w-[34rem] rounded-card border border-st-idle/35 bg-ink-2/95 p-4 shadow-2xl backdrop-blur">
      <p className="text-small font-medium text-st-idle">Pair this device (IRIS Client) with your IRIS hub</p>
      <p className="mt-1.5 text-body text-tx-2">
        Go to <span className="font-mono text-tx [overflow-wrap:anywhere]">{prompt.verificationUri}</span> and enter code
      </p>
      <p className="mt-1 font-mono text-code tracking-[0.18em] text-tx [overflow-wrap:anywhere] select-all">{prompt.userCode}</p>
      <p className="mt-1 text-micro text-tx-3">Or approve it in the Command Center on a device that is already signed in. Waiting for approval... If that page won’t open, this device can’t reach the hub: check that Tailscale is on, then try again.</p>
    </div>
  )
}
