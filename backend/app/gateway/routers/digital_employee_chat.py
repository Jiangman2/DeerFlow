"""Synchronous machine-to-machine chat endpoint for published digital employees."""

from __future__ import annotations

import asyncio
import hmac
import logging
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.gateway.auth.cnooc import CnoocAuthError
from app.gateway.deps import get_checkpointer, get_run_manager, get_stream_bridge
from app.gateway.digital_employee_chat_config import load_digital_employee_chat_config
from app.gateway.routers.data_lake_auth import (
    DataLakeTokenBindingError,
    DataLakeIdentityMismatchError,
    DataLakeUserUnavailableError,
    resolve_bound_data_lake_user,
)
from app.gateway.routers.thread_runs import RunCreateRequest
from app.gateway.services import start_run, wait_for_run_completion
from deerflow.config.agents_config import list_team_agents
from deerflow.runtime import RunStatus, serialize_channel_values_for_api

logger = logging.getLogger(__name__)
router = APIRouter(tags=["digital-employee-chat"])
ENDPOINT = "/api/v1/integrations/digital-employees/chat"


class DigitalEmployeeChatRequest(BaseModel):
    employee_id: str = Field(..., min_length=1, max_length=128)
    conversation_id: str = Field(..., min_length=1, max_length=200)
    request_id: str = Field(
        ...,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$",
        description="Caller-generated correlation ID",
    )
    message: str = Field(..., min_length=1, max_length=100_000)


class DigitalEmployeeChatResponse(BaseModel):
    request_id: str
    employee_id: str
    conversation_id: str
    status: str
    reply: Any


def _load_enabled_config():
    try:
        config = load_digital_employee_chat_config()
    except (TypeError, ValueError) as exc:
        logger.error("Digital employee chat configuration is invalid: %s", exc)
        raise HTTPException(status_code=503, detail="Digital employee chat API is unavailable") from exc
    if not config.enabled:
        raise HTTPException(status_code=503, detail="Digital employee chat API is unavailable")
    return config


