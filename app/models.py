from sqlalchemy import Column, Integer, String, DateTime, Text, Boolean, ForeignKey, JSON, Index, LargeBinary, UniqueConstraint
from sqlalchemy.sql import func
from sqlalchemy.orm import relationship, declared_attr, foreign
from .db import Base


class FormConfig(Base):
    """
    Maps a Meta form_id to campaign/session details + WhatsApp template.
    Managed via frontend — no code change needed when new ads/forms are added.
    """
    __tablename__ = "form_configs"

    id             = Column(Integer, primary_key=True, index=True)
    form_id        = Column(String(100), unique=True, nullable=False, index=True)
    form_name      = Column(String(255), nullable=True)   # friendly label
    campaign_name  = Column(String(255), nullable=False)
    day            = Column(String(40),  nullable=False)  # Sunday / Friday / Saturday
    session_time   = Column(String(80),  nullable=True)   # e.g. 10:30 AM to 12:30 PM
    arrival_time   = Column(String(80),  nullable=True)   # e.g. 10:15 AM
    venue          = Column(String(500), nullable=True)
    wa_template    = Column(String(255), nullable=True)   # WhatsApp template name
    wa_language    = Column(String(20),  default="en")
    # Ordered, comma-separated list of values sent as the template body variables.
    # Allowed keys: name, campaign, session_day, session_date, session_time,
    # arrival_time, venue, city.  Empty = use the built-in default for the template.
    wa_params      = Column(String(500), nullable=True)
    is_active      = Column(Boolean, default=True)
    notes          = Column(Text, nullable=True)
    # Set when the system created this row by itself (new ad form discovered).
    auto_created   = Column(Boolean, default=False)
    # True until a human confirms the mapping on the Form Config page.
    needs_review   = Column(Boolean, default=False)
    created_at     = Column(DateTime(timezone=True), server_default=func.now())
    updated_at     = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ReferralAgent(Base):
    """A referral agent: has a website link (?ref=code) and a login on the website (/partner)."""
    __tablename__ = "referral_agents"

    id             = Column(Integer, primary_key=True, index=True)
    code           = Column(String(20), unique=True, index=True, nullable=False)
    name           = Column(String(120), nullable=False)
    phone          = Column(String(40), unique=True, index=True, nullable=False)   # 91XXXXXXXXXX, the login id
    password_hash  = Column(String(200), nullable=False)
    note           = Column(String(500), nullable=True)
    is_active      = Column(Boolean, nullable=False, default=True)
    token_version  = Column(Integer, nullable=False, default=1)   # bumped to sign the agent out
    created_at     = Column(DateTime(timezone=True), server_default=func.now())
    last_login_at  = Column(DateTime(timezone=True), nullable=True)


class Referral(Base):
    """Which agent a client mobile belongs to. status: active | review | rejected (see referral.py)."""
    __tablename__ = "referrals"

    id           = Column(Integer, primary_key=True, index=True)
    phone        = Column(String(40), unique=True, index=True, nullable=False)
    agent_id     = Column(Integer, ForeignKey("referral_agents.id"), index=True, nullable=False)
    status       = Column(String(20), index=True, nullable=False, default="active")
    client_name  = Column(String(255), nullable=True)
    via          = Column(String(40), nullable=True)       # form | quiz | sankalpa | snapshot | team
    created_at   = Column(DateTime(timezone=True), server_default=func.now())
    agent        = relationship("ReferralAgent", lazy="joined")


class ReferredMixin:
    """Adds the agent stamp to a client table. `referral_agent` is the name the CRM shows."""
    ref_agent_id = Column(Integer, index=True, nullable=True)

    @declared_attr
    def ref_agent(cls):
        return relationship("ReferralAgent", lazy="selectin", viewonly=True,
                            primaryjoin=lambda: foreign(cls.ref_agent_id) == ReferralAgent.id)

    @property
    def referral_agent(self):
        return self.ref_agent.name if self.ref_agent else None


