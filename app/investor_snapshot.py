"""
Investor Snapshot (ಹೂಡಿಕೆದಾರರ ಪರಿಚಯ) → CRM.

The website page /investor-snapshot posts one JSON per finished form, through its own server
route, with the shared secret WEBSITE_INGEST_KEY in the X-Website-Key header (same key as the
website events). Rows go to their own table `investor_snapshots`; the `leads` table, the Meta
ad lead flow and every existing endpoint are untouched.

The server re-computes score, risk type, 5-column split, time buckets and flags from the raw
answers, so the CRM never depends on numbers typed in a browser.

Public (website server route only, X-Website-Key)
  POST /api/investor-snapshot/unlock               check the form password (lock screen)
  POST /api/investor-snapshot                      website → save (password, validate, consent, spam, 24 h dedupe)
CRM (login needed)
  GET   /investor-snapshots                        list · search · filter · sort
  GET   /investor-snapshots/summary                KPIs + stage bar
  GET   /investor-snapshots/export.csv             CSV of the current filter
  GET   /investor-snapshots/{id}                   one client (Adviser Desk)
  PATCH /investor-snapshots/{id}                   stage / follow-up / plan / note
  GET/PUT /investor-snapshots/settings             the form password (shared with chosen clients)

Form password: one shared password, set and changed in the CRM, stored encrypted in app_settings.
No password set → the form is closed. Checked again on every submit, so the lock can't be skipped.
Typing is forgiving (spaces and capitals ignored). Too many wrong tries from one connection → 429.
"""
from __future__ import annotations

import csv
import hmac
import io
import re
import time
from collections import defaultdict, deque
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import String, cast, or_
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from .auth import require_user
from .config import settings
from .db import get_db
from .models import InvestorSnapshot, Lead
from . import tokens
from .referral import attribute
from .utils import clean_phone

router = APIRouter(tags=["Investor Snapshot"])

# ── the form's rules (must match the website page) ─────────────────────────────

# (English label, risk points or None) per option index
OPTIONS: dict[str, list[tuple[str, Optional[int]]]] = {
    "age":    [("Under 30", 5), ("30 to 45", 4), ("45 to 60", 2), ("60 and above", 1)],
    "income": [("Under ₹50,000", None), ("₹50,000 to ₹2 lakh", None), ("₹2 lakh to ₹5 lakh", None), ("Above ₹5 lakh", None)],
    "goal":   [("Child education", None), ("Buying a home", None), ("Retirement", None),
               ("Growing wealth", None), ("Monthly income", None), ("Saving tax", None)],
    "emerg":  [("Yes, 6+ months of expenses", None), ("Partly", None), ("No", None)],
    "ins":    [("Both", None), ("Only one", None), ("None", None)],
    "fall":   [("Sell everything", 1), ("Sell some", 2), ("Wait", 4), ("Invest more", 5)],
    "ret":    [("Safe 7% every year", 1), ("Between 5% and 15%", 3), ("Between −10% and +30%", 5)],
    "exp":    [("FD / RD only", 1), ("Mutual funds", 3), ("Shares", 5), ("Bonds", 2), ("Nowhere yet", 1)],
    "mind":   [("Safety", 1), ("Returns", 5), ("Tax saving", 3), ("Easy to withdraw", 2)],
    "tax":    [("Nil", None), ("5% to 20%", None), ("25% to 30%", None)],
    "sale":   [("Yes", None), ("No", None)],
}
SECTION = {"age": "Age", "income": "Income", "goal": "Goal", "amount": "Amount", "time": "When money is needed",
           "emerg": "Emergency fund", "ins": "Insurance", "fall": "Reaction to a fall", "ret": "Return choice",
           "exp": "Experience", "mind": "What matters first", "tax": "Tax slab", "sale": "Big sale soon"}
RISK_QUESTIONS = ("age", "fall", "ret", "exp", "mind")
NOT_SURE_POINTS = 3
LUMP_DUR = ["Within 1 yr", "1 to 3 yrs", "3 to 5 yrs", "5+ yrs"]
SIP_DUR = ["Up to 1 yr", "1 to 3 yrs", "3 to 5 yrs", "5 to 10 yrs", "10+ yrs"]

