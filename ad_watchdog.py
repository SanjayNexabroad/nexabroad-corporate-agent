import hmac
import html
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional
from urllib.parse import parse_qs

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request as FastAPIRequest
from sqlalchemy.orm import Session

from portal_api import _is_lead_overdue, _to_naive_utc, _utcnow_naive, _validate_public_url
from portal_auth import send_resend_email

logger = logging.getLogger("nexabroad-corporate-agent.ads")

IST_OFFSET = timezone(timedelta(hours=5, minutes=30))


def _public_api_base() -> str:
    portal_url = (os.getenv("PORTAL_PUBLIC_URL") or "").strip()
    if portal_url and portal_url.startswith(("http://", "https://")):
        return portal_url.rstrip("/").rsplit("/app", 1)[0]
    return "https://nexabroad-agent-api.onrender.com"


def _extract_ad_fields(payload: Dict[str, Any]) -> Dict[str, Optional[str]]:
    """Normalizes varied Meta/Google Ads/Justdial/Pabbly payload keys into lead fields."""
    lowered = {str(k).strip().lower(): v for k, v in payload.items() if v is not None}

    def pick(*keys: str) -> Optional[str]:
        for k in keys:
            val = lowered.get(k)
            if val is not None:
                text = str(val).strip()
                if text:
                    return text
        return None

    full_name = pick("name", "full_name", "lead_name", "customer_name")
    if not full_name:
        first = pick("first_name", "fname") or ""
        last = pick("last_name", "lname") or ""
        combined = f"{first} {last}".strip()
        full_name = combined or "Ad Lead"

    email = (pick("email", "work_email", "email_address") or "").lower()
    phone = pick("phone", "phone_number", "mobile", "whatsapp", "contact_number")
    institution = pick("institution", "organization", "organisation", "company", "business_name")
    interest = pick("interest", "interest_area", "service", "requirement", "message", "notes")
    source = pick("source", "platform", "lead_source") or "Meta / Google Ad"
    campaign = pick("campaign", "campaign_name", "ad_name", "utm_campaign")

    return {
        "name": full_name[:255],
        "email": email[:255],
        "phone": phone[:64] if phone else None,
        "institution": institution[:255] if institution else None,
        "interest": interest,
        "source": source[:64],
        "campaign": campaign[:255] if campaign else None,
    }


async def _parse_flexible_payload(request: FastAPIRequest) -> Dict[str, Any]:
    raw_bytes = await request.body()
    if not raw_bytes:
        return {}
    raw_text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not raw_text:
        return {}
    if raw_text.startswith("{"):
        try:
            parsed = json.loads(raw_text)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    qs_data = parse_qs(raw_text, keep_blank_values=False)
    if qs_data:
        return {k: v[0] for k, v in qs_data.items() if v}
    raise HTTPException(status_code=400, detail="Unsupported ad webhook payload format.")


async def _notify_crm_webhook(url: str, event_payload: dict) -> bool:
    clean_url = (url or "").strip()
    if not clean_url:
        return False
    try:
        safe_url = _validate_public_url(clean_url)
        async with httpx.AsyncClient(timeout=5.0) as client:
            res = await client.post(safe_url, json=event_payload)
            return res.status_code < 400
    except Exception as exc:
        logger.warning(f"Outbound CRM webhook skipped/failed for {clean_url}: {exc}")
        return False


