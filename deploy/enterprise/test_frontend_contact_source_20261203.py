"""Keep successor qualification scoped to the reviewed contact-card files."""

from pathlib import Path
import unittest

import frontend_contact_source_20261203 as source


ROOT = Path(__file__).resolve().parents[2]
FOOTER = "frontend/src/components/workspace/haineng-home-footer.tsx"
VERIFIER = "deploy/enterprise/verify-release-source-20261023.py"


def read(path):
    return (ROOT / path).read_bytes()


class ContactSourceTests(unittest.TestCase):
    def test_projects_exact_parent_after_verifying_all_paths(self):
        projected, report = source.historical_view(read)
        self.assertEqual(report["added_frontend_runtime"], [source.ADDED_RUNTIME])
        self.assertEqual(projected(FOOTER), read(source.ARCHIVE + "baseline/" + FOOTER))
        with self.assertRaises(KeyError):
            projected(source.ADDED_RUNTIME)

    def test_rejects_changed_manifest_current_and_parent(self):
        targets = [source.MANIFEST, *sorted(source.PATHS), source.ARCHIVE + "baseline/" + FOOTER]
        for target in targets:
            with self.subTest(target=target), self.assertRaises(AssertionError):
                source.historical_view(
                    lambda path: read(path) + b"\n// drift\n" if path == target else read(path)
                )

    def test_rejects_new_stylesheet_without_the_seal(self):
        def without_manifest(path):
            if path == source.MANIFEST:
                raise FileNotFoundError(path)
            return read(path)

        with self.assertRaisesRegex(AssertionError, "FRONTEND_CONTACT_SOURCE_MANIFEST_REQUIRED"):
            source.historical_view(without_manifest)

    def test_only_exact_verifier_is_projected(self):
        current = read(VERIFIER)
        self.assertEqual(source.digest(source.prior_verifier(current)), source.VERIFIER_PARENT_SHA256)
        drifted = current + b"\n# drift\n"
        self.assertEqual(source.prior_verifier(drifted), drifted)


if __name__ == "__main__":
    unittest.main()
