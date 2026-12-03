"""Verify the scoped contact-card successor before reading the older release."""

import hashlib
import json


ARCHIVE = "release/frontend-contact-card-source-20261203/"
MANIFEST = ARCHIVE + "SOURCE.json"
BASE = "bb47d95b0a530752603f36bcbe6eaf8fa1f1fcf3"
ADDED_RUNTIME = "frontend/src/components/workspace/haineng-home-contact.css"
PATHS = {
    ADDED_RUNTIME,
    "frontend/src/components/workspace/haineng-home-footer.tsx",
    "frontend/tests/e2e/haineng-portal-integration.spec.ts",
    "frontend/tests/unit/components/workspace/haineng-home-footer.dom.test.tsx",
}
MANIFEST_SHA256 = "a8a7597d75709d76039a945b903e0a9a642c2630ee16d034a2a4a5084ce0e461"


def digest(raw):
    return hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()


def historical_view(read):
    try:
        raw = read(MANIFEST)
    except (KeyError, FileNotFoundError):
        try:
            read(ADDED_RUNTIME)
        except (KeyError, FileNotFoundError):
            return read, None
        raise AssertionError("FRONTEND_CONTACT_SOURCE_MANIFEST_REQUIRED") from None

    assert digest(raw) == MANIFEST_SHA256, "FRONTEND_CONTACT_SOURCE_SEAL_CHANGED"
    manifest = json.loads(raw)
    assert manifest["schema"] == "frontend-contact-card-source.v1"
    assert manifest["base_commit"] == BASE
    assert manifest["production_acceptance_claimed"] is False
    assert set(manifest["changes"]) == PATHS, "FRONTEND_CONTACT_SOURCE_SCOPE_CHANGED"

    parents = {}
    for name, row in manifest["changes"].items():
        assert digest(read(name)) == row["current_sha256"], (name, "FRONTEND_CONTACT_CURRENT_CHANGED")
        if name == ADDED_RUNTIME:
            assert row["base_sha256"] is None, (name, "FRONTEND_CONTACT_UNEXPECTED_PARENT")
        else:
            parent = read(ARCHIVE + "baseline/" + name)
            assert digest(parent) == row["base_sha256"], (name, "FRONTEND_CONTACT_PARENT_CHANGED")
            parents[name] = parent

    def projected(name):
        if name in (MANIFEST, ADDED_RUNTIME):
            raise KeyError(name)
        return parents[name] if name in parents else read(name)

    return projected, {
        "base_commit": BASE,
        "verified_paths": len(PATHS),
        "added_frontend_runtime": [ADDED_RUNTIME],
        "production_acceptance_claimed": False,
    }


VERIFIER_SHA256 = "77c7e15b7eef6f086788d62370376765aead10d894481174a6f272bae584c8a7"
VERIFIER_PARENT_SHA256 = "ef6282ca3c7e1113cece44011d0b6755675b7357ea8a4c721f1209c01b29081f"
VERIFIER_ADDITIONS = (
    (
        b'\n'
        b'_contact_spec = importlib.util.spec_from_file_location(\n'
        b'    "frontend_contact_source_20261203", Path(__file__).with_name("frontend_contact_source_20261203.py")\n'
        b')\n'
        b'frontend_contact = importlib.util.module_from_spec(_contact_spec)\n'
        b'_contact_spec.loader.exec_module(frontend_contact)\n'
    ),
    (
        b"        if subprocess.check_output(['git', 'ls-tree', '--name-only', ref, frontend_contact.MANIFEST], cwd=ROOT).strip():\n"
        b'            extra.append(frontend_contact.ARCHIVE)\n'
    ),
    b'    current_read, frontend_contact_result = frontend_contact.historical_view(current_read)\n',
    b"            'frontend_contact_source': frontend_contact_result,\n",
)


def prior_verifier(raw):
    if digest(raw) != VERIFIER_SHA256:
        return raw
    parent = raw.replace(b"\r\n", b"\n")
    for addition in VERIFIER_ADDITIONS:
        assert parent.count(addition) == 1, "FRONTEND_CONTACT_VERIFIER_PROJECTION_CHANGED"
        parent = parent.replace(addition, b"", 1)
    assert digest(parent) == VERIFIER_PARENT_SHA256, "FRONTEND_CONTACT_VERIFIER_PARENT_CHANGED"
    return parent
