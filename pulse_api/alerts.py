"""Best-effort admin notifications (Postmark → Jonah)."""

import logging

import httpx

from pulse_api.config import settings

logger = logging.getLogger(__name__)

ADMIN_EMAIL = "jonah@giantkelp.xyz"


def notify_admin(subject: str, text: str) -> bool:
    """Send a plain-text email to the admin. Never raises; returns success."""
    if not settings.postmark_server_token:
        logger.info("[ALERT] Postmark not configured — would send: %s", subject)
        return False
    try:
        resp = httpx.post(
            "https://api.postmarkapp.com/email",
            headers={
                "Accept": "application/json",
                "X-Postmark-Server-Token": settings.postmark_server_token,
            },
            json={
                "From": settings.postmark_from_email,
                "To": ADMIN_EMAIL,
                "Subject": subject,
                "TextBody": text,
                "MessageStream": "outbound",
            },
            timeout=10,
        )
        resp.raise_for_status()
        return True
    except Exception as e:
        logger.warning("[ALERT] Admin email failed: %s", str(e)[:120])
        return False
