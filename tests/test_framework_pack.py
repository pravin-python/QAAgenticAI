from __future__ import annotations

"""Framework pack: registry, snapshot store, verifier gate, approval, and the ADK research pipeline (scripted model)."""

import json
import uuid
from pathlib import Path

import pytest

from src.frameworks import pack as pk
from src.frameworks.registry import FrameworkSeed, major_minor, pack_id
from src.frameworks.snapshots import SnapshotError, SnapshotStore, html_to_text, normalize_for_match, urls_in

PAGE_URL = "https://developer.adobe.com/commerce/php/development/components/plugins/"
PAGE_HTML = """<html><head><title>Plugins (Interceptors)</title></head><body><nav>menu junk</nav>
<h1>Plugins</h1><p>A plugin is a class that modifies the behavior of a public class or method by intercepting a function call.</p>
<p>Plugins cannot be used on final methods, final classes, or static methods.</p>
<pre>&lt;plugin name="x" type="Acme\\Plugin" sortOrder="10"/&gt;</pre>
<a href="/commerce/php/development/components/events-and-observers/">Events</a><a href="https://evil.example.com/x">bad</a>
<script>alert(1)</script></body></html>"""
RULE_QUOTE = "Plugins cannot be used on final methods, final classes, or static methods."

SEED = FrameworkSeed("magento2", "Magento 2", ["https://developer.adobe.com/commerce/php/development/"], ["developer.adobe.com"])


def fake_fetcher(pages):
    def fetch(url):
        if url in pages:
            return url, 200, "text/html", pages[url]
        return url, 404, "text/html", ""

    return fetch


@pytest.fixture()
def store(tmp_path: Path) -> SnapshotStore:
    return SnapshotStore(tmp_path / "pages", SEED, fetcher=fake_fetcher({PAGE_URL: PAGE_HTML}))


# --- registry ---------------------------------------------------------------
def test_versions_and_pack_ids():
    assert major_minor("2.4.7-p3") == "2.4" and major_minor("11.x") == "11" and major_minor(None) == "latest"
    assert pack_id("magento2", "2.4.7") == "_fw_magento2_2_4"
    assert pack_id("spring-boot", "3.2.1") == "_fw_spring_boot_3_2"


# --- snapshot store -----------------------------------------------------------
def test_html_is_reduced_to_text_and_links_are_filtered(store):
    text, title, _ = html_to_text(PAGE_HTML)
    assert title == "Plugins (Interceptors)" and "menu junk" not in text and "alert" not in text and "# Plugins" in text
    snap, links = store.fetch(PAGE_URL)
    assert snap.sha256 and snap.source_id.startswith("src_fw_")
    assert links == ["https://developer.adobe.com/commerce/php/development/components/events-and-observers/"]  # evil.example.com dropped
    again, _ = store.fetch(PAGE_URL)
    assert again.sha256 == snap.sha256 and len(store.snapshots()) == 1


@pytest.mark.parametrize(
    "url",
    ["http://developer.adobe.com/x", "https://evil.example.com/x", "https://127.0.0.1/x", "https://localhost/x", "https://developer.adobe.com.evil.com/x", "file:///etc/passwd"],
)
def test_urls_outside_the_allowlist_are_refused(store, url):
    assert not store.allowed(url)
    with pytest.raises(SnapshotError):
        store.fetch(url)


def test_redirect_outside_allowlist_is_refused(tmp_path):
    s = SnapshotStore(tmp_path / "p", SEED, fetcher=lambda u: ("https://evil.example.com/x", 200, "text/html", "<p>hi</p>"))
    with pytest.raises(SnapshotError):
        s.fetch(PAGE_URL)


def test_http_errors_and_binary_content_are_refused(tmp_path):
    s = SnapshotStore(tmp_path / "p", SEED, fetcher=lambda u: (u, 404, "text/html", ""))
    with pytest.raises(SnapshotError):
        s.fetch(PAGE_URL)
    s = SnapshotStore(tmp_path / "q", SEED, fetcher=lambda u: (u, 200, "application/pdf", "x"))
    with pytest.raises(SnapshotError):
        s.fetch(PAGE_URL)


