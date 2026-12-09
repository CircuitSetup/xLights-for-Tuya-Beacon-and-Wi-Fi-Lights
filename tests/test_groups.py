import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mqtt"))
from beacon_mqtt import LampService, choose_group

BLUE, GREEN, BLACK = [0, 0, 255], [0, 255, 0], [0, 0, 0]


class GroupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.ids = [f"lamp{i}" for i in range(1, 9)]
        self.unicast, self.group = [], []
        self.service = LampService(self.ids, lambda *args: self.unicast.append(args),
                                   lambda *a, **kw: None, Path(directory.name) / "state.json",
                                   send_group=lambda *args: self.group.append(args))
        members = {"all": self.ids, "front": self.ids[:4], "back": self.ids[4:],
                   "odd": self.ids[::2], "even": self.ids[1::2]}
        self.groups = {name: {"members": lamps, "verified": ["blackout", "rgb"]}
                       for name, lamps in members.items()}
        self.service.update_groups(self.groups)

    def frame(self, colors):
        self.service.submit_frame(dict(zip(self.ids, colors)))

    def drain(self):
        while self.service.pending:
            self.service.process_next()

    def test_eight_lamp_transmission_counts(self):
        cases = [([BLACK] * 8, ["all"], 0), ([BLUE] * 8, ["all"], 0),
                 ([BLUE] * 4 + [GREEN] * 4, ["front", "back"], 0),
                 ([BLUE, GREEN] * 4, ["odd", "even"], 0),
                 ([[250, i * 20, 5] for i in range(8)], [], 8)]
        for colors, expected, count in cases:
            with self.subTest(expected=expected):
                self.service.submit_frame({})
                self.group.clear()
                self.unicast.clear()
                self.frame(colors)
                self.drain()
                self.assertEqual([g[0] for g in self.group], expected)
                self.assertEqual(len(self.unicast), count)
                self.assertEqual(len(self.service.transmitted), 8)

    def test_manual_override_and_missing_member_prevent_group_dispatch(self):
        self.frame([BLUE] * 8)
        self.service.submit(self.ids[1], "set", {"color_temp": 333})
        self.drain()
        self.assertTrue(all(self.ids[1] not in g[1] for g in self.group))
        self.service.submit_frame({})
        self.group.clear()
        self.frame([GREEN] * 3)
        self.drain()
        self.assertFalse(self.group)

    def test_single_change_and_unchanged_frame(self):
        self.frame([BLUE] * 8)
        self.drain()
        self.group.clear()
        self.frame([BLUE] * 7 + [GREEN])
        self.drain()
        self.frame([BLUE] * 7 + [GREEN])
        self.drain()
        self.assertEqual(len(self.unicast), 1)
        self.assertFalse(self.group)

    def test_unverified_operation_always_uses_individual_lamps(self):
        self.service.update_groups({"all": {"members": self.ids, "verified": ["blackout"]}})
        self.frame([BLUE] * 8)
        self.drain()
        self.assertEqual(len(self.unicast), 8)
        self.frame([BLACK] * 8)
        self.drain()
        self.assertEqual([g[0] for g in self.group], ["all"])

    def test_failed_group_falls_back_without_overwriting_newer_color(self):
        self.service.update_groups({"all": self.groups["all"]})
        def fail(*args):
            self.group.append(args)
            self.frame([GREEN] + [BLUE] * 7)
            self.assertFalse(self.service.transmitted)
            raise OSError("adapter stopped")
        self.service.send_group = fail
        self.frame([BLUE] * 8)
        with self.assertLogs("beacon_mqtt", "WARNING"):
            self.drain()
        self.assertEqual(len(self.group), 1)
        self.assertEqual(len(self.unicast), 8)
        self.assertEqual(self.service.transmitted[self.ids[0]]["color"]["h"], 120)

    def test_new_frame_arriving_during_successful_group_send_remains_pending(self):
        def replace(*args):
            self.group.append(args)
            self.frame([GREEN] + [BLUE] * 7)
        self.service.send_group = replace
        self.frame([BLUE] * 8)
        self.drain()
        self.assertEqual(len(self.group), 1)
        self.assertEqual([lamp for lamp, _ in self.unicast], self.ids[:1])
        self.assertEqual(self.service.transmitted[self.ids[0]]["color"]["h"], 120)

    def test_minimum_cover_avoids_greedy_overlap(self):
        wire = ("rgb",)
        ids = self.ids[:6]
        groups = {name: {"members": m, "verified": ["rgb"]} for name, m in
                  [("largest", ids[:4]), ("left", ids[:2] + ids[4:5]), ("right", ids[2:4] + ids[5:])]}
        self.assertEqual(choose_group(ids[0], ids, dict.fromkeys(ids, wire), groups), "left")

    def test_private_pilot_uses_one_group_command_and_leaves_lamp_states_unconfirmed(self):
        self.service.update_groups({"all": {"members": self.ids, "verified": []}})
        self.service.pilot("all", BLACK)
        with self.assertLogs("beacon_mqtt", "WARNING"):
            self.drain()
        self.assertEqual(self.group, [("all", tuple(self.ids), "011100", True)])
        self.assertEqual(self.service.transmitted, {})

    def test_manual_group_light_uses_one_command_and_tracks_member_state(self):
        self.service.update_groups({"all": {**self.groups["all"], "ha_control": True}})
        self.service.submit_group("all", {"state": "ON", "brightness": 128, "color": {"h": 120, "s": 100}})
        self.service.process_next()
        self.assertEqual(self.group, [("all", tuple(self.ids), "0111010241010b0400786432", False)])
        self.assertFalse(self.unicast)
        self.assertTrue(all(state["brightness"] == 128 for state in self.service.transmitted.values()))
        self.service.submit_group("all", {"state": "OFF"})
        self.service.process_next()
        self.assertEqual(self.group[-1][2], "011100")
        self.assertTrue(all(state["state"] == "OFF" for state in self.service.transmitted.values()))
