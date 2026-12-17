"""Catalogue mode, retest: the page's saved suite (approved / rejected cases), the approved ones run again automatically,
new cases only for what changed (live behaviour, code -- catalogue rows have no "already decided" memory, so every row
stays eligible on a retest)."""
import json
import subprocess

from src.qa_gen.agentic import catalogue as cat
from src.qa_gen.agentic import retest
from src.qa_gen.agentic import user_review as ur
from src.qa_gen.agentic.models import Assertion, CaseSet, Step, TestCase

URL = "https://shop.test/checkout/cart/"


def _case(cid, status="pending_review"):
    return TestCase(id=cid, title=f"case {cid}", steps=[Step(action="goto", url="/checkout/cart/")],
                    assertions=[Assertion(id="A1", kind="text_contains", expected="x", source="kb", ref="r")],
                    review={"status": status}, requirement_ids=["R1"])


def _first_run(base, name="20261216-100000-catalogue-cart", commit="aaaaaaaaaa11"):
    """A decided catalogue run of the cart page: C1 (logo, TC011 + OBS-1) and C2 (here link, OBS-2) and C3 (TC001)."""
    d = base / "unit" / name
    d.mkdir(parents=True)
    cs = CaseSet(run_id=name, project="unit", kb={"commit": commit}, stage={}, task="t", base_url=URL,
                 cases=[_case("C1"), _case("C2"), _case("C3"), _case("C4")])
    (d / "cases.json").write_text(cs.model_dump_json(indent=1))
    (d / "ui_map.json").write_text(json.dumps({"targets": [{"id": "T1"}]}))
    (d / "requirements.json").write_text(json.dumps({"requirements": []}))
    (d / "catalogue.json").write_text(json.dumps({
        "mode": "catalogue", "area": {"id": "cart"}, "url": URL,
        "items": [{"id": "TC011", "name": "Verify the website logo"}, {"id": "TC001", "name": "Open the page URL"}],
        "behaviours": [
            {"id": "OBS-1", "element": "Logo ", "action": "none", "kind": "display",
             "result": 'The logo "DRB Car Spares" links to https://shop.test/', "text": '"Logo": the logo "DRB Car Spares".'},
            {"id": "OBS-2", "element": "here", "action": "click", "kind": "navigation",
             "result": 'Opens the homepage with title "Home"', "text": 'Click "here": opens the homepage.'}]}))
    return d


# ----------------------------------------------------------------------------------------------------------------------
# the suite follows the user's decisions
# ----------------------------------------------------------------------------------------------------------------------
def test_saving_decisions_builds_the_pages_suite_and_reset_takes_cases_out(tmp_path):
    d = _first_run(tmp_path)
    out = ur.apply_decisions(d, {"C1": "approve", "C2": "reject", "C3": "approve"})
    assert out["suite"] == {"approved": 2, "rejected": 1}
    suite = retest.load_suite("unit", "cart", URL, tmp_path)
    assert retest.suite_path("unit", "cart", URL, tmp_path).parent.name == ".suites"  # the UI skips dot folders
    assert [(c["id"], c["decision"]) for c in retest.suite_cases(suite)] == [("C1", "approved"), ("C2", "rejected"), ("C3", "approved")]
    assert {b["id"] for b in retest.known_behaviours(suite)} == {"OBS-1", "OBS-2"}  # both decided (approved / rejected)
    assert retest.suite_commit(suite) == "aaaaaaaaaa11"
    ur.apply_decisions(d, {"C1": "reset", "C2": "reset", "C3": "reset"})
    assert retest.load_suite("unit", "cart", URL, tmp_path) is None  # nothing decided: no suite


def test_the_same_page_with_or_without_slash_is_one_suite():
    assert retest.suite_key("cart", URL) == retest.suite_key("cart", "https://shop.test/checkout/cart") == "cart__checkout-cart"
    assert retest.suite_key("homepage", "https://shop.test") == retest.suite_key("homepage", "https://shop.test/") == "homepage__home"


