/* brand.js: the SCOUT wordmark (docs/media/branding/scout-wordmark.svg) inlined into
   every [data-wordmark] slot, and the paper/dark theme switch. Loaded in <head> so the first paint
   already carries the chosen scheme. */
(() => {
  const WORDMARK = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1039 217" fill="currentColor" aria-hidden="true"><g transform="translate(0 0)"><path d="M30.2558 216.833V186.914H0V148.926H36.9794V179.182H121.023V127.075H30.2558V97.1548H0V29.9197H30.2558V0H127.747V29.9197H158.339V67.5714H121.023V37.9879H36.9794V89.759H127.747V119.006H158.339V186.914H127.747V216.833H30.2558Z"/></g><g transform="translate(220 0)"><path d="M30.2558 0H127.747V29.9197H158.339V67.5714H121.023V37.9879H36.9794V179.182H121.023V148.926H158.339V186.914H127.747V216.833H30.2558V186.914H0V29.9197H30.2558Z"/></g><g transform="translate(440 0)"><path d="M30.2558 0H127.747V29.9197H158.339V186.914H127.747V216.833H30.2558V186.914H0V29.9197H30.2558ZM36.9794 37.9879V179.182H121.023V37.9879Z"/></g><g transform="translate(660 0)"><path d="M0 0H36.9794V179.182H121.023V0H158.339V186.914H127.747V216.833H30.2558V186.914H0Z"/></g><g transform="translate(880 0)"><path d="M60.512 216.833V37.9879H36.979V67.5714H0V29.9197H30.256V0H127.747V29.9197H158.339V67.5714H121.023V37.9879H97.491V216.833H60.512Z"/></g></svg>';
  const KEY = 'scout_theme';
  const root = document.documentElement;
  const saved = localStorage.getItem(KEY);
  if (saved === 'paper' || saved === 'dark') root.setAttribute('data-theme', saved);
  function current() {
    const t = root.getAttribute('data-theme');
    if (t) return t;
    return matchMedia('(prefers-color-scheme: light)').matches ? 'paper' : 'dark';
  }
  function toggle() {
    const next = current() === 'paper' ? 'dark' : 'paper';
    root.setAttribute('data-theme', next);
    localStorage.setItem(KEY, next);
  }
  // Line icons (24-unit grid, 1.8 stroke, currentColor) in place of emoji, so every control
  // takes the theme's ink and green instead of a platform emoji palette.
  const P = {
    sliders: '<path d="M4 6h9M17 6h3M4 12h3M11 12h9M4 18h11M19 18h1"/><circle cx="15" cy="6" r="2"/><circle cx="9" cy="12" r="2"/><circle cx="17" cy="18" r="2"/>',
    lock: '<rect x="5" y="11" width="14" height="9" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/>',
    replay: '<path d="M3.5 12a8.5 8.5 0 1 0 2.6-6.1L3.5 8.5"/><path d="M3.5 3.5v5h5"/><path d="M12 7.5V12l3 2"/>',
    joystick: '<rect x="2.5" y="7" width="19" height="11" rx="5.5"/><path d="M8 10.5v4M6 12.5h4"/><path d="M15.5 11.5h.01M18 14h.01"/>',
    mic: '<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5V21"/>',
    send: '<path d="M12 19V5M5.5 11.5 12 5l6.5 6.5"/>',
    swap: '<path d="M4 8h15l-3.5-3.5M20 16H5l3.5 3.5"/>',
    bulb: '<path d="M9.5 18h5M10.5 21h3"/><path d="M12 3a6 6 0 0 0-3.6 10.8c.7.5 1.1 1.3 1.1 2.1v.1h5v-.1c0-.8.4-1.6 1.1-2.1A6 6 0 0 0 12 3z"/>',
    camera: '<path d="M4 8h3.2L9 5.2h6L16.8 8H20v11H4z"/><circle cx="12" cy="13.2" r="3.4"/>',
    pin: '<path d="M12 21s-6.2-5.4-6.2-11a6.2 6.2 0 0 1 12.4 0c0 5.6-6.2 11-6.2 11z"/><circle cx="12" cy="10" r="2.2"/>',
    close: '<path d="M6 6l12 12M18 6 6 18"/>',
    contrast: '<circle cx="12" cy="12" r="8.5"/><path d="M12 3.5v17a8.5 8.5 0 0 0 0-17z" fill="currentColor"/>',
    voice: '<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5V21"/>',
    thinker: '<path d="M12 3v3.5M12 17.5V21M3 12h3.5M17.5 12H21M5.6 5.6l2.5 2.5M15.9 15.9l2.5 2.5M5.6 18.4l2.5-2.5M15.9 8.1l2.5-2.5"/><circle cx="12" cy="12" r="2.5"/>',
    telegram: '<path d="M21 3.5 3 10.8l6.8 2.4L12.3 20z"/><path d="m9.8 13.2 11.2-9.7"/>',
    recording: '<circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="4" fill="currentColor" stroke="none"/>',
    thinker_drive: '<circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="2"/><path d="M3.8 10.5h6.2M14 10.5h6.2M12 14v6.5"/>',
    stop: '<rect x="6" y="6" width="12" height="12" rx="1.5" fill="currentColor" stroke="none"/>',
    chat: '<path d="M4 5h16v11H9l-5 4z"/>',
    activity: '<path d="M3 12h4l3-7 4 14 3-7h4"/>',
    eye: '<path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12z"/><circle cx="12" cy="12" r="3"/>',
    chevron: '<path d="m6 9 6 6 6-6"/>',
  };
  const icon = (name, cls = '') => P[name]
    ? `<svg class="ico ${cls}" viewBox="0 0 24 24" aria-hidden="true">${P[name]}</svg>` : '';
  // battery glyph that fills with the charge level (0..100)
  const battery = (pct) => {
    const w = Math.max(0, Math.min(1, (+pct || 0) / 100)) * 13;
    return `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><rect x="2.5" y="7" width="17" height="10" rx="2"/><path d="M22 10.5v3"/><rect x="4.5" y="9" width="${w.toFixed(1)}" height="6" rx="0.8" fill="currentColor" stroke="none"/></svg>`;
  };
  // five signal bars (the SDK's signal_level runs 0..5), lit up to `level`
  const signal = (level) => {
    const n = Math.max(0, Math.min(5, Math.round(+level || 0)));
    return `<svg class="ico ico-bars" viewBox="0 0 24 24" aria-hidden="true">${[0, 1, 2, 3, 4].map((i) => {
      const h = 4 + i * 3.6;
      return `<rect x="${2.2 + i * 4.1}" y="${(20.5 - h).toFixed(1)}" width="2.9" height="${h.toFixed(1)}" rx="0.7" fill="currentColor" stroke="none" opacity="${i < n ? 1 : 0.25}"/>`;
    }).join('')}</svg>`;
  };
  function mountIcons(root = document) {
    root.querySelectorAll('[data-icon]').forEach((el) => { if (!el.firstElementChild) el.innerHTML = icon(el.dataset.icon); });
  }
  function mount() {
    document.querySelectorAll('[data-wordmark]').forEach((el) => { el.innerHTML = WORDMARK; });
    document.querySelectorAll('[data-theme-toggle]').forEach((el) => { el.addEventListener('click', toggle); });
    mountIcons();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', mount); else mount();
  window.ScoutBrand = { toggle, current };
  window.ScoutIcons = { icon, battery, signal, mount: mountIcons };
})();
