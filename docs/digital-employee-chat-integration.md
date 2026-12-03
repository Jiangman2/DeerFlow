# Digital Employee Chat Integration

This document describes the synchronous JSON API for calling a published DeerFlow digital employee from another platform. It returns the complete reply in one HTTP response and keeps the conversation state in DeerFlow. The external platform calls this API from its backend; the integration key must never be exposed to browser code.

## Endpoint

```text
POST https://<DEERFLOW_HOST>/api/v1/integrations/digital-employees/chat
```

Use the same public HTTPS host users use to reach DeerFlow. Nginx routes this exact path to Gateway, ahead of the WeKnora `/api/v1/` route.

## Server configuration

Gateway reads these values from its environment, normally from Kubernetes Secrets:

| Variable | Required | Meaning |
|---|---|---|
| `DIGITAL_EMPLOYEE_CHAT_ENABLED` | Yes | Set to `true` to enable. Defaults to disabled. |
| `DIGITAL_EMPLOYEE_CHAT_API_KEY` | Yes | Dedicated Bearer key, at least 32 characters. Keep it in a Secret. |
| `DIGITAL_EMPLOYEE_CHAT_ALLOWED_AGENT_IDS` | Yes | Comma-separated allowlist of published team employee `name` values. |
| `DIGITAL_EMPLOYEE_DATALAKE_PLATFORM_TOKEN` | Required for this endpoint | A DataLake platform token already verified and hash-bound to an existing DeerFlow user. Store only in the `digital-employee-chat-config` Secret. |
| `DIGITAL_EMPLOYEE_CHAT_RUN_TIMEOUT_SECONDS` | No | Maximum wait, 30–600 seconds. Defaults to 600. Nginx allows 660 seconds. |

The endpoint is disabled if its API configuration is missing or invalid. A missing DataLake token returns an explicit authorization configuration error. Only employees both published to the team catalog and included in the allowlist can be called. To allow one employee, set the allowlist to that employee's `name` only.

In the checked-in local Kubernetes Secret example, the endpoint remains disabled by default. Do not put real credentials in a committed manifest. Production deployments should update the approved Secret Manager / External Secrets source, then roll out Gateway so the environment is refreshed.

## Authentication and DataLake identity

The caller sends `Authorization: Bearer <DIGITAL_EMPLOYEE_CHAT_API_KEY>`. No DeerFlow login, browser Cookie, or owner-user header is required. Gateway validates the configured DataLake token against CNOOC, resolves its existing active DeerFlow user, and checks the user's stored token hash before starting the Agent. The verified user scopes the thread and the token is available only in that request's runtime context. DataLake tools forward it as the `cnooc.platform_token` Cookie to their upstream call.

This is a single service-account mode: all callers holding the API key use the DataLake permissions of the one DeerFlow account bound to the configured token. It does not isolate permissions by external caller. The token is never returned, logged, or written to prompts, run metadata, or checkpointed configurable state. Browser DataLake Cookie authorization remains unchanged.

Conversation history is separated by the verified service-account user, `employee_id`, and `conversation_id`. Callers should use a unique `conversation_id` for each new conversation and reuse it for follow-up turns.

The key is a service credential. Anyone holding it can invoke any employee in the server allowlist, so share it only with intended callers over a secure channel. Do not use DeerFlow's `DEER_FLOW_INTERNAL_AUTH_TOKEN` as this API key.

## Request

```http
Authorization: Bearer <DIGITAL_EMPLOYEE_CHAT_API_KEY>
Content-Type: application/json
```

```json
{
  "employee_id": "seismic-processing",
  "conversation_id": "oa-user-123-session-456",
  "request_id": "oa-request-20261130-0001",
  "message": "你好，请介绍一下你能做什么。"
}
```

| Field | Required | Meaning |
|---|---|---|
| `employee_id` | Yes | Published employee's stable `name`, also present in the server allowlist. This is not the display name. |
| `conversation_id` | Yes | Caller-generated conversation key. Reuse it for follow-up turns from the same user and employee; use a new value for a new conversation. |
| `request_id` | Yes | Caller-generated correlation ID, unique per turn; 1–128 ASCII letters, digits, `_`, `.`, `:` or `-`, starting with a letter or digit. Used for response/log correlation; it is not an idempotency key. |
| `message` | Yes | User's text, 1–100,000 characters. |

The employee ID can be read from the `name` property returned by the authenticated `GET /api/team-agents` endpoint. The UI's display name can be different.

## Response

```json
{
  "request_id": "oa-request-20261130-0001",
  "employee_id": "seismic-processing",
  "conversation_id": "oa-user-123-session-456",
  "status": "succeeded",
  "reply": "你好，我可以协助分析地震资料……"
}
```

For ordinary text turns, `reply` is a string. If a digital employee produces structured content, `reply` may contain JSON content blocks.

## curl example

Run this from a trusted server or shell. Set the API key in the caller backend's secret store, not in a browser or source file.

```bash
curl --fail-with-body --connect-timeout 10 --max-time 660 \\
  'https://<DEERFLOW_HOST>/api/v1/integrations/digital-employees/chat' \\
  -H "Authorization: Bearer ${DIGITAL_EMPLOYEE_CHAT_API_KEY}" \\
  -H 'Content-Type: application/json' \\
  --data-binary '{
    "employee_id": "seismic-processing",
    "conversation_id": "oa-user-123-session-456",
    "request_id": "oa-request-20261130-0001",
    "message": "你好，请介绍一下你能做什么。"
  }'
```

The caller should set its HTTP timeout slightly above the configured Gateway timeout. A timed-out request may already have run to completion; this initial synchronous API does not provide durable idempotency, so do not automatically retry with the same request and assume it will be deduplicated.

## Errors

| HTTP status | Meaning |
|---|---|
| `401` | Missing or invalid integration key. |
| `401` | Configured DataLake token is expired or requires upstream login. |
| `403` | DataLake account lacks permission, the token identity does not match a DeerFlow user, or its hash is not bound to that user. |
| `404` | Employee is not allowlisted or is not published to the team catalog. |
| `408` | Caller disconnected before completion. |
| `422` | Invalid JSON fields or blank message. |
| `502` | Employee execution failed or the completed reply could not be read. |
| `503` | API is disabled/misconfigured, DataLake token is missing, or the employee catalog/authorization service is unavailable. |
| `504` | Employee exceeded the configured run timeout. |
