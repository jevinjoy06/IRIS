import { useEffect, useState } from 'react'
import { forge } from './forgeApi'
import { forgeNeeds, workshopAllowed } from '../lib/workshop'

/**
 * Is the Workshop available to THIS device? Labs on, and the hub answers the owner-only status route (it answers 404 when the
 * forge is off and 403 to anyone who is not the owner). Anything else, including "still loading", means absent.
 * Returns { allowed, status } where `status` is the hub's status body when allowed.
 */
export function useWorkshopAccess(labsEnabled, connected = true) {
  const [state, setState] = useState({ allowed: false, status: null })
  useEffect(() => {
    if (!labsEnabled || !connected) { setState({ allowed: false, status: null }); return undefined }
    let live = true
    const probe = async () => {
      const r = await forge.status()
      if (live) setState({ allowed: workshopAllowed(labsEnabled, r), status: r.ok ? r.data : null })
    }
    probe()
    const t = setInterval(probe, 60000)
    return () => { live = false; clearInterval(t) }
  }, [labsEnabled, connected])
  return state
}

/** Needs-you items for the Workshop. Empty while the Workshop is not available. */
export function useForgeNeeds(allowed, rev = 0) {
  const [items, setItems] = useState([])
  useEffect(() => {
    if (!allowed) { setItems([]); return undefined }
    let live = true
    Promise.all([forge.tools(), forge.proposals()]).then(([t, p]) => {
      if (live) setItems(forgeNeeds(t.ok ? t.data?.tools : [], p.ok ? p.data?.proposals : []))
    })
    return () => { live = false }
  }, [allowed, rev])
  return items
}
