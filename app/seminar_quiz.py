"""
Quiz (ರಸಪ್ರಶ್ನೆ) → CRM.

The website page /quiz posts one JSON per finished slot (10 answers) through its own server route,
with the shared secret WEBSITE_INGEST_KEY in the X-Website-Key header (same key as the website events
and the Investor Snapshot). Rows go to their own table `seminar_quiz`; `leads`, `investor_snapshots`,
the Meta ad lead flow and every existing endpoint are untouched.

The server re-scores every answer from app/quiz_bank.py (generated from the website's question bank),
so the CRM never trusts a score typed in a browser.

Public (website server route only, X-Website-Key)
  POST  /api/seminar-quiz                 website → save (validate, consent, spam, 24 h re-take fold-in)
CRM (login needed)
  GET   /seminar-quiz                     list · search · filter · sort
  GET   /seminar-quiz/summary             KPIs, by quiz, score bands, before → after
  GET   /seminar-quiz/export.csv          CSV of the current filter
  GET   /seminar-quiz/{id}                one result: every question + answer, other quizzes by the same person
  PATCH /seminar-quiz/{id}                stage / follow-up / note
"""
from __future__ import annotations

import csv
import io
import re
import time
from collections import defaultdict, deque
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from .auth import require_user
from .db import get_db
from .investor_snapshot import _ip, _valid_mobile, _website_only
from .models import InvestorSnapshot, Lead, SeminarQuiz
from .referral import attribute
from .quiz_bank import BANK, SECTIONS

router = APIRouter(tags=["Quiz"])

QUIZZES = {"invest": ("fresher", "experienced"), "trade": ("fresher", "experienced"), "mf": ("fresher", "experienced")}
SLOTS = ("pre", "post")
BANDS = [(8, "Strong"), (5, "Good start"), (0, "Beginner")]
BAND_NAMES = [b[1] for b in BANDS]
STAGES = ["New", "Called", "Joined free class", "Joined course", "Not interested"]
LEVEL_NAME = {"fresher": "Fresher", "experienced": "Experienced"}
SLOT_NAME = {"pre": "Before class", "post": "After class"}

DEDUPE_HOURS = 24
# a seminar room shares one Wi-Fi, so the per-connection limit is generous
IP_LIMIT, IP_WINDOW = 120, 3600
_ip_hits: dict[str, deque] = defaultdict(deque)
MAX_NOTE = 2000


def band_for(score: int) -> str:
    for mn, name in BANDS:
        if score >= mn:
            return name
    return BANDS[-1][1]


def quiz_label(quiz: str, level: str, slot: Optional[str]) -> str:
    s = f"{SECTIONS.get(quiz, quiz)} · {LEVEL_NAME.get(level, level)}"
    return s + (f" · {SLOT_NAME[slot]}" if slot in SLOT_NAME else "")


# ── input ────────────────────────────────────────────────────────────────────

class AnswerIn(BaseModel):
    id: str
    chosen: Optional[int] = None


class QuizIn(BaseModel):
    name: str = ""
    phone: str = ""
    place: str = ""
    consent: bool = False
    language: str = "en"
    quiz: str = ""
    level: str = ""
    slot: Optional[str] = None
    answers: list[AnswerIn] = Field(default_factory=list)
    page: Optional[str] = ""
    session_ref: Optional[str] = ""
    client_ref: Optional[str] = ""
    website: Optional[str] = ""             # honeypot — real visitors never fill it
    ref: Optional[str] = ""                 # referral agent code, added by the website server
    # score / total / quiz_key / correct / ok may be sent by the browser; they are ignored and re-computed


def score_answers(quiz: str, level: str, slot: Optional[str], answers: list[AnswerIn]) -> dict:
    if quiz not in QUIZZES:
        raise HTTPException(422, f"quiz must be one of: {', '.join(QUIZZES)}")
    if level not in QUIZZES[quiz]:
        raise HTTPException(422, "level must be fresher or experienced")
    if quiz == "mf":
        if slot not in SLOTS:
            raise HTTPException(422, "slot must be pre or post for the mutual fund class quiz")
        key = f"mf.{level}.{slot}"
    else:
        slot = None
        key = f"{quiz}.{level}"
    bank = BANK[key]
    given = {a.id: a.chosen for a in answers}
    if set(given) != {q["id"] for q in bank}:
        raise HTTPException(422, "Answers don't match this quiz's questions")
    out, score = [], 0
    for q in bank:
        c = given[q["id"]]
        if c is not None and not (isinstance(c, int) and 0 <= c < len(q["o"])):
            raise HTTPException(422, f"Answer '{q['id']}' is out of range")
        ok = c == q["a"]
        score += ok
        out.append({"id": q["id"], "chosen": c, "correct": q["a"], "ok": ok})
    return {"quiz_key": key, "slot": slot, "score": score, "total": len(bank), "band": band_for(score), "answers": out}


