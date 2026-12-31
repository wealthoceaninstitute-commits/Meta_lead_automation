"""
My Money Sankalpa (ನನ್ನ ಹಣದ ಸಂಕಲ್ಪ) → CRM.

The website page /sankalpa (password-protected) posts one JSON per finished Sankalpa through its own
server route, with the shared secret WEBSITE_INGEST_KEY in the X-Website-Key header (same key as the
Quiz and the Investor Snapshot). Rows go to their own table `sankalpa`; nothing else is touched.

Public (website server route only, X-Website-Key)
  POST  /api/sankalpa              website → save (validate, consent, spam, same client_ref = update,
                                   same phone within 24 h = one row)
CRM (login needed)
  GET   /sankalpa                  list · search · filter · sort
  GET   /sankalpa/summary          KPIs: due calls, starting this week, ₹ committed, by stage
  GET   /sankalpa/export.csv       CSV of the current filter
  GET   /sankalpa/{id}             one Sankalpa: every answer, vow, same person in Quiz / Snapshot / Leads
  PATCH /sankalpa/{id}             stage / follow-up / note
"""
from __future__ import annotations

import csv
import io
import re
import time
from collections import defaultdict, deque
from datetime import date, datetime, timedelta, timezone
from typing import Optional, Union

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from .auth import require_user
from .db import get_db
from .investor_snapshot import _ip, _valid_mobile, _website_only
from .models import InvestorSnapshot, Lead, Sankalpa, SeminarQuiz
from .referral import attribute

router = APIRouter(tags=["Sankalpa"])

STAGES = ["Committed", "Help to decide", "Called", "Account / KYC done", "Started", "Increased",
          "Missed – call again", "Not interested"]
CLOSED = ("Started", "Increased", "Not interested")
STATUS_NAME = {"new": "Just starting", "kyc": "Account ready", "inv": "Already investing"}
KINDS = ("sankalpa", "decide")
CALL_TIMES = {"m": "Morning", "a": "Afternoon", "e": "Evening", "w": "Weekend"}
DEDUPE_HOURS = 24
IP_LIMIT, IP_WINDOW = 120, 3600           # a class room shares one Wi-Fi
_ip_hits: dict[str, deque] = defaultdict(deque)
MAX_NOTE = 2000
SLUG = re.compile(r"^[a-z_]{1,20}$")


def _txt(s, n=255) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()[:n]


def _slugs(v) -> list[str]:
    return [x for x in (v or [])[:12] if isinstance(x, str) and SLUG.match(x)]


def _labels(v) -> list[str]:
    return [_txt(x, 120) for x in (v or [])[:12] if isinstance(x, str) and _txt(x, 120)]


def _day(s) -> Optional[str]:
    if not s:
        return None
    try:
        return date.fromisoformat(str(s)[:10]).isoformat()
    except ValueError:
        raise HTTPException(422, "Dates must look like 2026-12-05")


def _soft_day(s) -> Optional[str]:
    try:
        return _day(s)
    except HTTPException:
        return None                               # a bad ?class= in a shared link must not block the Sankalpa


def _amount(v) -> Optional[int]:
    if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v <= 100_00_00_000:
        return int(v)
    return None                                   # "ns" (not sure) / none


def _call_date(start: Optional[str]) -> Optional[str]:
    if not start:
        return None
    d = date.fromisoformat(start) - timedelta(days=2)
    return max(d, date.today()).isoformat()


class LabelsIn(BaseModel):
    who: list[str] = Field(default_factory=list)
    goals: list[str] = Field(default_factory=list)
    first_goal: Optional[str] = ""
    years: Optional[str] = ""
    protect: list[str] = Field(default_factory=list)
    prods: list[str] = Field(default_factory=list)
    acts: list[str] = Field(default_factory=list)
    obs: list[str] = Field(default_factory=list)


