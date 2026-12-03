from __future__ import annotations

from pathlib import Path

from src.ingestion.code_analyzer import analyze_repository


def test_code_analyzer_extracts_symbols_edges_and_endpoints(tmp_path: Path):
    (tmp_path / "auth").mkdir()
    (tmp_path / "auth" / "service.py").write_text(
        "class AuthService:\n"
        "    def verify_token(self, token: str) -> bool:\n"
        "        return bool(token)\n",
        encoding="utf-8",
    )
    (tmp_path / "auth" / "routes.py").write_text(
        "from auth.service import AuthService\n\n"
        "@router.post('/api/login')\n"
        "def login_handler(token: str):\n"
        "    return AuthService().verify_token(token)\n",
        encoding="utf-8",
    )

    res = analyze_repository(
        project_id="demo",
        snapshot_id=1,
        source_id="src_repo_1",
        repo_dir=tmp_path,
        commit_sha="a1b2c3d4e5f6",
    )
    assert res.parsed_file_count == 2
    names = {n["name"] for n in res.nodes}
    assert "AuthService" in names
    assert "AuthService.verify_token" in names
    assert "login_handler" in names
    assert any(e["edge_kind"] == "calls" for e in res.edges)
    assert any(f["fact_type"] == "endpoint" and "/api/login" in f["subject_key"] for f in res.facts)