SPLIT_KEYS = ("equity", "international", "debt", "gold_silver", "reit_invit")
BANDS = [  # (max score, risk type, default 5-column split)
    (9,  "Conservative",            dict(equity=15, international=0,  debt=80, gold_silver=5,  reit_invit=0)),
    (13, "Moderately conservative", dict(equity=30, international=0,  debt=60, gold_silver=10, reit_invit=0)),
    (17, "Balanced",                dict(equity=45, international=5,  debt=35, gold_silver=10, reit_invit=5)),
    (21, "Growth",                  dict(equity=55, international=10, debt=20, gold_silver=10, reit_invit=5)),
    (25, "Aggressive",              dict(equity=70, international=10, debt=10, gold_silver=5,  reit_invit=5)),
]
RISK_TYPES = [b[1] for b in BANDS]
STAGES = ["New", "Called", "Meeting booked", "Plan shared", "Invested", "Not interested"]
FLAG_PROTECT, FLAG_TAX, FLAG_MENTOR = "Protect first", "Tax review needed", "Mentor to decide"

DEDUPE_HOURS = 24
IP_LIMIT, IP_WINDOW = 10, 3600          # max submissions per IP per hour
_ip_hits: dict[str, deque] = defaultdict(deque)
MAX_NOTE = 2000

PW_KEY = "investor_snapshot_password"
PW_FAIL_LIMIT, PW_FAIL_WINDOW = 8, 900   # 8 wrong passwords per connection per 15 min
_pw_fails: dict[str, deque] = defaultdict(deque)


def form_password() -> str:
    return tokens._dec(tokens.get_setting(PW_KEY)).strip()


def _norm_pw(p: str) -> str:
    return re.sub(r"\s+", "", p or "").lower()


def _check_password(given: str, ip: str):
    """Raise unless `given` matches the form password. Counts wrong tries per connection."""
    real = form_password()
    if not real:
        raise HTTPException(423, "The Investor Snapshot is closed right now. Please contact Wealth Ocean Institute.")
    fails = _pw_fails[ip]
    now = time.time()
    while fails and now - fails[0] > PW_FAIL_WINDOW:
        fails.popleft()
    if len(fails) >= PW_FAIL_LIMIT:
        raise HTTPException(429, "Too many wrong passwords. Please try again in 15 minutes.")
    if not hmac.compare_digest(_norm_pw(given).encode(), _norm_pw(real).encode()):
        fails.append(now)
        raise HTTPException(401, "Wrong password. Please check with your mentor.")


def band_for(score: int) -> tuple[str, dict]:
    for mx, name, split in BANDS:
        if score <= mx:
            return name, dict(split)
    return BANDS[-1][1], dict(BANDS[-1][2])


def default_split(risk_type: str) -> dict:
    for _, name, split in BANDS:
        if name == risk_type:
            return dict(split)
    raise HTTPException(400, f"risk_type must be one of: {', '.join(RISK_TYPES)}")


# ── input ────────────────────────────────────────────────────────────────────

class TimeIn(BaseModel):
    lump_mode: Optional[str] = None       # one | split
    lump_dur: Optional[int] = None        # index into LUMP_DUR (lump_mode=one)
    t1: Optional[float] = 0               # % of lumpsum needed within 1 yr (lump_mode=split)
    t2: Optional[float] = 0               # % needed in 1–3 yrs
    sip_dur: Optional[int] = None         # index into SIP_DUR


class SnapshotIn(BaseModel):
    name: str = ""
    phone: str = ""
    area: str = ""
    consent: bool = False
    language: str = "en"
    answers: dict[str, Optional[int]] = Field(default_factory=dict)   # question id → option index
    not_sure: list[str] = Field(default_factory=list)                 # question ids
    lumpsum: Optional[float] = 0
    sip: Optional[float] = 0
    time: TimeIn = Field(default_factory=TimeIn)
    note: str = ""
    page: str = ""
    utm: dict[str, Any] = Field(default_factory=dict)
    password: str = ""                    # the form password the mentor shared
    website: str = ""                     # honeypot — real visitors never fill it
    ref: str = ""                         # referral agent code, added by the website server
    client_ref: str = ""                  # browser's own id for the submit (for offline retries)


def _valid_mobile(raw: str) -> str:
    digits = re.sub(r"\D+", "", raw or "")
    ten = digits[-10:]
    if len(digits) < 10 or not re.fullmatch(r"[6-9]\d{9}", ten):
        raise HTTPException(422, "Enter a valid 10-digit Indian mobile number")
    return clean_phone(ten)


