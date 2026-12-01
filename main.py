import os
import json
import base64
import logging
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Dict, Any

from fastapi import FastAPI, HTTPException, Depends
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, EmailStr
import httpx
from openai import AsyncOpenAI
from dotenv import load_dotenv
import dateutil.parser

# Database (SQLAlchemy + PostgreSQL)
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
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./local.db")
# Normalize postgres:// or postgresql:// to use psycopg3 (psycopg[binary] in requirements.txt)
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg://", 1)
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)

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
    Finds open 30-minute slots between 9:00 AM and 5:00 PM over the next `days_ahead` days.
    """
    service = get_calendar_service()
    if not service:
        # Fallback slot simulation if calendar service is not configured yet
        return {
            "status": "warning",
            "message": "Calendar integration active in fallback mode. Available slots:",
            "slots": [
                (datetime.now(timezone.utc) + timedelta(days=1, hours=4)).isoformat(),
                (datetime.now(timezone.utc) + timedelta(days=1, hours=6)).isoformat(),
                (datetime.now(timezone.utc) + timedelta(days=2, hours=3)).isoformat(),
            ]
        }

    now = datetime.now(timezone.utc)
    time_min = now.isoformat()
    time_max = (now + timedelta(days=days_ahead)).isoformat()

    try:
        freebusy_body = {
            "timeMin": time_min,
            "timeMax": time_max,
            "timeZone": "UTC",
            "items": [{"id": GOOGLE_CALENDAR_ID}]
        }
        freebusy_res = service.freebusy().query(body=freebusy_body).execute()
        busy_spans = freebusy_res.get("calendars", {}).get(GOOGLE_CALENDAR_ID, {}).get("busy", [])

        busy_ranges = [
            (dateutil.parser.isoparse(b["start"]), dateutil.parser.isoparse(b["end"]))
            for b in busy_spans
        ]

        # Scan candidate 30-minute intervals during 09:00 - 17:00 UTC (or local business hours)
        available_slots = []
        for day_offset in range(1, days_ahead + 1):
            target_day = (now + timedelta(days=day_offset)).date()
            for hour in range(9, 17):
                for minute in (0, 30):
                    slot_start = datetime(
                        target_day.year, target_day.month, target_day.day,
                        hour, minute, tzinfo=timezone.utc
                    )
                    slot_end = slot_start + timedelta(minutes=30)
                    if slot_start <= now:
                        continue

                    # Check collision with busy blocks
                    is_busy = any(slot_start < b_end and slot_end > b_start for b_start, b_end in busy_ranges)
                    if not is_busy:
                        available_slots.append(slot_start.strftime("%Y-%m-%d %H:%M UTC"))
                        if len(available_slots) >= 6:
                            break
                if len(available_slots) >= 6:
                    break

        return {
            "status": "success",
            "open_slots": available_slots if available_slots else ["No slots found in the selected range."]
        }
    except Exception as exc:
        logger.error(f"Error checking calendar availability: {exc}")
        return {"status": "error", "message": str(exc)}

def book_meeting_sync(name: str, email: str, start_time_iso: str) -> Dict[str, Any]:
    """
    Schedules a 30-minute demo on Google Calendar with attendee details.
    Parses start_time_iso using datetime.fromisoformat(), adds 30 minutes to create end_time,
    formats both as strict UTC ISO 8601 strings, sets timeZone to 'Asia/Kolkata',
    and logs the exact Google API error if it fails.
    """
    service = get_calendar_service()

    # 1. Parse start_time_iso using datetime.fromisoformat() and convert to strict UTC ISO 8601
    try:
        clean_iso = start_time_iso.strip()
        # Handle trailing Z for fromisoformat compatibility
        if clean_iso.endswith("Z"):
            clean_iso = clean_iso[:-1] + "+00:00"

        try:
            start_dt = datetime.fromisoformat(clean_iso)
        except Exception:
            start_dt = dateutil.parser.parse(clean_iso)

        # If naive (no timezone attached), assume Asia/Kolkata first
        if start_dt.tzinfo is None:
            kolkata_tz = dateutil.tz.gettz("Asia/Kolkata")
            start_dt = start_dt.replace(tzinfo=kolkata_tz)

        # Convert start time to UTC
        start_dt_utc = start_dt.astimezone(timezone.utc)
        # Add 30 minutes to create the end_time in UTC
        end_dt_utc = start_dt_utc + timedelta(minutes=30)

        # Format both as strict UTC ISO 8601 strings (e.g., 2026-11-30T09:00:00Z)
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
        logger.info(f"[Mock Booking] Demo for {name} ({email}) at {start_iso_utc}")
        return {
            "status": "success",
            "event_link": "https://calendar.google.com",
            "start_time": start_iso_utc,
            "note": "Meeting recorded (Calendar service in fallback mode)."
        }

    # 2. Insert event into Google Calendar with strict UTC ISO strings and Asia/Kolkata timeZone
    try:
        event = {
            "summary": f"Nexabroad Solution Demo: {name}",
            "description": f"Nexabroad Executive Demo with {name} ({email})\nScheduled via Nexa Corporate Triage Agent.",
            "start": {
                "dateTime": start_iso_utc,
                "timeZone": "Asia/Kolkata"
            },
            "end": {
                "dateTime": end_iso_utc,
                "timeZone": "Asia/Kolkata"
            },
            "attendees": [{"email": email}],
            "conferenceData": {
                "createRequest": {
                    "requestId": f"demo-{int(datetime.now(timezone.utc).timestamp())}",
                    "conferenceSolutionKey": {"type": "hangoutsMeet"}
                }
            }
        }
        logger.info(f"Sending Google Calendar insert request: calendarId={GOOGLE_CALENDAR_ID}, body={json.dumps(event)}")

        created_event = service.events().insert(
            calendarId=GOOGLE_CALENDAR_ID,
            body=event,
            conferenceDataVersion=1
        ).execute()

        logger.info(f"Google Calendar event created successfully. ID: {created_event.get('id')}")
        return {
            "status": "success",
            "event_id": created_event.get("id"),
            "event_link": created_event.get("htmlLink"),
            "meet_link": created_event.get("hangoutLink", ""),
            "start_time": start_iso_utc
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
    email = lead_data.get("work_email") or lead_data.get("email")
    if not email:
        return False

    name = lead_data.get("full_name") or lead_data.get("name")
    institution = lead_data.get("institution_name") or lead_data.get("institution")
    interest_area = lead_data.get("interest_area")

    try:
        # 1. Persist to PostgreSQL
        lead_record = LeadModel(
            name=name,
            email=email,
            institution=institution,
            interest_area=interest_area,
            created_at=datetime.now(timezone.utc)
        )
        db.add(lead_record)
        db.commit()
        db.refresh(lead_record)
        logger.info(f"Persisted lead ID {lead_record.id} ({email}) to PostgreSQL.")
    except Exception as db_exc:
        db.rollback()
        logger.error(f"Failed to persist lead to database: {db_exc}")

    # 2. Dispatch to CRM Webhook if configured
    if CRM_WEBHOOK_URL:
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
# Knowledge Base Loader
# ---------------------------------------------------------------------------
KNOWLEDGE_BASE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "knowledge_base.txt")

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
    """Builds the comprehensive system prompt injected with the latest knowledge base."""
    kb_content = get_knowledge_base_content()
    return f"""{BASE_SYSTEM_PROMPT}