# ----------------------------------------------------------------------------------------------------------------------
# what changed
# ----------------------------------------------------------------------------------------------------------------------
def test_behaviours_are_new_changed_or_the_same_by_element_action_and_the_pages_own_words():
    known = [{"id": "OBS-1", "run": "r0", "element": "Logo", "action": "none", "result": 'logo "DRB" links to https://s.test/'},
             {"id": "OBS-2", "run": "r0", "element": "here", "action": "click", "result": 'opens the page "Home"'}]
    seen = [{"id": "OBS-1", "element": "Logo ", "action": "none", "result": 'The logo image "DRB" is a link to https://s.test/'},
            {"id": "OBS-2", "element": "Here", "action": "click", "result": 'opens the page "Welcome"'},
            {"id": "OBS-3", "element": "Brands", "action": "click", "result": 'opens "Our Brands"'}]
    diff = retest.diff_behaviours(seen, known)
    assert [b["id"] for b in diff["same"]] == ["OBS-1"]  # other words, same page texts and URLs
    assert [b["id"] for b in diff["changed"]] == ["OBS-2"] and diff["changed"][0]["before"] == 'opens the page "Home"'
    assert [b["id"] for b in diff["new"]] == ["OBS-3"]


def test_code_changes_are_kept_only_when_they_reach_this_page():
    reqs = [{"text": "Mini cart template changed", "pages": ["/checkout/cart/", "/"], "code": ["a.phtml:1-2@x"]},
            {"text": "Account form changed", "pages": ["/customer/account/create"]},
            {"text": "Cart totals changed", "pages": ["/checkout/cart"]}]
    got = retest.changes_for_page(reqs, URL)
    assert [(c["id"], c["text"]) for c in got] == [("CHG-1", "Mini cart template changed"), ("CHG-2", "Cart totals changed")]
    assert retest.same_commit("aaaaaaaaaa11", "aaaaaaaaaa1122") and not retest.same_commit("aaaaaaaaaa", None)


# ----------------------------------------------------------------------------------------------------------------------
# the retest
# ----------------------------------------------------------------------------------------------------------------------
def _fakes(calls, behaviours, changes=()):
    def explorer(d, **kw):
        return {"ok": True, "behaviours": behaviours}

    def executor(run_dir, **kw):
        calls["executed"] = (run_dir, kw)
        ids = [c["id"] for c in json.loads((run_dir / "cases.json").read_text())["cases"]]
        return {"counts": {"pass": len(ids)}, "cases": [{"id": i, "verdict": "pass", "reason": "ok"} for i in ids]}

    def code_diff(project, from_commit, url):
        calls["code_from"] = from_commit
        return {"from": from_commit, "to": "bbbbbbbbbb22", "changes": list(changes)}

    def pipeline(project, url, task, expected, **kw):
        calls["expected"] = expected
        d = kw["out_base"] / project / kw["run_id"]
        (d / "cases.json").write_text(json.dumps({"cases": []}))
        return {"run_dir": str(d)}

    return dict(explorer=explorer, executor=executor, code_diff=code_diff, pipeline=pipeline)


def test_a_retest_runs_the_approved_cases_and_designs_only_what_changed(tmp_path):
    first = _first_run(tmp_path)
    ur.apply_decisions(first, {"C1": "approve", "C2": "reject", "C3": "approve"})
    calls = {}
    seen = [{"id": "OBS-1", "element": "Logo", "action": "none", "result": 'Logo "DRB Car Spares" links to https://shop.test/',
             "text": "logo"},
            {"id": "OBS-2", "element": "here", "action": "click", "result": 'Opens the homepage with title "Home"', "text": "here"},
            {"id": "OBS-3", "element": "Brands", "action": "click", "result": 'Opens "Our Brands"', "text": 'Click "Brands": brands page.'}]
    res = cat.run_catalogue("unit", "https://shop.test", "cart", out_base=tmp_path, run_id="20261217-090000-catalogue-cart",
                            allow_hosts=("shop.test",),
                            **_fakes(calls, seen, [{"id": "CHG-1", "text": "Mini cart changed", "code": ["m.phtml:3-4@bbbbbbbbbb"]}]))
    d = tmp_path / "unit" / "20261217-090000-catalogue-cart"
    meta = res["catalogue"]
    assert meta["mode"] == "retest" and meta["suite"]["approved"] == 2 and meta["suite"]["rejected"] == 1

    # the approved cases ran again, on a copy of their run's files; the rejected one did not
    run_dir, kw = calls["executed"]
    assert run_dir == d / "previous" / first.name and kw["project"] == "unit" and kw["allow_hosts"] == ("shop.test",)
    assert [c["id"] for c in json.loads((run_dir / "cases.json").read_text())["cases"]] == ["C1", "C3"]
    assert (run_dir / "ui_map.json").is_file()
    prev = json.loads((d / "previous.json").read_text())
    assert prev["cases"] == 2 and prev["counts"] == {"pass": 2} and prev["rejected_not_run"] == 1
    assert not (first / "execution.json").exists()  # the earlier run's own results are untouched

    # new cases only for what changed: the new behaviour, the code change, rows not decided before
    assert calls["code_from"] == "aaaaaaaaaa11"
    assert meta["behaviour_diff"]["new"] == ["OBS-3"] and [s["id"] for s in meta["behaviour_diff"]["same"]] == ["OBS-1", "OBS-2"]
    assert "[OBS-3]" in calls["expected"] and "[OBS-1]" not in calls["expected"] and "[OBS-2]" not in calls["expected"]
    assert "[CHG-1] (code changed since the last test) Mini cart changed" in calls["expected"]
    assert meta["items"]  # catalogue rows are not tracked by past decision: every row stays eligible on a retest


