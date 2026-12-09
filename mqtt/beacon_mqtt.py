"""Translate HA MQTT light commands to Tuya Beacon P2 bridge requests."""
import colorsys
import json
import logging
import re
import signal
import threading
import time
import urllib.request
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from urllib.error import HTTPError, URLError

LOG = logging.getLogger(__name__)
REFRESH_SECONDS = 5.0
FRAME_TOPIC = "tuya_beacon/xlights/frame"
STATUS_TOPIC = "tuya_beacon/xlights/status"
FRAME_LEASE = 6.0
EFFECTS = {  # name -> DP73 data (captured from the Tuya app)
    "Static 100%": "01000000646408", "White-cream fade": "0400020064644001", "White fade out": "060002003c640180",
    "Blue-lime fade": "0b0002014b640204", "Amber-green fade": "0c0002014b640104", "Blue-violet-red fade": "0d0002014b640102",
    "Breathe RGB": "0e0002013c64018002800480", "Breathe green": "100002014c640480", "Pink then blue breathe": "1100020141640280",
    "Breathe pink": "120002013c642080", "Breathe yellow": "130002013c641080", "Jump 6 colours": "140001013264010204102008",
    "Jump RGB": "150001013264010204", "Jump red-green": "1700010132640104", "Blink blue": "1900010132640280",
    "Blink green": "1a00010132640480",
}
MIN_M, MAX_M = 153, 370  # mireds: cold .. warm

def initial_state():
    return {"state": "OFF", "color_mode": "hs", "brightness": 255,
            "color": {"h": 0, "s": 100}, "color_temp": 300, "effect": None, "speed": None}


def updated_state(previous, cmd):
    state = previous.copy()
    if cmd.get("state") == "OFF":
        state["state"] = "OFF"
        return state
    state["state"] = "ON"
    if "brightness" in cmd:
        state["brightness"] = max(1, min(255, int(cmd["brightness"])))
    if cmd.get("effect") in EFFECTS:
        state["effect"] = cmd["effect"]
    elif "color_temp" in cmd:
        state.update(effect=None, color_mode="color_temp",
                     color_temp=max(MIN_M, min(MAX_M, int(cmd["color_temp"]))))
    elif "color" in cmd:
        color = cmd["color"]
        state.update(effect=None, color_mode="hs",
                     color={"h": float(color.get("h", 0)) % 360,
                            "s": max(0, min(100, float(color.get("s", 100))))})
    return state


def dp_val(i, v):
    return f"{i:02x}24{int(v):08x}"


def encode(state, wake):
    if state["state"] == "OFF":
        return ("011100",)
    brightness = state["brightness"]
    percent = max(1, round(brightness * 100 / 255))
    power = "011101" if wake else ""
    if state["effect"]:
        data = bytearray.fromhex(EFFECTS[state["effect"]])
        if len(data) > 5:
            if state["speed"] is not None:
                data[4] = state["speed"]
            data[5] = percent
        effect = f"49{len(data):02x}{data.hex()}"
        if len(power + "024102" + effect) <= 32:
            return (power + "024102" + effect,)
        return (power + "024102", effect)
    if state["color_mode"] == "color_temp":
        temperature = round((MAX_M - state["color_temp"]) * 1000 / (MAX_M - MIN_M))
        level = 10 + round((brightness - 1) * 990 / 254)
        white = "024100" + dp_val(3, level) + dp_val(4, temperature)
        return ("011101", white) if wake else (white,)
    hue = round(state["color"]["h"]) % 360
    saturation = round(state["color"]["s"])
    return (f"0111010241010b04{hue:04x}{saturation:02x}{percent:02x}",)


def public_state(state):
    result = {key: state[key] for key in ("state", "brightness", "color_mode")}
    key = "color" if state["color_mode"] == "hs" else "color_temp"
    result[key] = state[key]
    if state["effect"]:
        result["effect"] = state["effect"]
    return result


def group_light_enabled(profile):
    return profile.get("ha_control") is True and {"blackout", "rgb"} <= set(profile["verified"])


