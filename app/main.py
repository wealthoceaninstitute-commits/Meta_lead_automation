from fastapi import FastAPI, Depends, HTTPException, Query, Request, BackgroundTasks
import os
import asyncio
import httpx
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import or_, func, and_
from typing import Optional
from datetime import date, datetime, timedelta
from .config import settings
from .db import get_db, init_db
from .models import Lead, FollowUp, WhatsAppMessage
from .auth import LoginIn, TokenOut, create_token, require_user
from .schemas import LeadOut, LeadCreate, LeadUpdate, FollowUpIn, ReplyIn, TestWhatsAppIn
from .utils import clean_phone, get_seminar_details, now_iso
from .whatsapp import send_template_for_lead, send_text_reply, save_outgoing_template_message, ensure_rendered
from .meta import classify_webhook_and_handle, upsert_lead_from_meta
from .form_config_routes import router as form_config_router
from .template_routes import router as template_router
from .system_routes import router as system_router
from .purge_routes import router as purge_router
from .reminder_routes import router as reminder_router
from .website import router as website_router
from .feedback_routes import router as feedback_router, seed_feedback_fields
from .investor_snapshot import router as investor_snapshot_router
from .seminar_quiz import router as seminar_quiz_router
from .sankalpa import router as sankalpa_router
from .referral import router as referral_router
from .whatsapp_status import apply_status_updates
from .db import SessionLocal
from . import tokens


app = FastAPI(title="WOI Lead CRM API", version="2.0.0")
app.include_router(template_router)
app.include_router(form_config_router)
app.include_router(system_router)
app.include_router(purge_router)
app.include_router(reminder_router)
app.include_router(website_router)
app.include_router(feedback_router)
app.include_router(investor_snapshot_router)
app.include_router(seminar_quiz_router)
app.include_router(sankalpa_router)
app.include_router(referral_router)
# Seminar feedback QR form (public). Loaded safely: if this module ever fails to import,
# the rest of the CRM keeps running.
try:
    from .seminar_feedback_public import router as seminar_feedback_public_router
    app.include_router(seminar_feedback_public_router)
except Exception as _exc:  # pragma: no cover
    print(f"[startup] seminar feedback form routes not loaded: {type(_exc).__name__}: {_exc}", flush=True)

KEEP_ALIVE_TASK = None

# ---------------------------------------------------------------------------
# Keep-alive
# ---------------------------------------------------------------------------

async def keep_alive_ping():
    public_url = (
        os.getenv("RENDER_EXTERNAL_URL")
        or os.getenv("PUBLIC_BASE_URL")
        or os.getenv("APP_URL")
    )
    if not public_url:
        print("Keep-alive disabled: RENDER_EXTERNAL_URL/PUBLIC_BASE_URL/APP_URL missing", flush=True)
        return

    ping_url = public_url.rstrip("/") + "/health"
    print(f"Keep-alive enabled. Pinging every 13 minutes: {ping_url}", flush=True)

    while True:
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                response = await client.get(ping_url)
                print(f"Keep-alive ping: {response.status_code}", flush=True)
        except Exception as exc:
            print(f"Keep-alive ping failed: {exc}", flush=True)
        await asyncio.sleep(13 * 60)


# ---------------------------------------------------------------------------
# CORS
# ---------------------------------------------------------------------------

# Build origins list — always include localhost + any Vercel preview URLs
_origins = [
    settings.frontend_origin,
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]
# Filter out empty strings (in case FRONTEND_ORIGIN env var is not set)
origins = [o for o in _origins if o]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_origin_regex=r"https://.*\.vercel\.app",  # covers all Vercel preview URLs
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Startup / shutdown
# ---------------------------------------------------------------------------

SCHEDULER_TASK = None


async def scheduler_loop():
    """Self-healing loop: token checks, missed-lead recovery, retries.
    Runs the (blocking) sync in a worker thread so the API stays responsive."""
    from .sync import run_cycle
    await asyncio.sleep(20)                       # let the app finish booting
    while True:
        try:
            await asyncio.to_thread(run_cycle)
        except Exception as exc:                  # never let the loop die
            print(f"[scheduler] cycle crashed: {exc}", flush=True)
        await asyncio.sleep(max(1, settings.sync_interval_minutes) * 60)


async def reminder_loop():
    """Seminar reminders (4 h / 1 h before). Checked every 2 minutes - much finer than the
    20-minute lead-sync cycle, because a '1 hour left' message must not arrive late."""
    from .reminders import run_due
    await asyncio.sleep(45)
    while True:
        try:
            await asyncio.to_thread(run_due)
        except Exception as exc:
            print(f"[reminders] crashed: {exc}", flush=True)
        await asyncio.sleep(120)


REMINDER_TASK = None


