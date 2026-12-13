import os
import re
import uuid
import hmac
import json
import base64
import hashlib
import secrets
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Header, Query
from pydantic import BaseModel
from sqlalchemy import Column, Integer, String, Boolean, DateTime
from sqlalchemy.orm import Session

logger = logging.getLogger("nexabroad-corporate-agent.auth")

RESEND_API_URL = "https://api.resend.com/emails"
TOKEN_TTL_DAYS = 14


def _get_auth_secret() -> bytes:
    """Returns signing key from AUTH_SECRET or deterministic fallback derived from env."""
    secret = (os.getenv("AUTH_SECRET") or "").strip()
    if not secret:
        seed = os.getenv("OPENAI_API_KEY") or os.getenv("DATABASE_URL") or "nexabroad-local-dev-secret"
        secret = hashlib.sha256(f"nexabroad-auth::{seed}".encode("utf-8")).hexdigest()
    return secret.encode("utf-8")


def _hash_otp(email: str, code: str) -> str:
    payload = f"{email.strip().lower()}::{code.strip()}".encode("utf-8")
    return hmac.new(_get_auth_secret(), payload, hashlib.sha256).hexdigest()


def create_access_token(client_id: int, email: str) -> str:
    """Creates a signed HMAC-SHA256 bearer token valid for TOKEN_TTL_DAYS."""
    exp = int((datetime.now(timezone.utc) + timedelta(days=TOKEN_TTL_DAYS)).timestamp())
    payload = json.dumps({"cid": client_id, "email": email.lower(), "exp": exp}, separators=(",", ":")).encode("utf-8")
    b64_payload = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    sig = hmac.new(_get_auth_secret(), b64_payload.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64_payload}.{sig}"


