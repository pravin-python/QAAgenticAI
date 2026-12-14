from __future__ import annotations

"""What the executor knows about the UI map besides the case: which UI target a step or check acts on, by its locator. Pure
data, no model and no browser. (Who is at fault for a failed check is decided from the executor's saved evidence by
`mcp_evidence`; this module only narrows a failure to the requirements of the target it concerned, see
`execute_stage.failed_requirements`.)
"""

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


def locator_key(code: Any) -> str:
    """`page.locator('#x').first()` and `locator('#x')` are the same element."""
    s = re.sub(r"\s+", "", str(code or ""))
    s = s[5:] if s.startswith("page.") else s
    return re.sub(r"\.first\(\)$", "", s)


@dataclass
class RunContext:
    """What the executor knows besides the case: the UI map targets with what the live probe saw."""

    targets: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    by_locator: Dict[str, str] = field(default_factory=dict)
    shared: Dict[str, List[str]] = field(default_factory=dict)  # locator key -> ids of targets that share it (> 1)

    @classmethod
    def from_ui_map(cls, ui_map: Any) -> "RunContext":
        raw = ui_map.get("targets") if isinstance(ui_map, dict) else getattr(ui_map, "targets", None)
        out = cls()
        for t in raw or []:
            d = t if isinstance(t, dict) else t.model_dump()
            if not d.get("id"):
                continue
            out.targets[d["id"]] = d
            if d.get("locator"):
                k = locator_key(d["locator"])
                out.by_locator.setdefault(k, d["id"])
                out.shared.setdefault(k, []).append(d["id"])
        out.shared = {k: v for k, v in out.shared.items() if len(v) > 1}
        return out

    def target_of(self, ref: Any, locator: Any = None) -> Optional[Dict[str, Any]]:
        """The UI target a case step / assertion acts on. Target ids are renumbered on every explore, so an id only counts
        when that target still has the locator the case was designed with; the locator decides otherwise."""
        if locator:
            tid = self.by_locator.get(locator_key(locator))
            if tid:
                return self.targets[tid]
            t = self.targets.get(str(ref)) if ref else None
            if t is not None and locator_key(locator) in {locator_key(x) for x in [t.get("locator"), *(t.get("alternatives") or [])] if x}:
                return t
            return None  # the map changed since the case was designed: no evidence from it
        if ref and str(ref) in self.targets:
            return self.targets[str(ref)]
        tid = self.by_locator.get(locator_key(ref)) if ref else None
        return self.targets[tid] if tid else None
