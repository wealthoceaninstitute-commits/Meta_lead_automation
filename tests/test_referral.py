"""Referral agents: attribution rules, what an agent can see, and login isolation."""
import pytest

from app.config import settings
from app.models import Lead, Referral, SeminarQuiz
from app import referral as rf
from app import seminar_quiz as sq
from tests.test_seminar_quiz import body

KEY = "web-test-key"
W = {"X-Website-Key": KEY}


@pytest.fixture()
def ctx(client, monkeypatch):
    monkeypatch.setattr(settings, "website_ingest_key", KEY)
    sq._ip_hits.clear(); rf._fails.clear()

    def agent(name="Suresh", phone="9000000001", **kw):
        r = client.post("/referral-agents", json={"name": name, "phone": phone, **kw})
        assert r.status_code == 200, r.text
        return r.json()

    def quiz(phone, ref="", name="Ravi Kumar", **kw):
        r = client.post("/api/seminar-quiz", json=body(phone=phone, ref=ref, name=name, **kw), headers=W)
        assert r.status_code == 200, r.text
        return r.json()

    def login(a):
        r = client.post("/api/partner/login", json={"mobile": a["phone"], "password": a["password"]}, headers=W)
        assert r.status_code == 200, r.text
        return {**W, "Authorization": f"Bearer {r.json()['token']}"}

    return client, agent, quiz, login


def test_new_number_via_link_belongs_to_agent_and_crm_shows_name(ctx, dbs):
    client, agent, quiz, login = ctx
    a = agent()
    j = quiz("9876543210", ref=a["code"].lower())
    assert dbs.get(SeminarQuiz, j["id"]).referral_agent == "Suresh"
    row = client.get("/seminar-quiz").json()["rows"][0]
    assert row["referral_agent"] == "Suresh"
    assert "Suresh" in client.get("/seminar-quiz/export.csv").text
    h = login(a)
    rows = client.get("/api/partner/clients", headers=h).json()["rows"]
    assert [r["name"] for r in rows] == ["Ravi Kumar"] and rows[0]["quiz"]["score"] == 7
    d = client.get(f"/api/partner/clients/{rows[0]['id']}", headers=h).json()
    assert len(d["quiz"][0]["review"]) == 10 and "activity" not in d["quiz"][0]


def test_later_visit_without_link_still_tagged_and_first_agent_keeps(ctx, dbs):
    client, agent, quiz, login = ctx
    a, b = agent(), agent("Meena", "9000000002")
    quiz("9876543210", ref=a["code"])
    j = quiz("9876543210", quiz="trade")                       # no link
    assert dbs.get(SeminarQuiz, j["id"]).referral_agent == "Suresh"
    j = quiz("9876543210", ref=b["code"], quiz="trade", level="experienced")
    dbs.expire_all()
    assert dbs.get(SeminarQuiz, j["id"]).referral_agent == "Suresh"
    assert client.get("/api/partner/clients", headers=login(b)).json()["rows"] == []


def test_existing_contact_waits_for_team_and_agent_sees_nothing(ctx, dbs):
    client, agent, quiz, login = ctx
    a = agent()
    old = quiz("9876543210")                                   # already a WOI contact
    new = quiz("9876543210", ref=a["code"], quiz="trade")
    dbs.expire_all()
    assert dbs.get(SeminarQuiz, old["id"]).referral_agent is None
    assert dbs.get(SeminarQuiz, new["id"]).referral_agent is None
    h = login(a)
    assert client.get("/api/partner/clients", headers=h).json()["rows"] == []
    assert client.get("/api/partner/me", headers=h).json()["counts"]["awaiting_review"] == 1
    item = client.get("/referrals/review").json()["rows"][0]
    assert client.get(f"/api/partner/clients/{item['id']}", headers=h).status_code == 404
    assert client.post(f"/referrals/{item['id']}/approve").status_code == 200
    rows = client.get("/api/partner/clients", headers=h).json()["rows"]
    assert rows[0]["quiz"]["count"] == 2


def test_agent_token_cannot_open_the_crm_and_cannot_read_others(ctx):
    client, agent, quiz, login = ctx
    a, b = agent(), agent("Meena", "9000000002")
    quiz("9876543210", ref=a["code"])
    ha, hb = login(a), login(b)
    for path in ("/leads", "/seminar-quiz", "/referral-agents", "/referrals/review"):
        assert client.get(path, headers=ha).status_code == 401, path
    link_id = client.get("/api/partner/clients", headers=ha).json()["rows"][0]["id"]
    assert client.get(f"/api/partner/clients/{link_id}", headers=hb).status_code == 404
    # and a CRM login is not an agent login
    assert client.get("/api/partner/clients", headers=W).status_code == 401
    # no website key, no access even with a good token
    assert client.get("/api/partner/clients", headers={**ha, "X-Website-Key": "x"}).status_code == 401