@app.on_event("startup")
async def _startup():
    init_db()
    try:
        from .form_config import seed_default_configs
        with SessionLocal() as db:
            seed_default_configs(db)
            from .website import seed_website_configs
            seed_website_configs(db)
            seed_feedback_fields(db)
    except Exception as exc:
        print(f"[startup] seed failed: {exc}", flush=True)
    if settings.admin_password == "admin123" or settings.jwt_secret == "dev-secret-change-me":
        print("[startup] WARNING: default ADMIN_PASSWORD / JWT_SECRET in use — set them in Render.", flush=True)
    global KEEP_ALIVE_TASK, SCHEDULER_TASK
    keep_alive_enabled = os.getenv("KEEP_ALIVE_ENABLED", "true").lower() in ("true", "1", "yes", "on")
    if keep_alive_enabled:
        KEEP_ALIVE_TASK = asyncio.create_task(keep_alive_ping())
    if settings.scheduler_enabled:
        SCHEDULER_TASK = asyncio.create_task(scheduler_loop())
        global REMINDER_TASK
        REMINDER_TASK = asyncio.create_task(reminder_loop())


@app.on_event("shutdown")
async def _shutdown():
    global KEEP_ALIVE_TASK, SCHEDULER_TASK
    for t in (KEEP_ALIVE_TASK, SCHEDULER_TASK):
        if t:
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

@app.get("/")
def root():
    return {"status": "ok", "service": "woi-lead-crm-backend"}


@app.get("/health")
def health_ping(deep: bool = False, db: Session = Depends(get_db)):
    """Unauthenticated liveness probe for uptime monitors (UptimeRobot, cron-job.org…).
    Does NOT touch the database by default (so pinging never burns Neon compute hours);
    /health?deep=1 also checks the database."""
    if deep:
        db.query(Lead.id).limit(1).all()
    return {"status": "ok", "db": bool(deep)}


# ---------------------------------------------------------------------------
# Debug — SECURED (requires auth)
# ---------------------------------------------------------------------------

@app.get("/debug/config")
def debug_config(user: str = Depends(require_user)):
    """Configuration sanity check — protected by auth."""
    return {
        "db": "configured" if settings.database_url else "missing",
        "meta_token": f"configured ({tokens.token_source('meta')})" if tokens.get_meta_token() else "missing",
        "meta_graph_version": settings.meta_graph_version,
        "whatsapp_enabled": settings.whatsapp_enabled,
        "whatsapp_access_token": f"configured ({tokens.token_source('wa')})" if tokens.get_wa_token() else "missing",
        "phone_number_id": settings.whatsapp_phone_number_id,
        "seminar_venue": settings.seminar_venue,
        "keep_alive_enabled": os.getenv("KEEP_ALIVE_ENABLED", "true"),
        "render_external_url": os.getenv("RENDER_EXTERNAL_URL", ""),
    }


@app.get("/debug/graph-lead")
def debug_graph_lead(
    leadgen_id: str = "",
    ad_id: str = "",
    user: str = Depends(require_user),
):
    """Dump the raw Graph API response chain (lead -> ad -> adset -> campaign),
    including live token introspection. Pass a real leadgen_id or ad_id.
    """
    from app.debug_graph import diagnose_lead_chain
    return diagnose_lead_chain(leadgen_id=leadgen_id, ad_id=ad_id)


@app.post("/admin/backfill-blank-leads")
def backfill_blank_leads(
    lead_id: str = "",
    limit: int = 50,
    db: Session = Depends(get_db),
    user: str = Depends(require_user),
):
    """Re-fetch leads saved with blank name/phone (e.g. captured while the Meta
    token was expired). Keyed by meta_lead_id → never creates duplicates.
    WhatsApp is only sent to leads that are still fresh (AUTO_SEND_MAX_AGE_HOURS).
    (The scheduler now does this by itself — this endpoint is a manual trigger.)"""
    if lead_id:
        leads = db.query(Lead).filter(Lead.meta_lead_id == str(lead_id)).all()
    else:
        leads = (
            db.query(Lead)
            .filter(
                Lead.meta_lead_id.isnot(None),
                or_(Lead.full_name.is_(None), Lead.full_name == "",
                    Lead.phone.is_(None), Lead.phone == ""),
            )
            .order_by(Lead.id.desc())
            .limit(limit)
            .all()
        )

    results = []
    for lead in leads:
        before = {"name": lead.full_name, "phone": lead.phone}
        try:
            updated, res = upsert_lead_from_meta(db, lead.meta_lead_id, auto_send=True, force_refetch=True)
            results.append({
                "meta_lead_id": lead.meta_lead_id, "db_id": lead.id, "before": before,
                "after": {"name": updated.full_name, "phone": updated.phone},
                "sync_status": updated.sync_status, "sync_error": updated.sync_error,
                "fixed": bool(updated.phone) and not before["phone"],
            })
            if res and res.get("kind") == "token":
                break
        except Exception as exc:
            db.rollback()
            results.append({"meta_lead_id": lead.meta_lead_id, "db_id": lead.id, "before": before,
                            "error": f"{type(exc).__name__}: {exc}"})

    fixed = sum(1 for r in results if r.get("fixed"))
    failed = sum(1 for r in results if r.get("sync_status") == "pending_fetch")
    return {
        "scanned": len(results), "fixed": fixed, "still_failing": failed,
        "token_verdict": (
            "TOKEN BAD — paste a new token on the System page." if failed and not fixed
            else "TOKEN OK — leads were re-fetched." if fixed
            else "Nothing to fix."),
        "results": results,
    }


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

@app.post("/auth/login", response_model=TokenOut)
def login(data: LoginIn):
    if data.username != settings.admin_username or data.password != settings.admin_password:
        raise HTTPException(status_code=401, detail="Invalid username or password")
    return TokenOut(access_token=create_token(data.username))


