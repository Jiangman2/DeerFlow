"""Direct MCP handshake for the operator preflight and post-rollout verification."""
import asyncio
import json
import os
import sys
from urllib.parse import urlsplit


NAMES = ("NO_PROXY", "no_proxy")


def append_host(value, host):
    if host in (v.strip() for v in value.split(",")):
        return value
    return value + ("," if value and not value.endswith(",") else "") + host


def bypass_values(env, host):
    names = [name for name in NAMES if name in env] or ["NO_PROXY"]
    return {name: append_host(env.get(name, ""), host) for name in names}


def describe(exc):
    if isinstance(exc, BaseExceptionGroup):
        return ", ".join(describe(e) for e in exc.exceptions)
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    labels = [type(exc).__name__]
    if status is not None:
        labels.append(f"HTTP={status}")
    elif exc.__cause__:
        labels.append(describe(exc.__cause__))
    elif isinstance(exc, OSError) and exc.errno:
        labels.append(f"errno={exc.errno}")
    return " ".join(labels)


async def probe(entry, preview):
    from deerflow.config.extensions_config import McpServerConfig
    from deerflow.mcp.client import build_server_params
    from langchain_mcp_adapters.client import MultiServerMCPClient

    host = urlsplit(entry["url"]).hostname
    if preview:
        os.environ.update(bypass_values(os.environ, host))
    elif bypass_values(os.environ, host) != {k: os.environ[k] for k in NAMES if k in os.environ}:
        raise SystemExit("Gateway 当前进程缺少目标地址的 NO_PROXY 配置")
    name = "xxsj-data-center"
    params = build_server_params(name, McpServerConfig(**entry))
    client = MultiServerMCPClient({name:params})
    stage = "initialize"
    try:
        async with asyncio.timeout(45), client.session(name) as session:
            stage = "tools/list"
            tools = (await session.list_tools()).tools
            if not tools:
                raise SystemExit("MCP 工具列表为空")
    except Exception as exc:
        raise SystemExit(f"MCP_DIRECT_FAILED stage={stage} target={entry['url']} {describe(exc)}") from None
    print("MCP_TOOLS_LIST_OK", len(tools), "extract_data=", any(t.name=="extract_data" for t in tools))


if __name__ == "__main__":
    asyncio.run(probe(json.loads(sys.argv[1]), sys.argv[2] == "preview"))
