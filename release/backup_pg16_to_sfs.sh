#!/usr/bin/env bash
set -euo pipefail
umask 077
if (( $# > 1 )); then
  echo "Usage: $0 [pg_basebackup-max-rate]" >&2
  exit 2
fi
[[ "$(hostname -s)" == datax-02 && "$(id -u)" == 0 ]]
exec 9>/run/lock/deerflow-pg16-sfs-backup.lock
flock -n 9 || { echo "Another SFS backup is running" >&2; exit 1; }

cri=(/usr/bin/crictl --runtime-endpoint unix:///run/containerd/containerd.sock)
ctr=(/usr/local/bin/ctr -n k8s.io)
pod=$("${cri[@]}" pods --namespace '^deer-flow$' --name '^postgres-0$' --state Ready -q)
[[ -n "$pod" && "$pod" != *$'\n'* ]]
cid=$("${cri[@]}" ps --pod "$pod" --name '^postgres$' -q)
[[ -n "$cid" && "$cid" != *$'\n'* ]]
pid=$("${cri[@]}" inspect -o go-template --template '{{.info.pid}}' "$cid")
image=$("${cri[@]}" inspect -o go-template --template '{{.status.image.image}}' "$cid")
[[ "$pid" =~ ^[1-9][0-9]*$ && -e "/proc/$pid/ns/net" && -n "$image" ]]

mnt=$(mktemp -d /var/tmp/deerflow-basebackup.XXXXXXXX)
client="df-pgbackup-$(date +%s)-$$"
cleanup() {
  if mountpoint -q "$mnt"; then umount "$mnt"; fi
  rmdir -- "$mnt"
}
trap cleanup EXIT
trap '"${ctr[@]}" tasks kill --all --signal SIGTERM "$client" 2>/dev/null || true; exit 143' TERM INT
mount -t nfs -o rw,vers=3,hard,proto=tcp,retry=0 nfs.zhydc.410:/sfs-zdz-pro "$mnt"
dest=$(runuser -u cnooc -- mktemp -d "$mnt/deerflow-pg16-base-$(date +%Y%m%d-%H%M%S).XXXXXXXX")
echo "SFS_DEST=nfs.zhydc.410:/sfs-zdz-pro/${dest##*/}"
df -hT /opt "$mnt"

"${ctr[@]}" run --rm \
  --with-ns "network:/proc/$pid/ns/net" \
  --user "$(id -u cnooc):$(id -g cnooc)" \
  --mount "type=bind,src=$dest,dst=/backup,options=rbind:rw" \
  "$image" "$client" /bin/bash -ec '
    set -u -o pipefail
    umask 077
    export PATH="/usr/lib/postgresql/16/bin:$PATH"
    export PGHOST=127.0.0.1 PGPORT=5432 PGUSER=deerflow PGCONNECT_TIMEOUT=10
    export PGAPPNAME=deerflow_sfs_basebackup
    identity=$(psql -XAtw -v ON_ERROR_STOP=1 -d "replication=true" -c IDENTIFY_SYSTEM)
    [[ "${identity%%|*}" == 7665324964194644007 ]]
    [[ "$(pg_basebackup --version)" == *" 16.14"* ]]
    pg_verifybackup --version
    rate_args=()
    if [[ -n "$1" ]]; then rate_args+=("--max-rate=$1"); fi
    echo "BACKUP_STARTED max_rate=${1:-unlimited}"
    pg_basebackup -w -D /backup/data -Fp -X stream --no-slot \
      --checkpoint=spread "${rate_args[@]}" --no-estimate-size \
      --manifest-checksums=SHA256 --label=deerflow_sfs_basebackup --verbose
    echo BASE_COPY_COMPLETE
    pg_verifybackup /backup/data
    printf "%s\n" "$identity" > /backup/VERIFIED
    echo PG_BASEBACKUP_VERIFIED
  ' pg-backup "${1:-}" &
wait "$!"
