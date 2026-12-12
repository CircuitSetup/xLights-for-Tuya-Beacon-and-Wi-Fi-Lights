import importlib.util
import json
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import patch


if importlib.util.find_spec("homeassistant.config_entries") is None:
    raise unittest.SkipTest("Home Assistant Core is required to exercise the setup forms")

from homeassistant import loader
from homeassistant.config_entries import ConfigEntries, ConfigEntry, ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from aiohttp import ClientSession, web

class HomeAssistantWizardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        source = str(Path(__file__).resolve().parents[1] / "homeassistant")
        sys.path.insert(0, source)
        self.addCleanup(sys.path.remove, source)
        self.config_flow = importlib.import_module("custom_components.xlights_beacon.config_flow")
        self.hass = HomeAssistant(self.temp.name)
        self.hass.config_entries = ConfigEntries(self.hass, {})
        await self.hass.config_entries.async_initialize()
        self.snapshot = {"revision": 0, "managed": False, "lamps": [], "reservations": [], "groups": [],
                         "legacy_targets": [], "mesh_key_available": False}
        self.requests = []
        self.pairing_fingerprints = set()
        self.pairing_ids = {}
        app = web.Application()
        app.router.add_route("*", "/v1/{endpoint}", self.bridge)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        session = ClientSession()
        self.addAsyncCleanup(session.close)
        session_provider = patch("custom_components.xlights_beacon.config_flow.async_get_clientsession",
                                 return_value=session)
        session_provider.start()
        self.addCleanup(session_provider.stop)
        entry = ConfigEntry(domain="xlights_beacon", title="Test", source="user", version=1, minor_version=1,
                            unique_id=None, discovery_keys=MappingProxyType({}), options={}, subentries_data=None,
                            data={"bridge_token": "abcdefghijklmnopqrstuvwx", "controller_host": "test.local",
                                  "universe": 1, "bridge_url": f"http://127.0.0.1:{runner.addresses[0][1]}"})
        self.hass.config_entries._entries[entry.entry_id] = entry
        self.entry = entry

    async def bridge(self, request):
        if request.headers.get("Authorization") != "Bearer abcdefghijklmnopqrstuvwx":
            raise web.HTTPUnauthorized
        endpoint = request.match_info["endpoint"]
        if request.method == "GET" and endpoint == "inventory":
            return web.json_response(self.snapshot)
        body = await request.json()
        self.requests.append((endpoint, body))
        if endpoint == "match_pairings":
            matches = sorted(self.pairing_fingerprints.intersection(body["fingerprints"]))
            result = {"matches": matches}
            if body.get("include_ids"):
                result["ids"] = {value: self.pairing_ids[value] for value in matches if value in self.pairing_ids}
            return web.json_response(result)
        if endpoint == "node_discovery":
            if body == {"action": "start"}:
                return web.json_response({"ok": True, "session": "test-session"})
            if body == {"action": "check", "session": "test-session"}:
                return web.json_response({"ok": True, "state": "found", "node_id": 42})
        if endpoint == "identify" and body["lamp"]["node_id"] == "002A":
            return web.json_response({"ok": True, "source_id": 32766})
        if endpoint == "inventory" and body["op"] == "upsert" and body["revision"] == self.snapshot["revision"]:
            self.snapshot["revision"] += 1
            self.snapshot["managed"] = True
            self.snapshot["lamps"].append({key: body["lamp"][key] for key in (
                "id", "name", "transport", "universe", "start_channel")})
            return web.json_response(self.snapshot)
        if endpoint == "inventory" and body["op"] == "import" and body["revision"] == self.snapshot["revision"]:
            imported = {**self.snapshot, "managed": True, "legacy_targets": [],
                        "lamps": body["lamps"], "reservations": body["reservations"]}
            if not body.get("preview"):
                imported["revision"] += 1
                self.snapshot = imported
            return web.json_response(imported)
        if endpoint == "inventory" and body["op"] == "upsert_group" and body["revision"] == self.snapshot["revision"]:
            group = body["group"]
            self.snapshot["revision"] += 1
            self.snapshot["groups"] = [row for row in self.snapshot["groups"] if row["id"] != group["id"]]
            self.snapshot["groups"].append({key: value for key, value in group.items()
                                            if key not in {"local_key", "beacon_key"}} | {"verified": []})
            return web.json_response(self.snapshot)
        raise web.HTTPBadRequest

    def flow(self):
        flow = self.config_flow.BeaconOptionsFlow()
        flow.hass, flow.handler, flow.flow_id = self.hass, self.entry.entry_id, "wizard-test"
        flow.context = {}
        return flow

    async def test_display_name_migration_preserves_custom_titles_and_settings(self):
        from custom_components.xlights_beacon import NAME, async_migrate_entry

        original_data = dict(self.entry.data)
        entry_id = self.entry.entry_id
        for old, expected in [("xLights Beacon", NAME), ("Garden show", "Garden show")]:
            with self.subTest(title=old):
                self.hass.config_entries.async_update_entry(self.entry, title=old, minor_version=1)
                self.assertTrue(await async_migrate_entry(self.hass, self.entry))
                self.assertEqual(self.entry.title, expected)
                self.assertEqual(self.entry.entry_id, entry_id)
                self.assertEqual(self.entry.minor_version, 2)
                self.assertEqual(self.entry.data, original_data)

    async def test_bulb_list_tracks_inventory_and_links_existing_controls(self):
        from homeassistant.helpers import device_registry as dr, entity_registry as er
        from custom_components.xlights_beacon.devices import sync_lamp_devices

        dr.async_setup(self.hass)
        await dr.async_load(self.hass, load_empty=True)
        await er.async_load(self.hass, load_empty=True)
        devices = dr.async_get(self.hass)
        entities = er.async_get(self.hass)
        source = ConfigEntry(domain="mqtt", title="MQTT", source="user", version=1, minor_version=1,
                             unique_id=None, discovery_keys=MappingProxyType({}), options={},
                             subentries_data=None, data={})
        self.hass.config_entries._entries[source.entry_id] = source
        bulb = devices.async_get_or_create(config_entry_id=source.entry_id, identifiers={("mqtt", "porch")})
        front = entities.async_get_or_create("light", "mqtt", "wifi-test", config_entry=source, device_id=bulb.id)
        lamps = [{"id": "front", "name": "Front1", "transport": "ha", "entity_registry_id": front.id,
                  "universe": 1, "start_channel": 25},
                 {"id": "path", "name": "PathLight1", "transport": "beacon", "mapped": False}]

        def listings():
            return {d.name: d for d in dr.async_entries_for_config_entry(devices, self.entry.entry_id)}

        def sync():
            sync_lamp_devices(self.hass, self.entry.entry_id, lamps)

        sync()
        front_listing = listings()["Front1"]
        self.assertEqual(front_listing.model, "Universe 1 · RGB 25–27")
        self.assertEqual(front_listing.configuration_url, f"homeassistant://config/devices/device/{bulb.id}")
        self.assertIsNone(listings()["PathLight1"].configuration_url)
        self.assertEqual(listings()["PathLight1"].model, "Unmapped")
        # MQTT discovery may register the physical light after its inventory row appears.
        path = devices.async_get_or_create(config_entry_id=source.entry_id, identifiers={("mqtt", "path")})
        entities.async_get_or_create("light", "mqtt", "tuya_beacon_path_light", config_entry=source, device_id=path.id)
        lamps[0].update(name="Front", start_channel=28)
        sync()
        self.assertEqual(listings()["Front"].id, front_listing.id)
        self.assertEqual(listings()["Front"].model, "Universe 1 · RGB 28–30")
        self.assertEqual(listings()["PathLight1"].configuration_url, f"homeassistant://config/devices/device/{path.id}")
        with patch.object(devices, "async_update_device") as update:
            sync()
            update.assert_not_called()
        lamps.pop(0)
        sync()
        self.assertEqual(set(listings()), {"PathLight1"})
        self.assertIsNotNone(devices.async_get(bulb.id))
        self.assertEqual(entities.async_get(front.id).device_id, bulb.id)

    async def test_manual_draft_resumes_and_discovery_does_not_create_a_light(self):
        flow = self.flow()
        self.assertIn("add_lights", (await flow.async_step_init())["menu_options"])
        self.assertEqual((await flow.async_step_manual({"name": "Path Light"}))["step_id"], "continue_drafts")
        resumed = self.flow()
        await resumed.async_step_init()
        self.assertIn("continue_drafts", (await resumed.async_step_add_lights())["menu_options"])
        self.assertEqual((await resumed.async_step_continue_drafts())["step_id"], "continue_drafts")
        self.assertEqual(self.requests, [])
        self.assertEqual((await resumed.async_step_discover_node())["step_id"], "discover_node")
        self.assertEqual(self.requests, [])
        await resumed.async_step_discover_node({})
        pairing = await resumed.async_step_check_node({"action": "check"})
        self.assertEqual(pairing["step_id"], "beacon")
        data = pairing["data_schema"]({"local_key": "a1b2c3d4e5f6g7h8", "beacon_key": "aa" * 16})
        self.assertEqual(data["node_id"], "002A")
        self.hass.data["xlights_beacon"] = SimpleNamespace(show_active=lambda: True)
        blocked = await resumed.async_step_beacon(data)
        self.assertEqual(blocked["errors"], {"base": "pause_xlights"})
        self.assertEqual([name for name, _ in self.requests], ["node_discovery", "node_discovery"])
        self.hass.data.pop("xlights_beacon")
        identified = await resumed.async_step_identify({"action": "repeat"})
        self.assertEqual(identified["step_id"], "identify")
        self.assertEqual(self.snapshot["lamps"], [])
        stored = next((Path(self.temp.name) / ".storage").glob("xlights_beacon.drafts.*"))
        self.assertNotIn("a1b2c3d4e5f6g7h8", stored.read_text())
        self.assertNotIn("node_id", json.loads(stored.read_text())["data"][resumed.queue[0]["id"]])
        self.assertEqual((await resumed.async_step_identify({"action": "save"}))["step_id"], "channel_map")
        self.assertEqual(self.requests[-1][1]["lamp"]["source_id"], 32766)
        lamp = self.snapshot["lamps"][0]
        self.assertEqual((lamp["name"], lamp["start_channel"]), ("Path Light", 1))

    async def test_beacon_channel_suggestion_refreshes_and_skips_a_partial_gap(self):
        self.snapshot["lamps"] = [
            {"id": "first", "name": "First", "transport": "beacon", "universe": 1, "start_channel": 1},
            {"id": "later", "name": "Later", "transport": "beacon", "universe": 1, "start_channel": 11},
        ]
        flow = self.flow()
        await flow.async_step_init()
        await flow.async_step_manual({"name": "New path light"})
        self.snapshot["reservations"] = [
            {"id": "reserved", "name": "Reserved", "universe": 1, "start_channel": 5, "width": 2},
        ]
        self.snapshot["revision"] += 1

        form = await flow.async_step_beacon()
        channel = next(field for field in form["data_schema"].schema if field.schema == "start_channel")
        self.assertEqual(channel.description, {"suggested_value": 7})
        fields = form["data_schema"]({"node_id": "002A", "local_key": "1" * 16, "beacon_key": "aa" * 16})
        self.assertNotIn("start_channel", fields)
        self.assertEqual((await flow.async_step_beacon(fields))["step_id"], "identify")
        self.assertEqual((await flow.async_step_identify({"action": "save"}))["step_id"], "channel_map")
        self.assertEqual(self.requests[-1][1]["lamp"]["start_channel"], 7)

    async def test_beacon_form_hides_available_keys_until_pairing_is_edited(self):
        self.snapshot["mesh_key_available"] = True
        flow = self.flow()
        await flow.async_step_init()
        local_key = "0123456789abcdef"
        flow.cloud_devices = [{"id": "pathlight5", "name": "PathLight5", "product_id": "zwc6h0ut",
                               "local_key": local_key}]
        await flow.async_step_cloud_lights({"devices": ["pathlight5"]})

        result = await flow.async_step_beacon()
        schema = result["data_schema"]
        self.assertFalse({"local_key", "beacon_key"} & {str(field) for field in schema.schema})
        self.assertEqual((await flow.async_step_beacon(schema({"node_id": "002A"})))["step_id"], "identify")
        self.assertEqual(self.requests[-1][1]["lamp"]["local_key"], local_key)
        self.assertNotIn("beacon_key", self.requests[-1][1]["lamp"])

        result = await flow.async_step_identify({"action": "edit"})
        entered = {"node_id": "002A", "beacon_key": "invalid"}
        result = await flow.async_step_beacon(result["data_schema"](entered))
        self.assertEqual(result["errors"], {"beacon_key": "invalid_beacon_key"})
        entered["beacon_key"] = "bb" * 16
        self.assertEqual((await flow.async_step_beacon(result["data_schema"](entered)))["step_id"], "identify")
        self.assertEqual(self.requests[-1][1]["lamp"]["beacon_key"], entered["beacon_key"])

    async def test_home_assistant_light_with_blank_channel_uses_selected_universe(self):
        self.snapshot["reservations"] = [
            {"id": "reserved", "name": "Reserved", "universe": 2, "start_channel": 1, "width": 4},
        ]
        flow = self.flow()
        await flow.async_step_init()
        light = SimpleNamespace(id="existing-rgb", name="Porch", original_name=None)

        with patch.object(flow, "_ha_lights", return_value={"light.porch": light}):
            form = await flow.async_step_ha_light()
            fields = form["data_schema"]({"entity": "light.porch", "universe": 2})
            self.assertNotIn("start_channel", fields)
            self.assertEqual((await flow.async_step_ha_light(fields))["step_id"], "channel_map")

        lamp = self.requests[-1][1]["lamp"]
        self.assertEqual((lamp["universe"], lamp["start_channel"]), (2, 5))

    async def test_empty_ha_picker_can_go_back_or_retry_when_a_light_appears(self):
        flow = self.flow()
        await flow.async_step_init()
        with patch.object(flow, "_ha_lights", return_value={}):
            empty = await flow.async_step_ha_light()
        self.assertIn("add_lights", empty.get("menu_options", []))
        self.assertIn("ha_light", empty["menu_options"])
        light = SimpleNamespace(id="new", name="Porch", original_name=None)
        with patch.object(flow, "_ha_lights", return_value={"light.porch": light}):
            form = await flow.async_step_ha_light()
            self.assertEqual(form["data_schema"]({"entity": "light.porch"})["entity"], "light.porch")
        self.assertEqual(self.requests, [])

    async def test_channel_error_keeps_the_selected_light_and_explains_what_is_in_the_way(self):
        self.snapshot["reservations"] = [
            {"id": "tree", "name": "Tree", "universe": 2, "start_channel": 1, "width": 5},
        ]
        flow = self.flow()
        await flow.async_step_init()
        light = SimpleNamespace(id="new", name="Porch", original_name=None)
        with patch.object(flow, "_ha_lights", return_value={"light.porch": light}):
            result = await flow.async_step_ha_light({"entity": "light.porch", "universe": 2, "start_channel": 4})
            self.assertEqual(result["errors"], {"start_channel": "channel_taken"})
            hint = result["description_placeholders"].get("conflict", "")
            self.assertIn("Tree", hint)
            self.assertIn("1–5", hint)
            self.assertIn("6–8", hint)
            fields = result["data_schema"]({})
            self.assertEqual(fields["entity"], "light.porch")
            self.assertEqual(fields["universe"], 2)
            self.assertFalse(self.requests)
            await flow.async_step_ha_light(fields)
            self.assertEqual(self.requests[-1][1]["lamp"]["start_channel"], 6)

    async def test_edit_light_can_reuse_its_only_free_triplet_without_ignoring_a_same_id_reservation(self):
        self.snapshot["lamps"] = [{"id": "path", "name": "Path", "transport": "beacon",
                                   "universe": 1, "start_channel": 510}]
        self.snapshot["reservations"] = [{"id": "path", "name": "Tree", "universe": 1,
                                          "start_channel": 1, "width": 509}]
        flow = self.flow()
        await flow.async_step_init()
        form = await flow.async_step_select_light({"id": "path"})
        conflict = await flow.async_step_edit_light(form["data_schema"]({"start_channel": 509, "name": "Path 1"}))
        self.assertEqual(conflict["errors"], {"start_channel": "channel_taken"})
        self.assertIn("Tree", conflict["description_placeholders"].get("conflict", ""))
        fields = conflict["data_schema"]({})
        self.assertEqual(fields["name"], "Path 1")
        self.assertNotIn("start_channel", fields)
        await flow.async_step_edit_light(fields)
        self.assertEqual(self.requests[-1][1]["lamp"]["start_channel"], 510)

    async def test_renaming_a_light_keeps_its_channels_even_when_an_earlier_gap_is_free(self):
        self.snapshot["lamps"] = [{"id": "path", "name": "Path", "transport": "beacon",
                                   "universe": 1, "start_channel": 25}]
        flow = self.flow()
        await flow.async_step_init()
        form = await flow.async_step_select_light({"id": "path"})
        await flow.async_step_edit_light(form["data_schema"]({"name": "Porch"}))
        lamp = self.requests[-1][1]["lamp"]
        self.assertEqual((lamp["name"], lamp["start_channel"]), ("Porch", 25))

    async def test_same_name_lights_can_be_distinguished_before_edit_or_removal(self):
        self.snapshot["lamps"] = [
            {"id": "path", "name": "Porch", "transport": "beacon", "node_id": 42, "universe": 1, "start_channel": 1},
            {"id": "other", "name": "Porch", "transport": "ha", "universe": 2, "start_channel": 25},
        ]
        flow = self.flow()
        await flow.async_step_init()
        for form in (await flow.async_step_select_light(), await flow.async_step_remove_light()):
            options = form["data_schema"].schema["id"].config["options"]
            labels = {row["value"]: row["label"] for row in options}
            self.assertIn("002A", labels["path"])
            self.assertIn("1–3", labels["path"])
            self.assertIn("25–27", labels["other"])
        cancel = await flow.async_step_remove_light({"id": "other", "confirm": False})
        self.assertEqual(cancel["step_id"], "lights")
        self.assertFalse(self.requests)

    async def test_group_blank_start_reuses_its_channels_in_a_full_universe(self):
        self.snapshot["group_controls"] = True
        self.snapshot["lamps"] = [{"id": lamp, "name": lamp, "transport": "beacon", "mapped": False}
                                  for lamp in ("a", "b")]
        self.snapshot["groups"] = [{"id": "path", "name": "Path", "address": "FF01", "members": ["a", "b"],
                                    "verified": ["blackout", "rgb"], "universe": 1, "start_channel": 1}]
        self.snapshot["reservations"] = [{"id": "other", "name": "Other", "universe": 1,
                                          "start_channel": 4, "width": 509}]
        flow = self.flow()
        await flow.async_step_init()
        form = await flow.async_step_select_group({"id": "path"})
        fields = form["data_schema"]({})
        self.assertNotIn("start_channel", fields)
        result = await flow.async_step_group_profile(fields)
        self.assertFalse(result.get("errors"))
        self.assertEqual(self.requests[-1][1]["group"]["start_channel"], 1)

    async def test_pairing_correction_keeps_typed_node_and_confirmation_without_echoing_keys(self):
        flow = self.flow()
        await flow.async_step_init()
        flow.cloud_devices = [{"id": "porch", "name": "Porch", "protocol": "ble"}]
        await flow.async_step_cloud_lights({"devices": ["porch"]})
        form = await flow.async_step_beacon()
        inputs = {"node_id": "002a", "confirmed_p2": True, "local_key": "k" * 16, "beacon_key": "bad"}
        correction = await flow.async_step_beacon(form["data_schema"](inputs))
        self.assertEqual(correction["errors"], {"beacon_key": "invalid_beacon_key"})
        self.assertNotIn("k" * 16, repr(correction))
        keys = {"local_key": "k" * 16, "beacon_key": "aa" * 16}
        self.assertFalse(any(str(field) == "node_id" and isinstance(field, self.config_flow.vol.Required)
                             for field in correction["data_schema"].schema))
        fields = correction["data_schema"](keys)
        self.assertEqual(fields["node_id"], "002A")
        self.assertTrue(fields["confirmed_p2"])
        self.assertEqual((await flow.async_step_beacon(fields))["step_id"], "identify")
        edit = await flow.async_step_identify({"action": "edit"})
        self.assertEqual(edit["data_schema"](keys)["node_id"], "002A")
        self.assertNotIn("k" * 16, repr(edit))

    async def test_reservation_conflict_preserves_name_width_and_universe(self):
        self.snapshot["lamps"] = [{"id": "lamp", "name": "Porch", "transport": "ha",
                                   "universe": 3, "start_channel": 4}]
        flow = self.flow()
        await flow.async_step_init()
        fields = {"name": "Tree", "universe": 3, "start_channel": 2, "width": 5}
        form = await flow.async_step_reserve(fields)
        self.assertEqual(form["errors"], {"start_channel": "channel_taken"})
        self.assertIn("Porch", form["description_placeholders"].get("conflict", ""))
        self.assertEqual(form["data_schema"]({}), fields)
        self.assertFalse(self.requests)

    async def test_group_with_removed_member_can_be_repaired_but_cannot_start_a_pilot(self):
        self.snapshot["lamps"] = [{"id": "a", "name": "A", "transport": "beacon", "mapped": False, "node_id": 42},
                                  {"id": "b", "name": "B", "transport": "beacon", "mapped": False, "node_id": 43}]
        self.snapshot["groups"] = [{"id": "legacy", "address": "FF01", "tuya_id": "42",
                                    "members": ["a", "missing"], "verified": [], "universe": 1, "start_channel": 10}]
        flow = self.flow()
        await flow.async_step_init()
        self.assertNotIn("pilot_group", (await flow.async_step_groups())["menu_options"])
        mapping = (await flow.async_step_channel_map())["data_schema"]({})["mapping"]
        self.assertIn("Missing members", mapping)
        self.assertNotIn("Blackout", mapping)
        result = await flow.async_step_select_group({"id": "legacy"})
        self.assertEqual(result["data_schema"]({})["members"], ["a"])
        self.assertEqual({key: result["data_schema"]({})[key] for key in ("id", "address", "tuya_id")},
                         {"id": "legacy", "address": "FF01", "tuya_id": "42"})

    async def test_groups_without_enough_bulbs_offer_enrollment(self):
        flow = self.flow()
        await flow.async_step_init()
        menu = (await flow.async_step_groups())["menu_options"]
        self.assertIn("add_lights", menu)
        self.assertNotIn("new_group", menu)

    async def test_group_picker_requires_one_unambiguous_choice_before_loading_members(self):
        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, "tuya_cloud": {"region": "us"}})
        flow = self.flow()
        await flow.async_step_init()
        flow.group_choices = {str(key): {"name": "Garden", "members": ["a", "b"]} for key in (21, 22)}
        form = await flow.async_step_group_cloud()
        options = form["data_schema"].schema["group"].config["options"]
        self.assertEqual(len({option["label"] for option in options}), 2)
        for values in ({}, {"group": "21", "group_id": "22"}):
            result = await flow.async_step_group_cloud(form["data_schema"](values))
            self.assertEqual(result["errors"], {"base": "choose_one_group"})
            self.assertFalse(flow.group_import)
        self.assertFalse(self.requests)

    async def test_duplicate_group_fields_are_correctable_without_retyping_the_group(self):
        self.snapshot["lamps"] = [{"id": name, "name": name, "transport": "beacon", "mapped": False}
                                  for name in ("a", "b")]
        self.snapshot["groups"] = [{"id": "first", "address": "FF02", "tuya_id": "42",
                                    "members": ["a", "b"], "verified": []}]
        flow = self.flow()
        await flow.async_step_init()
        form = await flow.async_step_new_group()
        keys = {"local_key": "g" * 16, "beacon_key": "aa" * 16}
        values = {"id": "second", "name": "Porch", "address": "ff02", "tuya_id": "42",
                  "members": ["a", "b"], **keys}
        retry = await flow.async_step_group_profile(form["data_schema"](values))
        self.assertEqual(retry.get("errors"), {"address": "group_address_taken", "tuya_id": "tuya_group_id_taken"})
        self.assertFalse(self.requests)
        self.assertNotIn(keys["local_key"], repr(retry))
        corrected = retry["data_schema"]({"address": "FF03", "tuya_id": "43", **keys})
        self.assertEqual((corrected["id"], corrected["name"], corrected["members"]), ("second", "Porch", ["a", "b"]))

    async def test_group_refresh_preselects_saved_controls_and_keeps_keys_private(self):
        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, "tuya_cloud": {
            "region": "us", "access_id": "fixture", "access_secret": "fixture", "uid": "fixture",
        }})
        ids = [self.config_flow.cloud_lamp_id(name) for name in ("a", "b")]
        self.snapshot["group_controls"] = True
        self.snapshot["lamps"] = [{"id": lamp, "name": lamp, "transport": "beacon", "mapped": False} for lamp in ids]
        self.snapshot["groups"] = [{"id": "first", "name": "Porch", "address": "FF02", "tuya_id": "42",
                                    "members": ids, "verified": ["blackout"], "ha_control": True,
                                    "universe": 3, "start_channel": 10}]
        flow = self.flow()
        await flow.async_step_init()
        flow.group_choices = {"42": {"name": "Vendor name", "members": ["a", "b"], "local_key": "x" * 16,
                                     "beacon_key": "44" * 16}}
        form = await flow.async_step_group_cloud({"group": "42"})
        defaults = form["data_schema"]({})
        self.assertTrue(defaults.get("ha_control") and defaults.get("map_xlights"))
        self.assertEqual(defaults["universe"], 3)
        channel = next(field for field in form["data_schema"].schema if field.schema == "start_channel")
        self.assertEqual(channel.description["suggested_value"], 10)
        self.assertNotIn("x" * 16, repr(form))
        await flow.async_step_group_cloud_confirm({**defaults, "confirm": True})
        profile = self.requests[-1][1]["group"]
        self.assertEqual((profile["id"], profile["universe"], profile["start_channel"]), ("first", 3, 10))
        self.assertEqual(profile["name"], "Porch")
        self.assertNotIn("beacon_key", profile)
        self.assertNotIn("local_key", profile)

    async def test_import_group_assigns_controls_then_verifies_one_explicit_cue_at_a_time(self):
        source = str(Path(__file__).resolve().parents[1] / "bridge-patch")
        sys.path.insert(0, source)
        self.addCleanup(sys.path.remove, source)
        from tuya_beacon_bridge.bridge import BridgeConfig, TuyaBeaconBridge
        from tuya_beacon_bridge.management import BridgeHTTPServer
        from custom_components.xlights_beacon.frames import read_inventory_routes

        bridge = TuyaBeaconBridge(BridgeConfig.from_options(
            {"api_token": self.entry.data["bridge_token"], "control_enabled": True, "repeat_count": 1},
            Path(self.temp.name)))
        for index, name in enumerate(("First", "Second")):
            bridge.inventory.apply({"revision": index, "op": "upsert", "lamp": {
                "id": self.config_flow.cloud_lamp_id(name), "transport": "beacon", "name": name,
                "node_id": 42 + index, "universe": 1, "local_key": str(index) * 16, "beacon_key": "aa" * 16,
            }})
        server = BridgeHTTPServer(("127.0.0.1", 0), bridge)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.hass.config_entries.async_update_entry(self.entry, data={
            **self.entry.data, "bridge_url": f"http://127.0.0.1:{server.server_port}", "tuya_cloud": {"region": "us"},
        })
        manager = await self.options_manager()
        result = await manager.async_init(self.entry.entry_id)
        flow_id = result["flow_id"]

        async def submit(**values):
            return await manager.async_configure(flow_id, values)

        profiles = {"42": {"name": "Garden", "members": ["First", "Second"], "address": 0xFF42,
                           "local_key": "p" * 16, "beacon_key": "55" * 16}}
        packets = []
        with (patch.object(self.config_flow.TuyaCloud, "groups", return_value=profiles),
              patch.object(bridge.advertiser, "emit", packets.append)):
            await submit(next_step_id="groups")
            await submit(next_step_id="group_cloud")
            form = await submit(group="42")
            self.assertIn("map_xlights", form["data_schema"]({}))
            conflict = await submit(ha_control=True, map_xlights=True, start_channel=2, confirm=True)
            self.assertEqual(conflict["errors"], {"start_channel": "channel_taken"})
            self.assertIn("First", conflict["description_placeholders"]["conflict"])
            self.assertEqual(bridge.inventory.snapshot()["groups"], [])
            test = await submit(ha_control=True, map_xlights=True, confirm=True)
            self.assertEqual(test["step_id"], "group_test")
            self.assertIn("Garden", test["description_placeholders"]["group"])
            self.assertEqual(packets, [])
            saved = bridge.inventory.snapshot()
            group = saved["groups"][0]
            self.assertTrue(group["ha_control"])
            self.assertEqual((group["universe"], group["start_channel"]), (1, 7))
            self.assertEqual(len(read_inventory_routes(saved["lamps"], saved["groups"])), 2)
            self.assertEqual((await submit(operation="later"))["step_id"], "groups")
            self.assertEqual(packets, [])
            await submit(next_step_id="pilot_group")
            await submit(id=group["id"])
            self.hass.data["xlights_beacon"] = SimpleNamespace(show_active=lambda: True)
            self.assertEqual((await submit(operation="blackout"))["errors"], {"base": "pause_xlights"})
            self.assertEqual(packets, [])
            self.hass.data.pop("xlights_beacon")
            confirm = await submit(operation="blackout")
            self.assertIn("First", confirm["description_placeholders"]["members"])
            self.assertEqual(bridge.inventory.snapshot()["groups"][0]["verified"], [])
            second = await submit(confirm=True)
            self.assertEqual(second["step_id"], "group_test")
            self.assertEqual(len(packets), 1)
            self.assertEqual(bridge.inventory.snapshot()["groups"][0]["verified"], ["blackout"])
            self.assertEqual((await submit(operation="rgb"))["step_id"], "confirm_group")
            self.assertEqual((await submit(confirm=True))["step_id"], "groups")
            self.assertEqual(len(packets), 2)
            ready = bridge.inventory.snapshot()
            self.assertEqual(ready["groups"][0]["verified"], ["blackout", "rgb"])
            self.assertEqual(len(read_inventory_routes(ready["lamps"], ready["groups"])), 3)

    async def test_group_picker_imports_members_including_an_adopted_lamp(self):
        from hmac import digest

        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, "tuya_cloud": {
            "region": "us", "access_id": "fixture", "access_secret": "fixture", "uid": "fixture",
        }})
        adopted_key = "a" * 16
        fingerprint = digest(self.entry.data["bridge_token"].encode(), adopted_key.encode(), "sha256").hex()
        self.pairing_fingerprints.add(fingerprint)
        self.pairing_ids[fingerprint] = "legacy"
        current = self.config_flow.cloud_lamp_id("second")
        self.snapshot["managed"] = True
        self.snapshot["lamps"] = [
            {"id": "legacy", "name": "Path 1", "transport": "beacon", "node_id": 42, "mapped": False},
            {"id": current, "name": "Path 2", "transport": "beacon", "node_id": 43, "mapped": False},
        ]
        profile = {"name": "Path lights", "address": 0xFF42, "members": ["first", "second"],
                   "local_key": "p" * 16, "beacon_key": "55" * 16}
        with (patch.object(self.config_flow.TuyaCloud, "groups", return_value={"42": profile}),
              patch.object(self.config_flow.TuyaCloud, "device", return_value={"local_key": adopted_key})):
            flow = self.flow()
            await flow.async_step_init()
            picker = await flow.async_step_group_cloud()
            form = await flow.async_step_group_cloud(picker["data_schema"]({"group": "42"}))
        self.assertEqual(form["description_placeholders"]["members"], f"Path 1 (legacy, 002A), Path 2 ({current}, 002B)")
        self.assertEqual(form["data_schema"]({}), {"address": "FF42", "confirm": False})
        await flow.async_step_group_cloud_confirm(form["data_schema"]({"confirm": True}))
        self.assertEqual(self.snapshot["groups"][0]["members"], ["legacy", current])
        self.assertEqual(self.snapshot["groups"][0]["tuya_id"], "42")
        edit = await flow.async_step_select_group({"id": "tuya_group_42"})
        controls = edit["data_schema"]({"ha_control": True, "map_xlights": True})
        blocked = await flow.async_step_group_profile(controls)
        self.assertEqual(blocked["errors"], {"base": "group_controls_upgrade"})
        self.snapshot["group_controls"] = True
        await flow.async_step_init()
        await flow.async_step_select_group({"id": "tuya_group_42"})
        await flow.async_step_group_profile(controls)
        saved = self.snapshot["groups"][0]
        self.assertTrue(saved["ha_control"])
        self.assertEqual((saved["universe"], saved["start_channel"]), (1, 1))

    async def options_manager(self):
        integration = Path(__file__).resolve().parents[1] / "homeassistant" / "custom_components" / "xlights_beacon"
        await self.hass.async_add_executor_job(shutil.copytree, integration,
                                               Path(self.temp.name) / "custom_components" / "xlights_beacon")
        loader.async_setup(self.hass)
        self.hass.config.skip_pip = True
        self.hass.config.components.add("mqtt")
        return self.hass.config_entries.options

    async def test_configure_uses_home_assistant_options_flow_manager(self):
        manager = await self.options_manager()
        result = await manager.async_init(self.entry.entry_id)
        self.assertIn("add_lights", result["menu_options"])
        result = await manager.async_configure(result["flow_id"], {"next_step_id": "add_lights"})
        self.assertIn("manual", result["menu_options"])
        result = await manager.async_configure(result["flow_id"], {"next_step_id": "manual"})
        result = await manager.async_configure(result["flow_id"], {"name": "Kitchen"})
        self.assertIn("discover_node", result["menu_options"])
        self.assertEqual(result["description_placeholders"]["name"], "Kitchen")

    async def test_migration_requires_explicit_fixture_range_and_preserves_legacy_lamp_id(self):
        self.snapshot["legacy_targets"] = [None]
        self.hass.data["xlights_beacon_legacy"] = {
            "lamps": {"pathlight1": {"name": "Path Light", "target": None}},
            "routes": [{"entity_id": ["light.wifi_fixture", "light.front1"], "variables": {}}],
        }
        flow = self.flow()
        initial = await flow.async_step_init()
        self.assertEqual(initial["menu_options"], ["migration", "channel_map"])
        result = await flow.async_step_migration()
        self.assertEqual(result["step_id"], "migration_issues")
        self.assertEqual(self.requests, [])
        correction = result["data_schema"]({"fixture": "light.wifi_fixture", "universe": 1, "start_channel": 4})
        result = await flow.async_step_migration_issues(correction)
        self.assertEqual(result["step_id"], "migration")
        self.assertFalse(self.snapshot["managed"])
        self.assertEqual(self.requests[-1][1]["preview"], True)
        self.assertEqual(self.requests[-1][1]["reservations"], [{
            "id": "front1", "name": "light.front1", "universe": 1, "start_channel": 4, "width": 3,
        }])
        result = await flow.async_step_migration({"confirm": True})
        self.assertEqual(result["step_id"], "channel_map")
        self.assertTrue(self.snapshot["managed"])
        self.assertEqual(self.snapshot["lamps"], [{"id": "pathlight1", "name": "Path Light",
                                                    "transport": "beacon", "target": None, "mapped": False}])

    async def test_disabled_receiver_does_not_block_allocating_a_managed_universe(self):
        entry = ConfigEntry(domain="dmx", title="Disabled DMX", source="user", version=1, minor_version=1,
                            unique_id=None, discovery_keys=MappingProxyType({}), options={}, subentries_data=None,
                            disabled_by=ConfigEntryDisabler.USER, data={"dmx": {"sacn": {}}})
        self.hass.config_entries._entries[entry.entry_id] = entry
        self.assertTrue(self.config_flow._active_universe(self.hass, 5))

    async def test_reuse_localtuya_project_is_opt_in_and_only_saved_after_authorization(self):
        data = {"region": "ea", "client_id": "fixture-client", "client_secret": "fixture-secret", "user_id": "uid"}
        for disabled in (True, False):
            entry = ConfigEntry(domain="localtuya", title="LocalTuya project", source="user", version=1,
                                minor_version=1, unique_id=None, discovery_keys=MappingProxyType({}), options={},
                                subentries_data=None, data={**data, "no_cloud": disabled})
            self.hass.config_entries._entries[entry.entry_id] = entry
        flow = self.flow()
        await flow.async_step_init()
        menu = await flow.async_step_add_lights()
        self.assertIn("cloud_reuse", menu["menu_options"])
        self.assertIn("cloud_link", menu["menu_options"])
        self.assertNotIn("tuya_cloud", self.entry.data)
        selection = await flow.async_step_cloud_reuse()
        self.assertNotIn("fixture-secret", repr(selection))
        self.assertEqual(selection["data_schema"]({})["project"], entry.entry_id)
        with patch.object(self.config_flow.TuyaCloud, "devices", side_effect=self.config_flow.CloudError):
            rejected = await flow.async_step_cloud_reuse({"project": entry.entry_id})
        self.assertEqual(rejected["errors"], {"base": "cloud_failed"})
        self.assertNotIn("tuya_cloud", self.entry.data)
        expected = {"region": "us-east", "access_id": "fixture-client", "access_secret": "fixture-secret", "uid": "uid"}

        async def authorized(cloud):
            self.assertEqual(cloud.credentials, expected)
            return [{"id": "newlight", "name": "New bulb", "product_id": "fr2ztrki"}]

        with patch.object(self.config_flow.TuyaCloud, "devices", authorized):
            linked = await flow.async_step_cloud_reuse({"project": entry.entry_id})
        self.assertEqual(linked["step_id"], "cloud_lights")
        self.assertEqual(dict(self.entry.data["tuya_cloud"]), expected)
        self.assertEqual(linked["data_schema"]({})["devices"], [])

        menu = await flow.async_step_add_lights()
        self.assertTrue({"cloud_lights", "cloud_id", "cloud_unlink"} <= set(menu["menu_options"]))
        self.assertFalse({"cloud_link", "cloud_reuse"} & set(menu["menu_options"]))
        with patch.object(self.config_flow.TuyaCloud, "devices", side_effect=AssertionError("already linked")):
            stale_reuse = await flow.async_step_cloud_reuse({"project": entry.entry_id})
            stale_link = await flow.async_step_cloud_link({**expected, "uid": "another-account"})
        self.assertEqual(stale_reuse["step_id"], "add_lights")
        self.assertEqual(stale_link["step_id"], "add_lights")
        self.assertEqual(dict(self.entry.data["tuya_cloud"]), expected)

        unlinked = await flow.async_step_cloud_unlink({})
        self.assertNotIn("tuya_cloud", self.entry.data)
        self.assertTrue({"cloud_link", "cloud_reuse"} <= set(unlinked["menu_options"]))

    async def test_tuya_picker_offers_only_unconfigured_bluetooth_lights(self):
        from hmac import digest

        pair_key = "a1b2c3d4e5f6g7h8"
        self.pairing_fingerprints = {digest(b"abcdefghijklmnopqrstuvwx", pair_key.encode(), "sha256").hex()}
        self.snapshot["lamps"] = [
            {"id": "pathlight2", "name": "Old garden name", "transport": "beacon", "universe": 1, "start_channel": 1},
            {"id": self.config_flow.cloud_lamp_id("installed"), "name": "PathLight4", "transport": "beacon",
             "universe": 1, "start_channel": 10},
        ]
        flow = self.flow()
        await flow.async_step_init()
        flow.cloud_devices = [
            {"id": "legacy", "name": "Renamed path light", "product_id": "zwc6h0ut"},
            {"id": "installed", "name": "PathLight4", "product_id": "zwc6h0ut", "local_key": "3" * 16},
            {"id": "wifi", "name": "PathLight6", "protocol": "Wi-Fi"},
            {"id": "combo", "name": "BLE bulb", "protocol": "Wi-Fi and Bluetooth"},
            {"id": "unknown", "name": "Bluetooth bulb", "product_id": "unclassified"},
            {"id": "new", "name": "New Beacon", "product_id": "fr2ztrki", "local_key": "1" * 16},
            {"id": "pathlight5", "name": "PathLight5", "product_id": "zwc6h0ut", "category": "dj",
             "local_key": "2" * 16},
            {"id": "sunset", "name": "Sunset lamp", "product_id": "zfakffqr", "local_key": "4" * 16},
            {"id": "comfamoli", "name": "Table light", "product_id": "6jxcdae1", "local_key": "6" * 16},
            {"id": "bluetooth", "name": "Porch", "product_id": "another-vendor",
             "protocol": "Bluetooth mesh", "local_key": "5" * 16},
        ]
        with patch.object(flow, "_cloud_device", return_value={"local_key": pair_key}):
            result = await flow.async_step_cloud_lights()
            choices = next(iter(result["data_schema"].schema.values())).config["options"]
            self.assertEqual([choice["value"] for choice in choices],
                             ["new", "pathlight5", "sunset", "comfamoli", "bluetooth"])
            self.assertTrue(all("verify Beacon P2" in choice["label"] for choice in choices[-2:]))
            rejected = await flow.async_step_cloud_lights({"devices": ["legacy", "installed", "wifi", "combo"]})
            self.assertEqual(rejected["step_id"], "cloud_lights")
            self.assertFalse(flow.queue)
            await flow.async_step_cloud_lights({"devices": ["bluetooth"]})
            self.assertEqual(flow.queue[0]["device_id"], "bluetooth")
            pairing = await flow.async_step_beacon()
            values = pairing["data_schema"]({"node_id": "0006", "beacon_key": "aa" * 16})
            blocked = await flow.async_step_beacon(values)
            self.assertEqual(blocked["errors"], {"confirmed_p2": "confirm_p2"})
        self.assertNotIn(pair_key, repr(self.requests))

    async def test_tuya_picker_pairs_bulbs_in_selection_order_after_resuming(self):
        self.snapshot["mesh_key_available"] = True
        devices = [
            {"id": "pathlight6", "name": "PathLight6", "product_id": "zwc6h0ut", "node_id": 43, "local_key": "6" * 16},
            {"id": "pathlight5", "name": "PathLight5", "product_id": "zwc6h0ut", "node_id": 42, "local_key": "5" * 16},
        ]
        flow = self.flow()
        await flow.async_step_init()
        flow.cloud_devices = devices
        picker = await flow.async_step_cloud_lights()
        selection = picker["data_schema"]({"devices": ["pathlight5", "pathlight6"]})
        first = await flow.async_step_cloud_lights(selection)
        self.assertEqual(first["description_placeholders"]["name"], "PathLight5")

        resumed = self.flow()
        await resumed.async_step_init()
        resumed.cloud_devices = devices
        first = await resumed.async_step_continue_drafts()
        self.assertEqual(first["description_placeholders"]["name"], "PathLight5")
        self.assertEqual((await resumed.async_step_beacon(first["data_schema"]({})))["step_id"], "identify")
        second = await resumed.async_step_identify({"action": "save"})
        self.assertEqual(self.snapshot["lamps"][0]["name"], "PathLight5")
        self.assertEqual(second["description_placeholders"]["name"], "PathLight6")
        self.assertEqual(second["data_schema"]({})["node_id"], "002B")

    async def test_empty_tuya_picker_can_retry_without_reopening_setup(self):
        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, "tuya_cloud": {
            "region": "us", "access_id": "fixture", "access_secret": "fixture", "uid": "fixture",
        }})
        flow = self.flow()
        await flow.async_step_init()
        with patch.object(self.config_flow.TuyaCloud, "devices", side_effect=[
            [], [{"id": "new", "name": "Porch", "product_id": "zwc6h0ut"}],
        ]):
            empty = await flow.async_step_cloud_lights()
            self.assertTrue({"cloud_lights", "cloud_id", "add_lights"} <= set(empty.get("menu_options", [])))
            picker = await flow.async_step_cloud_lights()
            self.assertEqual(picker["data_schema"]({"devices": ["new"]})["devices"], ["new"])

    async def test_tuya_picker_uses_device_detail_for_missing_node_even_with_both_keys(self):
        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, "tuya_cloud": {
            "region": "us", "access_id": "fixture", "access_secret": "fixture", "uid": "fixture",
        }})
        flow = self.flow()
        await flow.async_step_init()
        flow.cloud_devices = [{"id": "porch", "name": "Porch", "product_id": "zwc6h0ut",
                               "local_key": "k" * 16, "beacon_key": "aa" * 16}]
        with patch.object(self.config_flow.TuyaCloud, "device", return_value={"id": "porch", "node_id": 42}):
            form = await flow.async_step_cloud_lights({"devices": ["porch"]})
            self.assertEqual(form["step_id"], "beacon")
            fields = form["data_schema"]({})
            self.assertEqual(fields["node_id"], "002A")
            self.assertNotIn("local_key", fields)
            self.assertNotIn("beacon_key", fields)
            self.assertEqual(self.requests, [])
            self.assertEqual((await flow.async_step_beacon(fields))["step_id"], "identify")

    async def test_device_id_lookup_rejects_wifi(self):
        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, "tuya_cloud": {
            "region": "us", "access_id": "fixture", "access_secret": "fixture", "uid": "fixture",
        }})
        flow = self.flow()
        await flow.async_step_init()
        with patch.object(self.config_flow.TuyaCloud, "_get", side_effect=[
            {"access_token": "fixture"}, {"id": "wifi", "category": "dj", "protocol": "Wi-Fi"},
        ]):
            result = await flow.async_step_cloud_id({"device_id": "wifi"})
        self.assertEqual(result.get("errors"), {"device_id": "tuya_not_bluetooth"})
        self.assertFalse(flow.queue)

    async def test_detail_fills_an_invalid_node_without_overwriting_a_good_local_key(self):
        flow = self.flow()
        await flow.async_step_init()
        flow.cloud_devices = [{"id": "porch", "product_id": "zwc6h0ut", "node_id": "0000",
                               "local_key": "k" * 16, "beacon_key": "aa" * 16}]
        flow.cloud_details["porch"] = {"id": "porch", "node_id": 42, "local_key": "masked"}
        form = await flow.async_step_cloud_lights({"devices": ["porch"]})
        self.assertEqual(form["step_id"], "beacon")
        fields = form["data_schema"]({})
        self.assertEqual(fields["node_id"], "002A")
        await flow.async_step_beacon(fields)
        self.assertEqual(self.requests[-1][1]["lamp"]["local_key"], "k" * 16)

    async def test_device_id_lookup_rejects_already_adopted_beacon(self):
        from hmac import digest

        self.snapshot["lamps"] = [{"id": "old", "name": "Path", "transport": "beacon", "mapped": False}]
        key = "1" * 16
        self.pairing_fingerprints.add(digest(self.entry.data["bridge_token"].encode(), key.encode(), "sha256").hex())
        flow = self.flow()
        await flow.async_step_init()
        flow.cloud_details["adopted"] = {"id": "adopted", "local_key": key, "product_id": "zwc6h0ut"}
        result = await flow.async_step_cloud_id({"device_id": "adopted"})
        self.assertEqual(result.get("errors"), {"device_id": "tuya_already_queued"})
        self.assertFalse(flow.queue)
        self.assertNotIn(key, repr(self.requests))

    async def test_device_id_draft_resumes_by_detail_without_broadening_the_account_list(self):
        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, "tuya_cloud": {
            "region": "us", "access_id": "fixture", "access_secret": "fixture", "uid": "fixture",
        }})
        lookups = []

        async def detail(_cloud, device_id):
            lookups.append(device_id)
            return {"id": device_id, "name": "PathLight3", "category": "dj", "product_id": "unknown",
                    "node_id": 42, "local_key": "a1b2c3d4e5f6g7h8", "beacon_key": "aa" * 16}

        with (patch.object(self.config_flow.TuyaCloud, "device", detail),
              patch.object(self.config_flow.TuyaCloud, "devices", side_effect=AssertionError("unexpected listing"))):
            flow = self.flow()
            await flow.async_step_init()
            self.assertIn("cloud_id", (await flow.async_step_add_lights())["menu_options"])
            result = await flow.async_step_cloud_id({"device_id": "device_three"})
            self.assertEqual(result["step_id"], "beacon")
            self.assertIn("confirmed_p2", result["data_schema"]({}))
            fields = {str(field) for field in result["data_schema"].schema}
            self.assertFalse({"local_key", "beacon_key"} & fields)
            stored = next((Path(self.temp.name) / ".storage").glob("xlights_beacon.drafts.*"))
            draft = next(iter(json.loads(stored.read_text())["data"].values()))
            self.assertNotIn("local_key", draft)
            self.assertNotIn("beacon_key", draft)
            self.assertNotIn("node_id", draft)
            resumed = self.flow()
            await resumed.async_step_init()
            form = await resumed.async_step_continue_drafts()
            rejected = await resumed.async_step_beacon(form["data_schema"]({}))
            self.assertEqual(rejected["errors"], {"confirmed_p2": "confirm_p2"})
        self.assertEqual(lookups, ["device_three", "device_three"])
        self.assertEqual(self.requests, [])

    async def test_forbidden_device_id_allows_a_manual_draft_without_more_vendor_calls(self):
        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, "tuya_cloud": {
            "region": "us", "access_id": "fixture", "access_secret": "fixture", "uid": "fixture",
        }})
        with (patch.object(self.config_flow.TuyaCloud, "device", side_effect=self.config_flow.CloudError) as lookup,
              patch.object(self.config_flow.TuyaCloud, "devices", side_effect=AssertionError("unexpected listing"))):
            flow = self.flow()
            await flow.async_step_init()
            menu = await flow.async_step_cloud_id({"device_id": "device_three"})
            self.assertIn("cloud_id_manual", menu["menu_options"])
            self.assertFalse(flow.queue)
            await flow.async_step_cloud_id_manual()
            resumed = self.flow()
            await resumed.async_step_init()
            await resumed.async_step_continue_drafts()
            result = await resumed.async_step_beacon()
            data = {"node_id": "002A", "local_key": "a1b2c3d4e5f6g7h8", "beacon_key": "aa" * 16,
                    "confirmed_p2": True}
            result = await resumed.async_step_beacon(result["data_schema"](data))
            self.assertEqual(result["step_id"], "identify")
            self.assertEqual(lookup.await_count, 1)

    async def test_device_id_lookup_refuses_a_non_lighting_category(self):
        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, "tuya_cloud": {
            "region": "us", "access_id": "fixture", "access_secret": "fixture", "uid": "fixture",
        }})
        with patch.object(self.config_flow.TuyaCloud, "device", return_value={
            "id": "outlet", "name": "Outlet", "category": "cz", "product_id": "unknown",
        }):
            flow = self.flow()
            await flow.async_step_init()
            result = await flow.async_step_cloud_id({"device_id": "outlet"})
            self.assertEqual(result["errors"], {"device_id": "tuya_not_light"})
            self.assertFalse(flow.queue)

    async def test_blank_initial_token_can_authorize_only_the_known_loopback_origin(self):
        flow = self.config_flow.XlightsBeaconConfigFlow()
        flow.hass, flow.handler, flow.flow_id = self.hass, "xlights_beacon", "connection-test"
        flow.context = {"source": "user"}
        mqtt = ConfigEntry(domain="mqtt", title="MQTT", source="user", version=1, minor_version=1,
                           unique_id=None, discovery_keys=MappingProxyType({}), options={}, subentries_data=None, data={})
        self.hass.config_entries._entries[mqtt.entry_id] = mqtt
        origin = self.entry.data["bridge_url"]
        fields = {"universe": 1, "controller_host": "test.local", "bridge_url": origin + "/"}

        async def local_app_token(_hass, url):
            if url == origin:
                return "abcdefghijklmnopqrstuvwx"
            self.fail(f"The flow tried to look up a bridge token for {url}")

        with (patch.object(self.config_flow, "async_local_app_token", local_app_token),
              patch.object(self.config_flow.loader, "async_get_integration", return_value=True)):
            result = await flow._connection("user", fields)
            self.assertEqual(result["type"], "create_entry")
            self.assertEqual(result["title"], "xLights for Tuya Beacon and Wi-Fi Lights")
            self.assertEqual(result["data"]["bridge_url"], origin)
            for different in ("http://bridge.example:8099", "https://127.0.0.1:8099"):
                result = await flow._connection("user", {**fields, "bridge_url": different})
                self.assertEqual(result["errors"], {"bridge_token": "invalid_auth"})
            result = await flow._connection("reconfigure", {**fields, "bridge_url": "http://127.0.0.1:80"}, self.entry)
            self.assertEqual(result["errors"], {"bridge_token": "invalid_auth"})
