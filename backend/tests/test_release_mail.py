"""Release go-ahead mail: mail content, verdict, recipient rules and the Jenkins send (no network, no real mail)."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import release_mail as rm  # noqa: E402

SECRET_TC = "TC_SECRET_9999"
REAL_SENDER_KNOWN = rm.sender_known


@pytest.fixture(autouse=True)
def _sender_is_known(monkeypatch):
    """Other tests do not ask Jira/Jenkins; the sender-check tests below call REAL_SENDER_KNOWN."""
    monkeypatch.setattr(rm, "sender_known", lambda e: True)


def build(product, num, rc_pkg, passed, failed, unk=5, minute=0, job="v2", ne=3, na=10, release_pkg="6.17"):
    return dict(product=product, build_number=num, built_at=f"2026-12-0{1 + minute // 60 % 9}T0{minute % 10}:00:00", pass_count=passed, fail_count=failed,
                known_count=failed - unk, unknown_count=unk, ne_count=ne, na_count=na, report_url=f"https://j/{job}/{num}/", pass_pct=0,
                packages=[f"nd.x.{release_pkg}.{rc_pkg}"], devices=[dict(total=passed + failed + ne + na, not_executed=ne, not_applicable=na, services=["a", "b"])])


def runs(product, release, rc, passed, failed, count=3, start=100, unk=5, job="v2"):
    return [build(product, start + i, rc, passed + i, failed - i, unk=unk, minute=i, release_pkg=release, job=job) for i in range(count)]


def report_for(tcs_before, tcs_now):
    def side(tcs):
        d = {}
        for tid, st in tcs.items():
            d.setdefault(st, {}).setdefault("svc", []).append({"tc_id": tid})
        return {c: d.get(c, {}) for c in rm.CATS}
    b, n = side(tcs_before), side(tcs_now)
    out = {f"rc1_{c}_by_service": v for c, v in b.items()}
    out.update({f"{c}_by_service": v for c, v in n.items()})
    out["overview"] = dict(total=1000, not_executed=3, not_applicable=10)
    return out


@pytest.fixture
def fake(monkeypatch, tmp_path):
    monkeypatch.setattr(rm, "PREVIEW_DIR", str(tmp_path / "previews"))
    state = dict(builds={}, tickets=[], reports=0)

    def get(path):
        if path.startswith("/build-log"):
            rel = path.split("q=")[1]
            return {"builds": state["builds"].get(rel, [])}
        if path.startswith("/release-tickets"):
            if state["tickets"] is None: raise rm.ReleaseMailError("down")
            return {"tickets": state["tickets"]}
        raise AssertionError(path)

    def report(platform, bb, rb):
        state["reports"] += 1
        before = {SECRET_TC: "pass", "T2": "pass", "T3": "known_fail"}
        now = {SECRET_TC: "pass", "T2": "pass", "T3": "pass"}
        return report_for(before, now)

    monkeypatch.setattr(rm, "get", get)
    monkeypatch.setattr(rm, "report", report)
    monkeypatch.setattr(rm, "HIGHLIGHT_DIR", str(tmp_path / "none"))
    return state


def two_platform_state(fake, pass_now=930, fail_now=70):
    fake["builds"]["6.17"] = (runs("BAGHEERA3_NA", "6.17", "rc.2", 925, 75, start=50) + runs("BAGHEERA3_NA", "6.17", "rc.3", pass_now, fail_now, start=100)
                              + runs("KRAIT2_NA", "6.17", "rc.2", 925, 75, start=250) + runs("KRAIT2_NA", "6.17", "rc.3", pass_now, fail_now, start=300))
    fake["builds"]["6.16"] = runs("BAGHEERA3_NA", "6.16", "rc.4", 920, 80, start=10, job="v1") + runs("KRAIT2_NA", "6.16", "rc.4", 920, 80, start=20, job="v1")
    fake["tickets"] = [dict(key="DT-1", summary="Fix a thing", issue_type="Bug", status="Closed", labels=[]),
                       dict(key="DT-2", summary="CLONE - New thing", issue_type="Story", status="Integration Tested", labels=[])]


# ---------------------------------------------------------------- the mail
def test_go_ahead_two_platforms_no_test_ids(fake):
    two_platform_state(fake)
    p = [(l, *rm.C.PLATFORM_TABLE[l]) for l in ("D450 US", "D215 US")]
    res = rm.build_simple("6.17", "rc.3", p, None, "S Shankar")
    assert res["go"] is True and res["verdict"] == "Go-Ahead"
    assert res["subject"].startswith("[GO] x.6.17.rc.3 | D450 US 9")
    assert "Test Automation result" in res["subject"]
    assert SECRET_TC not in res["html"] and SECRET_TC not in str(res)
    assert "S Shankar" in res["html"] and "Needs review" not in res["html"].split("Release Information")[0]
    assert all(c["met"] for c in res["checks"])
    # section order from the handoff
    order = ["Release Information", "Overview", "Results", "Test Automation Statistics", "Compared with the previous RC",
             "Compared with the previous release", "What is in this release", "Sign-off Criteria"]
    pos = [res["html"].index(s) for s in order]
    assert pos == sorted(pos)
    assert "2 tickets: 1 bug fixes and 1 features" in res["html"]
    assert res["highlights_source"] == "first Story/Task tickets"


def test_failing_release_needs_review(fake):
    two_platform_state(fake, pass_now=800, fail_now=200)
    p = [("D450 US", *rm.C.PLATFORM_TABLE["D450 US"])]
    res = rm.build_simple("6.17", "rc.3", p, None, "X")
    assert res["go"] is False and res["subject"].startswith("[REVIEW]")
    assert any(not c["met"] for c in res["checks"])
    assert "Needs review" in res["html"]


def test_open_ticket_blocks_go(fake):
    two_platform_state(fake)
    fake["tickets"][0]["status"] = "In Progress"
    res = rm.build_simple("6.17", "rc.3", [("D450 US", "BAGHEERA3_NA", "B3_US")], None, "X")
    assert res["go"] is False


def test_rc1_compares_only_with_previous_release(fake):
    fake["builds"]["6.17"] = runs("BAGHEERA3_NA", "6.17", "rc.1", 930, 70)
    fake["builds"]["6.16"] = runs("BAGHEERA3_NA", "6.16", "rc.3", 920, 80, job="v1") + runs("BAGHEERA3_NA", "6.16", "rc.4", 925, 75, start=900, job="v1")
    fake["tickets"] = []
    res = rm.build_simple("6.17", "rc.1", [("D450 US", "BAGHEERA3_NA", "B3_US")], None, "X")
    assert "6.16.rc.4" in res["html"] and "6.16.rc.3" not in res["html"]
    assert "Compared with the previous RC" not in res["html"]
    assert fake["reports"] == 1


def test_no_baseline_degrades_to_na(fake):
    fake["builds"]["6.0"] = runs("BAGHEERA3_NA", "6.0", "rc.1", 930, 70)
    fake["tickets"] = None
    w = []
    res = rm.build_simple("6.0", "rc.1", [("D450 US", "BAGHEERA3_NA", "B3_US")], None, "X", w)
    assert "n/a" in res["html"] and fake["reports"] == 0
    assert any("release tickets unavailable" in x for x in res["warnings"])
    assert res["verdict"] in ("Go-Ahead", "Needs review")


def test_platform_without_runs_is_dropped_with_warning(fake):
    two_platform_state(fake)
    fake["builds"]["6.17"] = [b for b in fake["builds"]["6.17"] if b["product"] == "BAGHEERA3_NA"]
    p = [("D450 US", "BAGHEERA3_NA", "B3_US"), ("D215 US", "KRAIT2_NA", "K2_US")]
    res = rm.build_simple("6.17", "rc.3", p, None, "X")
    assert [x["label"] for x in res["platforms"]] == ["D450 US"]
    assert any("D215 US" in w for w in res["warnings"])
    with pytest.raises(rm.ReleaseMailError):
        rm.build_simple("6.17", "rc.9", p, None, "X")


def test_four_platforms_render(fake):
    two_platform_state(fake)
    fake["builds"]["6.17"] += runs("KRAIT_NA", "6.17", "rc.3", 930, 70, start=400) + runs("KRAIT_UK", "6.17", "rc.3", 930, 70, start=500)
    fake["builds"]["6.16"] += runs("KRAIT_NA", "6.16", "rc.4", 920, 80, start=40, job="v1") + runs("KRAIT_UK", "6.16", "rc.4", 920, 80, start=60, job="v1")
    four = ["D450 US", "D215 US", "D210 US", "D210 UK"]
    p = [(l, *rm.C.PLATFORM_TABLE[l]) for l in four]
    res = rm.build_simple("6.17", "rc.3", p, None, "X")
    assert [x["label"] for x in res["platforms"]] == four


def test_typed_highlights_win_and_are_escaped(fake):
    two_platform_state(fake)
    hl = rm.clean_highlights([{"key": "DT-9", "area": "Wi-Fi <b>", "before": "Slow", "now": "Fast ${x}"}, {"key": "", "area": "", "before": "", "now": ""}])
    res = rm.build_simple("6.17", "rc.3", [("D450 US", "BAGHEERA3_NA", "B3_US")], hl, "X")
    assert res["highlights_source"] == "typed in the tab"
    assert "Wi-Fi &lt;b&gt;" in res["html"] and "Wi-Fi <b>" not in res["html"] and "What changed" in res["html"]


def test_highlight_fallback_order(fake, tmp_path):
    two_platform_state(fake)
    fake["tickets"][1]["labels"] = ["release-highlight"]
    res = rm.build_simple("6.17", "rc.3", [("D450 US", "BAGHEERA3_NA", "B3_US")], None, "X")
    assert res["highlights_source"] == "tickets labelled release-highlight"
    d = tmp_path / "hl"; d.mkdir()
    (d / "highlights_6.17.rc.3.json").write_text('[{"key":"A","area":"Area","before":"b","now":"n"}]')
    rm.HIGHLIGHT_DIR = str(d)
    res = rm.build_simple("6.17", "rc.3", [("D450 US", "BAGHEERA3_NA", "B3_US")], None, "X")
    assert res["highlights_source"].startswith("saved highlights file")


def test_clean_highlights_rules():
    with pytest.raises(rm.ReleaseMailError): rm.clean_highlights([{"area": "x", "before": "", "now": "y"}])
    with pytest.raises(rm.ReleaseMailError): rm.clean_highlights([{"area": "x", "before": "y", "now": "z"}] * 16)


# ---------------------------------------------------------------- inputs
def test_input_validation():
    assert rm.check_inputs("6.17", "RC.3", ["D450 US"])[:2] == ("6.17", "rc.3")
    for rel, rc, pl in [("6", "rc.3", ["D450 US"]), ("6.17", "3", ["D450 US"]), ("6.17", "rc.0", ["D450 US"]), ("6.17", "rc.3", []), ("6.17", "rc.3", ["X"]), ("../6", "rc.1", ["D450 US"])]:
        with pytest.raises(rm.ReleaseMailError): rm.check_inputs(rel, rc, pl)


def test_name_from_email():
    assert rm.name_from_email("s.shankar@netradyne.com") == "S Shankar"
    assert rm.name_from_email("jane_doe2@netradyne.com") == "Jane Doe2"
    assert rm.clean_name("  S   Shankar ") == "S Shankar"
    for bad in ["", "<b>x</b>", "a" * 61, "x ${y}"]:
        with pytest.raises(rm.ReleaseMailError): rm.clean_name(bad)


@pytest.mark.parametrize("addr,ok", [("a.b@netradyne.com", True), ("A.B@NetRadyne.com", True), ("a@netradyne.com.evil.io", False), ("a@evil.com", False),
                                      ("a@netradyne.co", False), ("a@sub.netradyne.com", False), ("a b@netradyne.com", False), ("a@netradyne.com,b@evil.com", False),
                                      ("", False), ("netradyne.com", False), ("a@netradyne.com\nBcc: x@evil.com", False)])
def test_valid_email(addr, ok):
    assert rm.valid_email(addr) is ok


def test_check_recipients_adds_nothing():
    assert rm.check_recipients([" a@netradyne.com ", "A@netradyne.com", "b@netradyne.com", ""]) == ["a@netradyne.com", "b@netradyne.com"]
    for bad in ([], [""], ["a@evil.com"], ["a@netradyne.com", "b@gmail.com"], "a@netradyne.com"):
        with pytest.raises(rm.ReleaseMailError): rm.check_recipients(bad)


# ---------------------------------------------------------------- sending
class FakeResp:
    def __init__(self, code, headers=None): self.status_code, self.headers = code, headers or {}


@pytest.fixture
def previewed(fake, monkeypatch):
    two_platform_state(fake)
    monkeypatch.setenv("JENKINS_USER", "svc"); monkeypatch.setenv("JENKINS_TOKEN", "tok-SECRET")
    return rm.make_preview("6.17", "rc.3", ["D450 US"], [{"key": "DT-1", "area": "A", "before": "b", "now": "Cost is ${price}"}], "s.shankar@netradyne.com", "")


def test_preview_keeps_sender_name_and_ist(previewed):
    assert previewed["sender_name"] == "S Shankar" and previewed["generated_at_ist"].endswith("IST") and "S Shankar" in previewed["html"]
    assert previewed["thresholds"]["approved"] is False and len(previewed["preview_id"]) == 32


def test_send_posts_only_to_given_recipients(previewed, monkeypatch):
    seen = {}

    def post(url, data, auth, **kw):
        seen.update(url=url, data=data, auth=auth, kw=kw)
        return FakeResp(201, {"Location": "https://build-device.netradyne.info/queue/item/7/"})
    import requests
    monkeypatch.setattr(requests, "post", post)
    r = rm.send_mail(previewed["preview_id"], ["s.shankar@netradyne.com"], True, False)
    assert r["status"] == "queued" and r["recipients"] == ["s.shankar@netradyne.com"]
    assert seen["data"]["MAIL_TO"] == "s.shankar@netradyne.com"
    assert "${" not in seen["data"]["MAIL_BODY"] and "&#36;{price}" in seen["data"]["MAIL_BODY"]
    assert seen["data"]["MAIL_SUBJECT"] == previewed["subject"]
    assert seen["url"].endswith("/job/Build_Report_Mailer/buildWithParameters") and seen["auth"] == ("svc", "tok-SECRET")
    assert "tok-SECRET" not in str(r)


def test_send_refuses_without_confirm_or_bad_address(previewed, monkeypatch):
    import requests
    monkeypatch.setattr(requests, "post", lambda *a, **k: pytest.fail("must not reach Jenkins"))
    with pytest.raises(rm.ReleaseMailError): rm.send_mail(previewed["preview_id"], ["s.shankar@netradyne.com"], False, False)
    with pytest.raises(rm.ReleaseMailError): rm.send_mail(previewed["preview_id"], ["s.shankar@netradyne.com", "x@evil.com"], True, False)
    with pytest.raises(rm.ReleaseMailError): rm.send_mail("0" * 32, ["s.shankar@netradyne.com"], True, False)
    with pytest.raises(rm.ReleaseMailError): rm.send_mail("../../etc/passwd", ["s.shankar@netradyne.com"], True, False)


def test_needs_review_needs_acknowledgement(fake, monkeypatch):
    two_platform_state(fake, pass_now=800, fail_now=200)
    monkeypatch.setenv("JENKINS_USER", "svc"); monkeypatch.setenv("JENKINS_TOKEN", "t")
    pv = rm.make_preview("6.17", "rc.3", ["D450 US"], [], "s.shankar@netradyne.com", "S Shankar")
    assert pv["go"] is False
    import requests
    calls = []
    monkeypatch.setattr(requests, "post", lambda *a, **k: calls.append(1) or FakeResp(201))
    with pytest.raises(rm.ReleaseMailError): rm.send_mail(pv["preview_id"], ["s.shankar@netradyne.com"], True, False)
    assert not calls
    assert rm.send_mail(pv["preview_id"], ["s.shankar@netradyne.com"], True, True)["status"] == "queued"


@pytest.mark.parametrize("resp,status", [(FakeResp(403), "failed"), (FakeResp(302, {"Location": "login"}), "failed"), (FakeResp(500), "failed")])
def test_jenkins_failures_are_reported(previewed, monkeypatch, resp, status):
    import requests
    monkeypatch.setattr(requests, "post", lambda *a, **k: resp)
    r = rm.send_mail(previewed["preview_id"], ["s.shankar@netradyne.com"], True, False)
    assert r["status"] == status and r["recipients"] == ["s.shankar@netradyne.com"] and r["detail"]


def test_missing_credentials_reported_without_values(previewed, monkeypatch):
    monkeypatch.delenv("JENKINS_TOKEN")
    r = rm.send_mail(previewed["preview_id"], ["s.shankar@netradyne.com"], True, False)
    assert r["status"] == "failed" and "JENKINS_TOKEN" in r["detail"]


def test_report_fetch_is_cached_and_serial(monkeypatch, tmp_path):
    monkeypatch.setattr(rm, "CACHE_DIR", str(tmp_path)); monkeypatch.setattr(rm.C, "REPORT_GAP_SEC", 0.0)
    n = []

    class R:
        def __enter__(s): return s
        def __exit__(s, *a): pass
        def read(s): return b'{"ok": 1}'
    monkeypatch.setattr(rm.urllib.request, "urlopen", lambda *a, **k: n.append(1) or R())
    bb, rb = dict(build_number=1, report_url="u1"), dict(build_number=2, report_url="u2")
    assert rm.report("B3_US", bb, rb) == {"ok": 1} and rm.report("B3_US", bb, rb) == {"ok": 1}
    assert len(n) == 1
    rb2 = dict(build_number=2, report_url="other-job-url")      # same numbers, different Jenkins job: not the same cache entry
    rm.report("B3_US", bb, rb2)
    assert len(n) == 2


def test_no_data_message_names_what_exists(fake):
    two_platform_state(fake)
    with pytest.raises(rm.ReleaseMailError) as e:
        rm.build_simple("6.17", "rc.3", [("D210 US", "KRAIT_NA", "K1_US")], None, "X")
    assert "D210 US" in str(e.value) and "D450 US, D215 US" in str(e.value)
    with pytest.raises(rm.ReleaseMailError) as e:
        rm.build_simple("6.17", "rc.9", [("D450 US", "BAGHEERA3_NA", "B3_US")], None, "X")
    assert "rc.2, rc.3" in str(e.value)


# ---------------------------------------------------------------- waiving failed checks
P1 = [("D450 US", "BAGHEERA3_NA", "B3_US")]


def failing(fake):
    two_platform_state(fake, pass_now=800, fail_now=200)
    return rm.build_simple("6.17", "rc.3", P1, None, "S Shankar")


def test_waiving_failed_checks_flips_verdict_and_keeps_them_visible(fake):
    base = failing(fake)
    failed = base["failed"]
    assert base["go"] is False and failed and base["accepted"] == []
    res = rm.build_simple("6.17", "rc.3", P1, None, "S Shankar", waive_checks=failed)
    assert res["go"] is True and res["verdict"] == "Go-Ahead" and res["subject"].startswith("[GO] ")
    head = res["html"].split("Release Information")[0]
    assert "Go-Ahead" in head and "Needs review" not in head
    assert "Go-Ahead" in res["html"].split("Release Information")[1].split("Overview")[0]
    assert res["accepted"] == failed
    for c in res["checks"]:
        if c["check"] in failed: assert c["waived"] and not c["met"]
    table = res["html"].split("Sign-off Criteria")[1]
    assert table.count(">Accepted<") == len(failed)
    assert table.count("&#10003; Yes") == len([c for c in res["checks"] if c["met"]])
    assert f"Accepted by S Shankar despite not meeting:" in res["html"]
    for name in failed: assert rm.esc(name) in res["html"]


def test_partial_waiver_stays_needs_review(fake):
    base = failing(fake)
    assert len(base["failed"]) > 1
    res = rm.build_simple("6.17", "rc.3", P1, None, "X", waive_checks=base["failed"][:1])
    assert res["go"] is False and res["subject"].startswith("[REVIEW]") and len(res["accepted"]) == 1


def test_waiving_a_check_that_did_not_fail_is_rejected(fake):
    base = failing(fake)
    ok_name = next(c["check"] for c in base["checks"] if c["met"])
    with pytest.raises(rm.ReleaseMailError): rm.build_simple("6.17", "rc.3", P1, None, "X", waive_checks=[ok_name])
    with pytest.raises(rm.ReleaseMailError): rm.build_simple("6.17", "rc.3", P1, None, "X", waive_checks=["not a check"])
    two_platform_state(fake)       # passing release: nothing can be waived
    with pytest.raises(rm.ReleaseMailError): rm.build_simple("6.17", "rc.3", P1, None, "X", waive_checks=[ok_name])


def test_no_waiver_is_the_old_behaviour(fake):
    failing(fake)
    a = rm.build_simple("6.17", "rc.3", P1, None, "X")
    b = rm.build_simple("6.17", "rc.3", P1, None, "X", waive_checks=[])
    assert a["html"] == b["html"] and a["subject"] == b["subject"] and a["go"] is False
    assert ">Accepted<" not in a["html"] and "Accepted by" not in a["html"]


def test_sent_mail_equals_previewed_waived_mail(fake, monkeypatch):
    base = failing(fake)
    monkeypatch.setenv("JENKINS_USER", "svc"); monkeypatch.setenv("JENKINS_TOKEN", "t")
    pv = rm.make_preview("6.17", "rc.3", ["D450 US"], [], "s.shankar@netradyne.com", "S Shankar", waive_checks=base["failed"])
    assert pv["go"] is True and pv["accepted"] == base["failed"]
    import requests
    seen = {}
    monkeypatch.setattr(requests, "post", lambda url, data, **k: seen.update(data) or FakeResp(201))
    r = rm.send_mail(pv["preview_id"], ["s.shankar@netradyne.com"], True, False)   # Go-Ahead: no extra acknowledgement needed
    assert r["status"] == "queued" and r["verdict"] == "Go-Ahead"
    assert seen["MAIL_SUBJECT"] == pv["subject"] and seen["MAIL_BODY"] == pv["html"].replace("${", "&#36;{")
    assert seen["MAIL_TO"] == "s.shankar@netradyne.com"
    assert ">Accepted<" in seen["MAIL_BODY"]


def test_unenforced_run_check_is_not_a_blocking_failure(fake, monkeypatch):
    two_platform_state(fake)
    monkeypatch.setattr(rm.C, "RUN_MIN", 100.0); monkeypatch.setattr(rm.C, "RUN_MIN_ENFORCED", False)
    res = rm.build_simple("6.17", "rc.3", P1, None, "X")
    run = next(c for c in res["checks"] if c["check"].startswith("Applicable tests were run"))
    assert not run["met"] and not run["blocks"] and res["go"] is True and res["failed"] == []
    with pytest.raises(rm.ReleaseMailError): rm.build_simple("6.17", "rc.3", P1, None, "X", waive_checks=[run["check"]])


# ---------------------------------------------------------------- automatic highlight draft
def test_parse_draft_keeps_only_listed_tickets_and_fills_missing_before():
    txt = 'Here you go:\n[{"key":"DT-1","area":"Wi-Fi","before":"","now":"Stays connected"},{"key":"DT-99","area":"x","before":"y","now":"z"},{"key":"DT-1","area":"dup","before":"a","now":"b"},{"key":"DT-2","area":"","before":"a","now":"b"}]'
    out = rm.parse_draft(txt, {"DT-1", "DT-2"})
    assert out == [dict(key="DT-1", area="Wi-Fi", before=rm.C.NOT_STATED, now="Stays connected")]
    for bad in ("no json", "[]", '[{"key":"DT-77","area":"a","before":"b","now":"c"}]', "[not json]"):
        with pytest.raises(rm.ReleaseMailError): rm.parse_draft(bad, {"DT-1"})


def test_draft_uses_claude_cli_without_tools_and_skips_bugs(fake, monkeypatch):
    import subprocess
    two_platform_state(fake)
    fake["tickets"] += [dict(key="DT-3", summary="nd_vdm unification", issue_type="Task", status="Closed", labels=[])]
    monkeypatch.setattr(rm, "get", lambda path: ({"tickets": fake["tickets"]} if path.startswith("/release-tickets?") else {"DT-2": [dict(title="DT-2: add thing", status="MERGED")]}))
    seen = {}

    def run(cmd, **kw):
        seen.update(cmd=cmd, kw=kw)
        out = '[{"key":"DT-2","area":"New thing","before":"Not described in the ticket","now":"It works"}]'
        return subprocess.CompletedProcess(cmd, 0, stdout='{"result": ' + __import__("json").dumps(out) + "}", stderr="")
    monkeypatch.setattr(subprocess, "run", run)
    res = rm.draft_highlights("6.17", "rc.3")
    assert res["highlights"][0]["key"] == "DT-2" and res["unclear"] == ["DT-2"] and res["considered"] == 2
    prompt = seen["cmd"][2]
    assert "DT-2 | Story | New thing" in prompt and "add thing" in prompt and "DT-1 |" not in prompt   # bug excluded
    assert seen["cmd"][seen["cmd"].index("--tools") + 1] == "" and seen["kw"]["stdin"] == subprocess.DEVNULL


def test_draft_failures_are_user_messages(fake, monkeypatch):
    import subprocess
    two_platform_state(fake)
    monkeypatch.setattr(rm, "get", lambda path: ({"tickets": fake["tickets"]} if path.startswith("/release-tickets?") else {}))
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="secret detail"))
    with pytest.raises(rm.ReleaseMailError) as e: rm.draft_highlights("6.17", "rc.3")
    assert "secret detail" not in str(e.value)
    fake["tickets"] = [dict(key="DT-1", summary="x", issue_type="Bug", status="Closed", labels=[])]
    with pytest.raises(rm.ReleaseMailError): rm.draft_highlights("6.17", "rc.3")


# ---------------------------------------------------------------- sender check
class Resp:
    def __init__(self, code=200, data=None): self.status_code, self._d, self.ok = code, data, 200 <= code < 300
    def json(self): return self._d


@pytest.fixture
def directories(monkeypatch):
    import requests
    for k, v in dict(JIRA_BASE_URL="https://jira.example", JIRA_EMAIL="svc", JIRA_API_TOKEN="t", JENKINS_USER="svc", JENKINS_TOKEN="t").items(): monkeypatch.setenv(k, v)
    rm._SENDER_OK.clear()
    st = dict(jira=Resp(200, []), jenkins=Resp(404), calls=[])

    def get(url, **kw):
        st["calls"].append(url)
        r = st["jira"] if "jira.example" in url else st["jenkins"]
        if isinstance(r, Exception): raise r
        return r
    monkeypatch.setattr(requests, "get", get)
    return st


def test_sender_known_by_jira_exact_email(directories):
    directories["jira"] = Resp(200, [{"accountType": "atlassian", "active": True, "emailAddress": "A.B@netradyne.com"}])
    assert REAL_SENDER_KNOWN("a.b@netradyne.com") is True


def test_sender_known_by_jenkins_user(directories):
    directories["jenkins"] = Resp(200, {})
    assert REAL_SENDER_KNOWN("a.b@netradyne.com") is True


def test_unknown_sender_is_refused(directories):
    with pytest.raises(rm.ReleaseMailError, match="not found in Jira or Jenkins"): REAL_SENDER_KNOWN("zz.nobody@netradyne.com")


def test_inactive_or_other_account_does_not_count(directories):
    directories["jira"] = Resp(200, [{"accountType": "atlassian", "active": False, "emailAddress": "a.b@netradyne.com"},
                                     {"accountType": "app", "active": True, "emailAddress": "a.b@netradyne.com"},
                                     {"accountType": "atlassian", "active": True, "emailAddress": "someone.else@netradyne.com"}])
    with pytest.raises(rm.ReleaseMailError): REAL_SENDER_KNOWN("a.b@netradyne.com")


def test_not_a_netradyne_address_never_reaches_the_directories(directories):
    with pytest.raises(rm.ReleaseMailError): REAL_SENDER_KNOWN("a@evil.com")
    assert directories["calls"] == []


def test_directories_down_says_so_and_does_not_accept(directories):
    import requests
    directories["jira"] = requests.ConnectionError(); directories["jenkins"] = requests.Timeout()
    with pytest.raises(rm.ReleaseMailError, match="did not answer"): REAL_SENDER_KNOWN("a.b@netradyne.com")


def test_positive_answer_is_cached(directories):
    directories["jenkins"] = Resp(200, {})
    REAL_SENDER_KNOWN("a.b@netradyne.com"); n = len(directories["calls"])
    REAL_SENDER_KNOWN("A.B@netradyne.com")
    assert len(directories["calls"]) == n


def test_preview_refuses_unknown_sender(fake, monkeypatch):
    two_platform_state(fake)
    def refuse(e): raise rm.ReleaseMailError("not found")
    monkeypatch.setattr(rm, "sender_known", refuse)
    with pytest.raises(rm.ReleaseMailError, match="not found"):
        rm.make_preview("6.17", "rc.3", ["D450 US"], [], "ghost@netradyne.com", "")


# ---------------------------------------------------------------- build picker and more platforms
def test_new_platforms_are_known_with_report_codes():
    for label, prod, code in (("D430 US", "BAGHEERA2_NA", "B2_US"), ("D450 IN", "BAGHEERA3_IN", "B3_IN"), ("D215 IN", "KRAIT2_IN", "K2_IN")):
        assert rm.C.PLATFORM_TABLE[label] == (prod, code)
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
    from scripts.rc_comparison import DEVICE_SERIALS          # the report API must know the codes too
    assert all(code in DEVICE_SERIALS for _, code in rm.C.PLATFORM_TABLE.values())


def test_list_builds_offers_latest_runs_first(fake):
    fake["builds"]["6.17"] = runs("BAGHEERA3_NA", "6.17", "rc.3", 930, 70, count=6, start=100)
    out = rm.list_builds("6.17", "rc.3", ["D450 US", "D215 US"])
    lst = out["platforms"]["D450 US"]
    assert [x["build_number"] for x in lst] == [105, 104, 103, 102] and lst[0]["latest"] and not lst[1]["latest"]      # last 4, latest first
    assert out["platforms"]["D215 US"] == []                                                                          # no runs: empty, not an error
    assert all(x["built_at_ist"].endswith("IST") and x["executed"] == 1000 for x in lst)
    assert fake["reports"] == 0


def test_chosen_build_is_the_one_shown_and_the_rest_are_the_multiple_runs(fake):
    two_platform_state(fake)
    p = [("D450 US", "BAGHEERA3_NA", "B3_US")]
    default = rm.build_simple("6.17", "rc.3", p, None, "X")
    picked = rm.build_simple("6.17", "rc.3", p, None, "X", picks={"D450 US": 100})
    assert default["platforms"][0]["build_number"] == 102 and picked["platforms"][0]["build_number"] == 100
    assert default["platforms"][0]["pass_pct"] != picked["platforms"][0]["pass_pct"]
    assert picked["platforms"][0]["nightly_runs"] == 3                      # chosen + the other two stay as the multiple-runs check
    assert str(picked["platforms"][0]["pass_pct"]) in picked["subject"]


def test_pick_outside_the_offered_runs_or_unknown_platform_is_refused(fake):
    two_platform_state(fake)
    p = [("D450 US", "BAGHEERA3_NA", "B3_US")]
    with pytest.raises(rm.ReleaseMailError, match="not one of the latest"): rm.build_simple("6.17", "rc.3", p, None, "X", picks={"D450 US": 999})
    with pytest.raises(rm.ReleaseMailError): rm.clean_picks({"D215 US": 1}, p)
    with pytest.raises(rm.ReleaseMailError): rm.clean_picks({"D450 US": "abc"}, p)
    assert rm.clean_picks({"D450 US": "102"}, p) == {"D450 US": 102}


def test_preview_passes_the_pick_through(fake):
    two_platform_state(fake)
    res = rm.make_preview("6.17", "rc.3", ["D450 US"], [], "s.shankar@netradyne.com", "S Shankar", builds={"D450 US": 100})
    assert res["platforms"][0]["build_number"] == 100


# ---------------------------------------------------------------- Claude login for "Draft with Claude"
@pytest.fixture
def token_file(tmp_path, monkeypatch):
    f = tmp_path / "worker.env"
    f.write_text('TC_WORKER_TOKEN=do-not-pass-me\nexport CLAUDE_CODE_OAUTH_TOKEN="file-token-123"\nOTHER=x\n')
    monkeypatch.setattr(rm.C, "CLAUDE_TOKEN_FILE", str(f))
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    return f


def test_login_is_read_from_the_worker_file_when_the_backend_has_none(token_file):
    env = rm._claude_env()
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "file-token-123"
    assert "do-not-pass-me" not in env.values()                                           # only the one variable is taken from the file


def test_backends_own_login_wins_and_a_missing_file_is_harmless(token_file, monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "own-token")
    assert rm._claude_env()["CLAUDE_CODE_OAUTH_TOKEN"] == "own-token"
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    monkeypatch.setattr(rm.C, "CLAUDE_TOKEN_FILE", str(tmp_path / "nope.env"))
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in rm._claude_env()


def test_cli_folder_is_put_on_path_and_the_token_reaches_only_the_command(token_file, monkeypatch):
    monkeypatch.setattr(rm.C, "CLAUDE_BIN", "/opt/x/bin/claude")
    seen = {}

    class R: returncode, stdout = 0, json.dumps({"result": json.dumps([{"key": "DT-1", "area": "A", "before": "b", "now": "n"}])})
    monkeypatch.setattr(rm, "_tickets_with_prs", lambda rel, rc: ([{"key": "DT-1"}], [{"key": "DT-1", "summary": "s", "type": "Story", "prs": []}]))
    monkeypatch.setattr(rm, "_draft_prompt", lambda rows: "p")
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: seen.update(kw) or R())
    rm.draft_highlights("6.17", "rc.3")
    assert seen["env"]["PATH"].startswith("/opt/x/bin") and seen["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "file-token-123"
    import os as _os
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in _os.environ          # not leaked into the backend's own environment


def test_failure_message_never_contains_the_token(token_file, monkeypatch, caplog):
    class R: returncode, stdout, stderr = 1, "", "file-token-123 invalid"
    monkeypatch.setattr(rm, "_tickets_with_prs", lambda rel, rc: ([{"key": "DT-1"}], [{"key": "DT-1", "summary": "s", "type": "Story", "prs": []}]))
    monkeypatch.setattr(rm, "_draft_prompt", lambda rows: "p")
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: R())
    with pytest.raises(rm.ReleaseMailError) as e: rm.draft_highlights("6.17", "rc.3")
    assert "file-token-123" not in str(e.value) and "file-token-123" not in caplog.text


# ---------------------------------------------------------------- analysis prompt for the Review items
def test_analysis_prompt_lists_review_items_with_report_links(fake):
    res = failing(fake)
    p = res["analysis_prompt"]
    assert p and res["version"] in p
    for name in res["failed"]: assert name in p                       # every Review item is named
    assert "Report: " in p and "http" in p                            # report links are in the prompt
    assert "IGNORE or TAKE SERIOUSLY" in p and "analysis only" in p
    met = [c["check"] for c in res["checks"] if c["met"]]
    for name in met: assert f"\n{name}" not in p.split("Review items to analyse")[1].split("Checks already met")[0]


def test_analysis_prompt_is_empty_when_nothing_needs_review(fake):
    two_platform_state(fake)
    res = rm.build_simple("6.17", "rc.3", P1, None, "X")
    assert res["go"] is True and res["analysis_prompt"] == ""


def test_analysis_prompt_has_no_secrets_or_addresses(fake, monkeypatch):
    monkeypatch.setenv("JENKINS_TOKEN", "do-not-pass-me")
    p = failing(fake)["analysis_prompt"]
    assert "do-not-pass-me" not in p
    assert set(__import__("re").findall(r"[\w.+-]+@[\w.-]+", p)) == {rm.C.ANALYSIS_JENKINS_USER}   # only the Jenkins user named in the config, no recipients
    assert "JENKINS_CREDENTIALS" in p and "JENKINS_TOKEN" in p          # variable NAMES only


def test_every_review_item_gets_a_specific_hint_and_its_failing_platforms(fake):
    res = failing(fake)
    p = res["analysis_prompt"]
    assert "Find the cause and say whether it matters" not in p        # no item falls back to the generic hint
    for c in res["checks"]:
        if not c["met"] and c["blocks"] and c["check"] != "All release tickets resolved or integrated":
            assert c["misses"], c["check"]                           # per-platform misses are known
            assert "Misses on: " + "  |  ".join(c["misses"]) in p      # one platform: its own result is listed


def test_rc_passes_still_pass_hint_is_matched():
    names = ["rc.2 passes still pass (95% or more)", "Unknown failures not higher than rc.2", "Applicable tests were run (98% or more)"]
    for n in names: assert any(k in n for k, _ in rm._HINTS)
    assert next(h for k, h in rm._HINTS if k in names[0]).startswith("Find the tests that passed")


def test_analysis_prompt_has_context_and_honest_caveats(fake):
    p = failing(fake)["analysis_prompt"]
    assert "If you cannot open or fetch one, say so" in p
    assert "PROPOSED, not approved" in p
    assert "Everything in this release" in p
    assert "chosen by the owner" in p


def test_questions_asked_twice_are_merged_into_one_item(fake):
    res = failing(fake)
    names = [c["check"] for c in res["checks"] if not c["met"] and c["blocks"]]
    items = rm._items([c for c in res["checks"] if not c["met"] and c["blocks"]])
    flat = [c["check"] for members, _ in items for c in members]
    assert sorted(flat) == sorted(names)                                # nothing lost, nothing repeated
    hints = [h for _, h in items]
    assert len(hints) == len(set(hints))                                # no two items share the same instruction
    for members, _ in items:                                            # the two overlapping pairs never end up in different items
        for keys in (("No drop compared with the previous RC", "passes still pass"), ("Stable across", "Every nightly run is")):
            hit = [any(k in c["check"] for k in keys) for c in members]
            if any(hit): assert all(any(k in c["check"] for k in keys) for c in members) or len(members) == 1


def test_merged_items_appear_once_in_the_prompt(fake):
    p = failing(fake)["analysis_prompt"]
    assert p.count("analysed once") <= 2
    assert p.count("Open each nightly run ONCE") <= 1 and p.count("Compare the two reports ONCE") <= 1


def test_prompt_explains_how_to_read_reports_without_a_token(fake):
    p = failing(fake)["analysis_prompt"]
    assert "How to read the reports" in p and "/test-report-summary" in p and "3 seconds apart" in p
    assert "Never print, log or paste the token" in p


def test_all_release_tickets_are_listed_not_a_truncated_subset(fake):
    p = failing(fake)["analysis_prompt"]
    assert "more; the dashboard lists them" not in p                    # the whole list fits the cap


def test_clip_cuts_at_a_word_boundary():
    assert rm._clip("short title", 70) == "short title"
    out = rm._clip("[Octo][OTA][x.6.17.rc.3] Device reboots via camera-crash path ~2 min before scheduled post", 70)
    assert out.endswith("...") and len(out) <= 73
    assert out[:-3] in "[Octo][OTA][x.6.17.rc.3] Device reboots via camera-crash path ~2 min before scheduled post"
    assert not out[:-3].endswith(" b")                                   # not the mid-word cut "... ~2 min b"
    assert rm._clip("a\nb   c", 70) == "a b c"                           # newlines and runs of spaces collapsed
    assert rm._clip("x" * 200, 10) == "x" * 10 + "..."                   # a single long word is still cut


def test_prompt_says_all_platforms_instead_of_repeating_the_result(fake):
    two_platform_state(fake, pass_now=800, fail_now=200)
    P2 = [(l, *rm.C.PLATFORM_TABLE[l]) for l in ("D450 US", "D215 US")]
    p = rm.build_simple("6.17", "rc.3", P2, None, "X")["analysis_prompt"]
    assert "Misses on: all platforms" in p
    for line in p.splitlines():
        if "Misses on:" in line: assert "|" not in line or "all platforms" not in line   # never both forms on one line
    assert "Result on every platform: D450 US" in p                      # the full result is still shown once, above
