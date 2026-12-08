"""Finite Markdown/SSE and Data QA deployment-source successor; no live acceptance claim."""
import ast
import hashlib
import importlib.util
import json
from pathlib import Path

_contact_spec = importlib.util.spec_from_file_location(
    "frontend_contact_source_20261203", Path(__file__).with_name("frontend_contact_source_20261203.py")
)
frontend_contact = importlib.util.module_from_spec(_contact_spec)
_contact_spec.loader.exec_module(frontend_contact)

_gateway_spec = importlib.util.spec_from_file_location(
    "gateway_source_20261207", Path(__file__).with_name("gateway_source_20261207.py")
)
gateway_dec07 = importlib.util.module_from_spec(_gateway_spec)
_gateway_spec.loader.exec_module(gateway_dec07)

ARCHIVE = 'release/procurement-stream-source-20261123/'
MANIFEST = ARCHIVE + "SOURCE.json"
MANIFEST_SHA256 = '2c02b39923ec28034745b2dd0daf93378d645204db44b1ad8be7f260305c5059'
BASE_COMMIT = 'd2a7ea4dbb0f98c70321ddc65958d41aa4d28825'
PATHS = ('.github/workflows/nov02-released-fixes.yml', 'backend/AGENTS.md', 'backend/README.md', 'backend/app/gateway/procurement_review/config.py', 'backend/app/gateway/procurement_review/files.py', 'backend/app/gateway/procurement_review/markdown_report.py', 'backend/app/gateway/procurement_review/router.py', 'backend/app/gateway/procurement_review/rules.py', 'backend/app/gateway/procurement_review/service.py', 'backend/app/gateway/procurement_review/stream.py', 'backend/tests/fixtures/procurement_callback.py', 'backend/tests/test_procurement_input_formats.py', 'backend/tests/test_procurement_markdown.py', 'backend/tests/test_procurement_review.py', 'backend/tests/test_procurement_stream.py', 'deploy/enterprise/procurement-dataqa-20261123/AGENTS.md', 'deploy/enterprise/procurement-dataqa-20261123/README.md', 'deploy/enterprise/procurement-dataqa-20261123/config_reconcile.py', 'deploy/enterprise/procurement-dataqa-20261123/dataqa_config.py', 'deploy/enterprise/procurement-dataqa-20261123/fixtures/files.py', 'deploy/enterprise/procurement-dataqa-20261123/fixtures/service.py', 'deploy/enterprise/procurement-dataqa-20261123/fixtures/stream.py', 'deploy/enterprise/procurement-dataqa-20261123/manifest.json', 'deploy/enterprise/procurement-dataqa-20261123/payload/markdown_report.py', 'deploy/enterprise/procurement-dataqa-20261123/probe.py', 'deploy/enterprise/procurement-dataqa-20261123/readiness_wait.py', 'deploy/enterprise/procurement-dataqa-20261123/reconcile_runtime.py', 'deploy/enterprise/procurement-dataqa-20261123/source.patch', 'deploy/enterprise/procurement-dataqa-20261123/test_config_reconcile.py', 'deploy/enterprise/procurement-dataqa-20261123/test_dataqa.py', 'deploy/enterprise/procurement-dataqa-20261123/test_delivery.py', 'deploy/enterprise/procurement-dataqa-20261123/test_readiness.py', 'deploy/enterprise/procurement-dataqa-20261123/test_secret_names.py', 'deploy/enterprise/procurement-dataqa-20261123/update.py', 'deploy/enterprise/test_procurement_review_source_20261118.py', 'deploy/enterprise/test_procurement_stream_source_20261123.py', 'deploy/enterprise/verify-dashboard-navigation-source-20261103.py', 'deploy/enterprise/verify-history-composer-source-20261106.py', 'deploy/enterprise/verify-nov01-released-source-20261102.py', 'deploy/enterprise/verify-nov02-released-source-20261103.py', 'deploy/enterprise/verify-personal-notification-source-20261117.py', 'deploy/enterprise/verify-post51-energy-source-20261116.py', 'deploy/enterprise/verify-release-source-20261023.py', 'docs/procurement-review-agent-prompt.md', 'docs/procurement-review-integration.md', 'k8s/local-pvc/nginx.conf', 'tests/test_procurement_nginx_route.py')
MARKER = "backend/app/gateway/procurement_review/stream.py"
INVITE_NGINX_SHA256 = "c8a3793cc1aeebb9ca497c6c703516716fcdcfeeca24ebff0899430531687943"
INVITE_ROUTE = b"""        location = /join {
            absolute_redirect off;
            return 302 /platform/organizations?invite_code=$arg_code;
        }

"""