def _authenticate(request: Request, api_key: str) -> None:
    authorization = request.headers.get("authorization", "")
    supplied = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
    if not supplied or not hmac.compare_digest(supplied, api_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid digital employee integration credential",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _conversation_thread_id(owner_user_id: str, employee_id: str, conversation_id: str) -> str:
    # Use an opaque, path-safe ID and keep histories for different employees
    # separate. Callers sharing the API key must use unique conversation IDs.
    identity = f"digital-employee-chat:{owner_user_id}:{employee_id}:{conversation_id}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, identity))


def _assistant_reply(channel_values: dict[str, Any]) -> Any:
    messages = channel_values.get("messages")
    if not isinstance(messages, list):
        return None
    for message in reversed(messages):
        if not isinstance(message, dict):
            continue
        message_type = str(message.get("type") or message.get("role") or "").lower()
        if message_type not in {"ai", "assistant"}:
            continue
        content = message.get("content")
        if content is not None:
            return content
    return None


@router.post(ENDPOINT, response_model=DigitalEmployeeChatResponse)
async def chat_with_digital_employee(
    body: DigitalEmployeeChatRequest,
    request: Request,
) -> DigitalEmployeeChatResponse:
    """Run one turn and return the complete assistant reply as JSON."""
    config = _load_enabled_config()
    _authenticate(request, config.api_key)

    employee_id = body.employee_id.strip().lower().replace("_", "-")
    if employee_id not in config.allowed_agent_ids:
        raise HTTPException(status_code=404, detail="Digital employee not found")
    if not body.message.strip():
        raise HTTPException(status_code=422, detail="message must not be blank")

    platform_token = config.datalake_platform_token
    if not platform_token:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "data_lake_token_not_configured",
                "message": "Digital employee Data Lake authorization is not configured.",
            },
        )

    # The browser flow validates a Cookie against CNOOC and the stored user hash.
    # This machine endpoint performs the same checks using its Secret-backed
    # service-account token; no caller-supplied user ID or browser Cookie is used.
    try:
        owner_user, _ = await resolve_bound_data_lake_user(platform_token)
    except DataLakeIdentityMismatchError as exc:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "data_lake_identity_mismatch",
                "message": "The Data Lake identity does not match this DeerFlow user.",
            },
        ) from exc
    except DataLakeTokenBindingError as exc:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "data_lake_token_binding_mismatch",
                "message": "The configured Data Lake token is not bound to its DeerFlow user.",
            },
        ) from exc
    except DataLakeUserUnavailableError as exc:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "data_lake_identity_unavailable",
                "message": "No active DeerFlow user matches the Data Lake identity.",
            },
        ) from exc
    except CnoocAuthError as exc:
        if exc.status_code == status.HTTP_401_UNAUTHORIZED:
            code, message, response_status = "data_lake_login_required", "Data Lake authentication is required.", 401
        elif exc.status_code == status.HTTP_403_FORBIDDEN:
            code, message, response_status = "data_lake_permission_denied", "This account does not have Data Lake access.", 403
        else:
            code, message, response_status = "data_lake_authorization_failed", "Data Lake authorization failed.", 502
        raise HTTPException(status_code=response_status, detail={"code": code, "message": message}) from exc
    except Exception as exc:
        logger.exception("Data Lake identity preflight failed for digital employee API")
        raise HTTPException(status_code=503, detail="Data Lake authorization is unavailable") from exc

    # Request-scoped state is the trusted bridge into start_run/services. The
    # raw token never enters Run metadata, configurable state, or the response.
    request.state.digital_employee_datalake_verified = True
    request.state.digital_employee_datalake_user = owner_user
    request.state.digital_employee_datalake_token = platform_token
    owner_user_id = str(owner_user.id)

    try:
        published_agents = await asyncio.to_thread(list_team_agents)
    except Exception as exc:
        logger.exception("Failed to load the published digital employee catalog")
        raise HTTPException(status_code=503, detail="Digital employee catalog is unavailable") from exc
    if not any(agent.name == employee_id for agent in published_agents):
        raise HTTPException(status_code=404, detail="Digital employee not found")

    thread_id = _conversation_thread_id(owner_user_id, employee_id, body.conversation_id)
    run_body = RunCreateRequest(
        assistant_id=employee_id,
        input={"messages": [{"role": "user", "content": body.message}]},
        config={"configurable": {"thread_id": thread_id}},
        context={"datalake_enabled": True},
        metadata={"source": "digital_employee_chat", "external_request_id": body.request_id},
        stream_mode=["values"],
        on_disconnect="cancel",
        multitask_strategy="reject",
    )
    run_manager = get_run_manager(request)
    bridge = get_stream_bridge(request)

    try:
        record = await start_run(run_body, thread_id, request)
        if record.task is not None:
            async with asyncio.timeout(config.run_timeout_seconds):
                completed = await wait_for_run_completion(bridge, record, request, run_manager)
        else:
            completed = True
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail="Digital employee response timed out") from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Digital employee run failed (request_id=%s)", body.request_id)
        raise HTTPException(status_code=502, detail="Digital employee execution failed") from exc

    if not completed:
        raise HTTPException(status_code=408, detail="Request disconnected before the digital employee completed")
    if record.status != RunStatus.success:
        logger.warning(
            "Digital employee run ended with status=%s (run_id=%s, request_id=%s)",
            record.status.value,
            record.run_id,
            body.request_id,
        )
        raise HTTPException(status_code=502, detail="Digital employee execution did not complete successfully")

    try:
        checkpoint_tuple = await get_checkpointer(request).aget_tuple({"configurable": {"thread_id": thread_id}})
        checkpoint = getattr(checkpoint_tuple, "checkpoint", {}) if checkpoint_tuple is not None else {}
        channel_values = checkpoint.get("channel_values", {}) if isinstance(checkpoint, dict) else {}
        serialized = serialize_channel_values_for_api(channel_values)
        reply = _assistant_reply(serialized)
    except Exception as exc:
        logger.exception("Could not read final digital employee reply (request_id=%s)", body.request_id)
        raise HTTPException(status_code=502, detail="Digital employee reply could not be read") from exc
    if reply is None:
        raise HTTPException(status_code=502, detail="Digital employee completed without a text reply")

    return DigitalEmployeeChatResponse(
        request_id=body.request_id,
        employee_id=employee_id,
        conversation_id=body.conversation_id,
        status="succeeded",
        reply=reply,
    )
