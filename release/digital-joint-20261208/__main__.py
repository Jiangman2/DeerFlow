"""Operator entry point on datax-01. Kubernetes changes use guarded Pod-template replacements."""
import argparse
import base64
import copy
import fcntl
import getpass
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import warnings
from urllib.parse import urlsplit
from concurrent.futures import ThreadPoolExecutor

from review import revise
import runtime_mcp
import mcp_connect
import template_check
from nginx_candidate import block, candidate, gateway as upstream, CHAT


H = Path.home()
STEM = "digital-employee-api-service-account-20261208-r4"
ARCHIVE = H / (STEM + ".tar.gz")
R4 = H / "digital-employee-lake-r4.FcSy8SgR"
INNER = H / "digital-employee-r4-nginx.7om0lzth"
EDGE = "/var/tmp/digital-employee-r4-edge.NYLoIOoN"
STATE = H / ".deerflow-joint-r4-dec08"
REL = "df-joint-r4-1208"
ACCOUNT = "3676d214-2c4e-4644-b295-ac5483831f5d"
EMPLOYEE = "勘探失利井分析专家"
MCP = "xxsj-data-center"
RUNTIME_PATH = "/app/backend/.deer-flow/runtime-config/extensions_config.json"
ENTRY = {"enabled": True, "type": "http", "url": "http://10.77.74.212:8061/mcp"}
RULES = "backend/app/gateway/procurement_review/rules.py"
PY = "/app/backend/.venv/bin/python"
API = "/api/v1/integrations/digital-employees/chat"
K = ["kubectl", "-n", "deer-flow"]


def check(ok, message):
    if not ok:
        raise ValueError(message)


def kb(*args, data=None, sensitive=False):
    result = subprocess.run(K + list(args), input=data, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE if sensitive else None)
    check(result.returncode == 0, "kubectl 操作失败：" + " ".join(args[:2]))
    return result.stdout


def get(resource):
    return json.loads(kb("get", resource, "-o", "json"))


def one(items, key, value):
    found = [i for i in items if i.get(key) == value]
    check(len(found) == 1, "配置无法唯一定位：" + value)
    return found[0]


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def write_state(path, obj):
    with tempfile.NamedTemporaryFile(dir=STATE, delete=False) as f:
        f.write(json.dumps(obj).encode())
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def jsonbytes(doc):
    return json.dumps(doc, ensure_ascii=False).encode()


def release_files():
    check(digest(ARCHIVE.read_bytes()) == "32317f8baa7d863d5b41457df1af847515e27f799676fb24a722e4151f2a31b0",
          "R4 压缩包校验失败")
    with tarfile.open(ARCHIVE) as tf:
        return {m.name[len(STEM)+1:]: tf.extractfile(m).read() for m in tf if m.isfile()}


def rev(deploy):
    return deploy["metadata"]["annotations"]["deployment.kubernetes.io/revision"]


def stable(deploy):
    n = deploy["spec"]["replicas"]
    s = deploy["status"]
    check(n and s.get("observedGeneration", 0) >= deploy["metadata"]["generation"]
          and all(s.get(k, 0) == n for k in ("replicas", "updatedReplicas", "availableReplicas", "readyReplicas")),
          deploy["metadata"]["name"] + " 尚在滚动或有副本不可用，运行 status 查看")


def patch(name, before, after, uid):
    ops = [{"op":"test","path":"/metadata/uid","value":uid},
           {"op":"test","path":"/spec/template","value":before},
           {"op":"replace","path":"/spec/template","value":after}]
    args = ("patch", "deployment/"+name, "--type=json", "--patch-file=/dev/stdin", "-o", "name")
    for flags in [("--dry-run=server",), ()]:
        kb(*args, *flags, data=jsonbytes(ops), sensitive=True)