# ---------------------------------------------------------------------------
# Leads
# ---------------------------------------------------------------------------

_WEEK_ORDER = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


@app.get("/session-days")
def list_session_days(db: Session = Depends(get_db), user: str = Depends(require_user)):
    """Days offered in the Leads day filter: every day set on an active Form Config,
    plus any day existing leads already carry (so older leads stay filterable)."""
    from .models import FormConfig
    found = set()
    for (d,) in db.query(FormConfig.day).filter(FormConfig.is_active.is_(True)).distinct():
        found.add((d or "").strip())
    for (d,) in db.query(Lead.session_day).filter(Lead.session_day.isnot(None)).distinct():
        found.add((d or "").strip())
    found = {d for d in found if d and d.lower() != "auto"}
    order = {d: i for i, d in enumerate(_WEEK_ORDER)}
    return {"days": sorted(found, key=lambda d: (order.get(d, 99), d))}


@app.get("/leads")
def list_leads(
    q: str = "",
    status: str = "",
    day: str = "",
    sync: str = "",
    source: str = "",
    date_from: str = "",
    date_to: str = "",
    sort: str = "latest",
    unread: bool = False,
    limit: int = Query(500, le=5000),
    offset: int = 0,
    db: Session = Depends(get_db),
    user: str = Depends(require_user),
):
    from datetime import datetime as _dt
    query = db.query(Lead)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(
            Lead.full_name.ilike(like),
            Lead.phone.ilike(like),
            Lead.campaign_name.ilike(like),
            Lead.ad_name.ilike(like),
            Lead.platform.ilike(like),
            Lead.latest_reply_text.ilike(like),
        ))
    if status:
        query = query.filter(Lead.status == status)
    if day:
        query = query.filter(Lead.session_day == day)
    if sync:
        query = query.filter(Lead.sync_status == sync)
    if source:
        # old rows have no source yet: Meta leads carry a meta_lead_id, WhatsApp-only rows the "WhatsApp" status
        legacy = Lead.source.is_(None)
        cond = {
            "meta":     or_(Lead.source == "meta", and_(legacy, Lead.meta_lead_id.isnot(None))),
            "website":  Lead.source == "website",
            "whatsapp": or_(Lead.source == "whatsapp", and_(legacy, Lead.meta_lead_id.is_(None), Lead.status == "WhatsApp")),
            "manual":   or_(Lead.source == "manual", and_(legacy, Lead.meta_lead_id.is_(None),
                                                         or_(Lead.status.is_(None), Lead.status != "WhatsApp"))),
        }.get(source.lower())
        if cond is None:
            raise HTTPException(400, "source must be meta, website, whatsapp or manual")
        query = query.filter(cond)
    if unread:
        query = query.filter(Lead.unread_count > 0)
    # Date range on the "received" time (inclusive, whole days in the seminar timezone).
    # Uses Meta's created_time (UTC text) when present, else the CRM created_at (manual leads).
    if date_from or date_to:
        from zoneinfo import ZoneInfo
        from datetime import timezone as _tz
        local = ZoneInfo(settings.seminar_timezone)
        has_ct = and_(Lead.created_time.isnot(None), Lead.created_time != "")
        no_ct = or_(Lead.created_time.is_(None), Lead.created_time == "")
        try:
            if date_from:
                start = datetime.combine(date.fromisoformat(date_from), datetime.min.time(), tzinfo=local).astimezone(_tz.utc)
                query = query.filter(or_(
                    and_(has_ct, Lead.created_time >= start.strftime("%Y-%m-%dT%H:%M:%S+0000")),
                    and_(no_ct, Lead.created_at >= start),
                ))
            if date_to:
                end = datetime.combine(date.fromisoformat(date_to) + timedelta(days=1), datetime.min.time(), tzinfo=local).astimezone(_tz.utc)
                query = query.filter(or_(
                    and_(has_ct, Lead.created_time < end.strftime("%Y-%m-%dT%H:%M:%S+0000")),
                    and_(no_ct, Lead.created_at < end),
                ))
        except ValueError:
            raise HTTPException(400, "Dates must look like 2026-10-29")
    total = query.count()
    # Sort order
    if sort == "oldest":
        query = query.order_by(Lead.id.asc())
    else:
        query = query.order_by(Lead.id.desc())
    rows = query.offset(offset).limit(limit).all()
    return {"total": total, "rows": [LeadOut.model_validate(r).model_dump() for r in rows]}

@app.get("/debug/token-shape")
def debug_token_shape(user: str = Depends(require_user)):
    """Safely inspect the token the RUNNING process holds — never reveals it.
    Shows length, first/last 4 chars, and whether whitespace/quotes are baked in.
    """
    import os

    def shape(name):
        t = os.getenv(name) or ""
        return {
            "present": bool(t),
            "length": len(t),
            "first4": t[:4],                 # valid Meta tokens start with 'EAA'
            "last4": t[-4:],
            "starts_with_EAA": t.startswith("EAA"),
            "has_space_inside": " " in t,
            "has_newline_inside": ("\n" in t) or ("\r" in t),
            "has_quote": ('"' in t) or ("'" in t),
            "changes_after_strip": t != t.strip(),
        }

    checked = ["META_PAGE_ACCESS_TOKEN", "META_ACCESS_TOKEN",
               "PAGE_ACCESS_TOKEN", "GRAPH_ACCESS_TOKEN", "FACEBOOK_ACCESS_TOKEN"]
    shapes = {n: shape(n) for n in checked}

    # which token get_meta_token() actually picks (same priority order)
    winner = next((n for n in checked if os.getenv(n)), None)
    return {"winning_var": winner, "shapes": shapes}


