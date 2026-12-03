from __future__ import annotations

import json
from pathlib import Path

from src.frameworks import describe, detect_frameworks, framework_facts, hyva_theme_dirs, is_magento


def _write(root: Path, rel: str, content: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_magento_project_version_comes_from_lock_file(tmp_path: Path):
    _write(tmp_path, "composer.json", json.dumps({"name": "acme/shop", "require": {"magento/product-community-edition": "2.4.*"}}, indent=2))
    lock = {"packages": [{"name": "magento/framework", "version": "103.0.7"}, {"name": "magento/product-community-edition", "version": "2.4.7-p3"}]}
    _write(tmp_path, "composer.lock", json.dumps(lock, indent=2))

    facts = detect_frameworks(tmp_path)
    assert is_magento(facts)
    f = next(x for x in facts if x.framework == "magento2")
    assert (f.version, f.version_source, f.edition, f.role) == ("2.4.7-p3", "lockfile", "community", "project")
    assert f.major_minor == "2.4"
    assert any(e.startswith("composer.lock:") for e in f.evidence)
    assert any(e.startswith("composer.json:") for e in f.evidence)
    # the line number points at the right entry
    lock_line = next(int(e.split(":")[1]) for e in f.evidence if e.startswith("composer.lock:"))
    assert "magento/product-community-edition" in (tmp_path / "composer.lock").read_text().splitlines()[lock_line - 1]


def test_magento_module_without_composer_uses_marker_files(tmp_path: Path):
    _write(tmp_path, "registration.php", "<?php\n")
    _write(tmp_path, "etc/module.xml", "<config/>")
    f = detect_frameworks(tmp_path)[0]
    assert (f.framework, f.role, f.version, f.version_source) == ("magento2", "module", None, "none")
    assert "no version evidence" in describe(f)


def test_magento_module_type_and_constraint_version(tmp_path: Path):
    _write(tmp_path, "composer.json", json.dumps({"name": "acme/module-x", "type": "magento2-module", "require": {"magento/framework": "^103.0"}}))
    f = detect_frameworks(tmp_path)[0]
    assert (f.role, f.version, f.version_source) == ("module", "103.0", "constraint")
    assert "from constraint" in describe(f)


def test_hyva_detected_from_theme_parent_and_composer(tmp_path: Path):
    _write(tmp_path, "composer.json", json.dumps({"name": "acme/shop", "require": {"magento/product-community-edition": "2.4.7"}}))
    _write(tmp_path, "app/design/frontend/Acme/shop/theme.xml", "<theme><title>x</title><parent>Hyva/default</parent></theme>")
    _write(tmp_path, "app/design/frontend/Acme/old/theme.xml", "<theme><parent>Magento/luma</parent></theme>")
    facts = detect_frameworks(tmp_path)
    # one Hyva theme and one Luma theme in the same project: reported as mixed, not guessed
    assert next(x for x in facts if x.framework == "magento2").secondary == {"frontend": "mixed"}
    assert hyva_theme_dirs(tmp_path) == ["app/design/frontend/Acme/shop"]

    only_hyva = tmp_path / "only"
    _write(only_hyva, "composer.json", json.dumps({"name": "a/b", "require": {"magento/framework": "103", "hyva-themes/magento2-default-theme": "*"}}))
    assert detect_frameworks(only_hyva)[0].secondary == {"frontend": "hyva"}


def test_python_node_ruby_java_and_subroots(tmp_path: Path):
    _write(tmp_path, "backend/requirements.txt", "Django==5.2.1\ncelery>=5\n")
    _write(tmp_path, "backend/manage.py", "")
    _write(tmp_path, "web/package.json", json.dumps({"dependencies": {"next": "^14.2.0", "react": "^18"}}))
    _write(tmp_path, "web/package-lock.json", json.dumps({"packages": {"node_modules/next": {"version": "14.2.5"}}}, indent=2))
    _write(tmp_path, "api/Gemfile", "gem 'rails', '~> 7.1'\n")
    _write(tmp_path, "api/Gemfile.lock", "GEM\n  specs:\n    rails (7.1.3)\n")
    _write(tmp_path, "svc/pom.xml", "<project><parent><artifactId>spring-boot-starter-parent</artifactId><version>3.3.2</version></parent></project>")
    _write(tmp_path, "node_modules/next/package.json", json.dumps({"dependencies": {"express": "4"}}))

    got = {(f.framework, f.sub_root): f for f in detect_frameworks(tmp_path)}
    assert got[("django", "backend")].version == "5.2.1" and got[("django", "backend")].version_source == "lockfile"
    assert any(e == "backend/manage.py:1" for e in got[("django", "backend")].evidence)
    assert got[("nextjs", "web")].version == "14.2.5" and got[("nextjs", "web")].version_source == "lockfile"
    assert ("react", "web") not in got  # next implies react; not reported twice
    assert got[("rails", "api")].version == "7.1.3"
    assert got[("spring-boot", "svc")].version == "3.3.2"
    assert not any(sub == "node_modules/next" or "node_modules" in sub for _, sub in got)  # dependency folders are skipped


def test_framework_facts_rows(tmp_path: Path):
    _write(tmp_path, "requirements.txt", "flask>=3.0\n")
    rows = framework_facts(detect_frameworks(tmp_path), "proj", 3, "abcdef0123456789")
    assert len(rows) == 1
    row = rows[0]
    assert row["fact_type"] == "framework" and row["subject_key"] == "flask"
    assert row["evidence_span"] == "requirements.txt:1@abcdef0123"
    assert row["object_value"]["version"] == "3.0" and row["object_value"]["version_source"] == "constraint"
    assert row["fact_id"].startswith("fact_fw_") and row["scope"] == "."


def test_empty_repo_has_no_frameworks(tmp_path: Path):
    _write(tmp_path, "README.md", "# hi")
    assert detect_frameworks(tmp_path) == []