class Lead(ReferredMixin, Base):
    __tablename__ = "leads"

    id             = Column(Integer, primary_key=True, index=True)
    meta_lead_id   = Column(String(100), unique=True, index=True, nullable=True)
    created_time   = Column(String(80), nullable=True)
    full_name      = Column(String(255), nullable=True)
    phone          = Column(String(40), index=True, nullable=True)
    email          = Column(String(255), nullable=True)
    city           = Column(String(120), nullable=True)
    experience     = Column(String(255), nullable=True)
    preferred_day  = Column(String(80), nullable=True)

    # Campaign / ad metadata (from webhook value)
    campaign_id    = Column(String(100), nullable=True)
    campaign_name  = Column(String(255), nullable=True)
    adset_id       = Column(String(100), nullable=True)
    adset_name     = Column(String(255), nullable=True)
    ad_id          = Column(String(100), nullable=True)
    ad_name        = Column(String(255), nullable=True)
    form_id        = Column(String(100), nullable=True)
    form_name      = Column(String(255), nullable=True)
    platform       = Column(String(80), nullable=True)
    is_organic     = Column(String(20), nullable=True)
    raw            = Column(JSON, nullable=True)

    # Session details (resolved from FormConfig)
    session_day    = Column(String(40), nullable=True)
    session_date   = Column(String(80), nullable=True)
    session_time   = Column(String(80), nullable=True)
    arrival_time   = Column(String(80), nullable=True)
    venue          = Column(String(500), nullable=True)

    # Ingestion health: ok | pending_fetch | needs_config | no_phone | unrecoverable
    sync_status    = Column(String(40), index=True, nullable=True)
    sync_error     = Column(Text, nullable=True)
    fetch_attempts = Column(Integer, default=0)

    # Where the lead came from: meta | website | whatsapp | manual  (NULL on old rows = meta)
    source         = Column(String(40), index=True, nullable=True)
    # Website form progress: incomplete | whatsapp | callback | whatsapp_direct
    web_stage      = Column(String(40), nullable=True)
    web_ref        = Column(String(64), index=True, nullable=True)   # id of the website form session
    web_visitor_id = Column(String(64), index=True, nullable=True)   # anonymous browser id

    # CRM fields
    status         = Column(String(80), default="New")
    owner          = Column(String(120), nullable=True)
    notes          = Column(Text, nullable=True)
    next_followup_at = Column(String(80), nullable=True)

    # WhatsApp
    whatsapp_sent          = Column(Boolean, default=False)
    whatsapp_delivered     = Column(Boolean, default=False)
    whatsapp_read          = Column(Boolean, default=False)
    whatsapp_failed        = Column(Boolean, default=False)
    whatsapp_status        = Column(String(80), nullable=True)
    whatsapp_message_id    = Column(String(500), index=True, nullable=True)
    whatsapp_sent_at       = Column(String(80), nullable=True)
    whatsapp_delivered_at  = Column(String(80), nullable=True)
    whatsapp_read_at       = Column(String(80), nullable=True)
    whatsapp_failed_at     = Column(String(80), nullable=True)
    whatsapp_last_status_at = Column(String(80), nullable=True)
    whatsapp_error         = Column(Text, nullable=True)
    wa_attempts            = Column(Integer, default=0)
    latest_reply_text      = Column(Text, nullable=True)
    latest_reply_at        = Column(String(80), nullable=True)
    unread_count           = Column(Integer, default=0)

    created_at  = Column(DateTime(timezone=True), server_default=func.now())
    updated_at  = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    followups   = relationship("FollowUp", back_populates="lead", cascade="all, delete-orphan")


Index("idx_leads_phone_updated", Lead.phone, Lead.updated_at)