@app.post("/leads", response_model=LeadOut)
def create_lead(data: LeadCreate, db: Session = Depends(get_db), user: str = Depends(require_user)):
    payload = data.model_dump()
    send_wa = bool(payload.pop("send_whatsapp", True))

    # Clean/normalise values before creating the SQLAlchemy model.
    # Do NOT pass phone separately again after **payload, otherwise Python raises:
    # TypeError: Lead() got multiple values for keyword argument 'phone'
    payload["phone"] = clean_phone(data.phone)
    payload["platform"] = payload.get("platform") or "FB"
    payload["campaign_name"] = payload.get("campaign_name") or "Manual"

    seminar = get_seminar_details(data.preferred_day, payload, db)
    lead = Lead(
        **payload,
        source="manual",
        raw={"source": "manual", "platform": payload.get("platform")},
        sync_status="ok",
        **seminar,
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)

    # Send the WhatsApp invite for the lead's seminar day (CRM -> Invites) right away.
    # A failed send never blocks saving the lead: the reason is stored on the lead and
    # the CRM shows it, and the invite can be resent from the Leads / follow-up window.
    if send_wa:
        try:
            res = send_template_for_lead(db, lead, template_type="invitation")
        except Exception as e:  # never lose the lead because of WhatsApp
            res = {"ok": False, "error": f"WhatsApp send crashed: {e}"}
        db.refresh(lead)
        if not res.get("ok") and not res.get("skipped"):
            lead.whatsapp_error = (res.get("error") or res.get("reason") or "WhatsApp send failed")[:400]
            db.commit()
            db.refresh(lead)
        print(f"[WA] Manual lead {lead.id}: {res}", flush=True)
    return lead


@app.patch("/leads/{lead_id}", response_model=LeadOut)
def update_lead(lead_id: int, data: LeadUpdate, db: Session = Depends(get_db), user: str = Depends(require_user)):
    lead = db.get(Lead, lead_id)
    if not lead:
        raise HTTPException(404, "Lead not found")
    for k, v in data.model_dump(exclude_unset=True).items():
        if k == "phone" and v:
            v = clean_phone(v)
        setattr(lead, k, v)
    db.commit()
    db.refresh(lead)
    return lead


@app.post("/leads/{lead_id}/send-whatsapp")
def send_lead_whatsapp(lead_id: int, db: Session = Depends(get_db), user: str = Depends(require_user)):
    lead = db.get(Lead, lead_id)
    if not lead:
        raise HTTPException(404, "Lead not found")
    # Manual "Send Invitation" — use invitation template and force=True so it
    # always sends even if the auto registration message was already delivered,
    # and a new outgoing WhatsAppMessage row is saved for the inbox.
    return send_template_for_lead(db, lead, force=True, template_type="invitation")


@app.post("/leads/{lead_id}/retry")
def retry_lead(lead_id: int, send: bool = True, db: Session = Depends(get_db), user: str = Depends(require_user)):
    """Re-run a stuck lead (failed fetch / missing form config) right now."""
    lead = db.get(Lead, lead_id)
    if not lead:
        raise HTTPException(404, "Lead not found")
    if not lead.meta_lead_id:
        raise HTTPException(400, "Not a Meta lead – nothing to re-fetch.")
    updated, res = upsert_lead_from_meta(db, lead.meta_lead_id, auto_send=send, force_refetch=True)
    return {"sync_status": updated.sync_status, "sync_error": updated.sync_error, "whatsapp": res,
            "lead": LeadOut.model_validate(updated).model_dump()}


# ---------------------------------------------------------------------------
# Follow-ups (per lead)
# ---------------------------------------------------------------------------

@app.get("/leads/{lead_id}/followups")
def get_followups(lead_id: int, db: Session = Depends(get_db), user: str = Depends(require_user)):
    lead = db.get(Lead, lead_id)
    if not lead:
        raise HTTPException(404, "Lead not found")
    rows = db.query(FollowUp).filter(FollowUp.lead_id == lead_id).order_by(FollowUp.id.asc()).all()
    return {"rows": [
        {
            "id": r.id, "lead_id": r.lead_id, "followup_no": r.followup_no,
            "followup_date": r.followup_date, "response": r.response,
            "lead_rating": r.lead_rating or "",
            "confirmed": r.confirmed, "session_date": r.session_date, "seminar_date": r.session_date,
            "next_followup_date": r.next_followup_date, "remarks": r.remarks,
            "created_at": str(r.created_at),
        }
        for r in rows
    ]}


def _sync_lead_from_followups(db: Session, lead: Lead):
    """Keep lead status / next follow-up in sync with the latest follow-up."""
    latest = (
        db.query(FollowUp)
        .filter(FollowUp.lead_id == lead.id)
        .order_by(FollowUp.id.desc())
        .first()
    )
    if latest:
        if latest.confirmed:
            lead.status = latest.confirmed
        lead.next_followup_at = latest.next_followup_date or lead.next_followup_at
    else:
        lead.next_followup_at = ""