class SankalpaIn(BaseModel):
    name: str = ""
    phone: str = ""
    consent: bool = False
    language: str = "en"
    kind: str = "sankalpa"
    status: Optional[str] = None
    who: list[str] = Field(default_factory=list)
    goals: list[str] = Field(default_factory=list)
    first_goal: Optional[str] = None
    years: Optional[int] = None                   # 0 = not sure
    protect: list[str] = Field(default_factory=list)
    prods: list[str] = Field(default_factory=list)
    sip: Optional[Union[int, float, str]] = None  # number or "ns"
    lump: Optional[Union[int, float, str]] = None
    stepup: bool = False
    ladder: bool = False
    start_date: Optional[str] = None
    date_kind: Optional[str] = None
    acts: list[str] = Field(default_factory=list)
    obs: list[str] = Field(default_factory=list)
    signed_name: Optional[str] = ""
    promise: bool = False
    decide_date: Optional[str] = None
    call_time: Optional[str] = None               # m | a | e | w
    class_date: Optional[str] = None
    vow: Optional[str] = ""
    labels: LabelsIn = Field(default_factory=LabelsIn)
    page: Optional[str] = ""
    client_ref: Optional[str] = ""
    website: Optional[str] = ""                   # honeypot — real visitors never fill it
    ref: Optional[str] = ""                       # referral agent code, added by the website server


def _rate_limited(ip: str) -> bool:
    now = time.time()
    hits = _ip_hits[ip]
    while hits and now - hits[0] > IP_WINDOW:
        hits.popleft()
    if len(hits) >= IP_LIMIT:
        return True
    hits.append(now)
    return False


def _log(row: Sankalpa, text: str, by: str = "website"):
    row.activity = list(row.activity or []) + [
        {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "by": by, "text": text}]
    flag_modified(row, "activity")


def _rs(n: Optional[int]) -> str:
    return f"₹{n:,}" if n else ""


def _out(row: Sankalpa, full: bool = False) -> dict:
    d = {
        "id": row.id, "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "name": row.name, "phone": row.phone, "language": row.language, "kind": row.kind,
        "status": row.status, "status_label": STATUS_NAME.get(row.status or "", ""),
        "goals_text": row.goals_text, "products_text": row.products_text,
        "sip": row.sip, "lump": row.lump, "ladder": row.ladder,
        "start_date": row.start_date, "decide_date": row.decide_date, "call_date": row.call_date,
        "call_time": row.call_time, "class_date": row.class_date,
        "stage": row.stage, "next_followup": row.next_followup, "submissions": row.submissions,
        "referral_agent": row.referral_agent,
    }
    if full:
        d.update({"vow": row.vow, "signed_name": row.signed_name, "plan": row.plan or {},
                  "activity": row.activity or [], "source_page": row.source_page})
    return d


# ── public: website → CRM ────────────────────────────────────────────────────