def test_a_retest_with_nothing_changed_designs_nothing(tmp_path, monkeypatch):
    first = _first_run(tmp_path)
    ur.apply_decisions(first, {"C1": "approve", "C2": "approve"})
    real = cat.select_items
    monkeypatch.setattr(cat, "select_items", lambda *a, **k: {**real(*a, **k), "chosen": []})
    calls = {}
    seen = [{"id": "OBS-1", "element": "Logo", "action": "none", "result": 'Logo "DRB Car Spares" links to https://shop.test/'}]
    fakes = _fakes(calls, seen)
    fakes["pipeline"] = lambda *a, **k: (_ for _ in ()).throw(AssertionError("nothing to design"))
    res = cat.run_catalogue("unit", "https://shop.test", "cart", out_base=tmp_path, run_id="r2", **fakes)
    assert res["nothing_new"] is True and "executed" in calls and res["catalogue"]["previous"]["cases"] == 2


def test_fresh_ignores_the_suite(tmp_path):
    first = _first_run(tmp_path)
    ur.apply_decisions(first, {"C1": "approve"})
    calls = {}
    res = cat.run_catalogue("unit", "https://shop.test", "cart", out_base=tmp_path, run_id="r3", fresh=True,
                            **_fakes(calls, [{"id": "OBS-1", "element": "Logo", "action": "none", "result": "x", "text": "logo"}]))
    assert res["catalogue"]["mode"] == "catalogue" and "executed" not in calls and "[OBS-1]" in calls["expected"]


def test_a_case_no_longer_approved_in_its_run_is_left_out(tmp_path):
    first = _first_run(tmp_path)
    ur.apply_decisions(first, {"C1": "approve", "C3": "approve"})
    suite = retest.load_suite("unit", "cart", URL, tmp_path)
    data = json.loads((first / "cases.json").read_text())  # C3 edited by hand back to an automatic status
    data["cases"][2]["review"]["status"] = "pending_review"
    (first / "cases.json").write_text(json.dumps(data))
    new = tmp_path / "unit" / "r4"
    new.mkdir()
    rows = retest.prepare_previous(new, suite)
    assert rows[0]["cases"] == ["C1"] and rows[0]["left_out"] == [{"id": "C3", "why": "no longer approved (pending_review)"}]


def _git_repo(d, commits: int):
    d.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=d, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.test"], cwd=d, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=d, check=True)
    for i in range(commits):
        (d / "f.txt").write_text(str(i))
        subprocess.run(["git", "add", "."], cwd=d, check=True)
        subprocess.run(["git", "commit", "-q", "-m", str(i)], cwd=d, check=True)
    return d


def test_a_one_commit_mirror_is_flagged_as_shallow_not_as_unchanged(tmp_path):
    # Seen live: `car`'s git mirror holds exactly one commit, so `same_commit` is vacuously always true and the
    # code-diff retest path never had anything to compare -- that is a mirror limit, not a "nothing changed" finding.
    one = _git_repo(tmp_path / "one", 1)
    many = _git_repo(tmp_path / "many", 3)
    assert retest._mirror_has_one_commit(one) is True
    assert retest._mirror_has_one_commit(many) is False
    assert retest._mirror_has_one_commit(None) is False
    assert retest._mirror_has_one_commit(tmp_path / "does-not-exist") is False
