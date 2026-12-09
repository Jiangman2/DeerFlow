"""Adjust the R4 global sandbox pool on the Kubernetes administration host. The ledger keeps all bindings."""
import argparse
import hashlib
import json
import subprocess
import sys
import time
from collections import Counter

from release_site import read_profile

SITE = read_profile()
K = ["kubectl", "--context=" + SITE["context"], "-n", "deer-flow", "--request-timeout=25s"]
DEP = "deployment/provisioner"
LEDGER = "df-global-warm-pool-v1"
KEY = "pool_runtime.py"
FIELD = "capacity_target"
OLD_BLOB = "eda030159a75ba9614761bbbe855e9088c8dc7e6"
NODES = set(SITE["old_nodes"]) | set(SITE["new_nodes"])


def require(ok, msg):
    if not ok:
        raise RuntimeError(msg)


def kub(*args, body=None):
    cmd = subprocess.run(K + list(args), input=json.dumps(body) if body is not None else None,
                         text=True, capture_output=True, timeout=40)
    if cmd.returncode:
        # Avoid echoing an API object containing the assignment ledger.
        reason = cmd.stderr.splitlines()[0][:180] if cmd.stderr else "kubectl failed"
        if body is not None:
            reason = "API 写入失败（资源版本变化、权限或准入检查）"
        raise RuntimeError(f"{args[0]} {reason}")
    return cmd.stdout.strip()


def get(resource, *args):
    return json.loads(kub("get", resource, *args, "-o", "json"))


def patched(src):
    raw = src.encode()
    blob = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
    require(blob == OLD_BLOB, f"运行配置中的控制器源码与 R4 不符，停止。git blob={blob}")
    src = src.replace("CAP = 170", "CAP = 230")
    src = src.replace('if db.get("schema") != 1 or', 'if db.get("capacity_target", 170) not in (170, 230) or db.get("schema") != 1 or')
    src = src.replace("CAP - len(cold.items)", 'db.get("capacity_target", 170) - len(cold.items)')
    compile(src, KEY, "exec")
    return src


def layout(dep):
    spec = dep["spec"]["template"]["spec"]
    c, = [c for c in spec["containers"] if c["name"] == "provisioner"]
    m, = [m for m in c["volumeMounts"] if m["mountPath"] == "/app/" + KEY]
    i, = [i for i, v in enumerate(spec["volumes"]) if v["name"] == m["name"]]
    ref = spec["volumes"][i]["configMap"]
    mapping = {v["path"]: v["key"] for v in ref.get("items", [])}
    require(mapping.get(m["subPath"], m["subPath"]) == KEY, "运行文件挂载键变化")
    return i, ref["name"], {e["name"]: e.get("value") for e in c["env"]}


def ledger():
    cm = get("cm/" + LEDGER)
    db = json.loads(cm["data"]["registry"])
    require(db.get("schema") == 1 and type(db.get("enabled")) is bool and
            isinstance(db.get("slots"), dict), "预热池登记表结构不符")
    return cm, db


