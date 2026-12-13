import csv
import io
import ipaddress
import json
import os
import socket
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from docx import Document
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from pypdf import PdfReader
from sqlalchemy.orm import Session


VALID_LEAD_STATUSES = {
    "New",
    "Booked",
    "Follow-Up Needed",
    "Proposal Sent",
    "Won",
    "Lost",
}

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_KB_CONTENT_CHARS = 15000


def _utcnow_naive() -> datetime:
    """Return current UTC timestamp without tzinfo to match SQLAlchemy defaults."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _to_naive_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _iso_or_none(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return _to_naive_utc(dt).isoformat() + "Z"


def _parse_optional_iso(value: Optional[str], field_name: str) -> Optional[datetime]:
    if value is None or not str(value).strip():
        return None
    raw = str(value).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
        return _to_naive_utc(parsed)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid ISO datetime format for {field_name}.",
        )


def _safe_csv_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def _is_disallowed_ip(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _validate_public_url(raw_url: str) -> str:
    """Ensure URL uses http(s) and resolves only to public IP addresses."""
    url = (raw_url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(status_code=400, detail="Please provide a valid http or https URL.")

    host = parsed.hostname.lower().strip(".")
    if host in ("localhost", "ip6-localhost") or host.endswith((".local", ".internal", ".localhost")):
        raise HTTPException(status_code=400, detail="Local or internal URLs are not allowed.")

    # Direct IP literal check before DNS lookup
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if _is_disallowed_ip(host):
            raise HTTPException(status_code=400, detail="Private or loopback IP URLs are not allowed.")
        return url

    try:
        addr_info = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror:
        raise HTTPException(status_code=400, detail="Could not resolve target hostname.")

    resolved_ips = {info[4][0] for info in addr_info if info and len(info) >= 5 and info[4]}
    if not resolved_ips or any(_is_disallowed_ip(ip) for ip in resolved_ips):
        raise HTTPException(status_code=400, detail="Target hostname resolves to a restricted network address.")

    return url


def _fetch_public_url_html(start_url: str) -> tuple[str, str]:
    """Fetch HTML from a validated public URL, safely validating redirects."""
    current_url = _validate_public_url(start_url)
    headers = {"User-Agent": "NexabroadKBImporter/1.0 (+https://nexabroad.com)"}

    for _ in range(4):
        try:
            resp = httpx.get(current_url, headers=headers, timeout=12.0, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=400, detail=f"Failed to fetch URL: {exc}")

        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("location")
            if not location:
                raise HTTPException(status_code=400, detail="Redirect missing target location.")
            current_url = _validate_public_url(urljoin(current_url, location))
            continue

        if resp.status_code >= 400:
            raise HTTPException(status_code=400, detail=f"URL returned HTTP {resp.status_code}.")

        content_type = (resp.headers.get("content-type") or "").lower()
        if content_type and "text/" not in content_type and "html" not in content_type and "xml" not in content_type:
            raise HTTPException(status_code=400, detail="URL does not appear to be a readable web page.")

        return current_url, resp.text

    raise HTTPException(status_code=400, detail="Too many redirects while fetching URL.")


def _extract_html_title_and_text(html_text: str, fallback_url: str) -> tuple[str, str]:
    soup = BeautifulSoup(html_text or "", "html.parser")
    page_title = ""
    if soup.title and soup.title.string:
        page_title = " ".join(soup.title.string.split())

    for tag in soup(["script", "style", "noscript", "svg", "iframe"]):
        tag.decompose()

    lines = []
    for raw_line in soup.get_text(separator="\n").splitlines():
        cleaned = " ".join(raw_line.split())
        if len(cleaned) >= 2:
            lines.append(cleaned)

    combined = "\n".join(lines).strip()
    if len(combined) > MAX_KB_CONTENT_CHARS:
        combined = combined[:MAX_KB_CONTENT_CHARS].rstrip() + "\n[Truncated]"

    if not combined:
        raise HTTPException(status_code=400, detail="No readable text content found on that web page.")

    return (page_title or fallback_url)[:250], combined


def _extract_document_text(filename: str, raw_bytes: bytes) -> str:
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="File exceeds 5 MB maximum upload limit.")

    ext = os.path.splitext((filename or "").lower())[1]
    text = ""

    if ext in (".txt", ".md", ".csv"):
        text = raw_bytes.decode("utf-8", errors="replace").strip()
    elif ext == ".pdf":
        try:
            reader = PdfReader(io.BytesIO(raw_bytes))
            pages = [(page.extract_text() or "").strip() for page in reader.pages]
            text = "\n\n".join(p for p in pages if p).strip()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Could not parse PDF file: {exc}")
    elif ext == ".docx":
        try:
            doc = Document(io.BytesIO(raw_bytes))
            parts = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
            for table in doc.tables:
                for row in table.rows:
                    row_cells = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
                    if row_cells:
                        parts.append(" | ".join(row_cells))
            text = "\n".join(parts).strip()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Could not parse DOCX file: {exc}")
    else:
        raise HTTPException(
            status_code=400,
            detail="Unsupported file type. Upload .pdf, .docx, .txt, or .md files.",
        )

    if not text:
        raise HTTPException(status_code=400, detail="No readable text could be extracted from the file.")

    if len(text) > MAX_KB_CONTENT_CHARS:
        text = text[:MAX_KB_CONTENT_CHARS].rstrip() + "\n[Truncated]"
    return text


def _is_lead_overdue(lead: Any, now: datetime) -> bool:
    if lead.status in ("Won", "Lost"):
        return False
    created = _to_naive_utc(lead.created_at)
    followup = _to_naive_utc(lead.next_followup_at)
    if lead.status == "New" and created is not None and created <= (now - timedelta(hours=2)):
        return True
    if followup is not None and followup < now:
        return True
    return False


class LeadCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    email: Optional[str] = None
    phone: Optional[str] = None
    institution: Optional[str] = None
    interest_area: Optional[str] = None
    source: str = "Manual Entry"
    status: str = "New"
    assigned_specialist_id: Optional[int] = None
    notes: Optional[str] = None
    next_followup_at: Optional[str] = None


class LeadPatchRequest(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    institution: Optional[str] = None
    interest_area: Optional[str] = None
    status: Optional[str] = None
    assigned_specialist_id: Optional[int] = None
    clear_assigned_specialist: bool = False
    notes: Optional[str] = None
    meeting_time: Optional[str] = None
    meet_link: Optional[str] = None
    next_followup_at: Optional[str] = None
    clear_next_followup: bool = False


class FaqCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    content: str = Field(..., min_length=1, max_length=MAX_KB_CONTENT_CHARS)


class UrlImportRequest(BaseModel):
    url: str = Field(..., min_length=4, max_length=1000)
    title: Optional[str] = None


class KnowledgePatchRequest(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    is_active: Optional[bool] = None


class SpecialistUpsertRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    role: str = "Specialist"
    keywords: Optional[str] = None
    email: Optional[str] = None
    whatsapp: Optional[str] = None
    calendar_id: str = "primary"
    available_start_hour: int = Field(9, ge=0, le=23)
    available_end_hour: int = Field(18, ge=1, le=24)
    is_active: bool = True


class SpecialistPatchRequest(BaseModel):
    name: Optional[str] = None
    role: Optional[str] = None
    keywords: Optional[str] = None
    email: Optional[str] = None
    whatsapp: Optional[str] = None
    calendar_id: Optional[str] = None
    available_start_hour: Optional[int] = Field(None, ge=0, le=23)
    available_end_hour: Optional[int] = Field(None, ge=1, le=24)
    is_active: Optional[bool] = None


class SettingsPatchRequest(BaseModel):
    name: Optional[str] = None
    brand_title: Optional[str] = None
    brand_subtitle: Optional[str] = None
    primary_color: Optional[str] = None
    accent_color: Optional[str] = None
    welcome_message: Optional[str] = None
    custom_system_prompt: Optional[str] = None
    allowed_domains: Optional[str] = None
    crm_webhook_url: Optional[str] = None
    google_calendar_id: Optional[str] = None
    google_credentials_json: Optional[str] = None


def build_portal_router(
    get_db: Callable,
    get_current_client: Callable,
    ClientModel: Any,
    SpecialistModel: Any,
    KnowledgeItemModel: Any,
    LeadModel: Any,
    ChatEventModel: Any,
    is_default_client_fn: Callable[[Any], bool],
) -> APIRouter:
    """Create tenant-isolated /api/portal routes for the Nexa SaaS dashboard."""
    router = APIRouter(prefix="/api/portal", tags=["portal"])

    def _serialize_client_summary(client: Any) -> dict:
        now = _utcnow_naive()
        trial_end = _to_naive_utc(client.trial_ends_at)
        trial_days_left = None
        if trial_end is not None:
            seconds_left = (trial_end - now).total_seconds()
            trial_days_left = max(0, int((seconds_left + 86399) // 86400)) if seconds_left > 0 else 0

        return {
            "id": client.id,
            "name": client.name,
            "slug": client.slug,
            "widget_key": client.widget_key,
            "owner_email": client.owner_email,
            "plan_tier": client.plan_tier,
            "subscription_status": client.subscription_status,
            "trial_ends_at": _iso_or_none(client.trial_ends_at),
            "trial_days_left": trial_days_left,
            "next_billing_at": _iso_or_none(getattr(client, "next_billing_at", None)),
            "has_razorpay_subscription": bool(getattr(client, "razorpay_subscription_id", None)),
            "white_label": bool(client.white_label),
            "is_active": bool(client.is_active),
            "is_default_client": bool(is_default_client_fn(client)),
        }

    def _serialize_lead(lead: Any, specialist_names: dict[int, str], now: datetime) -> dict:
        return {
            "id": lead.id,
            "client_id": lead.client_id,
            "name": lead.name,
            "email": lead.email,
            "phone": lead.phone,
            "institution": lead.institution,
            "interest_area": lead.interest_area,
            "source": lead.source,
            "status": lead.status,
            "assigned_specialist_id": lead.assigned_specialist_id,
            "assigned_specialist_name": specialist_names.get(lead.assigned_specialist_id)
            if lead.assigned_specialist_id
            else None,
            "ai_summary": lead.ai_summary,
            "notes": lead.notes,
            "meeting_time": _iso_or_none(lead.meeting_time),
            "meet_link": lead.meet_link,
            "next_followup_at": _iso_or_none(lead.next_followup_at),
            "is_overdue": _is_lead_overdue(lead, now),
            "created_at": _iso_or_none(lead.created_at),
        }

    def _serialize_kb(item: Any) -> dict:
        return {
            "id": item.id,
            "client_id": item.client_id,
            "source_type": item.source_type,
            "title": item.title,
            "content": item.content,
            "source_url": item.source_url,
            "is_active": bool(item.is_active),
            "created_at": _iso_or_none(item.created_at),
            "updated_at": _iso_or_none(item.updated_at),
        }

    def _serialize_specialist(spec: Any) -> dict:
        return {
            "id": spec.id,
            "client_id": spec.client_id,
            "name": spec.name,
            "role": spec.role,
            "keywords": spec.keywords or "",
            "email": spec.email or "",
            "whatsapp": spec.whatsapp or "",
            "calendar_id": spec.calendar_id or "primary",
            "available_start_hour": spec.available_start_hour,
            "available_end_hour": spec.available_end_hour,
            "is_active": bool(spec.is_active),
            "has_google_credentials": bool(spec.google_credentials_json),
            "created_at": _iso_or_none(spec.created_at),
        }

    def _validate_specialist_ownership(spec_id: Optional[int], client_id: int, db: Session):
        if spec_id is None:
            return None
        spec = (
            db.query(SpecialistModel)
            .filter(SpecialistModel.id == spec_id, SpecialistModel.client_id == client_id)
            .first()
        )
        if not spec:
            raise HTTPException(status_code=400, detail="Assigned specialist not found in this workspace.")
        return spec

    def _specialist_name_map(client_id: int, db: Session) -> dict[int, str]:
        specs = db.query(SpecialistModel).filter(SpecialistModel.client_id == client_id).all()
        return {s.id: s.name for s in specs}

    @router.get("/overview")
    def portal_overview(
        current_client: Any = Depends(get_current_client),
        db: Session = Depends(get_db),
    ):
        now = _utcnow_naive()
        leads = db.query(LeadModel).filter(LeadModel.client_id == current_client.id).all()

        leads_captured = len(leads)
        auto_booked_demos = sum(
            1 for l in leads if l.status == "Booked" or l.meeting_time is not None
        )
        overdue_followups = sum(1 for l in leads if _is_lead_overdue(l, now))
        closed_won = sum(1 for l in leads if l.status == "Won")

        kb_count = (
            db.query(KnowledgeItemModel)
            .filter(KnowledgeItemModel.client_id == current_client.id, KnowledgeItemModel.is_active == True)
            .count()
        )
        specialist_count = (
            db.query(SpecialistModel)
            .filter(SpecialistModel.client_id == current_client.id, SpecialistModel.is_active == True)
            .count()
        )
        chats_count = db.query(ChatEventModel).filter(ChatEventModel.client_id == current_client.id).count()

        return {
            "client": _serialize_client_summary(current_client),
            "kpis": {
                "leads_captured": leads_captured,
                "auto_booked_demos": auto_booked_demos,
                "overdue_followups": overdue_followups,
                "closed_won": closed_won,
                "active_kb_items": kb_count,
                "active_specialists": specialist_count,
                "chat_events": chats_count,
            },
        }

    @router.get("/leads")
    def list_leads(
        status: Optional[str] = Query(None),
        specialist_id: Optional[int] = Query(None),
        search: Optional[str] = Query(None),
        overdue_only: bool = Query(False),
        current_client: Any = Depends(get_current_client),
        db: Session = Depends(get_db),
    ):
        now = _utcnow_naive()
        query = db.query(LeadModel).filter(LeadModel.client_id == current_client.id)
        if status and status in VALID_LEAD_STATUSES:
            query = query.filter(LeadModel.status == status)
        if specialist_id is not None:
            query = query.filter(LeadModel.assigned_specialist_id == specialist_id)

        leads = query.order_by(LeadModel.created_at.desc(), LeadModel.id.desc()).all()
        spec_names = _specialist_name_map(current_client.id, db)

        search_term = (search or "").strip().lower()
        results = []
        for lead in leads:
            if overdue_only and not _is_lead_overdue(lead, now):
                continue
            if search_term:
                haystack = " ".join(
                    str(v or "")
                    for v in (lead.name, lead.email, lead.phone, lead.institution, lead.interest_area, lead.notes, lead.ai_summary)
                ).lower()
                if search_term not in haystack:
                    continue
            results.append(_serialize_lead(lead, spec_names, now))

        return {"leads": results, "statuses": sorted(VALID_LEAD_STATUSES)}

    @router.post("/leads")
    def create_lead(
        payload: LeadCreateRequest,
        current_client: Any = Depends(get_current_client),
        db: Session = Depends(get_db),
    ):
        if payload.status not in VALID_LEAD_STATUSES:
            raise HTTPException(status_code=400, detail="Invalid lead status.")
        _validate_specialist_ownership(payload.assigned_specialist_id, current_client.id, db)
        followup_dt = _parse_optional_iso(payload.next_followup_at, "next_followup_at")

        lead = LeadModel(
            client_id=current_client.id,
            name=payload.name.strip(),
            email=(payload.email or "").strip(),
            phone=(payload.phone or "").strip() or None,
            institution=(payload.institution or "").strip() or None,
            interest_area=(payload.interest_area or "").strip() or None,
            source=(payload.source or "Manual Entry").strip(),
            status=payload.status,
            assigned_specialist_id=payload.assigned_specialist_id,
            notes=(payload.notes or "").strip() or None,
            next_followup_at=followup_dt,
        )
        db.add(lead)
        db.commit()
        db.refresh(lead)

        spec_names = _specialist_name_map(current_client.id, db)
        return {"lead": _serialize_lead(lead, spec_names, _utcnow_naive())}

    @router.patch("/leads/{lead_id}")
    def update_lead(
        lead_id: int,
        payload: LeadPatchRequest,
        current_client: Any = Depends(get_current_client),
        db: Session = Depends(get_db),
    ):
        lead = (
            db.query(LeadModel)
            .filter(LeadModel.id == lead_id, LeadModel.client_id == current_client.id)
            .first()
        )
        if not lead:
            raise HTTPException(status_code=404, detail="Lead not found.")

        if payload.status is not None:
            if payload.status not in VALID_LEAD_STATUSES:
                raise HTTPException(status_code=400, detail="Invalid lead status.")
            lead.status = payload.status

        if payload.clear_assigned_specialist:
            lead.assigned_specialist_id = None
        elif payload.assigned_specialist_id is not None:
            _validate_specialist_ownership(payload.assigned_specialist_id, current_client.id, db)
            lead.assigned_specialist_id = payload.assigned_specialist_id

        if payload.clear_next_followup:
            lead.next_followup_at = None
        elif payload.next_followup_at is not None:
            lead.next_followup_at = _parse_optional_iso(payload.next_followup_at, "next_followup_at")

        if payload.meeting_time is not None:
            lead.meeting_time = _parse_optional_iso(payload.meeting_time, "meeting_time")

        for field in ("name", "email", "phone", "institution", "interest_area", "notes", "meet_link"):
            val = getattr(payload, field)
            if val is not None:
                setattr(lead, field, val.strip() if isinstance(val, str) else val)

        db.commit()
        db.refresh(lead)
        spec_names = _specialist_name_map(current_client.id, db)
        return {"lead": _serialize_lead(lead, spec_names, _utcnow_naive())}

    @router.get("/leads/export.csv")
    def export_leads_csv(
        current_client: Any = Depends(get_current_client),
        db: Session = Depends(get_db),
    ):
        leads = (
            db.query(LeadModel)
            .filter(LeadModel.client_id == current_client.id)
            .order_by(LeadModel.created_at.desc(), LeadModel.id.desc())
            .all()
        )
        spec_names = _specialist_name_map(current_client.id, db)

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "ID",
            "Name",
            "Email",
            "Phone",
            "Organization",
            "Interest",
            "Source",
            "Status",
            "Assigned Specialist",
            "Booked Slot",
            "Meet Link",
            "AI Summary",
            "Notes",
            "Next Follow-Up (UTC)",
            "Created At (UTC)",
        ])

        for lead in leads:
            spec_name = spec_names.get(lead.assigned_specialist_id, "") if lead.assigned_specialist_id else ""
            writer.writerow([
                _safe_csv_cell(lead.id),
                _safe_csv_cell(lead.name),
                _safe_csv_cell(lead.email),
                _safe_csv_cell(lead.phone),
                _safe_csv_cell(lead.institution),
                _safe_csv_cell(lead.interest_area),
                _safe_csv_cell(lead.source),
                _safe_csv_cell(lead.status),
                _safe_csv_cell(spec_name),
                _safe_csv_cell(lead.meeting_time),
                _safe_csv_cell(lead.meet_link),
                _safe_csv_cell(lead.ai_summary),
                _safe_csv_cell(lead.notes),
                _safe_csv_cell(_iso_or_none(lead.next_followup_at)),
                _safe_csv_cell(_iso_or_none(lead.created_at)),
            ])

        return Response(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="nexa-leads.csv"'},
        )

    @router.get("/knowledge")
    def list_knowledge(
        current_client: Any = Depends(get_current_client),
        db: Session = Depends(get_db),
    ):
        items = (
            db.query(KnowledgeItemModel)
            .filter(KnowledgeItemModel.client_id == current_client.id)
            .order_by(KnowledgeItemModel.updated_at.desc(), KnowledgeItemModel.id.desc())
            .all()
        )
        return {"items": [_serialize_kb(item) for item in items]}

    @router.post("/knowledge/faq")
    def create_faq(
        payload: FaqCreateRequest,
        current_client: Any = Depends(get_current_client),
        db: Session = Depends(get_db),
    ):
        now = _utcnow_naive()
        item = KnowledgeItemModel(
            client_id=current_client.id,
            source_type="faq",
            title=payload.title.strip(),
            content=payload.content.strip(),
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        db.add(item)
        db.commit()
        db.refresh(item)
        return {"item": _serialize_kb(item)}

    @router.post("/knowledge/import-url")
    def import_knowledge_url(
        payload: UrlImportRequest,
        current_client: Any = Depends(get_current_client),
        db: Session = Depends(get_db),
    ):
        final_url, html_text = _fetch_public_url_html(payload.url)
        extracted_title, extracted_text = _extract_html_title_and_text(html_text, final_url)
        now = _utcnow_naive()

        item = KnowledgeItemModel(
            client_id=current_client.id,
            source_type="url",
            title=(payload.title or extracted_title).strip()[:255],
            content=extracted_text,
            source_url=final_url,
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        db.add(item)
        db.commit()
        db.refresh(item)
        return {"item": _serialize_kb(item)}

    @router.post("/knowledge/upload")
    async def upload_knowledge_document(
        file: UploadFile = File(...),
        title: Optional[str] = Form(None),
        current_client: Any = Depends(get_current_client),
        db: Session = Depends(get_db),
    ):
        raw_bytes = await file.read(MAX_UPLOAD_BYTES + 1)
        extracted_text = _extract_document_text(file.filename or "document.txt", raw_bytes)
        clean_title = (title or file.filename or "Uploaded Document").strip()[:255]
        now = _utcnow_naive()

        item = KnowledgeItemModel(
            client_id=current_client.id,
            source_type="document",
            title=clean_title,
            content=extracted_text,
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        db.add(item)
        db.commit()
        db.refresh(item)
        return {"item": _serialize_kb(item)}

    @router.patch("/knowledge/{item_id}")
    def update_knowledge_item(
        item_id: int,
        payload: KnowledgePatchRequest,
        current_client: Any = Depends(get_current_client),
        db: Session = Depends(get_db),
    ):
        item = (
            db.query(KnowledgeItemModel)
            .filter(KnowledgeItemModel.id == item_id, KnowledgeItemModel.client_id == current_client.id)
            .first()
        )
        if not item:
            raise HTTPException(status_code=404, detail="Knowledge item not found.")

        if payload.title is not None:
            if not payload.title.strip():
                raise HTTPException(status_code=400, detail="Title cannot be empty.")
            item.title = payload.title.strip()[:255]
        if payload.content is not None:
            if not payload.content.strip():
                raise HTTPException(status_code=400, detail="Content cannot be empty.")
            item.content = payload.content.strip()[:MAX_KB_CONTENT_CHARS]
        if payload.is_active is not None:
            item.is_active = bool(payload.is_active)

        item.updated_at = _utcnow_naive()
        db.commit()
        db.refresh(item)
        return {"item": _serialize_kb(item)}

    @router.delete("/knowledge/{item_id}")
    def delete_knowledge_item(
        item_id: int,
        current_client: Any = Depends(get_current_client),
        db: Session = Depends(get_db),
    ):
        item = (
            db.query(KnowledgeItemModel)
            .filter(KnowledgeItemModel.id == item_id, KnowledgeItemModel.client_id == current_client.id)
            .first()
        )
        if not item:
            raise HTTPException(status_code=404, detail="Knowledge item not found.")
        db.delete(item)
        db.commit()
        return {"deleted": True, "id": item_id}

    @router.get("/specialists")
    def list_specialists(
        current_client: Any = Depends(get_current_client),
        db: Session = Depends(get_db),
    ):
        specs = (
            db.query(SpecialistModel)
            .filter(SpecialistModel.client_id == current_client.id)
            .order_by(SpecialistModel.id.asc())
            .all()
        )
        return {"specialists": [_serialize_specialist(s) for s in specs]}

    @router.post("/specialists")
    def create_specialist(
        payload: SpecialistUpsertRequest,
        current_client: Any = Depends(get_current_client),
        db: Session = Depends(get_db),
    ):
        if payload.available_end_hour <= payload.available_start_hour:
            raise HTTPException(status_code=400, detail="End hour must be greater than start hour.")

        cal_id = (payload.calendar_id or "primary").strip() or "primary"
        if cal_id.lower() == "primary":
            cal_id = "primary"

        spec = SpecialistModel(
            client_id=current_client.id,
            name=payload.name.strip(),
            role=(payload.role or "Specialist").strip(),
            keywords=(payload.keywords or "").strip() or None,
            email=(payload.email or "").strip() or None,
            whatsapp=(payload.whatsapp or "").strip() or None,
            calendar_id=cal_id,
            available_start_hour=payload.available_start_hour,
            available_end_hour=payload.available_end_hour,
            is_active=bool(payload.is_active),
        )
        db.add(spec)
        db.commit()
        db.refresh(spec)
        return {"specialist": _serialize_specialist(spec)}

    @router.patch("/specialists/{spec_id}")
    def update_specialist(
        spec_id: int,
        payload: SpecialistPatchRequest,
        current_client: Any = Depends(get_current_client),
        db: Session = Depends(get_db),
    ):
        spec = (
            db.query(SpecialistModel)
            .filter(SpecialistModel.id == spec_id, SpecialistModel.client_id == current_client.id)
            .first()
        )
        if not spec:
            raise HTTPException(status_code=404, detail="Specialist not found.")

        start_h = payload.available_start_hour if payload.available_start_hour is not None else spec.available_start_hour
        end_h = payload.available_end_hour if payload.available_end_hour is not None else spec.available_end_hour
        if end_h <= start_h:
            raise HTTPException(status_code=400, detail="End hour must be greater than start hour.")

        for field in ("name", "role", "keywords", "email", "whatsapp"):
            val = getattr(payload, field)
            if val is not None:
                setattr(spec, field, val.strip())

        if payload.calendar_id is not None:
            cal_id = payload.calendar_id.strip() or "primary"
            spec.calendar_id = "primary" if cal_id.lower() == "primary" else cal_id

        spec.available_start_hour = start_h
        spec.available_end_hour = end_h
        if payload.is_active is not None:
            spec.is_active = bool(payload.is_active)

        db.commit()
        db.refresh(spec)
        return {"specialist": _serialize_specialist(spec)}

    @router.delete("/specialists/{spec_id}")
    def delete_specialist(
        spec_id: int,
        current_client: Any = Depends(get_current_client),
        db: Session = Depends(get_db),
    ):
        spec = (
            db.query(SpecialistModel)
            .filter(SpecialistModel.id == spec_id, SpecialistModel.client_id == current_client.id)
            .first()
        )
        if not spec:
            raise HTTPException(status_code=404, detail="Specialist not found.")

        # Unassign any leads referencing this specialist before deleting
        (
            db.query(LeadModel)
            .filter(LeadModel.client_id == current_client.id, LeadModel.assigned_specialist_id == spec_id)
            .update({LeadModel.assigned_specialist_id: None})
        )
        db.delete(spec)
        db.commit()
        return {"deleted": True, "id": spec_id}

    @router.get("/settings")
    def get_settings(current_client: Any = Depends(get_current_client)):
        return {
            "settings": {
                "name": current_client.name,
                "slug": current_client.slug,
                "widget_key": current_client.widget_key,
                "owner_email": current_client.owner_email,
                "brand_title": current_client.brand_title or "Nexa AI Helpdesk",
                "brand_subtitle": current_client.brand_subtitle or "24/7 AI Assistant",
                "primary_color": current_client.primary_color or "#1A2B4C",
                "accent_color": current_client.accent_color or "#00A896",
                "welcome_message": current_client.welcome_message or "",
                "custom_system_prompt": current_client.custom_system_prompt or "",
                "allowed_domains": current_client.allowed_domains or "*",
                "crm_webhook_url": current_client.crm_webhook_url or "",
                "google_calendar_id": current_client.google_calendar_id or "primary",
                "has_google_credentials": bool(current_client.google_credentials_json),
                "has_ad_webhook_secret": bool(current_client.ad_webhook_secret),
                "plan_tier": current_client.plan_tier,
                "subscription_status": current_client.subscription_status,
                "trial_ends_at": _iso_or_none(current_client.trial_ends_at),
                "white_label": bool(current_client.white_label),
                "is_default_client": bool(is_default_client_fn(current_client)),
            }
        }

    @router.patch("/settings")
    def update_settings(
        payload: SettingsPatchRequest,
        current_client: Any = Depends(get_current_client),
        db: Session = Depends(get_db),
    ):
        for field in (
            "name",
            "brand_title",
            "brand_subtitle",
            "primary_color",
            "accent_color",
            "welcome_message",
            "custom_system_prompt",
            "allowed_domains",
            "crm_webhook_url",
        ):
            val = getattr(payload, field)
            if val is not None:
                setattr(current_client, field, val.strip())

        if payload.google_calendar_id is not None:
            cal_id = payload.google_calendar_id.strip() or "primary"
            current_client.google_calendar_id = "primary" if cal_id.lower() == "primary" else cal_id

        if payload.google_credentials_json is not None and payload.google_credentials_json.strip():
            raw_creds = payload.google_credentials_json.strip()
            try:
                parsed = json.loads(raw_creds)
                if not isinstance(parsed, dict):
                    raise ValueError("Credentials must be a JSON object.")
            except Exception:
                raise HTTPException(status_code=400, detail="google_credentials_json must be valid JSON.")
            current_client.google_credentials_json = raw_creds

        db.commit()
        db.refresh(current_client)
        return get_settings(current_client)

    return router
