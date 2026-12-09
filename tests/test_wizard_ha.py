import importlib.util
import json
import shutil
import sys
import tempfile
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

    async def test_group_with_removed_member_can_be_repaired_but_cannot_start_a_pilot(self):
        self.snapshot["lamps"] = [{"id": "a", "name": "A", "transport": "beacon", "mapped": False, "node_id": 42},
                                  {"id": "b", "name": "B", "transport": "beacon", "mapped": False, "node_id": 43}]
        self.snapshot["groups"] = [{"id": "legacy", "address": "FF01", "tuya_id": "42",
                                    "members": ["a", "missing"], "verified": []}]
        flow = self.flow()
        await flow.async_step_init()
        self.assertNotIn("pilot_group", (await flow.async_step_groups())["menu_options"])
        result = await flow.async_step_select_group({"id": "legacy"})
        self.assertEqual(result["data_schema"]({})["members"], ["a"])
        self.assertEqual({key: result["data_schema"]({})[key] for key in ("id", "address", "tuya_id")},
                         {"id": "legacy", "address": "FF01", "tuya_id": "42"})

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

    async def test_configure_uses_home_assistant_options_flow_manager(self):
        integration = Path(__file__).resolve().parents[1] / "homeassistant" / "custom_components" / "xlights_beacon"
        await self.hass.async_add_executor_job(shutil.copytree, integration,
                                               Path(self.temp.name) / "custom_components" / "xlights_beacon")
        loader.async_setup(self.hass)
        self.hass.config.skip_pip = True
        self.hass.config.components.add("mqtt")
        manager = self.hass.config_entries.options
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