@router.post("/api/sankalpa")
def submit_sankalpa(data: SankalpaIn, request: Request, db: Session = Depends(get_db),
                    x_website_key: str = Header(default=""), x_client_ip: str = Header(default="")):
    _website_only(x_website_key)
    if (data.website or "").strip():                          # honeypot: pretend success, store nothing
        return {"ok": True, "id": None}
    ref = (data.client_ref or "").strip()[:64]
    ct = CALL_TIMES.get(data.call_time or "")
    if ref:
        seen = db.query(Sankalpa).filter(Sankalpa.client_ref == ref).first()
        if seen:                                       # same Sankalpa re-sent: only the call time can change
            if ct and ct != seen.call_time:
                seen.call_time = ct
                _log(seen, f"Best time to call: {ct}")
                db.commit()
            return {"ok": True, "id": seen.id, "duplicate": True}
    if _rate_limited(_ip(request, x_client_ip)):
        raise HTTPException(429, "Too many from this connection. Please try again later.")

    name = _txt(data.name)
    if len(name) < 2:
        raise HTTPException(422, "Please enter your name")
    phone = _valid_mobile(data.phone)
    if not data.consent:
        raise HTTPException(422, "Consent is needed so the mentor can contact you")
    if data.kind not in KINDS:
        raise HTTPException(422, "kind must be sankalpa or decide")
    start = _day(data.start_date)
    decide = _day(data.decide_date)
    if data.kind == "sankalpa":
        if not start:
            raise HTTPException(422, "Please pick a start date")
        if len(_txt(data.signed_name)) < 2 or not data.promise:
            raise HTTPException(422, "Please sign with your name and tick the promise")
    elif not decide:
        raise HTTPException(422, "Please pick a date to decide by")

    lab = data.labels
    sip, lump = _amount(data.sip), _amount(data.lump)
    plan = {
        "status": data.status if data.status in STATUS_NAME else None,
        "who": _slugs(data.who), "who_labels": _labels(lab.who),
        "goals": _slugs(data.goals), "goal_labels": _labels(lab.goals),
        "first_goal": _txt(lab.first_goal, 120) or None,
        "years": data.years if isinstance(data.years, int) and 0 <= data.years <= 60 else None,
        "years_label": _txt(lab.years, 40) or None,
        "protect": _slugs(data.protect), "protect_labels": _labels(lab.protect),
        "prods": _slugs(data.prods), "prod_labels": _labels(lab.prods),
        "sip": sip, "sip_not_sure": data.sip == "ns", "lump": lump, "lump_not_sure": data.lump == "ns",
        "stepup": bool(data.stepup), "ladder": bool(data.ladder),
        "date_kind": _txt(data.date_kind, 20) or None,
        "acts": _slugs(data.acts), "act_labels": _labels(lab.acts),
        "obs": _slugs(data.obs), "obs_labels": _labels(lab.obs),
        "promise": bool(data.promise),
    }
    call = _call_date(start) if data.kind == "sankalpa" else (decide if decide and decide >= date.today().isoformat() else date.today().isoformat())
    fields = dict(
        name=name, language="kn" if data.language == "kn" else "en", kind=data.kind, status=plan["status"],
        goals_text=", ".join(plan["goal_labels"])[:500] or None,
        products_text=", ".join(plan["prod_labels"])[:500] or None,
        sip=sip, lump=lump, ladder=plan["ladder"], start_date=start if data.kind == "sankalpa" else None,
        decide_date=decide if data.kind == "decide" else None, call_date=call,
        call_time=ct, class_date=_soft_day(data.class_date),
        signed_name=_txt(data.signed_name) or None, vow=_txt(data.vow, 2000) or None, plan=plan,
        client_ref=ref or None, source_page=_txt(data.page) or None)
    what = (f"Sankalpa signed · starts {start}" if data.kind == "sankalpa" else f"Wants help to decide · by {decide}")
    money = " · ".join(x for x in [f"SIP {_rs(sip)}/month" if sip else "", f"Lumpsum {_rs(lump)}" if lump else "",
                                   "₹100 start" if plan["ladder"] else ""] if x)
    if money:
        what += f" · {money}"

    agent_id = attribute(db, phone, data.ref, name, "sankalpa")
    if agent_id:
        fields["ref_agent_id"] = agent_id

    since = datetime.now(timezone.utc) - timedelta(hours=DEDUPE_HOURS)
    row = (db.query(Sankalpa).filter(Sankalpa.phone == phone, Sankalpa.created_at >= since)
           .order_by(Sankalpa.id.desc()).first())
    if row:                                            # same person again within 24 h → one row, latest wins
        for k, v in fields.items():
            setattr(row, k, v)
        row.submissions = (row.submissions or 1) + 1
        if row.stage in ("Committed", "Help to decide"):
            row.stage = "Committed" if data.kind == "sankalpa" else "Help to decide"
        row.next_followup = call
        _log(row, "Made the Sankalpa again · " + what)
        db.commit()
        return {"ok": True, "id": row.id, "duplicate": True}

    row = Sankalpa(phone=phone, submissions=1, stage="Committed" if data.kind == "sankalpa" else "Help to decide",
                   next_followup=call, **fields)
    _log(row, what)
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"ok": True, "id": row.id, "duplicate": False}


# ── CRM ──────────────────────────────────────────────────────────────────────

