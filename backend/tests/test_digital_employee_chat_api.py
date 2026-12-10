"""Service-account API tests. No upstream model, database or API secrets required."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.gateway import digital_employee_chat_config as settings
from app.gateway.auth.cnooc import hash_cnooc_platform_token
from app.gateway.auth_middleware import AuthMiddleware
from app.gateway.csrf_middleware import CSRFMiddleware
from app.gateway.routers import digital_employee_chat as api
from app.gateway.services import inject_data_lake_access_context

OWNER = "1ffeff56-7a9c-4681-972d-be72687d82bc"
BODY = {"employee_id": "team-qa", "conversation_id": "session", "request_id": "req-1", "message": "查询本月产量"}
HEADERS = {"Authorization": "Bearer " + "x" * 32}


@pytest.fixture
def integration(monkeypatch):
    monkeypatch.delenv("DIGITAL_EMPLOYEE_DATALAKE_VERIFIED_BINDING", raising=False)
    for key, value in {
        "DIGITAL_EMPLOYEE_CHAT_ENABLED": "true",
        "DIGITAL_EMPLOYEE_CHAT_API_KEY": "x" * 32,
        "DIGITAL_EMPLOYEE_CHAT_ALLOWED_AGENT_IDS": "team-qa",
        "DIGITAL_EMPLOYEE_CHAT_SERVICE_USER_ID": OWNER,
        "DIGITAL_EMPLOYEE_DATALAKE_PLATFORM_TOKEN": "bound-token",
    }.items():
        monkeypatch.setenv(key, value)
    user = SimpleNamespace(id=OWNER, is_disabled=False, cnooc_platform_token_hash=hash_cnooc_platform_token("bound-token"))
    provider = SimpleNamespace(get_user=AsyncMock(return_value=user))
    monkeypatch.setattr(settings, "get_local_provider", lambda: provider)
    monkeypatch.setattr(api, "list_team_agents", lambda: [SimpleNamespace(name="team-qa")])
    monkeypatch.setattr(api, "is_personal_agent", lambda *a, **kw: False)
    app = FastAPI()
    app.include_router(api.router)
    app.add_middleware(AuthMiddleware)
    app.add_middleware(CSRFMiddleware)
    return TestClient(app), provider


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner", "token", "disabled", "expected"),
    [(OWNER, "bound-token", False, 200), (OWNER, "changed", False, 403), ("wrong-owner", "bound-token", False, 403), (OWNER, "bound-token", True, 403), ("", "", False, 403)],
)
async def test_fixed_binding_after_browser_reauthorization(integration, monkeypatch, owner, token, disabled, expected):
    _, provider = integration
    user = provider.get_user.return_value
    user.cnooc_platform_token_hash = hash_cnooc_platform_token("new-browser-token")
    user.is_disabled = disabled
    pin = f"{owner}:{hash_cnooc_platform_token(token)}" if token else ""
    monkeypatch.setenv("DIGITAL_EMPLOYEE_DATALAKE_VERIFIED_BINDING", pin)
    request = SimpleNamespace(headers={"authorization": HEADERS["Authorization"]})
    if expected == 200:
        assert await settings.authenticate_service(request) is user
    else:
        with pytest.raises(HTTPException) as error:
            await settings.authenticate_service(request)
        assert error.value.status_code == expected


def test_rejects_wrong_key_before_account_lookup(integration):
    client, provider = integration
    response = client.post(settings.CHAT_PATH, json=BODY, headers={"X-DeerFlow-Owner-User-Id": OWNER})
    assert response.status_code == 401
    provider.get_user.assert_not_awaited()


@pytest.mark.parametrize(
    ("setting", "value", "status"),
    [
        ("DIGITAL_EMPLOYEE_CHAT_ENABLED", "false", 503),
        ("DIGITAL_EMPLOYEE_DATALAKE_PLATFORM_TOKEN", "", 503),
        ("DIGITAL_EMPLOYEE_DATALAKE_PLATFORM_TOKEN", "someone-elses-token", 403),
        ("DIGITAL_EMPLOYEE_CHAT_ALLOWED_AGENT_IDS", "other", 404),
    ],
)
def test_rejects_unavailable_grants(integration, monkeypatch, setting, value, status):
    client, _ = integration
    monkeypatch.setenv(setting, value)
    assert client.post(settings.CHAT_PATH, json=BODY, headers=HEADERS).status_code == status


@pytest.mark.parametrize("tool_name", ["datalake_smart_qa", "datalake_data_qa"])
def test_middleware_run_and_reply(integration, monkeypatch, tool_name):
    client, _ = integration
    messages = []

    async def start(body, thread_id, request):
        assert str(request.state.user.id) == OWNER
        config = {"context": dict(body.context)}
        inject_data_lake_access_context(config, request)
        assert config["context"] == {
            "datalake_enabled": True,
            "thinking_enabled": False,
            "is_plan_mode": False,
            "subagent_enabled": False,
        }
        assert body.metadata["external_request_id"] == "req-1"
        assert body.input["messages"][0]["additional_kwargs"][api._TURN_KEY] == body.input["messages"][0]["id"]
        messages.extend([body.input["messages"][0], {"type": "tool", "name": tool_name, "content": "{}"}, {"type": "ai", "content": "本轮回答"}, {"type": "human", "id": "next"}, {"type": "ai", "content": "其他轮次"}])
        return SimpleNamespace(status=api.RunStatus.success)

    monkeypatch.setattr(api, "start_run", start)
    monkeypatch.setattr(api, "get_run_manager", lambda _: object())
    monkeypatch.setattr(api, "get_stream_bridge", lambda _: object())
    monkeypatch.setattr(api, "wait_for_run_completion", AsyncMock(return_value=True))
    snapshot = SimpleNamespace(checkpoint={"channel_values": {"messages": messages}})
    monkeypatch.setattr(api, "get_checkpointer", lambda _: SimpleNamespace(aget_tuple=AsyncMock(return_value=snapshot)))
    response = client.post(settings.CHAT_PATH, json=BODY, headers={**HEADERS, "X-DeerFlow-Owner-User-Id": "other"})
    assert response.status_code == 200, response.text
    assert response.json()["reply"] == "本轮回答"


def test_failed_tool_and_missing_turn_are_not_success():
    messages = [{"type": "human", "id": "current"}, {"type": "tool", "name": "datalake_data_qa", "content": '{"error":"failed"}'}, {"type": "ai", "content": "answer"}]
    for human_id in ("current", "another"):
        with pytest.raises(HTTPException) as error:
            api._turn_reply(messages, human_id)
        assert error.value.status_code == 502


def test_replies_with_dynamic_context_in_a_shared_thread(monkeypatch):
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import END, START, MessagesState, StateGraph

    from deerflow.agents.middlewares.dynamic_context_middleware import DynamicContextMiddleware

    context = DynamicContextMiddleware()
    monkeypatch.setattr(context, "_build_full_reminder", lambda: ("date", "memory"))
    answers = iter(["first answer", "second answer"])

    def answer(state):
        receipt = ToolMessage(content='{"status":"done"}', name="datalake_data_qa", tool_call_id="lookup")
        return {"messages": [receipt, AIMessage(content=next(answers))]}

    builder = StateGraph(MessagesState)
    builder.add_node("context", lambda state: context._inject(state) or {})
    builder.add_node("answer", answer)
    builder.add_edge(START, "context")
    builder.add_edge("context", "answer")
    builder.add_edge("answer", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "lake-reply-test"}}
    for turn_id in ("first", "second"):
        graph.invoke({"messages": [HumanMessage(content="same question", id=turn_id)]}, config)

    messages = api.serialize_channel_values_for_api(graph.get_state(config).values)["messages"]
    assert {m["id"] for m in messages if m["type"] == "human"} == {"first__memory", "first__user", "second"}
    assert api._turn_reply(messages, "first") == "first answer"
    assert api._turn_reply(messages, "second") == "second answer"
    with pytest.raises(HTTPException) as error:
        api._turn_reply([m for m in messages if m.get("content") != "first answer"], "first")
    assert error.value.status_code == 502


def test_reply_after_date_and_knowledge_scope_rewrite():
    from langchain_core.messages import AIMessage, ToolMessage
    from langgraph.graph.message import add_messages

    from app.gateway.services import normalize_input
    from deerflow.agents.middlewares.dynamic_context_middleware import DynamicContextMiddleware
    from deerflow.agents.middlewares.weknora_scope_middleware import WeKnoraScopeMiddleware

    history = []
    for turn, reply in [("one", "first"), ("two", "second")]:
        raw = {"role": "user", "name": "user-input", "content": "same question", "id": turn, "additional_kwargs": {api._TURN_KEY: turn}}
        (human,) = normalize_input({"messages": [raw]})["messages"]
        history = add_messages(history, [human])
        history = add_messages(history, DynamicContextMiddleware._make_reminder_and_user_messages(human, "date"))
        update = WeKnoraScopeMiddleware()._inject({"messages": history}, SimpleNamespace(context={}))
        history = add_messages(history, update["messages"])
        history = add_messages(
            history,
            [
                AIMessage(content="", tool_calls=[{"name": "datalake_data_qa", "args": {}, "id": turn}]),
                ToolMessage(content='{"status":"done"}', name="datalake_data_qa", tool_call_id=turn),
                AIMessage(content=reply),
            ],
        )
    rows = api.serialize_channel_values_for_api({"messages": history})["messages"]
    assert [row["type"] for row in rows[:6]] == ["system", "system", "human", "ai", "tool", "ai"]
    assert rows[2]["id"] == "one__user__weknora_user"
    assert api._turn_reply(rows, "one") == "first"
    assert api._turn_reply(rows, "two") == "second"
    rows[2]["id"] = "opaque-id"
    assert api._turn_reply(rows, "one") == "first"
    for missing in ("first", "second"):
        with pytest.raises(HTTPException) as error:
            api._turn_reply([m for m in rows if m.get("content") != missing], "one" if missing == "first" else "two")
        assert error.value.status_code == 502
    rows[2]["additional_kwargs"].pop(api._TURN_KEY)
    with pytest.raises(HTTPException):
        api._turn_reply(rows, "one")