def build_ad_watchdog_router(
    get_db: Callable,
    get_current_client: Callable,
    ClientModel: Any,
    SpecialistModel: Any,
    LeadModel: Any,
    is_client_allowed_fn: Callable[[Session, Any], bool],
    is_default_client_fn: Callable[[Any], bool],
) -> APIRouter:
    """Builds inbound ad webhook, instant auto-responder, and follow-up watchdog endpoints."""
    router = APIRouter(tags=["Ads & Follow-Up Watchdog"])

    def _ensure_webhook_secret(db: Session, client_obj: Any) -> str:
        secret = (getattr(client_obj, "ad_webhook_secret", None) or "").strip()
        if not secret:
            secret = uuid.uuid4().hex
            client_obj.ad_webhook_secret = secret
            db.commit()
        return secret

    @router.get("/api/portal/ad-webhook")
    def get_ad_webhook_info(
        current_client: Any = Depends(get_current_client),
        db: Session = Depends(get_db),
    ):
        secret = _ensure_webhook_secret(db, current_client)
        base = _public_api_base()
        return {
            "webhook_url": f"{base}/api/ads/{current_client.widget_key}",
            "webhook_url_with_secret": f"{base}/api/ads/{current_client.widget_key}?secret={secret}",
            "ad_webhook_secret": secret,
            "direct_chat_url": f"{base}/c/{current_client.slug}",
        }

    @router.post("/api/portal/ad-webhook/rotate")
    def rotate_ad_webhook_secret(
        current_client: Any = Depends(get_current_client),
        db: Session = Depends(get_db),
    ):
        new_secret = uuid.uuid4().hex
        current_client.ad_webhook_secret = new_secret
        db.commit()
        base = _public_api_base()
        return {
            "webhook_url": f"{base}/api/ads/{current_client.widget_key}",
            "webhook_url_with_secret": f"{base}/api/ads/{current_client.widget_key}?secret={new_secret}",
            "ad_webhook_secret": new_secret,
        }

    @router.post("/api/ads/{widget_key}")
    async def receive_inbound_ad_lead(
        widget_key: str,
        request: FastAPIRequest,
        x_webhook_secret: Optional[str] = Header(None),
        secret: Optional[str] = Query(None),
        db: Session = Depends(get_db),
    ):
        key = (widget_key or "").strip()
        tenant = (
            db.query(ClientModel)
            .filter((ClientModel.widget_key == key) | (ClientModel.slug == key))
            .first()
        )
        if not tenant:
            raise HTTPException(status_code=404, detail="Workspace not found.")
        if not is_client_allowed_fn(db, tenant):
            raise HTTPException(status_code=403, detail="Workspace subscription or trial is inactive.")

        expected_secret = (tenant.ad_webhook_secret or "").strip()
        provided_secret = (x_webhook_secret or secret or "").strip()
        if not expected_secret or not provided_secret or not hmac.compare_digest(provided_secret, expected_secret):
            raise HTTPException(status_code=401, detail="Invalid or missing ad webhook secret.")

        raw_payload = await _parse_flexible_payload(request)
        fields = _extract_ad_fields(raw_payload)

        # Pick first active specialist if one exists so owner hub shows routing owner
        default_spec = (
            db.query(SpecialistModel)
            .filter(SpecialistModel.client_id == tenant.id, SpecialistModel.is_active.is_(True))
            .order_by(SpecialistModel.id.asc())
            .first()
        )

        summary_parts = []
        if fields["campaign"]:
            summary_parts.append(f"Campaign: {fields['campaign']}")
        if fields["interest"]:
            summary_parts.append(f"Enquiry: {fields['interest']}")
        ai_summary = " | ".join(summary_parts) or f"Inbound lead from {fields['source']}"

        lead = LeadModel(
            client_id=tenant.id,
            name=fields["name"],
            email=fields["email"],
            phone=fields["phone"],
            institution=fields["institution"],
            interest_area=fields["interest"],
            ad_campaign=fields["campaign"],
            source=fields["source"],
            status="New",
            assigned_specialist_id=default_spec.id if default_spec else None,
            ai_summary=ai_summary,
        )
        db.add(lead)
        db.commit()
        db.refresh(lead)

        base = _public_api_base()
        direct_chat_url = f"{base}/c/{tenant.slug}"
        auto_email_sent = False

        if fields["email"] and "@" in fields["email"]:
            safe_lead = html.escape(fields["name"])
            safe_org = html.escape(tenant.name)
            safe_chat = html.escape(direct_chat_url, quote=True)
            spec_line = (
                f" with <strong>{html.escape(default_spec.name)}</strong>" if default_spec else ""
            )
            email_html = (
                "<div style='font-family:sans-serif;max-width:520px;margin:auto;padding:24px;border:1px solid #e2e8f0;border-radius:12px;'>"
                f"<h2 style='color:#1A2B4C;margin-top:0;'>Hi {safe_lead}, thanks for contacting {safe_org}!</h2>"
                f"<p style='color:#334155;'>We received your enquiry. Answer 2 quick questions or pick a live call slot{spec_line} right now:</p>"
                f"<p style='margin:20px 0;'><a href='{safe_chat}' style='background:#00A896;color:#fff;padding:12px 20px;"
                "border-radius:8px;text-decoration:none;font-weight:600;display:inline-block;'>Book Your Slot Now</a></p>"
                "<p style='color:#64748b;font-size:12px;'>Our 24/7 AI Helpdesk is live now to answer your questions immediately.</p>"
                "</div>"
            )
            auto_email_sent = await send_resend_email(
                fields["email"],
                f"Thanks for your enquiry with {tenant.name} — Pick a time slot",
                email_html,
            )

        crm_forwarded = False
        if tenant.crm_webhook_url:
            crm_forwarded = await _notify_crm_webhook(
                tenant.crm_webhook_url,
                {
                    "event": "ad_lead.captured",
                    "tenant_id": tenant.id,
                    "tenant_name": tenant.name,
                    "lead_id": lead.id,
                    "name": lead.name,
                    "email": lead.email,
                    "phone": lead.phone,
                    "campaign": lead.ad_campaign,
                    "source": lead.source,
                    "direct_chat_url": direct_chat_url,
                },
            )

        logger.info(f"Inbound ad lead ID {lead.id} captured for tenant {tenant.id} ({fields['source']}).")
        return {
            "status": "captured",
            "lead_id": lead.id,
            "direct_chat_url": direct_chat_url,
            "auto_responder_email_sent": auto_email_sent,
            "crm_forwarded": crm_forwarded,
        }

    @router.post("/api/cron/followup-watchdog")
    async def run_followup_watchdog(
        x_cron_secret: Optional[str] = Header(None),
        send_all: bool = Query(False),
        db: Session = Depends(get_db),
    ):
        expected_secret = (os.getenv("CRON_SECRET") or "").strip()
        if not expected_secret:
            raise HTTPException(status_code=503, detail="CRON_SECRET is not configured.")
        if not x_cron_secret or not hmac.compare_digest(x_cron_secret.strip(), expected_secret):
            raise HTTPException(status_code=401, detail="Invalid cron secret.")

        now_naive = _utcnow_naive()
        day_ago = now_naive - timedelta(hours=24)
        reminder_horizon = now_naive + timedelta(hours=3)
        base = _public_api_base()

        tenants = (
            db.query(ClientModel)
            .filter(ClientModel.is_active.is_(True))
            .all()
        )

        tenants_checked = 0
        digests_sent = 0
        overdue_total = 0
        reminders_sent = 0

        for tenant in tenants:
            if tenant.subscription_status in ("expired", "cancelled", "paused", "halted"):
                continue
            tenants_checked += 1

            leads = db.query(LeadModel).filter(LeadModel.client_id == tenant.id).all()
            leads_24h = 0
            booked_24h = 0
            overdue_leads = []

            for lead in leads:
                created_naive = _to_naive_utc(lead.created_at)
                if created_naive and created_naive >= day_ago:
                    leads_24h += 1
                    if lead.status == "Booked" or lead.meeting_time is not None:
                        booked_24h += 1

                if _is_lead_overdue(lead, now_naive):
                    overdue_leads.append(lead)

                # Upcoming Google Meet reminder (0 to 3 hours ahead, unsent)
                meet_dt = _to_naive_utc(lead.meeting_time)
                if (
                    meet_dt is not None
                    and now_naive <= meet_dt <= reminder_horizon
                    and getattr(lead, "reminder_sent_at", None) is None
                    and lead.status == "Booked"
                    and lead.email
                    and "@" in lead.email
                ):
                    meet_ist = meet_dt.replace(tzinfo=timezone.utc).astimezone(IST_OFFSET).strftime("%A, %d %b at %I:%M %p IST")
                    meet_url_html = (
                        f"<p><a href='{html.escape(lead.meet_link, quote=True)}' "
                        "style='background:#00A896;color:#fff;padding:10px 18px;border-radius:8px;"
                        "text-decoration:none;font-weight:600;display:inline-block;'>Join Google Meet</a></p>"
                        if lead.meet_link
                        else ""
                    )
                    rem_html = (
                        "<div style='font-family:sans-serif;max-width:520px;margin:auto;padding:24px;border:1px solid #e2e8f0;border-radius:12px;'>"
                        f"<h2 style='color:#1A2B4C;margin-top:0;'>Reminder: Your call with {html.escape(tenant.name)}</h2>"
                        f"<p style='color:#334155;'>Hi {html.escape(lead.name or 'there')}, your scheduled session is coming up on <strong>{meet_ist}</strong>.</p>"
                        f"{meet_url_html}"
                        f"<p style='color:#64748b;font-size:12px;'>Need to reschedule? Use our assistant anytime: {html.escape(base + '/c/' + tenant.slug)}</p>"
                        "</div>"
                    )
                    await send_resend_email(
                        lead.email,
                        f"Reminder: Upcoming call with {tenant.name} ({meet_ist})",
                        rem_html,
                    )
                    lead.reminder_sent_at = datetime.now(timezone.utc)
                    db.commit()
                    reminders_sent += 1

            overdue_total += len(overdue_leads)

            if tenant.owner_email and "@" in tenant.owner_email and (send_all or leads_24h > 0 or overdue_leads):
                overdue_rows = "".join(
                    f"<li><strong>{html.escape(l.name or l.email)}</strong> ({html.escape(l.phone or l.email)}) — {html.escape(l.source or 'chat')}</li>"
                    for l in overdue_leads[:8]
                )
                overdue_block = (
                    f"<p style='color:#DC2626;font-weight:600;'>⚠️ {len(overdue_leads)} leads waiting for staff follow-up:</p><ul>{overdue_rows}</ul>"
                    if overdue_leads
                    else "<p style='color:#059669;'>✅ Zero overdue follow-ups right now.</p>"
                )
                digest_html = (
                    "<div style='font-family:sans-serif;max-width:560px;margin:auto;padding:24px;border:1px solid #e2e8f0;border-radius:12px;'>"
                    f"<h2 style='color:#1A2B4C;margin-top:0;'>Daily Lead &amp; Follow-Up Digest — {html.escape(tenant.name)}</h2>"
                    f"<p><strong>Last 24 hours:</strong> {leads_24h} leads captured • {booked_24h} demos booked automatically.</p>"
                    f"{overdue_block}"
                    f"<p style='margin-top:18px;'><a href='{html.escape(base + '/app', quote=True)}' "
                    "style='background:#1A2B4C;color:#fff;padding:10px 18px;border-radius:8px;text-decoration:none;font-weight:600;'>Open Leads Hub</a></p>"
                    "</div>"
                )
                sent = await send_resend_email(
                    tenant.owner_email,
                    f"Daily Digest: {leads_24h} new leads, {len(overdue_leads)} overdue ({tenant.name})",
                    digest_html,
                )
                if sent:
                    digests_sent += 1

        return {
            "status": "ok",
            "tenants_checked": tenants_checked,
            "digests_sent": digests_sent,
            "overdue_leads_flagged": overdue_total,
            "meeting_reminders_sent": reminders_sent,
        }

    return router