def resource(kind, fields):
    name = REL + "-" + digest(jsonbytes(fields))[:12] if kind == "ConfigMap" else REL+"-credentials"
    doc = {"apiVersion":"v1", "kind":kind, "metadata":{"name":name}, "immutable":True, **fields}
    existing = kb("get", kind.lower()+"/"+name, "--ignore-not-found", "-o", "json", sensitive=True)
    if existing:
        existing = json.loads(existing)
        check(existing.get("immutable") and all(existing.get(k) == v for k,v in fields.items()),
              "已有发布资源与本次输入不同："+name)
    else:
        kb("create", "-f", "-", "-o", "name", data=jsonbytes(doc), sensitive=True)
    return name


def cm_source(spec, mount):
    v = one(spec["volumes"], "name", mount["name"])
    cm = get("configmap/"+v["configMap"]["name"])
    key = mount["subPath"]
    if "items" in v["configMap"]:
        key = one(v["configMap"]["items"], "path", key)["key"]
    return v, cm, key


def clone_cm(cm, key, value):
    data = dict(cm["data"])
    data[key] = value
    fields = {"data":data}
    if cm.get("binaryData"):
        fields["binaryData"] = cm["binaryData"]
    return resource("ConfigMap", fields)


def save_apply(name, dep, template, extra=None):
    path = STATE / (name+".json")
    st = {"uid":dep["metadata"]["uid"], "revision":rev(dep), "before":dep["spec"]["template"],
          "after":template, **(extra or {})}
    write_state(path, st)
    if st.get("runtime_mcp"):
        ensure_runtime_entry()
    patch(name, st["before"], template, st["uid"])
    print(name, "滚动已启动；原修订", st["revision"], flush=True)


def resume(name):
    path = STATE/(name+".json")
    if not path.exists():
        return False
    st = json.loads(path.read_bytes())
    dep = get("deployment/"+name)
    check(dep["metadata"]["uid"] == st["uid"], "Deployment 已被重新创建")
    live = dep["spec"]["template"]
    check(any(template_check.same(live, x) for x in (st["before"],st["after"])),
          template_check.explain(st["after"],live))
    if st.get("runtime_mcp"):
        ensure_runtime_entry()
    if template_check.same(live, st["before"]):
        patch(name, live, st["after"], st["uid"])
    else:
        check(template_check.same(live, st["after"]), "部署模板已另有改动，请复核")
    print(name, "使用已记录的发布计划", flush=True)
    return True


POD_BOOTSTRAP = """import os, sys
root, source = sys.argv[1:3]
del sys.argv[1:3]
os.chdir(root)
sys.path[:0] = [root, os.path.join(root, "packages", "harness")]
exec(compile(source, "<gateway-probe>", "exec"), {"__name__": "__main__"})
"""


def pod_python(script, *args, data=None, pod="deployment/gateway", sensitive=False):
    return kb("exec","-i",pod,"-c","gateway","--",PY,"-B","-c",POD_BOOTSTRAP,"/app/backend",script,*args,
              data=data,sensitive=sensitive)


def runtime_entry(action):
    result = pod_python(inspect.getsource(runtime_mcp), action, RUNTIME_PATH, MCP, json.dumps(ENTRY)).strip()
    check(result in (b"present", b"absent"), "无法确认 Gateway 运行配置")
    return result == b"present"


def ensure_runtime_entry():
    check(runtime_entry("add") and runtime_entry("check"), "运行配置未读回新 MCP")
    print("MCP_RUNTIME_ENTRY_VERIFIED", MCP, flush=True)


def runtime_volume(spec, gw):
    matches = [m for m in gw["volumeMounts"] if m["mountPath"] == RUNTIME_PATH or
               RUNTIME_PATH.startswith(m["mountPath"].rstrip("/") + "/")]
    check(matches, "Gateway 运行配置缺少挂载")
    mount = max(matches, key=lambda m: len(m["mountPath"]))
    volume = one(spec["volumes"], "name", mount["name"])
    claim = volume.get("persistentVolumeClaim", {})
    check(mount["mountPath"] != RUNTIME_PATH and not mount.get("readOnly") and
          claim.get("claimName") and not claim.get("readOnly"), "Gateway 运行配置目录需要可写 PVC")
    return claim["claimName"]


