from __future__ import annotations

"""
Graph-driven impact selection for checkout QA (Phase 5D capability 1, "blast-radius testing").

Instead of running the whole checkout suite on every commit, `select_impacted_checkout_tests(changed_files)` works out
which checkout surfaces a change can touch (shipping, payment, discount, tax, cart, auth, inventory, catalog, order) and
returns only the pairwise matrix scenarios and E2E gate steps that exercise them.

Two evidence sources, both deterministic (no LLM):
  1. the changed path (and an optional diff text) against `CHECKOUT_SURFACES` in `src/frameworks/playbooks.py`;
  2. the knowledge graph: `graph(affected)` of each changed file, so a `di.xml` or a helper class that is only reached
     through plugins and preferences is traced to the checkout code that depends on it. Without a project or when the
     graph is unreachable the selection uses the path evidence only and says so (`graph_used: false`).

A change that cannot be tied to any checkout surface selects nothing. A wiring file (`di.xml`, `events.xml`, ...) that
could not be resolved (no graph, no keyword) falls back to a small smoke selection flagged `baseline_fallback`.
This module only selects; it never runs a test and never writes anything.
"""

import re
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union

from src.frameworks.playbooks import (
    CHECKOUT_DIMENSIONS,
    CHECKOUT_GATE_STEPS,
    CHECKOUT_SURFACES,
    checkout_full_matrix_size,
    checkout_pairwise_matrix,
)

GraphFn = Callable[..., Dict[str, Any]]
ChangedFile = Union[str, Mapping[str, Any]]

_IGNORED_EXT = {".md", ".rst", ".txt", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".lock", ".map", ".ico", ".pdf", ".csv"}
_IGNORED_DIRS = {"docs", "doc", ".github", "tests", "test", "__tests__", "spec", "node_modules", ".git"}
_WIRING_FILES = re.compile(r"(^|/)(di|events|routes|webapi|module|config|system|extension_attributes|crontab|acl|layout|[a-z_]+_index|checkout_index_index)\.(xml|json|ya?ml)$", re.I)
_BASELINE = {name: values[0] for name, values in CHECKOUT_DIMENSIONS.items()}


def _norm(path: str) -> str:
    return (path or "").replace("\\", "/").lstrip("./").lower()


def _ignored(path: str) -> bool:
    p = _norm(path)
    ext = "." + p.rsplit(".", 1)[-1] if "." in p.rsplit("/", 1)[-1] else ""
    return ext in _IGNORED_EXT or any(seg in _IGNORED_DIRS for seg in p.split("/")[:-1])


def classify_change(path: str, diff: str = "") -> Dict[str, str]:
    """Surfaces a single changed file belongs to, with the reason (path pattern or diff keyword). Empty when none."""
    p, d = _norm(path), (diff or "").lower()
    if _ignored(path):
        return {}
    hits: Dict[str, str] = {}
    for surface, spec in CHECKOUT_SURFACES.items():
        m = re.search(spec["path"], p)
        if m:
            hits[surface] = f"path matches '{m.group(0)}'"
            continue
        kw = next((k for k in spec["keywords"] if k in d or k in p), None)
        if kw:
            hits[surface] = f"change mentions '{kw}'"
    return hits


def _default_graph(project_id: str) -> GraphFn:
    def call(operation: str, target: str, depth: int = 2) -> Dict[str, Any]:
        from src.retrieval.tools import graph

        return graph(project_id, operation, target, depth)

    return call