def _idx(answers: dict, qid: str, ns: set) -> Optional[int]:
    if qid in ns:
        return None
    v = answers.get(qid)
    if v is None:
        return None
    try:
        v = int(v)
    except (TypeError, ValueError):
        raise HTTPException(422, f"Answer '{qid}' must be an option number")
    if not 0 <= v < len(OPTIONS[qid]):
        raise HTTPException(422, f"Answer '{qid}' is out of range")
    return v


def compute(data: SnapshotIn) -> dict:
    """Score, risk type, split, buckets, flags — the same rules as the website report."""
    ns = {x for x in data.not_sure if x in SECTION}
    idx = {q: _idx(data.answers, q, ns) for q in OPTIONS}

    score = 0
    for q in RISK_QUESTIONS:
        i = idx[q]
        score += NOT_SURE_POINTS if i is None else OPTIONS[q][i][1]
    risk_type, split = band_for(score)

    amount_ns = "amount" in ns
    lump = 0 if amount_ns else max(0, int(round(data.lumpsum or 0)))
    sip = 0 if amount_ns else max(0, int(round(data.sip or 0)))
    if lump > 10**11 or sip > 10**9:
        raise HTTPException(422, "Amount looks wrong")

    t = data.time
    time_ns = "time" in ns or amount_ns
    p1 = p2 = 0.0
    if not time_ns and lump:
        if t.lump_mode == "split":
            p1 = min(100.0, max(0.0, float(t.t1 or 0)))
            p2 = min(100.0 - p1, max(0.0, float(t.t2 or 0)))
        elif t.lump_mode == "one":
            if t.lump_dur == 0:
                p1 = 100.0
            elif t.lump_dur == 1:
                p2 = 100.0
    lt1, y1_3 = round(lump * p1 / 100), round(lump * p2 / 100)
    sip_dur = None if time_ns or t.sip_dur is None or not 0 <= t.sip_dur < len(SIP_DUR) else t.sip_dur
    buckets = {
        "lumpsum": {"lt1": lt1, "y1_3": y1_3, "gt3": lump - lt1 - y1_3,
                    "mode": None if time_ns else t.lump_mode,
                    "when": LUMP_DUR[t.lump_dur] if (not time_ns and t.lump_mode == "one"
                                                     and t.lump_dur is not None and 0 <= t.lump_dur < 4) else None},
        "sip_duration": SIP_DUR[sip_dur] if sip_dur is not None else None,
        "sip_long_term": sip_dur is None or sip_dur >= 2,
    }

    flags = []
    if idx["emerg"] == 2 or idx["ins"] == 2:
        flags.append(FLAG_PROTECT)
    if idx["tax"] == 2 or idx["sale"] == 0:
        flags.append(FLAG_TAX)
    mentor = [SECTION[q] for q in SECTION if q in ns]
    if mentor:
        flags.append(f"{FLAG_MENTOR}: {len(mentor)}")

    labels = {q: ("Not sure → mentor" if q in ns else (OPTIONS[q][i][0] if i is not None else None))
              for q, i in idx.items()}
    labels.update({"amount": "Not sure → mentor" if amount_ns else None,
                   "time": "Not sure → mentor" if "time" in ns else None})
    return {
        "score": score, "risk_type": risk_type, "split": split, "lumpsum": lump, "sip": sip,
        "time_buckets": buckets, "flags": flags, "mentor_to_decide": mentor,
        "goal": labels["goal"] if idx["goal"] is not None else ("Not sure → mentor" if "goal" in ns else None),
        "answers": {"labels": labels, "raw": {q: idx[q] for q in OPTIONS}, "not_sure": sorted(ns),
                    "time": t.model_dump()},
    }


def _rate_limited(ip: str) -> bool:
    now = time.time()
    hits = _ip_hits[ip]
    while hits and now - hits[0] > IP_WINDOW:
        hits.popleft()
    if len(hits) >= IP_LIMIT:
        return True
    hits.append(now)
    return False


def _log(row: InvestorSnapshot, text: str, by: str = "website"):
    row.activity = list(row.activity or []) + [
        {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "by": by, "text": text}]
    flag_modified(row, "activity")


# ── output ───────────────────────────────────────────────────────────────────