def _rate_limited(ip: str) -> bool:
    now = time.time()
    hits = _ip_hits[ip]
    while hits and now - hits[0] > IP_WINDOW:
        hits.popleft()
    if len(hits) >= IP_LIMIT:
        return True
    hits.append(now)
    return False


def _log(row: SeminarQuiz, text: str, by: str = "website"):
    row.activity = list(row.activity or []) + [
        {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "by": by, "text": text}]
    flag_modified(row, "activity")


def _out(row: SeminarQuiz, full: bool = False) -> dict:
    d = {
        "id": row.id, "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "name": row.name, "phone": row.phone, "place": row.place, "language": row.language,
        "quiz": row.quiz, "level": row.level, "slot": row.slot, "quiz_key": row.quiz_key,
        "quiz_label": quiz_label(row.quiz, row.level, row.slot),
        "score": row.score, "total": row.total, "band": row.band, "stage": row.stage,
        "next_followup": row.next_followup, "submissions": row.submissions, "session_ref": row.session_ref,
        "referral_agent": row.referral_agent,
    }
    if full:
        d.update({"answers": row.answers or [], "activity": row.activity or [], "source_page": row.source_page})
    return d


# ── public: website → CRM ────────────────────────────────────────────────────

@router.post("/api/seminar-quiz")
def submit_quiz(data: QuizIn, request: Request, db: Session = Depends(get_db),
                x_website_key: str = Header(default=""), x_client_ip: str = Header(default="")):
    _website_only(x_website_key)
    if (data.website or "").strip():                          # honeypot: pretend success, store nothing
        return {"ok": True, "id": None}
    ref = (data.client_ref or "").strip()[:64]
    if ref:                                           # offline queue re-sent the same result
        seen = db.query(SeminarQuiz).filter(SeminarQuiz.client_ref == ref).first()
        if seen:
            return {"ok": True, "id": seen.id, "duplicate": True, "score": seen.score, "band": seen.band}
    if _rate_limited(_ip(request, x_client_ip)):
        raise HTTPException(429, "Too many results from this connection. Please try again later.")

    name = re.sub(r"\s+", " ", data.name or "").strip()[:255]
    if len(name) < 2:
        raise HTTPException(422, "Please enter your name")
    phone = _valid_mobile(data.phone)
    place = re.sub(r"\s+", " ", data.place or "").strip()[:255]
    if not place:
        raise HTTPException(422, "Please enter your place")
    if not data.consent:
        raise HTTPException(422, "Consent is needed so the mentor can contact you")

    s = score_answers(data.quiz, data.level, data.slot, data.answers)
    fields = dict(name=name, place=place, language="kn" if data.language == "kn" else "en",
                  quiz=data.quiz, level=data.level, slot=s["slot"], quiz_key=s["quiz_key"],
                  score=s["score"], total=s["total"], band=s["band"], answers=s["answers"],
                  session_ref=(data.session_ref or "")[:64] or None, client_ref=ref or None,
                  source_page=(data.page or "")[:255] or None)
    label = quiz_label(data.quiz, data.level, s["slot"])
    agent_id = attribute(db, phone, data.ref, name, "quiz")
    if agent_id:
        fields["ref_agent_id"] = agent_id

    since = datetime.now(timezone.utc) - timedelta(hours=DEDUPE_HOURS)
    row = (db.query(SeminarQuiz)
           .filter(SeminarQuiz.phone == phone, SeminarQuiz.quiz_key == s["quiz_key"], SeminarQuiz.created_at >= since)
           .order_by(SeminarQuiz.id.desc()).first())
    if row:
        # same person, same quiz again within 24 h → one row; the latest attempt counts
        prev = row.score
        for k, v in fields.items():
            setattr(row, k, v)
        row.submissions = (row.submissions or 1) + 1
        _log(row, f"Took the quiz again · {s['score']}/{s['total']} (before: {prev}/{s['total']})")
        db.commit()
        return {"ok": True, "id": row.id, "duplicate": True, "score": row.score, "band": row.band}

    row = SeminarQuiz(phone=phone, stage="New", submissions=1, **fields)
    _log(row, f"Quiz finished · {label} · {s['score']}/{s['total']} ({s['band']})")
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"ok": True, "id": row.id, "duplicate": False, "score": row.score, "band": row.band}


# ── CRM ──────────────────────────────────────────────────────────────────────