WEKNORA_SSO_VERIFIER = "deploy/enterprise/verify-release-source-20261023.py"
WEKNORA_SSO_VERIFIER_SHA256 = "ef6282ca3c7e1113cece44011d0b6755675b7357ea8a4c721f1209c01b29081f"
WEKNORA_SSO_VERIFIER_CHANGES = (
    (
        (
            b"WEKNORA_SSO_V41_SOURCE_SUCCESSOR = (\n"
            b"    'gateway',\n"
            b"    'backend/app/gateway/weknora_identity.py',\n"
            b"    'f774c22763e0b2acbf3ef7ce267f9d51300ff3962f6d2daaf5955ea088347b45',\n"
            b"    '320d95c40c54a379249564d06fbf91ae001cb10e1de78ba7271066dec163d8c8',\n"
            b")\n"
        ),
        b"",
    ),
    (
        b"    weknora_sso_v41_source_verified = False\n",
        b"",
    ),
    (
        (
            b"                source_digest = hashlib.sha256(raw).hexdigest()\n"
            b"                if source_digest != digest:\n"
            b"                    if (component, name, digest, source_digest) != WEKNORA_SSO_V41_SOURCE_SUCCESSOR:\n"
            b"                        raise AssertionError((component, name, 'SOURCE_HASH_MISMATCH'))\n"
            b"                    weknora_sso_v41_source_verified = True\n"
        ),
        (
            b"                if hashlib.sha256(raw).hexdigest() != digest:\n"
            b"                    raise AssertionError((component, name, 'SOURCE_HASH_MISMATCH'))\n"
        ),
    ),
    (
        b"            'weknora_sso_v41_source_verified': weknora_sso_v41_source_verified,\n",
        b"",
    ),
)

def digest(raw):
    return hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()

def prior_weknora_verifier(current):
    """Recover the procurement-era verifier from its exact WeKnora successor."""
    current = current.replace(b"\r\n", b"\n")
    for updated, previous in WEKNORA_SSO_VERIFIER_CHANGES:
        assert current.count(updated) == 1, "WEKNORA_SSO_VERIFIER_PROJECTION_CHANGED"
        current = current.replace(updated, previous, 1)
    return current


def historical_view(read):
    read, _ = gateway_dec07.historical_view(read)
    try:
        raw = read(MANIFEST)
    except (KeyError, FileNotFoundError):
        try:
            read(MARKER)
        except (KeyError, FileNotFoundError):
            return read, None
        raise AssertionError("PROCUREMENT_STREAM_MANIFEST_REQUIRED")
    assert digest(raw) == MANIFEST_SHA256, "PROCUREMENT_STREAM_MANIFEST_CHANGED"
    manifest = json.loads(raw)
    assert manifest["schema"] == "procurement-stream-source.v1" and manifest["base_commit"] == BASE_COMMIT
    assert manifest["production_acceptance_claimed"] is False
    assert set(manifest["changes"]) == set(PATHS), "PROCUREMENT_STREAM_SCOPE_CHANGED"
    parents = {}
    for path, row in manifest["changes"].items():
        current = read(path)
        if path == "k8s/local-pvc/nginx.conf" and digest(current) == INVITE_NGINX_SHA256:
            # Recover the exact November 23 file from the known November 27 successor.
            current = current.replace(b"\r\n", b"\n").replace(INVITE_ROUTE, b"", 1)
        if path == WEKNORA_SSO_VERIFIER:
            current = frontend_contact.prior_verifier(current)
            if digest(current) == WEKNORA_SSO_VERIFIER_SHA256:
                current = prior_weknora_verifier(current)
        assert digest(current) == row["current_sha256"], (path, "PROCUREMENT_STREAM_CURRENT_CHANGED")
        parent = None if row["base_sha256"] is None else read(ARCHIVE + "baseline/" + path)
        assert (digest(parent) if parent is not None else None) == row["base_sha256"], (path, "PROCUREMENT_STREAM_PARENT_CHANGED")
        if path.endswith(".py"):
            ast.parse(current, filename=path)
        parents[path] = parent
    def projected(path):
        if path == MANIFEST or path in parents and parents[path] is None:
            raise KeyError(path)
        return parents[path] if path in parents else read(path)
    return projected, {"changed_paths_verified": len(parents), "production_acceptance_claimed": False,
        "added_gateway_runtime": sorted(p for p, old in parents.items() if old is None and p.endswith(".py") and p.startswith(("backend/app/", "backend/packages/harness/")))}
