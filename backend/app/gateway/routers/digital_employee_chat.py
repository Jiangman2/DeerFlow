"""Synchronous, service-account scoped entry point for published employees."""

import asyncio
import json
import os
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.gateway.deps import get_checkpointer, get_run_manager, get_stream_bridge
from app.gateway.digital_employee_chat_config import AUTH_SOURCE, CHAT_PATH
from app.gateway.routers.thread_runs import RunCreateRequest
from app.gateway.services import start_run, wait_for_run_completion
from deerflow.config.agents_config import is_personal_agent, list_team_agents
from deerflow.runtime import RunStatus, serialize_channel_values_for_api

router = APIRouter(tags=["digital-employee-chat"])
_TURN_KEY = "digital_employee_turn_id"
_LAKE_TOOLS = {"datalake_data_qa", "datalake_smart_qa"}


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    employee_id: str = Field(min_length=1, max_length=128)
    conversation_id: str = Field(min_length=1, max_length=200)
    request_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
    message: str = Field(min_length=1, max_length=100_000)


def _published(name: str, owner: str) -> bool:
    return any(a.name == name for a in list_team_agents()) and not is_personal_agent(name, user_id=owner)


def _is_turn_input(message: dict, human_id: str) -> bool:
    if message.get("type", message.get("role")) not in {"human", "user"}:
        return False
    meta = message.get("additional_kwargs") or {}
    if meta.get("hide_from_ui") or message.get("name") == "summary":
        return False
    # Context middlewares preserve user metadata when moving the user text
    # to a new message ID. Only the API generates this per-invocation marker.
    if _TURN_KEY in meta:
        return meta[_TURN_KEY] == human_id
    # Compatibility with checkpoints written before the marker existed.
    mid = message.get("id")
    return isinstance(mid, str) and mid.removesuffix("__weknora_user").removesuffix("__user") == human_id


def _turn_reply(messages: list, human_id: str) -> Any:
    """Read only messages after our own human input and before the next turn."""
    active = False
    reply = None
    failed_tools: set[str] = set()
    for message in messages:
        kind = message.get("type", message.get("role"))
        if kind in {"human", "user"}:
            if active:
                break
            active = _is_turn_input(message, human_id)
        elif active and kind == "tool" and message.get("name") in _LAKE_TOOLS:
            name = message["name"]
            content = message.get("content")
            try:
                result = json.loads(content) if isinstance(content, str) else content
            except ValueError:
                result = None
            if message.get("status") == "error" or isinstance(result, dict) and result.get("error"):
                failed_tools.add(name)
            else:
                failed_tools.discard(name)
        elif active and kind in {"ai", "assistant"}:
            reply = None if message.get("tool_calls") else message.get("content")
    if failed_tools:
        raise HTTPException(502, "Data Lake tool request failed")
    if not reply:
        raise HTTPException(502, "No final reply found for this turn")
    return reply


@router.post(CHAT_PATH)
async def chat_with_digital_employee(body: ChatRequest, request: Request):
    if getattr(request.state, "auth_source", None) != AUTH_SOURCE:
        raise HTTPException(401, "Service authentication required")
    name = body.employee_id.lower().replace("_", "-")
    allowed = {n.strip().lower().replace("_", "-") for n in os.getenv("DIGITAL_EMPLOYEE_CHAT_ALLOWED_AGENT_IDS", "").split(",")}
    owner = str(request.state.user.id)
    if name not in allowed or not await asyncio.to_thread(_published, name, owner):
        raise HTTPException(404, "Digital employee not found")

    try:
        timeout = int(os.getenv("DIGITAL_EMPLOYEE_CHAT_RUN_TIMEOUT_SECONDS", "600"))
        if not 30 <= timeout <= 600:
            raise ValueError
    except ValueError as exc:
        raise HTTPException(503, "Invalid digital employee timeout") from exc

    thread_key = json.dumps(["digital-employee-chat", owner, name, body.conversation_id], ensure_ascii=False)
    thread_id = str(uuid.uuid5(uuid.NAMESPACE_URL, thread_key))
    human_id = str(uuid.uuid4())
    run = RunCreateRequest(
        assistant_id=name,
        input={"messages": [{"role": "user", "content": body.message, "id": human_id, "additional_kwargs": {_TURN_KEY: human_id}}]},
        context={
            "datalake_enabled": True,
            "thinking_enabled": False,
            "is_plan_mode": False,
            "subagent_enabled": False,
        },
        metadata={"source": "digital_employee_chat", "external_request_id": body.request_id},
        on_disconnect="cancel",
        multitask_strategy="reject",
    )
    record = await start_run(run, thread_id, request)
    try:
        async with asyncio.timeout(timeout):
            completed = await wait_for_run_completion(get_stream_bridge(request), record, request, get_run_manager(request))
    except TimeoutError as exc:
        raise HTTPException(504, "Digital employee response timed out") from exc
    if not completed:
        raise HTTPException(408, "Client disconnected")
    if record.status != RunStatus.success:
        raise HTTPException(502, "Digital employee run did not succeed")
    snapshot = await get_checkpointer(request).aget_tuple({"configurable": {"thread_id": thread_id}})
    values = snapshot.checkpoint.get("channel_values", {}) if snapshot else {}
    messages = serialize_channel_values_for_api({"messages": values.get("messages", [])})["messages"]
    return {"request_id": body.request_id, "conversation_id": body.conversation_id, "employee_id": name, "status": "succeeded", "reply": _turn_reply(messages, human_id)}
