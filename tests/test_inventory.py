"""Exercise inventory management with the packaged Bluetooth bridge."""

import http.client
from hmac import digest
import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge-patch"))
from tuya_beacon_bridge import bridge as bridge_module


class InventoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def bridge(self, **options):
        return bridge_module.TuyaBeaconBridge(bridge_module.BridgeConfig.from_options(
            {"api_token": "t" * 24, "control_enabled": True, "repeat_count": 1, **options},
            self.directory,
        ))

    @staticmethod
    def ha(id, **overrides):
        return {"id": id, "name": id.title(), "transport": "ha", "universe": 1,
                "entity_registry_id": f"registry-{id}", **overrides}

    @staticmethod
    def beacon(id, node_id, **overrides):
        return {"id": id, "name": id.title(), "transport": "beacon", "universe": 1,
                "node_id": node_id, "local_key": "l" * 16, "beacon_key": "5f" * 16, **overrides}

    @staticmethod
    def apply(bridge, op, **payload):
        return bridge.inventory.apply({"revision": bridge.inventory.snapshot()["revision"],
                                       "op": op, **payload})

    def test_pairing_match_recognizes_legacy_lamps_without_exposing_credentials(self):
        bridge = self.bridge(target_mac="02:00:00:00:00:04", local_key="p" * 16)
        bridge._beacon_key, bridge._target_node_id = b"b" * 16, 5
        self.apply(bridge, "import", lamps=[{
            "id": "older_lamp", "name": "Previous name", "transport": "beacon", "target": None,
            "universe": 1, "start_channel": 1,
        }], reservations=[])
        known = digest(b"t" * 24, b"p" * 16, "sha256").hex()
        unknown = digest(b"t" * 24, b"x" * 16, "sha256").hex()
        self.assertEqual(bridge.inventory.match_pairings({"fingerprints": [known, unknown]}), {"matches": [known]})
        self.assertNotIn(known, json.dumps(bridge.inventory.snapshot()))

    def test_auto_assignment_skips_reserved_channels_and_rename_preserves_assignment(self):
        bridge = self.bridge()
        self.apply(bridge, "reserve", reservation={"id": "front1", "name": "Front1",
                   "universe": 1, "start_channel": 4, "width": 3})
        self.apply(bridge, "upsert", lamp=self.ha("first"))
        result = self.apply(bridge, "upsert", lamp=self.ha("second"))
        self.assertEqual([lamp["start_channel"] for lamp in result["lamps"]], [1, 7])
        renamed = self.apply(bridge, "upsert", lamp={"id": "second", "name": "New"})
        self.assertEqual(renamed["lamps"][1], {**result["lamps"][1], "name": "New"})
        self.assertEqual(self.bridge().inventory.snapshot(), renamed)

    def test_unmapped_legacy_lamp_does_not_consume_channels_until_assigned(self):
        bridge = self.bridge()
        result = self.apply(bridge, "upsert", lamp=self.beacon("porch", 12, mapped=False))
        self.assertNotIn("start_channel", result["lamps"][0])
        self.assertFalse(result["lamps"][0]["mapped"])
        one = self.apply(bridge, "upsert", lamp=self.ha("front"))
        self.assertEqual(one["lamps"][1]["start_channel"], 1)
        mapped = self.apply(bridge, "upsert", lamp={"id": "porch", "mapped": True, "universe": 1})
        self.assertEqual(mapped["lamps"][0]["start_channel"], 4)

    def test_invalid_channel_write_leaves_inventory_unchanged(self):
        bridge = self.bridge()
        self.apply(bridge, "reserve", reservation={"id": "all", "name": "All", "universe": 1,
                   "start_channel": 1, "width": 512})
        before = bridge.inventory.snapshot()
        for bad_lamp in (self.ha("full"), self.ha("overlap", start_channel=5),
                         self.ha("overrun", universe=2, start_channel=511)):
            with self.subTest(bad_lamp=bad_lamp["id"]), self.assertRaises(ValueError):
                self.apply(bridge, "upsert", lamp=bad_lamp)
        self.assertEqual(bridge.inventory.snapshot(), before)
        allowed = self.apply(bridge, "upsert", lamp=self.ha("last", universe=2, start_channel=510))
        self.assertEqual(allowed["lamps"][0]["start_channel"], 510)

    def test_allocator_uses_a_free_triplet_even_when_misaligned(self):
        bridge = self.bridge()
        for id, start, width in (("start", 1, 1), ("end", 5, 508)):
            self.apply(bridge, "reserve", reservation={"id": id, "name": id, "universe": 1,
                       "start_channel": start, "width": width})
        result = self.apply(bridge, "upsert", lamp=self.ha("rgb"))
        self.assertEqual(result["lamps"][0]["start_channel"], 2)

    def test_simultaneous_writes_with_same_revision_have_one_winner(self):
        bridge = self.bridge()

        def write(id):
            try:
                bridge.inventory.apply({"revision": 0, "op": "upsert", "lamp": self.ha(id)})
            except ValueError:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertEqual(sorted(executor.map(write, ["first", "second"])), [False, True])
        self.assertEqual(len(bridge.inventory.snapshot()["lamps"]), 1)

    def test_draft_identify_claims_source_and_preserves_counter_on_save(self):
        bridge = self.bridge()
        first_lamp = self.beacon("first", 42)
        with patch.object(bridge.advertiser, "emit"):
            draft = bridge.inventory.identify({"lamp": first_lamp})
        self.apply(bridge, "upsert", lamp=self.beacon("second", 43))
        result = self.apply(bridge, "upsert", lamp={**first_lamp, "source_id": draft["source_id"]})
        redacted = json.dumps(result)
        for secret in ("local_key", "beacon_key", "source_id", first_lamp["local_key"], first_lamp["beacon_key"]):
            self.assertNotIn(secret, redacted)
        bridge = self.bridge()
        with patch.object(bridge.advertiser, "emit"), \
                patch.object(bridge_module, "build_p2_frame", wraps=bridge_module.build_p2_frame) as build:
            for target in ("first", "second"):
                bridge.command({"target": target, "raw_dps": "011100"})
        first, second = [call.kwargs for call in build.call_args_list]
        self.assertEqual(first["source_id"], draft["source_id"])
        self.assertNotEqual(first["source_id"], second["source_id"])
        self.assertEqual([first["sequence"], second["sequence"]], [1, 0])

    def test_missing_beacon_key_requires_one_known_mesh(self):
        bridge = self.bridge()
        unprovisioned = self.beacon("first", 42, beacon_key=None)
        self.assertFalse(bridge.inventory.snapshot()["mesh_key_available"])
        with self.assertRaises(ValueError):
            self.apply(bridge, "upsert", lamp=unprovisioned)
        first = self.apply(bridge, "upsert", lamp=self.beacon("first", 42))
        self.assertTrue(first["mesh_key_available"])
        self.apply(bridge, "upsert", lamp=self.beacon("second", 43, beacon_key=None))
        third = self.apply(bridge, "upsert", lamp=self.beacon("third", 44, beacon_key="6c" * 16))
        self.assertFalse(third["mesh_key_available"])
        with self.assertRaises(ValueError):
            self.apply(bridge, "upsert", lamp=self.beacon("fourth", 45, beacon_key=None))

    def test_adoption_preserves_legacy_aliases_and_transmission_counter(self):
        options = {"target_mac": "02:00:00:00:00:04", "local_key": "p" * 16}
        bridge = self.bridge(**options)
        bridge._beacon_key, bridge._target_node_id = b"b" * 16, 5
        bridge.targets_path.write_text(json.dumps({"old_side": {"node_id": 8, "local_key": "s" * 16,
                                                               "source_id": "7FFD"}}))
        bridge.targets_path.with_name("groups.json").write_text(json.dumps({"paths": {
            "address": "FF01", "source_id": "7FFC", "members": ["pathlight1", "pathlight2"],
            "local_key": "g" * 16, "beacon_key": "1f" * 16, "verified": ["blackout"],
        }}))
        bridge.config.state_path.write_text(json.dumps({"sequence": 9, "lamps": {
            "lamp1": {"sequence": 17}, "old_side": {"sequence": 40},
        }, "groups": {"7FFC": {"sequence": 70}}}))
        bridge = self.bridge(**options)
        bridge._beacon_key, bridge._target_node_id = b"b" * 16, 5
        first = {"id": "pathlight1", "name": "PathLight1", "transport": "beacon",
                 "target": None, "universe": 1, "start_channel": 1}
        side = {**first, "id": "pathlight2", "name": "PathLight2", "target": "old_side",
                "start_channel": 7}
        before = bridge.inventory.snapshot()
        self.assertEqual(before["legacy_targets"], [None, "old_side"])
        with self.assertRaises(ValueError):
            self.apply(bridge, "import", lamps=[first])
        preview = self.apply(bridge, "import", lamps=[first, side], preview=True)
        self.assertEqual(preview["lamps"], [{**first, "node_id": 5}, {**side, "node_id": 8}])
        self.assertEqual(preview["groups"], [{"id": "paths", "members": ["pathlight1", "pathlight2"],
                                              "verified": ["blackout"], "address": "FF01"}])
        self.assertEqual(bridge.inventory.snapshot(), before)
        committed = self.apply(bridge, "import", lamps=[first, side])
        self.assertEqual(self.apply(bridge, "import", lamps=[first, side]), committed)
        bridge = self.bridge(**options)
        with patch.object(bridge.advertiser, "emit"), \
                patch.object(bridge_module, "build_p2_frame", wraps=bridge_module.build_p2_frame) as build:
            bridge.command({"raw_dps": "011100"})
            bridge.command({"target": "old_side", "raw_dps": "011100"})
            bridge.command({"group": "paths", "members": ["pathlight1", "pathlight2"], "raw_dps": "011100"})
        self.assertEqual([call.kwargs["sequence"] for call in build.call_args_list], [18, 41, 71])
        self.apply(bridge, "remove", id="pathlight2")
        self.assertFalse(bridge.status()["groups"])
        with self.assertRaises(ValueError):
            bridge.command({"target": "old_side", "raw_dps": "011100"})

        bridge.inventory.path.rename(self.directory / "inventory.saved.json")
        rollback = self.bridge(**options)
        with patch.object(rollback.advertiser, "emit"):
            result = rollback.command({"group": "paths", "members": ["pathlight1", "pathlight2"],
                                       "raw_dps": "011100"})
        self.assertEqual(result["sequences"], [72])

    def test_import_keeps_fixed_slots_when_auto_assignment_precedes_them(self):
        bridge = self.bridge()
        result = self.apply(bridge, "import", lamps=[self.ha("auto"), self.ha("fixed", start_channel=1)])
        self.assertEqual({lamp["id"]: lamp["start_channel"] for lamp in result["lamps"]},
                         {"auto": 4, "fixed": 1})

    def test_group_membership_edit_invalidates_verified_operation(self):
        bridge = self.bridge()
        for id, node in (("first", 42), ("second", 43), ("third", 44)):
            self.apply(bridge, "upsert", lamp=self.beacon(id, node))
        group = {"id": "paths", "address": "FF01", "local_key": "p" * 16, "beacon_key": "55" * 16,
                 "members": ["first", "second"]}
        self.apply(bridge, "upsert_group", group=group)
        group_command = {"group": "paths", "members": group["members"], "raw_dps": "011100"}
        with self.assertRaises(ValueError):
            bridge.command(group_command)
        with patch.object(bridge.advertiser, "emit"):
            bridge.command({**group_command, "pilot": True})
            self.apply(bridge, "verify_group", id="paths", members=group["members"],
                       verified=["blackout"], confirmed=True)
            bridge.command(group_command)
            self.assertTrue(bridge.status()["ready"])
        edited = self.apply(bridge, "upsert_group", group={"id": "paths", "members": ["first", "third"]})
        self.assertEqual(edited["groups"], [{"id": "paths", "members": ["first", "third"], "verified": [],
                                             "address": "FF01"}])
        with self.assertRaises(ValueError):
            bridge.command({**group_command, "members": ["first", "third"]})

    def test_group_assignments_reserve_rgb_and_expose_public_profile(self):
        bridge = self.bridge()
        for id, node in (("first", 42), ("second", 43)):
            self.apply(bridge, "upsert", lamp=self.beacon(id, node))
        group = {"id": "paths", "name": "Path lights", "tuya_id": "42", "address": "FF01",
                 "local_key": "p" * 16, "beacon_key": "55" * 16, "members": ["first", "second"],
                 "ha_control": True, "universe": 1, "start_channel": 31}
        result = self.apply(bridge, "upsert_group", group=group)["groups"][0]
        self.assertEqual(result, {key: val for key, val in group.items() if key not in {"local_key", "beacon_key"}}
                         | {"verified": []})
        with self.assertRaisesRegex(ValueError, "Channels overlap"):
            self.apply(bridge, "upsert", lamp=self.ha("overlap", start_channel=32))
        self.apply(bridge, "upsert_group", group={"id": "paths", "universe": None, "start_channel": None,
                                                  "members": group["members"]})
        self.apply(bridge, "upsert", lamp=self.ha("overlap", start_channel=32))

    def test_removed_pairing_keeps_its_source_and_sequence_on_readoption(self):
        bridge = self.bridge()
        pairing = self.beacon("first", 42, source_id="7FFD")
        self.apply(bridge, "upsert", lamp=pairing)
        with patch.object(bridge.advertiser, "emit"):
            bridge.command({"target": "first", "raw_dps": "011100"})
        self.apply(bridge, "remove", id="first")
        with self.assertRaises(ValueError):
            self.apply(bridge, "upsert", lamp=self.beacon("other", 44, source_id="7FFD"))
        self.apply(bridge, "upsert", lamp={**pairing, "id": "returning"})
        with patch.object(bridge.advertiser, "emit"):
            result = bridge.command({"target": "returning", "raw_dps": "011100"})
        self.assertEqual(result["sequences"], [1])

    def test_new_pairings_obey_the_bridge_control_switch(self):
        bridge = self.bridge(control_enabled=False)
        lamp = self.beacon("first", 42)
        self.apply(bridge, "upsert", lamp=lamp)
        with patch.object(bridge.advertiser, "emit") as emit:
            with self.assertRaises(bridge_module.NotReadyError):
                bridge.command({"target": "first", "raw_dps": "011100"})
            with self.assertRaises(bridge_module.NotReadyError):
                bridge.inventory.identify({"lamp": self.beacon("second", 43)})
            emit.assert_not_called()

    def test_http_identify_save_and_revision_conflict_use_the_same_registry(self):
        from tuya_beacon_bridge.management import BridgeHTTPServer

        bridge = self.bridge()
        server = BridgeHTTPServer(("127.0.0.1", 0), bridge)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(path, body=None):
            connection = http.client.HTTPConnection(*server.server_address, timeout=3)
            try:
                connection.request("POST" if body else "GET", f"/v1/{path}",
                                   body=json.dumps(body) if body else None,
                                   headers={"Authorization": f"Bearer {bridge.config.api_token}"})
                response = connection.getresponse()
                return response.status, json.load(response)
            finally:
                connection.close()

        _, initial = request("inventory")
        self.assertFalse(initial["managed"])
        lamp = self.beacon("first", 42)
        with patch.object(bridge.advertiser, "emit"):
            status, result = request("identify", {"lamp": lamp})
        self.assertEqual(status, 200)
        self.assertEqual(result["sequences"], [0])
        change = {"op": "upsert", "revision": initial["revision"],
                  "lamp": {**lamp, "source_id": result["source_id"]}}
        status, result = request("inventory", change)
        self.assertEqual(status, 200)
        self.assertEqual(result["lamps"], [{"id": "first", "name": "First", "transport": "beacon",
                                            "universe": 1, "start_channel": 1, "target": "first", "node_id": 42}])
        known = digest(b"t" * 24, lamp["local_key"].encode(), "sha256").hex()
        self.assertEqual(request("match_pairings", {"fingerprints": [known]}), (200, {"ok": True, "matches": [known]}))
        rejected, error = request("match_pairings", {"fingerprints": [lamp["local_key"]]})
        self.assertEqual(rejected, 400)
        self.assertNotIn(lamp["local_key"], json.dumps(error))
        self.assertEqual(request("inventory", change)[0], 409)
        self.assertEqual(request("inventory")[1], result)
