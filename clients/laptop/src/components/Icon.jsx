// One authored icon set: 16px grid, 1.5 stroke, round caps. Nothing else in the
// UI draws glyphs, so weight and rhythm stay consistent.
const P = {
  check: <path d="M3.5 8.5l3 3 6-7" />,
  x: <path d="M4 4l8 8M12 4l-8 8" />,
  menu: <path d="M2.5 4.5h11M2.5 8h11M2.5 11.5h11" />,
  send: <path d="M13.5 2.5L7 9M13.5 2.5l-4 11-2.5-5-5-2.5 11.5-3.5z" />,
  expand: <path d="M9.5 2.5h4v4M6.5 13.5h-4v-4M13.5 2.5L9 7M2.5 13.5L7 9" />,
  collapse: <path d="M13 6.5H9.5V3M3 9.5h3.5V13M9.5 6.5L14 2M6.5 9.5L2 14" />,
  pin: <path d="M9.5 2.5l4 4-2 .8-2.2 2.2.2 2.5-1 1L5.5 9.5 2.5 12.5M6.5 6.2l-.5-.5 3-3" />,
  min: <path d="M3.5 8h9" />,
  copy: (
    <>
      <rect x="5.5" y="5.5" width="8" height="8" rx="1.5" />
      <path d="M10.5 5.5v-2a1 1 0 00-1-1h-6a1 1 0 00-1 1v6a1 1 0 001 1h2" />
    </>
  ),
  retry: <path d="M13 8a5 5 0 11-1.5-3.5M13 2.5v3h-3" />,
  edit: <path d="M10.5 3l2.5 2.5L6 12.5l-3 .5.5-3z" />,
  bell: <path d="M4 11V7.5a4 4 0 118 0V11l1 1.5H3zM6.5 14h3" />,
  sun: (
    <>
      <circle cx="8" cy="8" r="2.8" />
      <path d="M8 1.5V3M8 13v1.5M1.5 8H3M13 8h1.5M3.4 3.4l1 1M11.6 11.6l1 1M3.4 12.6l1-1M11.6 4.4l1-1" />
    </>
  ),
  download: <path d="M8 2.5v8M4.5 7.5L8 11l3.5-3.5M3 13.5h10" />,
  hash: <path d="M5.5 3v10M10.5 3v10M3 5.5h10M3 10.5h10" />,
  mic: (
    <>
      <rect x="6" y="2" width="4" height="7" rx="2" />
      <path d="M3.5 7.5a4.5 4.5 0 009 0M8 12v2" />
    </>
  ),
  file: <path d="M4 2.5h5l3 3v8H4zM9 2.5v3h3" />,
  moon: <path d="M13 9.5A5.5 5.5 0 016.5 3a5.5 5.5 0 106.5 6.5z" />,
  devices: (
    <>
      <rect x="2" y="3" width="12" height="8" rx="1.5" />
      <path d="M5.5 13.5h5M8 11v2.5" />
    </>
  ),
  tasks: <path d="M5.5 4h8M5.5 8h8M5.5 12h8M2.5 4h.01M2.5 8h.01M2.5 12h.01" />,
  signal: (
    <>
      <path d="M8 8.5V8" />
      <path d="M5.3 10.7a3.8 3.8 0 010-5.4M10.7 5.3a3.8 3.8 0 010 5.4M3.2 12.8a6.8 6.8 0 010-9.6M12.8 3.2a6.8 6.8 0 010 9.6" />
    </>
  ),
  memory: (
    <>
      <path d="M3 4.5C3 3.4 5.2 2.5 8 2.5s5 .9 5 2-2.2 2-5 2-5-.9-5-2z" />
      <path d="M3 4.5v3.5c0 1.1 2.2 2 5 2s5-.9 5-2V4.5M3 8v3.5c0 1.1 2.2 2 5 2s5-.9 5-2V8" />
    </>
  ),
  system: <path d="M1.5 8h2.5l1.5-4.5 3 9L10.5 8h4" />,
  models: (
    <>
      <rect x="4" y="4" width="8" height="8" rx="1.5" />
      <path d="M6.5 1.5v2.5M9.5 1.5v2.5M6.5 12v2.5M9.5 12v2.5M1.5 6.5H4M1.5 9.5H4M12 6.5h2.5M12 9.5h2.5" />
    </>
  ),
  settings: (
    <>
      <path d="M2.5 5h6M11.5 5h2M2.5 11h2M7.5 11h6" />
      <circle cx="10" cy="5" r="1.5" />
      <circle cx="6" cy="11" r="1.5" />
    </>
  ),
  log: (
    <>
      <rect x="2.5" y="2" width="11" height="12" rx="1.8" />
      <path d="M5.2 5.5h5.6M5.2 8h5.6M5.2 10.5h3" />
    </>
  ),
  tool: <path d="M10.5 2.5a3 3 0 00-2.7 4.1L2.5 11.9 4.1 13.5l5.3-5.3a3 3 0 004.1-2.7l-1.8 1.8-1.7-.3-.3-1.7z" />,
  chat: <path d="M2.5 3.5h11v7h-5l-3 2.5v-2.5h-3z" />,
  plug: <path d="M6 2.5v3M10 2.5v3M4.5 5.5h7v2.5a3.5 3.5 0 01-7 0zM8 11.5v2" />,
  lock: <path d="M4.5 7.5h7v6h-7zM6 7.5V5.5a2 2 0 014 0v2" />,
  bolt: <path d="M9 2L4 9h4l-1 5 5-7H8z" />,
  book: <path d="M3 3h4.5a1 1 0 011 1v9a1 1 0 00-1-1H3zM13 3H8.5a1 1 0 00-1 1v9a1 1 0 011-1H13z" />,
  cards: <path d="M5 4.5h8v7H5zM3 6.5v7h8" />,
  chevron: <path d="M6 3.5l4.5 4.5L6 12.5" />,
  alert: <path d="M8 3.5v5M8 11.5v.01" />,
  search: (
    <>
      <circle cx="7" cy="7" r="4" />
      <path d="M10 10l3.5 3.5" />
    </>
  ),
}

