// Login (testgen stage 5): sign in once on the tested site and save the session as a Playwright storage state, which the
// Playwright MCP browsers of the executor start from. A fixed script, not a generated test: everything that varies is in the
// config file, and the config never holds a secret value (it names the environment variable a secret is read from).
// Usage: node login.mjs <config.json> <result.json>
//   config: { "login_url", "host", "timeout_ms", "success_url_contains": str|null, "user": {"env"|"value"}, "password": {"env"|"value"},
//             "user_candidates": [code], "password_candidates": [code], "submit": code|null, "success_visible": code|null,
//             "failure_visible": code|null, "check_form_gone": bool, "storage_state": "/abs/path.json" }
//   a locator is Playwright locator code (`page.getByLabel(...)`); the Python side checked it is one expression
//   result: { "ok": true } or { "ok": false, "reason": "..." }   (the reason never holds the password)
import fs from 'node:fs';
import { chromium } from '@playwright/test';

const [cfgFile, outFile] = process.argv.slice(2);
const cfg = JSON.parse(fs.readFileSync(cfgFile, 'utf8'));
const sensitive = [];

function scrub(text) {
  let out = String(text);
  for (const v of sensitive) if (v) out = out.split(v).join('***');
  return out;
}
class LoginFail extends Error {}
const fail = (reason) => { throw new LoginFail(scrub(reason)); };
const firstLine = (e) => scrub(String((e && e.message) || e).split('\n')[0]);
const pathOf = (url) => { try { return new URL(url).pathname; } catch { return '(unknown)'; } };

function value(spec, label) {
  if (spec.env === undefined) return String(spec.value);
  const v = process.env[spec.env];
  if (!v) fail(`${label} is not available: environment variable ${spec.env} is not set`);
  sensitive.push(v);
  return v;
}
async function attempt(what, action) {
  try { return await action(); } catch (e) { if (e instanceof LoginFail) throw e; return fail(`${what} failed: ${firstLine(e)}`); }
}
const visible = (loc) => loc.first().isVisible().catch(() => false);

async function run() {
  const timeout = cfg.timeout_ms || 15000;
  const userValue = value(cfg.user, 'user');
  const passwordValue = value(cfg.password, 'password');
  sensitive.push(passwordValue);
  const browser = await chromium.launch({ headless: true });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 720 } });
    const page = await context.newPage();
    const locate = (code) => new Function('page', `return (${code});`)(page);
    async function firstVisible(what, codes) {
      const end = Date.now() + timeout;
      for (;;) {
        for (const code of codes) { const l = locate(code); if (await visible(l)) return l.first(); }
        if (Date.now() >= end) break;
        await page.waitForTimeout(250);
      }
      return fail(`${what} not found on the login page (${pathOf(page.url())})`);
    }

    let status = 0;
    await attempt('opening the login page', async () => {
      const r = await page.goto(cfg.login_url, { waitUntil: 'domcontentloaded', timeout });
      status = r ? r.status() : 0;
    });
    if (status >= 400) fail(`the login page answered HTTP ${status}`);
    if (new URL(page.url()).host !== cfg.host) fail('the login page redirected to another host');

    const userField = await firstVisible('user field', cfg.user_candidates);
    const passwordField = await firstVisible('password field', cfg.password_candidates);
    const submit = cfg.submit ? locate(cfg.submit) : null;
    const success = cfg.success_visible ? locate(cfg.success_visible) : null;
    const failure = cfg.failure_visible ? locate(cfg.failure_visible) : null;

    await attempt('typing the user', () => userField.fill(userValue));
    await attempt('typing the password', () => passwordField.fill(passwordValue));
    if (submit) await attempt('clicking the submit control', () => submit.first().click({ timeout }));
    else await attempt('pressing Enter in the password field', () => passwordField.press('Enter'));

    const end = Date.now() + timeout;
    for (;;) {
      if (failure && (await visible(failure))) fail('the site rejected the login (the failure message is shown)');
      const unmet = [];
      if (cfg.success_url_contains && !page.url().includes(cfg.success_url_contains)) {
        unmet.push(`the URL does not contain ${JSON.stringify(cfg.success_url_contains)} (now ${pathOf(page.url())})`);
      }
      if (success && !(await visible(success))) unmet.push('the success element is not visible');
      if (cfg.check_form_gone && (await visible(passwordField))) unmet.push('the login form is still shown');
      if (!unmet.length) break;
      if (Date.now() >= end) fail(`login not confirmed within ${timeout} ms: ${unmet.join('; ')}`);
      await page.waitForTimeout(250);
    }
    await attempt('saving the session', () => context.storageState({ path: cfg.storage_state }));
  } finally {
    await browser.close().catch(() => {});
  }
}

let result = { ok: true };
try { await run(); } catch (e) { result = { ok: false, reason: e instanceof LoginFail ? e.message : firstLine(e) }; }
fs.writeFileSync(outFile, JSON.stringify(result));
process.exit(0);