def test_disable_reset_and_wrong_password_limit(ctx):
    client, agent, quiz, login = ctx
    a = agent()
    h = login(a)
    client.patch(f"/referral-agents/{a['id']}", json={"is_active": False})
    assert client.get("/api/partner/me", headers=h).status_code == 401
    client.patch(f"/referral-agents/{a['id']}", json={"is_active": True})
    new = client.patch(f"/referral-agents/{a['id']}", json={"reset_password": True}).json()["password"]
    assert new != a["password"]
    bad = {"mobile": a["phone"], "password": "nope"}
    codes = [client.post("/api/partner/login", json=bad, headers=W).status_code for _ in range(9)]
    assert codes[:8] == [401] * 8 and codes[8] == 429


def test_change_password(ctx):
    client, agent, quiz, login = ctx
    a = agent()
    h = login(a)
    r = client.post("/api/partner/password", json={"old": a["password"], "new": "my-new-pass"}, headers=h)
    assert r.status_code == 200
    assert client.get("/api/partner/me", headers=h).status_code == 401
    login({**a, "password": "my-new-pass"})


def test_website_form_lead_is_tagged(ctx, dbs):
    client, agent, quiz, login = ctx
    a = agent()
    ev = {"type": "expert_form", "lead_id": "s1", "name": "Asha", "phone": "9812345678",
          "stage": "Asked for a call back (no WhatsApp)", "tag": "Investment", "ref": a["code"]}
    r = client.post("/public/website/events", json={"events": [ev]}, headers=W)
    assert r.json()["leads"], r.text
    assert dbs.query(Lead).filter(Lead.web_ref == "s1").one().referral_agent == "Suresh"
    assert client.get("/leads").json()["rows"][0]["referral_agent"] == "Suresh"
    rows = client.get("/api/partner/clients", headers=login(a)).json()["rows"]
    assert rows[0]["name"] == "Asha" and rows[0]["lead_status"] == "New"


def test_unknown_code_own_number_assign_and_remove(ctx, dbs):
    client, agent, quiz, login = ctx
    a = agent()
    quiz("9876543210", ref="NOPE999")
    quiz("9000000001", ref=a["code"])                          # agent's own number
    assert dbs.query(Referral).count() == 0
    r = client.post("/referrals/assign", json={"phone": "98765 43210", "agent_id": a["id"]})
    assert r.json()["found_in_crm"] is True
    rows = client.get(f"/referral-agents/{a['id']}/clients").json()["rows"]
    assert rows[0]["quiz"]["count"] == 1
    client.delete(f"/referrals/{rows[0]['id']}")
    dbs.expire_all()
    assert all(x.referral_agent is None for x in dbs.query(SeminarQuiz))


def test_old_database_gets_the_new_columns(ctx):
    from sqlalchemy import inspect, text
    from app.db import engine, init_db
    with engine.begin() as c:
        c.execute(text("DROP INDEX IF EXISTS ix_sankalpa_ref_agent_id"))
        c.execute(text("ALTER TABLE sankalpa DROP COLUMN ref_agent_id"))
    init_db()
    assert "ref_agent_id" in {c["name"] for c in inspect(engine).get_columns("sankalpa")}


def test_investor_snapshot_is_tagged_and_shown(ctx):
    from app import investor_snapshot as isn
    client, agent, quiz, login = ctx
    isn._ip_hits.clear(); isn._pw_fails.clear()
    a = agent()
    r = client.put("/investor-snapshots/settings", json={"password": "class1"})
    assert r.status_code == 200, r.text
    r = client.post("/api/investor-snapshot", headers=W, json={
        "name": "Kiran", "phone": "9845012345", "consent": True, "password": "class1", "ref": a["code"],
        "lumpsum": 100000, "sip": 5000, "answers": {"age": 0, "fall": 2, "ret": 1, "exp": 1, "mind": 0, "goal": 0}})
    assert r.status_code == 200, r.text
    assert client.get("/investor-snapshots").json()["rows"][0]["referral_agent"] == "Suresh"
    h = login(a)
    c = client.get("/api/partner/clients", headers=h).json()["rows"][0]
    s = client.get(f"/api/partner/clients/{c['id']}", headers=h).json()["snapshot"][0]
    assert s["lumpsum"] == 100000 and s["answers"]["goal"] == "Child education"
    assert "plan" not in s and "activity" not in s
