"""Exercise both the full Gateway inventory and path-limited historical reads."""

import json
from pathlib import Path
import unittest

import gateway_source_20261207 as source

ROOT = Path(__file__).resolve().parents[2]


class GatewaySourceTests(unittest.TestCase):
    def read(self, path):
        return (ROOT / path).read_bytes()

    def test_exact_parents_and_repeat_projection(self):
        projected, result = source.historical_view(self.read, verify_all=True)
        self.assertFalse(result["production_acceptance_claimed"])
        for path, row in json.loads(self.read(source.MANIFEST))["changes"].items():
            if row["base_sha256"] is None:
                with self.assertRaises(KeyError):
                    projected(path)
            else:
                self.assertEqual(source.digest(projected(path)), row["base_sha256"])
        self.assertEqual(source.historical_view(projected), (projected, None))

    def test_reject_changes_to_manifest_sources_and_parents(self):
        paths = [source.MANIFEST]
        for path, row in json.loads(self.read(source.MANIFEST))["changes"].items():
            paths.append(path)
            if row["base_sha256"]:
                paths.append(source.ARCHIVE + "baseline/" + path)
        for target in paths:
            with self.subTest(target=target), self.assertRaises(AssertionError):
                source.historical_view(lambda p: self.read(p) + (b"!" if p == target else b""), verify_all=True)

    def test_missing_manifest_and_partial_archive(self):
        with self.assertRaisesRegex(AssertionError, "MANIFEST_REQUIRED"):
            source.historical_view({source.ADDED_RUNTIME: b""}.__getitem__)
        path = "backend/app/gateway/procurement_review/rules.py"
        parent = source.ARCHIVE + "baseline/" + path
        subset = {p: self.read(p) for p in (source.DIGITAL_MANIFEST, source.MANIFEST, path, parent)}
        projected, _ = source.historical_view(subset.__getitem__)
        self.assertEqual(projected(path), subset[parent])
        with self.assertRaises(KeyError):
            source.historical_view(subset.__getitem__, verify_all=True)


if __name__ == "__main__":
    unittest.main()