class FollowUp(Base):
    __tablename__ = "followups"
    id               = Column(Integer, primary_key=True, index=True)
    lead_id          = Column(Integer, ForeignKey("leads.id"), index=True)
    followup_no      = Column(Integer, nullable=True)
    followup_date    = Column(String(80), nullable=True)
    response         = Column(Text, nullable=True)
    lead_rating      = Column(String(40), nullable=True)   # Very good / Good / Average / Bad / Poor
    confirmed        = Column(String(40), nullable=True)
    session_date     = Column(String(80), nullable=True)
    next_followup_date = Column(String(80), nullable=True)
    remarks          = Column(Text, nullable=True)
    created_at       = Column(DateTime(timezone=True), server_default=func.now())
    lead             = relationship("Lead", back_populates="followups")


class WhatsAppMessage(Base):
    __tablename__ = "whatsapp_messages"
    id             = Column(Integer, primary_key=True, index=True)
    wa_message_id  = Column(String(500), index=True, nullable=True)
    lead_id        = Column(Integer, ForeignKey("leads.id"), nullable=True, index=True)
    phone          = Column(String(40), index=True)
    contact_name   = Column(String(255), nullable=True)
    direction      = Column(String(20))
    message_type   = Column(String(50), default="text")
    body           = Column(Text, nullable=True)
    status         = Column(String(80), nullable=True)
    raw            = Column(JSON, nullable=True)
    timestamp      = Column(String(80), nullable=True)
    created_at     = Column(DateTime(timezone=True), server_default=func.now())


class WhatsAppStatusLog(Base):
    __tablename__ = "whatsapp_status_logs"
    id             = Column(Integer, primary_key=True, index=True)
    wa_message_id  = Column(String(500), index=True)
    status         = Column(String(80))
    recipient_id   = Column(String(80), nullable=True)
    timestamp      = Column(String(80), nullable=True)
    raw            = Column(JSON, nullable=True)
    created_at     = Column(DateTime(timezone=True), server_default=func.now())


