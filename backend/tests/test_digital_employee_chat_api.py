from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.gateway.digital_employee_chat_config import DigitalEmployeeChatConfig
from app.gateway.routers import digital_employee_chat as module
from deerflow.runtime import RunStatus


def _request(api_key: str) -> Request:
    return Request(
        {
            "type": "http",
            "headers": [(b"authorization", f"Bearer {api_key}".encode())],
            "scheme": "http",
            "server": ("test", 80),
            "client": ("test", 1),
        }
    )


def _body():
    return module.DigitalEmployeeChatRequest(
        employee_id="employee",
        conversation_id="service-account-test",
        request_id="service-account-test-1",
        message="查询一条数据湖资料",
    )


@pytest.mark.asyncio
async def test_api_key_is_checked_before_data_lake_token_configuration(monkeypatch):
    api_key = "k" * 32
    monkeypatch.setattr(
        module,
        "_load_enabled_config",
        lambda: DigitalEmployeeChatConfig(
            enabled=True,
            api_key=api_key,
            datalake_platform_token="",
            allowed_agent_ids=frozenset({"employee"}),
        ),
    )

    with pytest.raises(HTTPException) as exc_info:
        await module.chat_with_digital_employee(_body(), _request("wrong"))

    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_missing_platform_token_returns_explicit_configuration_error(monkeypatch):
    api_key = "k" * 32
    monkeypatch.setattr(
        module,
        "_load_enabled_config",
        lambda: DigitalEmployeeChatConfig(
            enabled=True,
            api_key=api_key,
            datalake_platform_token="",
            allowed_agent_ids=frozenset({"employee"}),
        ),
    )

    with pytest.raises(HTTPException) as exc_info:
        await module.chat_with_digital_employee(_body(), _request(api_key))

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail["code"] == "data_lake_token_not_configured"


@pytest.mark.asyncio
async def test_verified_service_account_runs_without_browser_cookie_or_owner_header(monkeypatch):
    api_key = "k" * 32
    token = "configured-platform-token"
    user = SimpleNamespace(
        id="service-account-user",
        email="person@cnooc.com.cn",
        oauth_provider="cnooc",
        oauth_id="CNOOC-001",
        cnooc_platform_token_hash="validated-hash",
        is_disabled=False,
    )
    monkeypatch.setattr(
        module,
        "_load_enabled_config",
        lambda: DigitalEmployeeChatConfig(
            enabled=True,
            api_key=api_key,
            datalake_platform_token=token,
            allowed_agent_ids=frozenset({"employee"}),
        ),
    )
    monkeypatch.setattr(module, "resolve_bound_data_lake_user", AsyncMock(return_value=(user, object())))
    monkeypatch.setattr(module.asyncio, "to_thread", AsyncMock(return_value=[SimpleNamespace(name="employee")]))
    run_record = SimpleNamespace(task=None, status=RunStatus.success, run_id="run-1")
    start_run = AsyncMock(return_value=run_record)
    monkeypatch.setattr(module, "start_run", start_run)
    checkpoint = SimpleNamespace(aget_tuple=AsyncMock(return_value=SimpleNamespace(checkpoint={"channel_values": {}})))
    monkeypatch.setattr(module, "get_checkpointer", lambda _request: checkpoint)
    monkeypatch.setattr(module, "get_run_manager", lambda _request: object())
    monkeypatch.setattr(module, "get_stream_bridge", lambda _request: object())
    monkeypatch.setattr(
        module,
        "serialize_channel_values_for_api",
        lambda _values: {"messages": [{"type": "ai", "content": "已检索资料"}]},
    )

    request = _request(api_key)  # Deliberately no Cookie or owner-ID header.
    response = await module.chat_with_digital_employee(_body(), request)

    assert response.reply == "已检索资料"
    assert request.state.digital_employee_datalake_verified is True
    assert request.state.digital_employee_datalake_user is user
    assert request.state.digital_employee_datalake_token == token
    run_body = start_run.await_args.args[0]
    assert run_body.context == {"datalake_enabled": True}
    assert token not in str(run_body.metadata)
    assert token not in str(response.model_dump())
