// Live probe (testgen stage 2b): open each page of the UI map once and report, per target, whether its element is
// on the page and visible, and (for a hidden one) which visible control reveals it. Read-only: it loads pages and
// clicks at most one opener per hidden target; it never types, submits or logs in.
// Usage: node probe.mjs <input.json> <output.json>
//   input:  { "base": "https://host", "hosts": ["host"], "pages": [{ "path": "/", "targets": [{ "id": "T1", "locator": "page.locator('#x')", "tokens": ["search"] }] }] }
//   output: { "pages": { "/": { "status": 200, "error": null } }, "targets": { "T1": { "count": 1, "visible": false, ... } } }
import fs from 'node:fs';
import { chromium } from '@playwright/test';

const [inFile, outFile] = process.argv.slice(2);
const cfg = JSON.parse(fs.readFileSync(inFile, 'utf8'));
const hosts = new Set((cfg.hosts || []).map((h) => h.toLowerCase()));
const out = { pages: {}, targets: {} };
const NAV_MS = Number(process.env.PROBE_NAV_MS || 60000);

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
      await page.waitForTimeout(1500); // late scripts that hide or move things
    } catch (e) { error = String(e.message || e).split('\n')[0]; }
    out.pages[pg.path] = { status, error };
    let dirty = false;  // a click of an earlier target changed the page: every target is judged on a freshly loaded page
    for (const t of pg.targets || []) {
      if (dirty && !error) {
        try { await page.goto(url, { waitUntil: 'domcontentloaded', timeout: NAV_MS }); await page.waitForTimeout(1000); } catch { /* judged as is */ }
        dirty = false;
      }
      const rec = { count: 0, visible: false, reveal: null, error: null };
      out.targets[t.id] = rec;
      if (error) { rec.error = 'page not loaded'; continue; }
      try {
        const loc = new Function('page', `return (${t.locator.replace(/^page\./, 'page.')});`)(page);
        rec.count = await loc.count();
        rec.visible = rec.count > 0 && (await loc.first().isVisible());
        if (rec.visible) rec.disabled = await loc.first().isDisabled().catch(() => false);
        if (rec.count > 0 && !rec.visible) {
          rec.hidden_by = await loc.first().evaluate((el) => {
            for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
              const cs = getComputedStyle(n);
              if (cs.display === 'none') return `display:none on <${n.tagName.toLowerCase()}${n.id ? '#' + n.id : ''}${n.className && typeof n.className === 'string' ? '.' + n.className.trim().split(/\s+/).join('.') : ''}>`;
              if (cs.visibility === 'hidden') return 'visibility:hidden';
              if (cs.opacity === '0') return 'opacity:0';
            }
            return 'zero size or off-screen';
          }).catch(() => null);
          // a visible control that mentions the same words as the hidden element or its ancestors; click it and look again
          const tokens = (t.tokens || []).map((x) => x.toLowerCase());
          const cands = await page.locator('a, button, [role=button], [data-toggle], [aria-controls]').evaluateAll((els, toks) => {
            const seen = [];
            els.forEach((el, i) => {
              const r = el.getBoundingClientRect(); const cs = getComputedStyle(el);
              if (r.width < 4 || r.height < 4 || cs.visibility === 'hidden' || cs.display === 'none') return;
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
              await page.waitForTimeout(700);
              if (await loc.first().isVisible()) {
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
        await page.waitForTimeout(1000);
        await page.locator(sel).first().click({ timeout: 3000 });
        await page.waitForTimeout(700);
        for (const t of open) {
          const r = out.targets[t.id];
          if (r.reveal) continue;
          const loc = new Function('page', `return (${t.locator});`)(page);
          if ((await loc.count()) > 0 && (await loc.first().isVisible())) {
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
                if ((await al.count()) === 1 && (await al.first().isVisible())) {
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
      try { await page.goto(url, { waitUntil: 'domcontentloaded', timeout: NAV_MS }); await page.waitForTimeout(1000); } catch { /* judged as is */ }
      for (const t of lost) {
        const r = out.targets[t.id];
        const tries = [...(t.alternatives || []).map((l) => ({ locator: l, from: 'alternative' })),
          ...(t.candidates || []).map((c, i) => ({ locator: c.locator, from: 'code_candidate', candidate: i }))];
        let found = null;
        for (const wantVisible of [true, false]) {
          for (const c of tries) {
            try {
              const al = new Function('page', `return (${c.locator});`)(page);
              if ((await al.count()) === 1 && (!wantVisible || (await al.first().isVisible()))) { found = c; break; }
            } catch { /* next */ }
          }
          if (found) break;
        }
        if (found) {
          const al = new Function('page', `return (${found.locator});`)(page);
          r.working_locator = found.locator; r.working_from = found.from;
          if (found.candidate !== undefined) r.candidate = found.candidate;
          r.count = 1; r.visible = await al.first().isVisible().catch(() => false);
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
    await ctx.close();
  }
} finally { await browser.close(); }
fs.writeFileSync(outFile, JSON.stringify(out, null, 1));
