"""
Seminar feedback form (QR on the screen) → CRM.

The scannable feedback form (attendee's own phone) and its desk mode (staff typing a paper form)
post here. Rows go into the SAME `seminar_feedbacks` table as the CRM's Seminar Feedback page, so
both appear in one list; each answer is stored with its own label, so the CRM shows it as is.

* The attendee becomes / updates a LEAD (status "Attended"); a phone number already in the CRM is
  never duplicated: a follow-up note is added to that lead instead.
* Referred friends become leads (campaign "Seminar referral"), as on the CRM page.
* After the form is sent, clicks on the offer screen (Pay now, I have paid + UTR, Ask about payment,
  Talk to a mentor, left the page / came back) are added to the same row's journey; the payment
  ones also become a follow-up note so the team sees who to check and call.

The form page itself lives in app/seminar_feedback_form/index.html and is served by this backend:
  GET  /feedback-form                    the QR form (put this link in the seminar QR code)
  GET  /public/upi-qr?amount=&note=      personal UPI QR (SVG) with the attendee's mobile + course in the
                                         payment note, so the Kotak credit shows whose payment it is
                                         desk mode for typing paper forms: /feedback-form?desk

Public, no login (the form runs in the attendee's browser, so no secret can be kept there):
  POST /public/seminar-feedback          one filled form           (rate-limited, honeypot, de-duplicated)
  POST /public/seminar-feedback/event    one click after sending   (rate-limited)
Both read the body as JSON whatever the Content-Type, so the page can post with mode "no-cors"
from wealthoceaninstitute.co.in or any other host without a CORS change.

Nothing else is touched: no existing table, column, route or WhatsApp flow changes.
"""
from __future__ import annotations

import io
import json
import re
import time
from collections import defaultdict, deque
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from .db import get_db
from .models import FollowUp, Lead, SeminarFeedback
from .utils import clean_phone

router = APIRouter(tags=["seminar-feedback-form"])

IP_LIMIT, IP_WINDOW = 400, 3600          # a seminar hall shares one Wi-Fi address; desk mode types many forms
_ip_hits: dict[str, deque] = defaultdict(deque)
MAX_JOURNEY = 200

# answer key → label shown in the CRM (order = order on screen)
LABELS = [
    ("form_status", "Form status"),
    ("channel", "Filled on"),
    ("whatsapp", "Uses WhatsApp"),
    ("profession", "Profession"),
    ("profession_type", "Type of job / business / profession"),
    ("work_details", "Role / work comments"),
    ("seminar_experience", "Seminar Experience"),
    ("eye_opener", "One Eye Opener from seminar"),
    ("interested_course", "Interested to opt for course"),
    ("register_today", "Register today and take the offer?"),
    ("feeling", "Feeling now (one word)"),
    ("referrals", "Friend or relative who will benefit from this seminar"),
    ("comments", "Comments (If any)"),
    ("language", "Form language"),
    ("payment", "Payment"),
    ("entered_by", "Entered by"),
    ("time_spent", "Time spent per section"),
    ("journey", "Timeline (min:sec from opening the form)"),
]
KEY_EVENTS = ("Tapped Pay now", "Tapped I have paid", "Sent payment details", "Asked about payment",
              "Wants to talk to a mentor", "Wants to discuss payment", "Tapped Call")


FORM_FILE = Path(__file__).parent / "seminar_feedback_form" / "index.html"


@router.get("/feedback-form", response_class=HTMLResponse, include_in_schema=False)
@router.get("/feedback-form/", response_class=HTMLResponse, include_in_schema=False)
def feedback_form_page():
    try:
        html = FORM_FILE.read_text(encoding="utf-8")
    except OSError:
        raise HTTPException(404, "Feedback form file is missing")
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


UPI_ID, UPI_NAME = "7026282270@kotak", "WOI EDUCATIONAL INSTITUTE LLP"
UPI_AMOUNTS = {99, 1000, 1999}


