"""Read the operator's local sandbox deployment profile."""
import ipaddress
import json
from pathlib import Path
import re
import shlex


def read_profile():
    data = json.loads(Path(__file__).with_name("site.json").read_text(encoding="utf-8"))
    nodes = data["new_nodes"]
    hosts = [data["image_source_node"], *nodes, *data["old_nodes"]]
    if len(nodes) != 2 or len(set(data["old_nodes"] + list(nodes))) != len(data["old_nodes"]) + 2:
        raise ValueError("Expected two new nodes distinct from the existing pool")
    if not all(re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,62}", h) for h in hosts):
        raise ValueError("Invalid node hostname")
    if len({ipaddress.IPv4Address(addr) for addr in nodes.values()}) != 2:
        raise ValueError("Expected two distinct node addresses")
    if not re.fullmatch(r"[a-z_][a-z0-9_-]*", data["operator"]):
        raise ValueError("Invalid SSH account")
    for key in ("archive_sha256", "sandbox_image_id", "ppt_image_id", "ppt_repo_digest"):
        if not re.fullmatch("[0-9a-f]{64}", data[key]):
            raise ValueError(f"Invalid digest in {key}")
    if type(data["archive_bytes"]) is not int or data["archive_bytes"] < 1:
        raise ValueError("Invalid archive size")
    return data


def preload_settings():
    p = read_profile()
    settings = {
        "archive_sha": p["archive_sha256"], "archive_bytes": str(p["archive_bytes"]),
        "source_tar": p["archive_path"], "tag": p["sandbox_image"],
        "digest": p["ppt_repository"] + "@sha256:" + p["ppt_repo_digest"],
        "sandbox_id": "sha256:" + p["sandbox_image_id"], "ppt_id": "sha256:" + p["ppt_image_id"],
        "operator": p["operator"], "source_node": p["image_source_node"],
    }
    for key, value in settings.items():
        print(f"{key}={shlex.quote(value)}")
    for key, values in (("targets", p["new_nodes"]), ("ips", p["new_nodes"].values())):
        print(f"{key}=(" + " ".join(shlex.quote(v) for v in values) + ")")


if __name__ == "__main__":
    preload_settings()
