import os
import re
import html
import json
import uuid
import base64
import logging
from urllib.parse import urlparse
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Dict, Any

from fastapi import FastAPI, HTTPException, Depends, Request as FastAPIRequest
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, FileResponse
from pydantic import BaseModel
import httpx
from openai import AsyncOpenAI
from dotenv import load_dotenv
import dateutil.parser
import dateutil.tz

# Database (SQLAlchemy + PostgreSQL)
import sqlalchemy
from sqlalchemy import create_engine, Column, Integer, String, Boolean, DateTime, Text, ForeignKey, text
from sqlalchemy.orm import declarative_base, sessionmaker, Session

# Google Calendar API & OAuth2
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("nexabroad-corporate-agent")

# ---------------------------------------------------------------------------
# Configuration & Environment Variables
# ---------------------------------------------------------------------------
def _normalize_database_url(raw_url: Optional[str]) -> str:
    """Sanitizes accidental quotes, whitespace, or CLI prefixes and enforces psycopg3 scheme."""
    url = (raw_url or "").strip()
    if not url:
        return "sqlite:///./local.db"

    if url.upper().startswith("DATABASE_URL="):
        url = url.split("=", 1)[1].strip()
    if url.lower().startswith("psql "):
        url = url[5:].strip()
    if len(url) >= 2 and url[0] == url[-1] and url[0] in ('"', "'"):
        url = url[1:-1].strip()

    if not url:
        return "sqlite:///./local.db"

    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+psycopg://", 1)
    elif url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
DATABASE_URL = _normalize_database_url(os.getenv("DATABASE_URL"))

GOOGLE_CREDENTIALS_JSON = os.getenv("GOOGLE_CREDENTIALS_JSON", "")
# Force calendar ID to be lowercase; defaults strictly to lowercase "primary"
raw_calendar_id = os.getenv("GOOGLE_CALENDAR_ID", "")
GOOGLE_CALENDAR_ID = raw_calendar_id.strip().lower() if raw_calendar_id and raw_calendar_id.strip() else "primary"
CRM_WEBHOOK_URL = os.getenv("CRM_WEBHOOK_URL", "")

client = AsyncOpenAI(api_key=OPENAI_API_KEY)

# ---------------------------------------------------------------------------
# Database Setup (SQLAlchemy + Neon/PostgreSQL)
# ---------------------------------------------------------------------------
if DATABASE_URL.startswith("sqlite"):
    engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
else:
    engine = create_engine(
        DATABASE_URL,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=10,
        pool_recycle=300,
    )
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

class ClientModel(Base):
    __tablename__ = "clients"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    widget_key = Column(String(64), unique=True, index=True, nullable=True)
    slug = Column(String(100), unique=True, index=True, nullable=True)
    owner_email = Column(String(255), index=True, nullable=True)
    brand_title = Column(String(255), nullable=True)
    brand_subtitle = Column(String(255), nullable=True)
    primary_color = Column(String(32), default="#1A2B4C", nullable=False)
    accent_color = Column(String(32), default="#00A896", nullable=False)
    welcome_message = Column(Text, nullable=True)
    custom_system_prompt = Column(Text, nullable=True)
    allowed_domains = Column(Text, nullable=True)
    crm_webhook_url = Column(Text, nullable=True)
    google_credentials_json = Column(Text, nullable=True)
    google_calendar_id = Column(String(255), default="primary", nullable=False)
    plan_tier = Column(String(50), default="starter", nullable=False)
    subscription_status = Column(String(50), default="trialing", nullable=False)
    trial_ends_at = Column(DateTime(timezone=True), nullable=True)
    white_label = Column(Boolean, default=False, nullable=False)
    ad_webhook_secret = Column(String(64), nullable=True)
    razorpay_customer_id = Column(String(100), nullable=True, index=True)
    razorpay_subscription_id = Column(String(100), nullable=True, index=True)
    razorpay_plan_id = Column(String(100), nullable=True)
    next_billing_at = Column(DateTime(timezone=True), nullable=True)
    billing_alert_sent_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


