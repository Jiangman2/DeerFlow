"""Verify the scoped frontend change for the standards employee preset.

Use the exact Git parent for historical verification. This records source
provenance only and does not certify any deployment.
"""

import hashlib
import subprocess
from functools import cache
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
BASE_COMMIT = "77ccfc05f850dfc60ceaa4dc2d34d93ac15b8444"
EMPLOYEE_PAGE = "frontend/src/app/workspace/agents/[agent_name]/chats/[thread_id]/page.tsx"
KNOWLEDGE_HOOKS = "frontend/src/core/weknora/hooks.ts"
ADDED_RUNTIME = "frontend/src/core/agents/default-knowledge-scope.ts"
SOURCE_HASHES = {
    EMPLOYEE_PAGE: (
        "ba2e2e3434f540fe3af7c57c41fa99a1f7e895be9e5dbc27380678ee885bb210",
        "8e7281e87eef4f20ad1b9f441416b744ef698a24b9204024abff41ab070e15ff",
    ),
    KNOWLEDGE_HOOKS: (
        "88798c5a00056b74a630d926a206493a2d3a768c5175bda97c17537e701320a1",
        "10fb476a0794d1f7fa1193f3a93287888b88fe7c3007f3435e4dc664c24756e8",
    ),
    ADDED_RUNTIME: (
        None,
        "1d0fa5dca7d775fdb5fcea129c03be0af8d5f156956efb0bb63c2f3f9369e35d",
    ),
    "frontend/README.md": (
        "78894ef58f30d364bea94379f9618b6b0d1fe403a41c3eaf12fc0641e0c036f7",
        "9f7c54522cc930dd4246340cc9b38471abcfabc7294e0fa7befab155518ce960",
    ),
    "frontend/tests/e2e/agent-chat.spec.ts": (
        "751c8d2d45e94e088ca1f9b91e27f0630e8f829494e7d393afd73cb633607644",
        "6a443f10a3469c6870dfaaf364a470aa21071847888914deda042d5e6790114d",
    ),
    "frontend/tests/unit/core/agents/default-knowledge-scope.dom.test.tsx": (
        None,
        "b5ade58ded4e789073c9c4648a94a1462d8f6b0c3a0bf40f354272153e5383f3",
    ),
}


def digest(raw):
    return hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()


@cache
def parent_bytes(path, expected):
    raw = subprocess.check_output(["git", "show", f"{BASE_COMMIT}:{path}"], cwd=ROOT)
    assert digest(raw) == expected, (path, "STANDARDS_EMPLOYEE_SOURCE_PARENT_CHANGED")
    return raw


def parent_source(path, raw):
    """Project a known successor, leaving every other byte to the older checks."""
    hashes = SOURCE_HASHES.get(path)
    if hashes is None:
        return raw
    previous, current = hashes
    if previous is not None and digest(raw) == current:
        return parent_bytes(path, previous)
    return raw


def qualify(read):
    try:
        added_source = read(ADDED_RUNTIME)
    except (KeyError, FileNotFoundError):
        for path in (EMPLOYEE_PAGE, KNOWLEDGE_HOOKS):
            try:
                raw = read(path)
            except (KeyError, FileNotFoundError):
                continue
            assert digest(raw) != SOURCE_HASHES[path][1], "STANDARDS_EMPLOYEE_SOURCE_MODULE_REQUIRED"
        return None

    for path, (previous, current) in SOURCE_HASHES.items():
        raw = added_source if path == ADDED_RUNTIME else read(path)
        assert digest(raw) == current, (path, "STANDARDS_EMPLOYEE_SOURCE_CHANGED")
        if previous is not None:
            parent_bytes(path, previous)

    return {
        "base_commit": BASE_COMMIT,
        "added_frontend_runtime": [ADDED_RUNTIME],
        "production_acceptance_claimed": False,
    }