def _out(row: InvestorSnapshot, full: bool = False) -> dict:
    d = {
        "id": row.id, "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "name": row.name, "phone": row.phone, "area": row.area, "goal": row.goal,
        "lumpsum": row.lumpsum, "sip": row.sip, "score": row.score, "risk_type": row.risk_type,
        "split": row.split, "flags": row.flags or [], "mentor_to_decide": row.mentor_to_decide or [],
        "language": row.language, "stage": row.stage, "next_followup": row.next_followup,
        "time_buckets": row.time_buckets, "submissions": row.submissions,
        "plan_saved": bool(row.plan),
        "referral_agent": row.referral_agent,
    }
    if full:
        d.update({"answers": row.answers, "note": row.note, "plan": row.plan,
                  "activity": row.activity or [], "source_page": row.source_page, "utm": row.utm})
    return d


# ── public: website → CRM ────────────────────────────────────────────────────

def _website_only(key: str):
    if not settings.website_ingest_key:
        raise HTTPException(503, "Website ingest is off: set WEBSITE_INGEST_KEY")
    if key != settings.website_ingest_key:
        raise HTTPException(401, "Bad website key")


def _ip(request: Request, x_client_ip: str) -> str:
    return (x_client_ip or (request.client.host if request.client else "") or "?").split(",")[0].strip()


class UnlockIn(BaseModel):
    password: str = ""


@router.post("/api/investor-snapshot/unlock")
def unlock_snapshot(data: UnlockIn, request: Request,
                    x_website_key: str = Header(default=""), x_client_ip: str = Header(default="")):
    _website_only(x_website_key)
    _check_password(data.password, _ip(request, x_client_ip))
    return {"ok": True}


@router.post("/api/investor-snapshot")
def submit_snapshot(data: SnapshotIn, request: Request, db: Session = Depends(get_db),
                    x_website_key: str = Header(default=""), x_client_ip: str = Header(default="")):
    _website_only(x_website_key)
    if data.website.strip():                         # honeypot: pretend success, store nothing
        return {"ok": True, "id": None}
    ip = _ip(request, x_client_ip)
    _check_password(data.password, ip)
    if _rate_limited(ip):
        raise HTTPException(429, "Too many forms from this connection. Please try again later.")

    name = re.sub(r"\s+", " ", data.name or "").strip()[:255]
    if len(name) < 2:
        raise HTTPException(422, "Please enter your name")
    phone = _valid_mobile(data.phone)
    if not data.consent:
        raise HTTPException(422, "Consent is needed so the mentor can call")

    c = compute(data)
    fields = dict(
        name=name, area=(data.area or "").strip()[:255] or None, goal=c["goal"],
        lumpsum=c["lumpsum"], sip=c["sip"], time_buckets=c["time_buckets"], score=c["score"],
        risk_type=c["risk_type"], split=c["split"], flags=c["flags"],
        mentor_to_decide=c["mentor_to_decide"], answers=c["answers"],
        note=(data.note or "").strip()[:MAX_NOTE] or None,
        language="kn" if data.language == "kn" else "en",
        source_page=(data.page or "")[:255] or None,
        utm={k: str(v)[:255] for k, v in (data.utm or {}).items()} or None,
    )

    agent_id = attribute(db, phone, data.ref, name, "snapshot")
    if agent_id:
        fields["ref_agent_id"] = agent_id

    since = datetime.now(timezone.utc) - timedelta(hours=DEDUPE_HOURS)
    row = (db.query(InvestorSnapshot)
           .filter(InvestorSnapshot.phone == phone, InvestorSnapshot.created_at >= since)
           .order_by(InvestorSnapshot.id.desc()).first())
    if row:
        # same number again within 24 h (back button, retry, re-take) → update, never a second row
        same = all(getattr(row, k) == v for k, v in fields.items())
        if not same:
            for k, v in fields.items():
                setattr(row, k, v)
            if row.plan:          # mentor already worked on it — tell them answers changed
                _log(row, "Client submitted again with changed answers — check the plan")
            else:
                _log(row, "Client submitted again (answers updated)")
        row.submissions = (row.submissions or 1) + 1
        db.commit()
        return {"ok": True, "id": row.id, "duplicate": True, "risk_type": row.risk_type, "score": row.score}

    row = InvestorSnapshot(phone=phone, stage="New", submissions=1, **fields)
    _log(row, f"Investor Snapshot received · {c['risk_type']} · {c['score']}/25")
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"ok": True, "id": row.id, "duplicate": False, "risk_type": row.risk_type, "score": row.score}