@router.get("/public/upi-qr", include_in_schema=False)
def upi_qr(amount: int, note: str = "", format: str = "svg", download: int = 0):
    """Only the institute's own UPI ID and the seminar amounts: the QR can't be used for anything else."""
    from urllib.parse import quote
    from fastapi.responses import Response
    import segno
    if amount not in UPI_AMOUNTS:
        raise HTTPException(400, "Unknown amount")
    tn = re.sub(r"[^A-Za-z0-9 .:/+-]", "", note or "")[:60].strip() or "Seminar booking"
    uri = (f"upi://pay?pa={UPI_ID}&pn={quote(UPI_NAME)}&am={amount}.00&cu=INR&tn={quote(tn)}")
    buf = io.BytesIO()
    png = format == "png"
    segno.make(uri, error="m").save(buf, kind="png" if png else "svg", scale=12 if png else 8, border=4,
                                    dark="#000", light="#fff")
    headers = {"Cache-Control": "public, max-age=86400"}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="Wealth_Ocean_Institute_Payment_QR_{amount}.png"'
    return Response(buf.getvalue(), media_type="image/png" if png else "image/svg+xml", headers=headers)


def _s(v: Any, n: int = 255) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()[:n]


def _ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for") or request.headers.get("x-client-ip") or ""
    return (fwd or (request.client.host if request.client else "") or "?").split(",")[0].strip()


def _rate_limited(ip: str) -> bool:
    now = time.time()
    hits = _ip_hits[ip]
    while hits and now - hits[0] > IP_WINDOW:
        hits.popleft()
    if len(hits) >= IP_LIMIT:
        return True
    hits.append(now)
    return False


async def _body(request: Request) -> dict:
    raw = await request.body()
    try:
        data = json.loads(raw.decode("utf-8") or "{}")
    except Exception:
        raise HTTPException(400, "Body must be JSON")
    if not isinstance(data, dict):
        raise HTTPException(400, "Body must be a JSON object")
    return data


def _mobile(raw: Any) -> str:
    digits = re.sub(r"\D+", "", str(raw or ""))
    ten = digits[-10:]
    if len(digits) < 10 or not re.fullmatch(r"[6-9]\d{9}", ten):
        raise HTTPException(422, "Enter a valid 10-digit Indian mobile number")
    return clean_phone(ten)


def _list(v: Any, n: int = 20) -> list[str]:
    return [_s(x, 200) for x in (v or []) if _s(x, 200)][:n] if isinstance(v, list) else []


def _payment_text(p: Any) -> str:
    if not isinstance(p, dict) or not p.get("amount"):
        return ""
    bits = [f"₹{p.get('amount')}", _s(p.get("mode"), 20), _s(p.get("course"), 80)]
    if p.get("ref"):
        bits.append("UTR/receipt " + _s(p.get("ref"), 40))
    if p.get("slip_no"):
        bits.append("slip " + _s(p.get("slip_no"), 40))
    return " · ".join(b for b in bits if b)


STEP_STATUS = {"Filled details": "on Seminar rating", "Rated seminar": "on Course choice",
               "Chose courses": "on Register-today question", "Answered register question": "on Referrals & feeling"}

SECTIONS = [("Started", "Welcome screen"), ("Filled details", "Name, mobile & profession"),
            ("Rated seminar", "Seminar rating & eye-opener"), ("Chose courses", "Course choice"),
            ("Answered register question", "Register-today question"),
            ("Submitted feedback", "Referrals, feeling & comments")]


def _dur(sec: int) -> str:
    sec = max(0, int(sec))
    return f"{sec // 60} min {sec % 60} s" if sec >= 60 else f"{sec} s"


def _clock(sec: int) -> str:
    return f"{sec // 60}:{sec % 60:02d}"


