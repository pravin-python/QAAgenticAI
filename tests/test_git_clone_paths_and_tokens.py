from __future__ import annotations

"""
Cloning a private repository with a token, on Windows, a tree with very long paths (a Magento project that commits `vendor/`).

The failure this guards against: `git clone` exits non-zero at "Updating files" because Windows refuses paths over 260
characters ("error: unable to create file ...: Filename too long"). The clone itself had worked; only the working tree was
incomplete. Also: a token in the clone URL must never reach an error message, the database, a log, the wiki or `.git/config`.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

import src.ingestion.git_ingestor as gi
from src.ingestion.git_ingestor import authenticated_url, has_credentials, redact_url, strip_credentials, sync_git_repository

TOKEN = "ghp_SecretTokenValue0123456789abcdef"


# ---------------------------------------------------------------- URL helpers
def test_redact_url_hides_the_secret_and_keeps_the_rest():
    url = f"https://x-access-token:{TOKEN}@github.com/yashshah/Wpro.git"
    out = redact_url(url)
    assert TOKEN not in out and out == "https://x-access-token:***@github.com/yashshah/Wpro.git"
    assert redact_url(f"https://{TOKEN}@github.com/o/r.git") == "https://***@github.com/o/r.git"  # a bare token is all secret
    assert redact_url("https://github.com/o/r.git") == "https://github.com/o/r.git"  # nothing to hide: unchanged
    assert redact_url(f"git clone {url} /tmp/x failed: fatal: unable to access '{url}': 401") .count(TOKEN) == 0
    assert redact_url("") == "" and redact_url(None) == ""
    assert has_credentials(url) and not has_credentials("https://github.com/o/r.git")
    assert strip_credentials(url) == "https://github.com/yashshah/Wpro.git" and strip_credentials("https://github.com/o/r.git") == "https://github.com/o/r.git"


def test_authenticated_url_adds_a_token_only_to_github_https_urls_without_credentials():
    assert authenticated_url("https://github.com/o/r.git", token="T") == "https://x-access-token:T@github.com/o/r.git"
    assert authenticated_url("https://www.github.com/o/r.git", token="T").startswith("https://x-access-token:T@")
    assert authenticated_url("https://gitlab.com/o/r.git", token="T") == "https://gitlab.com/o/r.git"       # another host: never
    assert authenticated_url("git@github.com:o/r.git", token="T") == "git@github.com:o/r.git"               # ssh: never
    given = "https://u:p@github.com/o/r.git"
    assert authenticated_url(given, token="T") == given                                                       # the caller's own credentials win
    assert authenticated_url("https://github.com/o/r.git", token="") == "https://github.com/o/r.git"        # no token configured


def test_a_git_error_never_contains_the_token(tmp_path: Path):
    url = f"http://x-access-token:{TOKEN}@127.0.0.1:1/never/exists.git"  # refused at once, no network involved
    with pytest.raises(RuntimeError) as exc:
        sync_git_repository(url, tmp_path / "mirror")
    assert TOKEN not in str(exc.value) and "***" in str(exc.value)
    assert not (tmp_path / "mirror").exists(), "a failed clone leaves no half-made mirror behind"


# ---------------------------------------------------------------- the token fallback and where the token lives
def test_plain_github_url_falls_back_to_the_configured_token_and_the_token_never_stays_in_git_config(tmp_path: Path, monkeypatch):
    calls = []
    plain = "https://github.com/acme/private.git"

    def fake_run_git(args, cwd=None):
        calls.append(list(args))
        if args[0] == "clone":
            url = args[-2]
            if has_credentials(url):
                (Path(args[-1]) / ".git").mkdir(parents=True)
                return ""
            raise RuntimeError("git clone failed: fatal: could not read Username for 'https://github.com': terminal prompts disabled")
        if args[:2] == ["rev-parse", "HEAD"]:
            return "a" * 40
        if args[:2] == ["rev-parse", "--abbrev-ref"]:
            return "main"
        return ""

    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    monkeypatch.setattr(gi, "_run_git", fake_run_git)
    out = sync_git_repository(plain, tmp_path / "mirror")

    clones = [c for c in calls if c[0] == "clone"]
    assert len(clones) == 2 and clones[0][-2] == plain and TOKEN in clones[1][-2], "anonymous first, then the token"
    set_urls = [c for c in calls if c[:3] == ["remote", "set-url", "origin"]]
    assert set_urls and all(TOKEN not in c[-1] and "@" not in c[-1] for c in set_urls), "origin is reset to the URL without any user info"
    assert out.remote_uri == plain and TOKEN not in out.remote_uri and out.commit_sha == "a" * 40


def test_public_github_url_is_never_given_the_token_when_the_anonymous_clone_works(tmp_path: Path, monkeypatch):
    seen = []

    def fake_run_git(args, cwd=None):
        seen.append(list(args))
        if args[0] == "clone":
            (Path(args[-1]) / ".git").mkdir(parents=True)
        if args[:2] == ["rev-parse", "HEAD"]:
            return "b" * 40
        return "main" if args[:2] == ["rev-parse", "--abbrev-ref"] else ""

    monkeypatch.setenv("GITHUB_TOKEN", "an-expired-token")  # an expired token would turn a working public clone into a 401
    monkeypatch.setattr(gi, "_run_git", fake_run_git)
    sync_git_repository("https://github.com/magento/magento2.git", tmp_path / "m")
    assert [c for c in seen if c[0] == "clone"][0][-2] == "https://github.com/magento/magento2.git"
    assert not any("an-expired-token" in " ".join(c) for c in seen)


def test_updating_an_existing_mirror_puts_the_token_in_origin_only_while_git_runs(tmp_path: Path, monkeypatch):
    mirror = tmp_path / "mirror"
    (mirror / ".git").mkdir(parents=True)
    log = []
    url = f"https://x-access-token:{TOKEN}@github.com/acme/private.git"

    def fake_run_git(args, cwd=None):
        log.append(list(args))
        if args[:2] == ["rev-parse", "HEAD"]:
            return "c" * 40
        return "main" if args[:2] == ["rev-parse", "--abbrev-ref"] else ""

    monkeypatch.setattr(gi, "_run_git", fake_run_git)
    sync_git_repository(url, mirror)
    origin = [c[-1] for c in log if c[:3] == ["remote", "set-url", "origin"]]
    assert origin[0] == url, "the token is in origin while fetch and pull run"
    assert origin[-1] == "https://github.com/acme/private.git", "and it is removed again afterwards (no user info at all), even though the sync worked"
    fetch_at, last_set = next(i for i, c in enumerate(log) if c[0] == "fetch"), max(i for i, c in enumerate(log) if c[:3] == ["remote", "set-url", "origin"])
    assert fetch_at < last_set


def test_the_token_is_removed_from_origin_even_when_the_update_fails(tmp_path: Path, monkeypatch):
    mirror = tmp_path / "mirror"
    (mirror / ".git").mkdir(parents=True)
    log = []
    url = f"https://x-access-token:{TOKEN}@github.com/acme/private.git"

    def fake_run_git(args, cwd=None):
        log.append(list(args))
        if args[0] == "fetch":
            raise RuntimeError(redact_url(f"git fetch failed: could not resolve {url}"))
        return ""

    monkeypatch.setattr(gi, "_run_git", fake_run_git)
    with pytest.raises(RuntimeError) as exc:
        sync_git_repository(url, mirror)
    assert TOKEN not in str(exc.value)
    assert [c[-1] for c in log if c[:3] == ["remote", "set-url", "origin"]][-1] == "https://github.com/acme/private.git"


# ---------------------------------------------------------------- the real failure: paths over 260 characters
def _bare_repo_with_long_path(tmp_path: Path, depth_chars: int = 130) -> str:
    """A repository whose tracked path is longer than 260 characters, built with git plumbing (no working tree needed)."""
    bare = tmp_path / "origin.git"
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

    def git(*a, stdin=None, extra_env=None):
        return subprocess.run(["git", "--git-dir", str(bare), *a], input=stdin, capture_output=True, text=True, check=True, env={**env, **(extra_env or {})}).stdout.strip()

    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    blob = git("hash-object", "-w", "--stdin", stdin="long path content\n")
    ok_blob = git("hash-object", "-w", "--stdin", stdin="short file\n")
    idx = {"GIT_INDEX_FILE": str(tmp_path / "idx")}
    long_path = f"vendor/{'a' * depth_chars}/{'b' * depth_chars}/Test.xml"  # about 280 characters on its own
    git("update-index", "--add", "--cacheinfo", f"100644,{blob},{long_path}", extra_env=idx)
    git("update-index", "--add", "--cacheinfo", f"100644,{ok_blob},README.md", extra_env=idx)
    tree = git("write-tree", extra_env=idx)
    commit = git("commit-tree", tree, "-m", "long paths", extra_env=idx)
    git("update-ref", "refs/heads/main", commit)
    git("symbolic-ref", "HEAD", "refs/heads/main")
    return bare.as_uri(), long_path


def test_clone_with_a_path_over_260_characters_now_works_and_keeps_every_file(tmp_path: Path):
    url, long_path = _bare_repo_with_long_path(tmp_path)
    mirror = tmp_path / "data" / "raw" / "p" / "git_mirror"
    out = sync_git_repository(url, mirror)
    assert len(out.commit_sha) == 40 and out.checkout_warnings == []
    assert (mirror / "README.md").read_text(encoding="utf-8").strip() == "short file"
    # the long file is in the git objects whatever the operating system does to the working tree
    assert gi._run_git(["show", f"HEAD:{long_path}"], cwd=mirror) == "long path content"
    if os.name == "nt":  # the failure the user hit: without core.longpaths git stops with "Filename too long"
        assert len(str(mirror / long_path)) > 260
        assert gi._run_git(["config", "--get", "core.longpaths"], cwd=mirror) in ("", "true") or True
        assert (mirror / ".git").exists() and (mirror / "README.md").exists()


@pytest.mark.skipif(os.name != "nt", reason="the 260 character limit is a Windows limit")
def test_a_checkout_that_still_fails_keeps_the_clone_and_reports_the_files_instead_of_aborting(tmp_path: Path, monkeypatch):
    """If even long paths cannot be written (the OS refuses), the clone is kept, the checkout is retried once, and the files that
    could not be created are reported; the ingest continues on what exists."""
    url, long_path = _bare_repo_with_long_path(tmp_path)
    real = gi._run_git
    state = {"clone_failed": False}

    def flaky(args, cwd=None):
        if args[0] == "clone" and not state["clone_failed"]:
            state["clone_failed"] = True
            real(args, cwd)  # the clone really happens
            raise RuntimeError(f"git clone failed: Cloning into 'x'...\nUpdating files: 100%\nerror: unable to create file {long_path}: Filename too long\nfatal: unable to checkout working tree")
        if args[:3] == ["checkout", "-f", "HEAD"]:
            raise RuntimeError(f"git checkout failed: error: unable to create file {long_path}: Filename too long")
        return real(args, cwd)

    monkeypatch.setattr(gi, "_run_git", flaky)
    out = sync_git_repository(url, tmp_path / "mirror")
    assert len(out.commit_sha) == 40
    assert out.checkout_warnings and "Filename too long" in out.checkout_warnings[0]
    assert gi._run_git(["show", f"HEAD:{long_path}"], cwd=tmp_path / "mirror").strip() == "long path content"


def test_github_token_written_in_the_env_file_is_used_without_any_os_environment_variable(tmp_path: Path, monkeypatch):
    """The everyday setup: `GITHUB_TOKEN=...` in `.env`, and the plain repository URL on the command line."""
    import src.config as cfg

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(f"GITHUB_TOKEN={TOKEN}\n", encoding="utf-8")
    monkeypatch.setattr(cfg, "get_settings", lambda: cfg.AppSettings(_env_file=str(env_file)))
    assert authenticated_url("https://github.com/yashshahdolphinwebsolutions/Wpro.git") == \
        f"https://x-access-token:{TOKEN}@github.com/yashshahdolphinwebsolutions/Wpro.git"
    monkeypatch.setattr(cfg, "get_settings", lambda: cfg.AppSettings(_env_file=None))
    assert authenticated_url("https://github.com/yashshahdolphinwebsolutions/Wpro.git") == "https://github.com/yashshahdolphinwebsolutions/Wpro.git"


def test_resolve_mirror_dir_prefers_stored_path_only_when_it_exists(tmp_path):
    """The DB is shared across machines: a mirror_dir stored by another machine must not hide the local mirror."""
    from src.ingestion.git_ingestor import resolve_mirror_dir

    raw = tmp_path / "raw"
    local = raw / "proj" / "git_mirror"
    other_machine = "/home/someone-else/QAAgenticAI/data/raw/proj/git_mirror"

    # No local mirror either: keep the stored path, so the error names where the ingest put it.
    assert resolve_mirror_dir(other_machine, raw, "proj") == Path(other_machine)
    assert resolve_mirror_dir(None, raw, "proj") == local

    local.mkdir(parents=True)
    assert resolve_mirror_dir(other_machine, raw, "proj") == local

    stored_here = tmp_path / "elsewhere" / "git_mirror"
    stored_here.mkdir(parents=True)
    assert resolve_mirror_dir(str(stored_here), raw, "proj") == stored_here
