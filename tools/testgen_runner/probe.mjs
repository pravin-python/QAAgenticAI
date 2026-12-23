// Live probe (testgen stage 2b): open each page of the UI map once and report, per target, whether its element is
// on the page and visible, and (for a hidden one) which visible control reveals it. Read-only: it loads pages and
// clicks at most one opener per hidden target; it never types, submits or logs in.
// Usage: node probe.mjs <input.json> <output.json>
//   input:  { "base": "https://host", "hosts": ["host"], "pages": [{ "path": "/", "targets": [{ "id": "T1", "locator": "page.locator('#x')", "tokens": ["search"] }] }] }
//   output: { "pages": { "/": { "status": 200, "error": null, "inventory": [{ "role": "button", "name": "...",
//             "form": { "method": "post", "action": "..." } }] } }, "targets": { "T1": { "count": 1, "visible": false, ... } },
//             "labels": { "/": { "Shop Now": { "count": 3, "shown": 3, "role": "link", "locator": "...", "samples": [...] } } } }
//   A page may also list `labels`: texts the task quotes ("Shop Now"). For each, the probe says whether the text is on the page as
//   loaded, how many copies a visitor sees, and what element holds it. This works with no targets at all.
import fs from 'node:fs';
import { chromium } from '@playwright/test';

const [inFile, outFile] = process.argv.slice(2);
const cfg = JSON.parse(fs.readFileSync(inFile, 'utf8'));
const hosts = new Set((cfg.hosts || []).map((h) => h.toLowerCase()));
const out = { pages: {}, targets: {}, labels: {} };
const NAV_MS = Number(process.env.PROBE_NAV_MS || 60000);

// Which of a locator's matches does a visitor see at this window size? Playwright's isVisible() is true for an element with a
// box, even one parked off-screen (`right:-475px`, a drawer waiting to slide in) or at opacity 0, and the first match is not the
// only one (a header often has a mobile copy and a desktop copy of the same control). Per match: no display:none or
// opacity:0 on it or an ancestor, visibility not hidden, a box, and a box that overlaps the window (sideways or above it;
// below the fold still counts: a visitor scrolls to it).
// What a person would call the element: role, visible name or alt text, or the text it holds. The executor finds elements in the
// page's accessibility tree, where class names do not exist, so the case needs words from there.
function describeEl(el) {
  const clean = (v) => (v || '').replace(/\s+/g, ' ').trim().slice(0, 60);
  const tag = el.tagName.toLowerCase();
  const roles = { a: 'link', button: 'button', select: 'combobox', textarea: 'textbox', img: 'img', nav: 'navigation', ul: 'list', ol: 'list',
    li: 'listitem', form: 'form', table: 'table', header: 'banner', footer: 'contentinfo', aside: 'complementary', main: 'main', h1: 'heading',
    h2: 'heading', h3: 'heading', h4: 'heading', h5: 'heading', h6: 'heading', label: 'label', section: 'region', dialog: 'dialog' };
  let role = el.getAttribute('role') || roles[tag] || '';
  if (tag === 'input') role = { checkbox: 'checkbox', radio: 'radio', submit: 'button', button: 'button', search: 'searchbox' }[el.type] || 'textbox';
  const labelled = el.getAttribute('aria-labelledby');
  const byId = labelled ? clean(labelled.split(/\s+/).map((i) => (document.getElementById(i) || {}).textContent || '').join(' ')) : '';
  const img = el.querySelector('img[alt]');
  const labelText = el.labels ? clean(Array.from(el.labels).map((label) => label.textContent || '').join(' ')) : '';
  const own = el.getAttribute('aria-label') || byId || labelText || (tag === 'img' ? el.getAttribute('alt') : '') || el.getAttribute('title')
    || el.getAttribute('placeholder') || (img && img.getAttribute('alt')) || '';
  const text = clean(el.innerText || el.textContent);
  const interactive = ['button', 'link', 'textbox', 'checkbox', 'radio', 'combobox', 'searchbox', 'tab', 'menuitem', 'img', 'heading'].includes(role);
  // a control pinned to the window (a scroll-to-top button, a chat bubble) is not "inside" the heading that happens to precede it in the DOM
  let pinned = '';
  for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
    const ps = getComputedStyle(n).position;
    if (ps === 'fixed') {
      const r = el.getBoundingClientRect();
      pinned = ((r.top + r.bottom) / 2 > window.innerHeight / 2 ? 'bottom' : 'top') + ' ' + ((r.left + r.right) / 2 > window.innerWidth / 2 ? 'right' : 'left');
      break;
    }
  }
  let within = '';
  let landmark = '';
  let where = '';
  const lm = el.closest('header, [role=banner], nav, [role=navigation], footer, [role=contentinfo], aside, dialog, [role=dialog]');
  if (lm) {
    const t = lm.tagName.toLowerCase(), r0 = lm.getAttribute('role') || '';
    landmark = (t === 'header' || r0 === 'banner') ? 'page header' : (t === 'nav' || r0 === 'navigation') ? 'navigation' :
      (t === 'footer' || r0 === 'contentinfo') ? 'footer' : (t === 'aside') ? 'side panel' : 'dialog';
  }
  const rr = el.getBoundingClientRect();
  if (!pinned && rr.width >= 1 && rr.height >= 1 && rr.left < window.innerWidth && rr.right > 0) {
    const cx = (rr.left + rr.right) / 2, cy = (rr.top + rr.bottom) / 2 + window.scrollY;
    where = (cy < 250 ? 'top' : cy < window.innerHeight ? 'upper' : 'lower') + ' ' + (cx > window.innerWidth * 0.66 ? 'right' : cx < window.innerWidth * 0.33 ? 'left' : 'centre');
  }
  // the heading of the part an element sits in, only when no landmark names it (a header holds a "Contact Us" heading of its own that
  // says nothing about where its other controls are), and only a heading that comes BEFORE the element
  if (!landmark && !pinned && !clean(own) && !(interactive && text)) {
    for (let n = el.parentElement, i = 0; n && i < 4 && !within; n = n.parentElement, i++) {
      for (const h of n.querySelectorAll('h1,h2,h3,h4,h5,h6')) {
        if (clean(h.textContent) && (h.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING)) { within = clean(h.textContent); break; }
      }
    }
  }
  return { role, name: clean(own) || (interactive ? text : ''), text: interactive ? '' : text, within, pinned, landmark, where };
}