def group_light_state(members, states):
    candidates = [states[member] for member in members if member in states]
    state = next((state for state in candidates if state["state"] == "ON"),
                 candidates[0] if candidates else initial_state()).copy()
    if state["color_mode"] != "hs" or state["effect"]:
        state.update(color_mode="hs", color={"h": 0, "s": 0}, effect=None)
    return state


def rgb_command(rgb):
    if (not isinstance(rgb, list) or len(rgb) != 3
            or any(type(level) is not int or not 0 <= level <= 255 for level in rgb)):
        raise ValueError("Expected three DMX levels from 0 to 255")
    if not any(rgb):
        return {"state": "OFF"}
    hue, saturation, _ = colorsys.rgb_to_hsv(*rgb)
    return {"color": {"h": 360 * hue, "s": 100 * saturation}, "brightness": max(rgb)}


@dataclass
class Command:
    value: object
    force: bool = False
    frame: bool = False
    attempt: int = 1


def choose_group(first, dirty, effective, groups):
    """Choose the first transmission in a minimum cover of like-colored dirty pixels."""
    wire = effective.get(first)
    if wire is None or first not in dirty:
        return None
    lamps = [first] + [lamp for lamp in dirty if lamp != first and effective.get(lamp) == wire]
    if len(lamps) < 2 or len(lamps) > 8:
        return None
    bits = {lamp: 1 << i for i, lamp in enumerate(lamps)}
    kind = "blackout" if wire == ("011100",) else "rgb"
    choices = []
    for name, profile in groups.items():
        members = profile["members"]
        if kind in profile["verified"] and all(effective.get(m) == wire for m in members):
            mask = sum(bits.get(m, 0) for m in members)
            if mask.bit_count() > 1:
                choices.append((name, mask))

    @lru_cache(None)
    def best(remaining):
        if not remaining:
            return 0, None
        pivot = remaining & -remaining
        cost, selected = 1 + best(remaining ^ pivot)[0], None
        for name, mask in choices:
            if mask & pivot and (remaining & mask).bit_count() > 1:
                score = 1 + best(remaining & ~mask)[0]
                if score < cost:
                    cost, selected = score, name
        return cost, selected

    return best((1 << len(lamps)) - 1)[1]


