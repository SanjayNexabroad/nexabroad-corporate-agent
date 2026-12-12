import os
import re
import json
import base64
import logging
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Dict, Any

from fastapi import FastAPI, HTTPException, Depends
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import httpx
from openai import AsyncOpenAI
from dotenv import load_dotenv
import dateutil.parser
import dateutil.tz

# Database (SQLAlchemy + PostgreSQL)
import sqlalchemy
from sqlalchemy import create_engine, Column, Integer, String, Boolean, DateTime, Text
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

class LeadModel(Base):
    __tablename__ = "leads"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=True)
    email = Column(String(255), nullable=False, index=True)
    institution = Column(String(255), nullable=True)
    interest_area = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


class ChatEventModel(Base):
    __tablename__ = "chat_events"

    id = Column(Integer, primary_key=True, index=True)
    audience_type = Column(String(50), default="unknown", nullable=False)
    visitor_page = Column(String(255), nullable=True)
    lead_captured = Column(Boolean, default=False, nullable=False)
    meeting_booked = Column(Boolean, default=False, nullable=False)
    fallback_triggered = Column(Boolean, default=False, nullable=False)
    user_message_preview = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


# Create tables on startup
Base.metadata.create_all(bind=engine)

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# ---------------------------------------------------------------------------
# Google Calendar Service Helper
# ---------------------------------------------------------------------------
SCOPES = ["https://www.googleapis.com/auth/calendar"]
IST_TZ = dateutil.tz.gettz("Asia/Kolkata")


def _format_slot_entry(slot_dt_ist: datetime) -> Dict[str, str]:
    """Formats an IST datetime into label, send_markdown, and strict ISO string."""
    label = slot_dt_ist.strftime("%A, %b %d at %I:%M %p IST").replace(" 0", " ")
    return {
        "label": label,
        "send_markdown": f"[{label}](send:Book {label})",
        "iso": slot_dt_ist.isoformat(),
    }


def get_calendar_service():
    """
    Constructs an authenticated Google Calendar API client using
    GOOGLE_CREDENTIALS_JSON (OAuth2 User Credentials token JSON containing refresh_token).
    Supports either raw JSON string or base64-encoded string.
    """
    if not GOOGLE_CREDENTIALS_JSON:
        logger.warning("GOOGLE_CREDENTIALS_JSON not configured.")
        return None

    raw_token_str = GOOGLE_CREDENTIALS_JSON.strip()
    try:
        # Check if base64 encoded
        if not raw_token_str.startswith("{"):
            raw_token_str = base64.b64decode(raw_token_str).decode("utf-8")
        token_info = json.loads(raw_token_str)
    except Exception as e:
        logger.error(f"Failed to parse GOOGLE_CREDENTIALS_JSON: {e}")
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


def check_calendar_availability_sync(days_ahead: int = 3) -> Dict[str, Any]:
    """
    Finds open 30-minute slots between 10:00 AM and 6:00 PM IST over the next `days_ahead` days.
    Returns pre-formatted IST labels, send: markdown strings, and exact ISO 8601 timestamps.
    """
    now_ist = datetime.now(IST_TZ)
    service = get_calendar_service()
    if not service:
        logger.error("Google Calendar service unavailable in check_calendar_availability_sync.")
        return {
            "status": "error",
            "message": (
                "Live Google Calendar access is currently unavailable. Do NOT invent or show fake time slots. "
                "Confirm the lead's details are saved and let them know Sanjay Rai (sanjay@nexabroad.com) will send a calendar link shortly."
            ),
            "open_slots": [],
        }

    now_utc = now_ist.astimezone(timezone.utc)
    time_min = now_utc.isoformat()
    time_max = (now_utc + timedelta(days=days_ahead + 1)).isoformat()

    try:
        freebusy_body = {
            "timeMin": time_min,
            "timeMax": time_max,
            "timeZone": "Asia/Kolkata",
            "items": [{"id": GOOGLE_CALENDAR_ID}],
        }
        freebusy_res = service.freebusy().query(body=freebusy_body).execute()
        busy_spans = freebusy_res.get("calendars", {}).get(GOOGLE_CALENDAR_ID, {}).get("busy", [])

        busy_ranges = [
            (dateutil.parser.isoparse(b["start"]), dateutil.parser.isoparse(b["end"]))
            for b in busy_spans
        ]

        # Scan 30-minute intervals during 10:00 - 18:00 IST (skip Sundays); extend to 7 days if sparse
        scan_days = max(days_ahead, 7)
        available_slots = []
        for day_offset in range(0, scan_days + 1):
            target_day = (now_ist + timedelta(days=day_offset)).date()
            if target_day.weekday() == 6:
                continue
            for hour in range(10, 18):
                for minute in (0, 30):
                    slot_start_ist = datetime(
                        target_day.year, target_day.month, target_day.day,
                        hour, minute, tzinfo=IST_TZ
                    )
                    slot_end_ist = slot_start_ist + timedelta(minutes=30)
                    # Require at least 1 hour notice from current time
                    if slot_start_ist <= now_ist + timedelta(hours=1):
                        continue

                    is_busy = any(
                        slot_start_ist < b_end and slot_end_ist > b_start
                        for b_start, b_end in busy_ranges
                    )
                    if not is_busy:
                        available_slots.append(_format_slot_entry(slot_start_ist))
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
            "instruction": "Present at most 3 slots to the user using exact send_markdown format.",
            "open_slots": available_slots if available_slots else [],
        }
    except Exception as exc:
        logger.error(f"Error checking calendar availability: {exc}", exc_info=True)
        return {"status": "error", "message": str(exc)}


