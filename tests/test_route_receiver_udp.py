"""Fixture-free UDP smoke test against Breina v1.0.0-BETA.14 in Home Assistant.

Run with this repository and the pinned Breina checkout mounted read-only in the
official Home Assistant image, with BREINA_DMX_SOURCE set to the checkout path:
  python -m unittest discover -s tests -p test_route_receiver_udp.py -v
"""

import asyncio
import json
import logging
import os
import socket
import statistics
import sys
import tempfile
import unittest
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, patch


@unittest.skipUnless(os.environ.get("BREINA_DMX_SOURCE"), "requires the pinned Breina checkout and Home Assistant")
class ReceiverUdpTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_fixture_level_changes_blackout_and_source_timeout(self):
        asyncio.get_running_loop().set_debug(False)
        repo = Path(__file__).resolve().parents[1]
        breina = Path(os.environ["BREINA_DMX_SOURCE"])
        self.assertEqual(json.loads((breina / "custom_components/dmx/manifest.json").read_text())["version"],
                         "v1.0.0-BETA.14")
        sys.path.insert(0, str(breina))
        import custom_components
        if str(breina / "custom_components") not in custom_components.__path__:
            custom_components.__path__.append(str(breina / "custom_components"))
        custom_components.__path__.append(str(repo / "homeassistant/custom_components"))
        from custom_components.dmx.server.sacn_packet import SACN_PORT, SacnOptions, SacnPacket
        from custom_components.xlights_beacon import FrameRouter, LEGACY_DATA
        from custom_components.xlights_beacon.receiver import RuntimeReceiver
        from homeassistant.config_entries import ConfigEntries, ConfigEntry
        from homeassistant.core import HomeAssistant
        from homeassistant.helpers import device_registry as dr, entity_registry as er

        with tempfile.TemporaryDirectory() as config_dir:
            hass = HomeAssistant(config_dir)
            hass.config_entries = ConfigEntries(hass, {})
            await hass.config_entries.async_initialize()
            dr.async_setup(hass)
            await dr.async_load(hass, load_empty=True)
            await er.async_load(hass, load_empty=True)
            hass.data[LEGACY_DATA] = {"routes": [], "lamps": {}, "universe": 1}
            router = FrameRouter(hass, None)
            entry = ConfigEntry(domain="xlights_beacon", title="UDP test", source="user", version=1, minor_version=1,
                                unique_id=None, discovery_keys=MappingProxyType({}), options={}, subentries_data=None,
                                data={"universe": 1})
            hass.config_entries._entries[entry.entry_id] = entry
            router.entry = entry
            router.receiver = RuntimeReceiver(hass, entry)
            router.client = SimpleNamespace(inventory=AsyncMock(return_value={"managed": True, "revision": 1, "lamps": [
                {"id": "pixel", "name": "Pixel", "transport": "beacon", "universe": 1, "start_channel": 510},
                {"id": "member", "name": "Group-only pixel", "transport": "beacon", "mapped": False},
            ], "groups": [{"id": "pair", "members": ["pixel", "member"], "universe": 1, "start_channel": 500,
                            "verified": ["blackout", "rgb"]}]}))
            offered = asyncio.Queue()

            async def publish(_hass, topic, payload, *, qos, retain):
                self.assertEqual((topic, qos, retain), ("tuya_beacon/xlights/frame", 0, False))
                frame = json.loads(payload)
                self.assertEqual(frame["revision"], 1)
                offered.put_nowait((hass.loop.time(), frame["pixels"]))

            async def wait_pixels(expected, timeout=4):
                async with asyncio.timeout(timeout):
                    while True:
                        sent_at, actual = await offered.get()
                        if actual == expected:
                            return sent_at

            with (
                patch("custom_components.xlights_beacon.mqtt.async_subscribe", new=AsyncMock(return_value=lambda: None)),
                patch("custom_components.xlights_beacon.mqtt.async_subscribe_connection_status", return_value=lambda: None),
                patch("custom_components.xlights_beacon.mqtt.async_publish", new=publish),
                patch("custom_components.xlights_beacon.mqtt.is_connected", return_value=False),
            ):
                with self.assertLogs("custom_components", level=logging.DEBUG) as boot_messages:
                    await router.refresh_inventory()
                self.assertIn(1, router.universes, "\n".join(boot_messages.output))
                self.assertEqual(router.receiver.owned.sacn_receiver.subscribed_universes, {1})
                await router.start(hass)
                async def stop():
                    with patch("custom_components.xlights_beacon.mqtt.is_connected", return_value=False):
                        await router.stop(None)

                self.addAsyncCleanup(stop)
                router.status(SimpleNamespace(payload=json.dumps({"session": "mqtt-test", "lamps": ["pixel", "member"],
                                                                  "managed": True, "revision": 1})))
                cid = bytes(range(16))
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                    def send(sequence, green, group_red=0):
                        levels = bytearray(513)
                        levels[500], levels[511] = group_red, green
                        packet = SacnPacket(source_name="Loopback sender", priority=100, universe=1,
                                            sequence_number=sequence, options=SacnOptions(), cid=cid,
                                            dmx_data=levels)
                        started = hass.loop.time()
                        sender.sendto(packet.serialize(), ("127.0.0.1", SACN_PORT))
                        return started

                    # Initial zero carries a source even without a changed channel value.
                    with self.assertLogs("custom_components.dmx", level=logging.DEBUG) as receiving_log:
                        sequence = 1
                        async with asyncio.timeout(3):
                            while not router.show_active():
                                send(sequence, 0)
                                sequence += 1
                                await asyncio.sleep(0.05)
                        try:
                            await wait_pixels({"pixel": [0, 0, 0], "member": [0, 0, 0]}, timeout=0.5)
                        except TimeoutError:
                            self.fail("No routed black frame. " + repr(router.publisher.wanted) + "\n" +
                                      "\n".join(receiving_log.output[-4:]))
                    self.assertTrue(router.show_active())
                    samples = []
                    for sequence, green in enumerate(range(11, 31), start=sequence):
                        started = send(sequence, green)
                        received = await wait_pixels({"pixel": [0, green, 0], "member": [0, 0, 0]})
                        samples.append(1000 * (received - started))
                        await asyncio.sleep(0.025)
                    send(sequence + 1, 30, group_red=128)
                    await wait_pixels({"pixel": [128, 0, 0], "member": [128, 0, 0]})
                    send(sequence + 2, 30)
                    await wait_pixels({"pixel": [0, 30, 0], "member": [0, 0, 0]})
                    black_sent = send(sequence + 3, 0)
                    await wait_pixels({"pixel": [0, 0, 0], "member": [0, 0, 0]})
                # The sender socket closes without a termination packet. Expiry releases the
                # pixel and never fabricates a new blackout.
                lost_at = await wait_pixels({})
                self.assertFalse(router.show_active())
                print(f"UDP to MQTT offer, 20 one-channel changes: median {statistics.median(samples):.1f} ms, "
                      f"maximum {max(samples):.1f} ms. Source loss released in {lost_at - black_sent:.2f} s.")
                sender = router.receiver.owned.sacn_server
                with patch.object(sender, "terminate_universe", wraps=sender.terminate_universe) as terminate:
                    await router.stop(None)
                terminate.assert_not_called()