class LampService:
    def __init__(self, lamps, send, publish, state_path, clock=time.monotonic, send_group=None):
        self.send = send
        self.publish = publish
        self.path = state_path
        self.clock = clock
        self.condition = threading.Condition()
        self.pending = OrderedDict()
        self.last_frame = {}
        self.frame_targets = {}
        self.frame_stream = None
        self.frame_deadline = 0
        self.in_flight = {}
        self.groups = {}
        self.group_retry_after = {}
        self.send_group = send_group
        self.state_dirty = False
        self.next_save = 0
        self.stopping = False
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            saved = {}
        except (ValueError, OSError) as error:
            LOG.warning("Could not restore transmitted lamp state: %s", error)
            saved = {}
        self.saved = saved if isinstance(saved, dict) else {}
        self.transmitted = {}
        self.desired = {}
        if lamps:
            self.update_lamps(lamps)

    def update_lamps(self, lamps):
        with self.condition:
            active = set(lamps)
            removed = self.desired.keys() - active
            obsolete = self.saved.keys() - active
            for lamp in obsolete:
                self.saved.pop(lamp)
            for key in list(self.pending):
                if key[0] in removed and key[1] not in {"pilot", "group_set"}:
                    del self.pending[key]
            for lamp in removed:
                self.desired.pop(lamp)
                self.saved.pop(lamp, None)
                self.frame_targets.pop(lamp, None)
                self.last_frame.pop(lamp, None)
                self.state_dirty |= self.transmitted.pop(lamp, None) is not None
            for lamp in lamps:
                if lamp not in self.desired:
                    if isinstance(self.saved.get(lamp), dict):
                        self.transmitted[lamp] = {**initial_state(), **self.saved.pop(lamp)}
                    self.desired[lamp] = self.transmitted.get(lamp, initial_state()).copy()
            if removed or obsolete:
                self.state_dirty = True
                self.save_state()
            self.condition.notify()

    def submit(self, lamp, kind, value):
        with self.condition:
            if lamp not in self.desired:
                return
            force = False
            if kind == "speed":
                state = self.desired[lamp].copy()
                state["speed"] = max(1, min(100, int(value)))
                self.desired[lamp] = state
                if not (state["effect"] and state["state"] == "ON"):
                    return
                kind = "set"
                value = state
            elif kind == "set":
                force = value.get("force") is True
                value = updated_state(self.desired[lamp], value)
                self.desired[lamp] = value
            elif kind == "timer":
                value = int(float(value)) * 60
            elif kind == "dnd":
                value = "ON" if value.upper() == "ON" else "OFF"
            else:
                return
            key = (lamp, kind)
            if key in self.pending:
                force |= self.pending[key].force
            self.pending[key] = Command(value, force)
            self.condition.notify()

    def _release_pixels(self, lamps):
        for lamp in lamps:
            key = (lamp, "set")
            queued = self.pending.get(key)
            if queued and queued.frame:
                del self.pending[key]
                if key in self.in_flight:
                    self.desired[lamp] = self.in_flight[key].value
                else:
                    self.desired[lamp] = self.transmitted.get(lamp, initial_state())
            del self.frame_targets[lamp]

    def submit_frame(self, pixels, stream="default"):
        """Replace the active frame atomically. A missing lamp releases its queued pixel."""
        with self.condition:
            if not isinstance(pixels, dict) or not pixels.keys() <= self.desired.keys():
                raise ValueError("Frame contains an unconfigured lamp or invalid pixel map")
            commands = {lamp: rgb_command(rgb) for lamp, rgb in pixels.items()}
            now = self.clock()
            if stream != self.frame_stream or now >= self.frame_deadline:
                self._release_pixels(list(self.frame_targets))
            else:
                self._release_pixels(self.frame_targets.keys() - pixels.keys())
            self.frame_stream = stream
            self.frame_deadline = now + FRAME_LEASE
            for lamp, cmd in commands.items():
                key = (lamp, "set")
                state = updated_state(self.desired[lamp], cmd)
                signature = encode(state, wake=True)
                previous = self.frame_targets.get(lamp)
                if previous == signature:
                    continue
                self.frame_targets[lamp] = signature
                old = self.pending.get(key)
                force = previous is None or (old is not None and old.force)
                self.pending[key] = Command(state, force=force, frame=True)
                self.desired[lamp] = state
            self.condition.notify()

    def update_groups(self, profiles):
        with self.condition:
            self.groups = {name: profile for name, profile in profiles.items()
                           if set(profile["members"]) <= self.desired.keys()}
            for key in list(self.pending):
                if key[1] == "pilot" and key[0] not in self.groups:
                    del self.pending[key]
                if key[1] == "group_set":
                    profile = self.groups.get(key[0])
                    states = self.pending[key].value
                    if not profile or not group_light_enabled(profile) or set(profile["members"]) != states.keys():
                        del self.pending[key]
                        self._discard_group_state(states)

    def _discard_group_state(self, states):
        for member, state in states.items():
            if self.desired.get(member) is state:
                pending = self.in_flight.get((member, "set"))
                self.desired[member] = pending.value if pending else self.transmitted.get(member, initial_state())

    def submit_group(self, name, command):
        with self.condition:
            profile = self.groups.get(name)
            if not profile or not group_light_enabled(profile):
                return
            command = {key: command[key] for key in ("state", "brightness", "color") if key in command}
            members = profile["members"]
            state = updated_state(group_light_state(members, self.desired), command)
            # Validate before changing any desired state or pending member cue.
            encode(state, True)
            states = {member: state for member in members}
            if state["state"] == "OFF":
                states = {member: updated_state(self.desired[member], command) for member in members}
            for member in members:
                self.pending.pop((member, "set"), None)
            self.desired.update(states)
            key = (name, "group_set")
            self.pending[key] = Command(states)
            self.pending.move_to_end(key)
            self.condition.notify()

    def pilot(self, name, rgb):
        cmd = rgb_command(rgb)
        wire, = encode(updated_state(initial_state(), cmd), True)
        with self.condition:
            if name not in self.groups:
                raise ValueError("Unknown or incomplete group")
            self.pending[(name, "pilot")] = Command(wire)
            self.condition.notify()

    def _take_group(self, first):
        if not self.groups or not self.send_group or not self.pending[first].frame:
            return None
        dirty, effective = [], {}
        for (lamp, kind), cmd in self.pending.items():
            if kind == "set" and cmd.frame:
                wire = self.frame_targets[lamp]
                effective[lamp] = wire
                if cmd.force or self.last_frame.get(lamp, (None,))[0] != wire:
                    dirty.append(lamp)
        if first[0] not in dirty:
            return None
        for lamp, wire in self.frame_targets.items():
            if ((lamp, "set") not in self.pending and self.last_frame.get(lamp, (None,))[0] == wire
                    and encode(self.desired[lamp], True) == wire):
                effective[lamp] = wire
        groups = {n: p for n, p in self.groups.items() if self.group_retry_after.get(n, 0) <= self.clock()}
        name = choose_group(first[0], dirty, effective, groups)
        if name is None:
            return None
        members = tuple(groups[name]["members"])
        commands = {lamp: self.pending.pop((lamp, "set")) for lamp in members if (lamp, "set") in self.pending}
        return name, members, commands

    def _apply_group(self, name, members, commands):
        wire, = encode(next(iter(commands.values())).value, True)
        try:
            self.send_group(name, members, wire, False)
        except Exception:
            LOG.warning("Group %s failed; using individual targets", name, exc_info=True)
            with self.condition:
                self.group_retry_after[name] = self.clock() + 60
                for lamp in members:
                    self.last_frame.pop(lamp, None)
                for lamp, cmd in commands.items():
                    key = (lamp, "set")
                    if key not in self.pending and self.frame_targets.get(lamp) == encode(cmd.value, True):
                        self.pending[key] = cmd
            return
        self.record_sent({lamp: cmd.value for lamp, cmd in commands.items()}, True)

    def process_next(self):
        with self.condition:
            timeout = max(0, self.next_save - self.clock()) if self.state_dirty else None
            self.condition.wait_for(lambda: self.pending or self.stopping, timeout=timeout)
            if self.stopping or not self.pending:
                self.save_state()
                return
            if self.frame_targets and self.clock() >= self.frame_deadline:
                self._release_pixels(list(self.frame_targets))
                if not self.pending:
                    return
            key = next(iter(self.pending))
            group = self._take_group(key)
            if group:
                self.in_flight = {(lamp, "set"): cmd for lamp, cmd in group[2].items()}
            else:
                command = self.pending.pop(key)
                self.in_flight = ({(lamp, "set"): Command(state) for lamp, state in command.value.items()}
                                  if key[1] == "group_set" else {key: command})
        lamp, kind = key
        try:
            if group:
                self._apply_group(*group)
                return
            self._execute(lamp, kind, command)
        except Exception:
            if group or not command.frame:
                raise
            LOG.warning("xLights cue failed for %s (attempt %s)", lamp, command.attempt, exc_info=True)
            with self.condition:
                # A newer cue, manual command, or source loss takes precedence over a retry.
                if key not in self.pending and self.frame_targets.get(lamp) == encode(command.value, True):
                    if command.attempt == 1:
                        command.attempt += 1
                        self.pending[key] = command
                    else:
                        del self.frame_targets[lamp]
        finally:
            with self.condition:
                self.in_flight.clear()

    def _execute(self, lamp, kind, command):
        value = command.value
        if kind == "group_set":
            with self.condition:
                profile = self.groups.get(lamp)
                if not profile or not group_light_enabled(profile) or set(profile["members"]) != value.keys():
                    self.in_flight.clear()
                    self._discard_group_state(value)
                    return
            wire, = encode(next(iter(value.values())), True)
            try:
                self.send_group(lamp, tuple(value), wire, False)
            except Exception:
                with self.condition:
                    self.in_flight.clear()
                    self._discard_group_state(value)
                raise
            self.record_sent(value, False)
        elif kind == "pilot":
            with self.condition:
                members = tuple(self.groups[lamp]["members"])
            self.send_group(lamp, members, value, True)
            with self.condition:
                for member in members:
                    self.last_frame.pop(member, None)
                    queued = self.pending.get((member, "set"))
                    if queued and queued.frame:
                        queued.force = True
                    else:
                        self.frame_targets.pop(member, None)
            LOG.warning("Completed one local group pilot command for %s", lamp)
        elif kind == "timer":
            self.send(lamp, dp_val(7, value))
        elif kind == "dnd":
            self.send(lamp, "2211%02x" % (value == "ON"))
            with self.condition:
                if lamp in self.desired:
                    self.publish(f"tuya_beacon/{lamp}/dnd/state", value, retain=True)
        else:
            self.apply(lamp, value, command.force, command.frame)

    def apply(self, lamp, state, force, frame_cue=False):
        signature = encode(state, wake=True)
        last = self.last_frame.get(lamp)
        recent = last is not None and self.clock() - last[1] < REFRESH_SECONDS
        if not force and last and (recent or frame_cue) and last[0] == signature:
            return
        wake = force or not recent or self.transmitted.get(lamp, {}).get("state") in (None, "OFF")
        try:
            for frame in encode(state, wake):
                self.send(lamp, frame)
        except Exception:
            self.last_frame.pop(lamp, None)
            raise
        self.record_sent({lamp: state}, frame_cue)

    def record_sent(self, states, frame_cue):
        sent_at = self.clock()
        with self.condition:
            states = {lamp: state for lamp, state in states.items() if lamp in self.desired}
            groups = {name: (profile["members"], group_light_state(profile["members"], self.transmitted))
                      for name, profile in self.groups.items() if group_light_enabled(profile)
                      and not states.keys().isdisjoint(profile["members"])}
            for lamp, state in states.items():
                self.last_frame[lamp] = encode(state, True), sent_at
                self.state_dirty |= self.transmitted.get(lamp) != state
            self.transmitted.update(states)
            if not frame_cue or self.clock() >= self.next_save:
                self.save_state()
            for lamp, state in states.items():
                self.publish(f"tuya_beacon/{lamp}/state", json.dumps(public_state(state)), retain=True)
            for name, (members, before) in groups.items():
                state = group_light_state(members, self.transmitted)
                if public_state(state) != public_state(before):
                    self.publish(f"tuya_beacon/xlights/groups/{name}/state", json.dumps(public_state(state)), retain=True)

    def save_state(self):
        if not self.state_dirty:
            return
        # Checkpoint continuous shows and flush the last change when the worker goes idle.
        self.next_save = self.clock() + REFRESH_SECONDS
        temporary = self.path.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps({**self.saved, **self.transmitted}), encoding="utf-8")
            temporary.replace(self.path)
            self.state_dirty = False
        except OSError as error:
            LOG.error("Could not save transmitted state: %s", error)

    def worker(self):
        while not self.stopping:
            try:
                self.process_next()
            except Exception:
                LOG.exception("Lamp command failed")
        with self.condition:
            self.save_state()