def verify_access_token(token: str) -> Optional[Dict[str, Any]]:
    """Verifies signature and expiration of a portal bearer token."""
    if not token or "." not in token:
        return None
    try:
        b64_payload, sig = token.split(".", 1)
        expected_sig = hmac.new(_get_auth_secret(), b64_payload.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        padded = b64_payload + "=" * (-len(b64_payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        if int(data.get("exp", 0)) < int(datetime.now(timezone.utc).timestamp()):
            return None
        return data
    except Exception:
        return None


async def send_resend_email(recipient_email: str, subject: str, html_body: str) -> bool:
    """Sends a transactional HTML email via Resend HTTPS API."""
    api_key = (os.getenv("RESEND_API_KEY") or "").strip()
    from_email = (os.getenv("RESEND_FROM_EMAIL") or "Nexabroad <noreply@nexabroad.com>").strip()
    if not api_key:
        logger.warning(f"RESEND_API_KEY not configured. Email '{subject}' for {recipient_email} skipped.")
        return False

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            res = await client.post(
                RESEND_API_URL,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "from": from_email,
                    "to": [recipient_email],
                    "subject": subject,
                    "html": html_body,
                },
            )
            if res.status_code >= 400:
                logger.error(f"Resend API error ({res.status_code}): {res.text}")
                return False
            return True
    except Exception as exc:
        logger.error(f"Failed sending email via Resend: {exc}")
        return False


async def send_otp_email(recipient_email: str, code: str) -> bool:
    """Sends a 6-digit login OTP via Resend HTTPS API."""
    html_body = (
        "<div style='font-family:sans-serif;max-width:480px;margin:auto;padding:24px;border:1px solid #e2e8f0;border-radius:12px;'>"
        "<h2 style='color:#1A2B4C;margin-top:0;'>Your Nexabroad Dashboard Code</h2>"
        "<p style='color:#334155;'>Enter this 6-digit verification code to sign in to your AI Helpdesk portal:</p>"
        f"<div style='font-size:32px;font-weight:700;letter-spacing:6px;color:#00A896;padding:12px 0;'>{code}</div>"
        "<p style='color:#64748b;font-size:13px;'>This code expires in 10 minutes. If you didn't request this, ignore this email.</p>"
        "</div>"
    )
    return await send_resend_email(recipient_email, f"{code} is your Nexabroad login code", html_body)


def _slugify(text: str) -> str:
    clean = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return clean[:50] or "workspace"


def provision_workspace_for_email(
    db: Session,
    ClientModel: Any,
    SpecialistModel: Any,
    email: str,
    organization_name: Optional[str] = None,
    plan_tier: str = "starter",
    subscription_status: str = "trialing",
    trial_days: Optional[int] = 14,
    white_label: bool = False,
) -> Any:
    """Returns existing workspace for owner_email or provisions a new tenant + starter specialist."""
    norm_email = (email or "").strip().lower()
    existing = (
        db.query(ClientModel)
        .filter(ClientModel.owner_email == norm_email)
        .order_by(ClientModel.id.asc())
        .first()
    )
    if existing:
        return existing

    default_org = (organization_name or "").strip() or norm_email.split("@", 1)[0].replace(".", " ").title()
    base_slug = _slugify(default_org)
    slug = base_slug
    suffix = 1
    while db.query(ClientModel).filter(ClientModel.slug == slug).first():
        suffix += 1
        slug = f"{base_slug}-{suffix}"

    trial_end = (datetime.now(timezone.utc) + timedelta(days=trial_days)) if trial_days else None
    client_row = ClientModel(
        name=default_org,
        is_active=True,
        widget_key=f"nx_{uuid.uuid4().hex[:16]}",
        slug=slug,
        owner_email=norm_email,
        brand_title=f"{default_org} Helpdesk",
        brand_subtitle="24/7 AI Assistant",
        primary_color="#1A2B4C",
        accent_color="#00A896",
        welcome_message=f"Hello! Welcome to {default_org}. How can I help you today?",
        plan_tier=plan_tier,
        subscription_status=subscription_status,
        trial_ends_at=trial_end,
        white_label=bool(white_label),
        ad_webhook_secret=uuid.uuid4().hex,
        created_at=datetime.now(timezone.utc),
    )
    db.add(client_row)
    db.commit()
    db.refresh(client_row)

    db.add(
        SpecialistModel(
            client_id=client_row.id,
            name=default_org,
            role="Primary Advisor",
            keywords="demo, pricing, consultation, booking",
            email=norm_email,
            calendar_id="primary",
            available_start_hour=10,
            available_end_hour=18,
            is_active=True,
            created_at=datetime.now(timezone.utc),
        )
    )
    db.commit()
    logger.info(f"Provisioned new workspace ID {client_row.id} ({subscription_status}) for {norm_email}.")
    return client_row


def build_auth_router(engine, Base, get_db, ClientModel, SpecialistModel, is_sqlite: bool = False):
    """Builds the OTP authentication router and get_current_client dependency."""

    class OtpCodeModel(Base):
        __tablename__ = "otp_codes"

        id = Column(Integer, primary_key=True, index=True)
        email = Column(String(255), nullable=False, index=True)
        code_hash = Column(String(128), nullable=False)
        expires_at = Column(DateTime(timezone=True), nullable=False)
        used = Column(Boolean, default=False, nullable=False)
        attempts = Column(Integer, default=0, nullable=False)
        created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)

    Base.metadata.create_all(bind=engine)

    class RequestOtpPayload(BaseModel):
        email: str

    class VerifyOtpPayload(BaseModel):
        email: str
        code: str
        organization_name: Optional[str] = None

    def get_current_client(
        authorization: Optional[str] = Header(None),
        token: Optional[str] = Query(None),
        db: Session = Depends(get_db),
    ):
        raw_token = None
        if authorization and authorization.lower().startswith("bearer "):
            raw_token = authorization.split(" ", 1)[1].strip()
        elif token:
            raw_token = token.strip()

        if not raw_token:
            raise HTTPException(status_code=401, detail="Missing authentication token.")

        claims = verify_access_token(raw_token)
        if not claims:
            raise HTTPException(status_code=401, detail="Invalid or expired session token.")

        client_row = db.query(ClientModel).filter(ClientModel.id == claims.get("cid")).first()
        if not client_row:
            raise HTTPException(status_code=401, detail="Workspace not found.")
        return client_row

    auth_router = APIRouter(prefix="/api/auth", tags=["Portal Auth"])

    @auth_router.post("/request-otp")
    async def request_otp(payload: RequestOtpPayload, db: Session = Depends(get_db)):
        email = (payload.email or "").strip().lower()
        if not email or "@" not in email or "." not in email.split("@", 1)[-1]:
            raise HTTPException(status_code=400, detail="Please enter a valid email address.")

        code = f"{secrets.randbelow(1000000):06d}"
        otp_row = OtpCodeModel(
            email=email,
            code_hash=_hash_otp(email, code),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            used=False,
            attempts=0,
            created_at=datetime.now(timezone.utc),
        )
        db.add(otp_row)
        db.commit()

        sent = await send_otp_email(email, code)
        resp: Dict[str, Any] = {
            "status": "ok",
            "email_sent": sent,
            "message": (
                f"A 6-digit login code was sent to {email}."
                if sent
                else "OTP created (configure RESEND_API_KEY in Render to deliver login emails)."
            ),
        }
        # Only expose dev_otp when strictly running against local SQLite without Resend
        if not sent and is_sqlite:
            resp["dev_otp"] = code
        return resp

    @auth_router.post("/verify-otp")
    def verify_otp(payload: VerifyOtpPayload, db: Session = Depends(get_db)):
        email = (payload.email or "").strip().lower()
        code = (payload.code or "").strip()
        if not email or not code:
            raise HTTPException(status_code=400, detail="Email and 6-digit code are required.")

        otp_row = (
            db.query(OtpCodeModel)
            .filter(OtpCodeModel.email == email, OtpCodeModel.used.is_(False))
            .order_by(OtpCodeModel.id.desc())
            .first()
        )
        if not otp_row:
            raise HTTPException(status_code=400, detail="No active OTP found. Please request a new code.")

        exp = otp_row.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp < datetime.now(timezone.utc):
            raise HTTPException(status_code=400, detail="Code expired. Please request a new 6-digit code.")

        if otp_row.attempts >= 5:
            raise HTTPException(status_code=429, detail="Too many incorrect attempts. Request a new code.")

        if not hmac.compare_digest(otp_row.code_hash, _hash_otp(email, code)):
            otp_row.attempts += 1
            db.commit()
            raise HTTPException(status_code=400, detail="Incorrect 6-digit code.")

        otp_row.used = True
        db.commit()

        # Locate existing workspace by owner_email, or auto-provision a 14-day trial workspace
        client_row = provision_workspace_for_email(
            db=db,
            ClientModel=ClientModel,
            SpecialistModel=SpecialistModel,
            email=email,
            organization_name=payload.organization_name,
        )

        access_token = create_access_token(client_row.id, email)
        return {
            "access_token": access_token,
            "token_type": "bearer",
            "client": {
                "id": client_row.id,
                "name": client_row.name,
                "widget_key": client_row.widget_key,
                "slug": client_row.slug,
                "owner_email": client_row.owner_email,
                "plan_tier": client_row.plan_tier,
                "subscription_status": client_row.subscription_status,
                "trial_ends_at": client_row.trial_ends_at.isoformat() if client_row.trial_ends_at else None,
            },
        }

    return auth_router, get_current_client
