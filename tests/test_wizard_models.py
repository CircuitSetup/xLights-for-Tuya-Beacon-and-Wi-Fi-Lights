import sys
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "homeassistant"
                       / "custom_components" / "xlights_beacon"))

from wizard import channel_map, next_rgb_start, node_id, selected_drafts


class WizardModelTests(unittest.TestCase):
    def test_rgb_proposal_skips_reservations_and_uses_last_valid_start(self):
        inventory = {
            "lamps": [{"id": "lamp", "name": "Lamp", "transport": "beacon", "universe": 5,
                       "start_channel": 1}],
            "reservations": [{"id": "reservation", "name": "Reserved", "universe": 5,
                              "start_channel": 4, "width": 506}],
        }
        self.assertEqual(next_rgb_start(inventory, 5), 510)
        self.assertEqual(next_rgb_start(inventory, 6), 1)
        inventory["reservations"][0]["width"] = 507
        self.assertIsNone(next_rgb_start(inventory, 5))

    def test_multi_select_draft_ignores_active_ids_and_does_not_save_cloud_secrets(self):
        devices = [{"id": "one", "name": "Path light", "node_id": "0011",
                    "local_key": "secret", "beacon_key": "mesh-secret"},
                   {"id": "two", "name": "Porch light", "local_key": "other-secret"}]
        self.assertEqual(selected_drafts(devices, ["one", "two", "one"], {"tuya_3fc4ccfe745870e2c0d99f71"}),
                         [{"id": "tuya_7692c3ad3540bb803c020b3a", "device_id": "one", "name": "Path light"}])

    def test_manual_node_required_if_vendor_does_not_provide_one(self):
        self.assertIsNone(node_id(""))
        self.assertIsNone(node_id("FF01"))
        self.assertIsNone(node_id("aa:bb:cc:dd:ee:ff"))
        self.assertEqual(node_id(42), "002A")

    def test_xlights_map_orders_fixture_and_reservation_and_omits_credentials(self):
        inventory = {
            "lamps": [{"name": "Path", "transport": "beacon", "universe": 2,
                       "start_channel": 9, "local_key": "a-private-key"}],
            "reservations": [{"name": "Tree", "universe": 1, "start_channel": 4, "width": 3}],
        }
        self.assertEqual(channel_map(inventory, "10.0.0.32"),
                         "sACN (E1.31), unicast to 10.0.0.32\n"
                         "Universe 1, channels 4–6: Tree (reserved)\n"
                         "Universe 2, channels 9–11: Path (RGB, Beacon)")

    def test_group_pixel_stays_reserved_but_lists_only_the_remaining_physical_test(self):
        group = {"id": "garden", "name": "Garden", "universe": 1, "start_channel": 1,
                 "members": ["a", "b"], "verified": ["blackout"]}
        inventory = {"lamps": [{"id": name, "transport": "beacon", "mapped": False} for name in ("a", "b")],
                     "groups": [group], "reservations": []}
        self.assertEqual(next_rgb_start(inventory, 1), 4)
        pending = channel_map(inventory, "test.local")
        self.assertIn("Garden", pending)
        self.assertIn("Green", pending)
        self.assertNotIn("Blackout", pending)
        group["verified"].append("rgb")
        active = channel_map(inventory, "test.local")
        self.assertIn("Garden", active)
        self.assertNotIn("Green", active)