def discovery(publish, lamps):
    for lamp, profile in lamps.items():
        dev = {"identifiers": [f"tuya_beacon_{lamp}"], "name": profile["name"], "manufacturer": "Tuya (Beacon Mesh P2)", "model": "RGBCCT 8002"}
        publish(f"homeassistant/light/tuya_beacon_{lamp}/config", json.dumps({
            "name": None, "unique_id": f"tuya_beacon_{lamp}_light", "schema": "json", "device": dev,
            "command_topic": f"tuya_beacon/{lamp}/set", "state_topic": f"tuya_beacon/{lamp}/state", "optimistic": False,
            "brightness": True, "supported_color_modes": ["hs", "color_temp"], "min_mireds": MIN_M, "max_mireds": MAX_M,
            "effect": True, "effect_list": list(EFFECTS)}))
        publish(f"homeassistant/number/tuya_beacon_{lamp}_timer/config", json.dumps({
            "name": "Off timer", "unique_id": f"tuya_beacon_{lamp}_timer", "device": dev, "icon": "mdi:timer-outline",
            "command_topic": f"tuya_beacon/{lamp}/timer/set", "min": 0, "max": 720, "step": 1, "unit_of_measurement": "min",
            "mode": "box", "optimistic": True}))
        publish(f"homeassistant/number/tuya_beacon_{lamp}_speed/config", json.dumps({
            "name": "Animation speed", "unique_id": f"tuya_beacon_{lamp}_speed", "device": dev, "icon": "mdi:speedometer",
            "command_topic": f"tuya_beacon/{lamp}/speed/set", "min": 1, "max": 100, "step": 1, "unit_of_measurement": "%",
            "mode": "slider", "optimistic": True}))
        publish(f"homeassistant/switch/tuya_beacon_{lamp}_dnd/config", json.dumps({  # DP34 = Tuya "Do Not Disturb"
            "name": "Stay off after power loss", "unique_id": f"tuya_beacon_{lamp}_dnd", "device": dev, "icon": "mdi:power-sleep",
            "command_topic": f"tuya_beacon/{lamp}/dnd/set", "state_topic": f"tuya_beacon/{lamp}/dnd/state", "optimistic": False}))


