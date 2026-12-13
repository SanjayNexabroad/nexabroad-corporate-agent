import hashlib
import hmac
import html
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request as FastAPIRequest
from pydantic import BaseModel, Field
from sqlalchemy import Column, DateTime, Integer, String, Text
from sqlalchemy.orm import Session

from portal_auth import provision_workspace_for_email, send_resend_email

logger = logging.getLogger("nexabroad-corporate-agent.billing")

RAZORPAY_API_BASE = "https://api.razorpay.com/v1"

PLAN_CATALOG: Dict[str, Dict[str, Any]] = {
    "starter": {
        "tier": "starter",
        "name": "Nexa AI Starter SaaS",
        "amount_inr": 2999,
        "currency": "INR",
        "trial_days": 14,
        "white_label": False,
        "features": [
            "24/7 AI Helpdesk widget on your site",
            "Knowledge Base (FAQ, URL import, PDF/DOCX upload)",
            "Google Calendar & Google Meet auto-booking",
            "Owner Leads & Bookings Hub + CSV export",
        ],
    },
    "white_label": {
        "tier": "white_label",
        "name": "Nexa AI White-Label",
        "amount_inr": 7999,
        "currency": "INR",
        "trial_days": 14,
        "white_label": True,
        "features": [
            "Everything in Starter SaaS",
            "100% White-Label (Nexabroad badge removed)",
            "Multi-specialist calendar routing",
            "Custom domain allowlist + Priority onboarding",
        ],
    },
}


def _rzp_credentials() -> tuple[str, str]:
    key_id = (os.getenv("RAZORPAY_KEY_ID") or "").strip()
    key_secret = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
    return key_id, key_secret


def _get_plan_id(plan_tier: str) -> str:
    if plan_tier == "starter":
        return (os.getenv("RAZORPAY_PLAN_STARTER_ID") or "").strip()
    if plan_tier == "white_label":
        return (os.getenv("RAZORPAY_PLAN_WHITELABEL_ID") or "").strip()
    return ""


def _infer_tier_from_plan_id(plan_id: Optional[str], fallback: str = "starter") -> str:
    pid = (plan_id or "").strip()
    if pid and pid == _get_plan_id("white_label"):
        return "white_label"
    if pid and pid == _get_plan_id("starter"):
        return "starter"
    return fallback if fallback in PLAN_CATALOG else "starter"


def _portal_link() -> str:
    return (
        (os.getenv("PORTAL_PUBLIC_URL") or "").strip()
        or "https://nexabroad-agent-api.onrender.com/app"
    )


def _ts_to_dt(ts: Any) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc)
    except Exception:
        return None


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _verify_checkout_signature(payment_id: str, subscription_id: str, signature: str, secret: str) -> bool:
    payload = f"{payment_id}|{subscription_id}".encode("utf-8")
    expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, (signature or "").strip())


def _verify_webhook_signature(raw_body: bytes, signature: str, webhook_secret: str) -> bool:
    expected = hmac.new(webhook_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, (signature or "").strip())


async def _rzp_request(method: str, path: str, json_body: Optional[dict] = None) -> dict:
    key_id, key_secret = _rzp_credentials()
    if not key_id or not key_secret:
        raise HTTPException(
            status_code=503,
            detail="Razorpay is not configured yet (RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET missing).",
        )
    async with httpx.AsyncClient(timeout=12.0) as client:
        res = await client.request(
            method,
            f"{RAZORPAY_API_BASE}{path}",
            auth=(key_id, key_secret),
            json=json_body,
        )
    try:
        data = res.json()
    except Exception:
        data = {"raw": res.text}

    if res.status_code >= 400:
        err_msg = (
            (data.get("error") or {}).get("description")
            if isinstance(data, dict)
            else res.text
        )
        logger.error(f"Razorpay API error {res.status_code} on {path}: {data}")
        raise HTTPException(status_code=502, detail=f"Razorpay error: {err_msg or res.status_code}")
    return data


async def _send_lifecycle_email(email: Optional[str], title: str, message_html: str) -> bool:
    if not email or "@" not in email:
        return False
    portal_url = html.escape(_portal_link(), quote=True)
    body = (
        "<div style='font-family:sans-serif;max-width:540px;margin:auto;padding:24px;border:1px solid #e2e8f0;border-radius:12px;'>"
        f"<h2 style='color:#1A2B4C;margin-top:0;'>{html.escape(title)}</h2>"
        f"<div style='color:#334155;font-size:14px;line-height:1.6;'>{message_html}</div>"
        f"<p style='margin-top:20px;'><a href='{portal_url}' style='background:#00A896;color:#fff;padding:10px 18px;"
        "border-radius:8px;text-decoration:none;font-weight:600;display:inline-block;'>Open Nexa Portal</a></p>"
        "<p style='color:#64748b;font-size:12px;margin-top:18px;'>Need help? Reply to support@nexabroad.com.</p>"
        "</div>"
    )
    return await send_resend_email(email, title, body)


