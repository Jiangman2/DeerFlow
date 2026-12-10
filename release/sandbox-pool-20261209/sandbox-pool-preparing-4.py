"""Change the preparation limit of the deployed 230-target controller on the Kubernetes administration host."""
import argparse
import hashlib
import json
import runpy
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

PARENT = "deerflow.io/preparing-source"
GUARD = 'sum(r["phase"] == "preparing" for r in slots.values()) >= 2'


def load_release():
    helper = Path(__file__).with_name("sandbox-pool-target-230.py")
    if hashlib.sha256(helper.read_bytes()).hexdigest() != "69a0baca2788f41fb669aec79ad940b5f625a45992cee20e34244a2ad688b8f2":
        raise RuntimeError("同目录的 230 发布脚本与已验证版本不一致")
    return SimpleNamespace(**runpy.run_path(str(helper)))


def four(src):
    if src.count(GUARD) != 1:
        raise RuntimeError("未找到唯一的 preparing 并发限制")
    updated = src.replace(GUARD, GUARD[:-1] + "4")
    compile(updated, "pool_runtime.py", "exec")
    return updated


def verify_target(r, env):
    cm, db = r.ledger()
    r.require(db["enabled"] and db.get(r.FIELD) == 230 and
              cm["metadata"]["uid"] == env.get("DF_GLOBAL_POOL_LEDGER_UID"), "预热池状态或目标值变化")
    return db


def run(action):
    r = load_release()
    dep = r.get(r.DEP)
    idx, live, env = r.layout(dep)
    r.require(not dep["spec"].get("paused"), "Provisioner 已暂停")
    verify_target(r, env)
    current = r.get("cm/" + live)
    base_name = current["metadata"].get("annotations", {}).get(PARENT, live)
    base = current if base_name == live else r.get("cm/" + base_name)
    origin = base["metadata"].get("annotations", {}).get("deerflow.io/capacity-source")
    r.require(origin and base.get("immutable") and not base.get("binaryData"), "未找到原 230 控制器")
    base_src = base["data"][r.KEY]
    r.require(base_src == r.patched(r.get("cm/" + origin)["data"][r.KEY]), "现网控制器源码与 230 版本不一致")
    data = {**base["data"], r.KEY: four(base_src)}
    new = "df-pool-preparing4-" + hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]
    r.require(live in (base_name, new) and current.get("immutable") and
              current["data"] == (base["data"] if live == base_name else data), "当前挂载与已知版本不符")
    desired = {"apply": new, "restore-two": base_name, "status": live}[action]
    if desired != live:
        r.require(r.settled(dep), "Provisioner 正在滚动，请在本轮完成后重试")
        if desired == new:
            found = r.kub("get", "cm/" + new, "--ignore-not-found", "-o", "name")
            if not found:
                r.kub("create", "-f", "-", "-o", "name", body={
                    "apiVersion": "v1", "kind": "ConfigMap", "immutable": True,
                    "metadata": {"name": new, "annotations": {PARENT: base_name}}, "data": data})
            candidate = r.get("cm/" + new)
            r.require(candidate.get("immutable") and candidate["data"] == data and
                      candidate["metadata"]["annotations"].get(PARENT) == base_name, "候选配置校验失败")
        path = f"/spec/template/spec/volumes/{idx}/configMap/name"
        ops = [{"op": "test", "path": "/metadata/resourceVersion", "value": dep["metadata"]["resourceVersion"]},
               {"op": "test", "path": path, "value": live}, {"op": "replace", "path": path, "value": desired}]
        dep = json.loads(r.kub("patch", r.DEP, "--type=json", "--patch-file=/dev/stdin", "-o", "json", body=ops))
        print("PROVISIONER_ROLLOUT_STARTED", flush=True)
    digest = hashlib.sha256((data[r.KEY] if desired == new else base_src).encode()).hexdigest()
    deadline = time.monotonic() + 600
    while True:
        d = r.checked_dep(dep["metadata"]["uid"], dep["metadata"]["generation"])
        if r.settled(d) and r.check_live(d, desired, digest):
            break
        r.require(action != "status", "Provisioner 正在滚动，实际生效值待确认")
        r.require(time.monotonic() < deadline, "滚动未完成，可重跑相同命令继续核验")
        time.sleep(5)
    db = verify_target(r, env)
    print(json.dumps({"stage": "PREPARING_LIMIT_VERIFIED", "target": db[r.FIELD],
                      "preparing_limit": 4 if desired == new else 2,
                      "current_slots": dict(Counter(row["phase"] for row in db["slots"].values()))}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("apply", "status", "restore-two"))
    try:
        run(parser.parse_args().action)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
