"""Quiz: website → own table (server re-scores) → CRM list / result page. Other tables stay untouched."""
import pytest

from app.config import settings
from app.models import InvestorSnapshot, Lead, SeminarQuiz
from app import seminar_quiz as sq
from app.quiz_bank import BANK

KEY = "web-test-key"


def answers(key, right=10):
    """first `right` questions answered correctly, the rest wrong"""
    out = []
    for i, q in enumerate(BANK[key]):
        out.append({"id": q["id"], "chosen": q["a"] if i < right else (q["a"] + 1) % 4})
    return out


def body(quiz="invest", level="fresher", slot=None, right=7, **kw):
    key = f"mf.{level}.{slot}" if quiz == "mf" else f"{quiz}.{level}"
    if key not in BANK:
        key = "invest.fresher"
    b = {"name": "Ravi Kumar", "phone": "98765 43210", "place": "Vijayanagar, Mysuru", "consent": True,
         "language": "kn", "quiz": quiz, "level": level, "slot": slot, "answers": answers(key, right),
         "page": "/quiz", "session_ref": "sess1", "client_ref": None,
         "score": 10, "total": 10}            # browser score is ignored
    b.update(kw)
    return b


@pytest.fixture()
def post(client, monkeypatch):
    monkeypatch.setattr(settings, "website_ingest_key", KEY)
    sq._ip_hits.clear()

    def _post(b, key=KEY, ip="1.2.3.4"):
        return client.post("/api/seminar-quiz", json=b, headers={"X-Website-Key": key, "X-Client-IP": ip})
    return _post


def test_bank_is_complete():
    assert sorted(BANK) == sorted(["invest.fresher", "invest.experienced", "trade.fresher", "trade.experienced",
                                   "mf.fresher.pre", "mf.fresher.post", "mf.experienced.pre", "mf.experienced.post"])
    assert all(len(v) == 10 and all(len(q["o"]) == 4 and 0 <= q["a"] < 4 for q in v) for v in BANK.values())


def test_needs_the_website_key(client, monkeypatch):
    monkeypatch.setattr(settings, "website_ingest_key", "")
    assert client.post("/api/seminar-quiz", json=body()).status_code == 503
    monkeypatch.setattr(settings, "website_ingest_key", KEY)
    assert client.post("/api/seminar-quiz", json=body(), headers={"X-Website-Key": "x"}).status_code == 401


def test_saves_and_rescores_on_the_server(post, dbs):
    r = post(body(right=7))
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["score"] == 7 and j["band"] == "Good start" and not j["duplicate"]
    row = dbs.get(SeminarQuiz, j["id"])
    assert row.phone == "919876543210" and row.quiz_key == "invest.fresher" and row.slot is None
    assert row.score == 7 and row.total == 10 and row.stage == "New" and row.language == "kn"
    assert sum(a["ok"] for a in row.answers) == 7
    assert not dbs.query(Lead).count() and not dbs.query(InvestorSnapshot).count()


@pytest.mark.parametrize("bad, msg", [
    ({"phone": "12345"}, "mobile"), ({"name": " "}, "name"), ({"place": ""}, "place"),
    ({"consent": False}, "Consent"), ({"quiz": "crypto"}, "quiz must be"), ({"level": "guru"}, "level"),
])
def test_validation(post, bad, msg):
    r = post(body(**bad))
    assert r.status_code == 422 and msg in r.text


def test_answers_must_match_the_quiz(post):
    b = body()
    b["answers"] = answers("trade.fresher")
    assert post(b).status_code == 422
    b = body()
    b["answers"][0]["chosen"] = 7
    assert "out of range" in post(b).text
    assert post(body(quiz="mf", level="fresher", slot=None)).status_code == 422   # MF needs pre/post


def test_retake_within_24h_folds_in_and_client_ref_is_idempotent(post, dbs):
    a = post(body(right=4, client_ref="r1")).json()
    again = post(body(right=4, client_ref="r1")).json()          # offline queue re-sent
    assert again["id"] == a["id"] and again["duplicate"]
    b = post(body(right=9, client_ref="r2")).json()               # re-took the quiz
    assert b["id"] == a["id"] and b["score"] == 9
    row = dbs.get(SeminarQuiz, a["id"])
    assert row.submissions == 2 and "before: 4/10" in row.activity[-1]["text"]
    assert dbs.query(SeminarQuiz).count() == 1
    # a different quiz is a new row
    assert post(body(quiz="trade", level="experienced", client_ref="r3")).json()["id"] != a["id"]


def test_honeypot_stores_nothing(post, dbs):
    assert post(body(website="spam")).json() == {"ok": True, "id": None}
    assert not dbs.query(SeminarQuiz).count()


def test_crm_list_summary_detail_patch_and_csv(post, client):
    pre = post(body(quiz="mf", level="fresher", slot="pre", right=3, client_ref="p")).json()
    post_ = post(body(quiz="mf", level="fresher", slot="post", right=8, client_ref="q")).json()
    post(body(quiz="trade", level="fresher", right=10, name="Asha", phone="9123456780", client_ref="t"))

    lst = client.get("/seminar-quiz").json()
    assert lst["total"] == 3
    mf_row = next(r for r in lst["rows"] if r["id"] == post_["id"])
    assert mf_row["before_after"] == {"pre": 3, "post": 8}
    assert mf_row["quiz_label"] == "Mutual fund class · Fresher · After class"
    assert client.get("/seminar-quiz", params={"quiz": "trade"}).json()["total"] == 1
    assert client.get("/seminar-quiz", params={"band": "Beginner"}).json()["total"] == 1
    assert client.get("/seminar-quiz", params={"q": "Asha"}).json()["rows"][0]["score"] == 10
    assert client.get("/seminar-quiz", params={"sort": "bad"}).status_code == 400

    s = client.get("/seminar-quiz/summary").json()
    assert s["total"] == 3 and s["people"] == 2
    assert s["mf_before_after"] == {"pairs": 1, "improved": 1, "avg_gain": 5.0}
    assert s["by_quiz"]["mf"]["count"] == 2 and s["by_band"]["Strong"] == 2

    d = client.get(f"/seminar-quiz/{pre['id']}").json()
    assert len(d["review"]) == 10 and d["review"][0]["q"] and len(d["review"][0]["options"]) == 4
    assert d["before_after"] == {"pre": 3, "post": 8}
    assert [o["id"] for o in d["other_results"]] == [post_["id"]]

    p = client.patch(f"/seminar-quiz/{pre['id']}", json={"stage": "Joined free class", "next_followup": "2026-12-02",
                                                         "add_note": "Coming Monday"}).json()
    assert p["stage"] == "Joined free class" and p["next_followup"] == "2026-12-02"
    assert p["activity"][-1]["text"] == "Coming Monday"
    assert client.patch(f"/seminar-quiz/{pre['id']}", json={"stage": "Nope"}).status_code == 422
    assert client.get("/seminar-quiz/99999").status_code == 404

    csv = client.get("/seminar-quiz/export.csv")
    assert csv.status_code == 200 and "Mutual fund class" in csv.text and "Asha" in csv.text


def test_crm_needs_login(post):
    from fastapi.testclient import TestClient
    from app.main import app
    assert TestClient(app).get("/seminar-quiz").status_code in (401, 403)
