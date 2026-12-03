from __future__ import annotations

"""
Magento Functional Testing Framework (MFTF) files: `Test/Mftf/{Test,ActionGroup,Page,Section,Data,Suite,Metadata}/*.xml`.

These are the QA side of a Magento project, and the deterministic link from a requirement to a test is the
`<testCaseId value="..."/>` annotation of a `<test>`. This extractor turns them into graph nodes and edges:

  mg_mftf_test         props: testCaseId, title, stories, features, severity, groups, skipped, module
    --opens_page-->        mg_mftf_page      (`{{PageName.url}}` references; a literal url stays a property)
    --uses_action_group--> mg_mftf_action_group
    --uses_section-->      mg_mftf_section   (`{{SectionName.element}}` references)
    --uses_data-->         mg_mftf_data      (`createData entity=` and `{{EntityName.field}}`)
    --tests_module-->      mg_module         (module that owns the Test/Mftf folder)
  mg_mftf_page --of_module--> mg_module, page area/url as properties; sections list their elements and selectors.

Each test also becomes a `test_case` fact keyed by its testCaseId, so `query_facts` can list them, and `lifecycle`
links a requirement to the test when the requirement text names that id.
"""

import re
from typing import Any, Dict, List, Optional

from src.ingestion.wiring_common import WiringContext, elements, local, parse_xml

MFTF_DIR = re.compile(
    r"(^|/)Test/Mftf/(?P<kind>Test|ActionGroup|Page|Section|Data|Suite|Metadata)/(?P<file>[^/]+\.xml)$"
    r"|^dev/tests/acceptance/.*?/(?P<akind>Test|ActionGroup|Page|Section|Data|Suite|Metadata)/(?P<afile>[^/]+\.xml)$"
)
REF = re.compile(r"\{\{\s*([A-Za-z0-9_]+)(?:\.([A-Za-z0-9_]+))?")
ACTION_ATTRS = ("url", "selector", "userInput", "parameterArray", "value", "entity", "ref", "stepKey", "dataType")


def _module_of(ctx: WiringContext, rel: str) -> Optional[str]:
    return ctx.module_for_path(rel)


def _refs(value: Optional[str]) -> List[tuple]:
    return REF.findall(value or "")


