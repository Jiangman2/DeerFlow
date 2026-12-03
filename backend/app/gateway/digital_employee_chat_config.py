"""Operator-owned configuration for the external digital employee chat API."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _bounded_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.getenv(name)
    try:
        value = default if raw is None else int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


@dataclass(frozen=True, slots=True)
class DigitalEmployeeChatConfig:
    enabled: bool
    api_key: str = field(repr=False)
    datalake_platform_token: str = field(default="", repr=False)
    allowed_agent_ids: frozenset[str] = frozenset()
    run_timeout_seconds: int = 600


def load_digital_employee_chat_config() -> DigitalEmployeeChatConfig:
    enabled = os.getenv("DIGITAL_EMPLOYEE_CHAT_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
    api_key = os.getenv("DIGITAL_EMPLOYEE_CHAT_API_KEY", "").strip()
    allowed_agent_ids = frozenset(
        item.strip().lower().replace("_", "-")
        for item in os.getenv("DIGITAL_EMPLOYEE_CHAT_ALLOWED_AGENT_IDS", "").split(",")
        if item.strip()
    )
    if enabled:
        missing = [
            name
            for name, value in (
                ("DIGITAL_EMPLOYEE_CHAT_API_KEY", api_key),
                ("DIGITAL_EMPLOYEE_CHAT_ALLOWED_AGENT_IDS", allowed_agent_ids),
            )
            if not value
        ]
        if missing:
            raise ValueError(f"Digital employee chat API is enabled but missing: {', '.join(missing)}")
        if len(api_key) < 32:
            raise ValueError("DIGITAL_EMPLOYEE_CHAT_API_KEY must contain at least 32 characters")

    return DigitalEmployeeChatConfig(
        enabled=enabled,
        api_key=api_key,
        datalake_platform_token=os.getenv("DIGITAL_EMPLOYEE_DATALAKE_PLATFORM_TOKEN", "").strip(),
        allowed_agent_ids=allowed_agent_ids,
        run_timeout_seconds=_bounded_int("DIGITAL_EMPLOYEE_CHAT_RUN_TIMEOUT_SECONDS", 600, 30, 600),
    )