# ── CRM ──────────────────────────────────────────────────────────────────────

def _filtered(db: Session, q: str, risk_type: str, flag: str, stage: str, due: str,
              date_from: str, date_to: str):
    query = db.query(InvestorSnapshot)
    if q:
        like = f"%{q.strip()}%"
        digits = re.sub(r"\D+", "", q)
        conds = [InvestorSnapshot.name.ilike(like), InvestorSnapshot.area.ilike(like),
                 InvestorSnapshot.goal.ilike(like), InvestorSnapshot.note.ilike(like)]
        if len(digits) >= 4:
            conds.append(InvestorSnapshot.phone.ilike(f"%{digits}%"))
        query = query.filter(or_(*conds))
    if risk_type:
        query = query.filter(InvestorSnapshot.risk_type == risk_type)
    if stage:
        query = query.filter(InvestorSnapshot.stage == stage)
    if flag:
        query = query.filter(cast(InvestorSnapshot.flags, String).ilike(f"%{flag}%"))
    today = date.today().isoformat()
    if due == "today":
        query = query.filter(InvestorSnapshot.next_followup == today)
    elif due == "overdue":
        query = query.filter(InvestorSnapshot.next_followup < today, InvestorSnapshot.next_followup != "")
    elif due == "week":
        query = query.filter(InvestorSnapshot.next_followup >= today,
                             InvestorSnapshot.next_followup <= (date.today() + timedelta(days=7)).isoformat())
    try:
        if date_from:
            query = query.filter(InvestorSnapshot.created_at >= datetime.combine(
                date.fromisoformat(date_from), datetime.min.time(), tzinfo=timezone.utc))
        if date_to:
            query = query.filter(InvestorSnapshot.created_at < datetime.combine(
                date.fromisoformat(date_to) + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc))
    except ValueError:
        raise HTTPException(400, "Dates must look like 2026-11-30")
    return query


SORTS = {
    "latest": [InvestorSnapshot.id.desc()],
    "oldest": [InvestorSnapshot.id.asc()],
    "score_high": [InvestorSnapshot.score.desc(), InvestorSnapshot.id.desc()],
    "score_low": [InvestorSnapshot.score.asc(), InvestorSnapshot.id.desc()],
    "followup": [InvestorSnapshot.next_followup.is_(None), InvestorSnapshot.next_followup.asc(),
                 InvestorSnapshot.id.desc()],
    "amount": [InvestorSnapshot.lumpsum.desc(), InvestorSnapshot.sip.desc()],
    "name": [InvestorSnapshot.name.asc()],
}


@router.get("/investor-snapshots")
def list_snapshots(q: str = "", risk_type: str = "", flag: str = "", stage: str = "", due: str = "",
                   date_from: str = "", date_to: str = "", sort: str = "latest",
                   limit: int = Query(200, le=2000), offset: int = 0,
                   db: Session = Depends(get_db), user: str = Depends(require_user)):
    if sort not in SORTS:
        raise HTTPException(400, f"sort must be one of: {', '.join(SORTS)}")
    query = _filtered(db, q, risk_type, flag, stage, due, date_from, date_to)
    total = query.count()
    rows = query.order_by(*SORTS[sort]).offset(offset).limit(limit).all()
    return {"total": total, "rows": [_out(r) for r in rows]}


