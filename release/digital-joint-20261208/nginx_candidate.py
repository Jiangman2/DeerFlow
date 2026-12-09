"""Prepare a local R4 nginx diff from one running Pod. No cluster writes."""
import difflib
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile


CHAT = "/api/v1/integrations/digital-employees/chat"
OA = "/api/v1/integrations/oa/policy-flow/jobs"
PACKAGE_CONF = "source/k8s/local-pvc/nginx.conf"
K = ["kubectl", "-n", "deer-flow"]


def read(*args):
    return subprocess.check_output(K + list(args))


def block(conf, path):
    # These two exact locations consist only of flat directive lines.
    pattern = rf"(?m)^([ \t]*)location[ \t]+=[ \t]+{re.escape(path)}[ \t]*\{{[^\n]*\n([^{{}}]*?)^\1\}}[ \t]*$"
    matches = list(re.finditer(pattern, conf))
    if len(matches) != 1:
        sys.exit(f"无法唯一识别 {path} 的配置块，请复核")
    return matches[0]


def gateway(block_text):
    targets = re.findall(r"(?m)^\s*proxy_pass\s+(\S+);\s*$", block_text)
    if len(targets) != 1:
        sys.exit("未能确认 OA 机器接口使用的 Gateway 上游")
    return targets[0]


def candidate(conf, fragment, source_upstream):
    if re.search(rf"(?m)^\s*location\s+=\s+{re.escape(CHAT)}\s*\{{", conf):
        sys.exit("发现已有数字员工路由，请先复核")
    anchor = block(conf, OA)
    upstream = gateway(anchor.group())
    # A URI suffix or rewrite specific to OA must never be copied onto chat.
    if not re.fullmatch(r"https?://[a-zA-Z0-9_$.:-]+", upstream):
        sys.exit("OA 上游含路径或特殊格式，请先复核")
    addition = fragment.replace("proxy_pass " + source_upstream + ";", "proxy_pass " + upstream + ";")
    return conf[:anchor.start()] + addition + "\n\n" + conf[anchor.start():], upstream


def main():
    pkg = Path(sys.argv[1])
    raw = (pkg / PACKAGE_CONF).read_bytes()
    expected = json.loads((pkg / "release.json").read_bytes())["files"]["k8s/local-pvc/nginx.conf"]["result"]
    if hashlib.sha256(raw).hexdigest() != expected:
        sys.exit("包内 Nginx 源码校验失败")
    fragment = block(raw.decode(), CHAT).group()
    pods = json.loads(read("get", "pod", "-l", "app=nginx", "-o", "json"))["items"]
    ready = [p for p in pods if not p["metadata"].get("deletionTimestamp") and
             any(c["type"] == "Ready" and c["status"] == "True" for c in p["status"].get("conditions", [])) and
             any(c["name"] == "nginx" for c in p["spec"]["containers"])]
    if not ready:
        sys.exit("没有找到就绪的 nginx Pod")
    pod = ready[0]["metadata"]["name"]
    print("采样 Pod:", pod)
    samples = {}
    for label, path in [("template", "/etc/nginx/nginx.conf.template"), ("runtime", "/tmp/nginx.conf")]:
        before = read("exec", pod, "-c", "nginx", "--", "cat", path).decode()
        after, upstream = candidate(before, fragment, gateway(fragment))
        samples[label] = before, after
        print(label, "参照 OA 的上游:", upstream)
    dest = Path(tempfile.mkdtemp(prefix="digital-employee-r4-nginx.", dir=Path.home()))
    for label, (before, after) in samples.items():
        (dest / (label + ".before.conf")).write_bytes(before.encode())
        (dest / (label + ".candidate.conf")).write_bytes(after.encode())
        delta = difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                     fromfile=label+".before.conf", tofile=label+".candidate.conf", n=0)
        (dest / (label + ".diff")).write_bytes("".join(delta).encode())
    print("R4_NGINX_CANDIDATE_READY", dest)


if __name__ == "__main__":
    main()
