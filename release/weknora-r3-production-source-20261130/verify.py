"""Verify the sealed WeKnora R3 source overlay and optional release inputs."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import tarfile


ROOT = Path(__file__).resolve().parent


def require(condition, message):
    if not condition:
        raise ValueError(message)


def load(path):
    return json.loads(path.read_bytes())


def source_digest(inventory):
    data = json.dumps(inventory, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def source_path(root, relative):
    path = PurePosixPath(relative)
    require(
        not path.is_absolute() and ".." not in path.parts and "\\" not in relative
        and ":" not in relative and path.parts,
        f"Invalid source path {relative!r}",
    )
    return root.joinpath(*path.parts)


def check_tree(root, inventory):
    for relative, expected in inventory.items():
        path = source_path(root, relative)
        require(not path.is_symlink(), f"Symbolic link in sealed source {relative}")
        require(file_digest(path) == expected, f"Source checksum mismatch for {relative}")


def verify_source(lock, excel_source):
    excel = lock["excel"]
    inventory = load(ROOT / "excel/SOURCE.json")
    require(len(inventory) == excel["source_path_count"], "Excel inventory size mismatch")
    require(source_digest(inventory) == excel["source_sha256"], "Excel inventory mismatch")
    original = inventory.copy()
    changes = {}
    for relative, digests in excel["changes"].items():
        current = digests["candidate"]
        require(inventory[relative] == current, f"Excel overlay is outside the seal: {relative}")
        changes[relative] = current
        if digests["parent"] is None:
            del original[relative]
        else:
            original[relative] = digests["parent"]
    require(source_digest(original) == excel["pre_excel_source_sha256"], "Pre-Excel inventory mismatch")
    check_tree(ROOT / "excel/source", changes)
    runtime = {name: digest for name, digest in excel["runtime"].items() if name.endswith(".py")}
    check_tree(ROOT / "excel", runtime)

    overlay = ROOT / "r3/overlay"
    mapping_file = overlay / "overlay.json"
    r3 = lock["r3"]
    require(file_digest(mapping_file) == r3["overlay_manifest_sha256"], "Go overlay mapping changed")
    expected_mapping = {
        f"/src/{path}": f"/adaptation/{PurePosixPath(path).name}" for path in r3["replacements"]
    }
    require(load(mapping_file)["Replace"] == expected_mapping, "Go overlay targets do not match the lock")
    payload = {PurePosixPath(path).name: digest for path, digest in r3["replacements"].items()}
    require(len(payload) == len(expected_mapping), "Go overlay filenames must be unique")
    check_tree(overlay, payload)
    v41 = lock["excel_v41"]
    v41_overlay = {path: r3["replacements"][path] for path in v41["replacements"]}
    require(source_digest(inventory | v41_overlay) == v41["source_sha256"], "V4.1 source checksum mismatch")
    require(source_digest(inventory | r3["replacements"]) == r3["source_sha256"], "R3 source checksum mismatch")
    if excel_source is not None:
        check_tree(excel_source, inventory)

    return {
        "excel_files_checked": len(inventory) if excel_source is not None else len(changes),
        "excel_runtime_source_files_checked": len(runtime),
        "r3_overlay_files_checked": len(payload),
    }


def checked_blob(archive, digest):
    algorithm, checksum = digest.split(":", 1)
    require(algorithm == "sha256", "Unsupported OCI digest algorithm")
    with archive.extractfile(f"blobs/{algorithm}/{checksum}") as stream:
        data = stream.read()
    require(hashlib.sha256(data).hexdigest() == checksum, "OCI blob checksum mismatch")
    return json.loads(data)


def verify_archive(path, expected, label):
    require(file_digest(path) == expected["archive_sha256"], f"OCI archive checksum mismatch for {path.name}")
    with tarfile.open(path, "r:") as archive:
        with archive.extractfile("index.json") as stream:
            manifest, = json.load(stream)["manifests"]
        require(manifest["digest"] == expected["manifest"], "OCI manifest digest mismatch")
        require(manifest["platform"] == {"os": "linux", "architecture": "arm64"}, "OCI platform mismatch")
        image = checked_blob(archive, manifest["digest"])
        require(image["config"]["digest"] == expected["image_config"], "OCI config digest mismatch")
        config = checked_blob(archive, image["config"]["digest"])
        require(config["config"]["Labels"][label] == expected["source_sha256"], "OCI source label mismatch")
        return image["layers"], config["rootfs"]["diff_ids"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--excel-source", type=Path, help="root of the full sealed Excel build tree")
    parser.add_argument("--archives", nargs=2, type=Path, metavar=("EXCEL_V41", "R3"))
    arguments = parser.parse_args()
    try:
        lock = load(ROOT / "source-lock.json")
        require(lock["schema"] == "weknora-r3-production-source.v1", "Unexpected source lock schema")
        result = verify_source(lock, arguments.excel_source)
        require(load(ROOT / "acceptance.json")["manifest"] == lock["r3"]["manifest"], "Acceptance manifest mismatch")
        if arguments.archives:
            parent, r3 = arguments.archives
            layers, diff_ids = verify_archive(parent, lock["excel_v41"], "enterprise.weknora.v41.source")
            r3_layers, r3_diff_ids = verify_archive(r3, lock["r3"], "enterprise.weknora.stalled-recovery.source")
            require(r3_layers[:-1] == layers and r3_diff_ids[:-1] == diff_ids, "R3 OCI parent layers mismatch")
    except (OSError, ValueError, KeyError, tarfile.TarError) as exc:
        parser.exit(1, f"{exc}\n")
    result["archives_checked"] = 2 if arguments.archives else 0
    result["r3_manifest"] = lock["r3"]["manifest"]
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
