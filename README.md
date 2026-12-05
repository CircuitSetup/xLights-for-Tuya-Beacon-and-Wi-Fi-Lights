# Tuya Beacon P2 in Home Assistant with xLights Support

[![Add the CircuitSetup repository to the Home Assistant app store](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2FCircuitSetup%2FxLights-for-Tuya-Beacon-and-Wi-Fi-Lights)

Install the Multi-Lamp Bridge and Beacon MQTT apps from the app store, then follow the
[guided setup](#guided-setup-for-home-assistant-os) for the xLights integration.

The xLights integration also lets you use [existing Home Assistant color lights](#use-existing-home-assistant-color-lights)
as RGB pixels in xLights over E1.31 (sACN). Home Assistant controls each light through
its existing integration.

Local Bluetooth control of cheap Tuya "Beacon" RGB+CCT bulbs (sold as *RGBCCT 8002*, product id
`fr2ztrki`) from Home Assistant, without the Tuya cloud and without a Tuya gateway.

**Credits.** FinnGrndl wrote the original P2 Bluetooth bridge, protocol implementation and Linux
advertising driver. [FinnGrndl’s SunsetLampHATuyaBridge](https://github.com/FinnGrndl/SunsetLampHATuyaBridge)

lasercat12 adapted the bridge for multiple bulbs and added MQTT discovery, lamp schedules and
protocol notes. CircuitSetup’s fork adds guided enrollment, xLights routing and group cues.
[lasercat12’s multi-lamp project](https://github.com/lasercat12/tuya-beacon-p2-lamps-homeassistant)

| Folder | What it is |
|---|---|
| `bridge-patch/` | standalone multi-lamp bridge: raw datapoints, several lamps, per-lamp source ID and sequence counter, repeat-send |
| `mqtt/` | small MQTT service: Home Assistant discovery for each lamp (colour, colour temperature, brightness, 16 effects, effect speed, off timer, stay-off-after-power-loss) |
| `homeassistant/lamp-schedule/` | alarm-clock style schedule: three schedules per lamp, weekdays, dates, date ranges, multi-day spans, fade-in, skip-next |
| `tools/` | decoders for `btmon` captures - what the vendor app sent and what the bridge really transmitted |
| `docs/protocol-notes.md` | frame layout, datapoint table, scene data, and the sequence-number pitfalls |

## How it fits together

```mermaid
flowchart TD
    XL["xLights on your computer"]

    subgraph HA["Home Assistant host"]
        RX["DMX: Art-Net & sACN<br/>E1.31 receiver"]
        Router["xLights for Tuya Beacon<br/>and Wi-Fi Lights<br/>RGB channel map"]
        Light["Existing HA light<br/>integration"]
        BeaconApps["Tuya Beacon P2 MQTT<br/>Tuya Beacon P2 Multi-Lamp Bridge"]

        RX --> Router
        Router --> Light
        Router --> BeaconApps
    end

    XL -->|"LAN · E1.31 unicast<br/>sACN on UDP 5568"| RX
    Light -->|"LAN<br/>LocalTuya"| WiFi["Wi-Fi color light"]
    Light -->|"Bluetooth LE<br/>Hue BLE"| Hue["Philips Hue light"]
    BeaconApps -->|Bluetooth LE| Beacon["Tuya Beacon P2 bulb"]
```

**DMX: Art-Net & sACN** receives E1.31 packets from xLights and supplies the
channel levels to **xLights for Tuya Beacon and Wi-Fi Lights**.

The setup wizard saves each light's universe and first RGB channel in the
bridge inventory through its local HTTP API. The xLights integration reads
that same inventory to route cues to both Tuya Beacon bulbs and existing Home
Assistant lights.

**Tuya Beacon P2 MQTT** also creates the Home Assistant light entities for
Tuya Beacon bulbs. Their reported state is based on commands sent to the bulbs.

## Setup

### Guided setup for Home Assistant OS

The setup wizard works with Bridge **0.5.2**, Beacon MQTT **1.4.1**, and the
**xLights for Tuya Beacon and Wi-Fi Lights** integration **1.1.4**. The two apps share one inventory.
Adding a light takes effect while the apps and Home Assistant are running.
Under **Settings → Devices & services → xLights for Tuya Beacon and Wi-Fi Lights**, each enrolled
bulb shows its universe and RGB channels. Open a bulb and choose **Visit**
to reach its original light controls once Home Assistant has discovered them.

**Before you start**

- Use Home Assistant OS on an x86-64 or 64-bit ARM host and install the Terminal & SSH app
  to run the installer. [HA OS installation](https://www.home-assistant.io/installation/) ·
  [Terminal & SSH](https://my.home-assistant.io/redirect/supervisor_addon/?addon=core_ssh)
- For Bluetooth bulbs, use a Tuya **P2 Beacon** bulb and a Bluetooth adapter attached to the HA host
  that supports LE advertising. For a VM, pass the adapter through to the guest. The bridge sends
  through the host adapter. [Home Assistant Bluetooth hardware guide](https://www.home-assistant.io/integrations/bluetooth/)
- Pair the bulb in Tuya Smart or Smart Life for guided enrollment. If you already know the bulb's
  local key, node address and mesh's Beacon key, you can enter them manually.
  [Tuya app setup](https://www.tuya.com/industry-details/guide-to-setup-smart-life-app-devices-and-automation) ·
  [FinnGrndl’s local key guide](https://github.com/FinnGrndl/SunsetLampHATuyaBridge/blob/c8fff89e57ea54d77cfaf5f3c7939848c65570b9/docs/LOCAL_KEY.md)
- Start an MQTT broker and connect Home Assistant’s MQTT integration to it. The official Mosquitto app
  works for a new installation. [Mosquitto broker](https://my.home-assistant.io/redirect/supervisor_addon/?addon=core_mosquitto) ·
  [MQTT integration setup](https://www.home-assistant.io/integrations/mqtt/)
- For sequenced playback, install xLights on a computer that can reach HA’s LAN address over
  UDP port 5568. [Download xLights](https://xlights.org/releases/)

**Install and enroll**

1. Open Terminal & SSH on HA. From the root of the CircuitSetup checkout for the version
   you are installing, run `sh tools/install-ha.sh`. The script stages both local apps and
   the HA integration. It also installs Breina’s pinned DMX receiver if it is missing.
   [Fork source](https://github.com/CircuitSetup/tuya-beacon-p2-lamps-homeassistant) ·
   [Breina’s Art-Net & sACN receiver](https://github.com/Breina/ha-artnet-led)

   Run `ha store reload`. In **Settings →
   Apps**, install or update **Tuya Beacon P2 Multi-Lamp Bridge** first and
   **Tuya Beacon P2 MQTT** second. If you installed both apps through this
   fork's app repository, use `sh tools/install-ha.sh --integration-only`.
   On an existing local installation, update the existing app tiles to keep their data.
2. On a new installation, choose a private bridge API token of at least 24
   characters and enter the same token in both apps. The bridge binds to the HA
   host's loopback interface. Start both apps.
   The MQTT app uses the broker service advertised by Supervisor, or accepts a
   broker host and login in its configuration. Existing installs keep their login.
3. Run `ha core check` and restart HA Core. Under **Settings → Devices & services
   → Add integration**, search for **xLights for Tuya Beacon and Wi-Fi Lights**. Use
   `http://127.0.0.1:8099` for the local bridge. For a local app installed by
   the script, leave the token blank to reuse the app's token. For other
   installations, enter the bridge token.
   The xLights controller address is **HA's LAN address**. The default universe is 1.
   On a fresh installation the integration opens its own fixture-free receiver
   using Breina's code. With an existing Breina sACN entry it shares that receiver
   and its configured universes.
4. Open **Configure**. On an upgrade, review the proposed migration and confirm
   the existing lamps and occupied channels before making changes. This keeps
   the existing MQTT entity IDs and bridge counters. Wi-Fi slots already driven
   by a legacy automation are reserved during the import.
5. Choose **Add lights**. For a light that already works in Home Assistant,
   [map its existing light entity](#use-existing-home-assistant-color-lights).
   To enroll a Beacon P2 bulb, enter its pairing details manually or link a Tuya
   developer project and select bulbs.

   If LocalTuya already has a linked project, select it to reuse that connection.
   For a new cloud project, select the data center for the app account and link the
   account using the app’s QR scanner. This step is optional for manual enrollment.
   [Tuya developer project and app-account linking guide](https://developer.tuya.com/en/docs/iot/Platform_Configuration_smarthome?id=Kamcgamwoevrx)

   If the picker omits a paired bulb, choose **Find Tuya bulb by device ID**
   and enter its Virtual ID from **Device Information** in Tuya Smart.
   If the node address is missing, follow the timed discovery prompt, switch
   only that bulb off and on in Tuya Smart near the adapter, then check the result.
   A candidate address must pass the visible **Identify** test before saving.
   The wizard opens a short discovery session on that adapter; manual node
   entry is also available. A new mesh needs its owner-provisioned 16-byte
   Beacon key once when the provider cannot supply it. A migrated bridge can
   reuse the existing mesh key. Each bulb still needs its own Tuya local key.
6. Accept a free three-channel RGB block or choose a different one. The
   **xLights channel map** shows the controller and assignments to copy into xLights.
   Configure an E1.31 unicast controller there and give each light an RGB pixel.
   [xLights Ethernet controller setup](https://manual.xlights.org/xlights/chapters/chapter-four-set-up/lighting-networks/ethernet-controller)

During migration, continue to use the legacy automation's router ownership
check if it already controls these bulbs. Claiming the same Wi-Fi light in
two independent automations can send duplicate cues. To move a reserved Wi-Fi
light, release its old reservation and assign the same three channels after
confirming the existing automation honors the router's ownership check.

Native groups are optional. Use **Configure → Groups**, select the exact
member lamps, and verify blackout and color individually on the physical
lights. Only confirmed operations use group sends. Tuya cloud access is for
setup; channel routing, MQTT and Bluetooth playback are local.

**Rolling back a local upgrade.** Stop xLights output, disable the xLights integration entry, and stop the MQTT app before stopping the bridge. Stage
the previous Bridge 0.4.0, MQTT 1.3.0 **and** frame component from the previous
checkout under the same local slugs; rebuild both local apps and restart Core.
Keep the existing app data volumes and the original YAML mappings. A local
rebuild uses the staged source; verify the versions before restarting Bridge
first and MQTT second. Imported lamp and group counters continue in the
existing state file. Restoring a stale counter can make a bulb ignore cues.
The previous release operates the original mapped bulbs. Lights added only
through the new wizard remain in its private inventory for a later upgrade.

### Use existing Home Assistant color lights

1. Confirm you can change the light's color in Home Assistant through its existing
   integration. The picker accepts registered, enabled `light` entities that report
   an `hs`, `xy`, `rgb`, `rgbw`, or `rgbww` color mode.
2. In **xLights for Tuya Beacon and Wi-Fi Lights**, open **Configure → Add lights →
   Map an existing Home Assistant light**. Select the light, its sACN universe,
   and the first of three consecutive RGB channels.
3. In xLights, use an E1.31 unicast controller pointing to Home Assistant's LAN
   address. Create one single-node RGB model per light and match its universe
   and start channel to the **xLights channel map**.
   [xLights start-channel setup](https://manual.xlights.org/xlights/chapters/chapter-four-tabs/models/model-attribute/changing-start-chanel)

Home Assistant sends RGB color, brightness, and blackout through the light's own
integration. This route was tested with Philips Hue BLE lights over E1.31 and also
supports color-capable Wi-Fi lights such as Tuya MR16 bulbs paired through
[LocalTuya](https://github.com/rospogrigio/localtuya).

Test cue timing with your lights before using fast effects.

### Legacy manual installation

1. This older setup uses FinnGrndl’s 0.3.2 bridge on a Linux host with Bluetooth. Follow its
   instructions to obtain the lamp's Local Key and train the Beacon key by switching the lamp off and on
   in the vendor app. [Original bridge and training instructions](https://github.com/FinnGrndl/SunsetLampHATuyaBridge/tree/c8fff89e57ea54d77cfaf5f3c7939848c65570b9#installation)
2. With the bridge stopped, copy the Python files from `bridge-patch/tuya_beacon_bridge/` into its installed
   `tuya_beacon_bridge/` package. Also copy `management.py` to `http_api.py` in that package for the
   original launcher. Copy `bridge-patch/LICENSE-upstream` alongside the package and restart the bridge.
3. Further lamps: copy `bridge-patch/targets.example.json` to `/data/targets.json` and add one entry per
   lamp with its node ID, its Local Key and **its own `source_id`** (any unused 16-bit value, e.g. `7FFD`,
   `7FFC`, ...). To find a node ID, record `btmon` while the vendor app toggles that lamp and run
   `tools/analyze_capture.py` - the destination of the phone's frame is the node ID.
4. Copy `mqtt/mqtt.example.json` to `/data/mqtt.json`, fill in your broker, then build and run `mqtt/`:
   ```bash
   docker build -t tuya-beacon-mqtt mqtt/
   docker run -d --name tuya-beacon-mqtt --network host --restart unless-stopped -v /path/to/data:/data tuya-beacon-mqtt
   ```
   The lamps appear in Home Assistant through MQTT discovery.
5. Optional schedule: edit `LAMPS` in `homeassistant/lamp-schedule/gen.py`, run it, then copy
   `lamps_schedule.yaml` into your `packages/` folder and `lamp_schedule.jinja` into `custom_templates/`.
   `dashboard_view.json` is a ready sections view to paste into a dashboard (raw configuration editor).

## Things worth knowing before you start

- **One source ID and one counter per lamp.** Sharing them makes lamps go deaf in turns - see the notes.
- **Never jump the sequence counter far ahead.** The lamp ignores frames that are too far in the future.
- **Range is short** with a 0 dBm on-board radio. Test with the lamp next to the host first.
- The lamp turns itself on after a power cut unless DP 34 is set (exposed as a switch).
- The MQTT worker gives waiting lamps a turn in arrival order and keeps each lamp's newest desired
  color. Brightness-only cues preserve the selected mode. HA receives state after the bridge finishes
  transmitting. The service restores that state from `/data/mqtt-transmitted.json` after restarting.
- Equivalent encoded colors within five seconds share one transmission. To retry immediately after
  power-cycling a bulb, publish your normal JSON light cue with `"force": true` on its `/set` topic.
- The bridge option `repeat_count` accepts integers 1–5 and defaults to 2. With the packaged
  `transmit_seconds: 0.35`, one RGB cue uses about 0.70 seconds of adapter time by default.
  The status endpoint exposes the configured repeat count and completed advertising windows
  since startup. These count local transmissions. Bulb reception requires separate observation.

### Updating the existing HA local add-ons

For installations with the local add-ons `tuya_beacon_p2_lamps` and `tuya_beacon_p2_mqtt`, run
`sh tools/stage-ha-addons.sh` from a checkout in HA Terminal. It detects `/local_apps` on current HA
and `/addons` on older installations. Reload the add-on store with
`ha store reload`, then update the bridge followed by MQTT. The overlay updates the service
modules and their manifests, preserving the installed startup wrappers, add-on identities and data.
The Bluetooth add-on's Configuration tab exposes **repeat_count**. Existing pairings continue to
use their saved per-lamp counters.

### Beacon Mesh relay

Tuya documents multi-hop relaying for standard-power Beacon Mesh devices. Firmware determines which
features a product implements.

Bridge 0.4.0 and MQTT 1.3.0 can send a shared blackout or RGB cue to a provisioned group.
Independently colored pixels keep their individual targets.
[Tuya Beacon Mesh capabilities](https://developer.tuya.com/en/docs/iot-device-dev/bluetooth_software_map_beacon?id=Kc6i3c6r69ann)

### Legacy xLights setup with YAML

For new installations, follow the [guided setup for Home Assistant OS](#guided-setup-for-home-assistant-os).
The steps below apply to installations that still use a YAML mapping and a cue automation.

MQTT 1.2.0 can take one RGB snapshot from the locally merged sACN universe. The adapter sends the
first waiting bulb immediately and takes one turn per changed bulb. New cues replace a bulb's queued
color. The output uses the existing bridge, pairing and repeat setting. Unicast takes one
transmission per changed pixel at repeat count 1. A verified group can take one for all its members.

1. Stage MQTT with `sh tools/stage-ha-addons.sh --mqtt-only`, reload the HA add-on store, and update
   the MQTT add-on. Copy `homeassistant/custom_components/xlights_beacon` into
   `/config/custom_components/`. The component reads the merged input of
   [Breina DMX v1.0.0-BETA.14](https://github.com/Breina/ha-artnet-led/tree/v1.0.0-BETA.14).
2. In the existing fixture-to-light mapping, give each Bluetooth row its MQTT lamp ID and the first
   channel of its RGB pixel. Channel numbers start at 1. Wi-Fi rows only need their original fields.

   ```yaml
   - trigger: state
     entity_id: [light.xlights_pathlight1, light.pathlight1_beacon]
     variables: {interval_ms: 800, beacon_id: pathlight1, start_channel: 1}
   ```

3. Add a Toggle helper named `input_boolean.xlights_beacon_frames`. Point the component at the
   same mapping in `configuration.yaml`.

   ```yaml
   xlights_beacon:
     universe: 1
     enable_entity: input_boolean.xlights_beacon_frames
     routes: !include xlights_tuya_bulbs.yaml
   ```

4. In the existing cue automation and immediately before each legacy worker sends a light command,
   include this condition. Here `bulb` is the destination light entity ID from the mapping.

   ```yaml
   - condition: template
     value_template: "{{ bulb not in (state_attr('xlights_beacon.router', 'entities') or []) }}"
   ```

5. Check configuration, restart Home Assistant, then turn the helper on. The
   `entities` attribute of `xlights_beacon.router` lists the lights using frames. Turn the helper
   off to return them to their original workers. Restart HA after changing the mapping.

The frame output requires an active sACN source on all three channels of each pixel. A genuine
black pixel turns the bulb off. When a source disappears, the service drops that pixel's pending
cue and the bulb holds its last transmitted state. The frame topic is non-retained. After a restart
the service requests the current live frame. Regular HA light controls remain available.

#### Native Bluetooth groups

Keep one pixel per bulb in xLights. Create the desired groups in Tuya Smart, for example all eight,
odds, evens, first four and last four. Group membership stays fixed during the show. When a frame
arrives, the worker finds the smallest set of sends covering its changed pixels. Every member of a
selected group must have the same encoded color and brightness. A missing pixel or a manual
override can rule out a group. A rejected group send returns the pending colors to the queue.

Install both add-on updates with `sh tools/stage-ha-addons.sh`. Put a private `groups.json` beside
the bridge's `targets.json` using `bridge-patch/groups.example.json` as a template. Give each
group a unique controller source ID, its confirmed on-air destination, and the exact MQTT IDs of
its members. Populate `local_key` and `beacon_key` from the named group's Tuya `local_key` and
`group_key`. The bridge keeps its own persistent transmission counter for each group controller.
[Tuya group details API](https://developer.tuya.com/en/docs/cloud/ab0ff646f2?id=Kcp2ky1whbuht)

Start with `verified: []`. Once the MQTT worker has loaded the profile, publish a non-retained
`{"rgb":[0,0,0]}` and then `{"rgb":[0,255,0]}` to `tuya_beacon/xlights/group_test/<group>`.
Set `verified` to the operations the intended bulbs visibly followed, such as
`["blackout", "rgb"]`. Clearing the list restores individual sends. The service refreshes profiles
every minute and on startup. Recheck the membership before enabling an edited group.
The bridge status shows `completed_group_commands` and `completed_advertisements`.

## License

The project uses the [MIT license](LICENSE). The multi-lamp bridge includes FinnGrndl’s P2 protocol
encoder and decoder, Linux Bluetooth advertising code, and package initializer from version 0.3.2.
Its bridge controller is adapted from the same release. The guided install builds these files from this
repository. Both app images include the notices for the code they distribute.
[Bridge credits and MIT notice](bridge-patch/LICENSE-upstream) · [MQTT credits and MIT notice](mqtt/LICENSE).
