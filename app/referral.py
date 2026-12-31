"""
Referral agents (RA).

An agent shares a website link ( https://…/?ref=CODE ). The website keeps the code in a cookie and its
server adds it (field `ref`) to whatever it already sends to the CRM: website forms, Quiz, Sankalpa and
Investor Snapshot. The CRM flow itself is unchanged; the rows just get the agent's name.

Who belongs to whom (table `referrals`, one row per client mobile)
  active    first agent to bring a number the CRM had never seen. Later forms from that number are
            tagged to the same agent, with or without the link.
  review    the number was already in the CRM when the link was used. Nothing is shown to the agent
            until the team approves it (CRM → Referral Agents).
  rejected  the team said no.

An agent only ever sees rows tagged with their own id, and never the team's notes, plan or activity.

Website server only (X-Website-Key; agent calls also need the agent's own token)
  GET  /api/partner/code/{code}       agent's name for the "referred by" notice
  POST /api/partner/login             mobile + password → agent token
  GET  /api/partner/me
  GET  /api/partner/clients
  GET  /api/partner/clients/{id}
  POST /api/partner/password
CRM (team login)
  GET/POST /referral-agents, PATCH /referral-agents/{id}, GET /referral-agents/{id}/clients
  GET  /referrals/review, POST /referrals/{id}/approve|reject, POST /referrals/assign, DELETE /referrals/{id}
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from jose import JWTError, jwt
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .auth import require_user
from .config import settings
from .db import get_db
from .models import InvestorSnapshot, Lead, Referral, ReferralAgent, Sankalpa, SeminarQuiz
from .utils import clean_phone

router = APIRouter(tags=["Referral agents"])

TOKEN_DAYS = 7
PBKDF2_ROUNDS = 200_000
LOGIN_FAIL_LIMIT, LOGIN_FAIL_WINDOW = 8, 900
_fails: dict[str, deque] = defaultdict(deque)

# tables that carry ref_agent_id, with the column holding the client's mobile
TAGGED = (Lead, SeminarQuiz, Sankalpa, InvestorSnapshot)


def _utc_iso(dt: Optional[datetime]) -> Optional[str]:
    if not dt:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).isoformat()


def _phone10(phone: str) -> str:
    return re.sub(r"\D+", "", phone or "")[-10:]


def _mobile(raw: str) -> str:
    ten = _phone10(raw)
    if not re.fullmatch(r"[6-9]\d{9}", ten):
        raise HTTPException(422, "Enter a valid 10-digit mobile number")
    return "91" + ten


def clean_code(code) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(code or "").upper())[:20]


def _agent_by_code(db: Session, code) -> Optional[ReferralAgent]:
    code = clean_code(code)
    if not code:
        return None
    return db.query(ReferralAgent).filter(ReferralAgent.code == code, ReferralAgent.is_active.is_(True)).first()


def _known_in_crm(db: Session, phone: str) -> bool:
    like = f"%{_phone10(phone)}"
    return any(db.query(m.id).filter(m.phone.like(like)).first() for m in TAGGED)


# ── called by the website ingest code ───────────────────────────────────────

def attribute(db: Session, phone: str, code, name: str = "", via: str = "") -> Optional[int]:
    """Agent id to stamp on the row about to be saved, or None.
    Call BEFORE adding the row, so "already in the CRM" is judged on earlier rows only."""
    phone = clean_phone(phone)
    if len(_phone10(phone)) != 10:
        return None
    link = db.query(Referral).filter(Referral.phone == phone).first()
    if link:
        return link.agent_id if link.status == "active" else None
    agent = _agent_by_code(db, code)
    if not agent or _phone10(agent.phone) == _phone10(phone):
        return None
    status = "review" if _known_in_crm(db, phone) else "active"
    try:
        with db.begin_nested():
            db.add(Referral(phone=phone, agent_id=agent.id, status=status,
                            client_name=(name or "")[:255] or None, via=(via or "")[:40] or None))
    except IntegrityError:                      # two forms from one number at the same moment
        link = db.query(Referral).filter(Referral.phone == phone).first()
        return link.agent_id if link and link.status == "active" else None
    return agent.id if status == "active" else None


def _retag(db: Session, phone: str, agent_id: Optional[int]):
    """Put (or remove, agent_id=None) the agent on every existing row of this mobile."""
    like = f"%{_phone10(phone)}"
    for m in TAGGED:
        db.query(m).filter(m.phone.like(like)).update({m.ref_agent_id: agent_id}, synchronize_session=False)


# ── passwords and tokens ────────────────────────────────────────────────────

def hash_password(pw: str) -> str:
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), PBKDF2_ROUNDS).hex()
    return f"{salt}${h}"


def check_password(pw: str, stored: str) -> bool:
    try:
        salt, h = stored.split("$", 1)
        got = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), PBKDF2_ROUNDS).hex()
    except ValueError:
        return False
    return hmac.compare_digest(got, h)


def _partner_secret() -> str:
    # NOT the team secret: require_user() accepts any token signed with that one.
    return hmac.new(settings.jwt_secret.encode(), b"woi-referral-agent", hashlib.sha256).hexdigest()


def _token(agent: ReferralAgent) -> str:
    exp = datetime.now(timezone.utc) + timedelta(days=TOKEN_DAYS)
    return jwt.encode({"sub": str(agent.id), "ver": agent.token_version, "exp": exp},
                      _partner_secret(), algorithm=settings.jwt_algorithm)


def _website(x_website_key: str = Header(default="")):
    if not settings.website_ingest_key:
        raise HTTPException(503, "Website ingest is off: set WEBSITE_INGEST_KEY")
    if not hmac.compare_digest(x_website_key.encode(), settings.website_ingest_key.encode()):
        raise HTTPException(401, "Bad website key")


def require_agent(authorization: str = Header(default=""), db: Session = Depends(get_db),
                  _: None = Depends(_website)) -> ReferralAgent:
    try:
        data = jwt.decode(authorization.removeprefix("Bearer "), _partner_secret(),
                          algorithms=[settings.jwt_algorithm])
        agent = db.get(ReferralAgent, int(data["sub"]))
    except (JWTError, KeyError, ValueError):
        agent = None
        data = {}
    if not agent or not agent.is_active or data.get("ver") != agent.token_version:
        raise HTTPException(401, "Please log in again")
    return agent


def _blocked(key: str) -> bool:
    now = time.time()
    q = _fails[key]
    while q and now - q[0] > LOGIN_FAIL_WINDOW:
        q.popleft()
    return len(q) >= LOGIN_FAIL_LIMIT


# ── what an agent may see ───────────────────────────────────────────────────

def _lead_view(r: Lead) -> dict:
    return {"id": r.id, "created_at": _utc_iso(r.created_at), "status": r.status,
            "interest": r.campaign_name, "city": r.city,
            "session_day": r.session_day, "session_date": r.session_date, "session_time": r.session_time}


def _quiz_view(r: SeminarQuiz, review: bool = False) -> dict:
    from .seminar_quiz import quiz_label
    d = {"id": r.id, "created_at": _utc_iso(r.created_at), "label": quiz_label(r.quiz, r.level, r.slot),
         "score": r.score, "total": r.total, "band": r.band, "place": r.place, "stage": r.stage}
    if review:
        from .quiz_bank import BANK
        bank = {x["id"]: x for x in BANK.get(r.quiz_key, [])}
        d["review"] = [{**a, "q": bank.get(a["id"], {}).get("q", a["id"]),
                        "options": bank.get(a["id"], {}).get("o", [])} for a in (r.answers or [])]
    return d


def _sankalpa_view(r: Sankalpa) -> dict:
    p = r.plan or {}
    return {"id": r.id, "created_at": _utc_iso(r.created_at), "kind": r.kind, "stage": r.stage,
            "goals": p.get("goal_labels") or [], "first_goal": p.get("first_goal"),
            "products": p.get("prod_labels") or [], "years": p.get("years_label"),
            "sip": r.sip, "lump": r.lump, "ladder": r.ladder,
            "start_date": r.start_date, "decide_date": r.decide_date,
            "call_time": r.call_time, "vow": r.vow}


def _snapshot_view(r: InvestorSnapshot) -> dict:
    return {"id": r.id, "created_at": _utc_iso(r.created_at), "area": r.area, "goal": r.goal,
            "score": r.score, "risk_type": r.risk_type, "split": r.split, "lumpsum": r.lumpsum,
            "sip": r.sip, "flags": r.flags or [], "answers": (r.answers or {}).get("labels") or {},
            "note": r.note, "stage": r.stage}


def _client_data(db: Session, agent_id: int, phones: list[str]) -> dict[str, dict]:
    """phone(10) → {leads, quiz, sankalpa, snapshot} rows tagged to this agent."""
    out: dict[str, dict] = defaultdict(lambda: {"leads": [], "quiz": [], "sankalpa": [], "snapshot": []})
    wanted = {_phone10(p) for p in phones}
    for key, model in (("leads", Lead), ("quiz", SeminarQuiz), ("sankalpa", Sankalpa), ("snapshot", InvestorSnapshot)):
        for r in db.query(model).filter(model.ref_agent_id == agent_id).order_by(model.id.desc()):
            if _phone10(r.phone) in wanted:
                out[_phone10(r.phone)][key].append(r)
    return out


def _clients(db: Session, agent_id: int) -> list[dict]:
    links = (db.query(Referral).filter(Referral.agent_id == agent_id, Referral.status == "active")
             .order_by(Referral.id.desc()).all())
    data = _client_data(db, agent_id, [x.phone for x in links])
    out = []
    for x in links:
        d = data[_phone10(x.phone)]
        rows = [r for v in d.values() for r in v]
        name = next((n for n in (getattr(r, "name", None) or getattr(r, "full_name", None) for r in rows) if n), None)
        dates = [r.updated_at or r.created_at for r in rows if (r.updated_at or r.created_at)]
        quiz = d["quiz"][0] if d["quiz"] else None
        snap = d["snapshot"][0] if d["snapshot"] else None
        san = d["sankalpa"][0] if d["sankalpa"] else None
        out.append({
            "id": x.id, "name": name or x.client_name or "—", "phone": x.phone,
            "since": _utc_iso(x.created_at), "last_at": _utc_iso(max(dates)) if dates else _utc_iso(x.created_at),
            "lead_status": d["leads"][0].status if d["leads"] else None,
            "quiz": {"score": quiz.score, "total": quiz.total, "count": len(d["quiz"])} if quiz else None,
            "sankalpa": {"kind": san.kind, "stage": san.stage} if san else None,
            "snapshot": {"risk_type": snap.risk_type, "stage": snap.stage} if snap else None,
        })
    out.sort(key=lambda c: c["last_at"] or "", reverse=True)
    return out


def _detail(db: Session, link: Referral) -> dict:
    d = _client_data(db, link.agent_id, [link.phone])[_phone10(link.phone)]
    rows = [r for v in d.values() for r in v]
    name = next((n for n in (getattr(r, "name", None) or getattr(r, "full_name", None) for r in rows) if n), None)
    return {"id": link.id, "name": name or link.client_name or "—", "phone": link.phone,
            "since": _utc_iso(link.created_at),
            "leads": [_lead_view(r) for r in d["leads"]],
            "quiz": [_quiz_view(r, review=True) for r in d["quiz"]],
            "sankalpa": [_sankalpa_view(r) for r in d["sankalpa"]],
            "snapshot": [_snapshot_view(r) for r in d["snapshot"]]}


def _agent_public(a: ReferralAgent) -> dict:
    return {"name": a.name, "code": a.code, "phone": a.phone}


# ── agent side (through the website server) ─────────────────────────────────

@router.get("/api/partner/code/{code}")
def partner_code(code: str, db: Session = Depends(get_db), _: None = Depends(_website)):
    a = _agent_by_code(db, code)
    if not a:
        raise HTTPException(404, "Unknown referral code")
    return {"name": a.name, "code": a.code}


class PartnerLogin(BaseModel):
    mobile: str = ""
    password: str = ""


@router.post("/api/partner/login")
def partner_login(data: PartnerLogin, request: Request, db: Session = Depends(get_db),
                  x_client_ip: str = Header(default=""), _: None = Depends(_website)):
    ten = _phone10(data.mobile)
    ip = (x_client_ip or (request.client.host if request.client else "?")).split(",")[0].strip()
    keys = (f"m:{ten}", f"ip:{ip}")
    if any(_blocked(k) for k in keys):
        raise HTTPException(429, "Too many wrong tries. Please try again in 15 minutes.")
    a = db.query(ReferralAgent).filter(ReferralAgent.phone == "91" + ten).first()
    if not a or not a.is_active or not check_password(data.password, a.password_hash):
        for k in keys:
            _fails[k].append(time.time())
        raise HTTPException(401, "Wrong mobile number or password")
    a.last_login_at = datetime.now(timezone.utc)
    db.commit()
    return {"token": _token(a), "agent": _agent_public(a)}


@router.get("/api/partner/me")
def partner_me(agent: ReferralAgent = Depends(require_agent), db: Session = Depends(get_db)):
    count = lambda m: db.query(func.count(m.id)).filter(m.ref_agent_id == agent.id).scalar() or 0
    links = dict(db.query(Referral.status, func.count(Referral.id)).filter(Referral.agent_id == agent.id)
                 .group_by(Referral.status).all())
    return {**_agent_public(agent),
            "counts": {"clients": links.get("active", 0), "awaiting_review": links.get("review", 0),
                       "quiz": count(SeminarQuiz), "sankalpa": count(Sankalpa),
                       "snapshot": count(InvestorSnapshot)}}


@router.get("/api/partner/clients")
def partner_clients(agent: ReferralAgent = Depends(require_agent), db: Session = Depends(get_db)):
    return {"rows": _clients(db, agent.id)}


@router.get("/api/partner/clients/{link_id}")
def partner_client(link_id: int, agent: ReferralAgent = Depends(require_agent), db: Session = Depends(get_db)):
    link = db.get(Referral, link_id)
    if not link or link.agent_id != agent.id or link.status != "active":
        raise HTTPException(404, "Not found")
    return _detail(db, link)


class PasswordChange(BaseModel):
    old: str = ""
    new: str = ""


@router.post("/api/partner/password")
def partner_password(data: PasswordChange, agent: ReferralAgent = Depends(require_agent),
                     db: Session = Depends(get_db)):
    key = f"pw:{agent.id}"
    if _blocked(key):
        raise HTTPException(429, "Too many wrong tries. Please try again in 15 minutes.")
    if not check_password(data.old, agent.password_hash):
        _fails[key].append(time.time())
        raise HTTPException(422, "Current password is wrong")
    if len(data.new) < 8:
        raise HTTPException(422, "New password needs at least 8 characters")
    agent.password_hash = hash_password(data.new)
    agent.token_version += 1                     # logs out other devices
    db.commit()
    return {"ok": True, "token": _token(agent)}


# ── CRM (team login) ────────────────────────────────────────────────────────

def _temp_password() -> str:
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"       # no look-alike characters
    return "".join(secrets.choice(alphabet) for _ in range(10))


def _new_code(db: Session, name: str) -> str:
    stem = (re.sub(r"[^A-Z]", "", name.upper()) or "WOI")[:5]
    while True:
        code = f"{stem}{secrets.randbelow(900) + 100}"
        if not db.query(ReferralAgent.id).filter(ReferralAgent.code == code).first():
            return code


def _agent_out(db: Session, a: ReferralAgent, counts: dict) -> dict:
    c = counts.get(a.id, {})
    return {"id": a.id, **_agent_public(a), "is_active": a.is_active, "note": a.note,
            "created_at": _utc_iso(a.created_at), "last_login_at": _utc_iso(a.last_login_at),
            "clients": c.get("active", 0), "review": c.get("review", 0)}


def _counts(db: Session) -> dict:
    out: dict = defaultdict(dict)
    for aid, status, n in db.query(Referral.agent_id, Referral.status, func.count(Referral.id)) \
            .group_by(Referral.agent_id, Referral.status):
        out[aid][status] = n
    return out


class AgentIn(BaseModel):
    name: str
    phone: str
    code: str = ""
    password: str = ""          # empty = make one
    note: str = ""


class AgentPatch(BaseModel):
    name: Optional[str] = None
    phone: Optional[str] = None
    note: Optional[str] = None
    is_active: Optional[bool] = None
    reset_password: bool = False


@router.get("/referral-agents")
def list_agents(db: Session = Depends(get_db), user: str = Depends(require_user)):
    counts = _counts(db)
    return {"rows": [_agent_out(db, a, counts)
                     for a in db.query(ReferralAgent).order_by(ReferralAgent.id.desc())]}


@router.post("/referral-agents")
def create_agent(data: AgentIn, db: Session = Depends(get_db), user: str = Depends(require_user)):
    name = re.sub(r"\s+", " ", data.name).strip()[:120]
    if len(name) < 2:
        raise HTTPException(422, "Enter the agent's name")
    phone = _mobile(data.phone)
    if db.query(ReferralAgent.id).filter(ReferralAgent.phone == phone).first():
        raise HTTPException(409, "An agent with this mobile number already exists")
    code = clean_code(data.code) or _new_code(db, name)
    if len(code) < 4:
        raise HTTPException(422, "Code needs at least 4 letters or digits")
    if db.query(ReferralAgent.id).filter(ReferralAgent.code == code).first():
        raise HTTPException(409, "This code is already in use")
    password = data.password or _temp_password()
    if len(password) < 8:
        raise HTTPException(422, "Password needs at least 8 characters")
    a = ReferralAgent(name=name, phone=phone, code=code, password_hash=hash_password(password),
                      note=data.note.strip()[:500] or None, is_active=True, token_version=1)
    db.add(a)
    db.commit()
    db.refresh(a)
    return {**_agent_out(db, a, {}), "password": password}      # shown once


@router.patch("/referral-agents/{agent_id}")
def update_agent(agent_id: int, data: AgentPatch, db: Session = Depends(get_db), user: str = Depends(require_user)):
    a = db.get(ReferralAgent, agent_id)
    if not a:
        raise HTTPException(404, "Agent not found")
    password = None
    if data.name is not None:
        if len(data.name.strip()) < 2:
            raise HTTPException(422, "Enter the agent's name")
        a.name = data.name.strip()[:120]
    if data.phone is not None:
        phone = _mobile(data.phone)
        if db.query(ReferralAgent.id).filter(ReferralAgent.phone == phone, ReferralAgent.id != a.id).first():
            raise HTTPException(409, "An agent with this mobile number already exists")
        a.phone = phone
    if data.note is not None:
        a.note = data.note.strip()[:500] or None
    if data.is_active is not None and data.is_active != a.is_active:
        a.is_active = data.is_active
        a.token_version += 1
    if data.reset_password:
        password = _temp_password()
        a.password_hash = hash_password(password)
        a.token_version += 1
        _fails.pop(f"m:{_phone10(a.phone)}", None)
    db.commit()
    db.refresh(a)
    out = _agent_out(db, a, _counts(db))
    if password:
        out["password"] = password
    return out


@router.get("/referral-agents/{agent_id}/clients")
def agent_clients(agent_id: int, db: Session = Depends(get_db), user: str = Depends(require_user)):
    if not db.get(ReferralAgent, agent_id):
        raise HTTPException(404, "Agent not found")
    return {"rows": _clients(db, agent_id)}


@router.get("/referrals/review")
def review_list(db: Session = Depends(get_db), user: str = Depends(require_user)):
    rows = db.query(Referral).filter(Referral.status == "review").order_by(Referral.id.desc()).all()
    return {"rows": [{"id": x.id, "name": x.client_name, "phone": x.phone, "via": x.via,
                      "agent_id": x.agent_id, "agent": x.agent.name, "at": _utc_iso(x.created_at)} for x in rows]}


@router.post("/referrals/{link_id}/{action}")
def decide(link_id: int, action: str, db: Session = Depends(get_db), user: str = Depends(require_user)):
    if action not in ("approve", "reject"):
        raise HTTPException(404, "Not found")
    link = db.get(Referral, link_id)
    if not link or link.status != "review":
        raise HTTPException(404, "Nothing to decide")
    if action == "approve":
        link.status = "active"
        _retag(db, link.phone, link.agent_id)
    else:
        link.status = "rejected"
    db.commit()
    return {"ok": True}


class AssignIn(BaseModel):
    phone: str
    agent_id: int


@router.post("/referrals/assign")
def assign(data: AssignIn, db: Session = Depends(get_db), user: str = Depends(require_user)):
    """Give a number to an agent by hand (also moves it from another agent)."""
    phone = _mobile(data.phone)
    if not db.get(ReferralAgent, data.agent_id):
        raise HTTPException(404, "Agent not found")
    link = db.query(Referral).filter(Referral.phone == phone).first()
    if not link:
        link = Referral(phone=phone, via="team")
        db.add(link)
    link.agent_id, link.status = data.agent_id, "active"
    _retag(db, phone, data.agent_id)
    db.commit()
    return {"ok": True, "found_in_crm": _known_in_crm(db, phone)}


@router.delete("/referrals/{link_id}")
def unassign(link_id: int, db: Session = Depends(get_db), user: str = Depends(require_user)):
    link = db.get(Referral, link_id)
    if not link:
        raise HTTPException(404, "Not found")
    _retag(db, link.phone, None)
    db.delete(link)
    db.commit()
    return {"ok": True}
