"""Register and verify the production Qwen title profile. Run on datax-01."""
import base64
import copy
import getpass
import hashlib
import json
import secrets
import subprocess
import sys
import zipfile

K = ["kubectl", "-n", "deer-flow"]
CONFIG = "/app/backend/config.yaml"
FILE = "cnooc_qwen38_title.py"
PROVIDER = "/app/backend/packages/harness/deerflow/models/" + FILE
VOL = "qwen38-title-profile"
KEY = "DEERFLOW_QWEN38_TITLE_API_KEY"
OWNER = "deerflow.cnooc/qwen38-title"


def require(value, message):
    if not value:
        raise ValueError(message)


def command(args, data=None):
    return subprocess.run(K + args, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def read(*args, data=None):
    p = command(list(args), data)
    require(p.returncode == 0, "kubectl 失败：" + args[0] + " " + args[1] +
            ("（Pod 中的标题中间件未通过验证）" if args[0] == "exec" else ""))
    return p.stdout


def get(kind, name):
    return json.loads(read("get", kind, name, "-o", "json"))


def one(items, field, value):
    hits = [x for x in items if x.get(field) == value]
    require(len(hits) == 1, "无法唯一定位 " + value)
    return hits[0]


def info(d):
    spec = d["spec"]["template"]["spec"]
    gateway = one(spec["containers"], "name", "gateway")
    mount = one(gateway["volumeMounts"], "mountPath", CONFIG)
    volume = one(spec["volumes"], "name", mount["name"])
    source = volume["configMap"]
    key = mount["subPath"]
    if source.get("items"):
        key = one(source["items"], "path", key)["key"]
    cm = get("configmap", source["name"])
    return spec, gateway, mount, cm, cm["data"][key]


def sha(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def probe(target, raw, key=None):
    with zipfile.ZipFile(sys.argv[0]) as z:
        source = z.read("check_title.py").decode()
        provider = z.read(FILE).decode()
    inputs = {"sha": sha(raw)}
    if key is not None:
        inputs.update(token=key, provider=provider)
    bootstrap = "import os,sys;os.chdir('/app/backend');sys.path[:0]=['/app/backend','/app/backend/packages/harness'];"
    args = ["exec","-i",target,"-c","gateway","--","/app/backend/.venv/bin/python","-B","-c",bootstrap+source]
    p = command(args, json.dumps(inputs).encode())
    if p.returncode:
        hints = [s for s in p.stderr.decode(errors="replace").splitlines() if s.startswith("TITLE_PROBE_FAILED ")]
        raise ValueError("标题中间件验证失败 " + (" ".join(hints) or "请核对 Pod、解释器及配置挂载"))
    result = json.loads(next(line[7:] for line in reversed(p.stdout.splitlines()) if line.startswith(b"RESULT=")))
    print("QWEN_MIDDLEWARE_TITLE_OK", result["title"][:80], flush=True)
    return result, provider


def create(kind, name, **fields):
    obj = dict(apiVersion="v1", kind=kind, metadata={"name":name}, immutable=True, **fields)
    read("create", "-f", "-", data=json.dumps(obj).encode())


def patch(d, before, after):
    path = "/spec/template"
    changes = [{"op":"test","path":path,"value":d["spec"]["template"]}]
    for name in ("containers", "volumes"):
        if before[name] != after[name]:
            changes.append({"op":"replace","path":path+"/spec/"+name,"value":after[name]})
    read("patch","deployment","gateway","--type=json","--patch-file=/dev/stdin",data=json.dumps(changes).encode())


def install(d):
    before, gw, mount, cm, raw = info(d)
    if mount["name"] == VOL:
        require(OWNER in cm["metadata"].get("annotations", {}), "已有同名挂载，来源不同")
        print("标题配置已提交，可继续 rollout status 和 verify")
        return
    require(not any(v["name"] == VOL for v in before["volumes"]), "同名卷已占用")
    require(not any(v["mountPath"] == PROVIDER for v in gw["volumeMounts"]), "适配器路径已占用")
    require(not any(v["name"] == KEY for v in gw.get("env", [])), "同名环境变量已存在")
    require(sys.stdin.isatty(), "请在交互终端运行")
    token = getpass.getpass("Qwen3.8-27B Token（不含 Bearer）：").strip()
    require(token and all(33 <= ord(c) <= 126 for c in token), "Token 格式错误")
    result, provider = probe("deployment/gateway", raw, token)
    name = "gateway-title-qwen38-" + secrets.token_hex(6)
    # Capture only this change. No live credential or full Deployment goes to disk.
    record = {"mount": mount, "source": cm["metadata"]["name"], "originalSha": sha(raw)}
    latest = get("configmap", record["source"])
    require(latest["metadata"]["resourceVersion"] == cm["metadata"]["resourceVersion"], "源配置在预检期间发生变化")
    create("Secret", name, type="Opaque", data={"token":base64.b64encode(token.encode()).decode()})
    obj = {"apiVersion":"v1","kind":"ConfigMap","immutable":True,
           "metadata":{"name":name,"annotations":{OWNER:json.dumps(record)}},
           "data":{"config.yaml":result["yaml"], FILE:provider}}
    read("create","-f","-", data=json.dumps(obj).encode())
    after = copy.deepcopy(before)
    c = one(after["containers"], "name", "gateway")
    one(c["volumeMounts"],"mountPath",CONFIG).update(name=VOL, subPath="config.yaml", readOnly=True)
    c["volumeMounts"].append({"mountPath":PROVIDER,"name":VOL,"subPath":FILE,"readOnly":True})
    c.setdefault("env", []).append({"name":KEY,"valueFrom":{"secretKeyRef":{"name":name,"key":"token"}}})
    after["volumes"].append({"name":VOL,"configMap":{"name":name}})
    patch(d,before,after)
    print("QWEN_TITLE_ROLLOUT_STARTED", name)


def rollback(d):
    before, _, mount, cm, _ = info(d)
    require(mount["name"] == VOL, "当前 Gateway 未挂载本次标题配置")
    record = json.loads(cm["metadata"]["annotations"][OWNER])
    after = copy.deepcopy(before)
    c = one(after["containers"],"name","gateway")
    original = one(after["volumes"],"name",record["mount"]["name"])["configMap"]
    require(original["name"] == record["source"], "原配置卷已更换")
    key = record["mount"]["subPath"]
    if original.get("items"):
        key = one(original["items"],"path",key)["key"]
    require(sha(get("configmap", original["name"])["data"][key]) == record["originalSha"], "原配置已更改，请核对")
    cm_name = cm["metadata"]["name"]
    entry = one(c["env"],"name",KEY)
    require(entry.get("valueFrom",{}).get("secretKeyRef",{}) == {"name":cm_name,"key":"token"}, "标题凭据引用已变更")
    c["env"].remove(entry)
    adapter = one(c["volumeMounts"],"mountPath",PROVIDER)
    require(adapter["name"] == VOL and adapter["subPath"] == FILE, "适配器已更换")
    c["volumeMounts"].remove(adapter)
    c["volumeMounts"][c["volumeMounts"].index(one(c["volumeMounts"],"mountPath",CONFIG))] = record["mount"]
    require(all(m["name"] != VOL for group in ("containers","initContainers","ephemeralContainers")
                for container in after.get(group,[]) for m in container.get("volumeMounts",[])), "其他容器已引用标题卷")
    after["volumes"].remove(one(after["volumes"],"name",VOL))
    patch(d,before,after)
    print("QWEN_TITLE_ROLLBACK_STARTED", record["source"])


def verify(d):
    _, _, mount, cm, raw = info(d)
    require(mount["name"] == VOL and OWNER in cm["metadata"].get("annotations",{}), "标题配置尚未提交")
    n = d["spec"]["replicas"]
    s = d["status"]
    require(n > 0 and s.get("observedGeneration") == d["metadata"]["generation"] and
            all(s.get(k) == n for k in ("updatedReplicas","readyReplicas","availableReplicas","replicas")), "Gateway 仍在滚动")
    probe("deployment/gateway",raw)
    print(f"QWEN_TITLE_VERIFIED Gateway 就绪 {n}/{n}，已抽测一个新版 Pod")


if __name__ == "__main__":
    actions = {"install":install,"verify":verify,"rollback":rollback}
    if len(sys.argv) != 2 or sys.argv[1] not in actions:
        sys.exit("用法：python3 qwen38-title.pyz install|verify|rollback")
    try:
        actions[sys.argv[1]](get("deployment","gateway"))
    except (ValueError, KeyError, StopIteration) as exc:
        sys.exit("标题发布停止：" + str(exc))