def _filtered(db: Session, q: str, kind: str, status: str, stage: str, due: str, date_from: str, date_to: str):
    query = db.query(Sankalpa)
    if q:
        like = f"%{q.strip()}%"
        digits = re.sub(r"\D+", "", q)
        conds = [Sankalpa.name.ilike(like), Sankalpa.goals_text.ilike(like), Sankalpa.products_text.ilike(like)]
        if len(digits) >= 4:
            conds.append(Sankalpa.phone.ilike(f"%{digits}%"))
        query = query.filter(or_(*conds))
    if kind:
        query = query.filter(Sankalpa.kind == kind)
    if status:
        query = query.filter(Sankalpa.status == status)
    if stage:
        query = query.filter(Sankalpa.stage == stage)
    today = date.today().isoformat()
    week = (date.today() + timedelta(days=7)).isoformat()
    if due == "today":
        query = query.filter(Sankalpa.next_followup == today)
    elif due == "overdue":
        query = query.filter(Sankalpa.next_followup < today, Sankalpa.next_followup != "",
                             Sankalpa.stage.notin_(CLOSED))
    elif due == "week":
        query = query.filter(Sankalpa.start_date >= today, Sankalpa.start_date <= week)
    try:
        if date_from:
            query = query.filter(Sankalpa.created_at >= datetime.combine(
                date.fromisoformat(date_from), datetime.min.time(), tzinfo=timezone.utc))
        if date_to:
            query = query.filter(Sankalpa.created_at < datetime.combine(
                date.fromisoformat(date_to) + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc))
    except ValueError:
        raise HTTPException(400, "Dates must look like 2026-11-30")
    return query


SORTS = {
    "latest": [Sankalpa.id.desc()],
    "oldest": [Sankalpa.id.asc()],
    "start": [Sankalpa.start_date.is_(None), Sankalpa.start_date.asc(), Sankalpa.id.desc()],
    "followup": [Sankalpa.next_followup.is_(None), Sankalpa.next_followup.asc(), Sankalpa.id.desc()],
    "sip_high": [Sankalpa.sip.is_(None), Sankalpa.sip.desc(), Sankalpa.id.desc()],
    "name": [Sankalpa.name.asc()],
}


@router.get("/sankalpa")
def list_sankalpa(q: str = "", kind: str = "", status: str = "", stage: str = "", due: str = "",
                  date_from: str = "", date_to: str = "", sort: str = "latest",
                  limit: int = Query(200, le=2000), offset: int = 0,
                  db: Session = Depends(get_db), user: str = Depends(require_user)):
    if sort not in SORTS:
        raise HTTPException(400, f"sort must be one of: {', '.join(SORTS)}")
    query = _filtered(db, q, kind, status, stage, due, date_from, date_to)
    total = query.count()
    rows = query.order_by(*SORTS[sort]).offset(offset).limit(limit).all()
    return {"total": total, "rows": [_out(r) for r in rows]}


@router.get("/sankalpa/summary")
def sankalpa_summary(db: Session = Depends(get_db), user: str = Depends(require_user)):
    rows = db.query(Sankalpa).all()
    today = date.today()
    t, week, week_ago = today.isoformat(), (today + timedelta(days=7)).isoformat(), datetime.now(timezone.utc) - timedelta(days=7)
    by_stage = {s: 0 for s in STAGES}
    by_status = {k: 0 for k in STATUS_NAME}
    new_week = due_today = overdue = starting_week = ladder = 0
    sip_total = lump_total = 0
    for r in rows:
        by_stage[r.stage] = by_stage.get(r.stage, 0) + 1
        if r.status in by_status:
            by_status[r.status] += 1
        ca = r.created_at
        if ca and (ca if ca.tzinfo else ca.replace(tzinfo=timezone.utc)) >= week_ago:
            new_week += 1
        if r.next_followup and r.stage not in CLOSED:
            if r.next_followup == t:
                due_today += 1
            elif r.next_followup < t:
                overdue += 1
        if r.start_date and t <= r.start_date <= week:
            starting_week += 1
        if r.kind == "sankalpa" and r.stage != "Not interested":
            sip_total += r.sip or 0
            lump_total += r.lump or 0
        ladder += 1 if r.ladder else 0
    return {"total": len(rows), "people": len({r.phone for r in rows}), "new_this_week": new_week,
            "due_today": due_today, "overdue": overdue, "starting_this_week": starting_week,
            "sip_committed": sip_total, "lump_committed": lump_total, "ladder": ladder,
            "decide": sum(1 for r in rows if r.kind == "decide"),
            "by_stage": by_stage, "by_status": by_status, "stages": STAGES, "status_names": STATUS_NAME}