export default function Icon({ name, size = 16, className = '', strokeWidth = 1.5 }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth={strokeWidth}
      strokeLinecap="round"
      strokeLinejoin="round"
      className={className}
      aria-hidden="true"
    >
      {P[name]}
    </svg>
  )
}

// Step status mark: spinner while running, drawn check / x when resolved.
export function StepMark({ status, size = 14 }) {
  if (status === 'running') {
    return (
      <svg width={size} height={size} viewBox="0 0 16 16" className="spin text-st-acting" fill="none" role="img" aria-label="running">
        <circle cx="8" cy="8" r="5.5" stroke="currentColor" strokeOpacity="0.22" strokeWidth="1.6" />
        <path d="M8 2.5a5.5 5.5 0 015.5 5.5" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
      </svg>
    )
  }
  if (status === 'declined') {
    return (
      <span className="text-tx-3" role="img" aria-label="declined">
        <Icon name="min" size={size} strokeWidth={1.8} />
      </span>
    )
  }
  if (status === 'muted') {
    return (
      <span className="text-tx-3" role="img" aria-label="stopped">
        <svg width={size} height={size} viewBox="0 0 16 16" fill="none">
          <circle cx="8" cy="8" r="4.5" stroke="currentColor" strokeWidth="1.5" />
        </svg>
      </span>
    )
  }
  if (status === 'partial') {
    return (
      <span className="text-st-acting" role="img" aria-label="partly done">
        <svg width={size} height={size} viewBox="0 0 16 16" fill="none">
          <circle cx="8" cy="8" r="5" stroke="currentColor" strokeWidth="1.5" />
          <path d="M8 3a5 5 0 010 10z" fill="currentColor" />
        </svg>
      </span>
    )
  }
  if (status === 'fail') {
    return (
      <span className="text-st-fail" role="img" aria-label="failed">
        <Icon name="x" size={size} strokeWidth={1.8} />
      </span>
    )
  }
  return (
    <span className="text-st-ok" role="img" aria-label="done">
      <Icon name="check" size={size} strokeWidth={1.8} />
    </span>
  )
}
