import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mqtt"))
import beacon_mqtt


def inventory(revision, *lamps, groups=()):
    return {"managed": True, "revision": revision, "lamps": list(lamps), "groups": list(groups)}


def lamp(id_, name=None, transport="beacon", target=None):
    return {"id": id_, "name": name or id_, "transport": transport, "target": target}


class MqttInventoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.storage = Path(directory.name)
        self.messages = {}
        self.radio = []

    def make_service(self):
        return beacon_mqtt.LampService([], lambda *command: self.radio.append(command),
                                       self.publish, self.storage / "states.json")

    def publish(self, topic, payload, **options):
        self.messages[topic] = payload

    def test_verified_group_light_discovery_and_retained_cleanup(self):
        service = self.make_service()
        path = self.storage / "discovery.json"
        disco = beacon_mqtt.InventoryDiscovery(service, {}, path)
        members = [lamp("a"), lamp("b")]
        group = {"id": "a", "name": "Path lights", "members": ["a", "b"], "ha_control": True,
                 "verified": ["blackout", "rgb"]}
        topic = "homeassistant/light/tuya_beacon_group/a/config"
        disco.update(inventory(1, *members, groups=[group]))
        disco.announce(self, "first")
        config = json.loads(self.messages[topic])
        self.assertEqual(config["command_topic"], "tuya_beacon/xlights/groups/a/set")
        self.assertEqual(config["supported_color_modes"], ["hs"])
        self.assertEqual(json.loads(self.messages[config["state_topic"]])["state"], "OFF")
        disco = beacon_mqtt.InventoryDiscovery(self.make_service(), {}, path)
        disco.update(inventory(2, *members, groups=[{**group, "verified": []}]))
        disco.announce(self, "after membership edit")
        self.assertEqual(self.messages[topic], "")
        self.assertEqual(self.messages[config["state_topic"]], "")
        self.assertTrue(self.messages["homeassistant/light/tuya_beacon_a/config"])

    def test_reconcile_handles_migration_rename_wifi_and_removal_while_disconnected(self):
        legacy = {"prior": {"name": "Old name", "target": "alias", "local_key": "secret"},
                  "removed": {"name": "Removed"}}
        service = self.make_service()
        disco = beacon_mqtt.InventoryDiscovery(service, legacy, self.storage / "discovery.json")
        disco.update({"managed": False, "revision": 0, "lamps": [], "groups": []})
        disco.announce(self, "one")
        status = json.loads(self.messages[beacon_mqtt.STATUS_TOPIC])
        self.assertEqual(status["legacy_lamps"]["prior"], {"name": "Old name", "target": "alias"})
        self.assertEqual(set(status["lamps"]), {"prior", "removed"})
        service.submit_frame({"prior": [0, 0, 11], "removed": [0, 0, 12]})
        service.process_next()
        service.save_state()
        self.assertIn(("removed", "set"), service.pending)
        disco.update(inventory(1, lamp("prior", "New name", target="alias"), lamp("added", target="added"),
                               lamp("wifi", transport="ha"),
                               groups=[{"id": "all", "members": ["prior", "added"], "verified": ["rgb"]}]))
        self.assertNotIn(("removed", "set"), service.pending)
        self.assertIn("prior", service.transmitted)
        self.assertEqual(set(service.desired), {"prior", "added"})
        self.assertEqual(list(service.groups), ["all"])

        # Restart before the disconnected inventory change could clear retained topics.
        service = self.make_service()
        disco = beacon_mqtt.InventoryDiscovery(service, legacy, self.storage / "discovery.json")
        disco.update(inventory(1, lamp("prior", "New name", target="alias"), lamp("added", target="added"),
                               lamp("wifi", transport="ha")))
        disco.announce(self, "two")
        status = json.loads(self.messages[beacon_mqtt.STATUS_TOPIC])
        self.assertEqual(status, {"session": "two", "lamps": ["prior", "added"], "managed": True, "revision": 1})
        config = json.loads(self.messages["homeassistant/light/tuya_beacon_prior/config"])
        self.assertEqual(config["unique_id"], "tuya_beacon_prior_light")
        self.assertEqual(config["device"]["name"], "New name")
        for domain, suffix in (("light", ""), ("number", "_timer"), ("number", "_speed"), ("switch", "_dnd")):
            self.assertEqual(self.messages[f"homeassistant/{domain}/tuya_beacon_removed{suffix}/config"], "")
        self.assertFalse(any("wifi" in topic for topic in self.messages))
        self.assertEqual(service.transmitted["prior"]["brightness"], 11)

    def test_malformed_inventory_does_not_remove_legacy_lamps(self):
        service = self.make_service()
        disco = beacon_mqtt.InventoryDiscovery(service, {"prior": {"name": "Prior"}},
                                               self.storage / "discovery.json")
        disco.update(None)  # Unsupported inventory on the previous bridge release.
        with self.assertRaises(ValueError):
            disco.update(inventory(1, lamp("prior"), lamp("prior")))
        self.assertEqual(set(service.desired), {"prior"})

    def test_a_revision_discards_pending_show_cues_and_keeps_manual_work(self):
        service = self.make_service()
        disco = beacon_mqtt.InventoryDiscovery(service, {"old": {"name": "Old"}}, self.storage / "discovery.json")
        disco.update(None)
        frame = {"session": "a", "stream": "the-show", "pixels": {"old": [255, 0, 0]}}
        disco.submit_frame("a", frame)
        self.assertIn(("old", "set"), service.pending)
        service.submit("old", "timer", "2")
        disco.update(inventory(1, lamp("old")))
        self.assertEqual(list(service.pending), [("old", "timer")])
        disco.submit_frame("a", frame)
        self.assertEqual(list(service.pending), [("old", "timer")])
        disco.submit_frame("a", dict(frame, revision=1))
        self.assertEqual(list(service.pending), [("old", "timer"), ("old", "set")])
        disco.update(inventory(2, lamp("old")))
        disco.submit_frame("a", dict(frame, revision=1))
        self.assertEqual(list(service.pending), [("old", "timer")])
        disco.submit_frame("a", dict(frame, revision=2))
        self.assertEqual(list(service.pending), [("old", "timer"), ("old", "set")])


class MqttStartupTests(unittest.TestCase):
    def test_retries_temporary_supervisor_discovery_then_uses_broker(self):
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.return_value = False
        reader = Mock(side_effect=[URLError("supervisor unavailable"), URLError("broker unavailable"), {"host": "broker"}])
        with self.assertLogs("beacon_mqtt", "WARNING"):
            self.assertEqual(beacon_mqtt.wait_for_config(reader, stop), {"host": "broker"})
        self.assertEqual([call.args[0] for call in stop.wait.call_args_list], [1, 2])

    def test_config_retry_stops_for_shutdown_and_reports_invalid_auth(self):
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.return_value = True
        reader = Mock(side_effect=URLError("unavailable"))
        with self.assertLogs("beacon_mqtt", "WARNING"):
            self.assertIsNone(beacon_mqtt.wait_for_config(reader, stop))
        reader.assert_called_once_with()
        reader.side_effect = HTTPError("http://supervisor", 401, "Invalid token", {}, None)
        with self.assertRaisesRegex(ValueError, "authorization"):
            beacon_mqtt.wait_for_config(reader, stop)
        stop.wait.assert_called_once_with(1)
