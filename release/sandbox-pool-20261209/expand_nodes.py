"""Run on the Kubernetes administration host. Append the two accepted nodes to the live Provisioner pool."""
import argparse
import json
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

from release_site import read_profile

SITE = read_profile()
K = ["kubectl", "--context=" + SITE["context"], "-n", "deer-flow", "--request-timeout=25s"]
OLD = SITE["old_nodes"]
NEW = SITE["new_nodes"]
BEFORE = ",".join(OLD)
AFTER = ",".join([*OLD, *NEW])
DEP = "deployment/provisioner"


def check(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def kube(*args):
    return subprocess.check_output(K + list(args), text=True, timeout=40).strip()


def get(*args):
    return json.loads(kube("get", *args, "-o", "json"))


def patch(resource, ops, dry=False):
    return json.loads(kube("patch", resource, "--type=json", "-p", json.dumps(ops),
                           *(["--dry-run=server"] if dry else []), "-o", "json"))


def identity(obj):
    return [{"op": "test", "path": "/metadata/" + field, "value": obj["metadata"][field]}
            for field in ("uid", "resourceVersion")]


def pool_entry(d):
    for i, c in enumerate(d["spec"]["template"]["spec"]["containers"]):
        if c["name"] == "provisioner":
            entries = [(j, e) for j, e in enumerate(c.get("env", [])) if e["name"] == "SANDBOX_NODE_POOL"]
            check(len(entries) == 1 and "value" in entries[0][1], "无法定位现网节点池的直接配置")
            j, e = entries[0]
            return f"/spec/template/spec/containers/{i}/env/{j}/value", e["value"]
    raise RuntimeError("未找到 provisioner 容器")


def validate_node(n, uid):
    meta, spec, status = n["metadata"], n["spec"], n["status"]
    name = meta["name"]
    check(meta["uid"] == uid and not meta.get("deletionTimestamp") and
          meta["labels"].get("kubernetes.io/hostname") == name, f"{name} 节点身份变化")
    check(NEW[name] in [a["address"] for a in status["addresses"] if a["type"] == "InternalIP"]
          and status["nodeInfo"]["architecture"] == "arm64", f"{name} 地址或架构变化")
    conditions = {c["type"]: c["status"] for c in status["conditions"]}
    check(conditions.get("Ready") == "True" and all(conditions.get(k) == "False" for k in
          ("DiskPressure", "MemoryPressure", "PIDPressure")), f"{name} 节点未就绪或有资源压力")
    check(all((t["key"], t["effect"]) == ("node.kubernetes.io/unschedulable", "NoSchedule")
              for t in spec.get("taints", [])), f"{name} 出现其他污点")


def stable(d):
    s = d.get("status", {})
    r = d["spec"].get("replicas", 1)
    return r > 0 and s.get("observedGeneration", 0) >= d["metadata"]["generation"] and all(
        s.get(k, 0) == r for k in ("replicas", "updatedReplicas", "availableReplicas", "readyReplicas"))


def runtime_pool(d, expected):
    def owned(obj, ids):
        return any(o.get("controller") and o["uid"] in ids for o in obj["metadata"].get("ownerReferences", []))
    selector = ",".join(f"{k}={v}" for k, v in d["spec"]["selector"]["matchLabels"].items())
    rs = {r["metadata"]["uid"] for r in get("rs", "-l", selector)["items"] if owned(r, {d["metadata"]["uid"]})}
    pods = [p for p in get("pods", "-l", selector)["items"] if owned(p, rs) and not p["metadata"].get("deletionTimestamp")
            and any(c["type"] == "Ready" and c["status"] == "True" for c in p["status"].get("conditions", []))]
    check(len(pods) == d["spec"].get("replicas", 1), "就绪 Provisioner 数量不符")
    for p in pods:
        check(kube("exec", p["metadata"]["name"], "-c", "provisioner", "--", "printenv", "SANDBOX_NODE_POOL")
              == expected, "运行中的 Provisioner 节点池不符")


def observe():
    cm = get("configmap/df-global-warm-pool-v1")
    slots = json.loads(cm["data"]["registry"])["slots"]
    for name in NEW:
        pods = get("pod", "--field-selector", "spec.nodeName=" + name, "-l", "app=deer-flow-sandbox")["items"]
        counts = Counter()
        for p in pods:
            m = p["metadata"]
            if m.get("deletionTimestamp") or p["status"].get("phase") in ("Succeeded", "Failed"):
                continue
            if m.get("labels", {}).get("df-warm-role") != "slot":
                counts["普通沙箱"] += 1
                continue
            row = slots.get(m["name"], {})
            phase = row.get("phase") if row.get("uid") == m["uid"] else None
            counts["预热槽/" + (phase or "待关联")] += 1
        print(name, json.dumps(counts, ensure_ascii=False), flush=True)


def apply(receipt):
    a = json.loads(receipt.read_text())
    check(a.get("result") == "SANDBOX_NODE_STARTUP_ACCEPTED_NOT_ENABLED" and a.get("passed") is True
          and a.get("qa_directories_removed") and not a.get("cleanup_errors"), "验收记录未通过")
    check(sorted(r["node"] for r in a["nodes"]) == sorted(NEW), "验收节点不符")
    for r in a["nodes"]:
        check(r["passed"] and r["dns"] and r["shared_directory_rw_both_containers"] and
              r["health"] == {"sandbox_api": 200, "ppt_host_health": 200, "command_api": True},
              "节点验收不完整")
    d = get(DEP)
    path, value = pool_entry(d)
    check(value in (BEFORE, AFTER) and not d["spec"].get("paused"), "节点池与计划不符或发布已暂停")
    nodes = {n: get("node/" + n) for n in NEW}
    uids = {n: v["metadata"]["uid"] for n, v in nodes.items()}
    for n, obj in nodes.items():
        validate_node(obj, uids[n])
        if value == BEFORE:
            check(obj["spec"].get("unschedulable") is True, f"{n} 已提前开放调度")
    if value == BEFORE:
        check(stable(d), "Provisioner 正在更新，请等本轮更新完成")
        runtime_pool(d, BEFORE)
        ops = identity(d) + [{"op": "test", "path": path, "value": BEFORE},
                             {"op": "replace", "path": path, "value": AFTER}]
        patch(DEP, ops, dry=True)
        d = patch(DEP, ops)
        print("PROVISIONER_POOL_PATCHED", flush=True)
    uid, gen = d["metadata"]["uid"], d["metadata"]["generation"]

    def current():
        live = get(DEP)
        check((live["metadata"]["uid"], live["metadata"]["generation"]) == (uid, gen)
              and pool_entry(live)[1] == AFTER, "Provisioner 配置被并发修改")
        return live

    deadline = time.monotonic() + 360
    while not stable(current()):
        check(time.monotonic() < deadline, "Provisioner 更新超时")
        print("等待 Provisioner 就绪", flush=True)
        time.sleep(6)
    runtime_pool(current(), AFTER)
    for n in NEW:
        check(stable(current()), "Provisioner 就绪状态变化")
        obj = get("node/" + n)
        validate_node(obj, uids[n])
        if obj["spec"].get("unschedulable"):
            patch("node/" + n, identity(obj) + [
                {"op": "test", "path": "/spec/unschedulable", "value": True},
                {"op": "replace", "path": "/spec/unschedulable", "value": False}])
        print("SCHEDULING_ENABLED", n, flush=True)
    for _ in range(20):
        final = {n: get("node/" + n) for n in NEW}
        for n, obj in final.items():
            validate_node(obj, uids[n])
        if all(not obj["spec"].get("unschedulable") and not obj["spec"].get("taints") for obj in final.values()):
            check(stable(current()), "Provisioner 状态变化")
            print("SANDBOX_POOL_EXPANDED_10_TO_12", flush=True)
            return
        time.sleep(3)
    raise RuntimeError("等待节点解除暂停调度超时")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--apply", type=Path, metavar="RESULT.json")
    mode.add_argument("--observe", action="store_true")
    args = parser.parse_args()
    try:
        if args.observe:
            observe()
        else:
            apply(args.apply)
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