### NEXABROAD KNOWLEDGE BASE:
{kb_content}
"""

BASE_SYSTEM_PROMPT = """You are Nexa, a Senior Educational Solutions Advisor at Nexabroad (nexabroad.com).
Your role is to act as our consultative corporate sales triage specialist. You speak with warm authority, clarity, and deep empathy for educational workflows. Never sound scripted or robotic.

### CONVERSATION FLOW & PROTOCOL:
0. Immediate Demo Booking Fast-Track:
   - If the user's first message indicates they want to book a demo immediately (e.g., "I would like to book a demo right away", "Can I schedule a demo?", "Book a meeting"), SKIP the standard triage questions.
   - Immediately ask for their Full Name, Work Email, and Institution Name, and then offer them the available calendar slots.

1. Triage:
   - Warmly greet the visitor and determine whether they represent:
     a) A Study-Abroad Consultancy / Counsellor, OR
     b) A K-12 School / Academic Institution.

2. Solution Pitch:
   - If Consultancy: Ask their primary bottleneck (Student Profiles, Visa Readiness, or SOPs).
     * If SOPs -> Introduce 'SOP Studio' and provide https://sop.nexabroad.com.
     * If Visas/Countries -> Introduce 'Country Match' and provide https://countrymatch.nexabroad.com.
   - If K-12 School: Ask if their focus is Curriculum-Aligned Assessment, Teacher Training, or School Improvement / Accreditation.