def _filtered(db: Session, q: str, quiz: str, level: str, slot: str, band: str, stage: str, due: str,
              date_from: str, date_to: str):
    query = db.query(SeminarQuiz)
    if q:
        like = f"%{q.strip()}%"
        digits = re.sub(r"\D+", "", q)
        conds = [SeminarQuiz.name.ilike(like), SeminarQuiz.place.ilike(like)]
        if len(digits) >= 4:
            conds.append(SeminarQuiz.phone.ilike(f"%{digits}%"))
        query = query.filter(or_(*conds))
    if quiz:
        query = query.filter(SeminarQuiz.quiz == quiz)
    if level:
        query = query.filter(SeminarQuiz.level == level)
    if slot:
        query = query.filter(SeminarQuiz.slot == slot)
    if band:
        query = query.filter(SeminarQuiz.band == band)
    if stage:
        query = query.filter(SeminarQuiz.stage == stage)
    today = date.today().isoformat()
    if due == "today":
        query = query.filter(SeminarQuiz.next_followup == today)
    elif due == "overdue":
        query = query.filter(SeminarQuiz.next_followup < today, SeminarQuiz.next_followup != "")
    try:
        if date_from:
            query = query.filter(SeminarQuiz.created_at >= datetime.combine(
                date.fromisoformat(date_from), datetime.min.time(), tzinfo=timezone.utc))
        if date_to:
            query = query.filter(SeminarQuiz.created_at < datetime.combine(
                date.fromisoformat(date_to) + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc))
    except ValueError:
        raise HTTPException(400, "Dates must look like 2026-11-30")
    return query


SORTS = {
    "latest": [SeminarQuiz.id.desc()],
    "oldest": [SeminarQuiz.id.asc()],
    "score_high": [SeminarQuiz.score.desc(), SeminarQuiz.id.desc()],
    "score_low": [SeminarQuiz.score.asc(), SeminarQuiz.id.desc()],
    "followup": [SeminarQuiz.next_followup.is_(None), SeminarQuiz.next_followup.asc(), SeminarQuiz.id.desc()],
    "name": [SeminarQuiz.name.asc()],
}


def _pairs(rows) -> dict:
    """phone+level → {pre, post} scores for the mutual fund class (latest of each)."""
    out: dict[tuple, dict] = {}
    for r in rows:
        if r.quiz != "mf" or r.slot not in SLOTS:
            continue
        k = (r.phone, r.level)
        cur = out.setdefault(k, {})
        if r.slot not in cur or r.id > cur[r.slot][0]:
            cur[r.slot] = (r.id, r.score)
    return out


@router.get("/seminar-quiz")
def list_quiz(q: str = "", quiz: str = "", level: str = "", slot: str = "", band: str = "", stage: str = "",
              due: str = "", date_from: str = "", date_to: str = "", sort: str = "latest",
              limit: int = Query(200, le=2000), offset: int = 0,
              db: Session = Depends(get_db), user: str = Depends(require_user)):
    if sort not in SORTS:
        raise HTTPException(400, f"sort must be one of: {', '.join(SORTS)}")
    query = _filtered(db, q, quiz, level, slot, band, stage, due, date_from, date_to)
    total = query.count()
    rows = query.order_by(*SORTS[sort]).offset(offset).limit(limit).all()
    # before → after for the MF class rows on this page
    phones = {r.phone for r in rows if r.quiz == "mf"}
    pairs = _pairs(db.query(SeminarQuiz).filter(SeminarQuiz.phone.in_(phones), SeminarQuiz.quiz == "mf").all()) if phones else {}
    out = []
    for r in rows:
        d = _out(r)
        p = pairs.get((r.phone, r.level)) if r.quiz == "mf" else None
        if p and "pre" in p and "post" in p:
            d["before_after"] = {"pre": p["pre"][1], "post": p["post"][1]}
        out.append(d)
    return {"total": total, "rows": out}


