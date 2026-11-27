// Formatting for the Health view (R2-09 D2). Pure; the hub does the analysis, this only words it.

const num = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : null)

// "Losing 1.6 GB a day, full in about 12 days" / "Steady" / "Not enough days yet".
export function trendText(t) {
  const per = num(t?.gb_per_day)
  if (per == null) return 'Not enough days of readings yet'
  if (num(t?.days_to_full) != null) return `Losing ${Math.abs(per)} GB a day, full in about ${Math.round(t.days_to_full)} days`
  if (per < -0.05) return `Losing ${Math.abs(per)} GB a day`
  if (per > 0.05) return `Gaining ${per} GB a day`
  return 'Steady'
}

// Tone for a status chip: fail for something to act on, warn for watch, ok otherwise.
export function freeTone(pct) {
  const p = num(pct)
  if (p == null) return 'plain'
  return p < 10 ? 'fail' : p < 20 ? 'warn' : 'ok'
}

export function batteryTone(pct) {
  const p = num(pct)
  if (p == null) return 'plain'
  return p < 60 ? 'fail' : p < 80 ? 'warn' : 'ok'
}

// One line per probe from a /api/health/check result: [{ label, value, tone }]. Missing probes are skipped.
export function healthRows(res) {
  const rep = res?.report && typeof res.report === 'object' ? res.report : {}
  const rows = []
  const free = rep.disk_free
  if (free && num(free.free_gb) != null) {
    rows.push({ label: 'Disk space', value: `${free.free_gb} of ${free.total_gb} GB free (${free.free_pct}%)`, tone: freeTone(free.free_pct) })
  }
  rows.push({ label: 'Disk trend', value: trendText(res?.disk_trend), tone: num(res?.disk_trend?.days_to_full) != null ? 'warn' : 'plain' })
  for (const d of Array.isArray(rep.disks) ? rep.disks : []) {
    rows.push({ label: 'Drive', value: `${d.name || 'Drive'}: ${d.health || 'unknown'}`, tone: String(d.health || '').toLowerCase() === 'healthy' ? 'ok' : 'fail' })
  }
  const b = rep.battery
  if (b && num(b.health_pct) != null) {
    rows.push({ label: 'Battery', value: `${b.health_pct}% of original capacity${num(b.cycles) != null ? `, ${b.cycles} cycles` : ''}`, tone: batteryTone(b.health_pct) })
  }
  if (typeof rep.reboot_pending === 'boolean') rows.push({ label: 'Restart', value: rep.reboot_pending ? 'Waiting to finish updates' : 'Nothing pending', tone: rep.reboot_pending ? 'warn' : 'ok' })
  const ts = rep.tailscale
  if (ts) rows.push({ label: 'Tailscale', value: ts.self_online ? `Connected (${ts.peers_online}/${ts.peers_total} peers)` : `Not connected (${ts.state || 'unknown'})`, tone: ts.self_online ? 'ok' : 'warn' })
  return rows
}
