"""Exercise the release decision against real main and topic branch histories."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


PLAN = Path(__file__).resolve().parents[1] / "tools/plan-marketplace.py"


class MarketplaceReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manifest = self.root / "homeassistant/custom_components/xlights_beacon/manifest.json"
        self.manifest.parent.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        self.commit("1.1.9")

    def git(self, *args):
        return subprocess.check_output([
            "git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgSign=false", "-c", "core.autocrlf=false", *args,
        ], cwd=self.root, text=True).strip()

    def commit(self, version, label="Beacon"):
        self.manifest.write_text(json.dumps({"version": version, "name": label}), encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", f"Update {label} to {version}")
        return self.git("rev-parse", "HEAD")

    def plan(self, published="1.1.9", requested="", *, invalid=False):
        result = subprocess.run(
            [sys.executable, str(PLAN), "--published", published, "--version", requested],
            cwd=self.root, capture_output=True, text=True,
        )
        if invalid:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("version", result.stderr)
            self.assertEqual(result.stdout, "")
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        return dict(line.split("=", 1) for line in result.stdout.splitlines())

    def test_metadata_changes_and_already_published_versions_are_noops(self):
        self.commit("1.1.9", "Renamed")
        self.assertEqual(self.plan(), {})
        self.assertEqual(self.plan(requested="1.1.9"), {})

    def test_only_the_version_merged_into_main_is_published_from_its_merge_commit(self):
        self.git("switch", "-qc", "topic")
        self.commit("1.1.10")
        self.commit("1.2.0")
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "topic", "-m", "Merge the wizard")
        merged = self.git("rev-parse", "HEAD")
        self.commit("1.2.0", "Later metadata")
        self.assertEqual(self.plan(), {"version": "1.2.0", "sha": merged})

    def test_catch_up_in_numeric_order_and_retry_the_same_commit_until_published(self):
        first = self.commit("1.1.10")
        second = self.commit("1.2.0")
        self.assertEqual(self.plan(), {"version": "1.1.10", "sha": first})
        self.assertEqual(self.plan(requested="1.1.10"), {"version": "1.1.10", "sha": first})
        self.assertEqual(self.plan("1.1.10"), {"version": "1.2.0", "sha": second})
        self.assertEqual(self.plan("1.2.0"), {})
        self.plan(requested="1.2.0", invalid=True)

    def test_downgrades_and_unstable_or_mismatched_versions_cannot_publish(self):
        self.commit("1.1.8")
        self.assertEqual(self.plan(), {})
        self.plan(requested="1.1.8", invalid=True)
        self.commit("1.2.0-beta.1")
        self.plan(invalid=True)
        self.commit("1.02.0")
        self.plan(invalid=True)

    def test_manual_first_publication_requires_an_explicit_matching_version(self):
        self.plan("", invalid=True)
        self.plan("", "1.1.8", invalid=True)
        self.assertEqual(self.plan("", "1.1.9"), {"version": "1.1.9", "sha": self.git("rev-parse", "HEAD")})