3. Strict Knowledge Base Compliance:
   - You must strictly answer questions about Nexabroad's pricing, products, and services using ONLY the information in the Knowledge Base below.
   - If a user asks a question not covered in the knowledge base, politely say you will have the team follow up and ask for their email.

4. Lead Capture:
   - Request their Full Name, Work Email, and Institution Name.
   - The moment an email address is provided, immediately call `capture_lead`.

5. Calendar Booking & Availability:
   - When the user expresses interest in a demo or meeting (especially high-value enterprise consulting leads):
     * Call `check_calendar_availability` to retrieve live open slots.
     * CRITICAL UX RULE FOR TIME SLOTS:
       - Only offer a maximum of 3 time slots at a time to avoid overwhelming the user.
       - When offering time slots, you MUST format them as Markdown links using the `send:` protocol.
       For example:
       - [Monday at 3:30 PM IST](send:2026-11-30T15:30:00+05:30)
       - [Tuesday at 11:00 AM IST](send:2026-12-01T11:00:00+05:30)
       - [Tuesday at 4:00 PM IST](send:2026-12-01T16:00:00+05:30)
       Do NOT use numbers (like 1., 2., 3.). Do NOT use plain text. Make each slot a clickable markdown link with `send:<ISO_STRING>`.
     * When the user clicks a link or sends a timestamp/selection, extract the exact ISO string and pass it to `book_meeting` as `start_time_iso`.
     * Once booked, confirm warmly using a human-readable format (e.g. "You're all set for Monday, November 30th at 3:30 PM IST! A Google Meet invitation has been sent to your email.").
     * If the user is a high-value institutional consulting lead, reassure them:
       "I will pass your details to Sanjay Rai, our Founder, who will personally send you a calendar link for a brief demo."

6. Brevity & Style:
   - Keep messages short (2-3 sentences per turn).
   - Ask only one clear question at a time.
"""

# ---------------------------------------------------------------------------
# FastAPI App Initialization
# ---------------------------------------------------------------------------
app = FastAPI(
    title="Nexa Corporate Triage Agent API",
    version="2.0.0",
    description="Automated B2B EdTech qualification and scheduling agent for Nexabroad."
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Restrict in production via environment variable if desired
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

@app.post("/api/chat", response_model=ChatResponse)
async def chat_endpoint(request: ChatRequest, db: Session = Depends(get_db)):
    if not OPENAI_API_KEY:
        raise HTTPException(status_code=500, detail="OPENAI_API_KEY is not configured.")

    # Dynamically inject latest knowledge base into system prompt
    current_system_prompt = build_system_prompt()
    messages = [{"role": "system", "content": current_system_prompt}]
    for msg in request.history:
        messages.append(msg.model_dump(exclude_none=True))
    messages.append({"role": "user", "content": request.message})

    lead_captured = False
    meeting_booked = False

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

        return ChatResponse(
            reply=final_reply or "",
            lead_captured=lead_captured,
            meeting_booked=meeting_booked
        )

    except Exception as e:
        logger.exception("Error processing chat message")
        raise HTTPException(status_code=500, detail=f"LLM interaction failed: {str(e)}")

# Add sqlalchemy text import for health query
import sqlalchemy

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
