from __future__ import annotations

"""
Phase 5C, wiki upgrade 3: environment and seed-data profile for test runs (`architecture/test_environment.md`).

Reads `.env.example` style files, `docker-compose*.yml`, fixtures and seeders and keeps only what a tester needs and may see:
environment variable *names*, harmless values (modes, flags, ports, currencies, local URLs), service names / images / ports,
sample SKUs, coupon codes and test-user emails on example domains.

Secret handling (this is what keeps `secrets_gate.py` meaningful):
  * a variable whose name looks like a credential (PASSWORD, SECRET, TOKEN, KEY, DSN, ...) is listed by name with the value
    replaced by `[redacted]`, whatever the value is;
  * any other value that matches a secret pattern of `secrets_gate`, looks like a random token, or carries `user:password@`
    credentials in a URL is redacted too;
  * a payment key of the form `sk_test_` / `pk_test_` only sets a "sandbox mode" flag; `sk_live_` / `pk_live_` sets a warning
    and is never printed;
  * the finished page is scanned once more with the secret patterns and offending lines are dropped.
The files read here (`.env.example`) are themselves quarantined from normal indexing; nothing from them is indexed verbatim.
"""

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from src.frameworks.detector import SKIP_DIRS
from src.ingestion.secrets_gate import scan_text_for_secrets

SECRET_NAME = re.compile(r"(PASS(WORD)?|PASSWD|SECRET|TOKEN|PRIVATE|CREDENTIAL|API[_-]?KEY|ACCESS[_-]?KEY|_KEY$|^KEY$|AUTH|SALT|DSN|CERT|SIGNING|ENCRYPT|WEBHOOK|LICENSE|BEARER|JWT|SESSION_ID|COOKIE)", re.I)
FLAG_VALUE = re.compile(r"^(true|false|1|0|on|off|yes|no|enabled|disabled|sandbox|test|testing|live|production|prod|staging|local|dev|development)$", re.I)
PAYMENT_NAME = re.compile(r"(STRIPE|PAYPAL|ADYEN|RAZORPAY|BRAINTREE|KLARNA|SQUARE|MOLLIE|AUTHORIZE|PAYMENT|CHECKOUT|PAYU)", re.I)
ENV_FILE = re.compile(r"(^|/)\.env\.(example|sample|dist|template|testing|test|ci)$|(^|/)env\.(example|sample)$|(^|/)\.env\.[\w.-]*\.example$", re.I)
COMPOSE_FILE = re.compile(r"(^|/)(docker-)?compose[\w.-]*\.ya?ml$|(^|/)docker-compose[\w.-]*\.ya?ml$", re.I)
SEED_FILE = re.compile(r"(^|/)(fixtures?|seeders?|factories|_files|testdata|test_data|sample[_-]?data)(/|$)|(Seeder|Factory)\.php$|(^|/)seed[\w.-]*\.(json|ya?ml|py|js|ts|sql)$|fixtures?\.(json|ya?ml)$", re.I)
SKU = re.compile(r"""['"]?\bsku['"]?\s*(?:=>|:|=)\s*['"]([A-Za-z0-9][\w\-./]{1,63})['"]""", re.I)
COUPON = re.compile(r"""['"]?\b(?:coupon[_-]?code|coupon|promo[_-]?code|voucher[_-]?code|code)['"]?\s*(?:=>|:|=)\s*['"]([A-Z0-9][A-Z0-9_\-]{2,31})['"]""")
EMAIL = re.compile(r"""['"]([A-Za-z0-9._%+-]+@(?:example\.(?:com|org|net)|test\.[a-z]+|[a-z0-9-]+\.test|localhost|mailinator\.com))['"]""", re.I)
URL_CRED = re.compile(r"([a-z][a-z0-9+.-]*://)[^/@\s:]+:[^/@\s]+@", re.I)
MAX_ITEMS = 60
MAX_FILE_BYTES = 400_000


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _looks_random(value: str) -> bool:
    v = value.strip().strip("'\"")
    if len(v) < 20 or " " in v or "/" in v and v.startswith(("http", "/")):
        return False
    classes = sum(bool(re.search(p, v)) for p in (r"[a-z]", r"[A-Z]", r"\d"))
    return classes >= 2 and bool(re.fullmatch(r"[A-Za-z0-9_\-+=.]{20,}", v)) or v.startswith("base64:")


