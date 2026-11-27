// Mock GET /api/today for the UI e2e suite (mirrors hub/today.py: { date, generated, sources: { name: { status, items } } }).
//   GET  /api/today                       fixture day; one source can be broken
//   POST /__mock/today?broken=mail&status=timeout|error|unavailable   break one source (omit broken to clear)
module.exports = function makeToday() {
  let broken = null
  let brokenStatus = 'timeout'
  const day = () => {
    const d = new Date()
    const iso = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
    const src = {
      calendar: { status: 'ok', items: [
        { title: 'Organic chemistry lecture', start: `${iso}T09:30:00-06:00`, end: `${iso}T10:45:00-06:00`, all_day: false, source: 'google' },
        { title: 'Office hours with Dr. Lee', start: `${iso}T14:00:00-06:00`, end: `${iso}T15:00:00-06:00`, all_day: false, source: 'microsoft' },
      ] },
      assignments: { status: 'ok', items: [{ id: 1, title: 'Lab report 4', course: 'Chemistry', due: Date.now() / 1000 + 3600 * 30 }] },
      mail: { status: 'unavailable', items: [] },
      captures: { status: 'ok', items: [{ id: 9, kind: 'task', title: 'Buy a lab notebook', due: null, status: 'routed' }] },
      alarms: { status: 'ok', items: [{ id: 2, label: 'Leave for class', at: `${iso}T09:00:00-06:00` }] },
      city: { status: 'unavailable', items: [] },
      machine: { status: 'ok', items: [] },
    }
    if (broken && src[broken]) src[broken] = { status: brokenStatus, items: [] }
    return { date: iso, generated: d.toISOString(), sources: src }
  }
  return function handle(req, res, url, json) {
    if (url.pathname === '/api/today' && req.method === 'GET') { json(200, day()); return true }
    if (url.pathname === '/__mock/today' && req.method === 'POST') {
      broken = url.searchParams.get('broken') || null
      brokenStatus = url.searchParams.get('status') || 'timeout'
      json(200, { ok: true, broken }); return true
    }
    return false
  }
}
