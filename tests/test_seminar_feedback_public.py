"""Seminar feedback QR form → CRM: public submit, de-dupe, existing lead, referrals, click journey."""
import json

from app.models import FollowUp, Lead, SeminarFeedback

FORM = {
    "client_ref": "fb-1", "session_id": "S1", "channel": "digital", "seminar_date": "2026-12-27",
    "name": "Ravi Kumar", "phone": "9876543210", "whatsapp": True,
    "profession": "Government employee", "profession_type": "Railways", "work_details": "Clerk, 10 years",
    "seminar_rating": "Very good", "eye_openers": ["1% risk rule"], "courses": ["Panchajanya"],
    "register_today": "Yes, register me today with the offer", "feeling": "Excited",
    "referrals": [{"name": "Anu", "phone": "9000000001"}, {"name": "", "phone": ""}],
    "comments": "Great", "language": "English",
    "journey": [{"t": 0, "ev": "Opened form", "info": ""}, {"t": 5, "ev": "Started", "info": ""},
                {"t": 35, "ev": "Filled details", "info": ""}, {"t": 40, "ev": "Submitted feedback", "info": ""}],
}


def _post(client, body, path="/public/seminar-feedback"):
    # the page posts text/plain with mode "no-cors"
    return client.post(path, content=json.dumps(body), headers={"Content-Type": "text/plain"})


def test_submit_creates_lead_feedback_and_referral(client, dbs):
    r = _post(client, FORM)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] and d["walk_in"] is True and d["referral_leads_added"] == 1
    fb = dbs.get(SeminarFeedback, d["id"])
    assert fb.phone == "919876543210" and fb.seminar_date == "2026-12-27"
    assert fb.answers["interested_course"] == ["Panchajanya"]
    assert fb.answers["channel"] == "Phone (QR form)"
    assert fb.labels["register_today"].startswith("Register today")
    lead = dbs.get(Lead, d["lead_id"])
    assert lead.status == "Attended" and lead.campaign_name == "Seminar feedback (QR form)"
    assert dbs.query(Lead).filter_by(phone="919000000001").one().campaign_name == "Seminar referral"
    assert dbs.query(FollowUp).filter_by(lead_id=lead.id).count() == 1


def test_same_form_twice_is_stored_once(client, dbs):
    assert _post(client, FORM).status_code == 200
    r = _post(client, FORM)
    assert r.json().get("duplicate") is True
    assert dbs.query(SeminarFeedback).count() == 1


def test_existing_lead_is_not_duplicated(client, dbs):
    dbs.add(Lead(full_name="Ravi", phone="919876543210", status="Confirmed", source="meta")); dbs.commit()
    r = _post(client, dict(FORM, client_ref="fb-2", session_id="S2", referrals=[]))
    assert r.json()["walk_in"] is False
    assert dbs.query(Lead).filter_by(phone="919876543210").count() == 1


def test_paper_form_from_desk(client, dbs):
    body = dict(FORM, client_ref="fb-3", session_id="", channel="paper", entered_by="Varada Pramod",
                payment={"amount": 1999, "mode": "UPI", "ref": "R-0042"}, referrals=[], journey=[])
    d = _post(client, body).json()
    fb = dbs.get(SeminarFeedback, d["id"])
    assert fb.answers["channel"].startswith("Paper") and fb.answers["entered_by"] == "Varada Pramod"
    assert "1999" in fb.answers["payment"] and "R-0042" in fb.answers["payment"]


def test_click_after_sending_goes_to_journey_and_note(client, dbs):
    d = _post(client, dict(FORM, referrals=[])).json()
    r = _post(client, {"session_id": "S1", "phone": "9876543210", "event": "Tapped Pay now (QR shown)",
                       "info": "Panchajanya ₹1,000", "t": 75}, "/public/seminar-feedback/event")
    assert r.json() == {"ok": True, "stored": True}
    _post(client, {"session_id": "S1", "phone": "9876543210", "event": "Sent payment details for receipt",
                   "info": "UTR 412345678901", "t": 160,
                   "payment": {"amount": 1000, "mode": "UPI", "ref": "412345678901", "slip_no": "WOI-2712-3210-1000",
                               "course": "Panchajanya"}}, "/public/seminar-feedback/event")
    dbs.expire_all()
    fb = dbs.get(SeminarFeedback, d["id"])
    lines = fb.answers["journey"].split("\n")
    assert lines[-2].endswith("Tapped Pay now (QR shown)  (Panchajanya ₹1,000)")
    assert lines[-1].startswith(" 2:40   Sent payment details")
    assert "Offer & payment screen: 2 min 0 s" in fb.answers["time_spent"]
    assert "412345678901" in fb.answers["payment"]
    assert dbs.query(FollowUp).filter_by(lead_id=d["lead_id"]).count() == 3


