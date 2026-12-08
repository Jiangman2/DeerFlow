"""Prepare an upload-staging overlay from the running Gateway. No cluster writes."""

import ast
import base64
import hashlib
import json
import subprocess
import tempfile
import uuid
import zipfile
from pathlib import Path

NS = "deer-flow"
BACKEND = "/app/backend"
APP = BACKEND + "/app/gateway/app.py"
UPLOADS = BACKEND + "/app/gateway/routers/uploads.py"
STAGING = BACKEND + "/packages/harness/deerflow/uploads/staging.py"
ENV = "DEER_FLOW_UPLOAD_STAGING_ROOT"


def kubectl(*args):
    return subprocess.check_output(["kubectl", "-n", NS, *args], text=True)


def named(items, name):
    return next(item for item in items if item["name"] == name)


def verify_shared_lock(home, pods):
    """Check that a second node sees the lock on the actual Gateway PVC."""
    first = pods[0]
    second = next((p for p in pods if p["spec"]["nodeName"] != first["spec"]["nodeName"]), None)
    if second is None:
        raise SystemExit("需要两个不同节点的 Ready Gateway 验证跨节点文件锁。")
    path = home + "/.upload-lock-check-" + uuid.uuid4().hex
    python = BACKEND + "/.venv/bin/python"
    def command(pod, script, *args):
        return ["kubectl", "-n", NS, "exec", "-i", pod["metadata"]["name"], "-c", "gateway",
                "--", python, "-B", "-c", script, path, *args]

    holder = """
import fcntl, os, select, sys
p = sys.argv[1]
with open(p, 'xb') as f:
    try:
        fcntl.flock(f, fcntl.LOCK_EX)
        print('LOCKED', flush=True)
        select.select([sys.stdin], [], [], 45)
    finally:
        os.unlink(p)
"""
    observer = """
import fcntl, sys
with open(sys.argv[1], 'rb+') as f:
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print('LOCK_VISIBLE')
    else:
        sys.exit('共享卷未实现跨节点互斥，停止生成上线配置')
"""
    with subprocess.Popen(command(first, holder), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        try:
            if proc.stdout.readline().strip() != "LOCKED":
                raise RuntimeError("创建共享卷测试锁失败")
            result = subprocess.check_output(command(second, observer), stdin=subprocess.DEVNULL, text=True, timeout=20)
            if result.strip() != "LOCK_VISIBLE":
                raise RuntimeError("未取得第二节点的锁验证结果")
        finally:
            proc.stdin.close()
        if proc.wait(timeout=30):
            raise RuntimeError("共享卷锁测试未正常退出")


def verify_staging_lifecycle(home, pod, staging):
    # Use an isolated temporary directory on the target volume. The writer dies
    # without cleanup after closing its data fd, as during a failed validation.
    check = """
import base64, os, subprocess, sys, tempfile
from pathlib import Path
source = base64.b64decode(sys.argv[2])
ns = {"__name__": "staging_test"}
exec(source, ns)
writer = '''
import base64, os, sys
from pathlib import Path
ns = {"__name__": "writer_test"}
exec(base64.b64decode(sys.argv[1]), ns)
fd, path = ns["create_staging_file"](prefix=".upload-", suffix=".part", dir=Path(sys.argv[2]))
os.close(fd)
print(path, flush=True)
sys.stdin.read(1)
os._exit(0)
'''
with tempfile.TemporaryDirectory(prefix=".staging-check-", dir=sys.argv[1]) as tmp:
    root = Path(tmp) / "spool"
    env = dict(os.environ, DEER_FLOW_UPLOAD_STAGING_ROOT=str(root))
    with subprocess.Popen([sys.executable, "-B", "-c", writer, sys.argv[2], tmp], env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
        try:
            line = child.stdout.readline().strip()
            if not line:
                raise RuntimeError("Test writer failed")
            part = Path(line)
            if ns["collect"](root, dry_run=False) != 0 or not part.is_file():
                raise RuntimeError("Active upload was not protected")
        finally:
            child.stdin.close()
        if child.wait(timeout=10):
            raise RuntimeError("Test writer did not exit normally")
    if ns["collect"](root, dry_run=True) != 1 or not part.is_file():
        raise RuntimeError("Dry run failed")
    if ns["collect"](root, dry_run=False) != 1 or part.exists():
        raise RuntimeError("Abandoned upload was not collected")
print("STAGING_LIFECYCLE_PASS")
"""
    encoded = base64.b64encode(staging.encode()).decode()
    if kubectl("exec", pod, "-c", "gateway", "--", BACKEND + "/.venv/bin/python", "-B",
               "-c", check, home, encoded).strip() != "STAGING_LIFECYCLE_PASS":
        raise RuntimeError("暂存文件回收验证未通过")


def patch_sources(app, uploads):
    lines = app.splitlines(keepends=True)
    blocks = [n for n in ast.walk(ast.parse(app)) if isinstance(n, ast.Try)
              and isinstance(n.body[0], ast.Assign)
              and "asyncio.to_thread(cleanup_stale_upload_staging_files)" in ast.unparse(n.body[0])]
    if len(blocks) != 1 or app.count("to_thread(cleanup_stale_upload_staging_files)") != 1:
        raise ValueError("Gateway startup cleanup differs from the supported implementation")
    block = blocks[0]
    start, end = block.lineno - 1, block.end_lineno
    if not any(isinstance(n, ast.Import) and any(a.name == "os" and not a.asname for a in n.names)
               for n in ast.parse(app).body):
        raise ValueError("Cannot locate Gateway os import")
    lines[start:end] = [" " * block.col_offset + f'if not os.environ.get("{ENV}"):\n',
                        *["    " + line if line.strip() else line for line in lines[start:end]]]
    app = "".join(lines)
    tree = ast.parse(uploads)
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and ast.unparse(n.func) == "tempfile.mkstemp"
             and any(k.arg == "suffix" and ast.unparse(k.value) == "UPLOAD_STAGING_SUFFIX" for k in n.keywords)]
    owners = {f.name for f in ast.walk(tree) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
              and any(call in set(ast.walk(f)) for call in calls)}
    expected = {"_prepare_upload_destination", "_write_parsed_markdown", "_snapshot_existing_upload"}
    if owners not in (expected, expected - {"_snapshot_existing_upload"}) or len(owners) != len(calls):
        raise ValueError(f"Unrecognised upload staging writers: {sorted(owners)}")
    lines = uploads.splitlines(keepends=True)
    for call in calls:
        i = call.lineno - 1
        if lines[i].count("tempfile.mkstemp") != 1:
            raise ValueError("Unsupported staging call layout")
        lines[i] = lines[i].replace("tempfile.mkstemp", "create_staging_file")
    marker = "from deerflow.uploads.manager import "
    uploads = "".join(lines)
    if uploads.count(marker) != 1:
        raise ValueError("Cannot locate upload imports")
    uploads = uploads.replace(marker, "from deerflow.uploads.staging import create_staging_file\n" + marker)
    compile(app, APP, "exec")
    compile(uploads, UPLOADS, "exec")
    return app, uploads


