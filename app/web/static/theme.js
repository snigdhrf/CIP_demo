// Tenant theme -> CSS custom properties. Shared by the tenant app, its sign-in page and the platform console preview.
// A theme is {preset, primary: '#RRGGBB', sidebar: 'dark' | 'light' | 'brand'}. Every shade is derived from the
// primary colour; the Encytics blue keeps its exact hand-tuned palette.
(function (global) {
  'use strict';
  const DEFAULT = {preset: 'encytics', primary: '#2F62DB', sidebar: 'dark'};
  const EXACT = {   // Encytics / Rinsewise, exactly as the single-site app looked
    '#2F62DB': {brand: '#2f62db', brandInk: '#1e419a', brandSoft: '#eef3fd', navy: '#162c63', light: '#8fadef', line: '#7393e6'},
  };
  const hex = (h) => { const n = parseInt(String(h).replace('#', ''), 16); return [(n >> 16) & 255, (n >> 8) & 255, n & 255]; };
  const toHex = (c) => '#' + c.map((v) => Math.round(Math.max(0, Math.min(255, v))).toString(16).padStart(2, '0')).join('');
  const mix = (a, b, t) => { const x = hex(a), y = hex(b); return toHex(x.map((v, i) => v + (y[i] - v) * t)); };
  const rgba = (h, a) => `rgba(${hex(h).join(', ')}, ${a})`;
  // Text on a coloured button stays readable: white on dark primaries, ink on very light ones.
  const lum = (h) => { const [r, g, b] = hex(h).map((v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; }); return 0.2126 * r + 0.7152 * g + 0.0722 * b; };

  function palette(theme) {
    const t = Object.assign({}, DEFAULT, theme || {});
    const p = /^#[0-9a-fA-F]{6}$/.test(t.primary || '') ? t.primary.toUpperCase() : DEFAULT.primary;
    const c = EXACT[p] || {brand: p, brandInk: mix(p, '#000000', 0.35), brandSoft: mix(p, '#ffffff', 0.93),
      navy: mix(p, '#000000', 0.55), light: mix(p, '#ffffff', 0.45), line: mix(p, '#ffffff', 0.35)};
    const vars = {
      '--brand': c.brand, '--brand-ink': c.brandInk, '--brand-soft': c.brandSoft, '--navy': c.navy,
      '--ok-bar': c.light, '--s1': c.brand, '--s2': c.navy, '--s3': c.light,
      '--on-brand': lum(c.brand) > 0.55 ? '#111418' : '#ffffff', '--focus': rgba(c.brand, 0.14),
    };
    if (t.sidebar === 'light') {
      Object.assign(vars, {'--side': '#ffffff', '--side-2': '#f3f4f6', '--side-ink': '#383e46', '--side-mute': '#626a73',
        '--side-strong': '#111418', '--side-border': '#e4e7eb', '--nav-on-bg': c.brandSoft, '--nav-on-ink': c.brandInk,
        '--nav-on-line': c.brand, '--live': c.brand, '--live-dot': c.brand});
    } else if (t.sidebar === 'brand') {
      Object.assign(vars, {'--side': c.navy, '--side-2': mix(c.brand, '#000000', 0.4), '--side-ink': 'rgba(255, 255, 255, .8)',
        '--side-mute': 'rgba(255, 255, 255, .58)', '--side-strong': '#ffffff', '--side-border': 'transparent',
        '--nav-on-bg': 'rgba(255, 255, 255, .14)', '--nav-on-ink': '#ffffff', '--nav-on-line': '#ffffff',
        '--live': mix(c.brand, '#ffffff', 0.6), '--live-dot': mix(c.brand, '#ffffff', 0.45)});
    } else {
      Object.assign(vars, {'--side': '#111418', '--side-2': '#1a1e24', '--side-ink': '#bec3ca', '--side-mute': '#959ca6',
        '--side-strong': '#ffffff', '--side-border': 'transparent', '--nav-on-bg': rgba(c.brand, 0.22),
        '--nav-on-ink': '#ffffff', '--nav-on-line': c.line, '--live': c.light, '--live-dot': c.line});
    }
    // The sign-in art panel always carries the dark-background logo, so it stays dark even with a light sidebar.
    const darkSide = t.sidebar === 'light' ? {'--side': '#111418', '--side-ink': '#bec3ca', '--side-strong': '#ffffff'} : vars;
    Object.assign(vars, {'--art': darkSide['--side'], '--art-ink': darkSide['--side-ink'], '--art-strong': darkSide['--side-strong']});
    return {theme: Object.assign({}, t, {primary: p}), vars, dark: t.sidebar !== 'light'};
  }

  function apply(el, theme) {
    const p = palette(theme);
    for (const [k, v] of Object.entries(p.vars)) el.style.setProperty(k, v);
    return p;
  }

  global.RwTheme = {DEFAULT, palette, apply, mix};
})(window);
