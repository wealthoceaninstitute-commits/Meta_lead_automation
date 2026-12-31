"""My Money Sankalpa: website → own table → CRM list / detail / patch. Other tables stay untouched."""
from datetime import date, timedelta

import pytest

from app import sankalpa as sk
from app.config import settings
from app.models import Lead, Sankalpa, SeminarQuiz

KEY = "web-test-key"
D = lambda n: (date.today() + timedelta(days=n)).isoformat()


def body(**kw):
    b = {"name": "Ravi Kumar", "phone": "98765 43210", "consent": True, "language": "kn", "kind": "sankalpa",
         "status": "new", "who": ["me", "child"], "goals": ["edu"], "first_goal": "edu", "years": 12,
         "protect": ["term"], "prods": ["sip", "lump", "term"], "sip": 5000, "lump": 10000, "stepup": True,
         "ladder": False, "start_date": D(10), "date_kind": "month", "acts": ["pan"], "obs": ["fall"],
         "signed_name": "Ravi Kumar", "promise": True, "call_time": "e", "class_date": D(0),
         "vow": "I, Ravi Kumar, for child's education, will start a ₹5,000 monthly SIP…",
         "labels": {"who": ["Myself", "My child"], "goals": ["Child's education"], "first_goal": "Child's education",
                    "years": "10–15 years", "protect": ["Term insurance"], "prods": ["Monthly SIP", "One-time lumpsum", "Term insurance"],
                    "acts": ["Keep PAN ready"], "obs": ["Markets fall"]},
         "page": "/sankalpa", "client_ref": "ref-1"}
    b.update(kw)
    return b


@pytest.fixture()
def post(client, monkeypatch):
    monkeypatch.setattr(settings, "website_ingest_key", KEY)
    sk._ip_hits.clear()

    def _post(b, key=KEY, ip="1.2.3.4"):
        return client.post("/api/sankalpa", json=b, headers={"X-Website-Key": key, "X-Client-IP": ip})
    return _post


def test_needs_the_website_key(client, monkeypatch):
    monkeypatch.setattr(settings, "website_ingest_key", "")
    assert client.post("/api/sankalpa", json=body()).status_code == 503
    monkeypatch.setattr(settings, "website_ingest_key", KEY)
    assert client.post("/api/sankalpa", json=body(), headers={"X-Website-Key": "x"}).status_code == 401


def test_saves_with_call_date_two_days_before(post, dbs):
    r = post(body())
    assert r.status_code == 200, r.text
    row = dbs.get(Sankalpa, r.json()["id"])
    assert row.phone.endswith("9876543210") and row.stage == "Committed" and row.kind == "sankalpa"
    assert row.sip == 5000 and row.lump == 10000 and row.call_date == D(8) and row.next_followup == D(8)
    assert row.call_time == "Evening" and row.goals_text == "Child's education"
    assert "Monthly SIP" in row.products_text and row.plan["years"] == 12 and row.plan["stepup"] is True
    assert "SIP ₹5,000/month" in row.activity[0]["text"]
    assert dbs.query(Lead).count() == 0 and dbs.query(SeminarQuiz).count() == 0


def test_start_tomorrow_calls_today_and_not_sure_amounts(post, dbs):
    r = post(body(start_date=D(1), sip="ns", lump=None, ladder=True, client_ref="r2"))
    row = dbs.get(Sankalpa, r.json()["id"])
    assert row.call_date == D(0) and row.sip is None and row.plan["sip_not_sure"] and row.ladder


@pytest.mark.parametrize("bad,msg", [
    ({"name": "R"}, "name"), ({"phone": "12345"}, "mobile"), ({"consent": False}, "Consent"),
    ({"start_date": None}, "start date"), ({"promise": False}, "promise"), ({"signed_name": ""}, "sign"),
    ({"kind": "x"}, "kind"), ({"start_date": "05/12/2026"}, "Dates"),
])
def test_validation(post, bad, msg):
    r = post(body(client_ref=None, **bad))
    assert r.status_code == 422 and msg.lower() in r.text.lower()


def test_decide_kind(post, dbs):
    r = post(body(kind="decide", start_date=None, signed_name="", promise=False, decide_date=D(5), client_ref="d1"))
    assert r.status_code == 200, r.text
    row = dbs.get(Sankalpa, r.json()["id"])
    assert row.stage == "Help to decide" and row.decide_date == D(5) and row.next_followup == D(5) and row.start_date is None


def test_client_ref_updates_call_time_and_24h_fold_in(post, dbs):
    a = post(body()).json()
    b = post(body(call_time="m")).json()                     # same Sankalpa, call time picked later
    assert b["duplicate"] and b["id"] == a["id"] and dbs.get(Sankalpa, a["id"]).call_time == "Morning"
    c = post(body(client_ref="ref-2", sip=8000)).json()      # made it again the same day → same row
    row = dbs.get(Sankalpa, a["id"])
    dbs.refresh(row)
    assert c["id"] == a["id"] and row.sip == 8000 and row.submissions == 2 and dbs.query(Sankalpa).count() == 1


def test_honeypot_and_junk_lists(post, dbs):
    assert post(body(website="spam")).json()["id"] is None
    r = post(body(goals=["edu", "<script>", "x" * 50], client_ref="j"))
    assert dbs.get(Sankalpa, r.json()["id"]).plan["goals"] == ["edu"]


def test_crm_list_summary_detail_patch_csv(post, client, dbs):
    a = post(body()).json()
    post(body(name="Asha", phone="9123456780", status="inv", kind="decide", start_date=None, decide_date=D(3),
              signed_name="", promise=False, sip=None, lump=None, client_ref="b"))
    dbs.add(SeminarQuiz(name="Ravi", phone=dbs.get(Sankalpa, a["id"]).phone, quiz="mf", level="fresher", slot="post",
                        quiz_key="mf.fresher.post", score=8, total=10, band="Strong"))
    dbs.commit()
    lst = client.get("/sankalpa").json()
    assert lst["total"] == 2
    assert client.get("/sankalpa", params={"kind": "decide"}).json()["rows"][0]["name"] == "Asha"
    assert client.get("/sankalpa", params={"status": "inv"}).json()["total"] == 1
    assert client.get("/sankalpa", params={"q": "education"}).json()["total"] == 2
    assert client.get("/sankalpa", params={"sort": "bad"}).status_code == 400
    s = client.get("/sankalpa/summary").json()
    assert s["total"] == 2 and s["sip_committed"] == 5000 and s["lump_committed"] == 10000 and s["decide"] == 1
    assert s["by_stage"]["Committed"] == 1 and s["by_stage"]["Help to decide"] == 1
    d = client.get(f"/sankalpa/{a['id']}").json()
    assert d["vow"].startswith("I, Ravi") and d["quiz_results"][0]["score"] == 8 and d["plan"]["who_labels"] == ["Myself", "My child"]
    p = client.patch(f"/sankalpa/{a['id']}", json={"stage": "Started", "next_followup": D(30), "add_note": "SIP registered"})
    assert p.status_code == 200 and p.json()["stage"] == "Started"
    assert [x["text"] for x in p.json()["activity"]][-1] == "SIP registered"
    assert client.patch(f"/sankalpa/{a['id']}", json={"stage": "Nope"}).status_code == 422
    assert client.get("/sankalpa/99999").status_code == 404
    csv = client.get("/sankalpa/export.csv")
    assert csv.status_code == 200 and "Ravi Kumar" in csv.text and "sip_per_month" in csv.text


def test_crm_needs_login(post):
    from fastapi.testclient import TestClient
    from app.main import app
    assert TestClient(app).get("/sankalpa").status_code in (401, 403)
