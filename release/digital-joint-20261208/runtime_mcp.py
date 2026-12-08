"""Run inside a Gateway pod with its existing RW mount and runtime identity."""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile


def update(path, name, entry, action):
    if action not in ("check", "add", "remove"):
        raise ValueError("未知 MCP 操作")
    raw = path.read_bytes()
    cfg = json.loads(raw)
    servers = cfg.setdefault("mcpServers", {})
    if not isinstance(servers, dict) or (name in servers and servers[name] != entry):
        raise ValueError("同名 MCP 或 mcpServers 配置不同，请复核")
    present = name in servers
    if action == "check" or (action == "add") == present:
        return present
    if action == "add":
        servers[name] = entry
    else:
        del servers[name]
    data = (json.dumps(cfg, ensure_ascii=False, indent=2) + "\n").encode()
    info = path.stat()
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".mcp-r4-", delete=False) as f:
        tmp = Path(f.name)
    try:
        with tmp.open("wb") as f:
            f.write(data)
            f.flush()
            if (tmp.stat().st_uid, tmp.stat().st_gid) != (info.st_uid, info.st_gid):
                os.chown(tmp, info.st_uid, info.st_gid)
            os.chmod(tmp, stat.S_IMODE(info.st_mode))
            os.fsync(f.fileno())
        if path.read_bytes() != raw:
            raise ValueError("运行配置同时被编辑，请重试")
        os.replace(tmp, path)
        if path.read_bytes() != data:
            raise ValueError("运行配置读回时已变化，请核对")
    finally:
        tmp.unlink(missing_ok=True)
    return action == "add"


if __name__ == "__main__":
    from deerflow.config.extensions_config import ExtensionsConfig

    action, expected, name, entry = sys.argv[1:]
    path = ExtensionsConfig.resolve_config_path()
    if not path or Path(path).resolve(strict=True) != Path(expected):
        sys.exit("Gateway 实际配置路径已变化")
    print("present" if update(Path(path), name, json.loads(entry), action) else "absent")