NO_PROXY_READ = """import os,json
print(json.dumps({k:os.environ[k] for k in ("NO_PROXY","no_proxy") if k in os.environ}))
"""


def from_environment_source(gw, name):
    for source in gw.get("envFrom", []):
        prefix = source.get("prefix", "")
        if not name.startswith(prefix):
            continue
        key = name[len(prefix):]
        for field, kind in (("configMapRef","configmap"), ("secretRef","secret")):
            if field in source:
                fmt = 'go-template={{range $k, $_ := .data}}{{if eq $k "'+key+'"}}found{{end}}{{end}}'
                if kb("get", kind+"/"+source[field]["name"], "--ignore-not-found", "-o", fmt, sensitive=True).strip():
                    return True
    return False


def configure_mcp_direct(gw, current):
    host = urlsplit(ENTRY["url"]).hostname
    env = gw.setdefault("env", [])
    for name, desired in mcp_connect.bypass_values(current, host).items():
        matches = [v for v in env if v["name"] == name]
        check(len(matches)<=1, name+" 在 Gateway 环境中重复")
        if matches:
            item = matches[0]
            if "valueFrom" in item:
                alias = "DF_MCP_PREVIOUS_"+name
                check(all(v["name"]!=alias for v in env), "代理环境变量名冲突")
                env.insert(env.index(item), {"name":alias, "valueFrom":item.pop("valueFrom")})
                item["value"] = "$("+alias+")"
            item["value"] = mcp_connect.append_host(item.get("value",""), host)
        elif name in current and from_environment_source(gw, name):
            # Kubelet expands envFrom values before evaluating explicit env entries.
            env.append({"name":name,"value":"$("+name+"),"+host})
        else:
            # Image-provided literal defaults have no Kubernetes reference to preserve.
            env.append({"name":name,"value":desired.replace("$","$$")})


def check_mcp(mode, pod="deployment/gateway"):
    print(pod_python(inspect.getsource(mcp_connect),json.dumps(ENTRY),mode,pod=pod).decode().strip(),flush=True)


BIND = """import asyncio, sys
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from deerflow.config.app_config import get_app_config
from app.gateway.auth.repositories.sqlite import SQLiteUserRepository
from app.gateway.auth.cnooc import platform_token_matches_user
async def main():
    db=create_async_engine(get_app_config().database.app_sqlalchemy_url,connect_args={"server_settings":{"default_transaction_read_only":"on"}})
    try:
        user=await SQLiteUserRepository(async_sessionmaker(db,expire_on_commit=False)).get_user_by_id(sys.argv[1])
        if not user or user.is_disabled or not platform_token_matches_user(user, sys.stdin.buffer.read().decode()):
            raise SystemExit(1)
    finally: await db.dispose()
asyncio.run(main())
"""


def merged_code(files):
    meta = json.loads(files["release.json"])["files"]
    paths = [p for p in meta if p.startswith("backend/app/gateway/")]
    reader = """import base64,json,sys
from pathlib import Path
print(json.dumps({n:base64.b64encode((Path('/app')/n).read_bytes()).decode() if (Path('/app')/n).is_file() else None for n in json.loads(sys.argv[1])}))
"""
    sampled = json.loads(pod_python(reader, json.dumps(paths+[RULES])))
    final = {}
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        for n in paths:
            if sampled[n] is not None:
                p = root/n
                p.parent.mkdir(parents=True,exist_ok=True)
                p.write_bytes(base64.b64decode(sampled[n]))
        subprocess.run(["git","-c","core.autocrlf=false","apply","--no-index","-"], input=files["gateway.patch"], cwd=root, check=True)
        for n in paths:
            raw = (root/n).read_bytes()
            check(raw == (R4/n).read_bytes(), "与现场已测 R4 合并源码不同："+n)
            compile(raw,n,"exec")
            final[n] = raw.decode()
    final[RULES] = revise(base64.b64decode(sampled[RULES]).decode())
    return final


