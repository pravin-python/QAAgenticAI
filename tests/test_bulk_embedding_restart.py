from __future__ import annotations

"""
Bulk embedding and restarts, at scale.

If an ingest stops while it is embedding (network error, rate limit, power cut, `kill -9`), a restart must
  - continue from the last committed batch, never from the beginning,
  - end with exactly the same vectors, keys and counts as a run that was never interrupted,
  - never leave a unit with a stale, wrong or duplicate vector,
  - keep readers on the previous published snapshot the whole time.

Two levels:
  1. a randomized crash fuzz of `_embed_units_with_cache` over 11,000+ mixed units (three slices), with provider refusals,
     reduced texts and "response lost after embedding" crashes at random calls, restarted until it finishes
  2. real operating-system kills of a separate ingest process in the middle of embedding (twice in a row), then a restart
"""

import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

import pytest

from src.db.repository import KnowledgeRepository
from src.ingestion.pipeline import _embed_units_with_cache, ingest_repository
from src.providers.registry import get_provider_registry

ROOT = Path(__file__).resolve().parent.parent
BATCH = 128


def _unit(uid: str, text: str, unit_type: str = "code_file", path: str = "src/a.py") -> dict:
    return {"unit_id": uid, "unit_type": unit_type, "symbol_or_path": path, "indexed_text": text, "content": text, "content_sha256": f"h_{uid}"}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args], capture_output=True, text=True, check=True).stdout.strip()


class _Run:
    def __init__(self) -> None:
        self.events = []

    def progress(self, step, payload):
        self.events.append((step, payload))


class _Registry:
    """The offline embedder with a provider that refuses any text containing REJECT, counts every text it embeds, and (with
    `rnd`) loses the response at random: the text IS embedded and counted, then the call raises, so the work is wasted."""

    def __init__(self, inner, rnd: random.Random | None = None, p_crash: float = 0.0):
        self.inner, self.rnd, self.p = inner, rnd, p_crash
        self.texts = 0
        self.calls = 0
        self.crashes = 0

    def get_embedder(self, allow_offline_fallback=True):
        inner = self.inner.get_embedder(allow_offline_fallback=allow_offline_fallback)
        outer = self

        class _E:
            def __getattr__(self, name):
                return getattr(inner, name)

            def embed_texts(self, texts, input_type="passage"):
                outer.calls += 1
                vecs = inner.embed_texts(texts, input_type=input_type)
                outer.texts += len(texts)
                if outer.rnd is not None and outer.rnd.random() < outer.p:
                    outer.crashes += 1
                    raise RuntimeError("simulated network outage (response lost)")
                return [None if "REJECT" in t else v for t, v in zip(texts, vecs)]

        return _E()