def book_meeting_sync(name: str, email: str, start_time_iso: str) -> Dict[str, Any]:
    """
    Schedules a 30-minute demo on Google Calendar with attendee details.
    Parses start_time_iso using datetime.fromisoformat() (with natural-language fallback),
    adds 30 minutes for end_time, formats both as strict UTC ISO 8601 strings,
    sets timeZone to 'Asia/Kolkata', and logs any Google API error.
    """
    service = get_calendar_service()

    # 1. Parse start_time_iso and compute strict UTC ISO 8601 strings
    try:
        clean_iso = re.sub(r"^book\s+", "", (start_time_iso or "").strip(), flags=re.IGNORECASE)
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
            f"Scheduling demo for {name} ({email}): "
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
                "Confirm their details are saved and state that Sanjay Rai (sanjay@nexabroad.com) will personally send a calendar link."
            ),
        }

    # 2. Insert event into Google Calendar with strict UTC ISO strings and Asia/Kolkata timeZone
    try:
        event: Dict[str, Any] = {
            "summary": f"Nexabroad Solution Demo: {name}",
            "description": f"Nexabroad Executive Demo with {name} ({email})\nScheduled via Nexa Corporate Triage Agent.",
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
        if email and "@" in email:
            event["attendees"] = [{"email": email.strip()}]

        logger.info(f"Sending Google Calendar insert request: calendarId={GOOGLE_CALENDAR_ID}, body={json.dumps(event)}")

        created_event = service.events().insert(
            calendarId=GOOGLE_CALENDAR_ID,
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
async def save_lead(lead_data: Dict[str, Any], db: Session) -> bool:
    email = (lead_data.get("work_email") or lead_data.get("email") or "").strip()
    if not email:
        return False

    name = lead_data.get("full_name") or lead_data.get("name")
    institution = lead_data.get("institution_name") or lead_data.get("institution")
    interest_area = lead_data.get("interest_area")

    is_duplicate_recent = False
    try:
        # 1. Deduplicate rapid repeat captures for the same contact within 10 minutes
        recent_cutoff = datetime.now(timezone.utc) - timedelta(minutes=10)
        existing = (
            db.query(LeadModel)
            .filter(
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
            if institution and not existing.institution:
                existing.institution = institution
            if interest_area and (not existing.interest_area or interest_area not in existing.interest_area):
                existing.interest_area = (
                    f"{existing.interest_area} | {interest_area}" if existing.interest_area else interest_area
                )
            db.commit()
            logger.info(f"Updated existing recent lead ID {existing.id} ({email}) in PostgreSQL.")
        else:
            lead_record = LeadModel(
                name=name,
                email=email,
                institution=institution,
                interest_area=interest_area,
                created_at=datetime.now(timezone.utc),
            )
            db.add(lead_record)
            db.commit()
            db.refresh(lead_record)
            logger.info(f"Persisted lead ID {lead_record.id} ({email}) to PostgreSQL.")
    except Exception as db_exc:
        db.rollback()
        logger.error(f"Failed to persist lead to database: {db_exc}")

    # 2. Dispatch to CRM Webhook if configured (skip redundant rapid duplicates)
    if CRM_WEBHOOK_URL and not is_duplicate_recent:
        try:
            async with httpx.AsyncClient(timeout=5.0) as http_client:
                await http_client.post(CRM_WEBHOOK_URL, json=lead_data)
                logger.info("Dispatched lead payload to CRM Webhook.")
        except Exception as webhook_exc:
            logger.error(f"Failed posting lead to CRM webhook: {webhook_exc}")

    return True

# ---------------------------------------------------------------------------
# OpenAI Tools Schema
# ---------------------------------------------------------------------------
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "capture_lead",
            "description": "Saves qualified lead information into the Nexabroad database and CRM.",
            "parameters": {
                "type": "object",
                "properties": {
                    "full_name": {"type": "string", "description": "Visitor's full name"},
                    "work_email": {"type": "string", "description": "Visitor's work email address"},
                    "institution_name": {"type": "string", "description": "Consultancy or School institution name"},
                    "interest_area": {"type": "string", "description": "Identified bottleneck or focus area (e.g. SOP Studio, Country Match, Teacher Training)"},
                    "is_high_value": {"type": "boolean", "description": "True if user requests full institutional consulting, multi-branch, or enterprise solution"}
                },
                "required": ["work_email"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "check_calendar_availability",
            "description": "Checks open 30-minute slots in the calendar over the next 3 business days for a demo.",
            "parameters": {
                "type": "object",
                "properties": {
                    "days_ahead": {
                        "type": "integer",
                        "description": "Number of days ahead to scan (default 3)",
                        "default": 3
                    }
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "book_meeting",
            "description": "Books a 30-minute demonstration meeting directly into Sanjay Rai's Google Calendar. When a user selects or confirms a time slot, pass the exact ISO 8601 string in start_time_iso.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Lead's full name"},
                    "email": {"type": "string", "description": "Lead's email address"},
                    "start_time_iso": {
                        "type": "string",
                        "description": "The exact ISO 8601 timestamp for the meeting start time (e.g., '2026-11-30T15:30:00+05:30' or '2026-11-30T10:00:00Z')."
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


def build_system_prompt() -> str:
    """Builds the comprehensive system prompt injected with current IST time and latest knowledge base."""
    kb_content = get_knowledge_base_content()
    now_ist = datetime.now(IST_TZ).strftime("%A, %B %d, %Y at %I:%M %p IST")
    return f"""{BASE_SYSTEM_PROMPT}

### CURRENT DATE & TIME:
{now_ist}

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

class ChatMessage(BaseModel):
    role: str
    content: Optional[str] = None
    name: Optional[str] = None
    tool_call_id: Optional[str] = None

class ChatRequest(BaseModel):
    message: str
    history: List[ChatMessage] = []

class ChatResponse(BaseModel):
    reply: str
    lead_captured: bool = False
    meeting_booked: bool = False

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
def get_weekly_kpis(days: int = 7, db: Session = Depends(get_db)):
    """Returns weekly Nexa performance KPIs from PostgreSQL."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    events = db.query(ChatEventModel).filter(ChatEventModel.created_at >= since).all()
    total_turns = len(events)
    qualified_turns = sum(
        1
        for e in events
        if e.audience_type in ("real_estate", "healthcare", "ngo", "k12_school", "consultancy", "general_b2b")
    )
    leads_captured_count = db.query(LeadModel).filter(LeadModel.created_at >= since).count()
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
async def chat_endpoint(request: ChatRequest, db: Session = Depends(get_db)):
    if not OPENAI_API_KEY:
        raise HTTPException(status_code=500, detail="OPENAI_API_KEY is not configured.")

    visitor_page = extract_visitor_page(request.message)
    if visitor_page:
        logger.info(f"Chat initiated/continued from page: {visitor_page}")

    # Dynamically inject latest knowledge base & current IST time into system prompt
    current_system_prompt = build_system_prompt()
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
                "plan": plan_val,
                "website": website_val,
                "visitor_page": visitor_page,
                "source": "b2b_express_activation_modal",
                "is_high_value": True,
            }
            await save_lead(activation_lead, db)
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
                    await save_lead(fn_args, db)
                    lead_captured = True
                    result_payload = {"status": "success", "message": "Lead saved successfully."}

                elif fn_name == "check_calendar_availability":
                    days = fn_args.get("days_ahead", 3)
                    result_payload = check_calendar_availability_sync(days_ahead=days)

                elif fn_name == "book_meeting":
                    name = fn_args.get("name", "Client")
                    email = fn_args.get("email")
                    start_time = fn_args.get("start_time_iso") or fn_args.get("start_time")
                    result_payload = book_meeting_sync(name=name, email=email, start_time_iso=start_time)
                    if result_payload.get("status") == "success":
                        meeting_booked = True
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

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