def _renumber_followups(db: Session, lead_id: int):
    rows = db.query(FollowUp).filter(FollowUp.lead_id == lead_id).order_by(FollowUp.id.asc()).all()
    for idx, row in enumerate(rows, start=1):
        row.followup_no = idx


@app.post("/leads/{lead_id}/followups")
def add_followup(lead_id: int, data: FollowUpIn, db: Session = Depends(get_db), user: str = Depends(require_user)):
    lead = db.get(Lead, lead_id)
    if not lead:
        raise HTTPException(404, "Lead not found")
    count = db.query(FollowUp).filter(FollowUp.lead_id == lead_id).count()
    fu = FollowUp(lead_id=lead_id, followup_no=count + 1, **data.model_dump())
    lead.status = data.confirmed or lead.status
    lead.next_followup_at = data.next_followup_date or lead.next_followup_at
    if data.remarks:
        lead.notes = ((lead.notes or "") + "\n" + data.remarks).strip()
    db.add(fu)
    db.commit()
    db.refresh(fu)
    return {"success": True, "id": fu.id}


@app.patch("/leads/{lead_id}/followups/{followup_id}")
def update_followup(lead_id: int, followup_id: int, data: FollowUpIn, db: Session = Depends(get_db), user: str = Depends(require_user)):
    lead = db.get(Lead, lead_id)
    if not lead:
        raise HTTPException(404, "Lead not found")

    fu = db.query(FollowUp).filter(FollowUp.id == followup_id, FollowUp.lead_id == lead_id).first()
    if not fu:
        raise HTTPException(404, "Follow-up not found")

    for key, value in data.model_dump().items():
        setattr(fu, key, value)

    _sync_lead_from_followups(db, lead)
    db.commit()
    db.refresh(fu)
    return {"success": True, "id": fu.id}


@app.delete("/leads/{lead_id}/followups/{followup_id}")
def delete_followup(lead_id: int, followup_id: int, db: Session = Depends(get_db), user: str = Depends(require_user)):
    lead = db.get(Lead, lead_id)
    if not lead:
        raise HTTPException(404, "Lead not found")

    fu = db.query(FollowUp).filter(FollowUp.id == followup_id, FollowUp.lead_id == lead_id).first()
    if not fu:
        raise HTTPException(404, "Follow-up not found")

    db.delete(fu)
    db.flush()
    _renumber_followups(db, lead_id)
    _sync_lead_from_followups(db, lead)
    db.commit()
    return {"success": True}


# ---------------------------------------------------------------------------
# Follow-ups worklist — OPTIMISED (single query, no N+1)
# ---------------------------------------------------------------------------

def _parse_followup_date(value):
    """Parse YYYY-MM-DD, DD-MM-YYYY, DD/MM/YYYY into date object."""
    if not value:
        return None
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except Exception:
            pass
    return None


def _date_to_iso(value):
    d = _parse_followup_date(value)
    return d.isoformat() if d else ""


@app.get("/followups/due")
def list_due_followups(
    bucket: str = Query("today", description="today, tomorrow, overdue, week, all, range"),
    from_date: str = "",
    to_date: str = "",
    status: str = "",
    q: str = "",
    limit: int = Query(300, le=1000),
    db: Session = Depends(get_db),
    user: str = Depends(require_user),
):
    """
    Follow-up worklist. Uses a single JOIN query (no N+1) to load leads
    with their latest follow-up in one round-trip to the database.
    """
    today = date.today()
    bucket = (bucket or "today").lower().strip()

    if bucket == "tomorrow":
        start = end = today + timedelta(days=1)
    elif bucket == "week":
        start = today
        end = today + timedelta(days=7)
    elif bucket == "overdue":
        start = None
        end = today - timedelta(days=1)
    elif bucket == "all":
        start = end = None
    elif bucket == "range":
        start = _parse_followup_date(from_date)
        end = _parse_followup_date(to_date) or start
    else:
        start = end = today

    # -----------------------------------------------------------------------
    # Single query: fetch leads + eagerly load all their followups at once.
    # SQLAlchemy resolves the latest followup in Python from the preloaded
    # collection — zero additional queries regardless of lead count.
    # -----------------------------------------------------------------------
    query = db.query(Lead).options(joinedload(Lead.followups))

    if status:
        query = query.filter(Lead.status == status)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(
            Lead.full_name.ilike(like),
            Lead.phone.ilike(like),
            Lead.campaign_name.ilike(like),
            Lead.ad_name.ilike(like),
            Lead.platform.ilike(like),
            Lead.latest_reply_text.ilike(like),
        ))

    # Only fetch leads that have a next_followup_at set, or have at least one followup
    candidates = (
        query
        .order_by(Lead.updated_at.desc(), Lead.id.desc())
        .limit(5000)
        .all()
    )

    rows = []
    for lead in candidates:
        # Latest followup is already loaded — no extra query
        sorted_fus = sorted(lead.followups, key=lambda f: f.id, reverse=True)
        latest = sorted_fus[0] if sorted_fus else None

        due_raw = lead.next_followup_at or (latest.next_followup_date if latest else "")
        due = _parse_followup_date(due_raw)

        if not due:
            continue

        include = True
        if bucket == "overdue":
            include = due <= end
        elif bucket == "all":
            include = True
        else:
            if start and due < start:
                include = False
            if end and due > end:
                include = False

        if not include:
            continue

        rows.append({
            "lead": LeadOut.model_validate(lead).model_dump(),
            "due_date": due.isoformat(),
            "followup": {
                "id": latest.id if latest else None,
                "followup_no": latest.followup_no if latest else None,
                "followup_date": latest.followup_date if latest else "",
                "response": latest.response if latest else "",
                "lead_rating": (latest.lead_rating or "") if latest else "",
                "confirmed": latest.confirmed if latest else "",
                "seminar_date": latest.session_date if latest else "",
                "session_date": latest.session_date if latest else "",
                "next_followup_date": latest.next_followup_date if latest else due_raw,
                "remarks": latest.remarks if latest else "",
                "created_at": str(latest.created_at) if latest else "",
            },
        })

    rows.sort(key=lambda r: (r["due_date"] or "9999-99-99", -(r["lead"]["id"] or 0)))
    return {"total": len(rows), "rows": rows[:limit]}


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