def classify_env(name: str, value: str) -> Dict[str, Any]:
    """{'name', 'category', 'value'} with the value already made safe. The raw value never leaves this function for secret-like names."""
    raw = (value or "").strip().strip("'\"")
    low = raw.lower()
    out: Dict[str, Any] = {"name": name, "category": "other", "value": raw[:80]}
    if re.match(r"^(sk|pk|rk)_live_", raw):
        return {"name": name, "category": "warning", "value": "[redacted: live payment key in an example file; rotate it]"}
    if re.match(r"^(sk|pk|rk)_test_", raw):
        return {"name": name, "category": "sandbox_flag", "value": "[sandbox/test-mode key present; value hidden]"}
    if SECRET_NAME.search(name) and not (FLAG_VALUE.match(raw) and re.search(r"(ENABLED|ACTIVE|MODE|DEBUG|REQUIRED)$", name, re.I)):
        placeholder = raw == "" or bool(re.match(r"^(changeme|change-me|your[_-].*|xxx+|\*+|<.*>|todo|null|none|secret|password|example.*)$", low))
        return {"name": name, "category": "secret", "value": "[redacted]" if raw and not placeholder else ("(empty or placeholder)" if placeholder else "[redacted]")}
    hits = scan_text_for_secrets(raw)
    if hits:
        return {"name": name, "category": "secret", "value": f"[redacted: matches {hits[0]}]"}
    if URL_CRED.search(raw):
        out["value"] = URL_CRED.sub(r"\1***:***@", raw)[:80]
        out["category"] = "url"
        return out
    if _looks_random(raw):
        return {"name": name, "category": "secret", "value": "[redacted: looks like a credential]"}
    if FLAG_VALUE.match(raw) or re.search(r"(ENABLED|ACTIVE|DEBUG|SANDBOX|TEST_MODE|MODE|ENV|TESTING)$", name, re.I):
        out["category"] = "sandbox_flag" if re.search(r"(SANDBOX|TEST|MODE)", name, re.I) and PAYMENT_NAME.search(name) else "flag"
    elif re.match(r"^https?://|^[\w.-]+:\d+$", raw) or re.search(r"(URL|HOST|PORT|DOMAIN|ENDPOINT)$", name, re.I):
        out["category"] = "url"
    elif re.search(r"(CURRENCY|LOCALE|TIMEZONE|LANG|COUNTRY|REGION)", name, re.I):
        out["category"] = "locale"
    return out


def _read(path: Path) -> Optional[str]:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _walk(repo: Path) -> List[str]:
    out: List[str] = []
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and d not in {"lib", "pub"})
        for name in sorted(filenames):
            out.append((Path(dirpath) / name).relative_to(repo).as_posix())
        if len(out) > 20000:
            break
    return out


def _fact(subject: str, value: Dict[str, Any], rel: str, line: int, commit_sha: str) -> Dict[str, Any]:
    return {"fact_id": "fact_te_" + _sha(f"{subject}:{rel}")[:18], "fact_type": "test_environment", "subject_key": subject, "predicate": "profile", "object_value": value,
            "evidence_unit_id": None, "evidence_span": f"{rel}:{line}@{commit_sha[:10]}", "confidence_tag": "EXTRACTED", "scope": "repo"}


