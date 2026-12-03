from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Dict, List, Set


@dataclass
class ImpactReport:
    """Deterministic diff output produced by Agent 6 (Sync & Impact)."""

    added_nodes: List[str] = field(default_factory=list)
    removed_nodes: List[str] = field(default_factory=list)
    modified_body_nodes: List[str] = field(default_factory=list)
    modified_caller_nodes: List[str] = field(default_factory=list)
    blast_radius_nodes: List[str] = field(default_factory=list)
    impacted_communities: Set[str] = field(default_factory=set)
    unchanged_communities: Set[str] = field(default_factory=set)

    @property
    def has_changes(self) -> bool:
        return bool(
            self.added_nodes
            or self.removed_nodes
            or self.modified_body_nodes
            or self.modified_caller_nodes
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "has_changes": self.has_changes,
            "added_nodes": len(self.added_nodes),
            "removed_nodes": len(self.removed_nodes),
            "modified_body_nodes": len(self.modified_body_nodes),
            "modified_caller_nodes": len(self.modified_caller_nodes),
            "blast_radius_nodes": len(self.blast_radius_nodes),
            "impacted_communities": sorted(self.impacted_communities),
            "unchanged_communities": sorted(self.unchanged_communities),
        }


def compute_sync_impact(
    prev_nodes: List[Dict[str, Any]],
    prev_edges: List[Dict[str, Any]],
    new_nodes: List[Dict[str, Any]],
    new_edges: List[Dict[str, Any]],
    max_reverse_hops: int = 2,
) -> ImpactReport:
    """
    Agent 6 (Sync & Impact) deterministic hash-diff & reverse-dependency analyzer.

    Compares `body_sha256` and `callers_sha256` between the previous active snapshot
    and the incoming analysis, traverses incoming `kg_edges` up to `max_reverse_hops`,
    and returns the minimal set of communities that require wiki recompilation.
    """
    report = ImpactReport()
    prev_map = {n["node_id"]: n for n in prev_nodes}
    new_map = {n["node_id"]: n for n in new_nodes}

    all_new_comms: Set[str] = {
        n["community_id"] for n in new_nodes if n.get("community_id")
    }

    # First-time ingest: every community is impacted
    if not prev_map:
        report.added_nodes = sorted(new_map.keys())
        report.impacted_communities = set(all_new_comms)
        return report

    changed_ids: Set[str] = set()
    for nid, n_new in new_map.items():
        n_old = prev_map.get(nid)
        if n_old is None:
            report.added_nodes.append(nid)
            changed_ids.add(nid)
            continue
        if (n_old.get("body_sha256") or "") != (n_new.get("body_sha256") or ""):
            report.modified_body_nodes.append(nid)
            changed_ids.add(nid)
        elif (n_old.get("callers_sha256") or "") != (n_new.get("callers_sha256") or ""):
            report.modified_caller_nodes.append(nid)
            changed_ids.add(nid)

    for nid in prev_map:
        if nid not in new_map:
            report.removed_nodes.append(nid)
            changed_ids.add(nid)

    # Reverse adjacency map (callee -> callers) across both old and new graphs
    reverse_adj: Dict[str, Set[str]] = defaultdict(set)
    for edge in list(prev_edges) + list(new_edges):
        src = edge.get("src_node_id")
        dst = edge.get("dst_node_id")
        if src and dst:
            reverse_adj[dst].add(src)

    # BFS reverse blast-radius traversal
    visited: Set[str] = set(changed_ids)
    queue: deque = deque((nid, 0) for nid in changed_ids)
    while queue:
        curr, depth = queue.popleft()
        if depth >= max_reverse_hops:
            continue
        for caller in reverse_adj.get(curr, ()):
            if caller not in visited:
                visited.add(caller)
                queue.append((caller, depth + 1))

    report.blast_radius_nodes = sorted(visited - changed_ids)

    impacted: Set[str] = set()
    for nid in visited:
        n_new = new_map.get(nid)
        if n_new and n_new.get("community_id"):
            impacted.add(n_new["community_id"])
        n_old = prev_map.get(nid)
        if n_old and n_old.get("community_id") and n_old["community_id"] in all_new_comms:
            impacted.add(n_old["community_id"])

    report.impacted_communities = impacted
    report.unchanged_communities = all_new_comms - impacted
    return report