def _affected_nodes(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for n in (result or {}).get("affected") or []:
        if isinstance(n, dict) and (n.get("source_path") or n.get("name")):
            out.append(n)
    return out


def _cover(rows: List[Dict[str, Any]], required: Set[Tuple[str, str]]) -> List[Dict[str, Any]]:
    """Smallest set of matrix rows (greedy, deterministic) that covers every required (dimension, value) or ('tag', name)."""
    chosen: List[Dict[str, Any]] = []
    left = set(required)

    def items(row: Dict[str, Any]) -> Set[Tuple[str, str]]:
        return {(d, row[d]) for d in CHECKOUT_DIMENSIONS if d in row} | {("tag", t) for t in row.get("risk_tags", [])}

    while left:
        best = max(rows, key=lambda r: (len(items(r) & left), -int(r["scenario_id"][-2:])), default=None)
        if best is None or not (items(best) & left):
            break
        chosen.append(best)
        left -= items(best)
    return chosen


def select_impacted_checkout_tests(
    changed_files: Sequence[ChangedFile],
    *,
    project_id: Optional[str] = None,
    graph_fn: Optional[GraphFn] = None,
    diffs: Optional[Mapping[str, str]] = None,
    depth: int = 2,
    max_graph_files: int = 20,
) -> Dict[str, Any]:
    """Select only the checkout scenarios and gate steps a change can affect.

    `changed_files` are paths (strings) or `{"path": ..., "diff": ...}` mappings; `diffs` maps a path to its diff text.
    `graph_fn(operation, target, depth)` defaults to `src.retrieval.tools.graph` for `project_id`."""
    files: List[Tuple[str, str]] = []
    for c in changed_files or []:
        if isinstance(c, Mapping):
            path, diff = str(c.get("path") or c.get("file") or ""), str(c.get("diff") or "")
        else:
            path, diff = str(c), ""
        if path:
            files.append((path, diff or (diffs or {}).get(path, "")))

    surfaces: Dict[str, List[str]] = {}
    unresolved: List[str] = []
    ignored: List[str] = []

    def add(surface: str, reason: str) -> None:
        reasons = surfaces.setdefault(surface, [])
        if reason not in reasons and len(reasons) < 8:
            reasons.append(reason)

    for path, diff in files:
        if _ignored(path):
            ignored.append(path)
            continue
        hits = classify_change(path, diff)
        for s, why in hits.items():
            add(s, f"{path}: {why}")
        if not hits and _WIRING_FILES.search(_norm(path)):
            unresolved.append(path)

    gfn = graph_fn or (_default_graph(project_id) if project_id else None)
    graph_used, graph_error = False, None
    if gfn is not None:
        for path, _diff in [f for f in files if not _ignored(f[0])][:max_graph_files]:
            try:
                nodes = _affected_nodes(gfn("affected", path, depth))
            except Exception as exc:  # the graph being unreachable must not break selection
                graph_error = f"{type(exc).__name__}: {exc}"
                continue
            for n in nodes:
                graph_used = True
                for s, why in classify_change(str(n.get("source_path") or ""), str(n.get("name") or "")).items():
                    add(s, f"graph(affected) from {path}: {n.get('source_path')} ({n.get('node_kind', 'node')} {n.get('name', '')}, hop {n.get('min_hop', '?')}) {why}")
                    if path in unresolved:
                        unresolved.remove(path)

    matrix = checkout_pairwise_matrix()
    dims: Set[str] = set()
    steps: Set[str] = set()
    for s in surfaces:
        dims.update(CHECKOUT_SURFACES[s]["dimensions"])
        steps.update(CHECKOUT_SURFACES[s]["gate_steps"])

    required: Set[Tuple[str, str]] = {(d, v) for d in dims for v in CHECKOUT_DIMENSIONS[d] if v != _BASELINE[d]}
    if {"discount", "payment"} & dims:
        required.add(("tag", "zero_gateway"))
    if {"cart_state", "product"} & dims and "cart_state" in dims:
        required.add(("tag", "oos_saved_cart"))
    chosen = _cover(matrix, required) if required else []
    fallback = False
    if not surfaces and unresolved:
        fallback, chosen, steps = True, matrix[:1], {"CG-02", "CG-06"}

    step_titles = {s.step_id: s.title for s in CHECKOUT_GATE_STEPS}
    ordered_steps = sorted(steps)
    return {
        "changed_files": len(files),
        "ignored_files": ignored,
        "surfaces": surfaces,
        "affected_dimensions": sorted(dims),
        "scenario_ids": [r["scenario_id"] for r in chosen],
        "scenarios": chosen,
        "gate_steps": ordered_steps,
        "gate_step_titles": {s: step_titles[s] for s in ordered_steps},
        "selected_count": len(chosen),
        "pairwise_matrix_size": len(matrix),
        "full_matrix_size": checkout_full_matrix_size(),
        "graph_used": graph_used,
        "graph_error": graph_error,
        "unresolved_wiring_files": unresolved,
        "baseline_fallback": fallback,
        "summary": (
            "no checkout surface is affected by this change" if not chosen and not fallback else
            ("wiring change could not be tied to a checkout surface; running the smoke selection only" if fallback else
             f"{len(chosen)} of {len(matrix)} pairwise scenarios and {len(ordered_steps)} of {len(CHECKOUT_GATE_STEPS)} gate steps "
             f"cover surfaces: {', '.join(sorted(surfaces))}")
        ),
    }