class PublicSubscribeRequest(BaseModel):
    email: str = Field(..., min_length=4, max_length=255)
    organization_name: str = Field(..., min_length=1, max_length=255)
    plan_tier: str = Field("starter")
    phone: Optional[str] = None


class PortalSubscribeRequest(BaseModel):
    plan_tier: str = Field("starter")


class VerifyPaymentRequest(BaseModel):
    razorpay_payment_id: str = Field(..., min_length=3)
    razorpay_subscription_id: str = Field(..., min_length=3)
    razorpay_signature: str = Field(..., min_length=8)


class CancelSubscriptionRequest(BaseModel):
    cancel_at_cycle_end: bool = True


def build_billing_router(
    engine: Any,
    Base: Any,
    get_db: Callable,
    get_current_client: Callable,
    ClientModel: Any,
    SpecialistModel: Any,
    is_default_client_fn: Callable[[Any], bool],
) -> APIRouter:
    """Builds Razorpay subscription checkout, webhook, and trial watchdog endpoints."""

    class BillingEventModel(Base):
        __tablename__ = "billing_events"

        id = Column(Integer, primary_key=True, index=True)
        client_id = Column(Integer, nullable=True, index=True)
        event_id = Column(String(128), unique=True, index=True, nullable=False)
        event_type = Column(String(80), nullable=False)
        subscription_id = Column(String(100), nullable=True, index=True)
        payment_id = Column(String(100), nullable=True)
        status = Column(String(50), nullable=True)
        payload_json = Column(Text, nullable=True)
        created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)

    Base.metadata.create_all(bind=engine)

    router = APIRouter(tags=["Billing & Subscriptions"])

    async def _create_subscription_payload(
        plan_tier: str,
        owner_email: str,
        organization_name: str,
        client_id: Optional[int],
        trial_start_at: Optional[datetime],
        phone: Optional[str] = None,
    ) -> dict:
        if plan_tier not in PLAN_CATALOG:
            raise HTTPException(status_code=400, detail="Unknown plan_tier. Choose 'starter' or 'white_label'.")

        plan_id = _get_plan_id(plan_tier)
        if not plan_id:
            raise HTTPException(
                status_code=503,
                detail=f"Razorpay plan ID not configured for '{plan_tier}'.",
            )

        key_id, _ = _rzp_credentials()
        if not key_id:
            raise HTTPException(status_code=503, detail="RAZORPAY_KEY_ID is not configured.")

        rzp_body: Dict[str, Any] = {
            "plan_id": plan_id,
            "total_count": 120,
            "quantity": 1,
            "customer_notify": 1,
            "notes": {
                "plan_tier": plan_tier,
                "owner_email": owner_email.strip().lower(),
                "organization_name": organization_name.strip()[:120],
            },
        }
        if client_id is not None:
            rzp_body["notes"]["client_id"] = str(client_id)
        if phone and phone.strip():
            rzp_body["notes"]["phone"] = phone.strip()[:30]

        now = datetime.now(timezone.utc)
        if trial_start_at and _ensure_utc(trial_start_at) > (now + timedelta(hours=1)):
            rzp_body["start_at"] = int(_ensure_utc(trial_start_at).timestamp())

        sub_data = await _rzp_request("POST", "/subscriptions", json_body=rzp_body)
        plan_info = PLAN_CATALOG[plan_tier]

        return {
            "key_id": key_id,
            "subscription_id": sub_data.get("id"),
            "plan": plan_info,
            "short_url": sub_data.get("short_url"),
            "prefill": {
                "name": organization_name.strip(),
                "email": owner_email.strip().lower(),
                "contact": (phone or "").strip(),
            },
            "notes": rzp_body["notes"],
        }

    def _find_or_provision_tenant_from_sub(
        db: Session,
        sub_entity: dict,
    ) -> Optional[Any]:
        sub_id = (sub_entity.get("id") or "").strip()
        notes = sub_entity.get("notes") or {}
        if not isinstance(notes, dict):
            notes = {}

        tenant = None
        if sub_id:
            tenant = db.query(ClientModel).filter(ClientModel.razorpay_subscription_id == sub_id).first()

        if not tenant and notes.get("client_id"):
            try:
                cid = int(notes["client_id"])
                tenant = db.query(ClientModel).filter(ClientModel.id == cid).first()
            except ValueError:
                tenant = None

        owner_email = (notes.get("owner_email") or "").strip().lower()
        org_name = (notes.get("organization_name") or "").strip() or None
        tier = _infer_tier_from_plan_id(sub_entity.get("plan_id"), fallback=notes.get("plan_tier") or "starter")

        if not tenant and owner_email and "@" in owner_email:
            tenant = provision_workspace_for_email(
                db=db,
                ClientModel=ClientModel,
                SpecialistModel=SpecialistModel,
                email=owner_email,
                organization_name=org_name,
                plan_tier=tier,
                subscription_status="active",
                trial_days=None,
                white_label=(tier == "white_label"),
            )

        return tenant

    async def _apply_subscription_event(
        db: Session,
        event_type: str,
        sub_entity: dict,
        payment_entity: Optional[dict] = None,
    ) -> Optional[Any]:
        tenant = _find_or_provision_tenant_from_sub(db, sub_entity)
        if not tenant:
            return None

        sub_id = (sub_entity.get("id") or "").strip()
        plan_id = (sub_entity.get("plan_id") or "").strip()
        notes = sub_entity.get("notes") or {}
        tier = _infer_tier_from_plan_id(
            plan_id,
            fallback=(notes.get("plan_tier") if isinstance(notes, dict) else None) or tenant.plan_tier or "starter",
        )
        charge_at_dt = _ts_to_dt(sub_entity.get("charge_at") or sub_entity.get("current_end"))

        if sub_id:
            tenant.razorpay_subscription_id = sub_id
        if plan_id:
            tenant.razorpay_plan_id = plan_id
        if sub_entity.get("customer_id"):
            tenant.razorpay_customer_id = str(sub_entity["customer_id"])

        now = datetime.now(timezone.utc)

        if event_type in ("subscription.authenticated", "subscription.activated", "subscription.charged", "subscription.resumed"):
            if not is_default_client_fn(tenant):
                tenant.plan_tier = tier
                tenant.white_label = (tier == "white_label")
            tenant.is_active = True

            if event_type == "subscription.authenticated" and charge_at_dt and charge_at_dt > (now + timedelta(hours=2)):
                tenant.subscription_status = "trialing"
                tenant.trial_ends_at = charge_at_dt
            else:
                tenant.subscription_status = "active"
                if event_type in ("subscription.charged", "subscription.activated"):
                    tenant.trial_ends_at = None

            if charge_at_dt:
                tenant.next_billing_at = charge_at_dt

            db.commit()

            if event_type in ("subscription.authenticated", "subscription.activated"):
                plan_name = PLAN_CATALOG.get(tier, {}).get("name", tier)
                await _send_lifecycle_email(
                    tenant.owner_email,
                    f"Welcome to {plan_name} — Workspace Active",
                    f"<p>Your <strong>{html.escape(tenant.name)}</strong> AI Helpdesk is active on the "
                    f"<strong>{html.escape(plan_name)}</strong> plan.</p>"
                    "<p>Sign in with your email OTP to customize your Knowledge Base, add team specialists, "
                    "and copy your 1-line website embed script.</p>",
                )

        elif event_type in ("subscription.pending", "subscription.halted"):
            if not is_default_client_fn(tenant):
                tenant.subscription_status = "halted"
                tenant.is_active = False
            db.commit()
            await _send_lifecycle_email(
                tenant.owner_email,
                "Action Required: Autopay Payment Failed — Widget Paused",
                f"<p>Your recurring payment for <strong>{html.escape(tenant.name)}</strong> failed, "
                "so your AI Helpdesk widget has been temporarily paused.</p>"
                "<p>Please update your payment method in the Nexa Portal to restore live chats immediately.</p>",
            )

        elif event_type in ("subscription.cancelled", "subscription.completed", "subscription.expired"):
            if not is_default_client_fn(tenant):
                tenant.subscription_status = "cancelled"
                tenant.is_active = False
            db.commit()
            await _send_lifecycle_email(
                tenant.owner_email,
                "Nexa AI Helpdesk Subscription Cancelled",
                f"<p>Your subscription for <strong>{html.escape(tenant.name)}</strong> has ended and "
                "your live chat widget has been deactivated.</p>"
                "<p>You can reactivate anytime from your portal dashboard without losing your saved leads or Knowledge Base.</p>",
            )

        return tenant

    @router.get("/api/billing/plans")
    def list_billing_plans():
        key_id, key_secret = _rzp_credentials()
        plans_out = []
        for tier, info in PLAN_CATALOG.items():
            plan_id = _get_plan_id(tier)
            plans_out.append({**info, "checkout_ready": bool(key_id and key_secret and plan_id)})
        return {
            "configured": bool(key_id and key_secret),
            "key_id": key_id or None,
            "plans": plans_out,
        }

    @router.post("/api/billing/public-subscribe")
    async def public_subscribe(payload: PublicSubscribeRequest):
        email = (payload.email or "").strip().lower()
        if not email or "@" not in email or "." not in email.split("@", 1)[-1]:
            raise HTTPException(status_code=400, detail="Please provide a valid email address.")
        trial_until = datetime.now(timezone.utc) + timedelta(days=14)
        return await _create_subscription_payload(
            plan_tier=payload.plan_tier,
            owner_email=email,
            organization_name=payload.organization_name,
            client_id=None,
            trial_start_at=trial_until,
            phone=payload.phone,
        )

    @router.post("/api/portal/billing/subscribe")
    async def portal_subscribe(
        payload: PortalSubscribeRequest,
        current_client: Any = Depends(get_current_client),
    ):
        if is_default_client_fn(current_client):
            raise HTTPException(status_code=400, detail="Primary Nexabroad internal workspace does not require billing.")

        now = datetime.now(timezone.utc)
        trial_end = _ensure_utc(current_client.trial_ends_at)
        deferred_start = trial_end if (current_client.subscription_status == "trialing" and trial_end and trial_end > now) else None

        return await _create_subscription_payload(
            plan_tier=payload.plan_tier,
            owner_email=current_client.owner_email or "",
            organization_name=current_client.name,
            client_id=current_client.id,
            trial_start_at=deferred_start,
        )

    @router.post("/api/billing/verify-payment")
    async def verify_payment(payload: VerifyPaymentRequest, db: Session = Depends(get_db)):
        _, key_secret = _rzp_credentials()
        if not key_secret:
            raise HTTPException(status_code=503, detail="Razorpay key secret is not configured.")

        if not _verify_checkout_signature(
            payload.razorpay_payment_id,
            payload.razorpay_subscription_id,
            payload.razorpay_signature,
            key_secret,
        ):
            raise HTTPException(status_code=400, detail="Invalid Razorpay payment signature.")

        sub_entity = await _rzp_request("GET", f"/subscriptions/{payload.razorpay_subscription_id}")
        rzp_status = (sub_entity.get("status") or "authenticated").lower()
        mapped_event = (
            "subscription.authenticated"
            if rzp_status == "authenticated"
            else "subscription.activated"
        )
        tenant = await _apply_subscription_event(db, mapped_event, sub_entity)
        if not tenant:
            raise HTTPException(status_code=404, detail="Could not map subscription to a workspace.")

        return {
            "verified": True,
            "client_id": tenant.id,
            "widget_key": tenant.widget_key,
            "slug": tenant.slug,
            "plan_tier": tenant.plan_tier,
            "subscription_status": tenant.subscription_status,
            "white_label": bool(tenant.white_label),
            "portal_url": _portal_link(),
        }

    @router.post("/api/portal/billing/cancel")
    async def cancel_portal_subscription(
        payload: CancelSubscriptionRequest,
        current_client: Any = Depends(get_current_client),
        db: Session = Depends(get_db),
    ):
        if not current_client.razorpay_subscription_id:
            raise HTTPException(status_code=400, detail="No active Razorpay subscription linked to this workspace.")

        sub_id = current_client.razorpay_subscription_id
        await _rzp_request(
            "POST",
            f"/subscriptions/{sub_id}/cancel",
            json_body={"cancel_at_cycle_end": 1 if payload.cancel_at_cycle_end else 0},
        )
        if not payload.cancel_at_cycle_end and not is_default_client_fn(current_client):
            current_client.subscription_status = "cancelled"
            current_client.is_active = False
            db.commit()

        return {
            "cancelled": True,
            "cancel_at_cycle_end": payload.cancel_at_cycle_end,
            "subscription_status": current_client.subscription_status,
        }

    @router.post("/api/billing/webhook")
    async def razorpay_webhook(
        request: FastAPIRequest,
        x_razorpay_signature: Optional[str] = Header(None),
        x_razorpay_event_id: Optional[str] = Header(None),
        db: Session = Depends(get_db),
    ):
        webhook_secret = (os.getenv("RAZORPAY_WEBHOOK_SECRET") or "").strip()
        if not webhook_secret:
            raise HTTPException(status_code=503, detail="RAZORPAY_WEBHOOK_SECRET is not configured.")

        raw_body = await request.body()
        if not x_razorpay_signature or not _verify_webhook_signature(raw_body, x_razorpay_signature, webhook_secret):
            raise HTTPException(status_code=401, detail="Invalid Razorpay webhook signature.")

        event_id = (x_razorpay_event_id or "").strip() or hashlib.sha256(raw_body).hexdigest()
        existing = db.query(BillingEventModel).filter(BillingEventModel.event_id == event_id).first()
        if existing:
            return {"status": "duplicate_ignored", "event_id": event_id}

        try:
            body_json = json.loads(raw_body.decode("utf-8"))
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid JSON webhook payload.")

        event_type = (body_json.get("event") or "").strip()
        payload_obj = body_json.get("payload") or {}
        sub_entity = ((payload_obj.get("subscription") or {}).get("entity") or {})
        payment_entity = ((payload_obj.get("payment") or {}).get("entity") or {})

        tenant = await _apply_subscription_event(db, event_type, sub_entity, payment_entity)

        db.add(
            BillingEventModel(
                client_id=tenant.id if tenant else None,
                event_id=event_id,
                event_type=event_type or "unknown",
                subscription_id=sub_entity.get("id"),
                payment_id=payment_entity.get("id"),
                status=sub_entity.get("status"),
                payload_json=raw_body.decode("utf-8", errors="replace")[:8000],
            )
        )
        db.commit()

        return {
            "status": "processed",
            "event_type": event_type,
            "client_id": tenant.id if tenant else None,
        }

    @router.post("/api/cron/trial-watchdog")
    async def run_trial_watchdog(
        x_cron_secret: Optional[str] = Header(None),
        db: Session = Depends(get_db),
    ):
        expected_secret = (os.getenv("CRON_SECRET") or "").strip()
        if not expected_secret:
            raise HTTPException(status_code=503, detail="CRON_SECRET is not configured.")
        if not x_cron_secret or not hmac.compare_digest(x_cron_secret.strip(), expected_secret):
            raise HTTPException(status_code=401, detail="Invalid cron secret.")

        now = datetime.now(timezone.utc)
        trial_tenants = (
            db.query(ClientModel)
            .filter(ClientModel.subscription_status == "trialing")
            .all()
        )

        checked = 0
        warnings_sent = 0
        expired_paused = 0

        for tenant in trial_tenants:
            if is_default_client_fn(tenant) or not tenant.trial_ends_at:
                continue
            checked += 1
            trial_end = _ensure_utc(tenant.trial_ends_at)

            if trial_end <= now:
                tenant.subscription_status = "expired"
                tenant.is_active = False
                db.commit()
                expired_paused += 1
                await _send_lifecycle_email(
                    tenant.owner_email,
                    "Your 14-Day Nexa AI Trial Has Ended — Widget Paused",
                    f"<p>The 14-day free trial for <strong>{html.escape(tenant.name)}</strong> has ended "
                    "and your chat widget is now paused.</p>"
                    "<p>Your leads and Knowledge Base are safely preserved. Activate Starter (₹2,999/mo) or "
                    "White-Label (₹7,999/mo) in the portal to go live again in 10 seconds.</p>",
                )
            elif trial_end <= (now + timedelta(days=3)):
                last_alert = _ensure_utc(getattr(tenant, "billing_alert_sent_at", None))
                if last_alert is None or (now - last_alert) >= timedelta(days=4):
                    sent = await _send_lifecycle_email(
                        tenant.owner_email,
                        "Reminder: Your Nexa AI Free Trial Ends Soon",
                        f"<p>Your free trial for <strong>{html.escape(tenant.name)}</strong> expires on "
                        f"<strong>{trial_end.strftime('%d %b %Y')}</strong>.</p>"
                        "<p>Set up UPI/Card autopay inside the portal so your 24/7 lead capture and calendar booking stay uninterrupted.</p>",
                    )
                    if sent or not os.getenv("RESEND_API_KEY"):
                        tenant.billing_alert_sent_at = now
                        db.commit()
                        if sent:
                            warnings_sent += 1

        return {
            "status": "ok",
            "checked": checked,
            "warnings_sent": warnings_sent,
            "expired_paused": expired_paused,
        }

    return router