def publish_gateway():
    if resume("gateway"):
        return
    dep = get("deployment/gateway")
    stable(dep)
    t = copy.deepcopy(dep["spec"]["template"])
    spec = t["spec"]
    gw = one(spec["containers"],"name","gateway")
    print("Gateway 运行配置 PVC:", runtime_volume(spec,gw),flush=True)
    current = ENTRY if runtime_entry("check") else None
    code = merged_code(release_files())
    prompt_check = """import sys
from app.gateway.procurement_review import rules
exec(compile(sys.stdin.buffer.read(),rules.__file__,"exec"),rules.__dict__)
from app.gateway.procurement_review import service
prompt=service.build_prompt({"id":"sample","request_id":"sample","payload":{"files":[]}},[])
if prompt.count("【检查规则】")!=8 or not all(x in prompt for x in ("预算文件缺失","缺少原图","每条点名","单列无法判断","五列表格","从1到8")):
    raise SystemExit("审查服务调用的提示词未命中新规则")
print("REVIEW_PROMPT_OK")
"""
    print(pod_python(prompt_check,data=code[RULES].encode()).decode().strip(),flush=True)
    configure_mcp_direct(gw, json.loads(pod_python(NO_PROXY_READ)))
    check_mcp("preview")
    warnings.simplefilter("error", getpass.GetPassWarning)
    token = getpass.getpass("服务账号当前有效的数据湖 Token（隐藏）：").strip()
    api_key = getpass.getpass("正式调用方专用 API Key（隐藏，至少32位）：").strip()
    check(token and token != api_key and len(api_key)>=32 and all(33<=ord(c)<=126 for c in api_key), "两项凭据须独立且格式有效")
    pod_python(BIND, ACCOUNT, data=token.encode(),sensitive=True)
    secret = resource("Secret", {"data":{k:base64.b64encode(v.encode()).decode() for k,v in
                                          {"token":token,"api-key":api_key}.items()}})
    mounts = gw["volumeMounts"]
    files = {p.rsplit("/",1)[1]:s for p,s in code.items()}
    check(len(files)==len(code), "源码挂载名称冲突")
    code_cm = resource("ConfigMap", {"data": files})
    check(all(v["name"] != REL for v in spec["volumes"]), "发布卷已被占用")
    spec["volumes"].append({"name":REL,"configMap":{"name":code_cm}})
    for p in code:
        mp = "/app/"+p
        mounts[:] = [m for m in mounts if m["mountPath"]!=mp]
        mounts.append({"name":REL,"mountPath":mp,"subPath":p.rsplit("/",1)[1],"readOnly":True})
    values = {"DIGITAL_EMPLOYEE_CHAT_ENABLED":"true", "DIGITAL_EMPLOYEE_CHAT_ALLOWED_AGENT_IDS":EMPLOYEE,
              "DIGITAL_EMPLOYEE_CHAT_SERVICE_USER_ID":ACCOUNT, "DIGITAL_EMPLOYEE_CHAT_RUN_TIMEOUT_SECONDS":"600"}
    env = [{"name":k,"value":v} for k,v in values.items()]
    env += [{"name":k,"valueFrom":{"secretKeyRef":{"name":secret,"key":v}}} for k,v in
            {"DIGITAL_EMPLOYEE_CHAT_API_KEY":"api-key","DIGITAL_EMPLOYEE_DATALAKE_PLATFORM_TOKEN":"token"}.items()]
    names = {v["name"] for v in env}
    gw["env"] = [v for v in gw.get("env",[]) if v["name"] not in names]+env
    save_apply("gateway",dep,t,{"code":{k:digest(v.encode()) for k,v in code.items()},
                                "runtime_mcp":True,"previous_mcp":current})


