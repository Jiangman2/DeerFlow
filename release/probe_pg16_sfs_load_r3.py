"""Sample two synthetic checkpoint write rates and verify a two-Pod PostgreSQL restart using only a prepared, disposable SFS directory."""

import argparse
import json
import re
import subprocess
import time
import uuid

NS = "deer-flow"
NODE = "datax-02"

COMMON = """set -euo pipefail
umask 077
test "$(cat /probe/.probe-id)" = "$PROBE_ID"
test "$(id -u)" != 0
awk '$2 == "/probe" && $3 ~ /^nfs/ && $4 ~ /(^|,)hard(,|$)/ {print "NFS", $3, $4; found=1} END {exit !found}' /proc/mounts
export PATH="/usr/lib/postgresql/16/bin:$PATH" PGHOST=/tmp PGPORT=55432 PGUSER=postgres PGDATABASE=postgres
export PGDATA="/probe/isolated-$RUN_ID"
start_db() {
    if ! pg_ctl -w -t 60 -l /tmp/probe-postgres.log start; then
        cat /tmp/probe-postgres.log >&2
        exit 1
    fi
    trap 'pg_ctl -w -m fast stop >/dev/null' EXIT
    test "$(psql -XAtqc 'SHOW server_version_num')" = 160014
    test "$(psql -XAtqc 'SHOW fsync')" = on
    test "$(psql -XAtqc 'SHOW synchronous_commit')" = on
}
"""

WRITE = COMMON + r"""
test ! -e "$PGDATA"
initdb -A trust -U postgres --no-locale --data-checksums >/dev/null
cat >> "$PGDATA/postgresql.conf" <<'CONF'
listen_addresses = ''
unix_socket_directories = '/tmp'
port = 55432
shared_buffers = '32MB'
max_connections = 20
CONF
start_db
psql -Xq -v ON_ERROR_STOP=1 <<'SQL'
CREATE TABLE fixture AS SELECT string_agg(md5(g::text), '' ORDER BY g) AS body FROM generate_series(1,4096) AS g;
CREATE TABLE steps (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, state text NOT NULL);
CREATE TABLE writes (step bigint, n integer, body text NOT NULL, PRIMARY KEY(step,n));
CREATE TABLE blobs (step bigint PRIMARY KEY, body text NOT NULL, digest text NOT NULL);
ALTER TABLE writes ALTER COLUMN body SET STORAGE EXTERNAL;
ALTER TABLE blobs ALTER COLUMN body SET STORAGE EXTERNAL;
CREATE FUNCTION synthetic_step() RETURNS void LANGUAGE plpgsql AS $$
DECLARE k bigint; payload text;
BEGIN
  INSERT INTO steps(state) VALUES (repeat(md5(random()::text),32)) RETURNING id INTO k;
  INSERT INTO writes SELECT k, g, left(f.body,4096) FROM fixture f
    CROSS JOIN generate_series(1, 1 + (k % 10 < 3)::integer) g;
  IF k % 5 < 2 THEN
    SELECT repeat(f.body, CASE WHEN k % 50 IN (0,1) THEN 16 ELSE 1 END) INTO payload FROM fixture f;
    payload := overlay(payload placing lpad(k::text,16,'0') from 1 for 16);
    INSERT INTO blobs VALUES (k, payload, md5(payload));
  END IF;
END $$;
SQL
echo 'SELECT synthetic_step();' > /tmp/tx.sql
cd /tmp
total=0
for rate in 13 26; do
    echo "PHASE target=$rate steps/s duration=120s"
    pgbench -n -M prepared -c 8 -j 2 -T 120 -R "$rate" -l --log-prefix="probe-$rate" -P 30 -f /tmp/tx.sql postgres
    awk '$3 !~ /^[0-9]+$/ || $7 !~ /^[0-9]+$/ {exit 1}' probe-"$rate".*
    records=$(cat probe-"$rate".* | wc -l)
    test "$records" -gt 0
    total=$((total + records))
    for col in 3 7; do
        case "$col" in 3) label=scheduled_latency;; 7) label=start_lag;; esac
        awk -v c="$col" '{print $c}' probe-"$rate".* | LC_ALL=C sort -n |
          awk -v label="$label" -v rate="$rate" '{v[NR]=$1}
               END {printf "RATE=%d %s_ms p95=%.2f p99=%.2f max=%.2f n=%d\n",rate,label,v[int((NR*95+99)/100)]/1000,v[int((NR*99+99)/100)]/1000,v[NR]/1000,NR}'
    done
done
test "$(psql -XAtqc 'SELECT count(*) FROM steps')" = "$total"
printf '%s\n' "$total" > "/probe/expected-$RUN_ID"
echo "ACKNOWLEDGED_STEPS=$total"
"""