@router.get("/investor-snapshots/summary")
def snapshot_summary(db: Session = Depends(get_db), user: str = Depends(require_user)):
    rows = db.query(InvestorSnapshot.stage, InvestorSnapshot.risk_type, InvestorSnapshot.flags,
                    InvestorSnapshot.next_followup, InvestorSnapshot.created_at,
                    InvestorSnapshot.lumpsum, InvestorSnapshot.sip).all()
    today = date.today()
    week_ago = datetime.now(timezone.utc) - timedelta(days=7)
    by_stage = {s: 0 for s in STAGES}
    by_risk = {r: 0 for r in RISK_TYPES}
    flags = {FLAG_PROTECT: 0, FLAG_TAX: 0, FLAG_MENTOR: 0}
    due_today = overdue = new_week = 0
    lump_total = sip_total = 0
    for st, rt, fl, nf, ca, lu, si in rows:
        by_stage[st] = by_stage.get(st, 0) + 1
        if rt:
            by_risk[rt] = by_risk.get(rt, 0) + 1
        for f in fl or []:
            key = FLAG_MENTOR if f.startswith(FLAG_MENTOR) else f
            flags[key] = flags.get(key, 0) + 1
        if nf and st not in ("Invested", "Not interested"):
            if nf == today.isoformat():
                due_today += 1
            elif nf < today.isoformat():
                overdue += 1
        if ca and (ca if ca.tzinfo else ca.replace(tzinfo=timezone.utc)) >= week_ago:
            new_week += 1
        lump_total += lu or 0
        sip_total += si or 0
    return {"total": len(rows), "new_this_week": new_week, "due_today": due_today, "overdue": overdue,
            "lumpsum_total": lump_total, "sip_total": sip_total,
            "by_stage": by_stage, "by_risk_type": by_risk, "flags": flags,
            "stages": STAGES, "risk_types": RISK_TYPES}


CSV_COLS = ["id", "created_at", "name", "phone", "area", "goal", "lumpsum", "sip", "score", "risk_type",
            "equity", "international", "debt", "gold_silver", "reit_invit", "flags", "mentor_to_decide",
            "stage", "next_followup", "language", "note", "referral_agent"]