def deployed(name):
    st = json.loads((STATE/(name+".json")).read_bytes())
    dep = get("deployment/"+name)
    stable(dep)
    check(dep["metadata"]["uid"] == st["uid"], "UID_CHANGED "+name)
    live = dep["spec"]["template"]
    comparison = template_check.explain(st["after"], live)
    check(template_check.same(st["after"],live), name+" "+comparison)
    print(name, comparison, flush=True)
    return dep, st


def verify_gateway():
    dep, st = deployed("gateway")
    labels = ",".join(k+"="+v for k,v in dep["spec"]["selector"]["matchLabels"].items())
    rs = json.loads(kb("get","replicasets","-l",labels,"-o","json"))["items"]
    owner = {r["metadata"]["uid"] for r in rs if any(o["uid"]==st["uid"] for o in r["metadata"].get("ownerReferences",[]))
             and r["metadata"].get("annotations",{}).get("deployment.kubernetes.io/revision") == rev(dep)}
    pods = [p["metadata"]["name"] for p in json.loads(kb("get","pods","-l",labels,"-o","json"))["items"] if not p["metadata"].get("deletionTimestamp")
            and any(o["uid"] in owner for o in p["metadata"].get("ownerReferences",[]))]
    check(len(pods)==dep["spec"]["replicas"], "当前修订的 Pod 数量不符")
    script = """import hashlib,json,os,sys,http.client
from pathlib import Path
for path,expected in json.loads(sys.argv[1]).items():
    if hashlib.sha256((Path('/app')/path).read_bytes()).hexdigest()!=expected: raise SystemExit(2)
from deerflow.config.extensions_config import ExtensionsConfig
entry=json.loads(Path(ExtensionsConfig.resolve_config_path()).read_bytes())['mcpServers'].get('xxsj-data-center')
if entry!=json.loads(sys.argv[2]): raise SystemExit(3)
c=http.client.HTTPConnection('127.0.0.1',8001,timeout=10)
c.request('POST',sys.argv[3],body=b'{}',headers={'Content-Type':'application/json'})
r=c.getresponse()
if r.status!=401 or json.load(r).get('detail')!='Invalid integration credential': raise SystemExit(4)
"""
    def verify(p):
        pod_python(script,json.dumps(st["code"]),json.dumps(ENTRY),API,pod=p)
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(verify,pods))
    print("GATEWAYS_VERIFIED",len(pods),flush=True)
    check_mcp("native",pods[0])


def publish_inner():
    if resume("nginx"):
        return
    dep = get("deployment/nginx")
    stable(dep)
    t = copy.deepcopy(dep["spec"]["template"])
    spec = t["spec"]
    c = one(spec["containers"],"name","nginx")
    v, cm, key = cm_source(spec,one(c["volumeMounts"],"mountPath","/etc/nginx/nginx.conf.template"))
    fragment = block(release_files()["source/k8s/local-pvc/nginx.conf"].decode(),CHAT).group()
    new = {}
    for label,path in [("template","/etc/nginx/nginx.conf.template"),("runtime","/tmp/nginx.conf")]:
        raw = kb("exec","deployment/nginx","-c","nginx","--","cat",path)
        check(raw==(INNER/(label+".before.conf")).read_bytes(), "Nginx "+label+" 已变化")
        new[label],_ = candidate(raw.decode(),fragment,upstream(fragment))
        check(new[label].encode()==(INNER/(label+".candidate.conf")).read_bytes(),"Nginx 候选已变化")
    check(cm["data"][key].encode()==(INNER/"template.before.conf").read_bytes(),"Nginx ConfigMap 已变化")
    v["configMap"]["name"]=clone_cm(cm,key,new["template"])
    save_apply("nginx",dep,t)