def _render_journey(answers: dict) -> None:
    """Turn the raw clicks (answers['_journey']) into two readable lists for the CRM:
    time spent per section, and the click journey with timestamps."""
    raw = [e for e in answers.get("_journey") or [] if isinstance(e, dict)]
    if not raw:
        answers.pop("journey", None); answers.pop("time_spent", None)
        return
    answers["journey"] = "\n".join(f"{_clock(e.get('t', 0)):>5}   {e.get('ev', '')}" + (f"  ({e['info']})" if e.get("info") else "")
                                    for e in raw)
    first = {}
    for e in raw:
        first.setdefault(e.get("ev"), int(e.get("t") or 0))
    spent, prev = [], int(raw[0].get("t") or 0)
    for ev, label in SECTIONS:
        if ev in first:
            spent.append(f"{label}: {_dur(first[ev] - prev)}")
            prev = first[ev]
    if "Submitted feedback" in first:
        last = max(int(e.get("t") or 0) for e in raw)
        if last > first["Submitted feedback"]:
            spent.append(f"Offer & payment screen: {_dur(last - first['Submitted feedback'])}")
        spent.append(f"Total: {_dur(last - int(raw[0].get('t') or 0))}")
    answers["time_spent"] = "\n".join(spent)


def _journey(v: Any) -> list[dict]:
    out = []
    for e in (v or [])[:MAX_JOURNEY] if isinstance(v, list) else []:
        if isinstance(e, dict) and _s(e.get("ev"), 120):
            out.append({"t": int(e.get("t") or 0) if str(e.get("t") or "0").isdigit() else 0,
                        "ev": _s(e.get("ev"), 120), "info": _s(e.get("info"), 160)})
    return out


def _find_row(db: Session, phone: str, sid: str) -> Optional[SeminarFeedback]:
    if not sid:
        return None
    since = datetime.now(timezone.utc) - timedelta(days=3)
    for r in (db.query(SeminarFeedback).filter(SeminarFeedback.phone == phone, SeminarFeedback.created_at >= since)
              .order_by(SeminarFeedback.id.desc()).limit(20).all()):
        if (r.answers or {}).get("_sid") == sid or (r.answers or {}).get("_ref") == sid:
            return r
    return None


def _note(db: Session, lead: Lead, text: str, remarks: str) -> None:
    n = db.query(func.count(FollowUp.id)).filter(FollowUp.lead_id == lead.id).scalar() or 0
    db.add(FollowUp(lead_id=lead.id, followup_no=n + 1, followup_date=date.today().isoformat(),
                    response=text[:4000], remarks=remarks[:500]))


