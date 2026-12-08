"""Project the Dec 7 Gateway sources before running the older release checks."""

import hashlib
import json

# The legacy --ref readers already archive this release subtree. Use only their
# supplied bytes so Git-ref checks cannot pick up files from the working tree.
ARCHIVE = "release/procurement-stream-source-20261123/successors/gateway-20261207/"
MANIFEST = ARCHIVE + "SOURCE.json"
ADDED_RUNTIME = "backend/packages/harness/deerflow/uploads/staging.py"
BASE = "77ccfc05f850dfc60ceaa4dc2d34d93ac15b8444"
SEAL = "c7d37ed9dede9e3f160f22cdda7c4a8933f670587225ac2c7b9a8cd634df4bc3"


def digest(raw):
    return hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()



DIGITAL_MANIFEST = 'release/procurement-stream-source-20261123/successors/digital-20261208/SOURCE.json'
DIGITAL_SEAL = '9907d322ba504168f1c70b05eeff69debb688909ae4b7148a9626c1e07790c16'
DIGITAL_ADDED = ('backend/app/gateway/digital_employee_chat_config.py', 'backend/app/gateway/routers/digital_employee_chat.py')


def digital_view(read, *, verify_all=False):
    try:
        raw = read(DIGITAL_MANIFEST)
    except (FileNotFoundError, KeyError):
        return read, ()
    assert digest(raw) == DIGITAL_SEAL, "DIGITAL_MANIFEST_CHANGED"
    rows = json.loads(raw)

    def previous(path):
        row = rows[path]
        current = read(path).replace(b"\r\n", b"\n")
        assert digest(current) == row["sha256"], (path, "DIGITAL_SOURCE_CHANGED")
        if row["parent_sha256"] is None:
            return None
        lines = current.decode().splitlines(keepends=True)
        for start, end, original in reversed(row["restore_lines"]):
            lines[start:end] = original
        parent = "".join(lines).encode()
        assert digest(parent) == row["parent_sha256"], (path, "DIGITAL_PARENT_CHANGED")
        return parent

    def projected(path):
        if path == DIGITAL_MANIFEST:
            raise KeyError(path)
        if path not in rows:
            return read(path)
        value = previous(path)
        if value is None:
            raise KeyError(path)
        return value

    if verify_all:
        for path in rows:
            previous(path)
    return projected, DIGITAL_ADDED


def historical_view(read, *, verify_all=False):
    read, _ = digital_view(read)
    try:
        raw = read(MANIFEST)
    except (FileNotFoundError, KeyError):
        try:
            read(ADDED_RUNTIME)
        except (FileNotFoundError, KeyError):
            return read, None
        raise AssertionError("DEC07_GATEWAY_MANIFEST_REQUIRED") from None

    assert digest(raw) == SEAL, "DEC07_GATEWAY_MANIFEST_CHANGED"
    manifest = json.loads(raw)
    assert manifest["schema"] == "gateway-source-20261207.v1" and manifest["base_commit"] == BASE
    changes = manifest["changes"]
    assert [p for p, row in changes.items() if row["base_sha256"] is None] == [ADDED_RUNTIME]
    parents = {}

    def resolve(path):
        if path not in parents:
            row = changes[path]
            assert digest(read(path)) == row["current_sha256"], (path, "DEC07_GATEWAY_CURRENT_CHANGED")
            parent = None
            if row["base_sha256"] is not None:
                parent = read(ARCHIVE + "baseline/" + path)
                assert digest(parent) == row["base_sha256"], (path, "DEC07_GATEWAY_PARENT_CHANGED")
            parents[path] = parent
        return parents[path]

    def projected(path):
        if path == MANIFEST:
            raise KeyError(path)
        if path not in changes:
            return read(path)
        parent = resolve(path)
        if parent is None:
            raise KeyError(path)
        return parent

    # Narrow archive readers only carry the paths owned by their historical
    # checks. The full Gateway inventory validates every successor source.
    if verify_all:
        for path in changes:
            resolve(path)
    return projected, {"base_commit": BASE, "production_acceptance_claimed": False}
