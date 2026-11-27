const v = (n) => `rgb(var(--${n}) / <alpha-value>)`

/** @type {import('tailwindcss').Config} */
export default {
  // hover: variants only apply where the primary input can hover (no sticky hover after a tap on touch).
  future: { hoverOnlyWhenSupported: true },
  content: ['./index.html', './src/**/*.{js,jsx}'],
  theme: {
    extend: {
      // Colours are CSS variables (index.css) so the light theme is a variable swap, not a rewrite.
      colors: {
        wash: v('wash'),
        accent: v('accent-rgb'),
        attn: v('attn'),
        danger: v('danger'),
        ok: v('ok'),
        listen: v('listen'),
        ice: v('ice'),
        ink: { 0: v('ink-0'), 1: v('ink-1'), 2: v('ink-2'), 3: v('ink-3'), alert: v('ink-alert'), danger: v('ink-danger') },
        tx: { DEFAULT: v('tx'), 2: v('tx-2'), 3: v('tx-3') },
        st: {
          idle: v('st-idle'),
          listening: v('st-listening'),
          thinking: v('st-thinking'),
          working: v('st-working'),
          acting: v('st-acting'),
          speaking: v('st-speaking'),
          attention: v('st-attention'),
          ok: v('st-ok'),
          fail: v('st-fail'),
        },
      },
      // r7 type scale (px size / line height): micro 12/16, small 13/18, body 14/21, lead 16/24, title 20/26,
      // display 28/32, voice 34/42 (Ambient caption only). Old names are aliases onto the scale until the cleanup
      // chunk removes them. Never use text-[Npx] in views.
      fontSize: {
        micro: ['12px', { lineHeight: '16px' }],
        small: ['13px', { lineHeight: '18px' }],
        body: ['14px', { lineHeight: '21px' }],
        lead: ['16px', { lineHeight: '24px', fontWeight: '500' }],
        title: ['20px', { lineHeight: '26px', letterSpacing: '-0.01em', fontWeight: '600' }],
        display: ['28px', { lineHeight: '32px', letterSpacing: '-0.02em', fontWeight: '600' }],
        voice: ['34px', { lineHeight: '42px', letterSpacing: '-0.02em', fontWeight: '500' }],
        caption: ['16px', { lineHeight: '24px' }], // alias of lead
        'caption-lg': ['20px', { lineHeight: '26px' }], // alias of title
        heading: ['20px', { lineHeight: '26px', letterSpacing: '-0.01em', fontWeight: '600' }], // alias of title
        code: ['28px', { lineHeight: '32px' }], // alias of display
      },
      // Radii: controls, cards, pills. Nothing else.
      borderRadius: { ctl: '10px', card: '16px', sheet: '24px' },
      maxWidth: { col: '960px', prose: '60ch', 'prose-card': '640px' },
      boxShadow: {
        raise: 'var(--shadow-raised)',
        lift: '0 4px 14px -6px rgba(0,0,0,0.6)',
      },
      fontFamily: {
        sans: ['"Onest Variable"', '"Segoe UI Variable Text"', '"Segoe UI"', 'system-ui', 'sans-serif'],
        mono: ['"JetBrains Mono Variable"', 'ui-monospace', 'monospace'],
        // The serif face is retired (D2); font-serif stays as an alias of the one family until the cleanup chunk.
        serif: ['"Onest Variable"', 'system-ui', 'sans-serif'],
      },
      transitionTimingFunction: {
        out: 'cubic-bezier(0.23, 1, 0.32, 1)',
        drawer: 'cubic-bezier(0.32, 0.72, 0, 1)',
      },
    },
  },
  plugins: [],
}