def test_quote_matching_ignores_whitespace_and_case_only(store):
    store.fetch(PAGE_URL)
    assert store.contains_quote(PAGE_URL, "plugins   cannot be used on FINAL methods, final classes, or static methods.")
    assert not store.contains_quote(PAGE_URL, "Plugins can be used on final methods.")
    assert not store.contains_quote(PAGE_URL, "")
    assert not store.contains_quote("https://developer.adobe.com/other", RULE_QUOTE)
    assert normalize_for_match(" A\n b ") == "a b"
    assert urls_in("see (https://a.com/x#frag). and https://b.com/y,") == ["https://a.com/x", "https://b.com/y"]


# --- draft parsing and verifier ---------------------------------------------------
def _draft_json(**over):
    d = {
        "articles": [{"path": "customization/plugins.md", "title": "Plugins", "body": "Use plugins.", "evidence": [{"url": PAGE_URL, "quote": RULE_QUOTE}]}],
        "rules": [{"id": "magento2-cust-001", "topic": "customization", "text": "Do not plug final methods", "severity": "error", "applies_to": "2.4", "source_url": PAGE_URL, "quote": RULE_QUOTE, "status": "approved", "approved_by": "model"}],
        "wiring": [{"file_pattern": "etc/di.xml", "purpose": "plugins", "source_url": PAGE_URL, "quote": "sortOrder=\"10\""}],
        "glossary": [], "oracles": [],
    }
    d.update(over)
    return d


def test_parse_draft_survives_fences_prose_and_one_bad_item():
    raw = "Here you go:\n```json\n" + json.dumps(_draft_json(rules=[{"id": "r1"}, _draft_json()["rules"][0]])) + "\n```\nthanks"
    draft, errors = pk.parse_draft(raw)
    assert len(draft.rules) == 1 and len(draft.articles) == 1 and any(e.startswith("rules[0]") for e in errors)
    assert pk.parse_draft("no json here")[1] == ["synthesizer output contained no JSON object"]


def test_verifier_checks_quotes_and_never_lets_a_draft_arrive_approved(store):
    store.fetch(PAGE_URL)
    draft, _ = pk.parse_draft(json.dumps(_draft_json()))
    report = pk.verify_draft(draft, store)
    assert report.ok, report.errors
    rule = draft.rules[0]
    assert rule.verified and rule.status == "proposed" and rule.approved_by is None
    assert draft.articles[0].verified and draft.wiring[0].verified


def test_fabricated_quote_and_unsafe_path_are_caught(store):
    store.fetch(PAGE_URL)
    bad = _draft_json()
    bad["rules"][0]["quote"] = "Plugins are always safe on final methods."
    bad["articles"][0]["path"] = "../../etc/passwd.md"
    draft, _ = pk.parse_draft(json.dumps(bad))
    report = pk.verify_draft(draft, store)
    assert not report.ok and not draft.rules[0].verified and not draft.articles[0].verified
    assert any("path is not allowed" in e for e in report.errors) and any("quote not found" in e for e in report.errors)


def test_pack_files_status_approval_and_reuse(store, tmp_path):
    store.fetch(PAGE_URL)
    draft, _ = pk.parse_draft(json.dumps(_draft_json()))
    report = pk.verify_draft(draft, store)
    pdir = tmp_path / "pack"
    pk.write_pack(pdir, "magento2", "2.4", draft, report, store)
    for f in ("PACK.md", "rules.yaml", "wiring_spec.yaml", "glossary.yaml", "oracles.md", "customization/plugins.md", "sources/001.md"):
        assert (pdir / f).exists(), f
    assert pk.pack_meta(pdir)["status"] == "verified" and pk.pack_is_usable(pdir)
    assert pk.active_rules(pdir) == []  # nothing is active before a person approves

    with pytest.raises(ValueError):
        pk.approve_rule(pdir, "magento2-cust-001", "  ")
    approved = pk.approve_rule(pdir, "magento2-cust-001", "Asha")
    assert approved["status"] == "approved" and [r["id"] for r in pk.active_rules(pdir)] == ["magento2-cust-001"]

    # rebuilding with an unchanged rule keeps the human decision
    draft2, _ = pk.parse_draft(json.dumps(_draft_json()))
    pk.write_pack(pdir, "magento2", "2.4", draft2, pk.verify_draft(draft2, store), store)
    assert [r["id"] for r in pk.active_rules(pdir)] == ["magento2-cust-001"]
    # a changed rule loses it
    changed = _draft_json()
    changed["rules"][0]["text"] = "Different rule text"
    draft3, _ = pk.parse_draft(json.dumps(changed))
    pk.write_pack(pdir, "magento2", "2.4", draft3, pk.verify_draft(draft3, store), store)
    assert pk.active_rules(pdir) == []
    with pytest.raises(KeyError):
        pk.approve_rule(pdir, "nope", "Asha")