@app.get("/reports/summary")
def reports(db: Session = Depends(get_db), user: str = Depends(require_user)):
    total = db.query(Lead).count()
    sent = db.query(Lead).filter(Lead.whatsapp_sent == True).count()
    delivered = db.query(Lead).filter(Lead.whatsapp_delivered == True).count()
    unread = db.query(Lead).filter(Lead.unread_count > 0).count()
    from sqlalchemy import case as sa_case
    # Normalise status case so 'new' and 'New' merge into one bucket
    # (done in Python: initcap() exists on Postgres only)
    by_status: dict = {}
    for st, n in db.query(func.lower(Lead.status), func.count(Lead.id)).group_by(func.lower(Lead.status)).all():
        label = (st or "").title()
        by_status[label] = by_status.get(label, 0) + n
    statuses = list(by_status.items())
    days = db.query(Lead.session_day, func.count(Lead.id)).filter(Lead.session_day.isnot(None), Lead.session_day != "").group_by(Lead.session_day).all()
    return {
        "total": total, "sent": sent, "delivered": delivered, "unread": unread,
        "by_status": dict(statuses), "by_day": dict(days),
    }


@app.get("/reports/seminar")
def reports_seminar(
    date_from: str = None,
    date_to: str = None,
    db: Session = Depends(get_db),
    user: str = Depends(require_user),
):
    """
    Per-seminar-date breakdown.

    Important fix:
    Lead does not have `confirmed` or `response` columns. Those values live in
    the latest FollowUp row. The earlier version tried `lead.confirmed` and
    `lead.response`, which caused a 500 error and the frontend showed
    "Failed to fetch".
    """
    from collections import defaultdict
    from datetime import date as _date, datetime as _dt

    def parse_date(value):
        """Parse common seminar date formats into a date object."""
        if not value:
            return None

        raw = str(value).strip()
        if not raw:
            return None

        # Strip weekday prefix: "Thursday, 28 May 2026" -> "28 May 2026"
        if "," in raw:
            raw = raw.split(",", 1)[1].strip()

        formats = (
            "%Y-%m-%d",
            "%d %B %Y",
            "%d %b %Y",
            "%d-%m-%Y",
            "%d/%m/%Y",
        )
        for fmt in formats:
            try:
                return _dt.strptime(raw, fmt).date()
            except Exception:
                pass
        return None

    def latest_followup(lead):
        rows = getattr(lead, "followups", None) or []
        if not rows:
            return None
        return sorted(rows, key=lambda f: f.id or 0, reverse=True)[0]

    def norm(value):
        return str(value or "").strip().lower()

    def is_attended(value):
        v = norm(value)
        return v == "attended" or "attended" in v

    def is_confirmed(value):
        v = norm(value)
        return v == "confirmed" or v == "confirm" or "will attend" in v

    def is_missed(value):
        v = norm(value)
        return v == "missed" or "missed" in v

    not_picked_keywords = (
        "not picked",
        "not reachable",
        "switched off",
        "switch off",
        "wrong number",
        "no answer",
        "busy",
        "call not received",
        "not received",
    )

    def is_not_picked(response):
        r = norm(response)
        return bool(r) and any(k in r for k in not_picked_keywords)

    try:
        from_date = parse_date(date_from) if date_from else None
        to_date = parse_date(date_to) if date_to else None
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid date range")

    # Load followups with leads in one query to avoid slow N+1 report calls.
    leads = (
        db.query(Lead)
        .options(joinedload(Lead.followups))
        .filter(Lead.session_date.isnot(None), Lead.session_date != "")
        .all()
    )

    buckets = defaultdict(list)

    for lead in leads:
        fu = latest_followup(lead)

        # If the follow-up has a corrected seminar date, prefer it.
        # Normalize every accepted input to an actual date before grouping.
        # This merges values like "21 May (Thu)", "Thursday, 21 May 2026",
        # and "2026-05-21" into one row instead of showing duplicates.
        seminar_label = (getattr(fu, "session_date", None) if fu else None) or lead.session_date
        seminar_dt = parse_date(seminar_label)
        if seminar_dt is None:
            continue

        if from_date and seminar_dt < from_date:
            continue
        if to_date and seminar_dt > to_date:
            continue

        status_value = (getattr(fu, "confirmed", None) if fu else None) or lead.status
        response_value = (getattr(fu, "response", None) if fu else None) or ""

        buckets[seminar_dt].append({
            "status": status_value,
            "response": response_value,
        })

    def report_date_label(d: _date) -> str:
        # Frontend already converts "Thursday, 21 May 2026" to "21 May (Thu)".
        # Keep this canonical payload shape so old + new UI both look clean.
        return d.strftime("%A, %d %B %Y")

    rows = []
    for seminar_dt, items in sorted(buckets.items(), key=lambda x: x[0] or _date.min):
        rows.append({
            "seminar_date": report_date_label(seminar_dt),
            "seminar_date_iso": seminar_dt.isoformat(),
            "total": len(items),
            "confirmed": sum(1 for x in items if is_confirmed(x["status"])),
            "attended": sum(1 for x in items if is_attended(x["status"])),
            "missed": sum(1 for x in items if is_missed(x["status"])),
            "call_not_picked": sum(1 for x in items if is_not_picked(x["response"])),
            "call_picked": sum(1 for x in items if x["response"] and not is_not_picked(x["response"])),
        })

    return {"rows": rows}