def lamp_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-z0-9_]+", value) is not None


class InventoryDiscovery:
    """Reconcile the bridge inventory and remember which retained topics we own."""

    def __init__(self, service, legacy_lamps, path):
        self.service = service
        self.path = path
        self.legacy_lamps = {lamp: {"name": row["name"], "target": row.get("target")}
                             for lamp, row in legacy_lamps.items() if lamp_id(lamp)}
        try:
            known = json.loads(path.read_bytes())
        except FileNotFoundError:
            known = {}
        except (ValueError, OSError):
            LOG.warning("Could not restore Beacon MQTT discovery state")
            known = {}
        self.was_managed = isinstance(known, dict) and known.get("managed") is True
        prior = known.get("published") if isinstance(known, dict) else None
        self.published = {lamp for lamp in (prior if isinstance(prior, list) else self.legacy_lamps) if lamp_id(lamp)}
        prior_groups = known.get("published_groups") if isinstance(known, dict) else None
        self.published_groups = {group for group in prior_groups if lamp_id(group)} if isinstance(prior_groups, list) else set()
        self.managed = None
        self.revision = None
        self.lamps = {}
        self.announcement = None

    def update(self, snapshot):
        managed = False if snapshot is None else snapshot.get("managed")
        revision = None if snapshot is None else snapshot.get("revision")
        if type(managed) is not bool or (snapshot is not None and type(revision) is not int):
            raise ValueError("Invalid Beacon inventory revision")
        if snapshot is None and self.was_managed:
            raise ValueError("Managed Beacon inventory is unavailable")
        lamps, groups = self.legacy_lamps, None
        if managed:
            lamps, groups, seen = {}, {}, set()
            if not isinstance(snapshot.get("lamps"), list) or not isinstance(snapshot.get("groups"), list):
                raise ValueError("Invalid Beacon inventory")
            for row in snapshot["lamps"]:
                if (not isinstance(row, dict) or not lamp_id(row.get("id")) or row["id"] in seen
                        or row.get("transport") not in ("beacon", "ha") or not isinstance(row.get("name"), str)
                        or (row.get("target") is not None and not isinstance(row["target"], str))):
                    raise ValueError("Invalid Beacon inventory lamp")
                seen.add(row["id"])
                if row["transport"] == "beacon":
                    lamps[row["id"]] = {"name": row["name"], "target": row.get("target")}
            for group in snapshot["groups"]:
                if (not isinstance(group, dict) or not lamp_id(group.get("id"))
                        or not isinstance(group.get("members"), list) or not all(map(lamp_id, group["members"]))
                        or not isinstance(group.get("verified"), list)):
                    raise ValueError("Invalid Beacon inventory group")
                groups[group["id"]] = group
        with self.service.condition:
            if (self.managed, self.revision) != (managed, revision):
                self.service.submit_frame({})
            self.managed, self.revision, self.lamps = managed, revision, lamps
            self.service.update_lamps(lamps)
            if groups is not None:
                self.service.update_groups(groups)
        self.was_managed |= managed

    def submit_frame(self, session, frame):
        with self.service.condition:
            if (self.managed is None or frame.get("session") != session or not isinstance(frame.get("stream"), str)
                    or (self.managed and (type(frame.get("revision")) is not int or frame["revision"] != self.revision))):
                return
            self.service.submit_frame(frame["pixels"], frame["stream"])

    def _save(self, published, published_groups):
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"published": sorted(published), "managed": self.was_managed,
                                         "published_groups": sorted(published_groups)}), encoding="utf-8")
        temporary.replace(self.path)
        self.published = published
        self.published_groups = published_groups

    def announce(self, cli, session):
        stamp = (session, self.managed, self.revision, self.lamps)
        if self.managed is None or not session or stamp == self.announcement:
            return
        ids = set(self.lamps)
        groups = {name: profile for name, profile in self.service.groups.items() if group_light_enabled(profile)}
        group_ids = set(groups)
        self._save(self.published | ids, self.published_groups | group_ids)
        queued = []

        def retain(topic, payload):
            delivery = cli.publish(topic, payload, qos=1, retain=True)
            if delivery is not None:
                queued.append(delivery)

        for lamp in sorted(self.published - ids):
            for domain, suffix in (("light", ""), ("number", "_timer"), ("number", "_speed"), ("switch", "_dnd")):
                retain(f"homeassistant/{domain}/tuya_beacon_{lamp}{suffix}/config", "")
            for suffix in ("state", "dnd/state"):
                retain(f"tuya_beacon/{lamp}/{suffix}", "")
        discovery(retain, self.lamps)
        for name in sorted(self.published_groups - group_ids):
            retain(f"homeassistant/light/tuya_beacon_group/{name}/config", "")
            retain(f"tuya_beacon/xlights/groups/{name}/state", "")
        with self.service.condition:
            for lamp, state in self.service.transmitted.items():
                retain(f"tuya_beacon/{lamp}/state", json.dumps(public_state(state)))
            for name, profile in groups.items():
                topic = f"tuya_beacon/xlights/groups/{name}"
                retain(f"homeassistant/light/tuya_beacon_group/{name}/config", json.dumps({
                    "name": profile.get("name", name), "unique_id": f"tuya_beacon_group/{name}", "schema": "json",
                    "command_topic": f"{topic}/set", "state_topic": f"{topic}/state", "optimistic": False,
                    "availability_topic": STATUS_TOPIC,
                    "availability_template": "{{ 'offline' if value == 'offline' else 'online' }}",
                    "brightness": True, "supported_color_modes": ["hs"],
                }))
                state = group_light_state(profile["members"], self.service.transmitted)
                retain(f"{topic}/state", json.dumps(public_state(state)))
        status = {"session": session, "lamps": list(self.lamps), "managed": self.managed, "revision": self.revision}
        if not self.managed:
            status["legacy_lamps"] = self.legacy_lamps
        retain(STATUS_TOPIC, json.dumps(status))
        for delivery in queued:
            delivery.wait_for_publish(timeout=3)
            if not delivery.is_published():
                raise OSError("Beacon MQTT discovery was not acknowledged")
        self._save(ids, group_ids)
        self.announcement = stamp


