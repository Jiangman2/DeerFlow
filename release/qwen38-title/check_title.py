"""Runs inside a new interpreter in a Gateway pod, without changing its files."""
import asyncio
import copy
import hashlib
import json
import logging
import os
import re
import sys
import types
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import yaml

NAME = "qwen3.8-27b-title"
OLD = "deepseek-v4.1-flash-1017"
KEY = "DEERFLOW_QWEN38_TITLE_API_KEY"
MODULE = "deerflow.models.cnooc_qwen38_title"


class ProbeFailure(ValueError):
    """Contains only a local diagnostic code, never exception messages or YAML."""


@contextmanager
def stage(name):
    try:
        yield
    except Exception as exc:
        if isinstance(exc, ProbeFailure):
            raise
        tb = exc.__traceback__
        while tb.tb_next:
            tb = tb.tb_next
        site = Path(tb.tb_frame.f_code.co_filename).name
        site = site if re.fullmatch(r"[a-zA-Z0-9_.-]+\.py", site) else "probe"
        status = getattr(exc, "status_code", None)
        http = f" http={status}" if type(status) is int else ""
        raise ProbeFailure(f"{name} {type(exc).__name__} at={site}:{tb.tb_lineno}{http}") from exc


PROFILE = dict(name=NAME, display_name="Qwen3.8-27B（标题）", model="Qwen3.8-27B",
               use=MODULE + ":QwenTitleChat", api_key="$" + KEY, use_responses_api=False,
               max_tokens=96, timeout=45, max_retries=0, stream_usage=False,
               extra_body={"chat_template_kwargs": {"enable_thinking": False}})


def render(raw):
    data = yaml.safe_load(raw)
    if any(m["name"] == NAME for m in data["models"]):
        raise ProbeFailure("RENDER PROFILE_NAME_IN_USE")
    expected = copy.deepcopy(data)
    expected["title"]["model_name"] = NAME
    expected["models"].append(PROFILE)
    nodes = dict((k.value, v) for k, v in yaml.compose(raw).value)
    models = nodes["models"]
    old = next(v for k, v in nodes["title"].value if k.value == "model_name")
    if models.flow_style or not isinstance(old, yaml.ScalarNode):
        raise ProbeFailure("RENDER UNSUPPORTED_YAML_LAYOUT")
    # Insert at the first line boundary after the last model. Keep the original
    # YAML and comments byte-for-byte elsewhere, including env references.
    end = models.end_mark.index
    start = raw.rfind("\n", 0, end) + 1
    if raw[start:end].strip():
        pos = end
    else:
        pos = start
    indent = " " * models.start_mark.column
    addition = "\n".join(indent + ln for ln in yaml.safe_dump([PROFILE], allow_unicode=True, sort_keys=False).splitlines()) + "\n"
    if pos and raw[pos-1] != "\n":
        addition = "\n" + addition
    value = NAME if old.start_mark.index != old.end_mark.index else " " + NAME
    edits = [(old.start_mark.index, old.end_mark.index, value), (pos, pos, addition)]
    for lo, hi, value in sorted(edits, reverse=True):
        raw = raw[:lo] + value + raw[hi:]
    if yaml.safe_load(raw) != expected:
        raise ProbeFailure("RENDER YAML_CONTENT_MISMATCH")
    return raw


def check_source(path, active, raw, cfg, preview):
    # Compare effective settings using the real loader. Deployment overlays may
    # resolve a different model than the literal in the mounted YAML.
    raw_value = yaml.safe_load(raw)["title"].get("model_name")
    if raw_value is None:
        form = "default"
    elif raw_value == cfg.title.model_name:
        form = "literal-match"
    elif isinstance(raw_value, str) and raw_value.startswith("$"):
        form = "reference"
    else:
        form = "different-literal"
    if not active.samefile(path):
        raise ProbeFailure(f"BASELINE ACTIVE_CONFIG_DIFFERS mounted={path} active={active} raw_form={form}")
    if preview and (not cfg.title.enabled or cfg.title.model_name != OLD):
        raise ProbeFailure("BASELINE EFFECTIVE_TITLE_CHANGED_OR_DISABLED")
    return form


def main():
    from deerflow.agents.middlewares.title_middleware import TitleMiddleware
    from deerflow.config.app_config import AppConfig, get_app_config
    from langchain_core.messages import AIMessage, HumanMessage

    job = json.load(sys.stdin)
    path = Path("/app/backend/config.yaml")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != job["sha"]:
        raise ProbeFailure("BASELINE POD_CONFIG_HASH_MISMATCH")
    with stage("LOAD_LIVE_CONFIG"):
        cfg = get_app_config()
    preview = "token" in job
    form = check_source(path, Path(AppConfig.resolve_config_path()), raw, cfg, preview)
    if preview:
        with stage("RENDER"):
            new = render(raw.decode())
        os.environ[KEY] = job["token"]
        mod = types.ModuleType(MODULE)
        sys.modules[MODULE] = mod
        with stage("LOAD_PROVIDER"):
            exec(compile(job["provider"], "<qwen-title>", "exec"), mod.__dict__)
        # Load the exact candidate through the production loader in this process.
        # Linux memfd keeps the candidate off the live mount and the filesystem.
        with stage("LOAD_CANDIDATE_CONFIG"), os.fdopen(os.memfd_create("title-config"), "wb") as f:
            f.write(new.encode())
            f.flush()
            cfg = AppConfig.from_file(f"/proc/self/fd/{f.fileno()}")
    profile = cfg.get_model_config(NAME)
    if cfg.title.model_name != NAME:
        raise ProbeFailure(f"CHECK_CANDIDATE EFFECTIVE_TITLE_NOT_QWEN raw_form={form}")
    if not cfg.title.enabled or not profile or profile.use != PROFILE["use"]:
        raise ProbeFailure("CHECK_CANDIDATE PROFILE_MISMATCH")
    with stage("TITLE_MIDDLEWARE"):
        mw = TitleMiddleware(app_config=cfg)
        state = {"messages": [HumanMessage(content="春天盆栽浇水前需要检查什么？"),
                              AIMessage(content="先检查土壤湿度，再决定是否浇水。")]}
        # Capture a swallowed upstream exception without forwarding its message.
        from deerflow.agents.middlewares import title_middleware
        def diagnostic_debug(*args, **kwargs):
            exc = sys.exc_info()[1]
            if exc and kwargs.get("exc_info"):
                with stage("MODEL_CALL"):
                    raise exc
        with patch.object(title_middleware.logger, "debug", diagnostic_debug), patch.object(
            TitleMiddleware, "_fallback_title", side_effect=ProbeFailure("MODEL_CALL LOCAL_FALLBACK")
        ):
            result = asyncio.run(asyncio.wait_for(mw._agenerate_title_result(state), 75))
    if not result or not result.get("title", "").strip():
        raise ProbeFailure("TITLE_RESULT EMPTY_OR_SKIPPED")
    print("RESULT=" + json.dumps({"title":result["title"], **({"yaml":new} if preview else {})}, ensure_ascii=True))


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        main()
    except Exception as exc:
        print("TITLE_PROBE_FAILED", str(exc) if isinstance(exc, ProbeFailure) else "INIT "+type(exc).__name__, file=sys.stderr)
        sys.exit(1)
