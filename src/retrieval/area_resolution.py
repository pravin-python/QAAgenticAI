from __future__ import annotations

"""
Strict area resolution for `graph()` (Phase 5B item 4).

Framework wiring edges carry a `scope` (an area such as `global`, `frontend`, `adminhtml`, `graphql`). A class can be
overridden in several areas. When the caller does not name an area, the answer must not silently read as `global`:

  * every row gets an `area_qualifier` such as `(area=frontend)` that has to accompany any statement made from that row;
  * if the same class is configured in more than one area the result says `area_ambiguity: true` and lists all areas
    instead of choosing one;
  * with an explicit `area`, rows are limited to that area plus `global` (an area extends the global configuration), and
    `area_ambiguity` is false.

Pure functions over the result dict, so they can be tested without a database.
"""

from typing import Any, Dict, List, Optional, Set, Tuple

# result lists of the wiring operations that hold edge rows
ROW_LISTS = ("plugins", "preferences", "events", "mixins", "chain", "steps", "edges")
_OVERRIDE_KINDS = {"prefers", "virtual_of"}


def area_qualifier(scope: Optional[str]) -> str:
    return f"(area={scope or 'global'})"


def _subject(row: Dict[str, Any]) -> str:
    """The class the row configures: the overridden interface for preferences, the target for the other kinds."""
    if row.get("edge_kind") in _OVERRIDE_KINDS:
        return str(row.get("src_name") or "")
    return str(row.get("dst_name") or row.get("src_name") or "")


def detect_ambiguous_subjects(rows: List[Dict[str, Any]]) -> List[Tuple[str, List[str]]]:
    """(class, areas) for every class that is configured in more than one area."""
    seen: Dict[Tuple[str, str], Set[str]] = {}
    for r in rows:
        seen.setdefault((str(r.get("edge_kind")), _subject(r)), set()).add(str(r.get("scope") or "global"))
    found = {(subject, tuple(sorted(areas))) for (_kind, subject), areas in seen.items() if len(areas) > 1 and subject}
    return [(subject, list(areas)) for subject, areas in sorted(found)]


def apply_area_resolution(result: Dict[str, Any], area: str = "") -> Dict[str, Any]:
    """Annotate (no area given) or filter (area given) the edge rows of one wiring result. Returns a new dict."""
    if not isinstance(result, dict) or not any(isinstance(result.get(k), list) for k in ROW_LISTS):
        return result  # an error, a "no match" message or a node listing: nothing to resolve
    wanted = (area or "").strip().lower()
    out = dict(result)
    all_rows: List[Dict[str, Any]] = []
    for key in ROW_LISTS:
        rows = out.get(key)
        if not isinstance(rows, list):
            continue
        if wanted:
            rows = [r for r in rows if str(r.get("scope") or "global").lower() in {wanted, "global"}]
        rows = [{**r, "area_qualifier": area_qualifier(r.get("scope"))} for r in rows]
        out[key] = rows
        all_rows.extend(rows)
    out["areas"] = sorted({str(r.get("scope") or "global") for r in all_rows})
    if wanted:
        out["area"] = wanted
        out["area_ambiguity"] = False
        out["area_note"] = f"Rows are limited to area '{wanted}' plus 'global'. State the area when you cite them."
        return out
    ambiguous = detect_ambiguous_subjects(all_rows)
    out["area_ambiguity"] = bool(ambiguous)
    if ambiguous:
        out["ambiguous_classes"] = [{"class": s, "areas": a} for s, a in ambiguous[:20]]
        out["area_note"] = (
            "No area was given and the same class is configured in several areas. All areas are returned; none was chosen. "
            "Do not describe a row as global behaviour: state its (area=<scope>) qualifier, or ask which area is meant "
            "(call graph again with area='frontend', 'adminhtml', ...)."
        )
    elif out["areas"] and out["areas"] != ["global"]:
        out["area_note"] = "Each row carries its area qualifier; state it when you cite the row."
    return out