def _annotations(test: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {"features": [], "stories": [], "groups": [], "skipped": False}
    for ann in (e for e in elements(test) if local(e) == "annotations"):
        for a in elements(ann):
            name, value = local(a), a.get("value")
            if name in {"features", "stories", "group"} and value:
                out["features" if name == "features" else "stories" if name == "stories" else "groups"].append(value)
            elif name in {"testCaseId", "title", "description", "severity"} and value is not None:
                out[name] = value
            elif name == "skip":
                out["skipped"] = True
    return out


def _walk_actions(ctx: WiringContext, owner: str, el: Any, rel: str, scope: str = "mftf") -> None:
    for node in el.iter():
        if not isinstance(node.tag, str):
            continue
        tag = local(node)
        line = getattr(node, "sourceline", 1)
        if tag == "actionGroup" and node.get("ref"):
            tid = ctx.node(f"mg:mftf:action_group:{node.get('ref')}", "mg_mftf_action_group", node.get("ref"))
            ctx.edge(owner, tid, "uses_action_group", scope, "EXTRACTED", rel, line)
        if tag == "createData" and node.get("entity"):
            did = ctx.node(f"mg:mftf:data:{node.get('entity')}", "mg_mftf_data", node.get("entity"))
            ctx.edge(owner, did, "uses_data", scope, "EXTRACTED", rel, line)
        for attr in ACTION_ATTRS:
            for name, member in _refs(node.get(attr)):
                if attr == "url" and member in {"url", ""}:
                    pid = ctx.node(f"mg:mftf:page:{name}", "mg_mftf_page", name)
                    ctx.edge(owner, pid, "opens_page", scope, "EXTRACTED", rel, line)
                elif attr == "selector":
                    sid = ctx.node(f"mg:mftf:section:{name}", "mg_mftf_section", name)
                    ctx.edge(owner, sid, "uses_section", scope, "EXTRACTED", rel, line, element=member or None)
                elif attr in {"userInput", "parameterArray", "value"}:
                    did = ctx.node(f"mg:mftf:data:{name}", "mg_mftf_data", name)
                    ctx.edge(owner, did, "uses_data", scope, "EXTRACTED", rel, line, field=member or None)
        if tag == "amOnPage" and node.get("url") and not _refs(node.get("url")):
            ctx.nodes[owner]["properties"].setdefault("literal_urls", [])  # a literal url is kept as a property of the test
            if node.get("url") not in ctx.nodes[owner]["properties"]["literal_urls"]:
                ctx.nodes[owner]["properties"]["literal_urls"].append(node.get("url"))


def extract_mftf(ctx: WiringContext) -> None:
    for rel in ctx.files:
        m = MFTF_DIR.search(rel)
        if not m:
            continue
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            ctx.note("xml_parse_error", rel, 1, "MFTF file could not be parsed")
            continue
        module = _module_of(ctx, rel)
        kind = m.group("kind") or m.group("akind")
        for el in elements(root):
            name, line = el.get("name"), getattr(el, "sourceline", 1)
            if not name:
                continue
            if kind == "Test" and local(el) == "test":
                ann = _annotations(el)
                tid = ctx.node(f"mg:mftf:test:{name}", "mg_mftf_test", name, rel, line, module=module, testCaseId=ann.get("testCaseId"), title=ann.get("title"),
                               stories=ann["stories"], features=ann["features"], severity=ann.get("severity"), groups=ann["groups"], skipped=ann["skipped"])
                if module:
                    ctx.node(f"mg:module:{module}", "mg_module", module)
                    ctx.edge(tid, f"mg:module:{module}", "tests_module", "mftf", "EXTRACTED", rel, line)
                _walk_actions(ctx, tid, el, rel)
                if ann.get("testCaseId"):
                    ctx.facts.append({
                        "fact_id": "fact_mftf_" + re.sub(r"[^a-zA-Z0-9]", "", f"{ann['testCaseId']}{name}")[:24], "fact_type": "test_case", "subject_key": ann["testCaseId"],
                        "predicate": "mftf_test", "object_value": {"test": name, "title": ann.get("title"), "stories": ann["stories"], "severity": ann.get("severity"), "module": module},
                        "evidence_unit_id": None, "evidence_span": ctx.span(rel, line), "confidence_tag": "EXTRACTED", "scope": "mftf",
                    })
                else:
                    ctx.note("mftf_test_without_testcaseid", rel, line, f"MFTF test {name} has no <testCaseId>, so it cannot be traced to a requirement by id")
            elif kind == "Page" and local(el) == "page":
                pid = ctx.node(f"mg:mftf:page:{name}", "mg_mftf_page", name, rel, line, url=el.get("url"), area=el.get("area"), module_attr=el.get("module"))
                if module:
                    ctx.edge(pid, f"mg:module:{module}", "of_module", "mftf", "EXTRACTED", rel, line)
                for sec in (e for e in elements(el) if local(e) == "section" and e.get("name")):
                    sid = ctx.node(f"mg:mftf:section:{sec.get('name')}", "mg_mftf_section", sec.get("name"))
                    ctx.edge(pid, sid, "uses_section", "mftf", "EXTRACTED", rel, getattr(sec, "sourceline", line))
            elif kind == "Section" and local(el) == "section":
                elems = {e.get("name"): e.get("selector") for e in elements(el) if local(e) == "element" and e.get("name")}
                ctx.node(f"mg:mftf:section:{name}", "mg_mftf_section", name, rel, line, elements=elems)
            elif kind == "ActionGroup" and local(el) == "actionGroup":
                gid = ctx.node(f"mg:mftf:action_group:{name}", "mg_mftf_action_group", name, rel, line, module=module)
                _walk_actions(ctx, gid, el, rel)
            elif kind == "Data" and local(el) == "entity":
                ctx.node(f"mg:mftf:data:{name}", "mg_mftf_data", name, rel, line, entity_type=el.get("type"))
            elif kind == "Suite" and local(el) == "suite":
                ctx.node(f"mg:mftf:suite:{name}", "mg_mftf_suite", name, rel, line)