@router.post("/public/seminar-feedback")
async def submit_feedback(request: Request, db: Session = Depends(get_db)):
    data = await _body(request)
    if _s(data.get("website")):                               # honeypot: pretend success, store nothing
        return {"ok": True, "id": None}
    if _rate_limited(_ip(request)):
        raise HTTPException(429, "Too many forms from this connection. Please try again later.")

    name = _s(data.get("name"))
    if len(name) < 2:
        raise HTTPException(422, "Please enter your full name")
    phone = _mobile(data.get("phone"))
    paper = data.get("channel") == "paper"
    ref = _s(data.get("client_ref") or data.get("id"), 64)
    sid = _s(data.get("session_id"), 64) or ref
    seminar_date = _s(data.get("seminar_date"), 10) or date.today().isoformat()
    try:
        date.fromisoformat(seminar_date)
    except ValueError:
        seminar_date = date.today().isoformat()

    partial = bool(data.get("partial"))
    early = _find_row(db, phone, sid) if sid else None          # row started after name + mobile (live tracking)
    if early and not (early.answers or {}).get("_partial"):
        early = None
    if not early and ref and _find_row(db, phone, ref):        # offline queue sent the same form again
        return {"ok": True, "duplicate": True}

    refs = []
    for r in (data.get("referrals") or [])[:10] if isinstance(data.get("referrals"), list) else []:
        if isinstance(r, dict) and (_s(r.get("name")) or _s(r.get("phone"))):
            ph = re.sub(r"\D+", "", str(r.get("phone") or ""))[-10:]
            refs.append({"name": _s(r.get("name"), 120), "phone": clean_phone(ph) if len(ph) == 10 else ""})

    answers: dict[str, Any] = {
        "channel": "Paper form (typed at desk)" if paper else "Phone (QR form)",
        "whatsapp": "Yes" if data.get("whatsapp", True) else "No: call / SMS",
        "profession": _s(data.get("profession"), 80),
        "profession_type": _s(data.get("profession_type"), 80),
        "work_details": _s(data.get("work_details"), 200),
        "seminar_experience": _s(data.get("seminar_rating"), 80),
        "eye_opener": "; ".join(_list(data.get("eye_openers"))),
        "interested_course": _list(data.get("courses")),
        "register_today": _s(data.get("register_today"), 120),
        "feeling": _s(data.get("feeling"), 120),
        "referrals": refs,
        "comments": _s(data.get("comments"), 1000),
        "language": _s(data.get("language"), 20),
        "payment": _payment_text(data.get("payment")),
        "entered_by": _s(data.get("entered_by"), 80) if paper else "",
        "_journey": _journey(data.get("journey")),
    }
    answers = {k: v for k, v in answers.items() if v not in ("", [], None)}
    if early:                                                   # keep clicks that arrived while filling
        prev = (early.answers or {}).get("_journey") or []
        if len(prev) > len(answers.get("_journey") or []):
            answers["_journey"] = prev
    answers["form_status"] = ("In progress · on Seminar rating (has not submitted yet)" if partial
                              else "Submitted")
    _render_journey(answers)
    labels = {k: lbl for k, lbl in LABELS if k in answers}
    answers["_ref"], answers["_sid"] = ref or None, sid or None
    if partial:
        answers["_partial"] = True

    lead = db.query(Lead).filter(Lead.phone == phone).order_by(Lead.created_at.desc()).first()
    walk_in = lead is None
    if not lead:
        lead = Lead(full_name=name, phone=phone, source="manual",
                    campaign_name="Seminar feedback (paper)" if paper else "Seminar feedback (QR form)",
                    platform="Walk-in" if paper else "Seminar QR", status="New",
                    session_date=seminar_date, sync_status="ok",
                    raw={"source": "feedback_form_paper" if paper else "feedback_form_qr"})
        db.add(lead)
        db.flush()
    elif not lead.full_name:
        lead.full_name = name
    lead.status = "Attended"

    if early:
        fb = early
        fb.full_name, fb.seminar_date, fb.lead_id = name, seminar_date, lead.id
        fb.answers, fb.labels = answers, labels
        flag_modified(fb, "answers"); flag_modified(fb, "labels")
    else:
        fb = SeminarFeedback(lead_id=lead.id, seminar_date=seminar_date, full_name=name, phone=phone,
                             walk_in=walk_in, answers=answers, labels=labels)
        db.add(fb)
    if partial:                                                 # started only: no note, no referrals yet
        db.commit(); db.refresh(fb)
        return {"ok": True, "id": fb.id, "lead_id": lead.id, "partial": True}

    summary = [f"Seminar feedback ({'paper form' if paper else 'QR form'}) · {seminar_date}"]
    for k in ("interested_course", "register_today", "feeling", "seminar_experience", "payment"):
        if k in answers:
            v = answers[k]
            summary.append(f"{dict(LABELS)[k]}: {', '.join(v) if isinstance(v, list) else v}")
    _note(db, lead, "\n".join(summary), "Seminar feedback form")

    added = 0
    for r in refs:
        if r["phone"] and not db.query(Lead).filter(Lead.phone == r["phone"]).first():
            db.add(Lead(full_name=r["name"], phone=r["phone"], source="manual", campaign_name="Seminar referral",
                        platform="Referral", status="New", notes=f"Referred by {name} (seminar feedback)",
                        sync_status="ok", raw={"source": "feedback_referral"}))
            added += 1
    db.commit()
    db.refresh(fb)
    return {"ok": True, "id": fb.id, "lead_id": lead.id, "walk_in": walk_in, "referral_leads_added": added}