def _tiny_project(kb_env, tmp_path: Path, pid: str) -> None:
    repo = tmp_path / f"{pid}_repo"
    repo.mkdir()
    (repo / "app.py").write_text("def charge(amount):\n    return amount * 2\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)


def _bulk_units(n: int, seed: int) -> tuple:
    """n plain units plus every special case spread at random positions. Returns (units, ids that can never get a vector)."""
    rnd = random.Random(seed)
    body = "fine words here " * 100
    units = [_unit(f"bk{i:06d}", f"File: bulk/f{i}.py (lang: py)\nvalue {i} " + "x" * (i % 40), path=f"bulk/f{i}.py") for i in range(n)]
    special, never = [], set()
    for j in range(20):
        special.append(_unit(f"sp_half{j}", f"File: sp/half{j}\n{body}REJECT in the tail {body}"))      # refused whole, first half is clean
    for j in range(10):
        special.append(_unit(f"sp_head{j}", f"File: sp/head{j}\nREJECT at the start {body}"))            # only the header is accepted
    for j in range(5):
        special.append(_unit(f"sp_none{j}", f"File: sp/none{j} REJECT\nREJECT {body}"))                    # refused at every stage
        never.add(f"sp_none{j}")
    for j in range(30):
        special.append(_unit(f"sp_long{j}", f"File: sp/long{j}.py\nDATA = '" + ("word " * 1200) + f"{j}'"))  # over-long code line
    for j in range(10):
        special.append(_unit(f"sp_asset{j}", f"File: pub/app{j}.min.js\nvar a={j};", path=f"pub/app{j}.min.js"))
    for j in range(10):
        special.append(_unit(f"sp_blob{j}", f"Section {j}\nkey " + "Q" * 700 + " rotate yearly", "brd_section", f"docs/b{j}.md"))
    for j in range(5):
        special.append(_unit(f"sp_prose{j}", "Payment rule. " * 1500 + str(j), "brd_section", f"docs/p{j}.md"))  # longer than the provider limit
    for u in special:
        units.insert(rnd.randrange(len(units) + 1), u)
    return units, never


def _fingerprint(repo: KnowledgeRepository, pid: str) -> dict:
    with repo.connect() as conn:
        rows = conn.execute(
            "SELECT unit_id, content_sha256, md5(embedding_arr::text) AS vec FROM unit_embeddings WHERE project_id = %s AND (unit_id LIKE 'bk%%' OR unit_id LIKE 'sp_%%')",
            (pid,),
        ).fetchall()
    return {r["unit_id"]: (r["content_sha256"], r["vec"]) for r in rows}


# =====================================================================================================================
# 1. randomized crash fuzz over a bulk of 11,000+ units
# =====================================================================================================================
def test_bulk_embedding_with_random_crashes_ends_exactly_like_an_uninterrupted_run(kb_env, tmp_path: Path):
    repo = KnowledgeRepository(kb_env.database_url)
    registry = get_provider_registry()
    n = 11000
    _tiny_project(kb_env, tmp_path, "proj_bulk_ref")

    # ---- the reference: the same units, one uninterrupted pass
    units, never = _bulk_units(n, seed=0)
    ref_reg = _Registry(registry)
    ref_report: dict = {}
    with repo.connect() as conn:
        _embed_units_with_cache(repo, conn, "proj_bulk_ref", units, ref_reg, run=_Run(), batch_size=BATCH, skip_report=ref_report)
    ref = _fingerprint(repo, "proj_bulk_ref")
    assert set(ref) == {u["unit_id"] for u in units} - never, "every unit but the five that are refused at every stage has a vector"
    assert ref_report["missing"] == len(never) and ref_report["reduced"] > 60
    assert ref_report["reasons"].keys() >= {"long_line_bounded", "asset_header_only", "blob_stripped", "provider_limit_truncated", "provider_retry_half", "provider_retry_header", "provider_rejected"}

    for seed in (1, 2, 3):
        pid = f"proj_bulk_fuzz{seed}"
        _tiny_project(kb_env, tmp_path, pid)
        reg = _Registry(registry, rnd=random.Random(seed), p_crash=0.04)
        attempts, report = 0, {}
        while True:
            attempts += 1
            assert attempts <= 40, "the restarts must converge"
            try:
                with repo.connect() as conn:
                    _embed_units_with_cache(repo, conn, pid, units, reg, run=_Run(), batch_size=BATCH, skip_report=report)
                break
            except RuntimeError as exc:
                assert "simulated network outage" in str(exc)
        assert reg.crashes >= 1, "the fuzz must really have interrupted the run"

        # same vectors, same keys, same set of units as the run that was never interrupted
        assert _fingerprint(repo, pid) == ref, f"seed {seed}: restarts changed what is stored"
        # same accounting as the uninterrupted run
        for field in ("count", "reduced", "missing", "reasons"):
            assert report[field] == ref_report[field], (seed, field)
        # a restart continues from the last committed batch: it does not embed everything again. Every crash loses at most the
        # batch in flight; every pass re-sends the few refused texts (and their retries) again.
        assert reg.texts <= ref_reg.texts + reg.crashes * (BATCH + 60) + attempts * 120, (seed, reg.texts, ref_reg.texts, reg.crashes, attempts)
        assert reg.texts < 2 * len(units), "restarting from the beginning would embed every unit again"

    # a clean second pass over the finished project is pure cache: nothing is embedded
    pure = _Registry(registry)
    with repo.connect() as conn:
        _m, new, hits = _embed_units_with_cache(repo, conn, "proj_bulk_fuzz1", units, pure, run=_Run(), batch_size=BATCH)
    assert new == 0 or pure.texts <= 60 + 3 * len(never), "only the refused texts may be sent again"
    assert hits >= len(units) - len(never) - 60


# =====================================================================================================================
# 2. real operating-system kills in the middle of embedding
# =====================================================================================================================
_CHILD = """
import json, os, sys, time
sys.path.insert(0, {root!r})
import src.providers.embeddings as emb

SLOW = float(os.environ.get("SLOW_EMBED_SECONDS", "0"))
if SLOW:
    _orig = emb.DeterministicHashEmbedder.embed_texts
    def _slow(self, texts, input_type="passage"):
        time.sleep(SLOW)  # a slow provider, so the parent can kill the process between two batches
        return _orig(self, texts, input_type)
    emb.DeterministicHashEmbedder.embed_texts = _slow

from src.config import get_settings
from src.ingestion.pipeline import ingest_repository

out = ingest_repository(sys.argv[1], sys.argv[2], compile_wiki_with_llm=False, settings=get_settings())
print("RESULT " + json.dumps({{
    "snapshot_id": out["snapshot_id"], "resumed": out["run"]["resumed"], "new": out["new_embeddings"], "cached": out["cached_embeddings"],
    "units": out["units_stored"], "skipped": out.get("embedding_skipped"),
}}))
"""


def _big_repo(repo: Path, files: int = 300, version: int = 1) -> None:
    repo.mkdir(exist_ok=True)
    for i in range(files):
        extra = f"def newv2_{i}(x):\n    return x + {i}\n\n" if (version == 2 and i % 5 == 0) else ""
        (repo / f"mod{i}.py").write_text(
            f"def calc_rule_{i}(order):\n    \"\"\"Refund window rule {i}.\"\"\"\n    return order * {i}\n\n"
            f"def helper_{i}(x):\n    return x + {i}\n\n"
            f"def audit_{i}(entry):\n    return entry\n\n{extra}", encoding="utf-8")
    if not (repo / ".git").exists():
        _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", f"v{version}")


def _child_env(slow: float) -> dict:
    return {**os.environ, "PYTHONPATH": str(ROOT), "INGEST_EMBED_BATCH_SIZE": "40", "SLOW_EMBED_SECONDS": str(slow)}


def _count(url_repo: KnowledgeRepository, sql: str, *params) -> int:
    with url_repo.connect() as conn:
        return int(conn.execute(sql, params).fetchone()["c"])


def _run_to_the_end(script: Path, pid: str, repo: Path, slow: float = 0.0) -> dict:
    proc = subprocess.run([sys.executable, str(script), pid, str(repo)], cwd=str(ROOT), env=_child_env(slow), capture_output=True, text=True, timeout=600)
    assert proc.returncode == 0, proc.stderr[-1500:]
    line = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT ")][-1]
    return json.loads(line[len("RESULT "):])


def _kill_when(script: Path, pid: str, repo: Path, repo_db: KnowledgeRepository, at_least: int) -> int:
    """Start a slow ingest and hard-kill it (TerminateProcess / SIGKILL: no cleanup of any kind) once `at_least` vectors of the
    project are committed. Returns how many vectors the database holds after the process is dead."""
    proc = subprocess.Popen([sys.executable, str(script), pid, str(repo)], cwd=str(ROOT), env=_child_env(0.25), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.time() + 240
    try:
        while time.time() < deadline:
            if proc.poll() is not None:
                pytest.fail("the ingest finished before it could be killed: " + (proc.stderr.read() or "")[-800:])
            if _count(repo_db, "SELECT COUNT(*) AS c FROM unit_embeddings WHERE project_id = %s", pid) >= at_least:
                break
            time.sleep(0.1)
        else:
            pytest.fail("the ingest never committed enough vectors")
        proc.kill()
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    return _count(repo_db, "SELECT COUNT(*) AS c FROM unit_embeddings WHERE project_id = %s", pid)


def test_killing_the_ingest_process_twice_during_embedding_then_restarting_loses_only_the_batch_in_flight(kb_env, tmp_path: Path):
    repo_db = KnowledgeRepository(kb_env.database_url)
    script = tmp_path / "child_ingest.py"
    script.write_text(_CHILD.format(root=str(ROOT)), encoding="utf-8")
    repo = tmp_path / "bigrepo"
    _big_repo(repo)

    pid, ref_pid = "proj_bulk_kill", "proj_bulk_kill_ref"
    ref = _run_to_the_end(script, ref_pid, repo)  # the uninterrupted run of the same repository
    total_units = ref["units"]
    assert total_units >= 900 and ref["skipped"]["missing"] == 0

    # ---- first kill, in the middle of embedding
    first = _kill_when(script, pid, repo, repo_db, at_least=160)
    assert 160 <= first < total_units
    assert _count(repo_db, "SELECT COUNT(*) AS c FROM snapshots WHERE project_id = %s AND status = 'building'", pid) == 1
    assert _count(repo_db, "SELECT COUNT(*) AS c FROM ingest_runs WHERE project_id = %s AND state = 'running'", pid) == 1
    assert _count(repo_db, "SELECT COUNT(*) AS c FROM projects WHERE project_id = %s AND active_snapshot_id IS NOT NULL", pid) == 0, "nothing was published"

    # ---- restart, killed again later: it carried on from the first kill, it did not start over
    second = _kill_when(script, pid, repo, repo_db, at_least=first + 240)
    assert second >= first + 240 and second < total_units, "the committed vectors only ever grow across restarts"
    assert _count(repo_db, "SELECT COUNT(*) AS c FROM snapshots WHERE project_id = %s", pid) == 1, "the restart reuses the same build, no second snapshot"

    # ---- final restart runs to the end
    done = _run_to_the_end(script, pid, repo)
    assert done["resumed"] is True and done["units"] == total_units
    assert done["cached"] >= second, "every vector committed before the kills is reused, not embedded again"
    assert done["new"] <= total_units - second + 5
    assert done["skipped"]["missing"] == 0

    # ---- the end state is the same as the run that was never interrupted
    assert _count(repo_db, "SELECT COUNT(*) AS c FROM snapshots WHERE project_id = %s AND status = 'published'", pid) == 1
    assert _count(repo_db, "SELECT COUNT(*) AS c FROM ingest_runs WHERE project_id = %s AND state = 'completed'", pid) == 1
    with repo_db.connect() as conn:
        def code_vectors(p):
            return {r["content_sha256"]: r["vec"] for r in conn.execute(
                "SELECT ue.content_sha256, md5(ue.embedding_arr::text) AS vec FROM unit_embeddings ue JOIN knowledge_units ku "
                "ON ku.project_id = ue.project_id AND ku.unit_id = ue.unit_id WHERE ue.project_id = %s AND ku.unit_type IN ('code_symbol', 'code_file')", (p,)).fetchall()}
        missing = conn.execute(
            "SELECT COUNT(*) AS c FROM knowledge_units ku WHERE ku.project_id = %s AND NOT EXISTS (SELECT 1 FROM unit_embeddings ue "
            "WHERE ue.project_id = ku.project_id AND ue.unit_id = ku.unit_id)", (pid,)).fetchone()["c"]
        assert missing == 0
        assert code_vectors(pid) == code_vectors(ref_pid) and len(code_vectors(pid)) >= 900  # bit-identical vectors and keys
        assert conn.execute("SELECT COUNT(*) AS c FROM unit_embeddings WHERE project_id = %s", (pid,)).fetchone()["c"] == \
            conn.execute("SELECT COUNT(*) AS c FROM unit_embeddings WHERE project_id = %s", (ref_pid,)).fetchone()["c"]


def test_readers_keep_the_previous_snapshot_while_a_big_reingest_is_killed_and_restarted(kb_env, tmp_path: Path):
    from src.retrieval.hybrid_search import hybrid_search

    repo_db = KnowledgeRepository(kb_env.database_url)
    script = tmp_path / "child_ingest.py"
    script.write_text(_CHILD.format(root=str(ROOT)), encoding="utf-8")
    repo = tmp_path / "bigrepo2"
    _big_repo(repo, version=1)
    pid = "proj_bulk_readers"

    v1 = _run_to_the_end(script, pid, repo)  # snapshot A is published
    a = v1["snapshot_id"]
    assert hybrid_search(pid, "calc_rule_17", scope="code", settings=kb_env)["results"]

    _big_repo(repo, version=2)  # new commit: every fifth module gains a function
    killed_at = _kill_when(script, pid, repo, repo_db, at_least=v1["units"] + 40)  # killed while embedding the new snapshot

    # readers are untouched: still snapshot A, still every old unit, still answering
    assert _count(repo_db, "SELECT COUNT(*) AS c FROM projects WHERE project_id = %s AND active_snapshot_id = %s", pid, a) == 1
    assert _count(repo_db, "SELECT COUNT(*) AS c FROM snapshots WHERE project_id = %s AND status = 'building'", pid) == 1
    during = hybrid_search(pid, "calc_rule_17", scope="code", settings=kb_env)
    assert during["snapshot_id"] == a and any("mod17.py" in r["citation"] for r in during["results"])
    assert not any("newv2_10" in (r.get("content") or r.get("excerpt") or "") for r in hybrid_search(pid, "newv2_10", scope="code", settings=kb_env)["results"])
    assert killed_at >= v1["units"] + 40

    done = _run_to_the_end(script, pid, repo)  # the restart finishes the new snapshot
    assert done["snapshot_id"] != a and done["resumed"] is True
    assert _count(repo_db, "SELECT COUNT(*) AS c FROM projects WHERE project_id = %s AND active_snapshot_id = %s", pid, done["snapshot_id"]) == 1
    after = hybrid_search(pid, "newv2_10", scope="code", settings=kb_env)
    assert after["snapshot_id"] == done["snapshot_id"] and any("mod10.py" in r["citation"] for r in after["results"])
    assert _count(
        repo_db,
        "SELECT COUNT(*) AS c FROM knowledge_units ku WHERE ku.project_id = %s AND ku.snapshot_id = %s AND NOT EXISTS "
        "(SELECT 1 FROM unit_embeddings ue WHERE ue.project_id = ku.project_id AND ue.unit_id = ku.unit_id)", pid, done["snapshot_id"]) == 0
