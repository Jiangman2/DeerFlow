"""Private upload staging on the shared Gateway volume (Linux deployments)."""

import argparse
import os
import re
import stat
import tempfile
import threading
from pathlib import Path

ROOT_ENV = "DEER_FLOW_UPLOAD_STAGING_ROOT"
_mutex = threading.Lock()
_writer = None
_pool_dir = re.compile(r"writer-[a-z0-9_]{8}\Z")
_part = re.compile(r"\.upload-[a-z0-9_]{8}\.part\Z")


def _writer_directory(root: Path) -> Path:
    import fcntl

    global _writer
    with _mutex:
        if _writer and _writer[:2] == (os.getpid(), root):
            return _writer[2]
        root.mkdir(mode=0o700, exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix="writer-", dir=root))
        lease = (directory / "registering").open("xb")
        try:
            fcntl.flock(lease, fcntl.LOCK_EX)
            # Publish the marker only after obtaining the cross-node lock.
            (directory / "registering").rename(directory / "lease")
        except BaseException:
            lease.close()
            raise
        _writer = os.getpid(), root, directory, lease
        return directory


def create_staging_file(*, prefix: str, suffix: str, dir: Path) -> tuple[int, str]:
    configured = os.getenv(ROOT_ENV)
    if configured:
        root = Path(configured)
        if not root.is_absolute():
            raise ValueError(f"{ROOT_ENV} must be an absolute path on the upload volume")
        dir = _writer_directory(root)
    return tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=dir)


def collect(root: Path, *, dry_run: bool) -> int:
    import fcntl

    count = 0
    if not root.exists():
        return 0
    for directory in root.iterdir():
        if not _pool_dir.fullmatch(directory.name) or not stat.S_ISDIR(directory.lstat().st_mode):
            continue
        try:
            fd = os.open(directory / "lease", os.O_RDWR | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue
        with os.fdopen(fd, "rb+") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            entries = list(directory.iterdir())
            # Unexpected contents are left intact for inspection.
            if any(p.name != "lease" and not (_part.fullmatch(p.name) and stat.S_ISREG(p.lstat().st_mode)) for p in entries):
                continue
            for entry in entries:
                if entry.name != "lease":
                    count += 1
                    if not dry_run:
                        entry.unlink()
            if not dry_run:
                (directory / "lease").unlink()
        if not dry_run:
            # NFS may retain an unlinked open lease as a .nfs file until close.
            directory.rmdir()
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--delete", action="store_true")
    args = parser.parse_args()
    print(f"orphan_parts={collect(args.root, dry_run=not args.delete)} delete={args.delete}")
