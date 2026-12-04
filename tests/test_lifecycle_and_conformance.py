from __future__ import annotations

"""Lifecycle tables (events, tasks, trace links, lessons) and the Conformance Runner, on a throwaway PostgreSQL."""

import json
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

from src.frameworks import pack as pk
from src.frameworks.registry import FrameworkSeed, pack_dir
from src.frameworks.snapshots import SnapshotStore
from src.ingestion import php_analyzer as pa
from tests.magento_fixture import build_fixture
from tests.test_framework_pack import PAGE_HTML, PAGE_URL, RULE_QUOTE, fake_fetcher


def rows(url: str, sql: str, *params):
    with psycopg.connect(url, row_factory=dict_row) as conn:
        return conn.execute(sql, params).fetchall()


# ---------------------------------------------------------------------------
# suspect links and marker-tested requirements
# ---------------------------------------------------------------------------
def _git_repo(path: Path, files: dict) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        f = path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    for cmd in (["init"], ["config", "user.email", "t@t"], ["config", "user.name", "t"], ["add", "."], ["commit", "-m", "x"]):
        subprocess.run(["git", *cmd], cwd=path, capture_output=True, check=True)
    return path


BRD = "# 1 Payment\nREQ-PAY-001 The system shall support idempotent card charges with a 15 second timeout.\n"
CODE = {
    "src/pay.py": "def charge(amount, key):\n    return {'amount': amount, 'key': key}\n",
    "tests/test_pay.py": "# covers REQ-PAY-001\nfrom src.pay import charge\n\ndef test_charge():\n    assert charge(1, 'k')['key'] == 'k'\n",
}