class WhatsAppTemplate(Base):
    __tablename__ = "whatsapp_templates"
    id                   = Column(Integer, primary_key=True, index=True)
    meta_template_id     = Column(String(100), nullable=True, index=True)
    name                 = Column(String(255), nullable=False, index=True)
    category             = Column(String(80), nullable=False, default="MARKETING")
    language             = Column(String(20), nullable=False, default="en")
    status               = Column(String(80), nullable=True)
    header_type          = Column(String(20), nullable=True)
    header_text          = Column(Text, nullable=True)
    header_media_handle  = Column(String(500), nullable=True)
    body_text            = Column(Text, nullable=False)
    body_variables       = Column(JSON, nullable=True)
    footer_text          = Column(Text, nullable=True)
    buttons              = Column(JSON, nullable=True)
    meta_raw             = Column(JSON, nullable=True)
    rejection_reason     = Column(Text, nullable=True)
    created_at           = Column(DateTime(timezone=True), server_default=func.now())
    updated_at           = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class TemplateHeaderImage(Base):
    """Image sent as the header of automatic invites for a WhatsApp template.
    Uploaded from CRM → Templates; served publicly (WhatsApp downloads it from `url`)."""
    __tablename__ = "template_header_images"
    template_name = Column(String(255), primary_key=True)
    content_type  = Column(String(80), nullable=False)
    data          = Column(LargeBinary, nullable=False)
    size          = Column(Integer, nullable=False, default=0)
    url           = Column(Text, nullable=False)
    updated_at    = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class AppSetting(Base):
    """Small key/value store. Used for tokens that can be rotated from the CRM
    (stored encrypted) and for health snapshots / alert cool-downs."""
    __tablename__ = "app_settings"
    key        = Column(String(120), primary_key=True)
    value      = Column(Text, nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class SystemEvent(Base):
    """Audit trail shown on the System page: token failures, syncs, alerts…"""
    __tablename__ = "system_events"
    id         = Column(Integer, primary_key=True, index=True)
    kind       = Column(String(60), index=True)
    level      = Column(String(20), default="info")   # info | warn | error
    message    = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class ReminderLog(Base):
    """One row per automatic reminder (4 hours / 1 hour before the seminar) per lead and
    seminar date. The unique key is what guarantees nobody is messaged twice."""
    __tablename__ = "reminder_logs"
    __table_args__ = (UniqueConstraint("lead_id", "kind", "session_date", name="uq_reminder_lead_kind_date"),)

    id           = Column(Integer, primary_key=True, index=True)
    lead_id      = Column(Integer, ForeignKey("leads.id"), index=True, nullable=False)
    kind         = Column(String(20), nullable=False)       # 4hr | 1hr | test-4hr | test-1hr
    session_date = Column(String(20), nullable=False)       # ISO date of the seminar
    template     = Column(String(255), nullable=True)
    status       = Column(String(20), default="sent")       # sent | failed
    attempts     = Column(Integer, default=1)
    wamid        = Column(String(500), index=True, nullable=True)
    error        = Column(Text, nullable=True)
    created_at   = Column(DateTime(timezone=True), server_default=func.now())
    updated_at   = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class WebsiteEvent(Base):
    """Everything the public website reports: page and section views, WhatsApp / call / map /
    share clicks, the expert form (opened, each step, sent) and website tickets that arrived
    on WhatsApp. Replaces the old Google Sheet. `lead_id` links a visitor's journey to their lead."""
    __tablename__ = "website_events"

    id           = Column(Integer, primary_key=True, index=True)
    type         = Column(String(40), index=True, nullable=False)
    visitor_id   = Column(String(64), index=True, nullable=True)
    session_id   = Column(String(64), index=True, nullable=True)
    lead_id      = Column(Integer, ForeignKey("leads.id", ondelete="SET NULL"), index=True, nullable=True)
    event_time   = Column(String(40), nullable=True)      # browser time (ISO)
    tag          = Column(String(40), nullable=True)      # FreeClass / Investment / Premium10L / Course / MoneyCheck / General
    topic        = Column(String(255), nullable=True)
    section      = Column(String(80), nullable=True)
    button       = Column(String(120), nullable=True)
    page         = Column(String(255), nullable=True)
    device       = Column(String(20), nullable=True)
    utm_source   = Column(String(120), nullable=True)
    utm_medium   = Column(String(120), nullable=True)
    utm_campaign = Column(String(255), nullable=True)
    utm_content  = Column(String(255), nullable=True)
    referrer     = Column(String(500), nullable=True)
    landed       = Column(String(40), nullable=True)
    raw          = Column(JSON, nullable=True)
    created_at   = Column(DateTime(timezone=True), server_default=func.now(), index=True)


Index("idx_web_events_type_created", WebsiteEvent.type, WebsiteEvent.created_at)


class FeedbackField(Base):
    """One question on the seminar feedback form. Managed from CRM → Feedback → Form fields,
    so questions can be added, renamed, re-ordered, hidden or removed without a code change.
    field_type: text | textarea | radio (pick one) | checkbox (pick many) | referrals (name + mobile rows)"""
    __tablename__ = "feedback_fields"

    id          = Column(Integer, primary_key=True, index=True)
    key         = Column(String(80), unique=True, nullable=False, index=True)
    label       = Column(String(255), nullable=False)
    field_type  = Column(String(20), nullable=False, default="text")
    options     = Column(JSON, nullable=True)        # list[str] for radio / checkbox
    rows        = Column(Integer, nullable=True)     # number of rows for referrals
    required    = Column(Boolean, default=False)
    is_active   = Column(Boolean, default=True)
    sort_order  = Column(Integer, default=0)
    created_at  = Column(DateTime(timezone=True), server_default=func.now())
    updated_at  = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class SeminarFeedback(Base):
    """A filled seminar feedback form. Linked to a lead when the attendee was picked by phone;
    walk-ins get a new lead (source=manual) so they show up in Leads too."""
    __tablename__ = "seminar_feedbacks"

    id            = Column(Integer, primary_key=True, index=True)
    lead_id       = Column(Integer, ForeignKey("leads.id", ondelete="SET NULL"), index=True, nullable=True)
    seminar_date  = Column(String(20), index=True, nullable=True)   # ISO date
    full_name     = Column(String(255), nullable=True)
    phone         = Column(String(40), index=True, nullable=True)
    walk_in       = Column(Boolean, default=False)
    # {field_key: value}; value is str, list[str] (checkbox) or list[{name, phone}] (referrals)
    answers       = Column(JSON, nullable=True)
    # Snapshot of the labels at the time of filling, so removed questions still read correctly
    labels        = Column(JSON, nullable=True)
    created_at    = Column(DateTime(timezone=True), server_default=func.now())
    updated_at    = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class InvestorSnapshot(ReferredMixin, Base):
    """One filled Investor Snapshot (ಹೂಡಿಕೆದಾರರ ಪರಿಚಯ) — the mutual-fund risk-profile form on the
    website (/investor-snapshot). Kept in its OWN table, apart from `leads`, so the Meta ad lead
    flow is never touched. The CRM's "Investor Snapshot" section and Adviser Desk work on these rows.

    split / plan: the 5-column long-term split (equity, international, debt, gold_silver, reit_invit,
    total 100). `split` is the default for the risk type at submission; `plan` is what the mentor
    edits in Adviser Desk (split + schemes per bucket + notes)."""
    __tablename__ = "investor_snapshots"

    id               = Column(Integer, primary_key=True, index=True)
    created_at       = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at       = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    name             = Column(String(255), nullable=False)
    phone            = Column(String(40), index=True, nullable=False)   # 91XXXXXXXXXX
    area             = Column(String(255), nullable=True)
    goal             = Column(String(120), nullable=True)
    lumpsum          = Column(Integer, nullable=True)                    # ₹
    sip              = Column(Integer, nullable=True)                    # ₹ per month
    # time buckets: {"lumpsum": {"lt1": ₹, "y1_3": ₹, "gt3": ₹, "mode": "one|split"}, "sip_duration": "10+ yrs"}
    time_buckets     = Column(JSON, nullable=True)
    score            = Column(Integer, index=True, nullable=True)        # 5..25
    risk_type        = Column(String(40), index=True, nullable=True)
    split            = Column(JSON, nullable=True)
    flags            = Column(JSON, nullable=True)                       # ["Protect first", "Tax review needed", ...]
    mentor_to_decide = Column(JSON, nullable=True)                       # ["Amount", "Tax slab", ...]
    answers          = Column(JSON, nullable=True)                       # the full answer set from the form
    note             = Column(Text, nullable=True)                       # client's own note
    language         = Column(String(5), nullable=True)                  # en | kn
    stage            = Column(String(40), index=True, nullable=False, default="New")
    next_followup    = Column(String(20), index=True, nullable=True)     # YYYY-MM-DD
    plan             = Column(JSON, nullable=True)                       # Adviser Desk plan
    activity         = Column(JSON, nullable=True)                       # [{at, by, text}]
    source_page      = Column(String(255), nullable=True)
    utm              = Column(JSON, nullable=True)
    submissions      = Column(Integer, nullable=False, default=1)        # repeat submits within 24 h fold in here


Index("idx_investor_snapshots_phone_created", InvestorSnapshot.phone, InvestorSnapshot.created_at)


class SeminarQuiz(ReferredMixin, Base):
    """One finished quiz slot (10 questions) from the website page /quiz — seminar visitors and mutual
    fund class students. Kept in its OWN table, apart from `leads` and `investor_snapshots`.

    quiz_key: invest.fresher · invest.experienced · trade.fresher · trade.experienced ·
              mf.fresher.pre · mf.fresher.post · mf.experienced.pre · mf.experienced.post
    The server re-scores every answer from app/quiz_bank.py (generated from the website bank).
    session_ref ties together the slots one person took in one visit (e.g. MF pre-class + post-class)."""
    __tablename__ = "seminar_quiz"

    id            = Column(Integer, primary_key=True, index=True)
    created_at    = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at    = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    name          = Column(String(255), nullable=False)
    phone         = Column(String(40), index=True, nullable=False)   # 91XXXXXXXXXX
    place         = Column(String(255), nullable=True)
    language      = Column(String(5), nullable=True)                  # en | kn
    quiz          = Column(String(20), index=True, nullable=False)    # invest | trade | mf
    level         = Column(String(20), index=True, nullable=False)    # fresher | experienced
    slot          = Column(String(10), index=True, nullable=True)     # pre | post (mf only)
    quiz_key      = Column(String(40), index=True, nullable=False)
    score         = Column(Integer, index=True, nullable=False)       # 0..10
    total         = Column(Integer, nullable=False, default=10)
    band          = Column(String(20), index=True, nullable=True)     # Strong | Good start | Beginner
    answers       = Column(JSON, nullable=True)                       # [{id, chosen, correct, ok}]
    session_ref   = Column(String(64), index=True, nullable=True)
    client_ref    = Column(String(64), index=True, nullable=True)     # browser id of this submit (offline retries)
    stage         = Column(String(40), index=True, nullable=False, default="New")
    next_followup = Column(String(20), index=True, nullable=True)     # YYYY-MM-DD
    activity      = Column(JSON, nullable=True)                       # [{at, by, text}]
    source_page   = Column(String(255), nullable=True)
    submissions   = Column(Integer, nullable=False, default=1)        # re-takes of the same quiz within 24 h


Index("idx_seminar_quiz_phone_key_created", SeminarQuiz.phone, SeminarQuiz.quiz_key, SeminarQuiz.created_at)


class Sankalpa(ReferredMixin, Base):
    """One "My Money Sankalpa" (ನನ್ನ ಹಣದ ಸಂಕಲ್ಪ) from the website page /sankalpa — the commitment a person
    makes after the mutual fund class. Kept in its OWN table, apart from leads / snapshots / quiz.

    kind: sankalpa (signed a start date) | decide (asked the mentor to help decide by a date).
    plan holds every answer as sent (keys + English labels); the main ones are copied to columns for
    filters. call_date = 2 days before the start date (never in the past) — the mentor's reminder call."""
    __tablename__ = "sankalpa"

    id            = Column(Integer, primary_key=True, index=True)
    created_at    = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at    = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    name          = Column(String(255), nullable=False)
    phone         = Column(String(40), index=True, nullable=False)   # 91XXXXXXXXXX
    language      = Column(String(5), nullable=True)                  # en | kn
    kind          = Column(String(20), index=True, nullable=False)    # sankalpa | decide
    status        = Column(String(10), index=True, nullable=True)     # new | kyc | inv
    goals_text    = Column(String(500), nullable=True)                # English labels, for the list
    products_text = Column(String(500), nullable=True)
    sip           = Column(Integer, nullable=True)                    # ₹ a month (None = not sure / none)
    lump          = Column(Integer, nullable=True)                    # ₹ one time
    ladder        = Column(Boolean, nullable=False, default=False)    # chose the ₹100 start
    start_date    = Column(String(20), index=True, nullable=True)     # YYYY-MM-DD (sankalpa)
    decide_date   = Column(String(20), nullable=True)                 # YYYY-MM-DD (decide)
    call_date     = Column(String(20), index=True, nullable=True)
    call_time     = Column(String(30), nullable=True)                 # Morning / Afternoon / Evening / Weekend
    class_date    = Column(String(20), index=True, nullable=True)     # from the class QR (?class=)
    signed_name   = Column(String(255), nullable=True)
    vow           = Column(Text, nullable=True)                       # the promise, in English
    plan          = Column(JSON, nullable=True)
    stage         = Column(String(40), index=True, nullable=False, default="Committed")
    next_followup = Column(String(20), index=True, nullable=True)     # YYYY-MM-DD
    activity      = Column(JSON, nullable=True)                       # [{at, by, text}]
    client_ref    = Column(String(64), index=True, nullable=True)
    source_page   = Column(String(255), nullable=True)
    submissions   = Column(Integer, nullable=False, default=1)


Index("idx_sankalpa_phone_created", Sankalpa.phone, Sankalpa.created_at)