def restore(name):
    path=STATE/(name+".json")
    if not path.exists():
        return
    st=json.loads(path.read_bytes())
    dep=get("deployment/"+name)
    check(dep["metadata"]["uid"]==st["uid"], "Deployment 已被替换")
    live = dep["spec"]["template"]
    check(any(template_check.same(live, x) for x in (st["before"],st["after"])), name+" "+template_check.explain(st["after"],live))
    if st.get("runtime_mcp") and st["previous_mcp"] is None:
        check(not runtime_entry("remove"), "未能撤下本次登记的 MCP")
    if not template_check.same(live,st["before"]):
        check(template_check.same(live,st["after"]), name+" 发布后另有改动，请人工合并回退")
        patch(name,live,st["before"],st["uid"])
    print(name,"恢复原模板；等待原副本就绪",flush=True)
    subprocess.run(K+["rollout","status","deployment/"+name,"--timeout=12h"],check=True)
    if name=="gateway" and not st.get("runtime_mcp") and st["previous_mcp"] is None:
        # The init container merges persisted runtime entries over the seed. Remove
        # only the exact entry we introduced; other registrations may have changed.
        pod_python('''import json,os,sys,tempfile
from pathlib import Path
p=Path(os.environ["DEER_FLOW_EXTENSIONS_CONFIG_PATH"]).resolve(strict=True)
raw=p.read_bytes()
cfg=json.loads(raw)
servers=cfg.get("mcpServers",{})
name="xxsj-data-center"
if name not in servers: sys.exit(0)
if servers[name]!=json.loads(sys.argv[1]): sys.exit("同名 MCP 已变化，保留供复核")
del servers[name]
st=p.stat()
with tempfile.NamedTemporaryFile(dir=p.parent,delete=False) as f:
    tmp=Path(f.name)
try:
    tmp.write_text(json.dumps(cfg,ensure_ascii=False,indent=2)+"\\n",encoding="utf8")
    if (tmp.stat().st_uid,tmp.stat().st_gid)!=(st.st_uid,st.st_gid):
        os.chown(tmp,st.st_uid,st.st_gid)
    os.chmod(tmp,st.st_mode & 0o777)
    if p.read_bytes()!=raw: sys.exit("运行配置并发修改，请重新运行回退")
    os.replace(tmp,p)
finally: tmp.unlink(missing_ok=True)
''',json.dumps(ENTRY))
    path.rename(STATE/(name+"-restored-"+str(os.getpid())+".json"))


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("action",choices=["gateway","ingress","edge","status","rollback"])
    action=ap.parse_args().action
    os.umask(0o077)
    STATE.mkdir(mode=0o700,exist_ok=True)
    with (STATE/"lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if action=="gateway":
            publish_gateway()
        elif action=="ingress":
            verify_gateway()
            publish_inner()
        elif action=="edge":
            deployed("gateway")
            deployed("nginx")
            raw=kb("exec","deployment/nginx","-c","nginx","--","cat","/tmp/nginx.conf")
            check(raw==(INNER/"runtime.candidate.conf").read_bytes(),"内层运行配置与候选不一致")
            from edge import activate
            write_state(STATE/"edge.json",{"pending":True})
            activate(EDGE)
            write_state(STATE/"edge.json",{"applied":True})
        elif action=="rollback":
            if (STATE/"edge.json").exists():
                from edge import activate
                activate(EDGE,undo=True)
                (STATE/"edge.json").unlink()
            restore("nginx")
            restore("gateway")
        else:
            for name in ("gateway","nginx"):
                dep=get("deployment/"+name)
                s=dep["status"]
                print(name,"desired",dep["spec"]["replicas"],"updated",s.get("updatedReplicas",0),"available",s.get("availableReplicas",0))


if __name__=="__main__":
    try:
        main()
    except (OSError,ValueError,KeyError,subprocess.SubprocessError) as error:
        sys.exit(str(error))