# ---------------------------------------------------------------------------
# WhatsApp Inbox
# ---------------------------------------------------------------------------

@app.get("/whatsapp/conversations")
def conversations(db: Session = Depends(get_db), user: str = Depends(require_user)):
    # Build a per-phone "last activity" map from the actual message table.
    # This is the TRUE chronological signal — unlike Lead.updated_at, which
    # changes on any row edit (e.g. resetting unread_count when a chat is
    # opened) and would make chats jump to the top without a new message.
    leads = (
        db.query(Lead)
        .filter(or_(Lead.latest_reply_text.isnot(None), Lead.whatsapp_message_id.isnot(None)))
        .limit(300)
        .all()
    )

    # Latest message timestamp per phone (max id = most recent inserted message)
    last_msg = (
        db.query(
            WhatsAppMessage.phone,
            func.max(WhatsAppMessage.id).label("max_id"),
        )
        .group_by(WhatsAppMessage.phone)
        .all()
    )
    last_id_by_phone = {clean_phone(p): mid for (p, mid) in last_msg}

    # Also fetch the actual timestamp of each phone's latest message for display
    latest_ts_by_phone = {}
    if last_id_by_phone:
        max_ids = list(last_id_by_phone.values())
        ts_rows = (
            db.query(WhatsAppMessage.phone, WhatsAppMessage.timestamp, WhatsAppMessage.created_at)
            .filter(WhatsAppMessage.id.in_(max_ids))
            .all()
        )
        for ph, ts, ca in ts_rows:
            latest_ts_by_phone[clean_phone(ph)] = ts or (str(ca) if ca else None)

    def activity_key(l):
        # Prefer the newest message row id (monotonic, insertion-ordered).
        mid = last_id_by_phone.get(clean_phone(l.phone or ""), 0) or 0
        return mid

    # One conversation per phone number. The same person can have several lead
    # rows (e.g. filled both the Friday and Sunday forms); the chat is per phone,
    # so show a single entry (newest lead) with unread counts combined.
    by_phone: dict = {}
    for l in sorted(leads, key=lambda x: x.id or 0, reverse=True):
        ph = clean_phone(l.phone or "")
        if not ph:
            continue
        if ph not in by_phone:
            by_phone[ph] = [l, 0]
        by_phone[ph][1] += (l.unread_count or 0)
    leads = [v[0] for v in by_phone.values()]
    unread_total = {ph: v[1] for ph, v in by_phone.items()}

    leads.sort(key=activity_key, reverse=True)

    rows = []
    for l in leads:
        d = LeadOut.model_validate(l).model_dump()
        ph = clean_phone(l.phone or "")
        d["unread_count"] = unread_total.get(ph, d.get("unread_count") or 0)
        # last_activity_at = timestamp of the most recent message (in or out)
        d["last_activity_at"] = latest_ts_by_phone.get(ph) or l.latest_reply_at or l.whatsapp_sent_at
        rows.append(d)

    return {"rows": rows}


@app.get("/whatsapp/conversations/{phone}")
def thread(phone: str, db: Session = Depends(get_db), user: str = Depends(require_user)):
    p = clean_phone(phone)
    msgs = db.query(WhatsAppMessage).filter(WhatsAppMessage.phone == p).order_by(WhatsAppMessage.id.asc()).all()
    lead = db.query(Lead).filter(Lead.phone == p).order_by(Lead.id.desc()).first()
    if lead:
        db.query(Lead).filter(Lead.phone == p, Lead.unread_count > 0).update({"unread_count": 0})
        db.commit()
        db.refresh(lead)
    # Fill in the real text of template messages first (older rows only hold a placeholder)
    rendered = {m.id: ensure_rendered(db, m) for m in msgs if m.message_type == "template"}
    return {
        "lead": LeadOut.model_validate(lead).model_dump() if lead else None,
        "messages": [
            {
                "id": m.id, "wa_message_id": m.wa_message_id, "direction": m.direction,
                "body": m.body, "status": m.status, "message_type": m.message_type,
                "rendered": rendered.get(m.id),
                "timestamp": m.timestamp or (str(m.created_at) if m.created_at else None),
                "created_at": str(m.created_at) if m.created_at else None,
            }
            for m in msgs
        ],
    }