const shownFlags = (loc) => loc.evaluateAll((els) => els.slice(0, 12).map((el) => {
  const r = el.getBoundingClientRect();
  const fixed = getComputedStyle(el).position === 'fixed';
  for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
    const cs = getComputedStyle(n);
    if (cs.display === 'none' || (n === el && cs.visibility === 'hidden') || parseFloat(cs.opacity) === 0) return false;
    if (n !== el && !fixed && (cs.overflowX !== 'visible' || cs.overflowY !== 'visible')) {  // clipped by a collapsed container
      const a = n.getBoundingClientRect();
      if (a.width < 1 || a.height < 1 || r.right <= a.left || r.left >= a.right || r.bottom <= a.top || r.top >= a.bottom) return false;
    }
  }
  if (r.width < 1 || r.height < 1) return false;
  return r.right > 1 && r.bottom > 1 && r.left < window.innerWidth - 1;
})).catch(() => []);
const anyShown = async (loc) => (await shownFlags(loc)).some(Boolean);
const accessibleInventory = async (pg) => pg.locator(
  'a,button,input:not([type="hidden"]),select,textarea,[role="tab"],[role="tabpanel"],[role="region"],h1,h2,h3,img'
).evaluateAll((els, describeSource) => {
  const describe = new Function(`return (${describeSource})`)();
  return els.slice(0, 160).map((el) => {
    const d = describe(el);
    const r = el.getBoundingClientRect();
    let visible = r.width > 0 && r.height > 0 && r.right > 1 && r.bottom > 1 && r.left < window.innerWidth;
    const fixed = getComputedStyle(el).position === 'fixed';
    for (let n = el; visible && n && n.nodeType === 1; n = n.parentElement) {
      const style = getComputedStyle(n);
      if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) visible = false;
      if (n !== el && !fixed && (style.overflowX !== 'visible' || style.overflowY !== 'visible')) {
        const clip = n.getBoundingClientRect();
        if (clip.width < 1 || clip.height < 1 || r.right <= clip.left || r.left >= clip.right || r.bottom <= clip.top || r.top >= clip.bottom) {
          visible = false;
        }
      }
    }
    const role = d.role || '';
    const name = d.name || '';
    const locator = role && name
      ? `page.getByRole(${JSON.stringify(role)}, { name: ${JSON.stringify(name)}, exact: true })`
      : (el.id ? `page.locator(${JSON.stringify(`[id="${el.id.replace(/\\/g, '\\\\').replace(/"/g, '\\"')}"]`)})` : null);
    const form = el.closest('form');
    return {
      role, name, text: d.text || '', locator, visible,
      ...(el.href ? { href: el.href } : {}),
      ...(form ? { form: { id: form.id || '', method: (form.method || 'get').toLowerCase(), action: form.action || '' } } : {}),
      ...(el.placeholder ? { placeholder: el.placeholder } : {}),
      ...(el.required ? { required: true } : {}),
      ...(el.disabled ? { disabled: true } : {}),
      ...(el.tagName.toLowerCase() === 'img' ? { src: el.currentSrc || el.src, alt: el.alt || '', loaded: el.complete && el.naturalWidth > 0 } : {}),
    };
  }).filter((item) => item.role || item.text);
}, describeEl.toString()).catch(() => []);
// A slow site binds its click handlers late: after `domcontentloaded` a header icon can still do nothing (seen live: the search icon was
// "not an opener" because it was clicked 1 s after load, and every case then skipped the step that opens the search). Wait for `load`,
// and after a click give the page up to 2.5 s to show the element.
const settle = async (pg) => { await pg.waitForLoadState('load', { timeout: 12000 }).catch(() => {}); await pg.waitForTimeout(1200); };
const shownWithin = async (loc, ms) => { const end = Date.now() + ms; for (;;) { if (await anyShown(loc)) return true; if (Date.now() >= end) return false; await new Promise((r) => setTimeout(r, 250)); } };

