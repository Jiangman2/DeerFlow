"""Apply only the verified exact-location change; restore on nginx failure."""
import subprocess


SCRIPT = r'''
import fcntl, os, re, subprocess, sys, tempfile
from pathlib import Path
root = Path(sys.argv[1])
target = Path("/etc/nginx/conf.d/cnoocclaw.conf")
orig = root / "before.conf"
new = root / "candidate.conf"
route = "/api/v1/integrations/digital-employees/chat"
old = orig.read_bytes()
blocks = list(re.finditer(rb"(?m)^([ \t]*)location[ \t]+/[ \t]*\{[ \t]*\n[^{}]*?^\1\}", old))
if len(blocks) != 1: sys.exit("外层基线无法唯一定位")
b = blocks[0]
extra = re.sub(rb"location[ \t]+/", ("location = "+route).encode(), b.group(), count=1)
extra,n = re.subn(rb"(?m)^([ \t]*proxy_read_timeout[ \t]+)600s;", rb"\g<1>720s;", extra)
if n != 1 or old[:b.start()]+extra+b"\n\n"+old[b.start():] != new.read_bytes():
    sys.exit("外层候选超出预期改动")
before, after = (orig,new) if sys.argv[2]=="apply" else (new,orig)
def install(src):
    fd,path = tempfile.mkstemp(prefix=".r4-edge-",dir=target.parent)
    os.close(fd)
    try:
        subprocess.run(["cp","--preserve=all","--",target,path],check=True)
        with open(path,"wb") as f:
            f.write(src.read_bytes())
            f.flush()
            os.fsync(f.fileno())
        os.replace(path,target)
    finally:
        Path(path).unlink(missing_ok=True)
with (root/"publish.lock").open("a") as lock:
    fcntl.flock(lock,fcntl.LOCK_EX)
    current=target.read_bytes()
    if current not in (before.read_bytes(),after.read_bytes()):
        sys.exit("外层正式配置已变化，请复核")
    if current != after.read_bytes():
        install(after)
    try:
        subprocess.run(["nginx","-t"],check=True)
        subprocess.run(["systemctl","reload","nginx"],check=True)
    except Exception:
        install(before)
        subprocess.run(["nginx","-t"],check=True)
        subprocess.run(["systemctl","reload","nginx"],check=True)
        raise
print("EDGE_APPLIED" if sys.argv[2]=="apply" else "EDGE_RESTORED")
'''


def activate(directory, undo=False):
    subprocess.run(["sudo", "/opt/deerflow-tools/bin/python3.12", "-c", SCRIPT, directory,
                    "restore" if undo else "apply"], check=True)
