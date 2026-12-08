import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class MarketplacePackageTests(unittest.TestCase):
    def test_release_stages_only_the_integration_and_rejects_a_mismatched_version(self):
        root = Path(__file__).resolve().parents[1]
        source = root / "homeassistant/custom_components/xlights_beacon"
        manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
        command = [sys.executable, str(root / "tools/build-marketplace.py")]

        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "marketplace"
            invalid = subprocess.run(
                [*command, "0.0.0", str(output)], cwd=root, capture_output=True, text=True,
            )
            self.assertNotEqual(invalid.returncode, 0)
            self.assertIn("manifest version", invalid.stderr)
            self.assertFalse(output.exists())

            subprocess.run([*command, manifest["version"], str(output)], cwd=root, check=True, capture_output=True)
            self.assertEqual({path.name for path in output.iterdir()}, {"LICENSE", "README.md", "hacs.json",
                                                                        "custom_components"})
            components = output / "custom_components"
            self.assertEqual([path.name for path in components.iterdir()], ["xlights_beacon"])
            package = components / "xlights_beacon"
            metadata = json.loads((output / "hacs.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["name"], manifest["name"])
            installed = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(installed, manifest)
            self.assertEqual((package / "wizard.py").read_bytes(), (source / "wizard.py").read_bytes())
            self.assertEqual((package / "translations/en.json").read_bytes(),
                             (source / "translations/en.json").read_bytes())