@app.post("/whatsapp/reply")
def reply(data: ReplyIn, db: Session = Depends(get_db), user: str = Depends(require_user)):
    lead = (
        db.get(Lead, data.lead_id)
        if data.lead_id
        else db.query(Lead).filter(Lead.phone == clean_phone(data.phone)).order_by(Lead.id.desc()).first()
    )
    return send_text_reply(db, data.phone, data.text, lead)


# ---------------------------------------------------------------------------
# Meta webhook
# ---------------------------------------------------------------------------

@app.get("/webhook/meta-leads")
def verify_webhook(request: Request):
    params = request.query_params
    if params.get("hub.mode") == "subscribe" and params.get("hub.verify_token") == settings.meta_verify_token:
        return int(params.get("hub.challenge", "0"))
    raise HTTPException(status_code=403, detail="Invalid verify token")


def _process_webhook(payload: dict):
    """Runs AFTER Meta has been answered with 200 (so Meta never retries/duplicates).
    Uses its own DB session; anything that fails here is recovered by the scheduler."""
    with SessionLocal() as db:
        try:
            result = classify_webhook_and_handle(db, payload)
            print("Webhook result:", result, flush=True)
        except Exception as exc:
            db.rollback()
            print(f"Webhook processing error: {type(exc).__name__}: {exc}", flush=True)


@app.post("/webhook/meta-leads")
async def meta_webhook(request: Request, background: BackgroundTasks):
    try:
        payload = await request.json()
    except Exception:
        return {"success": False, "error": "invalid json"}
    print("Webhook hit:", str(payload)[:1500], flush=True)
    try:
        tokens.set_setting("last_webhook_at", now_iso())
    except Exception:
        pass
    background.add_task(_process_webhook, payload)
    return {"success": True}


# ---------------------------------------------------------------------------
# Maintenance
# ---------------------------------------------------------------------------

@app.post("/maintenance/backfill-whatsapp-chatbox")
def backfill_whatsapp_chatbox(db: Session = Depends(get_db), user: str = Depends(require_user)):
    """Create outgoing chat bubbles for older leads whose WhatsApp template was already sent."""
    leads = db.query(Lead).filter(Lead.whatsapp_sent == True).all()
    created_or_updated = 0
    skipped = 0
    for lead in leads:
        if not lead.phone:
            skipped += 1
            continue
        save_outgoing_template_message(db, lead)
        created_or_updated += 1
    return {"success": True, "created_or_updated": created_or_updated, "skipped": skipped}


@app.post("/maintenance/backfill-meta-metadata")
def backfill_meta_metadata(
    limit: int = Query(100, le=500),
    db: Session = Depends(get_db),
    user: str = Depends(require_user),
):
    """
    Re-fetch old Meta leads to fill campaign name, ad name, form name and FB/IG source.
    This does not resend WhatsApp messages.
    """
    leads = (
        db.query(Lead)
        .filter(Lead.meta_lead_id.isnot(None))
        .order_by(Lead.id.desc())
        .limit(limit)
        .all()
    )

    updated = 0
    errors = []
    for lead in leads:
        try:
            before = (lead.campaign_name, lead.ad_name, lead.form_name, lead.platform)
            upsert_lead_from_meta(db, str(lead.meta_lead_id), auto_send=False, force_refetch=True)
            db.refresh(lead)
            after = (lead.campaign_name, lead.ad_name, lead.form_name, lead.platform)
            if before != after:
                updated += 1
        except Exception as exc:
            errors.append({"lead_id": lead.id, "meta_lead_id": lead.meta_lead_id, "error": str(exc)})

    return {"success": True, "checked": len(leads), "updated": updated, "errors": errors[:20]}


# ---------------------------------------------------------------------------
# Test endpoints — gated by TEST_ENDPOINTS_ENABLED env flag
# ---------------------------------------------------------------------------

def _require_test_mode():
    """Raises 403 if TEST_ENDPOINTS_ENABLED is not explicitly set to true."""
    enabled = os.getenv("TEST_ENDPOINTS_ENABLED", "false").lower() in ("true", "1", "yes")
    if not enabled:
        raise HTTPException(status_code=403, detail="Test endpoints disabled. Set TEST_ENDPOINTS_ENABLED=true to enable.")


@app.post("/test/whatsapp")
def test_whatsapp(data: TestWhatsAppIn, db: Session = Depends(get_db)):
    _require_test_mode()
    seminar = get_seminar_details(data.day, db=db)
    lead = Lead(
        full_name=data.name, phone=clean_phone(data.phone), campaign_name="Test",
        preferred_day=seminar["session_day"], sync_status="ok",
        raw={"source": "test"}, **seminar,
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return {"success": True, "lead_id": lead.id, "seminar": seminar, "whatsapp": send_template_for_lead(db, lead)}


@app.post("/test/meta-lead/{lead_id}")
def test_meta_lead(lead_id: str, db: Session = Depends(get_db)):
    _require_test_mode()
    lead, wa = upsert_lead_from_meta(db, lead_id, auto_send=True)
    return {"success": True, "lead": LeadOut.model_validate(lead).model_dump(), "whatsapp": wa}