def settled(dep):
    status = dep["status"]
    replicas = dep["spec"].get("replicas", 1)
    return replicas > 0 and status.get("observedGeneration") == dep["metadata"]["generation"] and all(
        status.get(k, 0) == replicas for k in ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas"))


def check_live(dep, name, digest):
    spec = dep["spec"]
    require(not spec["selector"].get("matchExpressions"), "Provisioner selector 变化")
    selector = ",".join(k + "=" + v for k, v in spec["selector"]["matchLabels"].items())
    pods = [p for p in get("pods", "-l", selector)["items"] if p["status"].get("phase") not in ("Succeeded", "Failed")]
    if len(pods) != spec.get("replicas", 1):
        return False
    for p in pods:
        if p["metadata"].get("deletionTimestamp") or not any(c.get("ready") and c["name"] == "provisioner"
                for c in p["status"].get("containerStatuses", [])):
            return False
        if layout({"spec": {"template": p}})[1] != name:
            return False
        code = ('import hashlib,pathlib; print(hashlib.sha256(pathlib.Path("/app/pool_runtime.py").read_bytes()).hexdigest())')
        require(kub("exec", p["metadata"]["name"], "-c", "provisioner", "--", "python", "-c", code) == digest,
                "运行中控制器源码校验失败")
    return True


def checked_dep(uid, generation):
    dep = get(DEP)
    require((dep["metadata"]["uid"], dep["metadata"]["generation"]) == (uid, generation), "Provisioner 被并发修改")
    return dep


def set_target(ledger_uid, deployment_uid, generation):
    for _ in range(20):
        checked_dep(deployment_uid, generation)
        cm, db = ledger()
        require(cm["metadata"]["uid"] == ledger_uid and db["enabled"], "预热池状态发生变化")
        target = db.get(FIELD, 170)
        if target == 230:
            return
        require(target == 170, "当前目标不是 170")
        db[FIELD] = 230
        rv = cm["metadata"]["resourceVersion"]
        ops = [{"op": "test", "path": "/metadata/resourceVersion", "value": rv},
               {"op": "test", "path": "/metadata/uid", "value": ledger_uid},
               {"op": "replace", "path": "/data/registry", "value": json.dumps(db, separators=(",", ":"))}]
        try:
            kub("patch", "cm/" + LEDGER, "--type=json", "--patch-file=/dev/stdin", "-o", "name", body=ops)
            return
        except RuntimeError:
            if get("cm/" + LEDGER)["metadata"]["resourceVersion"] == rv:
                raise
            time.sleep(.2)
    raise RuntimeError("登记表并发更新繁忙，可重跑")


def apply():
    dep = get(DEP)
    require(not dep["spec"].get("paused"), "Provisioner 已暂停")
    idx, live, env = layout(dep)
    cm, db = ledger()
    ledger_uid = cm["metadata"]["uid"]
    require(env.get("DF_GLOBAL_POOL_LEDGER_UID") == ledger_uid and db["enabled"], "预热池未启用或登记表身份不符")
    require(set(env.get("SANDBOX_NODE_POOL", "").split(",")) == NODES, "现网不是已验收的 12 节点池")
    old = get("cm/" + live)
    origin = old["metadata"].get("annotations", {}).get("deerflow.io/capacity-source", live)
    base = get("cm/" + origin) if origin != live else old
    require(base.get("immutable") and not base.get("binaryData"), "源 ConfigMap 类型变化")
    data = dict(base["data"])
    data[KEY] = patched(data[KEY])
    digest = hashlib.sha256(data[KEY].encode()).hexdigest()
    new = "df-pool-cap230-" + hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]
    require(live in (origin, new), "ConfigMap 名称与来源不符")
    found = kub("get", "cm/" + new, "--ignore-not-found", "-o", "json")
    if not found:
        obj = {"apiVersion": "v1", "kind": "ConfigMap", "immutable": True, "metadata": {
            "name": new, "annotations": {"deerflow.io/capacity-source": origin}}, "data": data}
        kub("create", "-f", "-", "-o", "name", body=obj)
    candidate = get("cm/" + new)
    require(candidate.get("immutable") and candidate["data"] == data and
            candidate["metadata"]["annotations"]["deerflow.io/capacity-source"] == origin, "候选 ConfigMap 不符")
    if live != new:
        require(settled(dep) and db.get(FIELD, 170) == 170 and len(db["slots"]) <= 170, "原控制器或登记表不在预期状态")
        path = f"/spec/template/spec/volumes/{idx}/configMap/name"
        ops = [{"op": "test", "path": "/metadata/resourceVersion", "value": dep["metadata"]["resourceVersion"]},
               {"op": "test", "path": path, "value": live}, {"op": "replace", "path": path, "value": new}]
        dep = json.loads(kub("patch", DEP, "--type=json", "--patch-file=/dev/stdin", "-o", "json", body=ops))
        print("PROVISIONER_ROLLOUT_STARTED target=170", flush=True)
    uid, generation = dep["metadata"]["uid"], dep["metadata"]["generation"]
    deadline = time.monotonic() + 600
    while True:
        dep = checked_dep(uid, generation)
        if settled(dep) and check_live(dep, new, digest):
            break
        require(time.monotonic() < deadline, "等待新控制器超时，可重跑")
        time.sleep(5)
    set_target(ledger_uid, uid, generation)
    require(ledger()[1].get(FIELD) == 230, "目标值读回不符")
    print("GLOBAL_POOL_TARGET_230_VERIFIED", flush=True)


def status():
    _, db = ledger()
    cold = get("pods", "-l", "app=deer-flow-sandbox,!df-warm-role")
    target = db.get(FIELD, 170)
    count = len(cold["items"])
    print(json.dumps(dict(enabled=db["enabled"], target=target, ordinary_pods=count,
                          warm_slot_ceiling=max(0, target-count) if db["enabled"] else None,
                          current_slots=dict(Counter(r["phase"] for r in db["slots"].values()))),
                     ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["apply", "status"])
    args = parser.parse_args()
    try:
        if args.action == "apply":
            apply()
        status()
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
