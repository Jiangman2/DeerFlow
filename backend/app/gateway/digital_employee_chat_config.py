"""Machine credential and service-account binding for digital employee chat."""

import hmac
import os
from uuid import UUID

from fastapi import HTTPException, Request

from app.gateway.auth.cnooc import hash_cnooc_platform_token, platform_token_matches_user
from app.gateway.deps import get_local_provider

CHAT_PATH = "/api/v1/integrations/digital-employees/chat"
AUTH_SOURCE = "digital_employee_service"


async def authenticate_service(request: Request):
    if os.getenv("DIGITAL_EMPLOYEE_CHAT_ENABLED", "").lower() not in {"1", "true", "yes", "on"}:
        raise HTTPException(503, "Digital employee API is disabled")
    expected = os.getenv("DIGITAL_EMPLOYEE_CHAT_API_KEY", "").strip()
    if len(expected) < 32:
        raise HTTPException(503, "Digital employee API credential is not configured")
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(supplied.strip().encode(), expected.encode()):
        raise HTTPException(401, "Invalid integration credential", headers={"WWW-Authenticate": "Bearer"})

    try:
        owner = UUID(os.environ.get("DIGITAL_EMPLOYEE_CHAT_SERVICE_USER_ID", ""))
    except ValueError as exc:
        raise HTTPException(503, "Digital employee service account is not configured") from exc
    user = await get_local_provider().get_user(str(owner))
    if user is None or user.is_disabled:
        raise HTTPException(403, "Digital employee service account is unavailable")
    token = os.getenv("DIGITAL_EMPLOYEE_DATALAKE_PLATFORM_TOKEN", "").strip()
    if not token:
        raise HTTPException(503, "Data Lake service credential is not configured")
    # A pin is provisioned only after Data Lake confirms the token owner.
    # An absent setting preserves the existing browser-bound configuration.
    pin = os.getenv("DIGITAL_EMPLOYEE_DATALAKE_VERIFIED_BINDING")
    if pin is None:
        matches = platform_token_matches_user(user, token)
    else:
        expected_pin = f"{owner}:{hash_cnooc_platform_token(token)}"
        matches = hmac.compare_digest(pin.encode(), expected_pin.encode())
    if not matches:
        raise HTTPException(403, "Data Lake service account binding failed")
    return user