CSV_COLS = ["id", "created_at", "name", "phone", "kind", "status", "goals", "products", "sip_per_month", "lumpsum",
            "rs100_start", "start_date", "decide_date", "call_date", "call_time", "class_date", "stage",
            "next_followup", "language", "vow", "referral_agent"]


@router.get("/sankalpa/export.csv")
def export_sankalpa(q: str = "", kind: str = "", status: str = "", stage: str = "", due: str = "",
                    date_from: str = "", date_to: str = "", sort: str = "latest",
                    db: Session = Depends(get_db), user: str = Depends(require_user)):
    query = _filtered(db, q, kind, status, stage, due, date_from, date_to)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLS)
    for r in query.order_by(*SORTS.get(sort, SORTS["latest"])).limit(20000):
        w.writerow([r.id, r.created_at.isoformat() if r.created_at else "", r.name, r.phone, r.kind,
                    STATUS_NAME.get(r.status or "", ""), r.goals_text or "", r.products_text or "", r.sip or "",
                    r.lump or "", "yes" if r.ladder else "", r.start_date or "", r.decide_date or "",
                    r.call_date or "", r.call_time or "", r.class_date or "", r.stage, r.next_followup or "",
                    r.language or "", r.vow or "", r.referral_agent or ""])
    buf.seek(0)
    fname = f"sankalpa-{date.today().isoformat()}.csv"
    return StreamingResponse(iter(["﻿" + buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@router.get("/sankalpa/{sid}")
def get_sankalpa(sid: int, db: Session = Depends(get_db), user: str = Depends(require_user)):
    row = db.get(Sankalpa, sid)
    if not row:
        raise HTTPException(404, "Sankalpa not found")
    out = _out(row, full=True)
    others = (db.query(Sankalpa).filter(Sankalpa.phone == row.phone, Sankalpa.id != row.id)
              .order_by(Sankalpa.id.desc()).limit(20).all())
    out["other_sankalpas"] = [_out(o) for o in others]
    # read-only links: is this person also in the Quiz / Investor Snapshot / Leads?
    quiz = (db.query(SeminarQuiz).filter(SeminarQuiz.phone == row.phone).order_by(SeminarQuiz.id.desc()).limit(10).all())
    out["quiz_results"] = [{"id": z.id, "quiz_key": z.quiz_key, "score": z.score, "total": z.total, "band": z.band,
                            "created_at": z.created_at.isoformat() if z.created_at else None} for z in quiz]
    snap = db.query(InvestorSnapshot.id).filter(InvestorSnapshot.phone == row.phone).order_by(InvestorSnapshot.id.desc()).first()
    lead = db.query(Lead.id).filter(Lead.phone == row.phone).order_by(Lead.id.desc()).first()
    out["snapshot_id"] = snap[0] if snap else None
    out["lead_id"] = lead[0] if lead else None
    return out


class SankalpaPatch(BaseModel):
    stage: Optional[str] = None
    next_followup: Optional[str] = None        # YYYY-MM-DD, "" clears
    add_note: Optional[str] = None


@router.patch("/sankalpa/{sid}")
def update_sankalpa(sid: int, data: SankalpaPatch, db: Session = Depends(get_db), user: str = Depends(require_user)):
    row = db.get(Sankalpa, sid)
    if not row:
        raise HTTPException(404, "Sankalpa not found")
    by = user or "team"
    if data.stage is not None and data.stage != row.stage:
        if data.stage not in STAGES:
            raise HTTPException(422, f"stage must be one of: {', '.join(STAGES)}")
        _log(row, f"Stage: {row.stage} → {data.stage}", by)
        row.stage = data.stage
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