@router.get("/investor-snapshots/export.csv")
def export_snapshots(q: str = "", risk_type: str = "", flag: str = "", stage: str = "", due: str = "",
                     date_from: str = "", date_to: str = "", sort: str = "latest",
                     db: Session = Depends(get_db), user: str = Depends(require_user)):
    query = _filtered(db, q, risk_type, flag, stage, due, date_from, date_to)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLS)
    for r in query.order_by(*SORTS.get(sort, SORTS["latest"])).limit(20000):
        split = (r.plan or {}).get("split") or r.split or {}
        w.writerow([r.id, r.created_at.isoformat() if r.created_at else "", r.name, r.phone, r.area or "",
                    r.goal or "", r.lumpsum or 0, r.sip or 0, r.score, r.risk_type,
                    *[split.get(k, "") for k in SPLIT_KEYS],
                    "; ".join(r.flags or []), "; ".join(r.mentor_to_decide or []),
                    r.stage, r.next_followup or "", r.language or "", (r.note or "").replace("\n", " "), r.referral_agent or ""])
    buf.seek(0)
    name = f"investor-snapshots-{date.today().isoformat()}.csv"
    return StreamingResponse(iter(["﻿" + buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


class PasswordIn(BaseModel):
    password: str = ""                                 # "" closes the form


@router.get("/investor-snapshots/settings")
def snapshot_settings(user: str = Depends(require_user)):
    pw = form_password()
    return {"password": pw, "form_open": bool(pw)}


@router.put("/investor-snapshots/settings")
def save_snapshot_settings(data: PasswordIn, user: str = Depends(require_user)):
    pw = (data.password or "").strip()
    if pw and len(_norm_pw(pw)) < 4:
        raise HTTPException(422, "Password needs at least 4 letters or numbers")
    if len(pw) > 60:
        raise HTTPException(422, "Password is too long")
    tokens.set_setting(PW_KEY, tokens._enc(pw) if pw else None)
    _pw_fails.clear()
    return {"password": pw, "form_open": bool(pw)}


@router.get("/investor-snapshots/{snap_id}")
def get_snapshot(snap_id: int, db: Session = Depends(get_db), user: str = Depends(require_user)):
    row = db.get(InvestorSnapshot, snap_id)
    if not row:
        raise HTTPException(404, "Investor Snapshot not found")
    out = _out(row, full=True)
    out["default_split"] = default_split(row.risk_type) if row.risk_type in RISK_TYPES else None
    # read-only hint: is this person also in the normal Leads list?
    lead = db.query(Lead.id).filter(Lead.phone == row.phone).order_by(Lead.id.desc()).first()
    out["lead_id"] = lead[0] if lead else None
    return out


class PlanIn(BaseModel):
    split: Optional[dict[str, float]] = None           # the 5 columns, total 100
    silver_pct: Optional[float] = None                 # silver share of the whole (Growth/Aggressive only)
    international_open: Optional[bool] = None          # mentor's Open/Paused check
    schemes: Optional[list[dict[str, Any]]] = None     # [{bucket, category, scheme, lumpsum, sip}]
    mentor_notes: Optional[str] = None
    decisions: Optional[dict[str, Any]] = None         # answers the mentor settled for "Not sure"


class SnapshotPatch(BaseModel):
    stage: Optional[str] = None
    next_followup: Optional[str] = None                # YYYY-MM-DD, "" clears
    risk_type: Optional[str] = None                    # mentor override
    plan: Optional[PlanIn] = None
    mark_plan_shared: bool = False                     # "Save & mark Plan shared"
    add_note: Optional[str] = None                     # goes to activity


def _check_plan(plan: PlanIn, risk_type: str) -> dict:
    out = plan.model_dump(exclude_none=True)
    if plan.split is not None:
        unknown = set(plan.split) - set(SPLIT_KEYS)
        if unknown:
            raise HTTPException(422, f"Unknown split column(s): {', '.join(sorted(unknown))}")
        split = {k: float(plan.split.get(k, 0) or 0) for k in SPLIT_KEYS}
        if any(v < 0 or v > 100 for v in split.values()):
            raise HTTPException(422, "Each % must be between 0 and 100")
        if abs(sum(split.values()) - 100) > 0.01:
            raise HTTPException(422, f"Split must total 100 (now {sum(split.values()):g})")
        out["split"] = {k: (int(v) if float(v).is_integer() else v) for k, v in split.items()}
        if plan.silver_pct:
            if risk_type not in ("Growth", "Aggressive"):
                raise HTTPException(422, "Silver is only for Growth / Aggressive")
            if plan.silver_pct > split["gold_silver"] / 3 + 0.01:
                raise HTTPException(422, "Silver can be at most one-third of the Gold + Silver slice")
    if plan.schemes is not None:
        if len(plan.schemes) > 60:
            raise HTTPException(422, "Too many scheme rows")
        out["schemes"] = [{k: (str(v)[:200] if isinstance(v, str) else v) for k, v in s.items()}
                          for s in plan.schemes if isinstance(s, dict)]
    if plan.mentor_notes is not None:
        out["mentor_notes"] = plan.mentor_notes[:MAX_NOTE]
    return out


@router.patch("/investor-snapshots/{snap_id}")
def update_snapshot(snap_id: int, data: SnapshotPatch, db: Session = Depends(get_db),
                    user: str = Depends(require_user)):
    row = db.get(InvestorSnapshot, snap_id)
    if not row:
        raise HTTPException(404, "Investor Snapshot not found")
    by = user or "team"

    if data.risk_type is not None and data.risk_type != row.risk_type:
        if data.risk_type not in RISK_TYPES:
            raise HTTPException(422, f"risk_type must be one of: {', '.join(RISK_TYPES)}")
        _log(row, f"Risk type changed: {row.risk_type} → {data.risk_type}", by)
        row.risk_type = data.risk_type

    if data.plan is not None:
        new = _check_plan(data.plan, row.risk_type)
        merged = {**(row.plan or {}), **new,
                  "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "saved_by": by}
        row.plan = merged
        flag_modified(row, "plan")
        s = merged.get("split")
        _log(row, "Plan saved" + (" · " + " / ".join(f"{s[k]:g}" for k in SPLIT_KEYS) if s else ""), by)

    stage = "Plan shared" if data.mark_plan_shared else data.stage
    if stage is not None and stage != row.stage:
        if stage not in STAGES:
            raise HTTPException(422, f"stage must be one of: {', '.join(STAGES)}")
        if stage == "Plan shared" and not row.plan:
            raise HTTPException(422, "Save a plan before marking it shared")
        _log(row, f"Stage: {row.stage} → {stage}", by)
        row.stage = stage

    if data.next_followup is not None:
        nf = data.next_followup.strip()
        if nf:
            try:
                nf = date.fromisoformat(nf[:10]).isoformat()
            except ValueError:
                raise HTTPException(422, "Follow-up date must look like 2026-12-02")
        if nf != (row.next_followup or ""):
            _log(row, f"Next follow-up: {nf or 'cleared'}", by)
            row.next_followup = nf or None

    if data.add_note and data.add_note.strip():
        _log(row, data.add_note.strip()[:MAX_NOTE], by)

    db.commit()
    db.refresh(row)
    return _out(row, full=True)