def extract_test_environment(repo_dir: Path, commit_sha: str) -> List[Dict[str, Any]]:
    repo = Path(repo_dir)
    facts: List[Dict[str, Any]] = []
    files = _walk(repo)
    skus: List[Dict[str, Any]] = []
    coupons: List[Dict[str, Any]] = []
    users: List[Dict[str, Any]] = []
    for rel in files:
        if ENV_FILE.search(rel):
            text = _read(repo / rel)
            if text is None:
                continue
            rows = []
            for i, line in enumerate(text.splitlines(), 1):
                m = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*(?:#.*)?$", line)
                if m and not line.lstrip().startswith("#"):
                    row = classify_env(m.group(1), m.group(2))
                    row["line"] = i
                    rows.append(row)
            if rows:
                facts.append(_fact(f"env:{rel}", {"file": rel, "variables": rows[:200], "secret_count": sum(r["category"] == "secret" for r in rows)}, rel, 1, commit_sha))
        elif COMPOSE_FILE.search(rel):
            text = _read(repo / rel)
            if text is None:
                continue
            try:
                doc = yaml.safe_load(text)
            except yaml.YAMLError:
                continue
            services = []
            for name, svc in ((doc or {}).get("services") or {}).items() if isinstance(doc, dict) else []:
                if not isinstance(svc, dict):
                    continue
                env = svc.get("environment") or {}
                pairs = list(env.items()) if isinstance(env, dict) else [tuple(str(e).split("=", 1) + [""])[:2] for e in env if isinstance(e, str)]
                line = next((i for i, ln in enumerate(text.splitlines(), 1) if re.match(rf"\s*{re.escape(str(name))}\s*:", ln)), 1)
                services.append({"service": str(name), "image": str(svc.get("image") or svc.get("build") and "(build)" or "")[:80], "ports": [str(p) for p in (svc.get("ports") or [])][:6],
                                 "depends_on": sorted((svc.get("depends_on") or {}).keys() if isinstance(svc.get("depends_on"), dict) else svc.get("depends_on") or [])[:8],
                                 "environment": [classify_env(str(k), str(v if v is not None else "")) for k, v in pairs[:25]], "healthcheck": bool(svc.get("healthcheck")), "line": line})
            if services:
                facts.append(_fact(f"compose:{rel}", {"file": rel, "services": services[:40]}, rel, services[0]["line"], commit_sha))
        elif SEED_FILE.search(rel) and rel.lower().endswith((".json", ".yml", ".yaml", ".php", ".py", ".js", ".ts", ".sql", ".csv")):
            text = _read(repo / rel)
            if text is None:
                continue
            for i, line in enumerate(text.splitlines(), 1):
                for m in SKU.finditer(line):
                    if len(skus) < MAX_ITEMS and not any(s["sku"] == m.group(1) for s in skus):
                        skus.append({"sku": m.group(1), "file": rel, "line": i})
                if re.search(r"coupon|promo|voucher|discount", rel + line, re.I):
                    for m in COUPON.finditer(line):
                        if len(coupons) < MAX_ITEMS and not any(c["code"] == m.group(1) for c in coupons) and not scan_text_for_secrets(m.group(1)):
                            coupons.append({"code": m.group(1), "file": rel, "line": i})
                for m in EMAIL.finditer(line):
                    if len(users) < MAX_ITEMS and not any(u["email"] == m.group(1) for u in users):
                        users.append({"email": m.group(1), "file": rel, "line": i})
    for subject, key, items in (("seed:skus", "skus", skus), ("seed:coupons", "coupons", coupons), ("seed:users", "users", users)):
        if items:
            facts.append(_fact(subject, {key: items}, items[0]["file"], items[0]["line"], commit_sha))
    return facts


def scrub(markdown: str) -> str:
    """Last line of defence: drop any line of the finished page that still matches a secret pattern."""
    kept = []
    for line in markdown.splitlines():
        if scan_text_for_secrets(line) or URL_CRED.search(line):
            kept.append("| (a line matching a secret pattern was removed from this page) |")
        else:
            kept.append(line)
    return "\n".join(kept) + "\n"


def _cell(v: Any) -> str:
    return str(v).replace("|", "\\|").replace("\n", " ")


def render_test_environment(project_id: str, snapshot_id: int, commit_sha: str, facts: List[Dict[str, Any]]) -> Optional[str]:
    env = [f for f in facts if f.get("fact_type") == "test_environment"]
    if not env:
        return None
    lines = [f"---\nid: arch-test-environment\nproject_id: {project_id}\nsnapshot_id: {snapshot_id}\ntype: architecture\nstatus: verified\ncommit: {commit_sha}\n---\n",
             "# Test Environment & Seed Data Profile [EXTRACTED]", "",
             "Safe, non-secret profile for test runs. **Secret values are never shown**: credential-like variables are listed by name only and every value is "
             "checked against the secrets gate patterns. Use this page to choose sandbox flags and sample data; fetch real credentials from your secret store.", ""]
    for f in sorted(env, key=lambda x: x["subject_key"]):
        v = f["object_value"]
        if f["subject_key"].startswith("env:"):
            lines += [f"## Environment variables: `{v['file']}`", "", f"{v['secret_count']} credential-like variable(s) are redacted.", "",
                      "| Variable | Kind | Value | Line |", "| :--- | :--- | :--- | ---: |"]
            lines += [f"| `{r['name']}` | {r['category']} | {_cell(r['value'])} | {r['line']} |" for r in v["variables"]]
            warn = [r for r in v["variables"] if r["category"] == "warning"]
            sand = [r for r in v["variables"] if r["category"] == "sandbox_flag"]
            if sand:
                lines += ["", "**Sandbox / test-mode flags:** " + ", ".join(f"`{r['name']}`" for r in sand)]
            if warn:
                lines += ["", "**WARNING:** " + ", ".join(f"`{r['name']}`" for r in warn) + " holds a live payment key in an example file. Rotate it."]
            lines.append("")
        elif f["subject_key"].startswith("compose:"):
            lines += [f"## Services: `{v['file']}`", "", "| Service | Image | Ports | Depends on | Environment (safe) | Health check |", "| :--- | :--- | :--- | :--- | :--- | :--- |"]
            for s in v["services"]:
                envs = ", ".join(f"{e['name']}={e['value']}" if e["category"] != "secret" else f"{e['name']}=[redacted]" for e in s["environment"][:8])
                lines.append(f"| `{s['service']}` | {_cell(s['image'])} | {_cell(', '.join(s['ports']) or '-')} | {_cell(', '.join(s['depends_on']) or '-')} | {_cell(envs or '-')} | {'yes' if s['healthcheck'] else 'no'} |")
            lines.append("")
        elif f["subject_key"] == "seed:skus":
            lines += ["## Sample product SKUs (from fixtures / seeders)", "", "| SKU | Source |", "| :--- | :--- |"] + [f"| `{s['sku']}` | `{s['file']}:{s['line']}` |" for s in v["skus"]] + [""]
        elif f["subject_key"] == "seed:coupons":
            lines += ["## Sample coupon codes (from fixtures / seeders)", "", "| Code | Source |", "| :--- | :--- |"] + [f"| `{c['code']}` | `{c['file']}:{c['line']}` |" for c in v["coupons"]] + [""]
        elif f["subject_key"] == "seed:users":
            lines += ["## Test users on example domains", "", "| Email | Source |", "| :--- | :--- |"] + [f"| `{u['email']}` | `{u['file']}:{u['line']}` |" for u in v["users"]] + [""]
    return scrub("\n".join(lines))