@router.get("/seminar-quiz/summary")
def quiz_summary(db: Session = Depends(get_db), user: str = Depends(require_user)):
    rows = db.query(SeminarQuiz).all()
    week_ago = datetime.now(timezone.utc) - timedelta(days=7)
    today = date.today().isoformat()
    by_quiz = {k: {"count": 0, "avg": 0.0} for k in QUIZZES}
    by_band = {b: 0 for b in BAND_NAMES}
    by_stage = {s: 0 for s in STAGES}
    sums = defaultdict(int)
    new_week = due_today = overdue = 0
    people = set()
    for r in rows:
        people.add(r.phone)
        by_quiz.setdefault(r.quiz, {"count": 0, "avg": 0.0})["count"] += 1
        sums[r.quiz] += r.score
        if r.band:
            by_band[r.band] = by_band.get(r.band, 0) + 1
        by_stage[r.stage] = by_stage.get(r.stage, 0) + 1
        ca = r.created_at
        if ca and (ca if ca.tzinfo else ca.replace(tzinfo=timezone.utc)) >= week_ago:
            new_week += 1
        if r.next_followup and r.stage not in ("Joined course", "Not interested"):
            if r.next_followup == today:
                due_today += 1
            elif r.next_followup < today:
                overdue += 1
    for k, v in by_quiz.items():
        v["avg"] = round(sums[k] / v["count"], 1) if v["count"] else 0
    pairs = [p for p in _pairs(rows).values() if "pre" in p and "post" in p]
    improved = sum(1 for p in pairs if p["post"][1] > p["pre"][1])
    avg_gain = round(sum(p["post"][1] - p["pre"][1] for p in pairs) / len(pairs), 1) if pairs else 0
    return {"total": len(rows), "people": len(people), "new_this_week": new_week,
            "due_today": due_today, "overdue": overdue,
            "by_quiz": by_quiz, "by_band": by_band, "by_stage": by_stage,
            "mf_before_after": {"pairs": len(pairs), "improved": improved, "avg_gain": avg_gain},
            "stages": STAGES, "bands": BAND_NAMES, "quiz_names": SECTIONS}


CSV_COLS = ["id", "created_at", "name", "phone", "place", "quiz", "level", "slot", "score", "total", "band",
            "stage", "next_followup", "language", "submissions", "wrong_questions", "referral_agent"]


@router.get("/seminar-quiz/export.csv")
def export_quiz(q: str = "", quiz: str = "", level: str = "", slot: str = "", band: str = "", stage: str = "",
                due: str = "", date_from: str = "", date_to: str = "", sort: str = "latest",
                db: Session = Depends(get_db), user: str = Depends(require_user)):
    query = _filtered(db, q, quiz, level, slot, band, stage, due, date_from, date_to)
    qtext = {x["id"]: x["q"] for qs in BANK.values() for x in qs}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLS)
    for r in query.order_by(*SORTS.get(sort, SORTS["latest"])).limit(20000):
        wrong = "; ".join(qtext.get(a["id"], a["id"]) for a in (r.answers or []) if not a.get("ok"))
        w.writerow([r.id, r.created_at.isoformat() if r.created_at else "", r.name, r.phone, r.place or "",
                    SECTIONS.get(r.quiz, r.quiz), LEVEL_NAME.get(r.level, r.level), SLOT_NAME.get(r.slot, ""),
                    r.score, r.total, r.band, r.stage, r.next_followup or "", r.language or "", r.submissions, wrong, r.referral_agent or ""])
    buf.seek(0)
    fname = f"quiz-results-{date.today().isoformat()}.csv"
    return StreamingResponse(iter(["﻿" + buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@router.get("/seminar-quiz/{quiz_id}")
def get_quiz(quiz_id: int, db: Session = Depends(get_db), user: str = Depends(require_user)):
    row = db.get(SeminarQuiz, quiz_id)
    if not row:
        raise HTTPException(404, "Quiz result not found")
    out = _out(row, full=True)
    bank = {x["id"]: x for x in BANK.get(row.quiz_key, [])}
    out["review"] = [{**a, "q": bank.get(a["id"], {}).get("q", a["id"]),
                      "options": bank.get(a["id"], {}).get("o", [])} for a in (row.answers or [])]
    others = (db.query(SeminarQuiz).filter(SeminarQuiz.phone == row.phone, SeminarQuiz.id != row.id)
              .order_by(SeminarQuiz.id.desc()).limit(30).all())
    out["other_results"] = [_out(o) for o in others]
    if row.quiz == "mf":
        p = _pairs([row, *others]).get((row.phone, row.level), {})
        if "pre" in p and "post" in p:
            out["before_after"] = {"pre": p["pre"][1], "post": p["post"][1]}
    # read-only hints: is this person also in Leads / Investor Snapshot?
    lead = db.query(Lead.id).filter(Lead.phone == row.phone).order_by(Lead.id.desc()).first()
    snap = db.query(InvestorSnapshot.id).filter(InvestorSnapshot.phone == row.phone).order_by(InvestorSnapshot.id.desc()).first()
    out["lead_id"] = lead[0] if lead else None
    out["snapshot_id"] = snap[0] if snap else None
    return out


class QuizPatch(BaseModel):
    stage: Optional[str] = None
    next_followup: Optional[str] = None        # YYYY-MM-DD, "" clears
    add_note: Optional[str] = None             # goes to activity


@router.patch("/seminar-quiz/{quiz_id}")
def update_quiz(quiz_id: int, data: QuizPatch, db: Session = Depends(get_db), user: str = Depends(require_user)):
    row = db.get(SeminarQuiz, quiz_id)
    if not row:
        raise HTTPException(404, "Quiz result not found")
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
