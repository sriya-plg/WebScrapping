"""Client-side JavaScript heuristics for discovering search boxes and login forms."""
from __future__ import annotations

_JS_HELPERS = r"""
  const vis = (el, minW = 20) => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > minW && r.height > 10 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const css = (el, attrs) => {
    if (el.id) return '#' + CSS.escape(el.id);
    for (const a of attrs) {
      const v = el.getAttribute(a);
      if (v) {
        const sel = el.tagName.toLowerCase() + '[' + a + '="' + v.replace(/"/g, '\\"') + '"]';
        if (document.querySelectorAll(sel).length === 1) return sel;
      }
    }
    const path = [];
    let n = el;
    while (n && n.nodeType === 1 && path.length < 6) {
      let i = 1, s = n;
      while ((s = s.previousElementSibling)) if (s.tagName === n.tagName) i++;
      path.unshift(n.tagName.toLowerCase() + ':nth-of-type(' + i + ')');
      n = n.parentElement;
    }
    return path.join('>');
  };
"""

DISCOVER_SEARCH_BOX_JS = (
    r"() => {"
    + _JS_HELPERS
    + r"""
  const attrs = ['name', 'data-testid', 'data-test', 'aria-label', 'placeholder'];
  const kw = /(\bpro\b|bol|track|search|number|reference|shipment|waybill|housebill|bill of lading|tracking numbers)/i;
  const bad = ['hidden', 'checkbox', 'radio', 'submit', 'button', 'password', 'file', 'email'];
  const inputs = [...document.querySelectorAll('input,textarea')]
      .filter(el => !bad.includes((el.type || 'text').toLowerCase()) && vis(el, 20) && !el.disabled);
  let best = null, score = -1e9;
  for (const el of inputs) {
    const txt = [el.name, el.id, el.placeholder, el.getAttribute('aria-label'),
                 el.labels && el.labels[0] && el.labels[0].innerText].join(' ');
    let sc = kw.test(txt) ? 5 : 0;
    if (el.closest('form')) sc += 1;
    if (el.type === 'search') sc += 1;
    sc -= el.getBoundingClientRect().top / 5000;
    if (sc > score) { score = sc; best = el; }
  }
  if (!best) return null;
  const scope = best.closest('form') || document;
  const btns = [...scope.querySelectorAll('button,input[type=submit],[role=button]')].filter(el => vis(el, 20));
  const sb = btns.find(b => /track|search|submit|go|find/i.test(b.innerText || b.value || b.getAttribute('aria-label') || '')) || btns[0] || null;
  return {input: css(best, attrs), submit: sb ? css(sb, attrs) : null};
}"""
)

DISCOVER_LOGIN_FORM_JS = (
    r"() => {"
    + _JS_HELPERS
    + r"""
  const attrs = ['name', 'data-testid', 'data-test', 'autocomplete', 'aria-label', 'placeholder'];
  const passInputs = [...document.querySelectorAll('input[type="password"]')].filter(el => vis(el, 16) && !el.disabled);
  const passEl = passInputs[0] || null;
  const userCandidates = [...document.querySelectorAll('input')].filter(el => {
    const t = (el.type || 'text').toLowerCase();
    return ['text', 'email', 'tel'].includes(t) && vis(el, 16) && !el.disabled;
  });
  const userKw = /(user|email|e-mail|login|account|id)/i;
  let userEl = null;
  if (passEl) {
    const scope = passEl.closest('form') || document;
    const scopedUsers = userCandidates.filter(el => scope.contains(el));
    const pool = scopedUsers.length ? scopedUsers : userCandidates;
    userEl = pool.find(el => (el.type || '').toLowerCase() === 'email')
      || pool.find(el => userKw.test([el.name, el.id, el.placeholder, el.autocomplete, el.getAttribute('aria-label')].join(' ')))
      || pool[0]
      || null;
  } else {
    userEl = userCandidates.find(el => (el.type || '').toLowerCase() === 'email'
      || userKw.test([el.name, el.id, el.placeholder, el.autocomplete, el.getAttribute('aria-label')].join(' ')))
      || null;
  }
  const scope = (passEl && passEl.closest('form')) || (userEl && userEl.closest('form')) || document;
  const btns = [...scope.querySelectorAll('button,input[type=submit],[role=button]')].filter(el => vis(el, 16));
  const submitEl = btns.find(b => /log\s*in|sign\s*in|submit|continue|next/i.test(b.innerText || b.value || b.getAttribute('aria-label') || ''))
    || ((passEl || userEl) ? (btns.find(b => (b.type || '').toLowerCase() === 'submit') || btns[0] || null) : null);
  let openEl = null;
  if (!passEl && !userEl) {
    const triggers = [...document.querySelectorAll('a,button,[role=button]')].filter(el => vis(el, 16));
    openEl = triggers.find(t => /^\s*(log\s*in|sign\s*in)\s*$/i.test(t.innerText || t.getAttribute('aria-label') || '')) || null;
  }
  if (!passEl && !userEl && !openEl) return null;
  return {
    username: userEl ? css(userEl, attrs) : null,
    password: passEl ? css(passEl, attrs) : null,
    submit: submitEl ? css(submitEl, attrs) : null,
    open: openEl ? css(openEl, attrs) : null,
  };
}"""
)
