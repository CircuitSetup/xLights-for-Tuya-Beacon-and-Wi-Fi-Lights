# Tuya Beacon P2 in Home Assistant with xLights Support

[![Add the CircuitSetup repository to the Home Assistant app store](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2FCircuitSetup%2FxLights-for-Tuya-Beacon-and-Wi-Fi-Lights)
[![Open the xLights integration in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=CircuitSetup&repository=xlights-beacon-marketplace&category=integration)

Install the Multi-Lamp Bridge and Beacon MQTT apps from the app store, then follow the
[guided setup](#guided-setup-for-home-assistant-os) for the xLights integration.
To install and update the integration through Home Assistant Marketplace, use the
[Marketplace installation guide](marketplace/README.md).
For maintainers, [Marketplace releases publish automatically](docs/marketplace-releases.md)
when the integration version increases on `main`.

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

The setup wizard works with Bridge **0.5.4**, Beacon MQTT **1.4.2**, and the
**xLights for Tuya Beacon and Wi-Fi Lights** integration **1.1.10**. The two apps share one inventory.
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
   [Project source](https://github.com/CircuitSetup/xLights-for-Tuya-Beacon-and-Wi-Fi-Lights) ·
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

   If LocalTuya already has a project, choose **Link using LocalTuya credentials**
   to copy its saved credentials for Bluetooth bulb discovery. This integration
   uses one Tuya project at a time. To switch projects, first choose **Unlink the Tuya project**.
   For a new cloud project, select the data center for the app account and link the
   account using the app’s QR scanner. This step is optional for manual enrollment.
   [Tuya developer project and app-account linking guide](https://developer.tuya.com/en/docs/iot/Platform_Configuration_smarthome?id=Kamcgamwoevrx)

   If the picker omits a paired bulb, choose **Find Tuya bulb by device ID**
   and enter its Virtual ID from **Device Information** in Tuya Smart.
   The wizard checks the linked account and the selected bulb's device details
   for its node address. If Tuya omits the address, follow the timed discovery prompt, switch
   only that bulb off and on in Tuya Smart near the adapter, then check the result.
   A candidate address must pass the visible **Identify** test before saving.
   The wizard opens a short discovery session on that adapter; manual node
   entry is also available. A new mesh needs its owner-provisioned 16-byte
   Beacon key once when the provider cannot supply it. A migrated bridge can
   reuse the existing mesh key. Each bulb still needs its own Tuya local key.
6. Review the suggested RGB block. The wizard finds the first gap with three
   consecutive channels free after checking mapped lights and reservations.
   Enter a different first channel to override the suggestion, or clear it to
   assign the first available block in the selected universe when you submit.
   If channels overlap, the wizard shows the occupied range, its owner and
   an available RGB range when one fits. When editing a light or refreshing
   a group, a blank first channel keeps its assignment in the same universe.
   The **xLights channel map** shows the controller and assignments to copy into xLights.
   Configure an E1.31 unicast controller there and give each light an RGB pixel.
   [xLights Ethernet controller setup](https://manual.xlights.org/xlights/chapters/chapter-four-set-up/lighting-networks/ethernet-controller)

During migration, continue to use the legacy automation's router ownership
check if it already controls these bulbs. Claiming the same Wi-Fi light in
two independent automations can send duplicate cues. To move a reserved Wi-Fi
light, release its old reservation and assign the same three channels after
confirming the existing automation honors the router's ownership check.

#### Set up a Beacon group

1. Enroll each bulb first. Create the group in Tuya Smart or Smart Life, then
   open **Configure → Native Beacon groups → Import or refresh a Tuya group**.
   Pick a group from the linked account or enter its numeric Tuya ID.
2. Check the members and address. Enter any missing keys. Choose **Show as one
   Home Assistant RGB light** for on/off, brightness and color in HA, **Assign
   xLights RGB channels to this group** for a group pixel, or both.
3. Save the group. With xLights output paused and the bulbs on, select
   **Blackout**. Confirm only if every listed bulb went dark and no other
   bulb changed. Repeat for **Green**. The lights keep the last test color
   until you change them. To finish later, choose **Test and verify a group**.

The channel map reserves the group's channels immediately and shows which
tests remain. Both tests must pass before the group pixel and HA light work.
Manage physical membership in the Tuya app, then import the same group again.
This keeps your local name and channel settings. Changing the members, address
or keys requires rechecking both tests.

Home Assistant state reflects the last commands sent by the local bridge.
A lit group pixel overrides the individual member pixels. Set the group pixel
to black to use existing individual colors. If lit groups share a bulb, the
lower universe and first channel take priority for that bulb.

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
   and review the suggested first RGB channel. Clear it to assign a free block
   automatically in the selected universe.
3. In xLights, use an E1.31 unicast controller pointing to Home Assistant's LAN
   address. Create one single-node RGB model per light and match its universe
   and start channel to the **xLights channel map**.
   [xLights start-channel setup](https://manual.xlights.org/xlights/chapters/chapter-four-tabs/models/model-attribute/changing-start-chanel)

Home Assistant sends RGB color, brightness, and blackout through the light's own
integration. This route was tested with Philips Hue BLE lights over E1.31 and also
supports color-capable Wi-Fi lights such as Tuya MR16 bulbs paired through
[LocalTuya](https://github.com/rospogrigio/localtuya).

Test cue timing with your lights before using fast effects.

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

## License

The project uses the [MIT license](LICENSE). The multi-lamp bridge includes FinnGrndl’s P2 protocol
encoder and decoder, Linux Bluetooth advertising code, and package initializer from version 0.3.2.
Its bridge controller is adapted from the same release. The guided install builds these files from this
repository. Both app images include the notices for the code they distribute.
[Bridge credits and MIT notice](bridge-patch/LICENSE-upstream) · [MQTT credits and MIT notice](mqtt/LICENSE).
