"""Secure CNOOC DataLake adapters for question answering.

``datalake_smart_qa`` uses the DataLake Retrieve API and returns only ranked
source chunks for the DeerFlow model to analyze. Unified structured data and
independent master data search use internal AppForge SSE workflows. Credentials and workflow
identity inputs are resolved only from server-side configuration; the
model-visible tool schema contains only the business question.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from collections.abc import Iterable, Mapping
from copy import deepcopy
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import httpx
from langchain.tools import tool

from deerflow.config import get_app_config
from deerflow.config.datalake_tools import RETIRED_DATALAKE_TOOL_NAMES
from deerflow.runtime.datalake_policy import ACCESS_HINT
from deerflow.runtime.user_context import resolve_runtime_user_id
from deerflow.tools.types import Runtime

from .data_qa_progress import DataQAProgress
from .data_qa_stream import DataQAStreamError, collect_data_qa_stream

logger = logging.getLogger(__name__)

_DEFAULT_API_URL = "http://10.77.124.142:9080"
_DEFAULT_TIMEOUT_S = 180.0
_DEFAULT_RETRIEVE_API_URL = "http://10.77.124.142:15955/rag/internal/v1/Retrieve"
_DEFAULT_RETRIEVE_TIMEOUT_S = 30.0
_OUTPUT_CHAR_LIMIT = 10_000
_ANSWER_CHAR_LIMIT = 5_000
_KNOWLEDGE_CHAR_LIMIT = 600
_MAX_KNOWLEDGE_ITEMS = 5
_MAX_PROGRESS_ITEMS = 10
_PROGRESS_CHAR_LIMIT = 1_200
_MAX_THINKING_ITEMS = 4
_THINKING_CHAR_LIMIT = 400
_RETRIEVE_CHUNK_CHAR_LIMIT = 3_000
_MAX_RETRIEVE_CHUNKS = 10

# AppForge can return image-preview URLs whose paths contain Chinese document
# names and spaces. Normalize only the reviewed source URL, then point Markdown
# at the authenticated same-origin Gateway proxy. Browsers must not load the raw
# HTTP-only DataLake endpoint from an HTTPS DeerFlow page.
_IMAGE_PREVIEW_URL_RE = re.compile(
    r"https?://[^\s<>'\"`]+/img-preview/[^\r\n<>'\"`]+?"
    r"\.(?:avif|gif|jpe?g|png|webp)(?:[?#][^\s<>'\"`]*)?",
    re.IGNORECASE,
)
_IMAGE_PREVIEW_PATH_SAFE = "/%:@!$&'()*+,;=-._~"
_IMAGE_PREVIEW_QUERY_SAFE = "=&%:/?@!$'()*+,;,-._~"
_IMAGE_PREVIEW_SCHEME = "http"
_IMAGE_PREVIEW_HOST = "10.77.124.142"
_IMAGE_PREVIEW_PORT = 30900
_IMAGE_PREVIEW_PROXY_PATH = "/api/datalake/image-preview?src="
_missing_config_warned: set[str] = set()

_TOOL_DEFAULTS: dict[str, dict[str, str]] = {
    "datalake_smart_qa": {
        "app_id": "app-p2cpu4dn",
        "app_id_env": "APPFORGE_SMART_QA_APP_ID",
        "conversation_prefix": "ApiKeyAgent_",
        "conversation_prefix_env": "APPFORGE_SMART_QA_CONVERSATION_PREFIX",
        "timeout_env": "APPFORGE_SMART_QA_TIMEOUT_SECONDS",
        "hytoken_env": "APPFORGE_SMART_QA_HYTOKEN",
        "hyaccount_env": "APPFORGE_SMART_QA_HYACCOUNT",
    },
    "datalake_data_qa": {
        "app_id": "app-v16p2syh",
        "app_id_env": "APPFORGE_DATA_QA_APP_ID",
        "conversation_prefix": "SquareWorkflow_",
        "conversation_prefix_env": "APPFORGE_DATA_QA_CONVERSATION_PREFIX",
        "timeout_env": "APPFORGE_DATA_QA_TIMEOUT_SECONDS",
    },
    "datalake_md_search": {
        "app_id": "app-1qdkpgka",
        "app_id_env": "APPFORGE_MD_SEARCH_APP_ID",
        "conversation_prefix": "SquareWorkflow_",
        "conversation_prefix_env": "APPFORGE_MD_SEARCH_CONVERSATION_PREFIX",
        "timeout_env": "APPFORGE_MD_SEARCH_TIMEOUT_SECONDS",
        "hytoken_env": "APPFORGE_MD_SEARCH_HYTOKEN",
        "hyaccount_env": "APPFORGE_MD_SEARCH_HYACCOUNT",
    },
}

# These are the only AppForge workflows coupled to the user's Data Lake toggle.
# ``datalake_md_search`` deliberately is not here: it is an independently
# configured master-data service and must remain available when that toggle is
# disabled. Keep this separate from ``DATALAKE_TOOL_NAMES`` to avoid importing
# the tool registry into this provider module.
_DATALAKE_CONTEXT_GATED_APPFORGE_TOOLS = frozenset({"datalake_data_qa"})


def _tool_defaults(tool_name: str) -> dict[str, str]:
    try:
        return _TOOL_DEFAULTS[tool_name]
    except KeyError as exc:
        raise ValueError(f"Unsupported AppForge tool: {tool_name}") from exc


def _tool_extra(tool_name: str) -> dict[str, Any]:
    config = get_app_config().get_tool_config(tool_name)
    if config is None:
        return {}
    extra = config.model_extra or {}
    return extra if isinstance(extra, dict) else {}


def _get_string(
    tool_name: str,
    key: str,
    env_names: str | Iterable[str] | None = None,
    default: str | None = None,
) -> str | None:
    value = _tool_extra(tool_name).get(key) if key else None
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(env_names, str):
        env_names = (env_names,)
    for env_name in env_names or ():
        env_value = os.getenv(env_name)
        if env_value and env_value.strip():
            return env_value.strip()
    return default


def _get_bool(tool_name: str, key: str, env_name: str, default: bool) -> bool:
    value = _tool_extra(tool_name).get(key)
    if value is None:
        value = os.getenv(env_name)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _get_int(tool_name: str, key: str, env_name: str, default: int, *, minimum: int = 1, maximum: int = 50) -> int:
    value = _tool_extra(tool_name).get(key)
    if value is None:
        value = os.getenv(env_name)
    try:
        return min(maximum, max(minimum, int(value))) if value is not None else default
    except (TypeError, ValueError):
        logger.warning("Invalid DataLake Retrieve %s for %s; using %s", key, tool_name, default)
        return default


def _get_float(tool_name: str, key: str, env_name: str, default: float, *, minimum: float = 0.0, maximum: float = 1.0) -> float:
    value = _tool_extra(tool_name).get(key)
    if value is None:
        value = os.getenv(env_name)
    try:
        return min(maximum, max(minimum, float(value))) if value is not None else default
    except (TypeError, ValueError):
        logger.warning("Invalid DataLake Retrieve %s for %s; using %s", key, tool_name, default)
        return default


def _get_string_list(tool_name: str, key: str, env_name: str) -> list[str]:
    value = _tool_extra(tool_name).get(key)
    if value is None:
        value = os.getenv(env_name)
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _get_timeout(tool_name: str) -> float:
    defaults = _tool_defaults(tool_name)
    value = _tool_extra(tool_name).get("timeout_seconds")
    if value is None:
        value = _get_string(
            tool_name,
            "",
            (defaults["timeout_env"], "APPFORGE_TIMEOUT_SECONDS"),
        )
    try:
        return max(1.0, float(value) if value is not None else _DEFAULT_TIMEOUT_S)
    except (TypeError, ValueError):
        logger.warning(
            "Invalid AppForge timeout for %s; using %.1f seconds",
            tool_name,
            _DEFAULT_TIMEOUT_S,
        )
        return _DEFAULT_TIMEOUT_S


def _retrieve_timeout(tool_name: str) -> float:
    value = _tool_extra(tool_name).get("retrieve_timeout_seconds")
    if value is None:
        value = os.getenv("DATALAKE_RETRIEVE_TIMEOUT_SECONDS")
    try:
        return max(1.0, float(value) if value is not None else _DEFAULT_RETRIEVE_TIMEOUT_S)
    except (TypeError, ValueError):
        logger.warning("Invalid DataLake Retrieve timeout for %s; using %.1f seconds", tool_name, _DEFAULT_RETRIEVE_TIMEOUT_S)
        return _DEFAULT_RETRIEVE_TIMEOUT_S


def _api_url(tool_name: str) -> str:
    env = "APPFORGE_DATA_QA_API_URL" if tool_name == "datalake_data_qa" else "APPFORGE_API_URL"
    value = _get_string(tool_name, "api_url", env, _DEFAULT_API_URL)
    return (value or _DEFAULT_API_URL).rstrip("/")


def _app_id(tool_name: str) -> str:
    defaults = _tool_defaults(tool_name)
    return _get_string(tool_name, "app_id", defaults["app_id_env"], defaults["app_id"]) or defaults["app_id"]


def _api_key(tool_name: str) -> str | None:
    if tool_name == "datalake_data_qa":
        value = _get_string(tool_name, "api_key", "APPFORGE_DATA_QA_API_KEY")
        return value if value and not value.startswith("$") else None
    return _get_string(tool_name, "api_key", "APPFORGE_API_KEY")


def _conversation_prefix(tool_name: str) -> str:
    defaults = _tool_defaults(tool_name)
    return (
        _get_string(
            tool_name,
            "conversation_prefix",
            defaults["conversation_prefix_env"],
            defaults["conversation_prefix"],
        )
        or defaults["conversation_prefix"]
    )


def _runtime_thread_id(runtime: object | None) -> str:
    context = getattr(runtime, "context", None)
    if isinstance(context, dict) and context.get("thread_id"):
        return str(context["thread_id"])
    config = getattr(runtime, "config", None)
    if isinstance(config, dict):
        configurable = config.get("configurable")
        if isinstance(configurable, dict) and configurable.get("thread_id"):
            return str(configurable["thread_id"])
    return ""


def _conversation_id(tool_name: str, runtime: object | None) -> str:
    """Derive an opaque, stable AppForge conversation id for one tool/thread."""

    user_id = resolve_runtime_user_id(runtime)
    thread_id = _runtime_thread_id(runtime)
    if thread_id:
        seed = f"{tool_name}:{user_id}:{thread_id}"
        identifier = uuid.uuid5(uuid.NAMESPACE_URL, seed)
    else:
        identifier = uuid.uuid4()
    return f"{_conversation_prefix(tool_name)}{identifier}"


def _get_inputs(tool_name: str) -> dict[str, str]:
    if tool_name == "datalake_data_qa":
        # The new workflow's reviewed contract has no delegated identity input.
        # Never inherit the common or another tool's token/account/extra inputs.
        return {"hytoken": "", "hyaccount": ""}
    defaults = _tool_defaults(tool_name)
    extra = _tool_extra(tool_name)
    configured = extra.get("inputs")
    inputs = configured if isinstance(configured, dict) else {}
    hytoken = _get_string(
        tool_name,
        "hytoken",
        (defaults["hytoken_env"], "APPFORGE_HYTOKEN"),
        "",
    )
    hyaccount = _get_string(
        tool_name,
        "hyaccount",
        (defaults["hyaccount_env"], "APPFORGE_HYACCOUNT"),
        "",
    )
    return {
        **{str(key): str(value) for key, value in inputs.items() if value is not None},
        "hytoken": hytoken or "",
        "hyaccount": hyaccount or "",
    }


def _headers(api_key: str, platform_token: str | None = None) -> dict[str, str]:
    authorization = api_key if api_key.lower().startswith("bearer ") else f"Bearer {api_key}"
    headers = {
        "Authorization": authorization,
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    if platform_token:
        headers["Cookie"] = _platform_token_cookie_header(platform_token)
    return headers


def _platform_token_cookie_header(token: str) -> str:
    """Build the same-origin platform Cookie header without accepting injection."""
    normalized = token.strip()
    if not normalized or any(char in normalized for char in (";", "\r", "\n")):
        raise ValueError("invalid_datalake_platform_token")
    return f"cnooc.platform_token={normalized}"


def _iter_sse_events(response: httpx.Response) -> Iterable[dict[str, Any]]:
    for line in response.iter_lines():
        if isinstance(line, bytes):
            line = line.decode("utf-8", errors="replace")
        if not line or not line.startswith("data:"):
            continue
        raw = line.removeprefix("data:").strip()
        if not raw or raw == "[DONE]":
            continue
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            logger.debug("Skipping malformed AppForge SSE event")
            continue
        if isinstance(event, dict):
            yield event


def _parse_knowledge(content: Any) -> list[dict[str, str]]:
    if isinstance(content, str):
        try:
            data = json.loads(content)
        except json.JSONDecodeError:
            data = [{"content": content}]
    else:
        data = content
    if not isinstance(data, list):
        return []

    normalized: list[dict[str, str]] = []
    for item in data[:_MAX_KNOWLEDGE_ITEMS]:
        if not isinstance(item, dict):
            continue
        normalized.append(
            {
                "chunk_id": str(item.get("chunk_id") or item.get("id") or ""),
                "document_name": str(item.get("document_name") or item.get("knowledge_filename") or item.get("knowledge_title") or ""),
                "content": str(item.get("content") or "")[:_KNOWLEDGE_CHAR_LIMIT],
            }
        )
    return normalized


def _workflow_text(event: dict[str, Any]) -> tuple[str, str]:
    data = event.get("data")
    if not isinstance(data, dict):
        return "", ""
    text = data.get("text")
    if text is None:
        text = data.get("answer") or data.get("content")
    return str(text or ""), str(data.get("node_type") or "")


def _stream_invoke(
    tool_name: str,
    payload: dict[str, Any],
    *,
    platform_token: str | None = None,
    on_progress=None,
) -> dict[str, Any]:
    api_key = _api_key(tool_name)
    if not api_key:
        raise ValueError("missing_api_key")

    answer_parts: list[str] = []
    workflow_answer_parts: list[str] = []
    progress: list[str] = []
    thinking: list[str] = []
    knowledge: list[dict[str, str]] = []
    interrupt: dict[str, Any] | None = None
    usage: dict[str, Any] = {}
    status = ""

    endpoint = f"{_api_url(tool_name)}/appforge/openapi/v1/InvokeApp/{payload['id']}"
    with httpx.Client(
        timeout=_get_timeout(tool_name),
        trust_env=_get_bool(tool_name, "trust_env", "APPFORGE_TRUST_ENV", False),
    ) as client:
        with client.stream(
            "POST",
            endpoint,
            headers=_headers(api_key, platform_token if tool_name == "datalake_data_qa" else None),
            json=payload,
        ) as response:
            if response.is_error and tool_name != "datalake_data_qa":
                response.read()
            response.raise_for_status()
            if tool_name == "datalake_data_qa":
                return collect_data_qa_stream(response, parse_knowledge=_parse_knowledge, on_progress=on_progress)
            for event in _iter_sse_events(response):
                extra = event.get("xx_ceai_extra_data")
                if isinstance(extra, dict):
                    usage = {key: extra.get(key) for key in ("inputToken", "outputToken", "totalToken") if extra.get(key) is not None}
                    status = str(extra.get("status") or status)

                event_type = event.get("type")
                workflow_event = event.get("event")
                if event_type == "thinking":
                    text = str(event.get("content") or "").strip()
                    if text:
                        thinking.append(text[:_THINKING_CHAR_LIMIT])
                elif event_type == "knowledge":
                    knowledge.extend(_parse_knowledge(event.get("content")))
                elif event_type == "answer":
                    answer_parts.append(str(event.get("content") or ""))
                elif event_type == "done":
                    status = status or "done"
                elif workflow_event == "answer":
                    text, node_type = _workflow_text(event)
                    if text.strip():
                        progress.append(text.strip())
                        if node_type == "end":
                            workflow_answer_parts.append(text)
                elif workflow_event == "workflow_interrupt":
                    data = event.get("data")
                    if isinstance(data, dict):
                        outputs = data.get("outputs")
                        interrupt = outputs if isinstance(outputs, dict) else data
                        status = str(data.get("status") or "interrupted")
                    else:
                        status = "interrupted"
                elif workflow_event == "workflow_finished":
                    data = event.get("data")
                    if isinstance(data, dict):
                        outputs = data.get("outputs")
                        if isinstance(outputs, dict) and outputs.get("output"):
                            answer_parts.append(str(outputs["output"]))
                        status = str(data.get("status") or status or "finished")

    answer = "".join(answer_parts).strip() or "".join(workflow_answer_parts).strip()
    truncated = len(answer) > _ANSWER_CHAR_LIMIT or len(knowledge) > _MAX_KNOWLEDGE_ITEMS
    answer = answer[:_ANSWER_CHAR_LIMIT]
    progress_text = "\n".join(progress[-_MAX_PROGRESS_ITEMS:])[-_PROGRESS_CHAR_LIMIT:]
    return {
        "answer": answer,
        "knowledge": knowledge[:_MAX_KNOWLEDGE_ITEMS],
        "thinking": thinking[-_MAX_THINKING_ITEMS:],
        "progress": progress_text,
        "interrupt": interrupt,
        "status": status,
        "usage": usage,
        "truncated": truncated,
    }


def _encoded_length(value: dict[str, Any]) -> int:
    return len(json.dumps(value, ensure_ascii=False, indent=2))


def _fit_output_budget(result: dict[str, Any]) -> dict[str, Any]:
    """Keep a valid JSON envelope inline and below the global tool budget."""

    fitted = deepcopy(result)
    if _encoded_length(fitted) <= _OUTPUT_CHAR_LIMIT:
        return fitted
    fitted["truncated"] = True
    fitted["thinking"] = []
    fitted["progress"] = str(fitted.get("progress") or "")[:400]
    fitted["usage"] = {}
    if _encoded_length(fitted) <= _OUTPUT_CHAR_LIMIT:
        return fitted
    knowledge = fitted.get("knowledge")
    if isinstance(knowledge, list):
        for item in knowledge:
            if isinstance(item, dict):
                item["content"] = str(item.get("content") or "")[:200]
    fitted["answer"] = str(fitted.get("answer") or "")[:3_000]
    fitted["interrupt"] = None
    while isinstance(fitted.get("knowledge"), list) and fitted["knowledge"] and _encoded_length(fitted) > _OUTPUT_CHAR_LIMIT:
        fitted["knowledge"].pop()
    if _encoded_length(fitted) > _OUTPUT_CHAR_LIMIT:
        fitted["answer"] = str(fitted.get("answer") or "")[:1_000]
    return fitted


def _encode_image_preview_url(match: re.Match[str]) -> str:
    """Encode and proxy only the reviewed DataLake image-preview origin."""

    raw_url = match.group(0)
    try:
        parsed = urlsplit(raw_url)
        if (
            parsed.scheme.lower() != _IMAGE_PREVIEW_SCHEME
            or parsed.hostname != _IMAGE_PREVIEW_HOST
            or parsed.port != _IMAGE_PREVIEW_PORT
            or parsed.username is not None
            or parsed.password is not None
            or not parsed.path.startswith("/img-preview/")
        ):
            return raw_url
        normalized = urlunsplit(
            (
                parsed.scheme,
                parsed.netloc,
                quote(parsed.path, safe=_IMAGE_PREVIEW_PATH_SAFE),
                quote(parsed.query, safe=_IMAGE_PREVIEW_QUERY_SAFE),
                quote(parsed.fragment, safe=_IMAGE_PREVIEW_QUERY_SAFE),
            )
        )
        return _IMAGE_PREVIEW_PROXY_PATH + quote(normalized, safe="")
    except ValueError:
        return raw_url


def _normalize_image_preview_urls(value: Any) -> Any:
    """Normalize image-preview URLs anywhere in a structured tool result."""

    if isinstance(value, str):
        return _IMAGE_PREVIEW_URL_RE.sub(_encode_image_preview_url, value)
    if isinstance(value, list):
        return [_normalize_image_preview_urls(item) for item in value]
    if isinstance(value, dict):
        return {key: _normalize_image_preview_urls(item) for key, item in value.items()}
    return value


def _safe_json(value: dict[str, Any]) -> str:
    return json.dumps(_fit_output_budget(_normalize_image_preview_urls(value)), ensure_ascii=False, indent=2)


def _retrieve_config_error(tool_name: str) -> str | None:
    if not _get_string(tool_name, "retrieve_api_url", "DATALAKE_RETRIEVE_API_URL", _DEFAULT_RETRIEVE_API_URL):
        return "missing_retrieve_api_url"
    if not _get_string(tool_name, "project_id", "DATALAKE_RETRIEVE_PROJECT_ID"):
        return "missing_retrieve_project_id"
    if not _get_string_list(tool_name, "document_store_ids", "DATALAKE_RETRIEVE_DOCUMENT_STORE_IDS"):
        return "missing_retrieve_document_store_ids"
    return None


def _retrieve_payload(tool_name: str, query: str) -> dict[str, Any]:
    retrieval_type = (_get_string(tool_name, "retrieve_type", "DATALAKE_RETRIEVE_TYPE", "Hybrid") or "Hybrid").title()
    if retrieval_type not in {"Hybrid", "Fulltext", "Vector"}:
        raise ValueError("invalid_retrieve_type")
    retrieval_type = "FullText" if retrieval_type == "Fulltext" else retrieval_type
    score_threshold_enabled = _get_bool(tool_name, "score_threshold_enabled", "DATALAKE_RETRIEVE_SCORE_THRESHOLD_ENABLED", False)
    payload: dict[str, Any] = {
        "projectID": _get_string(tool_name, "project_id", "DATALAKE_RETRIEVE_PROJECT_ID"),
        "documentStoreIDs": _get_string_list(tool_name, "document_store_ids", "DATALAKE_RETRIEVE_DOCUMENT_STORE_IDS"),
        "documentIDs": _get_string_list(tool_name, "document_ids", "DATALAKE_RETRIEVE_DOCUMENT_IDS"),
        "query": query.strip(),
        "type": retrieval_type,
        "extra_data": _tool_extra(tool_name).get("extra_data") if isinstance(_tool_extra(tool_name).get("extra_data"), dict) else {},
        "rerankingEnabled": _get_bool(tool_name, "reranking_enabled", "DATALAKE_RETRIEVE_RERANKING_ENABLED", False),
        "topK": _get_int(tool_name, "top_k", "DATALAKE_RETRIEVE_TOP_K", _MAX_RETRIEVE_CHUNKS, maximum=_MAX_RETRIEVE_CHUNKS),
        "scoreThresholdEnabled": score_threshold_enabled,
    }
    if retrieval_type == "Hybrid":
        payload["weight"] = _get_float(tool_name, "weight", "DATALAKE_RETRIEVE_WEIGHT", 0.5)
    if score_threshold_enabled:
        payload["scoreThreshold"] = _get_float(tool_name, "score_threshold", "DATALAKE_RETRIEVE_SCORE_THRESHOLD", 0.0)
    return payload


def _normalize_retrieve_chunks(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    chunks: list[dict[str, Any]] = []
    for item in value[:_MAX_RETRIEVE_CHUNKS]:
        if not isinstance(item, dict):
            continue
        chunk: dict[str, Any] = {
            "chunk_id": str(item.get("id") or ""),
            "document_id": str(item.get("documentID") or ""),
            "document_store_id": str(item.get("documentStoreID") or ""),
            "document_name": str(item.get("documentName") or ""),
            "document_store_name": str(item.get("documentStoreName") or ""),
            "file_uuid": str(item.get("fileUUID") or ""),
            "type": str(item.get("type") or "text"),
            "content": str(item.get("content") or "")[:_RETRIEVE_CHUNK_CHAR_LIMIT],
        }
        score = item.get("score")
        if isinstance(score, (int, float)) and not isinstance(score, bool):
            chunk["score"] = score
        chunks.append(chunk)
    return chunks


def _retrieve_invoke(tool_name: str, query: str, *, platform_token: str) -> dict[str, Any]:
    endpoint = _get_string(tool_name, "retrieve_api_url", "DATALAKE_RETRIEVE_API_URL", _DEFAULT_RETRIEVE_API_URL)
    assert endpoint is not None
    with httpx.Client(
        timeout=_retrieve_timeout(tool_name),
        trust_env=_get_bool(tool_name, "trust_env", "DATALAKE_RETRIEVE_TRUST_ENV", False),
    ) as client:
        response = client.post(
            endpoint,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Cookie": _platform_token_cookie_header(platform_token),
            },
            json=_retrieve_payload(tool_name, query),
        )
        response.raise_for_status()
        result = response.json()
    if not isinstance(result, dict):
        raise ValueError("invalid_retrieve_response")
    return {
        "query": str(result.get("query") or query.strip()),
        "chunks": _normalize_retrieve_chunks(result.get("retrieveChunks")),
        "retrieval": {
            "id": str(result.get("id") or ""),
            "type": str(result.get("type") or ""),
            "strategy": result.get("strategy") if isinstance(result.get("strategy"), dict) else {},
        },
        "truncated": len(result.get("retrieveChunks") or []) > _MAX_RETRIEVE_CHUNKS,
    }


def _safe_retrieve_json(value: dict[str, Any]) -> str:
    """Keep source-rich Retrieve results below the inline tool-output budget."""

    fitted = _normalize_image_preview_urls(deepcopy(value))
    if _encoded_length(fitted) <= _OUTPUT_CHAR_LIMIT:
        return json.dumps(fitted, ensure_ascii=False, indent=2)
    fitted["truncated"] = True
    chunks = fitted.get("chunks")
    if isinstance(chunks, list):
        for chunk in chunks:
            if isinstance(chunk, dict):
                chunk["content"] = str(chunk.get("content") or "")[:600]
    while isinstance(fitted.get("chunks"), list) and _encoded_length(fitted) > _OUTPUT_CHAR_LIMIT:
        fitted["chunks"].pop()
    return json.dumps(fitted, ensure_ascii=False, indent=2)


def _invoke_retrieve_tool(query: str, runtime: object | None) -> str:
    runtime_context = getattr(runtime, "context", None)
    if not isinstance(runtime_context, Mapping) or runtime_context.get("datalake_enabled") is not True:
        return json.dumps({"error": ACCESS_HINT, "code": "datalake_disabled", "retryable": False})
    platform_token = runtime_context.get("datalake_platform_token")
    if not isinstance(platform_token, str) or not platform_token.strip():
        return json.dumps({"error": "DataLake authorization is unavailable for this run", "code": "datalake_auth_missing", "retryable": False})
    if not query.strip():
        return json.dumps({"error": "query is required", "code": "invalid_query"})

    config_error = _retrieve_config_error("datalake_smart_qa")
    if config_error:
        logger.warning("DataLake Retrieve configuration is incomplete: %s", config_error)
        return json.dumps({"error": "DataLake Retrieve is not configured", "code": config_error, "retryable": False})
    try:
        return _safe_retrieve_json(_retrieve_invoke("datalake_smart_qa", query, platform_token=platform_token))
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        logger.error("DataLake Retrieve was rejected with HTTP %s", status_code)
        return json.dumps({"error": "DataLake Retrieve request was rejected", "code": f"http_{status_code}", "retryable": status_code >= 500 or status_code == 429})
    except (httpx.HTTPError, ValueError) as exc:
        # Do not log request objects or headers: the request carries the
        # bearer-equivalent platform token in its Cookie header.
        logger.error("DataLake Retrieve request failed (%s)", type(exc).__name__)
        return json.dumps({"error": "DataLake Retrieve request failed", "code": type(exc).__name__, "retryable": True})


def _invoke_tool(tool_name: str, query: str, runtime: object | None) -> str:
    if tool_name in RETIRED_DATALAKE_TOOL_NAMES:
        return json.dumps({"code": "datalake_tool_migrated", "error": "This tool was retired. Use datalake_data_qa only when enabled for the current run.", "retryable": False})
    runtime_context = getattr(runtime, "context", None)
    if tool_name in _DATALAKE_CONTEXT_GATED_APPFORGE_TOOLS and (not isinstance(runtime_context, Mapping) or runtime_context.get("datalake_enabled") is not True):
        return json.dumps(
            {
                "error": ACCESS_HINT,
                "code": "datalake_disabled",
                "retryable": False,
            }
        )
    platform_token = runtime_context.get("datalake_platform_token") if isinstance(runtime_context, Mapping) else None
    if tool_name in _DATALAKE_CONTEXT_GATED_APPFORGE_TOOLS and (not isinstance(platform_token, str) or not platform_token.strip()):
        return json.dumps({"error": "DataLake authorization is unavailable for this run", "code": "datalake_auth_missing", "retryable": False})
    if not query.strip():
        return json.dumps({"error": "query is required", "code": "invalid_query"})
    if not _api_key(tool_name):
        if tool_name not in _missing_config_warned:
            _missing_config_warned.add(tool_name)
            logger.warning("AppForge authentication is not configured for %s", tool_name)
        return json.dumps(
            {
                "error": "AppForge authentication is not configured",
                "code": "missing_api_key",
            }
        )

    payload = {
        "id": _app_id(tool_name),
        "inputs": _get_inputs(tool_name),
        "query": query.strip(),
        "conversationId": _conversation_id(tool_name, runtime),
    }
    progress = DataQAProgress(runtime) if tool_name == "datalake_data_qa" else None
    try:
        if progress:
            progress.emit("waiting")
            result = _stream_invoke(tool_name, payload, platform_token=platform_token, on_progress=progress.emit)
            output = _safe_json(result)
            progress.emit({"interrupted": "clarification", "empty": "empty"}.get(result.get("status"), "completed"))
            return output
        return _safe_json(_stream_invoke(tool_name, payload, platform_token=platform_token))
    except asyncio.CancelledError:
        if progress:
            progress.emit("cancelled")
        raise
    except DataQAStreamError as exc:
        if progress:
            progress.emit("failed")
        logger.warning("Data QA stream was not accepted: %s", exc.code)
        return json.dumps({"error": "Data QA response was not accepted; do not invent results or automatically replay the workflow", "code": exc.code, "status": "failed", "retryable": False})
    except httpx.HTTPStatusError as exc:
        if progress:
            progress.emit("failed")
        status_code = exc.response.status_code
        logger.error(
            "AppForge tool %s was rejected with HTTP %s",
            tool_name,
            status_code,
        )
        return json.dumps(
            {
                "error": "AppForge request was rejected",
                "code": f"http_{status_code}",
                "retryable": status_code >= 500 or status_code == 429,
            }
        )
    except Exception as exc:
        if progress:
            progress.emit("timeout" if isinstance(exc, httpx.TimeoutException) else "failed")
        # Exception text/tracebacks can contain upstream bodies or identity data.
        logger.error("AppForge tool %s request failed (%s)", tool_name, type(exc).__name__)
        return json.dumps(
            {
                "error": "AppForge request failed",
                "code": type(exc).__name__,
                "retryable": tool_name != "datalake_data_qa",
            }
        )


@tool("datalake_smart_qa", parse_docstring=True)
def datalake_smart_qa_tool(runtime: Runtime, query: str) -> str:
    """Retrieve narrative well-engineering evidence from the enterprise DataLake.

    Use this for document, report, well-history, geology, completion, and other
    narrative questions. Use datalake_data_qa for table fields, record lists,
    named KPIs, plans, actuals, rankings, rates, or totals.
    Users need not name DataLake: "查 NB27-1-1 的井史" or "检索某油田的完井报告"
    are examples, not a keyword whitelist. Infer the retrieval need from the full
    conversation, including casing programs and wellbore structure questions. Uploaded-file-only
    analysis and general explanations are not retrieval requests.

    This tool returns ranked source chunks only. Analyze and summarize those
    chunks yourself, identify uncertainty when the evidence is incomplete, and
    cite the returned document names. Do not state that the retrieval service
    generated the final answer.

    When the result contains an ``/api/datalake/image-preview?src=...`` URL and
    the user requests an image or original illustration, render that same-origin
    proxy URL in the final answer with Markdown image syntax, for example
    ``![NB27-1-1 wellbore structure](/api/datalake/image-preview?src=...)``.
    Retain its percent encoding and do not substitute the raw DataLake URL. Do
    not use bash, curl, ``present_files``, ``--noproxy '*'``, or a generated
    replacement chart for that source image.

    Args:
        query: The user's complete DataLake document question.
    """

    return _invoke_retrieve_tool(query, runtime)


@tool("datalake_data_qa", parse_docstring=True)
def datalake_data_qa_tool(runtime: Runtime, query: str) -> str:
    """查询企业数据湖中的结构化业务数据。

    统一负责主数据问答、产量、指标和明细问答，包括公司/油气田/区块/井
    的数量、清单、归属关系。用户无需明确说“数据湖”：例如“天津公司有多少气田”
    “某油田上个月产量是多少”“列出某平台的生产明细”，均属于本工具范围。
    这些例子不构成关键词白名单。根据完整上下文判断，支持“是什么”“是多少”
    以及省略式追问；具体井的套管程序等属性可先查询，缺少记录时结合文档检索。
    仍须当前运行的数据湖访问授权；仅分析上传文件不需要调用本工具。
    也适用于表字段、记录明细与列表、井/平台/油气田属性、筛选、统计汇总、
    指标、排名、比较、比率及时间序列问题。保留完整问题中的时间范围、
    筛选条件、字段、单位和排序要求。文档、报告及井史等非结构化资料
    使用 datalake_smart_qa。上游要求澄清或返回候选项时，展示给用户并
    等待补充，不擅自选择；上游无数据或失败时不得编造结果。

    Args:
        query: 用户完整的结构化数据或指标问题。
    """

    return _invoke_tool("datalake_data_qa", query, runtime)


@tool("datalake_md_search", parse_docstring=True)
def datalake_md_search_tool(runtime: Runtime, query: str) -> str:
    """Query exploration and production master data and ownership relationships.

    Use this only for companies, branches or operating organizations, oil and
    gas fields, blocks, and wells: their ownership, object lists, and counts.
    It can answer how many objects exist, which fields belong to a company or
    branch, which company or branch owns a field/block/well, and which wells
    belong to a field or block.

    Do not use this for production, KPIs, trends, reports, calculations,
    unstructured-document questions, arbitrary SQL, or unregistered complex
    business-relationship inference. Use datalake_data_qa or datalake_smart_qa
    as appropriate for those requests.

    This service is independently configured and remains available when the
    user's Data Lake toggle is disabled.

    Args:
        query: The user's complete master-data ownership, list, or count question.
    """

    return _invoke_tool("datalake_md_search", query, runtime)
