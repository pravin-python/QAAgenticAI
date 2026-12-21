from __future__ import annotations

"""Where the pinned Node tools of the test generator live (`tools/testgen_runner`) and whether they can run.

Two plain, hand-written scripts use it: `probe.mjs` (stage 2b, the live check of the UI map) and `login.mjs` (stage 5, the one
login whose session the Playwright MCP browsers start from). Neither is generated; no Playwright spec is written anywhere.
"""

import json
import os
import shutil
from pathlib import Path
from typing import Tuple


def runner_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "tools" / "testgen_runner"


def probe_command() -> list[str]:
    """Prefer the project runner. Python Playwright also ships Node and playwright-core."""
    if shutil.which("node") and (runner_dir() / "node_modules" / "@playwright" / "test").is_dir():
        return ["node", "probe.mjs"]
    try:
        import playwright
    except ImportError:
        return ["node", "probe.mjs"]
    driver = Path(playwright.__file__).resolve().parent / "driver"
    node = driver / ("node.exe" if os.name == "nt" else "node")
    module = driver / "package" / "index.mjs"
    if not node.is_file() or not module.is_file():
        return ["node", "probe.mjs"]
    return [str(node), "probe.mjs", "--driver", module.as_uri()]


def _browsers_cache() -> Path:
    env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env:
        if env == "0":
            return runner_dir() / "node_modules" / "playwright-core" / ".local-browsers"
        return Path(env).expanduser()
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "ms-playwright"
    if os.uname().sysname == "Darwin":
        return Path.home() / "Library" / "Caches" / "ms-playwright"
    return Path.home() / ".cache" / "ms-playwright"


def runner_ready() -> Tuple[bool, str]:
    """(True, "") when node, the pinned Playwright package and the matching Chromium build are all present. Never raises."""
    try:
        if not shutil.which("node"):
            return False, "`node` is not on PATH (install Node.js)"
        rd = runner_dir()
        if not (rd / "node_modules" / "playwright-core").is_dir():
            return False, f"Playwright is not installed: run `npm install` in {rd}"
        browsers_json = rd / "node_modules" / "playwright-core" / "browsers.json"
        if not browsers_json.is_file():
            return False, f"{browsers_json} is missing: run `npm install` in {rd}"
        entries = json.loads(browsers_json.read_text(encoding="utf-8")).get("browsers") or []
        cache = _browsers_cache()
        for e in entries:
            name = str(e.get("name") or "")
            if name not in ("chromium", "chromium-headless-shell"):
                continue
            rev = str(e.get("revision") or "")
            folder = cache / f"{name.replace('-', '_')}-{rev}"
            if not folder.is_dir():
                return False, f"{name} revision {rev} is not installed in {cache}: run `npx playwright install chromium` in {rd}"
        return True, ""
    except Exception as exc:  # never raise: the caller reports the reason
        return False, f"runner check failed: {exc}"
