"""Verify the installed 2.2.9 Skill source and optionally restore it offline."""

import argparse
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import subprocess
import tarfile


ROOT = Path(__file__).resolve().parent
PARENT_SKILL = "skills/public/energy-market-daily/"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def local_path(root, name):
    path = PurePosixPath(name)
    require(
        path.parts and not path.is_absolute() and ".." not in path.parts
        and "\\" not in name and ":" not in name and path.as_posix() == name,
        f"Unsafe archive path {name!r}",
    )
    return root.joinpath(*path.parts)


def read_parent(ref):
    git = ["git", "-C", str(ROOT.parents[1])]
    commit = subprocess.check_output(
        [*git, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"], text=True,
    ).strip()
    package = subprocess.check_output(
        [*git, "archive", "--format=tar", commit, PARENT_SKILL.rstrip("/")],
    )
    files = {}
    with tarfile.open(fileobj=io.BytesIO(package), mode="r:") as archive:
        for member in archive:
            if member.isdir():
                continue
            require(member.isfile() and member.name.startswith(PARENT_SKILL), "Unexpected parent archive member")
            with archive.extractfile(member) as stream:
                files[member.name.removeprefix(PARENT_SKILL)] = stream.read()
    return files


def verify(parent_ref, cover_file):
    lock = json.loads((ROOT / "SOURCE.json").read_bytes())
    require(lock["schema"] == "energy-portable-source-lock.v1", "Unexpected source lock schema")
    sealed = lock["installed_tree"]
    rows = sealed["files"]
    canonical = json.dumps(rows, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    require(sha256(canonical) == sealed["tree_sha256"], "Installed inventory digest mismatch")
    files = read_parent(parent_ref)
    payload = set(lock["payload_paths"])
    installed = {row["path"] for row in rows}
    cover = lock["supplemental_cover"]
    require(len(installed) == len(rows) == sealed["file_count"], "Installed inventory size mismatch")
    require(set(files) | payload | {cover} == installed, "Source path set does not match the installed inventory")
    require(cover not in (set(files) | payload), "Cover file must be supplemental")
    for name in payload:
        files[name] = local_path(ROOT / "payload", name).read_bytes()
    if cover_file is not None:
        files[cover] = cover_file.read_bytes()
    for row in rows:
        name = row["path"]
        local_path(ROOT, name)
        if name not in files:
            continue  # Only the optional cover can be absent.
        raw = files[name]
        require(len(raw) == row["bytes"] and sha256(raw) == row["sha256"], f"Source checksum mismatch for {name}")
    manifest = json.loads(files["MANIFEST.json"])
    require(manifest["version"] == lock["skill_version"], "Skill package version mismatch")
    acceptance = json.loads((ROOT / "acceptance.json").read_bytes())
    require(acceptance["installed_tree_sha256"] == sealed["tree_sha256"], "Acceptance source digest mismatch")
    return files, sealed["tree_sha256"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parent-ref", default="HEAD", help="Git revision containing the sealed 2.1.8 Skill")
    parser.add_argument("--cover", type=Path, help="original supplemental cover for full-package verification")
    parser.add_argument("--output", type=Path, help="new directory into which the verified source is written")
    args = parser.parse_args()
    try:
        files, tree = verify(args.parent_ref, args.cover)
        if args.output is not None:
            args.output.mkdir(exist_ok=False)
            for name, data in files.items():
                path = local_path(args.output, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError, tarfile.TarError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps({"files_verified": len(files), "installed_tree_sha256": tree, "cover_verified": args.cover is not None}))


if __name__ == "__main__":
    main()
