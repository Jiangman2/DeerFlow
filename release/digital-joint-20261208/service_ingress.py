"""Publish the tested digital employee route on the production NodePort backend."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time
import zipfile

from nginx_candidate import CHAT, OA, block, candidate, gateway

DEP = "nginx-security-heai-20261012-r1"
BASE = "nginx-procurement-route-a3bd06646d026d02"
SERVICE = "nginx-nodeport"
TEMPLATE = "/etc/nginx/nginx.conf.template"
KEY = "nginx.conf"
HOST = "cnoocclaw.cnooc.com.cn"


def require(ok, msg):
    if not ok:
        raise SystemExit(msg)


def kub(*args, data=None):
    return subprocess.check_output(["kubectl", "-n", "deer-flow", *args], input=data)


def obj(kind, name):
    return json.loads(kub("get", kind, name, "-o", "json"))


def owned(obj_, kind, uid):
    return any(r.get("controller") and r["kind"] == kind and r["uid"] == uid
               for r in obj_["metadata"].get("ownerReferences", []))


def backends(dep):
    svc = obj("service", SERVICE)
    require(svc["spec"].get("selector") == {"app": DEP} and
            any(p.get("nodePort") == 32026 and p["targetPort"] == 2026
                for p in svc["spec"]["ports"]), "32026 的 Service 映射已变化")
    slices = json.loads(kub("get", "endpointslices", "-l", "kubernetes.io/service-name="+SERVICE,
                            "-o", "json"))
    pods = set()
    for item in slices["items"]:
        for ep in item["endpoints"]:
            if ep.get("conditions", {}).get("ready") is False:
                continue
            ref = ep.get("targetRef", {})
            require(ref.get("kind") == "Pod", "端点未引用 Pod")
            pod = obj("pod", ref["name"])
            require(ref.get("uid") in (None, pod["metadata"]["uid"]), "端点已更换")
            rs = next(r for r in pod["metadata"]["ownerReferences"]
                      if r.get("controller") and r["kind"] == "ReplicaSet")
            replica = obj("rs", rs["name"])
            require(rs["uid"] == replica["metadata"]["uid"] and owned(replica,"Deployment",dep["metadata"]["uid"]),
                    "Service 有其他 Deployment 的端点，请复核")
            pods.add(ref["name"])
    require(pods, "Service 暂无就绪端点")
    return sorted(pods)


def read_file(pod, path):
    return kub("exec",pod,"-c","nginx","--","cat",path).decode()


def switch(dep, idx, old, new):
    pointer = f"/spec/template/spec/volumes/{idx}/configMap/name"
    ops = [{"op":"test","path":"/metadata/uid","value":dep["metadata"]["uid"]},
           {"op":"test","path":"/spec/template","value":dep["spec"]["template"]},
           {"op":"replace","path":pointer,"value":new}]
    # Send via stdin so that the original template never enters the process arguments.
    kub("patch","deployment",DEP,"--type=json","--patch-file=/dev/stdin",data=json.dumps(ops).encode())
    print("配置已切换",old,"->",new,flush=True)


def probe(url):
    for _ in range(6):
        r = subprocess.run(["curl","--noproxy","*","-sS","--max-time","8","-H","Host: "+HOST,
                            "-H","Content-Type: application/json","-d","{}","-w","\n%{http_code}",url+CHAT],
                           capture_output=True)
        body, _, status = r.stdout.rpartition(b"\n")
        try:
            if status == b"401" and json.loads(body).get("detail") == "Invalid integration credential":
                print("DIGITAL_AUTH_ROUTE_OK",url,flush=True)
                return
        except (ValueError, AttributeError):
            pass
        time.sleep(2)
    raise SystemExit("正式鉴权特征未命中 "+url+" HTTP="+status.decode(errors="replace"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action",choices=["publish","rollback"])
    action = ap.parse_args().action
    with zipfile.ZipFile(sys.argv[0]) as z:
        fragment = z.read("route.conf").decode()
    dep = obj("deployment",DEP)
    spec = dep["spec"]["template"]["spec"]
    vols = spec["volumes"]
    idx, = [i for i,v in enumerate(vols) if v["name"] == "nginx-config"]
    container, = [c for c in spec["containers"] if c["name"]=="nginx"]
    require(any(m["name"]=="nginx-config" and m["mountPath"]==TEMPLATE and m.get("subPath")==KEY
                for m in container["volumeMounts"]), "配置挂载已变化")
    old = vols[idx]["configMap"]["name"]
    original = obj("configmap",BASE)
    data = dict(original["data"])
    before = data[KEY]
    data[KEY], _ = candidate(before,fragment,gateway(fragment))
    content = {"data":data}
    if "binaryData" in original:
        content["binaryData"] = original["binaryData"]
    name = "nginx-security-employee-"+hashlib.sha256(json.dumps(content,sort_keys=True).encode()).hexdigest()[:16]
    require(old in (BASE,name), "正式 ConfigMap 已另有变更，请复核")
    if action=="rollback":
        if old==name:
            switch(dep,idx,old,BASE)
        kub("rollout","status","deployment/"+DEP,"--timeout=30m")
        print("ROLLBACK_OK")
        return
    desired = {"apiVersion":"v1","kind":"ConfigMap","metadata":{"name":name},"immutable":True,**content}
    pods = backends(dep)
    if old==BASE:
        for pod in pods:
            require(read_file(pod,TEMPLATE)==before,"运行模板与原 ConfigMap 不同")
            runtime=read_file(pod,"/tmp/nginx.conf")
            require(gateway(block(runtime,OA).group())=="http://gateway:8001","正式 OA 上游已变化")
            rendered,_=candidate(runtime,fragment,gateway(fragment))
            kub("exec","-i",pod,"-c","nginx","--","sh","-ec",
                'f=$(mktemp /tmp/nginx-employee.XXXXXXXX); trap \'rm -f "$f"\' EXIT; cat >"$f"; nginx -t -c "$f"',
                data=rendered.encode())
        if not kub("get","configmap",name,"--ignore-not-found","-o","name").strip():
            kub("create","-f","-",data=json.dumps(desired).encode())
    cm=obj("configmap",name)
    require(all(cm.get(k)==v for k,v in content.items()) and cm.get("immutable") is True and
            cm.get("binaryData",{})==content.get("binaryData",{}),"目标 ConfigMap 内容不同")
    if old==BASE:
        switch(dep,idx,old,name)
    kub("rollout","status","deployment/"+DEP,"--timeout=30m")
    for pod in backends(dep):
        require(read_file(pod,TEMPLATE)==data[KEY],"端点模板与发布内容不同")
        require(block(read_file(pod,"/tmp/nginx.conf"),CHAT).group()==fragment.replace(gateway(fragment),"http://gateway:8001"),
                "端点实际路由与预期不同")
    probe("http://10.77.79.131:32026")
    probe("https://"+HOST)


if __name__=="__main__":
    main()