def test_marker_makes_a_requirement_tested_and_a_change_makes_the_link_suspect(kb_env, tmp_path):
    from src.ingestion.lifecycle import confirm_link
    from src.ingestion.pipeline import ingest_brd, ingest_repository

    project = f"life_{uuid.uuid4().hex[:8]}"
    repo = _git_repo(tmp_path / "repo", CODE)
    ingest_repository(project, str(repo), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    brd = tmp_path / "brd.md"
    brd.write_text(BRD, encoding="utf-8")
    stats = ingest_brd(project, brd, "v1", skip_embeddings=True, settings=kb_env)
    assert stats["requirements_extracted"] >= 1

    url = kb_env.database_url
    link = rows(url, "SELECT * FROM trace_links WHERE project_id = %s AND link_type = 'verified_by' AND origin = 'marker'", project)
    assert len(link) == 1 and link[0]["src_key"] == "REQ-PAY-001" and link[0]["dst_key"] == "tests/test_pay.py"
    assert link[0]["status"] == "active" and link[0]["src_hash"] and link[0]["dst_hash"]
    assert rows(url, "SELECT status FROM requirements WHERE project_id = %s AND req_uid = 'REQ-PAY-001'", project)[0]["status"] == "tested"
    assert rows(url, "SELECT count(*) AS n FROM events WHERE project_id = %s AND event_type IN ('repo_ingested', 'brd_ingested')", project)[0]["n"] == 2

    # a comment-only edit does NOT make the link suspect ...
    (repo / "tests/test_pay.py").write_text(CODE["tests/test_pay.py"] + "\n# a note added later\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-am", "comment"], cwd=repo, capture_output=True, check=True)
    ingest_repository(project, str(repo), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    assert rows(url, "SELECT status FROM trace_links WHERE project_id = %s AND origin = 'marker'", project)[0]["status"] == "active"

    # ... but a change to the code does: the link is suspect and the requirement is no longer 'tested'
    (repo / "tests/test_pay.py").write_text(CODE["tests/test_pay.py"].replace("== 'k'", "== 'z'"), encoding="utf-8")
    subprocess.run(["git", "commit", "-am", "edit"], cwd=repo, capture_output=True, check=True)
    ingest_repository(project, str(repo), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    after = rows(url, "SELECT status FROM trace_links WHERE project_id = %s AND link_type = 'verified_by' AND origin = 'marker'", project)
    assert after[0]["status"] == "suspect"
    assert rows(url, "SELECT status FROM requirements WHERE project_id = %s AND req_uid = 'REQ-PAY-001'", project)[0]["status"] == "suspect"
    assert rows(url, "SELECT count(*) AS n FROM events WHERE project_id = %s AND event_type = 'link_suspect'", project)[0]["n"] >= 1

    # a person confirms the link: fingerprints are renewed and the requirement is tested again after the next refresh
    from src.db.repository import KnowledgeRepository
    from src.ingestion.lifecycle import refresh_suspect_links

    link_id = rows(url, "SELECT link_id FROM trace_links WHERE project_id = %s AND origin = 'marker'", project)[0]["link_id"]
    with KnowledgeRepository(url).connect() as conn:
        with pytest.raises(ValueError):
            confirm_link(conn, project, link_id, " ")
        assert confirm_link(conn, project, link_id, "Asha")["status"] == "active"
        refresh_suspect_links(conn, project)
    assert rows(url, "SELECT status FROM requirements WHERE project_id = %s AND req_uid = 'REQ-PAY-001'", project)[0]["status"] == "tested"


def test_a_requirement_named_only_in_prose_is_not_tested(kb_env, tmp_path):
    from src.ingestion.pipeline import ingest_brd, ingest_repository

    project = f"life_{uuid.uuid4().hex[:8]}"
    repo = _git_repo(tmp_path / "repo", {"src/pay.py": "# REQ-PAY-001 implemented here\ndef charge():\n    return 1\n", "README.md": "REQ-PAY-001 is done\n"})
    ingest_repository(project, str(repo), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    brd = tmp_path / "brd.md"
    brd.write_text(BRD, encoding="utf-8")
    ingest_brd(project, brd, "v1", skip_embeddings=True, settings=kb_env)
    assert rows(kb_env.database_url, "SELECT status FROM requirements WHERE project_id = %s AND req_uid = 'REQ-PAY-001'", project)[0]["status"] != "tested"
    assert rows(kb_env.database_url, "SELECT count(*) AS n FROM trace_links WHERE project_id = %s AND origin = 'marker'", project)[0]["n"] == 0


def test_task_and_lesson_are_mirrored_into_the_tables(kb_env, tmp_path):
    from src.ingestion.living_memory import record_lesson, record_task
    from src.ingestion.pipeline import ingest_repository

    project = f"life_{uuid.uuid4().hex[:8]}"
    repo = _git_repo(tmp_path / "repo", CODE)
    ingest_repository(project, str(repo), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    url = kb_env.database_url

    t = record_task(project, "task-7", "Idempotent charges", status="in_progress", req_ids=["REQ-PAY-001"], commit_sha="abc1234", settings=kb_env)
    assert t["database"]["links"] == 2
    task = rows(url, "SELECT * FROM tasks WHERE project_id = %s", project)[0]
    assert task["task_id"] == "TASK-7" and task["requirement_ids"] == ["REQ-PAY-001"]
    kinds = {r["link_type"] for r in rows(url, "SELECT link_type FROM trace_links WHERE project_id = %s AND src_kind = 'task'", project)}
    assert kinds == {"implements", "delivered_in"}

    good = dict(symptom="Duplicate charge", root_cause="Missing idempotency key check on retry", fix="Unique key on charge",
                evidence_span="src/pay.py:2@abc1234", test_ref="tests/test_pay.py::test_charge", verified_by_test=True)
    # Phase 5A item 5 (deliberate change): one verified run is a candidate; a 2nd independent run (new run id, other day) admits it
    first = record_lesson(project, "payments", settings=kb_env, run_id="run-a", observed_at="2026-01-01T09:00:00+00:00", **good)
    assert first["status"] == "candidate" and first["confirmation_count"] == 1
    assert rows(url, "SELECT status, confirmations FROM lessons WHERE project_id = %s", project)[0]["status"] == "candidate"
    again = record_lesson(project, "payments", settings=kb_env, run_id="run-b", observed_at="2026-01-02T09:00:00+00:00", **good)
    assert again["status"] == "admitted" and again["confirmation_count"] == 2
    lesson = rows(url, "SELECT * FROM lessons WHERE project_id = %s", project)
    assert len(lesson) == 1 and lesson[0]["status"] == "admitted" and lesson[0]["confirmations"] == 2 and lesson[0]["origin"] == "fix_confirmed"

    weak = record_lesson(project, "payments", symptom="Refund failed", root_cause="Probably a race in the refund handler", fix="", settings=kb_env)
    assert weak["status"] == "candidate"
    assert {r["status"] for r in rows(url, "SELECT status FROM lessons WHERE project_id = %s", project)} == {"admitted", "candidate"}
    types = {r["event_type"] for r in rows(url, "SELECT event_type FROM events WHERE project_id = %s", project)}
    assert {"task_recorded", "lesson_admitted", "lesson_candidate"} <= types


# ---------------------------------------------------------------------------
# Conformance Runner
# ---------------------------------------------------------------------------
pytestmark_php = pytest.mark.skipif(not pa.available(), reason="tree-sitter-php is not installed")

PY = sys.executable
LINT_OUTPUT = {"files": {"app/code/Acme/Catalog/Model/ProductRepository.php": {"messages": [{"line": 3, "message": "Bad name", "source": "Magento2.Naming"}]}}}


def _rules():
    def rule(rid, check, quote=RULE_QUOTE):
        return {"id": rid, "topic": "customization", "text": f"rule {rid}", "severity": "error", "applies_to": "2.4", "source_url": PAGE_URL,
                "quote": quote, "check": check}

    return [
        rule("magento2-regex-001", {"kind": "regex", "pattern": r"class\s+SaveObserver", "paths": ["*.php"]}),
        rule("magento2-graph-001", {"kind": "graph_query", "edge_kind": "plugin_before", "scope": "global"}),
        rule("magento2-clean-001", {"kind": "regex", "pattern": r"ObjectManager::getInstance", "paths": ["*.php"]}),
        rule("magento2-lint-001", {"kind": "linter", "command": [PY, "-c", f"import json; print(json.dumps({LINT_OUTPUT!r}))"], "format": "phpcs-json"}),
        rule("magento2-notallowed-001", {"kind": "linter", "command": ["rm", "-rf", "x"], "format": "lines"}),
        rule("magento2-manual-001", {"kind": "manual"}),
        rule("magento2-unapproved-001", {"kind": "regex", "pattern": r"class", "paths": ["*.php"]}),
        rule("magento2-unverified-001", {"kind": "regex", "pattern": r"class"}, quote="this sentence is not on the page"),
    ]


@pytestmark_php
def test_conformance_runner_checks_only_approved_verified_rules_and_cites_project_spans(kb_env, tmp_path, monkeypatch):
    from src.frameworks import checks
    from src.frameworks.conformance import run_conformance

    monkeypatch.setattr(checks, "DEFAULT_LINTERS", set(checks.DEFAULT_LINTERS) | {PY})  # this test's "linter" is the Python interpreter
    from src.ingestion.pipeline import ingest_repository
    from src.retrieval.tools import query_facts

    shop = build_fixture(tmp_path / "shop")
    project = f"mg_{uuid.uuid4().hex[:8]}"
    ingest_repository(project, str(shop), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)

    seed = FrameworkSeed("magento2", "Magento 2", ["https://developer.adobe.com/commerce/php/development/"], ["developer.adobe.com"])
    store = SnapshotStore(kb_env.resolved_data_dir / "pages", seed, fetcher=fake_fetcher({PAGE_URL: PAGE_HTML}))
    store.fetch(PAGE_URL)
    draft, _ = pk.parse_draft(json.dumps({"rules": _rules(), "articles": [], "wiring": [], "glossary": [], "oracles": []}))
    pdir = pack_dir("magento2", "2.4", kb_env)
    pk.write_pack(pdir, "magento2", "2.4", draft, pk.verify_draft(draft, store), store)
    for rid in ("magento2-regex-001", "magento2-graph-001", "magento2-clean-001", "magento2-lint-001", "magento2-notallowed-001", "magento2-manual-001"):
        pk.approve_rule(pdir, rid, "Asha")
    with pytest.raises(ValueError):
        pk.approve_rule(pdir, "magento2-unverified-001", "Asha")

    res = run_conformance(project, kb_env, run_linters=True, allowed_linters={PY})
    assert res["status"] == "ok" and res["active_rules"] == 6  # the unapproved and the unverified rule never run
    status = {r["rule_id"]: r for r in res["rules"]} if "rules" in res else None
    assert not [r for r in res["rules"] if r["status"] == "error"], [(r["rule_id"], r.get("note")) for r in res["rules"] if r["status"] == "error"]
    assert res["rules_checked"] == 6 and res["rules_by_status"] == {"failed": 3, "passed": 1, "manual": 2}  # the `rm` linter is dropped when the pack is verified

    found = query_facts(project, "conformance")
    by_rule = {}
    for f in found["conformance"]:
        by_rule.setdefault(f["subject_key"], []).append(f)
    assert set(by_rule) == {"magento2-regex-001", "magento2-graph-001", "magento2-lint-001"}
    regex = by_rule["magento2-regex-001"][0]
    assert regex["evidence_span"].startswith("app/code/Acme/Catalog/Observer/SaveObserver.php:") and "@" in regex["evidence_span"]
    assert regex["object_value"]["rule_source"] == PAGE_URL and regex["confidence_tag"] == "EXTRACTED"
    graph = by_rule["magento2-graph-001"][0]
    assert graph["evidence_span"].endswith(tuple("0123456789abcdef")) and "di.xml" in graph["evidence_span"]
    assert by_rule["magento2-lint-001"][0]["evidence_span"].startswith("app/code/Acme/Catalog/Model/ProductRepository.php:3")

    page = (kb_env.wiki_dir / project / "customizations/conformance.md").read_text(encoding="utf-8")
    assert "magento2-regex-001" in page and "manual" in page and "manual" in page and PAGE_URL in page

    # running again replaces the findings instead of piling them up
    again = run_conformance(project, kb_env, run_linters=True, allowed_linters={PY})
    assert query_facts(project, "conformance")["count"] == found["count"] and again["findings"] == res["findings"]


@pytestmark_php
def test_conformance_without_framework_or_rules_is_a_clear_no_op(kb_env, tmp_path):
    from src.frameworks.conformance import run_conformance
    from src.ingestion.pipeline import ingest_repository

    project = f"plain_{uuid.uuid4().hex[:6]}"
    repo = _git_repo(tmp_path / "plain", {"README.md": "hello\n"})
    ingest_repository(project, str(repo), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    assert run_conformance(project, kb_env)["status"] == "no_framework_detected"

    shop = build_fixture(tmp_path / "shop")
    mg = f"mg_{uuid.uuid4().hex[:8]}"
    stats = ingest_repository(mg, str(shop), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    assert stats["conformance"]["rules_checked"] == 0  # a pack with no approved rules checks nothing, and the ingest still succeeds
