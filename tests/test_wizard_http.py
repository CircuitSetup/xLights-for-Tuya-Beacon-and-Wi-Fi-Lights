import asyncio
import importlib.util
import sys
import unittest
from pathlib import Path


if importlib.util.find_spec("aiohttp") is None:
    raise unittest.SkipTest("aiohttp is provided by Home Assistant")

from aiohttp import ClientSession, web

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "homeassistant"
                       / "custom_components" / "xlights_beacon"))

from client import BridgeClient, BridgeError, bridge_origin
from cloud import TuyaCloud, bluetooth_light, request_headers


class WizardClientTests(unittest.IsolatedAsyncioTestCase):
    async def _server(self, app):
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        return f"http://127.0.0.1:{runner.addresses[0][1]}"

    async def test_write_keeps_revision_and_sanitizes_error_body(self):
        app = web.Application()

        async def post(request):
            if request.headers.get("Authorization") != "Bearer local-test-token":
                return web.json_response({}, status=401)
            data = await request.json()
            if data != {"op": "upsert", "revision": 4, "lamp": {"id": "lamp"}}:
                return web.json_response({}, status=400)
            return web.json_response({"error": "operator-secret"}, status=409)

        app.router.add_post("/v1/inventory", post)
        base_url = await self._server(app)
        async with ClientSession() as session:
            client = BridgeClient(session, base_url, "local-test-token")
            with self.assertRaisesRegex(BridgeError, "^conflict$"):
                await client.change(4, "upsert", lamp={"id": "lamp"})

    async def test_redirect_does_not_forward_bearer(self):
        app = web.Application()
        reached = asyncio.Event()

        async def redirect(_request):
            raise web.HTTPFound("/redirected")

        async def destination(_request):
            reached.set()
            return web.json_response({"revision": 0, "lamps": [], "reservations": [], "groups": []})

        app.router.add_get("/v1/inventory", redirect)
        app.router.add_get("/redirected", destination)
        base_url = await self._server(app)
        async with ClientSession() as session:
            client = BridgeClient(session, base_url, "test")
            with self.assertRaises(BridgeError):
                await client.inventory()
        self.assertFalse(reached.is_set())

    def test_bridge_address_only_accepts_http_origins(self):
        self.assertEqual(bridge_origin("http://[::1]:8890/"), "http://[::1]:8890")
        for value in ("http://user:pass@host", "http://host/gateway", "http://host/?key=x", "file:///etc"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                bridge_origin(value)

    def test_cloud_signature_matches_independently_calculated_token_digest(self):
        headers = request_headers("client", "example-secret", "/v1.0/token?grant_type=1",
                                  "1588925778000", "nonce")
        self.assertEqual(headers["sign"], "D8F1F22C3FC4634C447CA2DB7C8B9B09D584B9E51B4D5293B7330251C89DD74E")

    async def test_device_listing_checks_unknown_light_protocols_in_authorized_batches(self):
        unclassified = [f"lamp_{i}" for i in range(22)]
        batches = []
        app = web.Application()

        async def fake_tuya(request):
            if request.path == "/v1.0/token":
                result = {"access_token": "vendor-token"}
            elif request.path == "/v1.2/iot-03/devices":
                self.assertEqual(request.query["source_id"], "linked-user")
                result = {"list": [
                    *({"id": device, "category": "dj"} for device in unclassified),
                    {"id": "sensor", "category": "wsdcg"},
                    {"id": "sunset", "category": "dj", "product_id": "zfakffqr"},
                    {"id": "inline", "category": "dd", "protocol": "Bluetooth"},
                ]}
            elif request.path == "/v1.0/iot-03/devices/protocol":
                ids = request.query["device_ids"]
                expected = request_headers("test", "test", f"{request.path}?device_ids={ids}",
                                           request.headers["t"], request.headers["nonce"], "vendor-token")
                self.assertEqual(request.headers["sign"], expected["sign"])
                batches.append(ids.split(","))
                if len(batches) == 2:
                    return web.json_response({"success": False})
                result = [{"id": "lamp_0", "protocol": "Bluetooth mesh"},
                          {"id": "lamp_1", "protocol": "Wi-Fi"},
                          {"id": "lamp_20", "protocol": "Bluetooth"}]
            else:
                raise web.HTTPNotFound
            return web.json_response({"success": True, "result": result})

        app.router.add_get("/{path:.*}", fake_tuya)
        endpoint = await self._server(app)
        async with ClientSession() as session:
            cloud = TuyaCloud(session, {"region": "us", "access_id": "test", "access_secret": "test",
                                        "uid": "linked-user"})
            cloud.endpoint = endpoint
            devices = {device["id"]: device for device in await cloud.devices()}
        self.assertEqual(batches, [unclassified[:20], unclassified[20:]])
        self.assertEqual(devices["lamp_0"]["protocol"], "Bluetooth mesh")
        self.assertEqual(devices["lamp_1"]["protocol"], "Wi-Fi")
        self.assertEqual(devices["inline"]["protocol"], "Bluetooth")
        self.assertNotIn("protocol", devices["lamp_20"])
        self.assertNotIn("sensor", devices)

    async def test_cloud_list_includes_lights_found_only_in_the_linked_user_inventory(self):
        existing = {"id": "existing", "name": "Original", "category": "dj", "product_id": "zwc6h0ut"}
        added = {"id": "new", "name": "PathLight5", "category": "dj", "product_id": "zwc6h0ut"}
        wifi = {"id": "wifi", "category": "dj", "protocol": "Wi-Fi"}
        pages = []

        async def fake_tuya(request):
            if request.path == "/v1.0/token":
                result = {"access_token": "vendor-token"}
            elif request.path == "/v1.2/iot-03/devices":
                result = {"list": [existing]}
            elif request.path == "/v1.0/users/linked-user/devices":
                page = request.query["page_no"]
                self.assertEqual(request.query["page_size"], "100")
                pages.append(page)
                if page == "1":
                    result = [{**existing, "name": "Alternate", "node_id": 42, "protocol": "Bluetooth"}, wifi]
                    result.extend({"id": f"sensor_{i}", "category": "wsdcg"} for i in range(98))
                else:
                    result = [added]
            else:
                raise web.HTTPNotFound
            return web.json_response({"success": True, "result": result})

        app = web.Application()
        app.router.add_get("/{path:.*}", fake_tuya)
        endpoint = await self._server(app)
        async with ClientSession() as session:
            cloud = TuyaCloud(session, {"region": "us", "access_id": "test", "access_secret": "test",
                                        "uid": "linked-user"})
            cloud.endpoint = endpoint
            rows = await cloud.devices()
            devices = {device["id"]: device["name"] for device in rows if bluetooth_light(device)}

        self.assertEqual(devices, {"existing": "Original", "new": "PathLight5"})
        self.assertEqual(next(row for row in rows if row["id"] == "existing").get("node_id"), 42)
        self.assertEqual(pages, ["1", "2"])

    async def test_authorized_group_lookup_gets_exact_device_membership_and_keys(self):
        app = web.Application()

        async def fake_tuya(request):
            if request.path == "/v1.0/token" and request.query == {"grant_type": "1"}:
                return web.json_response({"success": True, "result": {"access_token": "vendor-token"}})
            if request.headers.get("access_token") != "vendor-token":
                return web.json_response({"success": False}, status=401)
            if request.path == "/v1.0/users/linked-user/device-groups":
                result = [{"id": 42, "name": "Path lights"}, {"id": 43, "name": "Wi-Fi group"}]
            elif request.path == "/v2.0/cloud/thing/group/43":
                result = {"id": 43, "group_type": 0}
            elif request.path == "/v2.0/cloud/thing/group/42":
                result = {"id": "42", "group_type": 3, "name": "Path lights", "local_key": "secret-local-key",
                          "group_key": "0123456789abcdef0123456789abcdef"}
            elif request.path == "/v2.0/cloud/thing/group/42/devices" and request.query["page_size"] == "100":
                result = {"count": 2, "data_list": [{"dev_id": {"1": "a", "2": "b"}[request.query["page_no"]],
                                                     "status": True}]}
            else:
                raise web.HTTPNotFound
            return web.json_response({"success": True, "result": result})

        app.router.add_get("/{path:.*}", fake_tuya)
        endpoint = await self._server(app)
        async with ClientSession() as session:
            cloud = TuyaCloud(session, {"region": "us", "access_id": "test", "access_secret": "test",
                                        "uid": "linked-user"})
            cloud.endpoint = endpoint
            self.assertEqual(await cloud.groups(), {"42": {"name": "Path lights", "members": ["a", "b"],
                                                            "local_key": "secret-local-key",
                                                            "beacon_key": "0123456789abcdef0123456789abcdef"}})