def wait_for_config(read, stopping):
    delay = 1
    while not stopping.is_set():
        try:
            return read()
        except (URLError, ConnectionError, TimeoutError) as error:
            if isinstance(error, HTTPError) and error.code in (401, 403):
                raise ValueError("Supervisor MQTT discovery authorization failed") from None
            LOG.warning("MQTT broker discovery unavailable. Retrying in %s seconds", delay)
        if stopping.wait(delay):
            break
        delay = min(30, delay * 2)
    return None


def main():
    import paho.mqtt.client as mqtt
    from settings import read_config

    data = Path("/data")
    stop_refresh = threading.Event()

    def request_stop(_signum, _frame):
        stop_refresh.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    cfg = wait_for_config(lambda: read_config(data), stop_refresh)
    if cfg is None or stop_refresh.is_set():
        return
    token = json.loads((data / "options.json").read_bytes())["api_token"]
    cli = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="tuya-beacon-mqtt")

    def request_bridge(url, body=None):
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        request = urllib.request.Request(url, json.dumps(body).encode() if body else None, headers)
        with urllib.request.urlopen(request, timeout=30 if body else 3) as response:
            result = json.load(response)
        if not isinstance(result, dict) or (body is not None and result.get("ok") is not True):
            raise RuntimeError("Bridge did not confirm the request")
        return result

    def send(lamp, frame):
        body = {"raw_dps": frame}
        target = inventory.lamps[lamp].get("target")
        if target:
            body["target"] = target
        request_bridge(cfg["bridge_url"], body)

    def send_group(group, members, frame, pilot):
        request_bridge(cfg["bridge_url"], {"group": group, "members": members,
                                            "raw_dps": frame, "pilot": pilot})

    service = LampService([], send, cli.publish, data / "mqtt-transmitted.json", send_group=send_group)
    inventory = InventoryDiscovery(service, cfg.get("lamps", {}), data / "mqtt-discovery.json")
    session = None
    cli.will_set(STATUS_TOPIC, "offline", qos=1, retain=True)

    def refresh_inventory():
        base = cfg["bridge_url"].rsplit("/", 1)[0]
        next_groups = 0
        while not stop_refresh.is_set():
            try:
                try:
                    snapshot = request_bridge(base + "/inventory")
                except HTTPError as error:
                    if error.code != 404:
                        raise
                    snapshot = None
                inventory.update(snapshot)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                LOG.debug("Beacon inventory is temporarily unavailable")
            try:
                if session and not stop_refresh.is_set():
                    inventory.announce(cli, session)
            except (OSError, RuntimeError):
                LOG.debug("Beacon MQTT discovery will retry")
            if inventory.managed is False and time.monotonic() >= next_groups:
                try:
                    status = request_bridge(base + "/status")
                    service.update_groups(status.get("groups", {}) if status.get("ready") else {})
                    next_groups = time.monotonic() + 60
                except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                    service.update_groups({})
                    next_groups = time.monotonic() + 5
            stop_refresh.wait(1)

    def on_message(client, userdata, msg):
        try:
            if msg.topic.startswith("tuya_beacon/xlights/group_test/"):
                if not msg.retain:
                    service.pilot(msg.topic.rsplit("/", 1)[1], json.loads(msg.payload)["rgb"])
                return
            if msg.topic == FRAME_TOPIC:
                if not msg.retain and session:
                    inventory.submit_frame(session, json.loads(msg.payload))
                return
            if msg.topic.startswith("tuya_beacon/xlights/groups/"):
                if not msg.retain:
                    service.submit_group(msg.topic.split("/")[3], json.loads(msg.payload))
                return
            parts = msg.topic.split("/")
            kind = "set" if len(parts) == 3 else parts[2]
            payload = msg.payload.decode()
            service.submit(parts[1], kind, json.loads(payload) if kind == "set" else payload)
        except (IndexError, KeyError, TypeError, ValueError, AttributeError):
            LOG.exception("Invalid MQTT light command")

    def on_connect(client, userdata, flags, reason_code, properties):
        nonlocal session
        if reason_code.is_failure:
            LOG.error("Broker refused connection: %s", reason_code)
            return
        for suffix in ("set", "timer/set", "speed/set", "dnd/set"):
            client.subscribe("tuya_beacon/+/" + suffix)
        client.subscribe(FRAME_TOPIC)
        client.subscribe("tuya_beacon/xlights/groups/+/set")
        client.subscribe("tuya_beacon/xlights/group_test/+")
        session = uuid.uuid4().hex
        print("mqtt connected", reason_code, flush=True)

    def on_disconnect(client, userdata, flags, reason_code, properties):
        nonlocal session
        session = None
        service.submit_frame({})

    cli.username_pw_set(cfg["user"], cfg["password"])
    cli.on_connect = on_connect
    cli.on_message = on_message
    cli.on_disconnect = on_disconnect
    cli.reconnect_delay_set(min_delay=1, max_delay=30)
    cli.connect_async(cfg["host"], cfg["port"], keepalive=60)

    def shutdown(signum, frame):
        request_stop(signum, frame)
        with service.condition:
            service.stopping = True
            service.condition.notify()
        if cli.is_connected():
            cli.publish(STATUS_TOPIC, "offline", qos=1, retain=True)
        cli.disconnect()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    if stop_refresh.is_set():
        return
    worker = threading.Thread(target=service.worker, daemon=True)
    worker.start()
    threading.Thread(target=refresh_inventory, daemon=True).start()
    try:
        cli.loop_forever(retry_first_connection=True)
    finally:
        if not stop_refresh.is_set():
            shutdown(None, None)
        worker.join(timeout=30)


if __name__ == "__main__":
    main()