def test_click_before_sending_is_ignored(client):
    r = _post(client, {"session_id": "NOPE", "phone": "9876543210", "event": "Tapped Call"},
              "/public/seminar-feedback/event")
    assert r.json() == {"ok": True, "stored": False}


def test_bad_input_and_honeypot(client, dbs):
    assert _post(client, dict(FORM, phone="12345")).status_code == 422
    assert _post(client, dict(FORM, name="R")).status_code == 422
    assert _post(client, dict(FORM, website="spam")).json() == {"ok": True, "id": None}
    assert client.post("/public/seminar-feedback", content="not json",
                       headers={"Content-Type": "text/plain"}).status_code == 400
    assert dbs.query(SeminarFeedback).count() == 0


def test_crm_feedback_list_shows_qr_rows(client):
    _post(client, dict(FORM, referrals=[]))
    rows = client.get("/feedback").json()
    rows = rows.get("rows", rows) if isinstance(rows, dict) else rows
    assert any(r["full_name"] == "Ravi Kumar" for r in rows)


def test_form_page_is_served(client):
    r = client.get("/feedback-form")
    assert r.status_code == 200 and "Wealth Ocean Institute" in r.text and "/public/seminar-feedback" in r.text


def test_personal_upi_qr(client):
    r = client.get("/public/upi-qr", params={"amount": 1000, "note": "WOI 9876543210 Panchajanya"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg")
    assert client.get("/public/upi-qr", params={"amount": 5}).status_code == 400


def test_time_spent_per_section(client, dbs):
    d = _post(client, dict(FORM, referrals=[])).json()
    fb = dbs.get(SeminarFeedback, d["id"])
    assert fb.answers["time_spent"].split("\n") == ["Welcome screen: 5 s", "Name, mobile & profession: 30 s",
                                                     "Referrals, feeling & comments: 5 s", "Total: 40 s"]
    assert fb.answers["journey"].split("\n")[0] == " 0:00   Opened form"
    assert fb.labels["time_spent"] == "Time spent per section"
    out = [r for r in client.get("/feedback").json()["rows"] if r["id"] == d["id"]][0]
    assert not any(k.startswith("_") for k in out["answers"])
    from app.seminar_feedback_public import _register_hidden_fields
    _register_hidden_fields()
    f = {x["key"]: x for x in client.get("/feedback/fields").json()["rows"]}
    assert f["journey"]["is_active"] is False and f["register_today"]["label"].startswith("Register today")
    assert f["seminar_experience"]["is_active"] is True


def test_upi_qr_png_download(client):
    r = client.get("/public/upi-qr", params={"amount": 99, "note": "WOI 9876543210 MF Yatra", "format": "png", "download": 1})
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.content[:4] == b"\x89PNG"
    assert "attachment" in r.headers["content-disposition"]


def test_live_tracking_then_submit_updates_same_row(client, dbs):
    start = {"client_ref": "p-1", "session_id": "LIVE1", "partial": True, "name": "Nithish", "phone": "9972835526",
             "profession": "Student", "journey": [{"t": 0, "ev": "Opened form"}, {"t": 30, "ev": "Filled details"}]}
    d = _post(client, start).json()
    assert d["partial"] is True
    fb = dbs.get(SeminarFeedback, d["id"])
    assert fb.answers["form_status"].startswith("In progress")
    assert dbs.query(FollowUp).count() == 0
    _post(client, {"session_id": "LIVE1", "phone": "9972835526", "event": "Rated seminar", "t": 50},
          "/public/seminar-feedback/event")
    dbs.expire_all()
    assert "on Course choice" in dbs.get(SeminarFeedback, d["id"]).answers["form_status"]
    full = dict(FORM, client_ref="f-1", session_id="LIVE1", name="Nithish", phone="9972835526", referrals=[],
                journey=[{"t": 0, "ev": "Opened form"}, {"t": 30, "ev": "Filled details"}, {"t": 50, "ev": "Rated seminar"},
                         {"t": 90, "ev": "Submitted feedback"}])
    d2 = _post(client, full).json()
    assert d2["id"] == d["id"]
    dbs.expire_all()
    fb = dbs.get(SeminarFeedback, d["id"])
    assert fb.answers["form_status"] == "Submitted" and "_partial" not in fb.answers
    assert dbs.query(SeminarFeedback).count() == 1 and dbs.query(FollowUp).count() == 1
    assert _post(client, full).json().get("duplicate") is True