def test_unverified_rule_cannot_be_approved_and_unverified_pack_is_not_reused(store, tmp_path):
    store.fetch(PAGE_URL)
    bad = _draft_json()
    bad["rules"][0]["quote"] = "made up sentence"
    bad["wiring"][0]["quote"] = "also made up"
    bad["articles"][0]["evidence"] = [{"url": PAGE_URL, "quote": "paraphrased, not verbatim"}]
    draft, _ = pk.parse_draft(json.dumps(bad))
    report = pk.verify_draft(draft, store)
    pdir = tmp_path / "pack"
    pk.write_pack(pdir, "magento2", "2.4", draft, report, store)
    assert pk.pack_meta(pdir)["status"] == "draft" and not pk.pack_is_usable(pdir)
    with pytest.raises(ValueError):
        pk.approve_rule(pdir, "magento2-cust-001", "Asha")
    assert "UNVERIFIED" in (pdir / "customization/plugins.md").read_text(encoding="utf-8")


def test_article_keeps_only_verbatim_quotes_and_pack_needs_half_of_its_items_verified(store, tmp_path):
    store.fetch(PAGE_URL)
    mixed = _draft_json()
    mixed["articles"][0]["evidence"] = [{"url": PAGE_URL, "quote": RULE_QUOTE}, {"url": PAGE_URL, "quote": "a summary the page never says"}]
    mixed["rules"][0]["quote"] = "made up sentence"  # 1 of 3 checkable items fails: 2/3 >= 0.5
    draft, _ = pk.parse_draft(json.dumps(mixed))
    report = pk.verify_draft(draft, store)
    assert [q.quote for q in draft.articles[0].evidence] == [RULE_QUOTE] and draft.articles[0].verified
    assert any("1 evidence quote(s) were not verbatim" in e for e in report.errors)
    assert report.ok and not draft.rules[0].verified
    pdir = tmp_path / "pack"
    pk.write_pack(pdir, "magento2", "2.4", draft, report, store)
    assert pk.pack_meta(pdir)["status"] == "verified" and pk.active_rules(pdir) == []
    assert "a summary the page never says" not in (pdir / "customization/plugins.md").read_text(encoding="utf-8")
    # typography differences do not matter, wording differences do
    assert store.contains_quote(PAGE_URL, "Plugins cannot be used on final methods, final classes, or static methods.".replace(",", ","))


# --- the ADK pipeline with a scripted model ---------------------------------------------
adk = pytest.importorskip("google.adk")


def _scripted_llm():
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types

    class ScriptedLlm(BaseLlm):
        model: str = "scripted"

        async def generate_content_async(self, llm_request, stream=False):
            system = str(llm_request.config.system_instruction)
            fn_done = any(getattr(p, "function_response", None) for c in llm_request.contents for p in (c.parts or []))
            if "Pack Synthesizer" in system:
                parts = [types.Part(text=json.dumps(_draft_json()))]
            elif "You have no file tools" in system:
                parts = [types.Part(text="# Report\nPlugins intercept public methods.")]
            elif "Your assignment" in system and not fn_done:
                parts = [types.Part(function_call=types.FunctionCall(name="fetch_official_page", args={"url": PAGE_URL}))]
            else:
                parts = [types.Part(text=f"# Notes\n### Cited Findings\n- plugins - [Source]({PAGE_URL})\nQuote: \"{RULE_QUOTE}\"")]
            yield LlmResponse(content=types.Content(role="model", parts=parts))

    return ScriptedLlm()