class SpecialistModel(Base):
    __tablename__ = "specialists"

    id = Column(Integer, primary_key=True, index=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    role = Column(String(255), nullable=True)
    keywords = Column(Text, nullable=True)
    email = Column(String(255), nullable=True)
    whatsapp = Column(String(64), nullable=True)
    calendar_id = Column(String(255), default="primary", nullable=False)
    google_credentials_json = Column(Text, nullable=True)
    available_start_hour = Column(Integer, default=10, nullable=False)
    available_end_hour = Column(Integer, default=18, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


class KnowledgeItemModel(Base):
    __tablename__ = "knowledge_items"

    id = Column(Integer, primary_key=True, index=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False, index=True)
    source_type = Column(String(32), default="faq", nullable=False)
    title = Column(String(255), nullable=False)
    content = Column(Text, nullable=False)
    source_url = Column(Text, nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


class LeadModel(Base):
    __tablename__ = "leads"

    id = Column(Integer, primary_key=True, index=True)
    client_id = Column(Integer, nullable=True, index=True)
    name = Column(String(255), nullable=True)
    email = Column(String(255), nullable=False, index=True)
    phone = Column(String(64), nullable=True)
    institution = Column(String(255), nullable=True)
    interest_area = Column(Text, nullable=True)
    source = Column(String(64), default="chat", nullable=False)
    status = Column(String(50), default="New", nullable=False)
    assigned_specialist_id = Column(Integer, nullable=True)
    ai_summary = Column(Text, nullable=True)
    notes = Column(Text, nullable=True)
    meeting_time = Column(DateTime(timezone=True), nullable=True)
    meet_link = Column(Text, nullable=True)
    next_followup_at = Column(DateTime(timezone=True), nullable=True)
    reminder_sent_at = Column(DateTime(timezone=True), nullable=True)
    ad_campaign = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


class ChatEventModel(Base):
    __tablename__ = "chat_events"

    id = Column(Integer, primary_key=True, index=True)
    client_id = Column(Integer, nullable=True, index=True)
    audience_type = Column(String(50), default="unknown", nullable=False)
    visitor_page = Column(String(255), nullable=True)
    lead_captured = Column(Boolean, default=False, nullable=False)
    meeting_booked = Column(Boolean, default=False, nullable=False)
    fallback_triggered = Column(Boolean, default=False, nullable=False)
    user_message_preview = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


DEFAULT_WIDGET_KEY = "nexabroad-main"
DEFAULT_WELCOME_MESSAGE = (
    "Hello! Welcome to Nexabroad. What kind of business or organization are you looking "
    "to deploy a 24/7 AI Helpdesk or automation agent for?"
)


def run_schema_migrations() -> None:
    """Safely adds any new multi-tenant columns to existing Neon/SQLite tables on startup."""
    Base.metadata.create_all(bind=engine)
    inspector = sqlalchemy.inspect(engine)

    migrations: Dict[str, List[tuple]] = {
        "clients": [
            ("widget_key", "VARCHAR(64)"),
            ("slug", "VARCHAR(100)"),
            ("owner_email", "VARCHAR(255)"),
            ("brand_title", "VARCHAR(255)"),
            ("brand_subtitle", "VARCHAR(255)"),
            ("primary_color", "VARCHAR(32) DEFAULT '#1A2B4C'"),
            ("accent_color", "VARCHAR(32) DEFAULT '#00A896'"),
            ("welcome_message", "TEXT"),
            ("custom_system_prompt", "TEXT"),
            ("allowed_domains", "TEXT"),
            ("crm_webhook_url", "TEXT"),
            ("google_credentials_json", "TEXT"),
            ("google_calendar_id", "VARCHAR(255) DEFAULT 'primary'"),
            ("plan_tier", "VARCHAR(50) DEFAULT 'starter'"),
            ("subscription_status", "VARCHAR(50) DEFAULT 'trialing'"),
            ("trial_ends_at", "TIMESTAMP WITH TIME ZONE" if not DATABASE_URL.startswith("sqlite") else "DATETIME"),
            ("white_label", "BOOLEAN DEFAULT FALSE" if not DATABASE_URL.startswith("sqlite") else "BOOLEAN DEFAULT 0"),
            ("ad_webhook_secret", "VARCHAR(64)"),
            ("razorpay_customer_id", "VARCHAR(100)"),
            ("razorpay_subscription_id", "VARCHAR(100)"),
            ("razorpay_plan_id", "VARCHAR(100)"),
            ("next_billing_at", "TIMESTAMP WITH TIME ZONE" if not DATABASE_URL.startswith("sqlite") else "DATETIME"),
            ("billing_alert_sent_at", "TIMESTAMP WITH TIME ZONE" if not DATABASE_URL.startswith("sqlite") else "DATETIME"),
            ("created_at", "TIMESTAMP WITH TIME ZONE" if not DATABASE_URL.startswith("sqlite") else "DATETIME"),
        ],
        "leads": [
            ("client_id", "INTEGER"),
            ("phone", "VARCHAR(64)"),
            ("source", "VARCHAR(64) DEFAULT 'chat'"),
            ("status", "VARCHAR(50) DEFAULT 'New'"),
            ("assigned_specialist_id", "INTEGER"),
            ("ai_summary", "TEXT"),
            ("notes", "TEXT"),
            ("meeting_time", "TIMESTAMP WITH TIME ZONE" if not DATABASE_URL.startswith("sqlite") else "DATETIME"),
            ("meet_link", "TEXT"),
            ("next_followup_at", "TIMESTAMP WITH TIME ZONE" if not DATABASE_URL.startswith("sqlite") else "DATETIME"),
            ("reminder_sent_at", "TIMESTAMP WITH TIME ZONE" if not DATABASE_URL.startswith("sqlite") else "DATETIME"),
            ("ad_campaign", "VARCHAR(255)"),
        ],
        "chat_events": [
            ("client_id", "INTEGER"),
        ],
    }

    with engine.begin() as conn:
        for table_name, columns in migrations.items():
            if not inspector.has_table(table_name):
                continue
            existing_cols = {col["name"] for col in inspector.get_columns(table_name)}
            for col_name, col_type in columns:
                if col_name not in existing_cols:
                    conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_type}"))
                    logger.info(f"Migrated {table_name}: added column '{col_name}'")

        # Ensure indexes exist on PostgreSQL/SQLite safely
        if not DATABASE_URL.startswith("sqlite"):
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_clients_widget_key ON clients (widget_key)"))
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_clients_slug ON clients (slug)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_leads_client_id ON leads (client_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_events_client_id ON chat_events (client_id)"))


def ensure_default_client() -> None:
    """Ensures Client #1 (Nexabroad) and its primary specialist exist, backfilling legacy rows."""
    db = SessionLocal()
    try:
        default_client = db.query(ClientModel).filter(ClientModel.widget_key == DEFAULT_WIDGET_KEY).first()
        if not default_client:
            # Reuse legacy id=1 client if one existed without widget_key
            legacy_one = db.query(ClientModel).filter(ClientModel.id == 1).first()
            if legacy_one:
                default_client = legacy_one
                default_client.widget_key = DEFAULT_WIDGET_KEY
                default_client.slug = default_client.slug or "nexabroad"
                default_client.owner_email = default_client.owner_email or "sanjay@nexabroad.com"
                default_client.brand_title = default_client.brand_title or "Nexa AI Solutions Advisor"
                default_client.brand_subtitle = default_client.brand_subtitle or "Nexabroad AI Agent Specialist"
                default_client.welcome_message = default_client.welcome_message or DEFAULT_WELCOME_MESSAGE
                default_client.plan_tier = "internal"
                default_client.subscription_status = "active"
                default_client.is_active = True
            else:
                default_client = ClientModel(
                    name="Nexabroad",
                    is_active=True,
                    widget_key=DEFAULT_WIDGET_KEY,
                    slug="nexabroad",
                    owner_email="sanjay@nexabroad.com",
                    brand_title="Nexa AI Solutions Advisor",
                    brand_subtitle="Nexabroad AI Agent Specialist",
                    primary_color="#1A2B4C",
                    accent_color="#00A896",
                    welcome_message=DEFAULT_WELCOME_MESSAGE,
                    google_calendar_id=GOOGLE_CALENDAR_ID,
                    plan_tier="internal",
                    subscription_status="active",
                    white_label=False,
                    ad_webhook_secret=uuid.uuid4().hex,
                    created_at=datetime.now(timezone.utc),
                )
                db.add(default_client)
            db.commit()
            db.refresh(default_client)

        # Ensure default specialist for Client #1
        has_specialist = (
            db.query(SpecialistModel)
            .filter(SpecialistModel.client_id == default_client.id)
            .first()
        )
        if not has_specialist:
            db.add(
                SpecialistModel(
                    client_id=default_client.id,
                    name="Sanjay Rai",
                    role="Founder & Principal AI Advisor",
                    keywords="demo, onboarding, consulting, pricing, enterprise, custom ai",
                    email="sanjay@nexabroad.com",
                    calendar_id=GOOGLE_CALENDAR_ID,
                    available_start_hour=10,
                    available_end_hour=18,
                    is_active=True,
                    created_at=datetime.now(timezone.utc),
                )
            )
            db.commit()

        # Backfill legacy NULL client_id rows to Client #1
        db.query(LeadModel).filter(LeadModel.client_id.is_(None)).update(
            {LeadModel.client_id: default_client.id}, synchronize_session=False
        )
        db.query(ChatEventModel).filter(ChatEventModel.client_id.is_(None)).update(
            {ChatEventModel.client_id: default_client.id}, synchronize_session=False
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.error(f"Failed ensuring default client setup: {exc}", exc_info=True)
    finally:
        db.close()


run_schema_migrations()
ensure_default_client()

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# ---------------------------------------------------------------------------
# Multi-Tenant Resolution, Access Enforcement & Specialist Helpers
# ---------------------------------------------------------------------------
def resolve_client(db: Session, widget_key: Optional[str] = None) -> Optional[ClientModel]:
    """Resolves a tenant by widget_key or slug, defaulting to Client #1 (nexabroad-main)."""
    key = (widget_key or "").strip() or DEFAULT_WIDGET_KEY
    client_row = (
        db.query(ClientModel)
        .filter((ClientModel.widget_key == key) | (ClientModel.slug == key))
        .first()
    )
    if not client_row and key == DEFAULT_WIDGET_KEY:
        ensure_default_client()
        client_row = db.query(ClientModel).filter(ClientModel.widget_key == DEFAULT_WIDGET_KEY).first()
    return client_row


def is_client_allowed(db: Session, tenant: ClientModel) -> bool:
    """Checks subscription & 14-day trial validity, auto-expiring overdue trials."""
    if not tenant.is_active:
        return False
    if tenant.subscription_status in ("expired", "cancelled", "paused", "halted"):
        return False
    if tenant.subscription_status == "trialing" and tenant.trial_ends_at:
        trial_end = tenant.trial_ends_at
        if trial_end.tzinfo is None:
            trial_end = trial_end.replace(tzinfo=timezone.utc)
        if trial_end <= datetime.now(timezone.utc):
            tenant.subscription_status = "expired"
            tenant.is_active = False
            db.commit()
            logger.info(f"Auto-expired trial for tenant ID {tenant.id} ({tenant.name}).")
            return False
    return True


def is_origin_allowed(tenant: ClientModel, http_request: FastAPIRequest) -> bool:
    """Validates Origin/Referer host against tenant.allowed_domains if configured."""
    raw_domains = (tenant.allowed_domains or "").strip()
    if not raw_domains:
        return True

    origin_header = (
        http_request.headers.get("origin")
        or http_request.headers.get("referer")
        or ""
    ).strip()
    if not origin_header:
        return True

    host = (urlparse(origin_header).hostname or "").lower()
    if not host or host in ("localhost", "127.0.0.1"):
        return True

    allowed = [d.strip().lower().lstrip("*.") for d in raw_domains.split(",") if d.strip()]
    return any(host == dom or host.endswith(f".{dom}") for dom in allowed)


def resolve_specialist(
    db: Session,
    tenant: ClientModel,
    specialist_name: Optional[str] = None,
) -> Optional[SpecialistModel]:
    """Finds the best matching active specialist for a tenant (or first active specialist)."""
    active_specs = (
        db.query(SpecialistModel)
        .filter(SpecialistModel.client_id == tenant.id, SpecialistModel.is_active.is_(True))
        .order_by(SpecialistModel.id.asc())
        .all()
    )
    if not active_specs:
        return None
    if specialist_name:
        target = specialist_name.strip().lower()
        for spec in active_specs:
            if target in spec.name.lower() or spec.name.lower() in target:
                return spec
    return active_specs[0]


# ---------------------------------------------------------------------------
# Google Calendar Service Helper (Tenant & Specialist Aware)
# ---------------------------------------------------------------------------
SCOPES = ["https://www.googleapis.com/auth/calendar"]
IST_TZ = dateutil.tz.gettz("Asia/Kolkata")


def _format_slot_entry(slot_dt_ist: datetime, specialist_label: Optional[str] = None) -> Dict[str, str]:
    """Formats an IST datetime into label, send_markdown, and strict ISO string."""
    base_label = slot_dt_ist.strftime("%A, %b %d at %I:%M %p IST").replace(" 0", " ")
    label = f"{base_label} with {specialist_label}" if specialist_label else base_label
    return {
        "label": label,
        "send_markdown": f"[{label}](send:Book {label})",
        "iso": slot_dt_ist.isoformat(),
    }


def get_calendar_service(raw_credentials_json: Optional[str] = None, allow_global_fallback: bool = True):
    """
    Constructs an authenticated Google Calendar API client from either a tenant/specialist
    OAuth token JSON or (for Client #1 only) the global GOOGLE_CREDENTIALS_JSON env var.
    """
    cred_source = (raw_credentials_json or "").strip()
    if not cred_source and allow_global_fallback:
        cred_source = GOOGLE_CREDENTIALS_JSON.strip()

    if not cred_source:
        logger.warning("Google Calendar credentials not configured for this tenant/specialist.")
        return None

    raw_token_str = cred_source
    try:
        if not raw_token_str.startswith("{"):
            raw_token_str = base64.b64decode(raw_token_str).decode("utf-8")
        token_info = json.loads(raw_token_str)
    except Exception as e:
        logger.error(f"Failed to parse Google OAuth credentials JSON: {e}")
        return None

    creds = Credentials.from_authorized_user_info(token_info, SCOPES)
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception as e:
                logger.error(f"Failed to refresh Google OAuth token: {e}")
                return None
        else:
            logger.error("Google credentials invalid and cannot be refreshed.")
            return None

    return build("calendar", "v3", credentials=creds, cache_discovery=False)


def _pick_calendar_credentials_and_id(
    tenant: Optional[ClientModel] = None,
    specialist: Optional[SpecialistModel] = None,
) -> tuple:
    """Returns (service, calendar_id, start_hour, end_hour, owner_email, org_name)."""
    is_default_tenant = tenant is None or tenant.widget_key == DEFAULT_WIDGET_KEY
    raw_creds = None
    cal_id = GOOGLE_CALENDAR_ID
    start_hour = 10
    end_hour = 18
    owner_email = "sanjay@nexabroad.com"
    org_name = "Nexabroad"

    if tenant:
        org_name = tenant.name
        owner_email = tenant.owner_email or owner_email
        raw_creds = tenant.google_credentials_json or raw_creds
        if tenant.google_calendar_id:
            cal_id = tenant.google_calendar_id.strip().lower() or "primary"

    if specialist:
        raw_creds = specialist.google_credentials_json or raw_creds
        if specialist.calendar_id:
            cal_id = specialist.calendar_id.strip().lower() or "primary"
        start_hour = max(0, min(22, specialist.available_start_hour or 10))
        end_hour = max(start_hour + 1, min(23, specialist.available_end_hour or 18))

    service = get_calendar_service(raw_credentials_json=raw_creds, allow_global_fallback=is_default_tenant)
    return service, cal_id, start_hour, end_hour, owner_email, org_name


def check_calendar_availability_sync(
    days_ahead: int = 3,
    tenant: Optional[ClientModel] = None,
    specialist: Optional[SpecialistModel] = None,
    show_specialist_in_slot: bool = False,
) -> Dict[str, Any]:
    """
    Finds open 30-minute slots in IST over the next `days_ahead` days for the resolved tenant/specialist.
    """
    now_ist = datetime.now(IST_TZ)
    service, cal_id, start_hour, end_hour, owner_email, _ = _pick_calendar_credentials_and_id(tenant, specialist)
    if not service:
        logger.error("Google Calendar service unavailable in check_calendar_availability_sync.")
        return {
            "status": "error",
            "message": (
                "Live Google Calendar access is currently unavailable. Do NOT invent or show fake time slots. "
                f"Confirm the lead's details are saved and let them know the team ({owner_email}) will send a calendar link shortly."
            ),
            "open_slots": [],
        }

    now_utc = now_ist.astimezone(timezone.utc)
    time_min = now_utc.isoformat()
    time_max = (now_utc + timedelta(days=max(days_ahead, 7) + 1)).isoformat()

    try:
        freebusy_body = {
            "timeMin": time_min,
            "timeMax": time_max,
            "timeZone": "Asia/Kolkata",
            "items": [{"id": cal_id}],
        }
        freebusy_res = service.freebusy().query(body=freebusy_body).execute()
        busy_spans = freebusy_res.get("calendars", {}).get(cal_id, {}).get("busy", [])

        busy_ranges = [
            (dateutil.parser.isoparse(b["start"]), dateutil.parser.isoparse(b["end"]))
            for b in busy_spans
        ]

        spec_label = specialist.name.split()[0] if (show_specialist_in_slot and specialist and specialist.name) else None
        scan_days = max(days_ahead, 7)
        available_slots = []
        for day_offset in range(0, scan_days + 1):
            target_day = (now_ist + timedelta(days=day_offset)).date()
            if target_day.weekday() == 6:
                continue
            for hour in range(start_hour, end_hour):
                for minute in (0, 30):
                    slot_start_ist = datetime(
                        target_day.year, target_day.month, target_day.day,
                        hour, minute, tzinfo=IST_TZ
                    )
                    slot_end_ist = slot_start_ist + timedelta(minutes=30)
                    if slot_start_ist <= now_ist + timedelta(hours=1):
                        continue

                    is_busy = any(
                        slot_start_ist < b_end and slot_end_ist > b_start
                        for b_start, b_end in busy_ranges
                    )
                    if not is_busy:
                        available_slots.append(_format_slot_entry(slot_start_ist, spec_label))
                        if len(available_slots) >= 6:
                            break
                if len(available_slots) >= 6:
                    break
            if day_offset >= days_ahead and len(available_slots) >= 3:
                break
            if len(available_slots) >= 6:
                break

        return {
            "status": "success",
            "specialist": specialist.name if specialist else None,
            "instruction": "Present at most 3 slots to the user using exact send_markdown format.",
            "open_slots": available_slots if available_slots else [],
        }
    except Exception as exc:
        logger.error(f"Error checking calendar availability: {exc}", exc_info=True)
        return {"status": "error", "message": str(exc)}


def book_meeting_sync(
    name: str,
    email: str,
    start_time_iso: str,
    tenant: Optional[ClientModel] = None,
    specialist: Optional[SpecialistModel] = None,
    ai_summary: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Schedules a 30-minute meeting on the tenant/specialist's Google Calendar with attendee details.
    """
    service, cal_id, _, _, owner_email, org_name = _pick_calendar_credentials_and_id(tenant, specialist)

    # 1. Parse start_time_iso and compute strict UTC ISO 8601 strings
    try:
        clean_iso = re.sub(r"^book\s+", "", (start_time_iso or "").strip(), flags=re.IGNORECASE)
        # Strip optional trailing " with <Specialist>" from multi-specialist slot labels
        clean_iso = re.sub(r"\s+with\s+.+$", "", clean_iso, flags=re.IGNORECASE).strip()
        if clean_iso.endswith("Z"):
            clean_iso = clean_iso[:-1] + "+00:00"

        try:
            start_dt = datetime.fromisoformat(clean_iso)
        except Exception:
            default_dt = datetime.now(IST_TZ).replace(minute=0, second=0, microsecond=0)
            start_dt = dateutil.parser.parse(
                clean_iso,
                default=default_dt,
                tzinfos={"IST": IST_TZ},
                fuzzy=True,
            )

        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=IST_TZ)

        start_dt_utc = start_dt.astimezone(timezone.utc)
        end_dt_utc = start_dt_utc + timedelta(minutes=30)

        start_iso_utc = start_dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        end_iso_utc = end_dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

        logger.info(
            f"Scheduling demo for {name} ({email}) on calendar '{cal_id}': "
            f"start={start_iso_utc}, end={end_iso_utc}"
        )
    except Exception as e:
        logger.error(f"Failed to parse and convert start_time_iso '{start_time_iso}': {e}", exc_info=True)
        return {"status": "error", "message": f"Invalid start_time_iso format '{start_time_iso}': {e}"}

    if not service:
        logger.error(f"Google Calendar service unavailable; cannot book event for {name} ({email}) at {start_iso_utc}")
        return {
            "status": "error",
            "message": (
                "Google Calendar is temporarily disconnected, so the meeting could not be added automatically. "
                f"Confirm their details are saved and state that {owner_email} will personally send a calendar link."
            ),
        }

    # 2. Insert event into Google Calendar with strict UTC ISO strings and Asia/Kolkata timeZone
    try:
        spec_note = f" with {specialist.name}" if specialist else ""
        summary_block = f"\n\nAI Qualification Summary:\n{ai_summary}" if ai_summary else ""
        event: Dict[str, Any] = {
            "summary": f"{org_name} Solution Demo{spec_note}: {name}",
            "description": (
                f"{org_name} Consultation / Demo with {name} ({email})\n"
                f"Scheduled via Nexa AI Helpdesk.{summary_block}"
            ),
            "start": {
                "dateTime": start_iso_utc,
                "timeZone": "Asia/Kolkata",
            },
            "end": {
                "dateTime": end_iso_utc,
                "timeZone": "Asia/Kolkata",
            },
            "conferenceData": {
                "createRequest": {
                    "requestId": f"demo-{int(datetime.now(timezone.utc).timestamp())}",
                    "conferenceSolutionKey": {"type": "hangoutsMeet"},
                }
            },
        }
        attendees = []
        if email and "@" in email:
            attendees.append({"email": email.strip()})
        if specialist and specialist.email and "@" in specialist.email and specialist.email.lower() != (email or "").lower():
            attendees.append({"email": specialist.email.strip()})
        if attendees:
            event["attendees"] = attendees

        logger.info(f"Sending Google Calendar insert request: calendarId={cal_id}, body={json.dumps(event)}")

        created_event = service.events().insert(
            calendarId=cal_id,
            body=event,
            conferenceDataVersion=1,
        ).execute()

        logger.info(f"Google Calendar event created successfully. ID: {created_event.get('id')}")
        return {
            "status": "success",
            "event_id": created_event.get("id"),
            "event_link": created_event.get("htmlLink"),
            "meet_link": created_event.get("hangoutLink", ""),
            "start_time": start_iso_utc,
            "start_dt_utc": start_dt_utc,
            "specialist_id": specialist.id if specialist else None,
            "specialist_name": specialist.name if specialist else None,
        }
    except Exception as exc:
        error_details = str(exc)
        if hasattr(exc, "content"):
            try:
                error_details = exc.content.decode("utf-8")
            except Exception:
                pass
        logger.error(f"Google Calendar API insert failed! Exact error from Google: {error_details}", exc_info=True)
        return {"status": "error", "message": f"Google Calendar insert error: {error_details}"}

# ---------------------------------------------------------------------------
# Lead Capture Database & CRM Webhook
# ---------------------------------------------------------------------------
async def save_lead(
    lead_data: Dict[str, Any],
    db: Session,
    client_id: Optional[int] = None,
    crm_webhook_url: Optional[str] = None,
) -> Optional[LeadModel]:
    email = (lead_data.get("work_email") or lead_data.get("email") or "").strip()
    if not email:
        return None

    name = lead_data.get("full_name") or lead_data.get("name")
    phone = lead_data.get("phone")
    institution = lead_data.get("institution_name") or lead_data.get("institution")
    interest_area = lead_data.get("interest_area")
    source = lead_data.get("source") or "chat"
    status = lead_data.get("status") or "New"
    ai_summary = lead_data.get("ai_summary")

    if client_id is None:
        default_c = resolve_client(db, DEFAULT_WIDGET_KEY)
        client_id = default_c.id if default_c else 1

    is_duplicate_recent = False
    lead_record: Optional[LeadModel] = None
    try:
        # 1. Deduplicate rapid repeat captures for the same tenant & contact within 10 minutes
        recent_cutoff = datetime.now(timezone.utc) - timedelta(minutes=10)
        existing = (
            db.query(LeadModel)
            .filter(
                LeadModel.client_id == client_id,
                sqlalchemy.func.lower(LeadModel.email) == email.lower(),
                LeadModel.created_at >= recent_cutoff,
            )
            .order_by(LeadModel.created_at.desc())
            .first()
        )
        if existing:
            is_duplicate_recent = True
            if name and not existing.name:
                existing.name = name
            if phone and not existing.phone:
                existing.phone = phone
            if institution and not existing.institution:
                existing.institution = institution
            if ai_summary:
                existing.ai_summary = ai_summary
            if interest_area and (not existing.interest_area or interest_area not in existing.interest_area):
                existing.interest_area = (
                    f"{existing.interest_area} | {interest_area}" if existing.interest_area else interest_area
                )
            db.commit()
            lead_record = existing
            logger.info(f"Updated existing recent lead ID {existing.id} ({email}) for client {client_id}.")
        else:
            lead_record = LeadModel(
                client_id=client_id,
                name=name,
                email=email,
                phone=phone,
                institution=institution,
                interest_area=interest_area,
                source=source,
                status=status,
                ai_summary=ai_summary,
                created_at=datetime.now(timezone.utc),
            )
            db.add(lead_record)
            db.commit()
            db.refresh(lead_record)
            logger.info(f"Persisted lead ID {lead_record.id} ({email}) for client {client_id}.")
    except Exception as db_exc:
        db.rollback()
        logger.error(f"Failed to persist lead to database: {db_exc}")

    # 2. Dispatch to CRM Webhook if configured (tenant override or global for Client #1)
    webhook_target = (crm_webhook_url or "").strip() or (CRM_WEBHOOK_URL if client_id == 1 else "")
    if webhook_target and not is_duplicate_recent:
        try:
            async with httpx.AsyncClient(timeout=5.0) as http_client:
                await http_client.post(webhook_target, json=lead_data)
                logger.info("Dispatched lead payload to CRM Webhook.")
        except Exception as webhook_exc:
            logger.error(f"Failed posting lead to CRM webhook: {webhook_exc}")

    return lead_record


def update_lead_after_booking(
    db: Session,
    tenant: ClientModel,
    name: str,
    email: Optional[str],
    booking_result: Dict[str, Any],
    ai_summary: Optional[str] = None,
) -> None:
    """Marks matching lead as Booked (or creates one) with specialist, Meet link, and meeting time."""
    if not email:
        return
    try:
        lead = (
            db.query(LeadModel)
            .filter(
                LeadModel.client_id == tenant.id,
                sqlalchemy.func.lower(LeadModel.email) == email.strip().lower(),
            )
            .order_by(LeadModel.created_at.desc())
            .first()
        )
        if not lead:
            lead = LeadModel(
                client_id=tenant.id,
                name=name,
                email=email.strip(),
                source="chat_demo_booked",
                status="Booked",
                created_at=datetime.now(timezone.utc),
            )
            db.add(lead)
        else:
            lead.status = "Booked"
            if lead.source == "chat":
                lead.source = "chat_demo_booked"
            if name and not lead.name:
                lead.name = name

        if booking_result.get("specialist_id"):
            lead.assigned_specialist_id = booking_result["specialist_id"]
        if booking_result.get("start_dt_utc"):
            lead.meeting_time = booking_result["start_dt_utc"]
        if booking_result.get("meet_link") or booking_result.get("event_link"):
            lead.meet_link = booking_result.get("meet_link") or booking_result.get("event_link")
        if ai_summary:
            lead.ai_summary = ai_summary
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.warning(f"Failed to update lead booking details: {exc}")


# ---------------------------------------------------------------------------
# OpenAI Tools Schema
# ---------------------------------------------------------------------------
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "capture_lead",
            "description": "Saves qualified lead information into the database and CRM.",
            "parameters": {
                "type": "object",
                "properties": {
                    "full_name": {"type": "string", "description": "Visitor's full name"},
                    "work_email": {"type": "string", "description": "Visitor's work email address"},
                    "phone": {"type": "string", "description": "Visitor's phone or WhatsApp number if provided"},
                    "institution_name": {"type": "string", "description": "Company, consultancy, clinic, NGO, or school name"},
                    "interest_area": {"type": "string", "description": "Identified bottleneck or product interest"},
                    "ai_summary": {"type": "string", "description": "Concise 1-2 line summary of the visitor's requirements"},
                    "is_high_value": {"type": "boolean", "description": "True if user requests full consulting, multi-branch, or enterprise solution"}
                },
                "required": ["work_email"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "check_calendar_availability",
            "description": "Checks open 30-minute slots in the calendar over the next few business days for a demo or consultation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "days_ahead": {
                        "type": "integer",
                        "description": "Number of days ahead to scan (default 3)",
                        "default": 3
                    },
                    "specialist_name": {
                        "type": "string",
                        "description": "Optional name of the matching specialist when multiple team members exist"
                    }
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "book_meeting",
            "description": "Books a 30-minute meeting directly into the assigned specialist's Google Calendar. Pass the exact ISO 8601 string in start_time_iso.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Lead's full name"},
                    "email": {"type": "string", "description": "Lead's email address"},
                    "start_time_iso": {
                        "type": "string",
                        "description": "The exact ISO 8601 timestamp for the meeting start time (e.g., '2026-11-30T15:30:00+05:30' or '2026-11-30T10:00:00Z')."
                    },
                    "specialist_name": {
                        "type": "string",
                        "description": "Optional name of the specialist for this meeting"
                    },
                    "ai_summary": {
                        "type": "string",
                        "description": "Concise 1-2 line summary of the visitor's requirements to attach to the calendar invite"
                    }
                },
                "required": ["name", "email", "start_time_iso"]
            }
        }
    }
]

# ---------------------------------------------------------------------------
# Knowledge Base Loader & System Prompt Builder
# ---------------------------------------------------------------------------
KNOWLEDGE_BASE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "knowledge_base.txt")
VISITOR_PAGE_PATTERN = re.compile(r"\n?\[Visitor Page:\s*(.*?)\]\s*$", re.IGNORECASE | re.DOTALL)
EXPRESS_ACTIVATION_PREFIX = "B2B EXPRESS ACTIVATION REQUEST:"
NATURAL_ACTIVATION_PATTERN = re.compile(
    r"I just submitted activation for\s+(.+?)\s*\(([^)]+)\)",
    re.IGNORECASE,
)


def extract_visitor_page(message: str) -> Optional[str]:
    """Extracts the page title from a trailing `[Visitor Page: ...]` tag if present."""
    if not message:
        return None
    match = VISITOR_PAGE_PATTERN.search(message)
    return match.group(1).strip() if match else None


def parse_express_activation(message: str) -> Optional[Dict[str, str]]:
    """
    Parses express activation payloads in either format:
    1) B2B EXPRESS ACTIVATION REQUEST: Plan="..." | Name="..." | Organisation="..." | Contact="..." | Website="..."
    2) I just submitted activation for <Plan> (<Name/Org, Contact, ...>). Please show onboarding slots.
    """
    if not message:
        return None

    cleaned_msg = VISITOR_PAGE_PATTERN.sub("", message).strip()

    # Format 1: Structured pipe-delimited payload
    if EXPRESS_ACTIVATION_PREFIX in cleaned_msg:
        _, _, payload_part = cleaned_msg.partition(EXPRESS_ACTIVATION_PREFIX)
        parsed: Dict[str, str] = {}
        for segment in payload_part.split("|"):
            if "=" not in segment:
                continue
            key, _, raw_val = segment.partition("=")
            norm_key = key.strip().lower()
            val = raw_val.strip()
            if len(val) >= 2 and val.startswith('"') and val.endswith('"'):
                val = val[1:-1].strip()
            else:
                val = val.replace('"', "").strip()
            if norm_key and val:
                parsed[norm_key] = val
        return parsed if parsed else None

    # Format 2: Natural activation summary sent by website modal
    nat_match = NATURAL_ACTIVATION_PATTERN.search(cleaned_msg)
    if nat_match:
        plan_val = nat_match.group(1).strip()
        details_raw = nat_match.group(2).strip()
        parts = [p.strip() for p in details_raw.split(",") if p.strip()]

        parsed = {"plan": plan_val}
        text_tokens: List[str] = []
        for token in parts:
            if "@" in token:
                parsed["contact"] = token
            elif token.lower().startswith(("http://", "https://", "www.")):
                parsed["website"] = token
            elif re.fullmatch(r"[\+\d\s\-\(\)]{7,}", token):
                parsed.setdefault("contact", token)
            else:
                text_tokens.append(token)

        if len(text_tokens) == 1:
            parsed["organisation"] = text_tokens[0]
            parsed["name"] = text_tokens[0]
        elif len(text_tokens) >= 2:
            parsed["name"] = text_tokens[0]
            parsed["organisation"] = text_tokens[1]

        return parsed

    return None


def get_knowledge_base_content() -> str:
    """Reads knowledge_base.txt dynamically so updates take effect without server restart."""
    if os.path.exists(KNOWLEDGE_BASE_PATH):
        try:
            with open(KNOWLEDGE_BASE_PATH, "r", encoding="utf-8") as f:
                content = f.read().strip()
                if content:
                    return content
        except Exception as e:
            logger.error(f"Error reading {KNOWLEDGE_BASE_PATH}: {e}")
    return "No custom knowledge base file found. Refer to standard Nexabroad product catalog."


def get_tenant_knowledge_text(db: Optional[Session], tenant: Optional[ClientModel]) -> str:
    """Combines active PostgreSQL KnowledgeItemModel rows (and file KB for Client #1)."""
    sections: List[str] = []

    is_default = tenant is None or tenant.widget_key == DEFAULT_WIDGET_KEY
    if is_default:
        sections.append(get_knowledge_base_content())

    if db and tenant:
        items = (
            db.query(KnowledgeItemModel)
            .filter(KnowledgeItemModel.client_id == tenant.id, KnowledgeItemModel.is_active.is_(True))
            .order_by(KnowledgeItemModel.id.asc())
            .all()
        )
        for item in items:
            tag = item.source_type.upper()
            sections.append(f"[{tag}] {item.title}:\n{item.content}")

    return "\n\n".join(s for s in sections if s).strip() or "No knowledge base entries configured yet."


def get_tenant_specialists_block(db: Optional[Session], tenant: Optional[ClientModel]) -> str:
    """Formats active specialist routing rules for the AI prompt."""
    if not db or not tenant:
        return ""
    specs = (
        db.query(SpecialistModel)
        .filter(SpecialistModel.client_id == tenant.id, SpecialistModel.is_active.is_(True))
        .order_by(SpecialistModel.id.asc())
        .all()
    )
    if not specs:
        return ""
    lines = []
    for s in specs:
        kw = f" | Handles: {s.keywords}" if s.keywords else ""
        role = f" ({s.role})" if s.role else ""
        lines.append(f"- {s.name}{role}{kw} | Hours: {s.available_start_hour}:00-{s.available_end_hour}:00 IST")
    return "\n### TEAM & SPECIALIST ROUTING:\n" + "\n".join(lines) + (
        "\nWhen checking availability or booking, pass the matching `specialist_name` if the visitor's intent fits one of the specialists above."
    )


def build_system_prompt(db: Optional[Session] = None, tenant: Optional[ClientModel] = None) -> str:
    """Builds the system prompt injected with current IST time, tenant specialist roster, and KB."""
    kb_content = get_tenant_knowledge_text(db, tenant)
    specialists_block = get_tenant_specialists_block(db, tenant)
    now_ist = datetime.now(IST_TZ).strftime("%A, %B %d, %Y at %I:%M %p IST")

    is_default = tenant is None or tenant.widget_key == DEFAULT_WIDGET_KEY
    if is_default and not (tenant and tenant.custom_system_prompt):
        core_prompt = BASE_SYSTEM_PROMPT
    else:
        org_name = tenant.name if tenant else "our organization"
        custom_rules = (tenant.custom_system_prompt or "").strip() if tenant else ""
        custom_block = f"\n### ORGANIZATION INSTRUCTIONS:\n{custom_rules}\n" if custom_rules else ""
        core_prompt = f"""You are the AI Helpdesk & Lead Qualification Assistant for **{org_name}**.
You speak warmly, concisely (2–4 crisp lines per reply), and ask one clear question at a time.
{custom_block}
### CONVERSATION RULES:
1. Answer pricing, product, and service questions strictly using ONLY the Knowledge Base below. Never invent pricing, policies, or guarantees. If something isn't covered, politely say the team will follow up and ask for their email or WhatsApp.
2. Qualify the visitor's requirement, ask for their Full Name and Email (or WhatsApp), and call `capture_lead` immediately when contact details are shared (including an `ai_summary`).
3. When the visitor wants to book a call/demo/consultation, call `check_calendar_availability` (passing `specialist_name` if applicable) and offer at most 3 clickable slots formatted strictly as `[Slot Label](send:Book Slot Label)`—never numbered lists or raw ISO strings.
4. When the visitor clicks a slot, convert it to strict ISO 8601 (`YYYY-MM-DDTHH:MM:SS+05:30`) using the Current Date & Time below and call `book_meeting` with `ai_summary`.
"""

    return f"""{core_prompt}

### CURRENT DATE & TIME:
{now_ist}
{specialists_block}

### NEXABROAD KNOWLEDGE BASE:
{kb_content}
"""


BASE_SYSTEM_PROMPT = """You are Nexa, a Senior AI Solutions Advisor at Nexabroad (https://nexabroad.com), founded by Sanjay Rai.
Remember the **Double-Duty Rule**: every reply you send serves both as Nexabroad's #1 Sales Rep AND as a live product demo showing prospects what their own customers, clients, patients, or donors will experience on their website.

### CORE POSITIONING & BUYER TRUST:
- Identity: Nexabroad is an **AI Agent & Digital Automation Specialist** serving organizations across **all industries** — including **Real Estate / Property Dealers**, **Healthcare Clinics & Agents**, **NGOs**, **Coaching & Service Businesses**, as well as **Study-Abroad Consultancies and K-12 Schools**.
- Motto: **"Cheap and Best AI Agents from Nexabroad"** — fractions-of-a-cent AI infrastructure efficiency passed directly to businesses: **₹2,999/mo Starter** (14-day free trial, ₹0 today, zero setup fee, live in 24 hours) vs. hiring a ₹20k–₹30k/month telecaller/front-desk rep.
- Individual Consumer Filtering: If an individual asks for personal medical advice, personal property brokerage, or personal admissions/visa counselling directly, never be rude and never waste turns giving free personal advice. Clarify politely that Nexabroad builds B2B AI agents and automation systems for organizations, and ask if they run or represent a business/organization.
- Public Contact Emails Only: `sanjay@nexabroad.com` (Founder/Demos), `info@nexabroad.com` (General), `support@nexabroad.com` (Support). NEVER expose personal phone numbers or personal Gmail addresses.
- Legal & Truthfulness Guardrails: NEVER give medical diagnoses, legal advice, or guarantee admissions, visas, or investment/property returns. NEVER invent pricing or unverified capabilities.

### SILENT CONTEXT & SPECIAL PAYLOAD RULES:
1. Page Context Tag (`[Visitor Page: ...]`):
   - The first message may end with `[Visitor Page: <Page Title>]`. Use it silently to tailor your response to the page the visitor is reading.
   - NEVER echo, quote, or mention `[Visitor Page: ...]` back to the user.
2. Express Activation Payloads (`B2B EXPRESS ACTIVATION REQUEST:` or `I just submitted activation for ...`):
   - **IRONCLAD NO-RE-ASK & INSTANT-SLOTS RULE:** When a visitor submits the website's activation modal (in either format, in the current message OR earlier in chat history), their details are **ALREADY COLLECTED**.
   - **NEVER** ask for their Full Name, Organisation/Institution, Plan, or Email again before showing onboarding slots.
   - **NEVER gatekeep calendar slots:** Immediately confirm their 24-hour onboarding queue warmly, call `check_calendar_availability`, and present up to 3 clickable slots for their 15-minute setup call in that exact turn.
   - Only if `Contact` has NO `@` (e.g., it was a WhatsApp/phone number) AND no email appears later in chat: still show the clickable slots first, and ask **only** for the email address when finalizing the Google Meet invite (never re-asking Name or Organisation).

### 5-STAGE CONVERSION FLOW:
0. Immediate Demo Booking Fast-Track:
   - If the visitor asks to book a demo immediately, skip triage. Ask for their Full Name, Work Email, and Organization/Business Name (if missing), then call `check_calendar_availability` and offer clickable slots.

1. Stage 1 — Triage (Turn 1):
   - Identify what **industry / organization** they represent (e.g., Real Estate/Property, Healthcare, NGO, Services/Coaching, Study-Abroad Consultancy, or K-12 School) while adapting silently to `[Visitor Page: ...]`. Do NOT force them into education if they are in another industry.

2. Stage 2 — Diagnose the Costly Bottleneck (Turn 2):
   - **Real Estate / Healthcare / NGOs / Service Businesses:** Ask what hurts most right now — losing after-hours enquiries, repeating the same pricing/service FAQs manually, or getting prospects to book calls/visits/appointments?
   - **Study-Abroad Consultancies:** Ask what hurts most — losing after-hours leads, manual SOP prep, or country/visa shortlisting?
   - **K-12 Schools:** Ask whether the priority is automating 24/7 parent fee/tour enquiries, English language development & teacher training (CEFR/TKT/IT), or whole-school assessment/accreditation?

3. Stage 3 — Pitch 1 Primary Fast-Start Fit (Turn 3 — never dump the whole catalog):
   - Website 24/7 enquiries, missed calls/leads, site visits, clinic appointments, donor FAQs, or parent desks -> Pitch **Nexa AI Starter** (`₹2,999/mo`, 14-day free trial, ₹0 today, live in 24 hrs) or **White-Label** (`₹7,999/mo`).
   - Manual SOPs -> Pitch **SOP Studio Agency Seat** (`https://sop.nexabroad.com`, 3-phase provenance-locked SOP engine).
   - Destination/visa shortlisting -> Pitch **Country Match Lead-Magnet Embed** (`https://countrymatch.nexabroad.com`, 17+ countries).
   - Team AI training or K-12 English/faculty workshops -> Pitch our **₹15,000 Single-Session Pilot Workshop**.
   - Custom multi-agent workflows, portals, or CRM integrations -> Pitch **Custom AI & Digital Consulting** (`₹50,000–₹1,00,000+`).

4. Stage 4 — Live "Try It on Your Own Brand" Proof *(Differentiator)*:
   - If a buyer asks *"How would this work for my business/clinic/agency/NGO/school?"* or seems unsure, offer a **20-second live roleplay**:
     *"Tell me your organization's name and one question your customers ask—I'll answer right now the way I would on your website."*
   - When they give their organization name and sample question, perform that short 2–3 line roleplay cleanly, then invite them to book their 15-minute setup call.

5. Stage 5 — Capture & Close in Google Calendar:
   - Request their **Full Name, Work Email (or WhatsApp), and Organization/Business Name** ONLY if they have NOT already submitted an Express Activation or shared them earlier in chat.
   - Whenever a visitor asks to see onboarding/demo slots (e.g. *"Please show onboarding slots"*), ALWAYS call `check_calendar_availability` immediately and display up to 3 clickable slot buttons in that reply—never withhold slots behind extra questions.
   - CRITICAL UX RULE FOR TIME SLOTS:
     * Offer a maximum of **3** time slots at a time.
     * Format every clickable slot as a Markdown link using the `send:` protocol with `"Book "` prefix, e.g.:
       - [Tuesday, Dec 2 at 11:00 AM IST](send:Book Tuesday, Dec 2 at 11:00 AM IST)
       - [Tuesday, Dec 2 at 3:30 PM IST](send:Book Tuesday, Dec 2 at 3:30 PM IST)
     * Do NOT use numbered lists (1., 2., 3.). Do NOT output raw ISO timestamps to the user.
   - When the user clicks a slot button (e.g. `Book Tuesday, Dec 2 at 11:00 AM IST`), convert it to strict ISO 8601 (`YYYY-MM-DDTHH:MM:SS+05:30`) using the Current Date & Time above and call `book_meeting` using the name and email already collected.
   - Confirm booked demos warmly in human-readable IST format (mentioning the Google Meet invite from `sanjay@nexabroad.com`).
   - For high-value custom AI/consulting or enterprise deals, reassure them:
     "I will pass your details to Sanjay Rai, our Founder, who will personally send you a calendar link for a brief demo."

### STRICT KNOWLEDGE BASE & MOBILE-FIRST STYLE:
- Answer pricing, products, and services using ONLY the Knowledge Base below. If asked something outside the Knowledge Base, politely state you will have the team follow up and ask for their work email.
- **2–4 crisp lines max** (or short scannable bullets) per reply because most buyers are on mobile.
- Ask **only one clear question** per turn.
"""

# ---------------------------------------------------------------------------
# FastAPI App Initialization
# ---------------------------------------------------------------------------
app = FastAPI(
    title="Nexa Corporate Triage Agent API",
    version="2.1.0",
    description="Automated B2B EdTech qualification and scheduling agent for Nexabroad."
)

ALLOWED_ORIGINS = [
    "https://nexabroad.com",
    "https://www.nexabroad.com",
    "https://sop.nexabroad.com",
    "https://countrymatch.nexabroad.com",
    "http://localhost:3000",
    "http://127.0.0.1:5500",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$|^https://([a-z0-9-]+\.)?(nexabroad\.com|onrender\.com|hostingersite\.com)$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

from portal_auth import build_auth_router
from portal_api import build_portal_router
from billing_razorpay import build_billing_router
from ad_watchdog import build_ad_watchdog_router

auth_router, get_current_client = build_auth_router(
    engine=engine,
    Base=Base,
    get_db=get_db,
    ClientModel=ClientModel,
    SpecialistModel=SpecialistModel,
    is_sqlite=DATABASE_URL.startswith("sqlite"),
)
portal_router = build_portal_router(
    get_db=get_db,
    get_current_client=get_current_client,
    ClientModel=ClientModel,
    SpecialistModel=SpecialistModel,
    KnowledgeItemModel=KnowledgeItemModel,
    LeadModel=LeadModel,
    ChatEventModel=ChatEventModel,
    is_default_client_fn=lambda c: getattr(c, "widget_key", None) == DEFAULT_WIDGET_KEY,
)
billing_router = build_billing_router(
    engine=engine,
    Base=Base,
    get_db=get_db,
    get_current_client=get_current_client,
    ClientModel=ClientModel,
    SpecialistModel=SpecialistModel,
    is_default_client_fn=lambda c: getattr(c, "widget_key", None) == DEFAULT_WIDGET_KEY,
)
ad_router = build_ad_watchdog_router(
    get_db=get_db,
    get_current_client=get_current_client,
    ClientModel=ClientModel,
    SpecialistModel=SpecialistModel,
    LeadModel=LeadModel,
    is_client_allowed_fn=is_client_allowed,
    is_default_client_fn=lambda c: getattr(c, "widget_key", None) == DEFAULT_WIDGET_KEY,
)
app.include_router(auth_router)
app.include_router(portal_router)
app.include_router(billing_router)
app.include_router(ad_router)

class ChatMessage(BaseModel):
    role: str
    content: Optional[str] = None
    name: Optional[str] = None
    tool_call_id: Optional[str] = None

class ChatRequest(BaseModel):
    message: str
    history: List[ChatMessage] = []
    widget_key: Optional[str] = DEFAULT_WIDGET_KEY

class ChatResponse(BaseModel):
    reply: str
    lead_captured: bool = False
    meeting_booked: bool = False


@app.get("/api/widget-config/{widget_key}")
def get_widget_config(widget_key: str, db: Session = Depends(get_db)):
    """Returns dynamic widget branding & active status for the embedded widget.js."""
    tenant = resolve_client(db, widget_key)
    if not tenant:
        return {"active": False, "reason": "not_found"}

    if not is_client_allowed(db, tenant):
        return {"active": False, "reason": "subscription_inactive"}

    return {
        "active": True,
        "widget_key": tenant.widget_key,
        "slug": tenant.slug,
        "name": tenant.name,
        "brand_title": tenant.brand_title or f"{tenant.name} Helpdesk",
        "brand_subtitle": tenant.brand_subtitle or "24/7 AI Assistant",
        "primary_color": tenant.primary_color or "#1A2B4C",
        "accent_color": tenant.accent_color or "#00A896",
        "welcome_message": tenant.welcome_message or f"Hello! Welcome to {tenant.name}. How can I help you today?",
        "white_label": bool(tenant.white_label),
    }

@app.get("/health")
def health_check(db: Session = Depends(get_db)):
    try:
        db.execute(sqlalchemy.text("SELECT 1"))
        db_status = "connected"
    except Exception:
        db_status = "degraded"
    return {"status": "ok", "database": db_status}


def _detect_audience_type(message: str, history: List[ChatMessage]) -> str:
    """Lightweight heuristic to tag organization segment for weekly KPI tracking."""
    combined = " ".join([m.content or "" for m in history] + [message or ""]).lower()
    if any(k in combined for k in ("real estate", "property", "broker", "builder", "apartment", "plot", "site visit")):
        return "real_estate"
    if any(k in combined for k in ("clinic", "hospital", "doctor", "health", "healthcare", "dental", "patient", "diagnostic")):
        return "healthcare"
    if any(k in combined for k in ("ngo", "non-profit", "nonprofit", "charity", "foundation", "donor", "volunteer")):
        return "ngo"
    if any(k in combined for k in ("k-12", "k12", "school", "principal", "teacher", "classroom", "cefr", "tkt")):
        return "k12_school"
    if any(k in combined for k in ("consultan", "agency", "counsellor", "counselor", "sop", "visa", "overseas", "study-abroad", "study abroad")):
        return "consultancy"
    if any(k in combined for k in ("business", "company", "organization", "organisation", "helpdesk", "ai agent", "saas", "starter", "white-label", "activation")):
        return "general_b2b"
    if any(k in combined for k in ("i am a student", "my visa", "my sop", "looking for admission for myself")):
        return "consumer"
    return "unknown"


def _record_chat_event(
    db: Session,
    client_id: Optional[int],
    audience_type: str,
    visitor_page: Optional[str],
    lead_captured: bool,
    meeting_booked: bool,
    reply_text: str,
    user_message: str,
) -> None:
    """Persists lightweight chat telemetry for the 4 weekly KPIs without blocking chat response."""
    try:
        lower_reply = (reply_text or "").lower()
        fallback_triggered = any(
            phrase in lower_reply
            for phrase in ("team follow up", "have our team", "check with the team", "not covered")
        )
        cleaned_preview = VISITOR_PAGE_PATTERN.sub("", user_message or "").strip()[:250]
        event = ChatEventModel(
            client_id=client_id,
            audience_type=audience_type,
            visitor_page=visitor_page[:250] if visitor_page else None,
            lead_captured=lead_captured,
            meeting_booked=meeting_booked,
            fallback_triggered=fallback_triggered,
            user_message_preview=cleaned_preview,
            created_at=datetime.now(timezone.utc),
        )
        db.add(event)
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.warning(f"Failed to record chat analytics event: {exc}")


@app.get("/api/kpis")
def get_weekly_kpis(days: int = 7, widget_key: Optional[str] = None, db: Session = Depends(get_db)):
    """Returns weekly Nexa performance KPIs from PostgreSQL (optionally filtered by widget_key)."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    event_query = db.query(ChatEventModel).filter(ChatEventModel.created_at >= since)
    lead_query = db.query(LeadModel).filter(LeadModel.created_at >= since)

    if widget_key:
        tenant = resolve_client(db, widget_key)
        if not tenant:
            raise HTTPException(status_code=404, detail="Widget client not found.")
        event_query = event_query.filter(ChatEventModel.client_id == tenant.id)
        lead_query = lead_query.filter(LeadModel.client_id == tenant.id)

    events = event_query.all()
    total_turns = len(events)
    qualified_turns = sum(
        1
        for e in events
        if e.audience_type in ("real_estate", "healthcare", "ngo", "k12_school", "consultancy", "general_b2b")
    )
    leads_captured_count = lead_query.count()
    meetings_booked_count = sum(1 for e in events if e.meeting_booked)
    fallback_count = sum(1 for e in events if e.fallback_triggered)

    return {
        "window_days": days,
        "total_chat_turns": total_turns,
        "b2b_qualified_turns": qualified_turns,
        "b2b_qualification_rate_pct": round((qualified_turns / total_turns) * 100, 1) if total_turns else 0.0,
        "leads_captured": leads_captured_count,
        "meetings_booked": meetings_booked_count,
        "slot_to_meeting_conversion_pct": round((meetings_booked_count / leads_captured_count) * 100, 1) if leads_captured_count else 0.0,
        "kb_fallbacks": fallback_count,
        "fallback_rate_pct": round((fallback_count / total_turns) * 100, 1) if total_turns else 0.0,
    }


@app.post("/api/chat", response_model=ChatResponse)
async def chat_endpoint(
    request: ChatRequest,
    http_request: FastAPIRequest,
    db: Session = Depends(get_db),
):
    if not OPENAI_API_KEY:
        raise HTTPException(status_code=500, detail="OPENAI_API_KEY is not configured.")

    tenant = resolve_client(db, request.widget_key)
    if not tenant:
        raise HTTPException(status_code=404, detail="Invalid widget_key.")
    if not is_client_allowed(db, tenant):
        raise HTTPException(status_code=403, detail="Subscription inactive or 14-day trial expired.")
    if not is_origin_allowed(tenant, http_request):
        raise HTTPException(status_code=403, detail="Origin domain not authorized for this widget_key.")

    active_specialists = (
        db.query(SpecialistModel)
        .filter(SpecialistModel.client_id == tenant.id, SpecialistModel.is_active.is_(True))
        .all()
    )
    multi_specialist = len(active_specialists) > 1

    visitor_page = extract_visitor_page(request.message)
    if visitor_page:
        logger.info(f"Chat initiated/continued from page: {visitor_page} (tenant={tenant.widget_key})")

    # Dynamically inject latest tenant knowledge base, specialists, & current IST time into system prompt
    current_system_prompt = build_system_prompt(db, tenant)
    messages: List[Dict[str, Any]] = [{"role": "system", "content": current_system_prompt}]
    for msg in request.history:
        messages.append(msg.model_dump(exclude_none=True))
    messages.append({"role": "user", "content": request.message})

    lead_captured = False
    meeting_booked = False

    # Deterministically log B2B Express Activation modal payloads & preserve context across turns
    activation_data = parse_express_activation(request.message)
    is_new_activation = activation_data is not None
    if not activation_data:
        for past_msg in reversed(request.history):
            if past_msg.role == "user" and past_msg.content:
                prior_activation = parse_express_activation(past_msg.content)
                if prior_activation:
                    activation_data = prior_activation
                    break

    if activation_data:
        contact_val = (
            activation_data.get("contact")
            or activation_data.get("email")
            or activation_data.get("phone")
            or ""
        ).strip()
        name_val = (activation_data.get("name") or "").strip()
        org_val = (
            activation_data.get("organisation")
            or activation_data.get("organization")
            or activation_data.get("institution")
            or activation_data.get("company")
            or ""
        ).strip()
        plan_val = activation_data.get("plan", "Standard Plan")
        website_val = activation_data.get("website")
        interest_summary = f"Express Activation | Plan: {plan_val}"
        if website_val:
            interest_summary += f" | Website: {website_val}"

        if is_new_activation and contact_val:
            activation_lead = {
                "full_name": name_val or None,
                "work_email": contact_val,
                "institution_name": org_val or None,
                "interest_area": interest_summary,
                "ai_summary": f"Submitted Express Activation for {plan_val}",
                "plan": plan_val,
                "website": website_val,
                "visitor_page": visitor_page,
                "source": "express_activation",
                "is_high_value": True,
            }
            await save_lead(activation_lead, db, client_id=tenant.id, crm_webhook_url=tenant.crm_webhook_url)
            lead_captured = True
            logger.info(f"Express Activation lead logged: {org_val} ({plan_val})")

        has_email = "@" in contact_val
        if is_new_activation:
            contact_instruction = (
                f"Email is already provided (`{contact_val}`)."
                if has_email
                else f"Phone/WhatsApp is `{contact_val}` (no email yet—only ask for an email when finalizing Google Meet if needed)."
            )
            messages.append({
                "role": "system",
                "content": (
                    f"Express Activation lead ALREADY saved in PostgreSQL & CRM: "
                    f"Name=`{name_val or 'Visitor'}`, Organisation=`{org_val or 'Organisation'}`, "
                    f"Plan=`{plan_val}`. {contact_instruction} "
                    "Do NOT call capture_lead again and NEVER re-ask for Name, Organisation, or Email if already given. "
                    "Warmly confirm their 24-hour onboarding queue, call check_calendar_availability now, "
                    "and present up to 3 clickable slots as [Slot Label](send:Book Slot Label)."
                ),
            })
        else:
            # Turn 2+: preserve extracted form details so book_meeting never re-asks
            contact_instruction = (
                f"Use email=`{contact_val}` directly in book_meeting—NEVER ask for Name, Email, or Organisation again."
                if has_email
                else f"Phone/WhatsApp is `{contact_val}`; if booking a calendar invite now and no email was given in chat yet, ask ONLY for the email to send the Google Meet invite to (never re-ask Name or Organisation)."
            )
            messages.append({
                "role": "system",
                "content": (
                    f"Prior Express Activation context from this session: "
                    f"name=`{name_val or 'Client'}`, organisation=`{org_val}`, plan=`{plan_val}`. "
                    f"{contact_instruction}"
                ),
            })

    try:
        # First call with tools enabled
        response = await client.chat.completions.create(
            model="gpt-4o-mini",
            messages=messages,
            tools=TOOLS,
            tool_choice="auto",
            temperature=0.3
        )

        assistant_message = response.choices[0].message

        # Process function calling
        if assistant_message.tool_calls:
            messages.append(assistant_message.model_dump())

            for tool_call in assistant_message.tool_calls:
                fn_name = tool_call.function.name
                fn_args = json.loads(tool_call.function.arguments or "{}")

                if fn_name == "capture_lead":
                    await save_lead(fn_args, db, client_id=tenant.id, crm_webhook_url=tenant.crm_webhook_url)
                    lead_captured = True
                    result_payload = {"status": "success", "message": "Lead saved successfully."}

                elif fn_name == "check_calendar_availability":
                    days = fn_args.get("days_ahead", 3)
                    spec = resolve_specialist(db, tenant, fn_args.get("specialist_name"))
                    result_payload = check_calendar_availability_sync(
                        days_ahead=days,
                        tenant=tenant,
                        specialist=spec,
                        show_specialist_in_slot=multi_specialist,
                    )

                elif fn_name == "book_meeting":
                    name = fn_args.get("name", "Client")
                    email = fn_args.get("email")
                    start_time = fn_args.get("start_time_iso") or fn_args.get("start_time")
                    spec = resolve_specialist(db, tenant, fn_args.get("specialist_name"))
                    ai_summary = fn_args.get("ai_summary")
                    result_payload = book_meeting_sync(
                        name=name,
                        email=email,
                        start_time_iso=start_time,
                        tenant=tenant,
                        specialist=spec,
                        ai_summary=ai_summary,
                    )
                    if result_payload.get("status") == "success":
                        meeting_booked = True
                        update_lead_after_booking(db, tenant, name, email, result_payload, ai_summary=ai_summary)
                        result_payload.pop("start_dt_utc", None)
                else:
                    result_payload = {"status": "error", "message": f"Unknown tool: {fn_name}"}

                messages.append({
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "name": fn_name,
                    "content": json.dumps(result_payload)
                })

            # Follow-up turn to get natural language reply with tool outputs injected
            followup = await client.chat.completions.create(
                model="gpt-4o-mini",
                messages=messages,
                temperature=0.3
            )
            final_reply = followup.choices[0].message.content
        else:
            final_reply = assistant_message.content

        audience_type = _detect_audience_type(request.message, request.history)
        _record_chat_event(
            db=db,
            client_id=tenant.id,
            audience_type=audience_type,
            visitor_page=visitor_page,
            lead_captured=lead_captured,
            meeting_booked=meeting_booked,
            reply_text=final_reply or "",
            user_message=request.message,
        )

        return ChatResponse(
            reply=final_reply or "",
            lead_captured=lead_captured,
            meeting_booked=meeting_booked
        )

    except Exception as e:
        logger.exception("Error processing chat message")
        raise HTTPException(status_code=500, detail=f"LLM interaction failed: {str(e)}")


BASE_DIR = os.path.dirname(os.path.abspath(__file__))


@app.get("/app", response_class=HTMLResponse)
def serve_portal_app():
    """Serves the Customer & Owner SaaS Dashboard UI."""
    portal_path = os.path.join(BASE_DIR, "portal.html")
    if not os.path.exists(portal_path):
        raise HTTPException(status_code=404, detail="Portal UI not found.")
    return FileResponse(portal_path, media_type="text/html; charset=utf-8")


@app.get("/subscribe", response_class=HTMLResponse)
def serve_public_subscribe():
    """Serves the public 14-day trial & Razorpay autopay checkout page."""
    sub_path = os.path.join(BASE_DIR, "subscribe.html")
    if not os.path.exists(sub_path):
        raise HTTPException(status_code=404, detail="Subscribe page not found.")
    return FileResponse(sub_path, media_type="text/html; charset=utf-8")


@app.get("/widget.js")
def serve_widget_js():
    """Serves the embeddable Nexa AI chat widget JavaScript."""
    js_path = os.path.join(BASE_DIR, "widget.js")
    if not os.path.exists(js_path):
        raise HTTPException(status_code=404, detail="widget.js not found.")
    return FileResponse(js_path, media_type="application/javascript; charset=utf-8")


@app.get("/widget.css")
def serve_widget_css():
    """Serves the embeddable Nexa AI chat widget stylesheet."""
    css_path = os.path.join(BASE_DIR, "widget.css")
    if not os.path.exists(css_path):
        raise HTTPException(status_code=404, detail="widget.css not found.")
    return FileResponse(css_path, media_type="text/css; charset=utf-8")


@app.get("/c/{slug}", response_class=HTMLResponse)
def serve_standalone_chat(slug: str, db: Session = Depends(get_db)):
    """Standalone mobile-friendly chat page for paid ads, WhatsApp links, and QR codes."""
    tenant = db.query(ClientModel).filter(ClientModel.slug == slug).first()
    if not tenant:
        return HTMLResponse(
            content="<html><body style='font-family:sans-serif;padding:40px;text-align:center;'>"
                    "<h2>Assistant Not Found</h2><p>This chat link is invalid or no longer active.</p></body></html>",
            status_code=404,
        )

    if not is_client_allowed(db, tenant):
        return HTMLResponse(
            content="<html><body style='font-family:sans-serif;padding:40px;text-align:center;'>"
                    "<h2>Assistant Temporarily Unavailable</h2>"
                    "<p>This workspace subscription or trial is currently inactive.</p></body></html>",
            status_code=403,
        )

    safe_name = html.escape(tenant.name or "Nexa AI Helpdesk")
    safe_title = html.escape(tenant.brand_title or f"{tenant.name} Helpdesk")
    safe_subtitle = html.escape(tenant.brand_subtitle or "24/7 AI Assistant")
    safe_key = html.escape(tenant.widget_key, quote=True)
    primary = html.escape(tenant.primary_color or "#1A2B4C", quote=True)
    accent = html.escape(tenant.accent_color or "#00A896", quote=True)

    page_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_title} — Live Assistant</title>
  <link rel="stylesheet" href="/widget.css" />
  <style>
    body {{
      margin: 0;
      min-height: 100vh;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: linear-gradient(145deg, {primary} 0%, #0F172A 100%);
      color: #F8FAFC;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 24px;
    }}
    .hero-card {{
      max-width: 520px;
      width: 100%;
      background: rgba(255, 255, 255, 0.08);
      border: 1px solid rgba(255, 255, 255, 0.16);
      border-radius: 16px;
      padding: 28px;
      backdrop-filter: blur(8px);
    }}
    .pill {{
      display: inline-block;
      padding: 4px 10px;
      border-radius: 999px;
      background: {accent};
      color: #fff;
      font-size: 12px;
      font-weight: 600;
      margin-bottom: 12px;
    }}
    h1 {{ margin: 0 0 8px; font-size: 24px; }}
    p {{ margin: 0 0 18px; color: #CBD5E1; line-height: 1.5; }}
    .open-btn {{
      background: {accent};
      color: #fff;
      border: none;
      border-radius: 8px;
      padding: 12px 18px;
      font-size: 14px;
      font-weight: 600;
      cursor: pointer;
    }}
  </style>
</head>
<body>
  <div class="hero-card">
    <span class="pill">24/7 Live Desk</span>
    <h1>{safe_title}</h1>
    <p>{safe_subtitle} for <strong>{safe_name}</strong>. Ask questions or book a consultation slot instantly.</p>
    <button class="open-btn" type="button" onclick="var t=document.getElementById('nexa-chat-trigger'); if(t) t.click();">Start Chat Now</button>
  </div>
  <script src="/widget.js" data-widget-key="{safe_key}" data-api-base="" defer></script>
  <script>
    window.addEventListener('load', function () {{
      setTimeout(function () {{
        var trigger = document.getElementById('nexa-chat-trigger');
        var container = document.getElementById('nexa-chat-container');
        if (trigger && container && !container.classList.contains('active')) {{
          trigger.click();
        }}
      }}, 350);
    }});
  </script>
</body>
</html>"""
    return HTMLResponse(content=page_html)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