const browser = await chromium.launch({ headless: true });
try {
  for (const pg of cfg.pages || []) {
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 720 } });
    await ctx.route('**/*', (route) => {
      try { return hosts.has(new URL(route.request().url()).hostname.toLowerCase()) ? route.continue() : route.abort(); }
      catch { return route.abort(); }
    });
    const page = await ctx.newPage();
    const url = new URL(pg.path, cfg.base).toString();
    let status = null, error = null;
    try {
      const resp = await page.goto(url, { waitUntil: 'domcontentloaded', timeout: NAV_MS });
      status = resp ? resp.status() : null;
      await settle(page); await page.waitForTimeout(300); // late scripts that hide or move things
    } catch (e) { error = String(e.message || e).split('\n')[0]; }
    out.pages[pg.path] = { status, error };
    if (!error) out.pages[pg.path].inventory = await accessibleInventory(page);
    let dirty = false;  // a click of an earlier target changed the page: every target is judged on a freshly loaded page
    for (const t of pg.targets || []) {
      if (dirty && !error) {
        try { await page.goto(url, { waitUntil: 'domcontentloaded', timeout: NAV_MS }); await settle(page); } catch { /* judged as is */ }
        dirty = false;
      }
      const rec = { count: 0, visible: false, reveal: null, error: null };
      out.targets[t.id] = rec;
      if (error) { rec.error = 'page not loaded'; continue; }
      try {
        const loc = new Function('page', `return (${t.locator.replace(/^page\./, 'page.')});`)(page);
        rec.count = await loc.count();
        const flags = rec.count > 0 ? await shownFlags(loc) : [];
        const at = flags.indexOf(true);
        rec.visible = at >= 0;
        if (rec.count > 1) { rec.shown_count = flags.filter(Boolean).length; rec.checked_matches = flags.length; }
        if (rec.visible) rec.disabled = await loc.nth(at).isDisabled().catch(() => false);
        if (rec.count > 0) rec.described = await loc.nth(Math.max(at, 0)).evaluate(describeEl).catch(() => null);
        if (rec.count > 0 && !rec.visible) {
          rec.hidden_by = await loc.first().evaluate((el) => {
            for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
              const cs = getComputedStyle(n);
              if (cs.display === 'none') return `display:none on <${n.tagName.toLowerCase()}${n.id ? '#' + n.id : ''}${n.className && typeof n.className === 'string' ? '.' + n.className.trim().split(/\s+/).join('.') : ''}>`;
              if (cs.visibility === 'hidden') return 'visibility:hidden';
              if (parseFloat(cs.opacity) === 0) return 'opacity:0';
            }
            const r = el.getBoundingClientRect();
            if (r.width < 1 || r.height < 1) return 'zero size';
            return `off-screen (box at x ${Math.round(r.left)}..${Math.round(r.right)} in a ${window.innerWidth}px window)`;
          }).catch(() => null);
          // a visible control that mentions the same words as the hidden element or its ancestors; click it and look again
          const tokens = (t.tokens || []).map((x) => x.toLowerCase());
          const cands = await page.locator('a, button, [role=button], [data-toggle], [aria-controls]').evaluateAll((els, toks) => {
            const seen = [];
            els.forEach((el, i) => {
              const r = el.getBoundingClientRect(); const cs = getComputedStyle(el);
              if (r.width < 4 || r.height < 4 || cs.visibility === 'hidden' || cs.display === 'none') return;
              if (!(r.right > 1 && r.bottom > 1 && r.left < window.innerWidth - 1)) return;  // parked off-screen: not a control a visitor can click
              const hay = [el.id, el.className && el.className.toString(), el.getAttribute('title'), el.getAttribute('aria-label'),
                el.getAttribute('aria-controls'), el.getAttribute('data-target'), el.getAttribute('href'), el.textContent].join(' ').toLowerCase();
              const hit = toks.filter((k) => hay.includes(k)).length;
              if (hit) seen.push({ i, hit, tag: el.tagName.toLowerCase(), id: el.id || null, cls: (el.className || '').toString().trim().split(/\s+/).slice(0, 3).join('.'),
                title: el.getAttribute('title') || el.getAttribute('aria-label') || (el.textContent || '').trim().slice(0, 40) });
            });
            return seen.sort((a, b) => b.hit - a.hit).slice(0, 3);
          }, tokens).catch(() => []);
          for (const c of cands) {
            dirty = true;
            try {
              await page.locator('a, button, [role=button], [data-toggle], [aria-controls]').nth(c.i).click({ timeout: 3000 });
              if (await shownWithin(loc, 2500)) {
                rec.reveal = { click: c.id ? `#${c.id}` : `${c.tag}${c.cls ? '.' + c.cls : ''}`, label: c.title || c.cls, verified: true };
                break;
              }
            } catch { /* try the next candidate */ }
          }
          if (!rec.reveal && cands[0]) rec.reveal_candidates = cands.map((c) => c.title || c.cls);
        }
      } catch (e) { rec.error = String(e.message || e).split('\n')[0]; }
    }
    // targets still unseen (0 matches: getByRole skips hidden elements) or hidden with no opener of their own: try the openers
    // that revealed a sibling target of this page
    const openers = [...new Set(Object.values(out.targets).map((r) => r.reveal && r.reveal.click).filter(Boolean))];
    const open = (pg.targets || []).filter((t) => { const r = out.targets[t.id]; return r && !r.error && !r.visible && !r.reveal; });
    for (const sel of openers) {
      if (!open.length || error) break;
      try {
        await page.goto(url, { waitUntil: 'domcontentloaded', timeout: NAV_MS });
        await settle(page);
        await page.locator(sel).first().click({ timeout: 3000 });
        await page.waitForTimeout(700);
        for (const t of open) {
          const r = out.targets[t.id];
          if (r.reveal) continue;
          const loc = new Function('page', `return (${t.locator});`)(page);
          if ((await loc.count()) > 0 && (await anyShown(loc))) {
            r.reveal = { click: sel, label: '', verified: true, found_by: 'sibling opener' };
            r.hidden_by = r.hidden_by || (r.count === 0 ? 'not in the accessible page until opened' : 'hidden');
            r.count = Math.max(r.count, 1);
            r.disabled = await loc.first().isDisabled().catch(() => false);
          } else if ((await loc.count()) === 0 && r.count === 0) {
            r.matches_nothing = true;  // not on the page even with the opener used: the locator itself is wrong on the live site
            // a role+name locator finds nothing when the accessible name is built differently (an icon button named by its title)
            const rm = /^(.*)\.getByRole\(\s*'(\w+)'\s*,\s*\{\s*name:\s*'([^']+)'/.exec(t.locator);
            const derived = rm ? [`${rm[1]}.locator('${rm[2]}[title="${rm[3]}"]')`, `${rm[1]}.locator('${rm[2]}[type="submit"]')`] : [];
            for (const alt of [...(t.alternatives || []), ...derived]) {  // a locator that finds exactly one visible element
              try {
                const al = new Function('page', `return (${alt});`)(page);
                if ((await al.count()) === 1 && (await anyShown(al))) {
                  r.working_locator = alt; r.reveal = { click: sel, label: '', verified: true, found_by: 'sibling opener' };
                  r.count = 1; r.disabled = await al.first().isDisabled().catch(() => false);
                  break;
                }
              } catch { /* next */ }
            }
          }
        }
      } catch { /* leave them as seen */ }
    }
    // targets the map's locator still does not find: try its alternatives and the same control written in other
    // templates (`candidates`, from code) on a fresh page; one locator that finds exactly one element replaces it. Without
    // this a wrong locator on a page with no openers was never retried nor reported (seen live: a header login field
    // mapped on the login page, count 0, no note)
    const lost = (pg.targets || []).filter((t) => { const r = out.targets[t.id]; return r && !r.error && r.count === 0 && !r.working_locator; });
    if (lost.length && !error) {
      try { await page.goto(url, { waitUntil: 'domcontentloaded', timeout: NAV_MS }); await settle(page); } catch { /* judged as is */ }
      for (const t of lost) {
        const r = out.targets[t.id];
        const tries = [...(t.alternatives || []).map((l) => ({ locator: l, from: 'alternative' })),
          ...(t.candidates || []).map((c, i) => ({ locator: c.locator, from: 'code_candidate', candidate: i }))];
        let found = null;
        for (const wantVisible of [true, false]) {
          for (const c of tries) {
            try {
              const al = new Function('page', `return (${c.locator});`)(page);
              if ((await al.count()) === 1 && (!wantVisible || (await anyShown(al)))) { found = c; break; }
            } catch { /* next */ }
          }
          if (found) break;
        }
        if (found) {
          const al = new Function('page', `return (${found.locator});`)(page);
          r.working_locator = found.locator; r.working_from = found.from;
          if (found.candidate !== undefined) r.candidate = found.candidate;
          r.count = 1; r.visible = await anyShown(al);
          if (r.visible) r.disabled = await al.first().isDisabled().catch(() => false);
          delete r.matches_nothing;
        } else {
          r.matches_nothing = true;
        }
      }
    }
    // what the live page says a field is: its id and name (a template may compute them: `getFieldId('firstname')`)
    // and whether it is validated (`required`, aria-required, a `required-entry` class, data-validate). The stage uses
    // them for the validation message a script writes next to it (id + '-error'), which code alone cannot name then
    for (const t of (pg.targets || [])) {
      const r = out.targets[t.id];
      if (t.kind !== 'field' || !r || r.error || !r.count) continue;
      try {
        const loc = new Function('page', `return (${r.working_locator || t.locator});`)(page);
        r.attrs = await loc.first().evaluate((el) => ({
          id: el.id || null, name: el.getAttribute('name'), type: (el.getAttribute('type') || el.tagName || '').toLowerCase(),
          cls: el.getAttribute('class'), required: el.required === true || el.getAttribute('aria-required') === 'true',
          validate: el.getAttribute('data-validate') }), null, { timeout: 3000 });
      } catch { /* left out */ }
    }
    // labels the task quotes ("Shop Now", "Load More"): is the text on the page as loaded, in how many shown copies, held by which
    // element? Needs no locator, so it also tells what the page has when the code gave nothing to probe.
    if (!error && (pg.labels || []).length) {
      if (dirty) { try { await page.goto(url, { waitUntil: 'domcontentloaded', timeout: NAV_MS }); await settle(page); } catch { /* judged as is */ } }
      out.labels[pg.path] = {};
      for (const label of (pg.labels || []).slice(0, 12)) {
        const rec = { count: 0, shown: 0, role: null, locator: null, samples: [] };
        out.labels[pg.path][label] = rec;
        try {
          const byText = page.getByText(label, { exact: false });
          rec.count = await byText.count();
          const flags = rec.count > 0 ? await shownFlags(byText) : [];
          rec.shown = flags.filter(Boolean).length;
          // the interactive element that holds the text (the link around a span), as a person names it
          const held = [];
          for (let i = 0; i < flags.length && held.length < 3; i++) {
            if (!flags[i]) continue;
            const desc = await byText.nth(i).evaluate((el, fn) => {
              const host = el.closest('a,button,[role=button],[role=link],h1,h2,h3,h4,h5,h6') || el;
              return new Function('return (' + fn + ')')()(host);
            }, describeEl.toString()).catch(() => null);
            if (desc) held.push(desc);
          }
          rec.samples = held;
          const first = held.find((h) => h && h.role) || held[0] || null;
          rec.role = first ? first.role : null;
          if (rec.role === 'link' || rec.role === 'button') {
            const rl = page.getByRole(rec.role, { name: label, exact: false });
            const rflags = await shownFlags(rl);
            rec.role_shown = rflags.filter(Boolean).length;
            const visibleIndex = rflags.indexOf(true);
            rec.locator = `page.getByRole('${rec.role}', { name: ${JSON.stringify(label)} })`
              + (visibleIndex >= 0 ? `.nth(${visibleIndex})` : '');
          } else {
            const visibleIndex = flags.indexOf(true);
            rec.locator = `page.getByText(${JSON.stringify(label)}, { exact: false })`
              + (visibleIndex >= 0 ? `.nth(${visibleIndex})` : '');
          }
        } catch (e) { rec.error = String(e.message || e).split('\n')[0]; }
      }
    }
    await ctx.close();
  }
} finally { await browser.close(); }
fs.writeFileSync(outFile, JSON.stringify(out, null, 1));
