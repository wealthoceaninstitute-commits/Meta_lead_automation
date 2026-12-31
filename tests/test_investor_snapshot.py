"""Investor Snapshot: website → own table → CRM list / client page. Leads table stays untouched."""
from datetime import date, timedelta

import pytest

from app.config import settings
from app.models import InvestorSnapshot, Lead
from app import investor_snapshot as isnap

KEY = "web-test-key"


def form(**kw):
    base = {
        "name": "Ravi Kumar", "phone": "98765 43210", "area": "Mysuru", "consent": True, "language": "kn",
        # age 30-45(4) · fall Wait(4) · ret 5-15%(3) · exp MF(3) · mind Easy withdraw(2) = 16 → Balanced
        "answers": {"age": 1, "income": 1, "goal": 0, "emerg": 1, "ins": 1, "fall": 2, "ret": 1,
                    "exp": 1, "mind": 3, "tax": 1, "sale": 1},
        "not_sure": [], "lumpsum": 500000, "sip": 10000,
        "time": {"lump_mode": "split", "t1": 20, "t2": 20, "sip_dur": 4},
        "note": "College fund by 2036", "page": "/investor-snapshot", "utm": {"utm_source": "instagram"},
        "password": "Wealth 2026",
    }
    base.update(kw)
    return base


@pytest.fixture()
def post(client, monkeypatch):
    monkeypatch.setattr(settings, "website_ingest_key", KEY)
    isnap._ip_hits.clear()
    isnap._pw_fails.clear()
    assert client.put("/investor-snapshots/settings", json={"password": "Wealth 2026"}).status_code == 200

    def _post(body, key=KEY, ip="1.2.3.4"):
        return client.post("/api/investor-snapshot", json=body,
                           headers={"X-Website-Key": key, "X-Client-IP": ip})
    return _post


def test_needs_the_website_key(client, monkeypatch):
    monkeypatch.setattr(settings, "website_ingest_key", "")
    assert client.post("/api/investor-snapshot", json=form()).status_code == 503
    monkeypatch.setattr(settings, "website_ingest_key", KEY)
    assert client.post("/api/investor-snapshot", json=form(),
                       headers={"X-Website-Key": "nope"}).status_code == 401


def test_saves_to_its_own_table_with_server_side_scoring(post, client, dbs):
    r = post(form())
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["ok"] and not j["duplicate"] and j["score"] == 16 and j["risk_type"] == "Balanced"
    row = dbs.get(InvestorSnapshot, j["id"])
    assert row.phone == "919876543210" and row.stage == "New" and row.language == "kn"
    assert row.split == {"equity": 45, "international": 5, "debt": 35, "gold_silver": 10, "reit_invit": 5}
    assert row.time_buckets["lumpsum"] == {"lt1": 100000, "y1_3": 100000, "gt3": 300000,
                                           "mode": "split", "when": None}
    assert row.time_buckets["sip_duration"] == "10+ yrs" and row.time_buckets["sip_long_term"]
    assert row.goal == "Child education" and row.flags == []
    assert row.answers["labels"]["fall"] == "Wait"
    assert not dbs.query(Lead).count()                 # the leads table is not touched


@pytest.mark.parametrize("bad, msg", [
    ({"phone": "12345"}, "mobile"), ({"phone": "5876543210"}, "mobile"),
    ({"name": " "}, "name"), ({"consent": False}, "Consent"),
    ({"answers": {"age": 9}}, "out of range"),
])
def test_validation(post, bad, msg):
    r = post(form(**bad))
    assert r.status_code == 422 and msg in r.text


def test_not_sure_flags_and_buckets(post, dbs):
    j = post(form(not_sure=["fall", "ret", "amount", "tax"],
                  answers={"age": 3, "income": 0, "goal": 4, "emerg": 2, "ins": 0, "exp": 0,
                           "mind": 0, "sale": 0})).json()
    row = dbs.get(InvestorSnapshot, j["id"])
    # age 1 + fall 3 + ret 3 + exp 1 + mind 1 = 9 → Conservative
    assert row.score == 9 and row.risk_type == "Conservative"
    assert row.lumpsum == 0 and row.sip == 0
    assert row.flags == ["Protect first", "Tax review needed", "Mentor to decide: 4"]
    assert row.mentor_to_decide == ["Amount", "Reaction to a fall", "Return choice", "Tax slab"]
    assert row.answers["labels"]["tax"] == "Not sure → mentor"


def test_one_time_lumpsum_short_term(post, dbs):
    j = post(form(time={"lump_mode": "one", "lump_dur": 1, "sip_dur": 0})).json()
    row = dbs.get(InvestorSnapshot, j["id"])
    assert row.time_buckets["lumpsum"]["y1_3"] == 500000 and row.time_buckets["lumpsum"]["gt3"] == 0
    assert row.time_buckets["lumpsum"]["when"] == "1 to 3 yrs"
    assert not row.time_buckets["sip_long_term"]