READ = COMMON + r"""
test -f "$PGDATA/PG_VERSION"
start_db
expected=$(cat "/probe/expected-$RUN_ID")
[[ "$expected" =~ ^[1-9][0-9]*$ ]]
result=$(psql -XAt -v ON_ERROR_STOP=1 -v n="$expected" <<'SQL'
WITH want AS (
 SELECT count(*) FILTER (WHERE k % 5 < 2) AS blobs,
        sum(1 + (k % 10 < 3)::integer) AS writes
 FROM generate_series(1,:n) k
)
SELECT (SELECT count(*) FROM steps) = :n
   AND (SELECT max(id) FROM steps) = :n
   AND (SELECT count(*) FROM writes) = want.writes
   AND (SELECT count(*) FROM blobs) = want.blobs
   AND NOT EXISTS (SELECT 1 FROM blobs WHERE md5(body) <> digest OR
       octet_length(body) <> CASE WHEN step % 50 IN (0,1) THEN 2097152 ELSE 131072 END)
FROM want;
SQL
)
test "$result" = t
psql -XAtqc "SELECT 'RECOVERED steps=' || (SELECT count(*) FROM steps) || ' writes=' || (SELECT count(*) FROM writes) || ' blobs=' || (SELECT count(*) FROM blobs)"
pg_ctl -w -m fast stop
trap - EXIT
pg_checksums --check -D "$PGDATA" >/dev/null
test "$PGDATA" = "/probe/isolated-$RUN_ID"
rm -r --one-file-system -- "$PGDATA"
rm -- "/probe/expected-$RUN_ID"
echo SFS_REOPEN_CHECKSUM_OK
"""


def kubectl(*args, data=None):
    return subprocess.check_output(
        ["kubectl", "-n", NS, "--request-timeout=30s", *args],
        input=data, text=True, timeout=45,
    )


def run_pod(name, manifest, expected_image):
    kubectl("create", "-f", "-", data=json.dumps(manifest))
    print(f"已创建 {name}", flush=True)
    deadline = time.monotonic() + 810
    while time.monotonic() < deadline:
        pod = json.loads(kubectl("get", "pod", name, "-o", "json"))
        phase = pod.get("status", {}).get("phase")
        if phase in ("Succeeded", "Failed"):
            print(kubectl("logs", name), flush=True)
            if phase != "Succeeded":
                raise SystemExit(f"测试失败，保留 {name} 供排查")
            actual = pod["status"]["containerStatuses"][0]["imageID"]
            if actual != expected_image:
                raise SystemExit(f"测试 Pod 的实际镜像 ID 与主库不同，保留 {name} 供排查")
            kubectl("delete", "pod", name, "--wait=false")
            return
        time.sleep(3)
    raise SystemExit(f"测试超时，可执行 kubectl -n {NS} describe pod {name}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory")
    parser.add_argument("group", type=int)
    args = parser.parse_args()
    if not re.fullmatch(r"deerflow-pgprobe\.[A-Za-z0-9]{8}", args.directory) or args.group <= 0:
        parser.error("需要 mktemp 创建的专用目录名和 cnooc 的非零数字组 ID")
    live = json.loads(kubectl("get", "pod", "postgres-0", "-o", "json"))
    if live["spec"]["nodeName"] != NODE:
        raise SystemExit("主库节点已变化，请先核对节点和镜像缓存")
    container = next(c for c in live["spec"]["containers"] if c["name"] == "postgres")
    status = next(c for c in live["status"]["containerStatuses"] if c["name"] == "postgres")
    image_id = status["imageID"].removeprefix("docker-pullable://")
    image = image_id if "@sha256:" in image_id and "://" not in image_id else container["image"]
    uid, gid = map(int, kubectl("exec", "postgres-0", "-c", "postgres", "--", "sh", "-ec",
                                'stat -Lc "%u %g" "$PGDATA"').split())
    if uid == 0:
        raise SystemExit("数据目录 uid 为 0，请核对实际 postgres 运行身份")
    run_id = uuid.uuid4().hex
    for phase, script in (("write", WRITE), ("read", READ)):
        name = f"sfs-pgprobe-{run_id[:12]}-{phase}"
        manifest = {
            "apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": NS},
            "spec": {
                "nodeSelector": {"kubernetes.io/hostname": live["spec"].get("nodeSelector", {}).get("kubernetes.io/hostname", NODE)},
                "restartPolicy": "Never", "activeDeadlineSeconds": 720,
                "automountServiceAccountToken": False,
                "securityContext": {"runAsUser": uid, "runAsGroup": gid, "runAsNonRoot": True,
                                    "supplementalGroups": [args.group]},
                "containers": [{
                    "name": "probe", "image": image, "imagePullPolicy": "Never",
                    "command": ["/bin/bash", "-c", script.replace("$", "$$")],
                    "env": [{"name": "PROBE_ID", "value": args.directory},
                            {"name": "RUN_ID", "value": run_id}],
                    "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
                    "resources": {"requests": {"cpu": "100m", "memory": "96Mi"},
                                  "limits": {"cpu": "1", "memory": "384Mi"}},
                    "volumeMounts": [{"name": "probe", "mountPath": "/probe", "subPath": args.directory}],
                }],
                "volumes": [{"name": "probe", "nfs": {"server": "nfs.zhydc.410", "path": "/sfs-zdz-pro"}}],
            },
        }
        run_pod(name, manifest, status["imageID"])
    print("PG16_SFS_LOAD_AND_REOPEN_PASS", flush=True)


if __name__ == "__main__":
    main()