@router.post("/public/seminar-feedback/event")
async def feedback_event(request: Request, db: Session = Depends(get_db)):
    data = await _body(request)
    if _rate_limited(_ip(request)):
        raise HTTPException(429, "Too many events from this connection.")
    phone = _mobile(data.get("phone"))
    sid = _s(data.get("session_id"), 64)
    ev, info = _s(data.get("event"), 120), _s(data.get("info"), 160)
    if not ev:
        raise HTTPException(422, "event is required")
    row = _find_row(db, phone, sid)
    if not row:
        return {"ok": True, "stored": False}                  # form not sent yet: its journey carries this click
    answers = dict(row.answers or {})
    old = answers.get("_journey") or [e for e in answers.get("journey") or [] if isinstance(e, dict)]
    journey = list(old)[: MAX_JOURNEY - 1]
    t = data.get("t")
    journey.append({"t": int(t) if str(t or "").isdigit() else 0, "ev": ev, "info": info})
    answers["_journey"] = journey
    if answers.get("_partial") and ev in STEP_STATUS:
        answers["form_status"] = f"In progress · {STEP_STATUS[ev]} (has not submitted yet)"
    _render_journey(answers)
    pay = _payment_text(data.get("payment"))
    if pay:
        answers["payment"] = "; ".join(x for x in (answers.get("payment"), pay) if x)
    labels = dict(row.labels or {})
    for k in ("form_status", "time_spent", "journey", "payment"):
        if k in answers:
            labels[k] = dict(LABELS)[k]
    row.answers, row.labels = answers, labels
    flag_modified(row, "answers")
    flag_modified(row, "labels")
    lead = db.get(Lead, row.lead_id) if row.lead_id else None
    if lead and ev.startswith(KEY_EVENTS):
        _note(db, lead, f"{ev}{' · ' + info if info else ''}{chr(10) + 'Payment: ' + pay if pay else ''}",
              "Seminar offer screen")
    db.commit()
    return {"ok": True, "stored": True}


@router.on_event("startup")
def _fix_old_journeys() -> None:
    """Rows saved before the readable journey: move raw clicks to _journey and render them."""
    try:
        from .db import SessionLocal
        with SessionLocal() as db:
            since = datetime.now(timezone.utc) - timedelta(days=30)
            changed = 0
            for r in db.query(SeminarFeedback).filter(SeminarFeedback.created_at >= since).all():
                a = dict(r.answers or {})
                j = a.get("journey")
                if (isinstance(j, list) and j) or isinstance(a.get("time_spent"), list):
                    if isinstance(j, list) and j and isinstance(j[0], dict):
                        a["_journey"] = j
                    _render_journey(a)
                    lb = dict(r.labels or {})
                    for k in ("time_spent", "journey"):
                        if k in a:
                            lb[k] = dict(LABELS)[k]
                    r.answers, r.labels = a, lb
                    flag_modified(r, "answers"); flag_modified(r, "labels")
                    changed += 1
            if changed:
                db.commit()
                print(f"[seminar-feedback] made {changed} old click journeys readable", flush=True)
        _register_hidden_fields()
    except Exception as exc:  # never block startup
        print(f"[seminar-feedback] journey fix skipped: {type(exc).__name__}: {exc}", flush=True)


def _register_hidden_fields() -> None:
    """The QR form's own questions, added as HIDDEN questions on CRM → Feedback → Form fields, so the
    CRM shows them with their proper label (not "removed question"). Hidden = never asked on the
    CRM's New feedback screen. Only missing keys are added; nothing existing is changed."""
    from .db import SessionLocal
    from .feedback_routes import seed_feedback_fields
    from .models import FeedbackField
    with SessionLocal() as db:
        seed_feedback_fields(db)                      # keep the printed-form questions if the table is new
        have = {k for (k,) in db.query(FeedbackField.key).all()}
        base = (db.query(func.max(FeedbackField.sort_order)).scalar() or 0) + 10
        n = 0
        for key, label in LABELS:
            if key in have or key in ("seminar_experience", "eye_opener", "interested_course", "referrals",
                                      "comments", "profession"):
                continue
            db.add(FeedbackField(key=key, label=label, is_active=False, required=False, sort_order=base + n * 10,
                                 field_type="textarea" if key in ("journey", "time_spent", "work_details") else "text"))
            n += 1
        if n:
            db.commit()
            print(f"[seminar-feedback] added {n} hidden QR-form questions to Form fields", flush=True)