def test_same_phone_within_24h_updates_not_duplicates(post, dbs):
    a = post(form()).json()
    b = post(form(phone="+91 98765-43210", sip=20000)).json()
    assert b["duplicate"] and b["id"] == a["id"]
    assert dbs.query(InvestorSnapshot).count() == 1
    row = dbs.get(InvestorSnapshot, a["id"])
    assert row.sip == 20000 and row.submissions == 2
    assert "submitted again" in row.activity[-1]["text"]


def test_honeypot_and_rate_limit(post, dbs):
    assert post(form(website="http://spam")).json() == {"ok": True, "id": None}
    assert not dbs.query(InvestorSnapshot).count()
    for i in range(isnap.IP_LIMIT):
        assert post(form(phone=f"98765{i:05d}"), ip="9.9.9.9").status_code == 200
    assert post(form(phone="9000000000"), ip="9.9.9.9").status_code == 429
    assert post(form(phone="9000000000"), ip="8.8.8.8").status_code == 200


def test_crm_needs_login(client):
    client.headers.pop("Authorization")
    assert client.get("/investor-snapshots").status_code in (401, 403)


def test_crm_list_filter_sort_summary_csv(post, client):
    post(form())                                                           # Balanced 16
    post(form(phone="9123456789", name="Asha", answers={"age": 0, "fall": 3, "ret": 2, "exp": 2,
                                                        "mind": 1, "emerg": 2, "tax": 2}))  # 25 Aggressive
    post(form(phone="9000011111", name="Manju", not_sure=["age"]))         # 15 Balanced, mentor flag

    r = client.get("/investor-snapshots", params={"sort": "score_high"}).json()
    assert r["total"] == 3 and [x["name"] for x in r["rows"]][0] == "Asha"
    assert client.get("/investor-snapshots", params={"risk_type": "Balanced"}).json()["total"] == 2
    assert client.get("/investor-snapshots", params={"flag": "Protect first"}).json()["total"] == 1
    assert client.get("/investor-snapshots", params={"flag": "Mentor to decide"}).json()["total"] == 1
    assert client.get("/investor-snapshots", params={"q": "asha"}).json()["total"] == 1
    assert client.get("/investor-snapshots", params={"q": "91234"}).json()["total"] == 1
    assert client.get("/investor-snapshots", params={"sort": "nope"}).status_code == 400

    s = client.get("/investor-snapshots/summary").json()
    assert s["total"] == 3 and s["by_stage"]["New"] == 3 and s["by_risk_type"]["Aggressive"] == 1
    assert s["flags"]["Protect first"] == 1 and s["flags"]["Tax review needed"] == 1

    c = client.get("/investor-snapshots/export.csv", params={"risk_type": "Balanced"})
    assert c.status_code == 200 and c.headers["content-type"].startswith("text/csv")
    lines = c.text.strip().splitlines()
    assert lines[0].lstrip("﻿").startswith("id,created_at,name") and len(lines) == 3