def main():
    from sys import argv

    deploy = json.loads(kubectl("get", "deploy/gateway", "-o", "json"))
    spec = deploy["spec"]["template"]["spec"]
    gateway = named(spec["containers"], "gateway")
    # Only take sources from a Ready Pod belonging to the current template.
    replicas = deploy["spec"]["replicas"]
    status = deploy["status"]
    if (status.get("observedGeneration") != deploy["metadata"]["generation"]
            or any(status.get(k) != replicas for k in ("replicas", "updatedReplicas", "availableReplicas"))):
        raise SystemExit("Gateway 正在滚动或未全部可用。请等本轮发布完成后再生成配置。")
    revision = deploy["metadata"]["annotations"]["deployment.kubernetes.io/revision"]
    sets = json.loads(kubectl("get", "rs", "-o", "json"))["items"]
    rs_uid, = [r["metadata"]["uid"] for r in sets
               if r["metadata"].get("annotations", {}).get("deployment.kubernetes.io/revision") == revision
               and any(o["uid"] == deploy["metadata"]["uid"] for o in r["metadata"].get("ownerReferences", []))]
    pods = json.loads(kubectl("get", "pods", "-o", "json"))["items"]
    ready = [p for p in pods if not p["metadata"].get("deletionTimestamp")
             and any(o["uid"] == rs_uid for o in p["metadata"].get("ownerReferences", []))
             and any(c["type"] == "Ready" and c["status"] == "True" for c in p["status"].get("conditions", []))]
    pod = ready[0]["metadata"]["name"]
    def read(*command):
        return kubectl("exec", pod, "-c", "gateway", "--", *command)

    home = read("printenv", "DEER_FLOW_HOME").strip()
    if not home.startswith("/") or any(e["name"] == ENV for e in gateway.get("env", [])):
        raise SystemExit("Gateway 暂存区或数据路径需要单独核对。")
    mount, = [m for m in gateway["volumeMounts"] if m["mountPath"] == home]
    volume = named(spec["volumes"], mount["name"])
    if not volume.get("persistentVolumeClaim") or mount.get("readOnly") or "subPathExpr" in mount:
        raise SystemExit("需要核对共享可写 PVC 及其挂载路径。")
    app, uploads = patch_sources(read("cat", APP), read("cat", UPLOADS))
    verify_shared_lock(home, ready)
    if zipfile.is_zipfile(argv[0]):
        with zipfile.ZipFile(argv[0]) as archive:
            staging = archive.read("staging.py").decode()
    else:
        staging = (Path(__file__).resolve().parents[1] / STAGING.removeprefix("/app/")).read_text(encoding="utf-8")
    verify_staging_lifecycle(home, pod, staging)
    data = {"app.py": app, "uploads.py": uploads, "staging.py": staging}
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]
    name = "gateway-upload-staging-" + digest
    cm = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name, "namespace": NS},
          "immutable": True, "data": data}
    root = home + "/.gateway-upload-staging"
    code_vol = {"name": name, "configMap": {"name": name}}
    mounts = [{"name": name, "subPath": key, "mountPath": path, "readOnly": True}
              for key, path in zip(data, (APP, UPLOADS, STAGING), strict=True)]
    container = {"name": "cleaner", "image": gateway["image"], "imagePullPolicy": gateway.get("imagePullPolicy", "IfNotPresent"),
                 "command": [BACKEND + "/.venv/bin/python", "-B", STAGING, "--root", root, "--delete"],
                 "volumeMounts": [mount, mounts[-1]], "securityContext": gateway.get("securityContext", {}),
                 "resources": {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"cpu": "250m", "memory": "128Mi"}}}
    job_pod = {k: spec[k] for k in ("nodeSelector", "tolerations", "securityContext", "imagePullSecrets") if k in spec}
    # Offline image caches: constrain the collector to nodes already hosting this Gateway revision.
    nodes = sorted({p["spec"]["nodeName"] for p in ready})
    job_pod.update(affinity={"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [
        {"matchFields": [{"key": "metadata.name", "operator": "In", "values": nodes}]}]}}},
        restartPolicy="Never", automountServiceAccountToken=False, containers=[container], volumes=[volume, code_vol])
    cron = {"apiVersion": "batch/v1", "kind": "CronJob", "metadata": {"name": "gateway-upload-staging", "namespace": NS},
            "spec": {"schedule": "30 3 * * *", "timeZone": "Asia/Shanghai", "concurrencyPolicy": "Forbid",
                     "successfulJobsHistoryLimit": 1, "failedJobsHistoryLimit": 2,
                     "jobTemplate": {"spec": {"backoffLimit": 1, "template": {"spec": job_pod}}}}}
    patch = {"metadata": {"resourceVersion": deploy["metadata"]["resourceVersion"]},
             "spec": {"template": {"spec": {"containers": [{"name": "gateway", "env": [{"name": ENV, "value": root}],
                                                            "volumeMounts": mounts}], "volumes": [code_vol]}}}}
    directory = Path(tempfile.mkdtemp(prefix="gateway-upload-staging-", dir="."))
    for filename, doc in (("code.json", cm), ("cronjob.json", cron), ("gateway-patch.json", patch)):
        (directory / filename).write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    print(f"跨节点锁验证通过，已生成配置 {directory.resolve()}。来源 Gateway revision={revision}，Pod={pod}。尚未部署。")


if __name__ == "__main__":
    main()
