"""A qualified monitoring change must not bypass historical source checks."""

import json
import subprocess
import unittest
from pathlib import Path

import datalake_combined_source_20261112 as monitor
import standards_employee_knowledge_source_20261209 as standards

ROOT = Path(__file__).resolve().parents[2]


class DataLakeCombinedSourceTests(unittest.TestCase):
    def setUp(self):
        self.read, _ = monitor.procurement.historical_view(lambda name: (ROOT / name).read_bytes())

    def test_projection_matches_git_parent_and_is_idempotent(self):
        projected, result = monitor.historical_view(self.read)
        self.assertEqual(result["changed_paths_verified"], len(monitor.PATHS))
        self.assertFalse(result["production_acceptance_claimed"])
        for path, row in json.loads(self.read(monitor.MANIFEST))["changes"].items():
            if row["base_sha256"] is None:
                with self.assertRaises(KeyError):
                    projected(path)
            else:
                original = subprocess.check_output(["git", "show", f"{monitor.BASE_COMMIT}:{path}"], cwd=ROOT)
                self.assertEqual(projected(path), original)
        again, result = monitor.historical_view(projected)
        self.assertIs(again, projected)
        self.assertIsNone(result)

    def test_each_current_and_parent_hash_is_checked(self):
        for path, row in json.loads(self.read(monitor.MANIFEST))["changes"].items():
            with self.subTest(path=path), self.assertRaisesRegex(AssertionError, "DATALAKE_COMBINED_CURRENT_CHANGED"):
                monitor.historical_view(lambda name: self.read(name) + (b"\n" if name == path else b""))
            if row["base_sha256"]:
                target = monitor.ARCHIVE + "baseline/" + path
                with self.subTest(parent=path), self.assertRaisesRegex(AssertionError, "DATALAKE_COMBINED_PARENT_CHANGED"):
                    monitor.historical_view(lambda name: self.read(name) + (b"\n" if name == target else b""))

    def test_seal_and_missing_manifest(self):
        with self.assertRaisesRegex(AssertionError, "DATALAKE_COMBINED_MANIFEST_CHANGED"):
            monitor.historical_view(lambda name: self.read(name) + (b"\n" if name == monitor.MANIFEST else b""))
        with self.assertRaisesRegex(AssertionError, "DATALAKE_COMBINED_MANIFEST_REQUIRED"):
            monitor.historical_view({monitor.MARKER: b""}.__getitem__)
        empty = {}.__getitem__
        self.assertEqual(monitor.historical_view(empty), (empty, None))


class StandardsEmployeeKnowledgeSourceTests(unittest.TestCase):
    @staticmethod
    def read(path):
        return (ROOT / path).read_bytes()

    def test_exact_frontend_change_is_qualified_without_acceptance_claim(self):
        self.assertEqual(
            standards.qualify(self.read),
            {
                "base_commit": standards.BASE_COMMIT,
                "added_frontend_runtime": [standards.ADDED_RUNTIME],
                "production_acceptance_claimed": False,
            },
        )

    def test_each_source_change_is_rejected(self):
        for target in standards.SOURCE_HASHES:
            with self.subTest(path=target), self.assertRaisesRegex(AssertionError, "STANDARDS_EMPLOYEE_SOURCE_CHANGED"):
                standards.qualify(
                    lambda path: self.read(path) + b"\n// drift\n"
                    if path == target else self.read(path)
                )

    def test_known_candidate_without_the_added_module_is_rejected(self):
        def read(path):
            if path == standards.ADDED_RUNTIME:
                raise FileNotFoundError(path)
            return self.read(path)

        with self.assertRaisesRegex(AssertionError, "STANDARDS_EMPLOYEE_SOURCE_MODULE_REQUIRED"):
            standards.qualify(read)

    def test_old_or_empty_readers_without_the_added_runtime_are_unchanged(self):
        empty = {}.__getitem__
        self.assertIsNone(standards.qualify(empty))
        parents = {
            path: subprocess.check_output(
                ["git", "show", f"{standards.BASE_COMMIT}:{path}"], cwd=ROOT,
            )
            for path in (standards.EMPLOYEE_PAGE, standards.KNOWLEDGE_HOOKS)
        }
        self.assertIsNone(standards.qualify(parents.__getitem__))
        for path, raw in parents.items():
            with self.subTest(path=path):
                self.assertEqual(standards.parent_source(path, raw), raw)

    def test_only_exact_existing_sources_project_to_the_committed_parent(self):
        for path in (standards.EMPLOYEE_PAGE, standards.KNOWLEDGE_HOOKS):
            with self.subTest(path=path):
                current = self.read(path)
                parent = subprocess.check_output(
                    ["git", "show", f"{standards.BASE_COMMIT}:{path}"], cwd=ROOT,
                )
                self.assertNotEqual(current, parent)
                projected = standards.parent_source(path, current)
                self.assertEqual(projected, parent)
                self.assertEqual(standards.parent_source(path, projected), parent)

    def test_drift_and_unrelated_paths_are_not_projected(self):
        for path in (standards.EMPLOYEE_PAGE, standards.KNOWLEDGE_HOOKS):
            with self.subTest(path=path):
                drifted = self.read(path) + b"\n// unregistered successor\n"
                self.assertEqual(standards.parent_source(path, drifted), drifted)
        unrelated = "frontend/src/core/settings/hooks.ts"
        raw = self.read(standards.EMPLOYEE_PAGE)
        self.assertEqual(standards.parent_source(unrelated, raw), raw)


if __name__ == "__main__":
    unittest.main()