def test_adviser_desk_plan_stage_followup(post, client):
    sid = post(form()).json()["id"]
    d = client.get(f"/investor-snapshots/{sid}").json()
    assert d["default_split"]["equity"] == 45 and d["lead_id"] is None and d["note"] == "College fund by 2036"

    # cannot mark shared before a plan exists
    assert client.patch(f"/investor-snapshots/{sid}", json={"mark_plan_shared": True}).status_code == 422
    # split must total 100
    bad = {"plan": {"split": {"equity": 50, "international": 5, "debt": 35, "gold_silver": 5, "reit_invit": 0}}}
    assert client.patch(f"/investor-snapshots/{sid}", json=bad).status_code == 422
    # silver not allowed for Balanced
    silver = {"plan": {"split": {"equity": 45, "international": 5, "debt": 35, "gold_silver": 10,
                                 "reit_invit": 5}, "silver_pct": 2}}
    assert client.patch(f"/investor-snapshots/{sid}", json=silver).status_code == 422

    plan = {"split": {"equity": 50, "international": 0, "debt": 35, "gold_silver": 10, "reit_invit": 5},
            "international_open": False,
            "schemes": [{"bucket": "3+ yrs equity", "category": "Flexi cap", "scheme": "Sample Flexi Cap Fund",
                         "lumpsum": 150000, "sip": 5000}],
            "mentor_notes": "International paused → moved 5% to Indian equity"}
    nf = (date.today() + timedelta(days=2)).isoformat()
    r = client.patch(f"/investor-snapshots/{sid}", json={"plan": plan, "mark_plan_shared": True,
                                                         "next_followup": nf, "add_note": "Called, meeting Sat"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["stage"] == "Plan shared" and d["next_followup"] == nf
    assert d["plan"]["split"]["equity"] == 50 and d["plan"]["schemes"][0]["category"] == "Flexi cap"
    texts = [a["text"] for a in d["activity"]]
    assert any(t.startswith("Plan saved") for t in texts) and "Stage: New → Plan shared" in texts
    assert "Called, meeting Sat" in texts and d["activity"][-1]["by"] == "admin"

    assert client.patch(f"/investor-snapshots/{sid}", json={"stage": "Maybe"}).status_code == 422
    assert client.patch(f"/investor-snapshots/{sid}", json={"risk_type": "Growth"}).json()["risk_type"] == "Growth"
    assert client.get("/investor-snapshots", params={"due": "week"}).json()["total"] == 1
    assert client.get("/investor-snapshots/99999").status_code == 404


def test_resubmit_after_plan_warns_mentor(post, client, dbs):
    sid = post(form()).json()["id"]
    client.patch(f"/investor-snapshots/{sid}", json={"plan": {"mentor_notes": "x"}})
    post(form(sip=50000))
    row = dbs.get(InvestorSnapshot, sid)
    dbs.refresh(row)
    assert "check the plan" in row.activity[-1]["text"]


def test_existing_lead_is_linked_read_only(post, client, dbs):
    dbs.add(Lead(full_name="Ravi", phone="919876543210", source="meta"))
    dbs.commit()
    sid = post(form()).json()["id"]
    lead_id = dbs.query(Lead.id).first()[0]
    assert client.get(f"/investor-snapshots/{sid}").json()["lead_id"] == lead_id
    assert dbs.query(Lead).count() == 1


# ── password lock ───────────────────────────────────────────────────────────

def test_form_is_closed_until_a_password_is_set(client, monkeypatch):
    monkeypatch.setattr(settings, "website_ingest_key", KEY)
    isnap._pw_fails.clear()
    client.put("/investor-snapshots/settings", json={"password": ""})
    assert client.get("/investor-snapshots/settings").json() == {"password": "", "form_open": False}
    h = {"X-Website-Key": KEY}
    assert client.post("/api/investor-snapshot/unlock", json={"password": "x"}, headers=h).status_code == 423
    assert client.post("/api/investor-snapshot", json=form(), headers=h).status_code == 423


def test_unlock_checks_password_forgivingly(post, client):
    h = {"X-Website-Key": KEY, "X-Client-IP": "5.5.5.5"}
    assert client.post("/api/investor-snapshot/unlock", json={"password": "wealth2026"}, headers=h).json() == {"ok": True}
    assert client.post("/api/investor-snapshot/unlock", json={"password": " WEALTH 2026 "}, headers=h).status_code == 200
    r = client.post("/api/investor-snapshot/unlock", json={"password": "guess"}, headers=h)
    assert r.status_code == 401 and "Wrong password" in r.text
    assert client.post("/api/investor-snapshot/unlock", json={"password": "wealth2026"}, headers={"X-Website-Key": "bad"}).status_code == 401


def test_submit_without_right_password_is_refused(post, dbs):
    assert post(form(password="")).status_code == 401
    assert post(form(password="nope")).status_code == 401
    assert not dbs.query(InvestorSnapshot).count()
    assert post(form()).status_code == 200


def test_too_many_wrong_passwords_blocks_that_connection(post, client):
    h = {"X-Website-Key": KEY, "X-Client-IP": "6.6.6.6"}
    for _ in range(isnap.PW_FAIL_LIMIT):
        assert client.post("/api/investor-snapshot/unlock", json={"password": "bad"}, headers=h).status_code == 401
    assert client.post("/api/investor-snapshot/unlock", json={"password": "wealth2026"}, headers=h).status_code == 429
    assert client.post("/api/investor-snapshot/unlock", json={"password": "wealth2026"},
                       headers={**h, "X-Client-IP": "7.7.7.7"}).status_code == 200


def test_changing_password_from_crm(post, client):
    assert client.put("/investor-snapshots/settings", json={"password": "ab"}).status_code == 422
    r = client.put("/investor-snapshots/settings", json={"password": "Mysuru99"})
    assert r.json() == {"password": "Mysuru99", "form_open": True}
    assert client.get("/investor-snapshots/settings").json()["password"] == "Mysuru99"
    assert post(form()).status_code == 401                       # old password stops working at once
    assert post(form(password="mysuru99")).status_code == 200
    client.headers.pop("Authorization")
    assert client.get("/investor-snapshots/settings").status_code in (401, 403)