def test_pipeline_topology_matches_the_design(store):
    from qa_agent.framework_team.agents import build_framework_research_pipeline
    from src.frameworks.detector import FrameworkFact

    pipe = build_framework_research_pipeline(FrameworkFact("magento2", "Magento 2", version="2.4.7"), SEED, store, model_override=_scripted_llm())
    fanout, writer, synth = pipe.sub_agents
    assert pipe.name == "framework_knowledge_agent" and writer.name == "report_writer" and synth.name == "pack_synthesizer"
    assert len(fanout.sub_agents) == 10 and all(a.output_key.startswith("notes_") for a in fanout.sub_agents)
    tool_names = {t.__name__ for t in fanout.sub_agents[0].tools}
    assert tool_names == {"list_seed_pages", "fetch_official_page"}  # no write tool, no open web search


def test_build_pack_end_to_end_then_search_it(kb_env, tmp_path, monkeypatch):
    import importlib

    from qa_agent.framework_team.runner import build_framework_pack
    from src.frameworks import registry
    from src.frameworks.pack import active_rules, approve_rule
    from src.ingestion import php_analyzer as pa
    from src.ingestion.pipeline import ingest_repository
    from src.providers.registry import get_provider_registry
    from src.retrieval.evidence import clear_ledger, start_ledger
    from src.retrieval.tools import read_source, search
    from tests.magento_fixture import build_fixture

    if not pa.available():
        pytest.skip("tree-sitter-php missing")
    shop = build_fixture(tmp_path / "shop")
    project = f"mg_{uuid.uuid4().hex[:8]}"
    ingest_repository(project, str(shop), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)

    result = build_framework_pack(
        "magento2", repo_dir=shop, model_override=_scripted_llm(), fetcher=fake_fetcher({PAGE_URL: PAGE_HTML}),
        topics=["customization", "wiring"], settings=kb_env,
    )
    assert result["status"] == "verified", result
    assert result["pack_project_id"] == "_fwtest_magento2_2_4" and result["pages_stored"] == 1
    assert {"researcher_customization", "researcher_wiring", "report_writer", "pack_synthesizer"} <= set(result["agents_run"])
    pdir = Path(result["pack_dir"])
    assert active_rules(pdir) == []
    approve_rule(pdir, "magento2-cust-001", "Asha")
    assert len(active_rules(pdir)) == 1

    # second call reuses the pack: no research
    assert build_framework_pack("magento2", repo_dir=shop, model_override=_scripted_llm(), settings=kb_env)["status"] == "reused"

    hs = importlib.import_module("src.retrieval.hybrid_search")
    monkeypatch.setattr(hs, "get_provider_registry", lambda *a, **k: get_provider_registry())
    ledger = start_ledger()
    try:
        found = search(project, "plugins final methods static methods", scope="framework", top_k=4)
        assert found["results"], found
        top = next(r for r in found["results"] if r["citable"])
        assert top["citation"].startswith("doc:src_fw_") and top["framework_pack"] == "_fwtest_magento2_2_4"
        page = read_source(top["framework_pack"], top["citation"].split(" ")[0] + " p.1", 1, 120)
        sections = page["sections"]
        assert any("final methods" in s["content"] and s["citable"] for s in sections), page
        assert ledger.covers_doc(sections[0]["source_id"], 1, 1)
    finally:
        clear_ledger()

    # a project whose framework has no pack gets an explicit "not in the knowledge base"
    other = f"plain_{uuid.uuid4().hex[:6]}"
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "README.md").write_text("hello", encoding="utf-8")
    ingest_repository(other, str(plain), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    assert search(other, "anything", scope="framework")["degraded"] == ["no_framework_pack"]


def test_shared_hosts_are_limited_to_listed_path_prefixes(tmp_path):
    from src.frameworks.registry import get_seed

    seed = get_seed("magento2")
    s = SnapshotStore(tmp_path / "p", seed)
    assert s.allowed("https://github.com/magento/magento2/tree/2.4-develop/app")
    assert s.allowed("https://raw.githubusercontent.com/AdobeDocs/commerce-php/main/x.md")
    assert not s.allowed("https://github.com/someone-else/fake-magento-docs")
    assert not s.allowed("https://raw.githubusercontent.com/evil/x/main/README.md")
    assert not s.allowed("https://github.com/")
    assert s.allowed("https://developer.adobe.com/commerce/php/development/")
