#!/usr/bin/env bash
set -euo pipefail
umask 077

here=$(cd -- "$(dirname -- "$0")" && pwd)
settings=$(python3 "$here/release_site.py") || exit 1
eval "$settings"
stage=.deerflow-sandbox-preload-dec09
socket=/var/run/containerd/containerd.sock

fail() { echo "$*" >&2; exit 1; }
verify_archive() { printf '%s  %s\n' "$archive_sha" "$1" | sha256sum --check --status; }

receive() {
  cd "$HOME/$stage"
  if [[ -f sandbox.oci.tar ]] && verify_archive sandbox.oci.tar; then
    echo ARCHIVE_CACHED
  else
    # The staging directory may share its filesystem with containerd.
    local free_kib
    free_kib=$(df -Pk . | awk 'END {print $4}')
    (( free_kib * 1024 > archive_bytes )) || fail "暂存目录空间不足: $PWD"
    echo COPY_REQUIRED
  fi
}

save_stream() {
  cd "$HOME/$stage"
  part=$(mktemp ./sandbox.XXXXXXXX)
  trap 'rm -f -- "$part"' EXIT
  cat > "$part"
  verify_archive "$part" || fail '传输后归档 SHA-256 不匹配'
  mv -f -- "$part" sandbox.oci.tar
  echo "ARCHIVE_RECEIVED $(hostname -s)"
}

verify_images() {
  local ref id
  for ref in "$tag" "$digest"; do
    if [[ $ref == "$tag" ]]; then
      id=$sandbox_id
    else
      id=$ppt_id
    fi
    sudo crictl --image-endpoint "unix://$socket" inspecti "$ref" |
      python3 -c 'import json,sys
ref, expected = sys.argv[1:]
s = json.load(sys.stdin)["status"]
matches = s.get("id") == expected and ref in (s.get("repoDigests" if "@" in ref else "repoTags") or [])
sys.exit(0 if matches else 1)' "$ref" "$id" || return 1
  done
}

image_storage_paths() {
  local report pid
  local -a cri=(sudo crictl --runtime-endpoint "unix://$socket" --image-endpoint "unix://$socket")
  report=$("${cri[@]}" imagefsinfo -o json || "${cri[@]}" imagefsinfo) || report=''
  pid=$(systemctl show containerd.service -p MainPID --value) || pid=''
  printf '%s' "$report" | sudo python3 -c '
import json, os, sys
from pathlib import Path

def norm(key):
    return key.replace("_", "").lower()

def cri_paths(obj):
    if isinstance(obj, list):
        for item in obj:
            yield from cri_paths(item)
    elif isinstance(obj, dict):
        for key, value in obj.items():
            if norm(key) == "imagefilesystems" and isinstance(value, list):
                for row in value:
                    for k, fs in row.items():
                        if norm(k) == "fsid" and isinstance(fs, dict):
                            for field, name in fs.items():
                                if norm(field) == "mountpoint" and isinstance(name, str):
                                    yield name
            else:
                yield from cri_paths(value)

try:
    report = json.load(sys.stdin)
except ValueError:
    report = {}
found = set()
def add(path):
    if path.is_absolute() and path.is_dir():
        found.add(str(path.resolve()))

for name in cri_paths(report):
    add(Path(name))

# A running containerd holds its metadata databases open. Use their actual
# paths even when the CRI reports a path absent from the host namespace.
pid = sys.argv[1]
if pid.isdigit() and int(pid) > 1:
    proc = Path("/proc") / pid
    if (proc / "comm").read_text().strip() == "containerd":
        for fd in (proc / "fd").iterdir():
            try:
                path = Path(os.readlink(str(fd)))
            except OSError:
                continue
            if path.parts[-2:] == ("io.containerd.snapshotter.v1.overlayfs", "metadata.db"):
                add(path.parent)
            if path.parts[-2:] == ("io.containerd.metadata.v1.bolt", "meta.db"):
                add(path.parent.parent / "io.containerd.content.v1.content")
                add(path.parent.parent / "io.containerd.snapshotter.v1.overlayfs")
if not found:
    print("无法定位镜像盘。CRI 顶层字段=" + str(list(report) if isinstance(report, dict) else []) +
          "，CRI 报告路径=" + str(list(cri_paths(report))) + "，containerd PID=" + pid, file=sys.stderr)
    sys.exit(1)
for path in sorted(found):
    print(path)
' "$pid"
}

load_images() {
  cd "$HOME/$stage"
  verify_archive sandbox.oci.tar || fail '导入前归档 SHA-256 不匹配'
  sudo -v
  if ! verify_images >/dev/null 2>&1; then
    local paths fs free_kib
    paths=$(image_storage_paths) || fail '未确认镜像盘，导入尚未开始'
    while IFS= read -r fs; do
      echo "IMAGE_STORAGE $fs"
      sudo df -h "$fs"
      free_kib=$(sudo df -Pk "$fs" | awk 'END {print $4}')
      (( free_kib >= 40 * 1024 * 1024 )) || fail "镜像盘可用空间低于 40 GiB: $fs"
    done <<< "$paths"
    ctr_bin=$(command -v ctr || true)
    [[ -n "$ctr_bin" ]] || fail '未找到 ctr'
    echo "IMPORT_STARTED $(hostname -s)"
    sudo "$ctr_bin" --address "$socket" --namespace k8s.io images import \
      --local --platform linux/arm64 --snapshotter overlayfs "$PWD/sandbox.oci.tar"
    for attempt in {1..8}; do
      if verify_images >/dev/null 2>&1; then break; fi
      sleep 2
    done
  fi
  verify_images || fail 'CRI 未确认两个预期镜像'
  echo "SANDBOX_IMAGES_OK $(hostname -s)"
}

if [[ $# -gt 0 ]]; then
  [[ $# == 2 && ( $2 == "${targets[0]}" || $2 == "${targets[1]}" ) && $(hostname -s) == "$2" ]] || fail '目标节点名不匹配'
  case "$1" in
    check) receive ;;
    save) save_stream ;;
    import) load_images ;;
    *) fail '未知操作' ;;
  esac
  exit 0
fi

[[ $(hostname -s) == "$source_node" ]] || fail '请在已配置的镜像源节点上启动'
sudo -v
printf '%s  %s\n' "$archive_sha" "$source_tar" | sudo sha256sum -c -
for i in "${!targets[@]}"; do
  node=${targets[i]}
  dest=$operator@${ips[i]}
  echo "=== $node ($dest) ==="
  ssh "$dest" "set -eu; test \"\$(hostname -s)\" = '$node'; test \"\$(uname -m)\" = aarch64; cd; umask 077; mkdir -p $stage; test ! -L $stage"
  scp "$here/release_site.py" "$here/site.json" "$dest:$stage/"
  scp "$0" "$dest:$stage/preload.sh"
  remote="bash $stage/preload.sh"
  state=$(ssh "$dest" "$remote check $node")
  case "$state" in
    ARCHIVE_CACHED) echo "$state" ;;
    COPY_REQUIRED)
      echo "COPY_STARTED $node"
      sudo cat -- "$source_tar" | ssh -o Compression=no "$dest" "$remote save $node" ;;
    *) fail "未知归档状态: $state" ;;
  esac
  ssh -t "$dest" "$remote import $node"
done
echo BOTH_NODES_IMAGES_OK
