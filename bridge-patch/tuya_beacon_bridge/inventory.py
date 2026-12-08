"""Private, revisioned registry for xLights routes and Beacon profiles."""

from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
from hmac import digest
import json
import os
import re
import tempfile

from .protocol import parse_beacon_key, parse_local_key, parse_node_id


OPERATIONS = {"blackout", "rgb"}
IDENTIFY_DPS = "0111010241010b0400786464"


class InventoryError(ValueError):
    @property
    def public_message(self):
        return str(self)


class RevisionConflict(InventoryError):
    """An edit used an inventory revision that is no longer current."""

    http_status = 409


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9_]{1,80}", value):
        raise InventoryError("IDs must contain 1–80 lowercase letters, numbers or underscores")
    return value


def _text(value, field):
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise InventoryError(f"{field} must be non-empty text up to 200 characters")
    return value.strip()


def _integer(value, low, high, field):
    if type(value) is not int or not low <= value <= high:
        raise InventoryError(f"{field} must be an integer from {low} to {high}")
    return value


def _address(value, low, high, field):
    if type(value) is not int and not isinstance(value, str):
        raise InventoryError(f"{field} must be an integer or hexadecimal string")
    return _integer(parse_node_id(value, field), low, high, field)


def _keys(local_key, beacon_key):
    if not isinstance(local_key, str) or not isinstance(beacon_key, (bytes, str)):
        raise InventoryError("Provide the locally authorized local key and Beacon key")
    return {"local_key": parse_local_key(local_key).decode("ascii"),
            "beacon_key": parse_beacon_key(beacon_key).hex()}


def _object(value, field):
    if not isinstance(value, dict):
        raise InventoryError(f"{field} must be an object")
    return value


def _list(value, field):
    if not isinstance(value, list):
        raise InventoryError(f"{field} must be a list")
    return value


def _membership(value):
    members = [_id(member) for member in _list(value, "members")]
    if len(members) < 2 or len(set(members)) != len(members):
        raise InventoryError("A group needs at least two distinct Beacon lamp IDs")
    return members


def _operations(value):
    operations = _list(value, "verified")
    if any(not isinstance(op, str) or op not in OPERATIONS for op in operations):
        raise InventoryError("Group operations must be blackout or rgb")
    return sorted(set(operations))


class Inventory:
    """Serialize inventory edits with the bridge's target selection and transmission."""

    def __init__(self, bridge):
        self.bridge = bridge
        self.path = bridge.config.state_path.with_name("inventory.json")
        self.data = {"version": 1, "revision": 0, "managed": False, "lamps": {},
                     "reservations": {}, "groups": {}, "sources": {}}
        self.pilots = set()
        try:
            saved = json.loads(self.path.read_bytes())
        except FileNotFoundError:
            return
        if (not isinstance(saved, dict) or saved.keys() != self.data.keys()
                or type(saved["version"]) is not int or saved["version"] != 1 or type(saved["revision"]) is not int
                or saved["revision"] < 0 or type(saved["managed"]) is not bool
                or not all(isinstance(saved[field], dict)
                           for field in ("lamps", "reservations", "groups", "sources"))):
            raise InventoryError("Unsupported or invalid persisted inventory")
        self.data = saved

    def _save(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".inventory-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)
        self.data = data

    def _legacy_targets(self):
        try:
            targets = _object(json.loads(self.bridge.targets_path.read_bytes()), "Legacy targets")
        except FileNotFoundError:
            targets = {}
        return {**({None: None} if self.bridge.config.local_key else {}), **targets}

    def _mesh_key(self, data):
        keys = {row["beacon_key"] for row in data["lamps"].values() if row.get("beacon_key")}
        with self.bridge._lock:
            if self.bridge._beacon_key is not None and self.bridge._target_node_id is not None:
                keys.add(self.bridge._beacon_key.hex())
        return keys.pop() if len(keys) == 1 else None

    def _public(self, data):
        lamps = [{key: row[key] for key in ("id", "name", "transport", "mapped", "universe", "start_channel",
                                            "target", "entity_registry_id", "node_id") if key in row}
                 for row in data["lamps"].values()]
        groups = [{**{key: row[key] for key in ("id", "name", "tuya_id", "members", "verified",
                                                   "ha_control", "universe", "start_channel") if key in row},
                   "address": f"{row['address']:04X}"}
                  for row in data["groups"].values()]
        return {"revision": data["revision"], "managed": data["managed"], "lamps": lamps,
                "reservations": list(data["reservations"].values()), "groups": groups, "group_controls": True,
                "mesh_key_available": self._mesh_key(data) is not None,
                "legacy_targets": [] if data["managed"] else list(self._legacy_targets())}

    def snapshot(self):
        with self.bridge._target_lock:
            return deepcopy(self._public(self.data))

    def match_pairings(self, payload):
        """Check caller-supplied fingerprints without disclosing stored pairings."""
        fingerprints = _list(payload.get("fingerprints"), "Pairing fingerprints")
        if len(fingerprints) > 50 or any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value)
                                         for value in fingerprints):
            raise InventoryError("Invalid pairing fingerprints")
        token = self.bridge.config.api_token.encode()
        with self.bridge._target_lock:
            registered = {}
            for row in self.data["lamps"].values():
                if row["transport"] == "beacon":
                    fingerprint = digest(token, parse_local_key(row["local_key"]), "sha256").hex()
                    registered.setdefault(fingerprint, []).append(row["id"])
        matches = sorted(registered.keys() & set(fingerprints))
        result = {"matches": matches}
        if payload.get("include_ids") is True:
            result["ids"] = {key: registered[key][0] for key in matches if len(registered[key]) == 1}
        return result

    @staticmethod
    def _place(data, table, row, width):
        universe = _integer(row.get("universe"), 1, 63999, "Universe")
        occupied = set()
        for collection, entry_width in (("lamps", 3), ("groups", 3), ("reservations", None)):
            for other in data[collection].values():
                if other.get("universe") != universe or (table == collection and row["id"] == other["id"]):
                    continue
                start = other["start_channel"]
                occupied.update(range(start, start + (entry_width or other["width"])))
        last = 513 - width
        if row.get("start_channel") is None and table == "lamps":
            for start in range(1, last + 1):
                if occupied.isdisjoint(range(start, start + width)):
                    return start
            raise InventoryError("No free RGB triplet in this universe")
        start = _integer(row.get("start_channel"), 1, last, "Start channel")
        if not occupied.isdisjoint(range(start, start + width)):
            raise InventoryError("Channels overlap an existing lamp or reservation")
        return start

    def _legacy_source_ids(self):
        reserved = set()
        if self.bridge.config.local_key:
            reserved.add(self.bridge.config.source_id)
        for target in self._legacy_targets().values():
            if target is not None:
                reserved.add(_address(target.get("source_id"), 1, 0x7FFF, "Source ID"))
        reserved.update(parse_node_id(group["source_id"]) for group in self.bridge._legacy_groups().values())
        return reserved

    def _source(self, data, profile, requested):
        # An address and its provisioning define the lifetime of a source counter.
        address = profile.get("node_id", profile.get("address"))
        identity = sha256(address.to_bytes(2, "big") + parse_local_key(profile["local_key"])
                          + parse_beacon_key(profile["beacon_key"])).hexdigest()
        sources = data["sources"]
        previous = next((int(source) for source, owner in sources.items() if owner == identity), None)
        reserved = self._legacy_source_ids() if not data["managed"] else set()
        reserved.update(row["source_id"] for table in ("lamps", "groups") for row in data[table].values()
                        if row.get("legacy") is True)
        if requested is not None:
            requested = _address(requested, 1, 0x7FFF, "Source ID")
            if requested in reserved or sources.get(str(requested), identity) != identity:
                raise InventoryError("Controller source ID is already in use")
            if previous is not None and requested != previous:
                raise InventoryError("This pairing already has a controller source ID")
        source = previous if previous is not None else requested
        if source is None:
            source = next((candidate for candidate in range(0x7FFE, 0, -1)
                           if str(candidate) not in sources and candidate not in reserved), None)
        if source is None:
            raise InventoryError("No free controller source ID")
        sources[str(source)] = identity
        return source

    def _legacy_profile(self, target):
        with self.bridge._lock:
            beacon_key = self.bridge._beacon_key
            primary_node = self.bridge._target_node_id
        primary_key = self.bridge.config.local_key
        if target is None and primary_key is not None:
            profile = {"node_id": primary_node, "source_id": self.bridge.config.source_id,
                       "local_key": primary_key.decode("ascii")}
        else:
            targets = self._legacy_targets()
            if target is None or target not in targets:
                raise InventoryError("Unknown legacy target; select its existing bridge alias")
            if target == "lamp1" and primary_key is not None:
                raise InventoryError("Legacy target alias lamp1 shares the primary lamp's counter")
            old = _object(targets[target], "Legacy target")
            node = old.get("node_id")
            if isinstance(node, str) and node.isdecimal():
                node = int(node)
            profile = {"node_id": _address(node, 1, 0xFF00, "Node ID"),
                       "source_id": _address(old.get("source_id"), 1, 0x7FFF, "Source ID"),
                       "local_key": parse_local_key(old.get("local_key", "")).decode("ascii")}
        return {"legacy": True, "target": target, **profile, "beacon_key": beacon_key.hex() if beacon_key else None,
                "mesh_key_fingerprint": sha256(primary_key).hexdigest() if primary_key else None}

    def _remember_legacy_source(self, data, profile):
        source = str(profile["source_id"])
        fields = ("target", "node_id", "mesh_key_fingerprint") if "target" in profile else ("id", "address")
        pairing = [profile[key] for key in (*fields, "local_key", "beacon_key")]
        identity = f"legacy:{sha256(json.dumps(pairing).encode()).hexdigest()}"
        if source in data["sources"] and data["sources"][source] != identity:
            raise InventoryError("Legacy controller source ID conflicts with another pairing")
        data["sources"][source] = identity

    def _lamp(self, data, raw, importing=False):
        raw = _object(raw, "lamp")
        lamp_id = _id(raw.get("id"))
        lamps = data["lamps"]
        previous = lamps.get(lamp_id, {})
        values = {**previous, **raw}
        transport = values.get("transport")
        if previous and previous["transport"] != transport:
            raise InventoryError("An existing lamp's transport cannot be changed")
        row = {"id": lamp_id, "name": _text(values.get("name"), "Name"), "transport": transport}
        mapped = values.get("mapped", True)
        if type(mapped) is not bool:
            raise InventoryError("Mapped must be true or false")
        if mapped:
            row.update(universe=values.get("universe"), start_channel=values.get("start_channel"))
            row["start_channel"] = self._place(data, "lamps", row, 3)
        else:
            row["mapped"] = False
        if transport == "ha":
            entity = _text(values.get("entity_registry_id"), "Entity registry ID")
            if previous and previous["entity_registry_id"] != entity:
                raise InventoryError("An existing lamp's registry identity cannot be changed")
            if any(other["id"] != lamp_id and other.get("entity_registry_id") == entity
                   for other in lamps.values()):
                raise InventoryError("This Home Assistant light is already mapped")
            return {**row, "entity_registry_id": entity}
        if transport != "beacon":
            raise InventoryError("Transport must be beacon or ha")

        if previous.get("legacy") is True:
            if any(field in raw and raw[field] != previous.get(field)
                   for field in ("target", "node_id", "source_id", "local_key", "beacon_key")):
                raise InventoryError("An adopted lamp's pairing cannot be changed")
            profile = {key: previous[key] for key in ("legacy", "target", "node_id", "source_id", "local_key",
                                                     "beacon_key", "mesh_key_fingerprint")}
        elif importing and "target" in raw and (raw["target"] is None or "node_id" not in values):
            target = raw["target"] if raw["target"] is None else _id(raw["target"])
            if any(field in raw for field in ("node_id", "source_id", "local_key", "beacon_key")):
                raise InventoryError("Legacy adoption uses the bridge's existing pairing")
            profile = self._legacy_profile(target)
            self._remember_legacy_source(data, profile)
        else:
            if "target" in raw and raw["target"] != lamp_id:
                raise InventoryError("The command target must match the new lamp ID")
            node = _address(values.get("node_id"), 1, 0xFF00, "Node ID")
            beacon_key = values.get("beacon_key")
            if beacon_key is None:
                beacon_key = self._mesh_key(data)
            profile = {"node_id": node, "target": lamp_id, **_keys(values.get("local_key"), beacon_key)}
            if previous and any(profile[key] != previous[key] for key in ("node_id", "local_key", "beacon_key")):
                raise InventoryError("An existing lamp's pairing cannot be changed")
            profile["source_id"] = self._source(data, profile, raw.get("source_id"))

        if any(other["id"] != lamp_id and other["transport"] == "beacon"
               and (other["target"] == profile["target"] or (profile["node_id"] is not None
                    and other["node_id"] == profile["node_id"])) for other in lamps.values()):
            raise InventoryError("Beacon destination or target is already mapped")
        return {**row, **profile}

    def _reservation(self, data, raw):
        raw = _object(raw, "reservation")
        reservation_id = _id(raw.get("id"))
        values = {**data["reservations"].get(reservation_id, {}), **raw}
        row = {"id": reservation_id, "name": _text(values.get("name"), "Name"),
               "universe": values.get("universe"), "start_channel": values.get("start_channel"),
               "width": _integer(values.get("width"), 1, 512, "Width")}
        self._place(data, "reservations", row, row["width"])
        return row

    def _group(self, data, raw, legacy=False):
        raw = _object(raw, "group")
        group_id = _id(raw.get("id"))
        previous = data["groups"].get(group_id, {})
        values = {**previous, **raw}
        members = _membership(values.get("members"))
        if any(data["lamps"].get(member, {}).get("transport") != "beacon" for member in members):
            raise InventoryError("Group members must be mapped Beacon lamps")
        address = _address(values.get("address"), 0xFF01, 0xFFFE, "Group address")
        if any(other["id"] != group_id and other["address"] == address for other in data["groups"].values()):
            raise InventoryError("Beacon group address is already in use")
        profile = {"id": group_id, "address": address, "members": members,
                   **_keys(values.get("local_key"), values.get("beacon_key"))}
        if "name" in values:
            profile["name"] = _text(values["name"], "Name")
        tuya_id = values.get("tuya_id")
        if tuya_id is not None:
            if not isinstance(tuya_id, str) or not re.fullmatch(r"[0-9]{1,20}", tuya_id):
                raise InventoryError("Invalid Tuya group ID")
            if any(other["id"] != group_id and other.get("tuya_id") == tuya_id
                   for other in data["groups"].values()):
                raise InventoryError("Tuya group ID is already in use")
            profile["tuya_id"] = tuya_id
        if "ha_control" in values:
            if type(values["ha_control"]) is not bool:
                raise InventoryError("Home Assistant group control must be a boolean")
            profile["ha_control"] = values["ha_control"]
        if values.get("universe") is not None or values.get("start_channel") is not None:
            profile.update(universe=values.get("universe"), start_channel=values.get("start_channel"))
            self._place(data, "groups", profile, 3)
        same_pairing = all(previous.get(key) == profile[key] for key in ("address", "local_key", "beacon_key"))
        if legacy or (previous.get("legacy") and same_pairing):
            source = _address(values.get("source_id"), 1, 0x7FFF, "Source ID")
            if previous and source != previous["source_id"]:
                raise InventoryError("An adopted group's source ID cannot be changed")
            profile.update(legacy=True, source_id=source)
            self._remember_legacy_source(data, profile)
        else:
            profile["source_id"] = self._source(data, profile, raw.get("source_id"))
        unchanged = same_pairing and set(previous.get("members", [])) == set(members)
        profile["verified"] = (_operations(raw.get("verified", [])) if legacy else
                               previous["verified"] if unchanged else [])
        return profile

    def _import(self, data, payload):
        for table, builder in (("reservations", self._reservation), ("lamps", self._lamp), ("groups", self._group)):
            rows = [_object(raw, table) for raw in _list(payload.get(table, []), table)]
            if table == "lamps":
                rows.sort(key=lambda row: row.get("start_channel") is None)
            for raw in rows:
                row = builder(data, raw, importing=True) if table == "lamps" else builder(data, raw)
                previous = data[table].get(row["id"])
                if previous is not None and previous != row:
                    raise InventoryError(f"Import conflicts with existing {table} entry {row['id']}")
                data[table][row["id"]] = row
        if not data["managed"]:
            for name, group in self.bridge._legacy_groups().items():
                if name in data["groups"]:
                    raise InventoryError(f"Import group {name} conflicts with an existing legacy group")
                data["groups"][name] = self._group(data, {"id": name, **group}, legacy=True)

    def apply(self, payload):
        payload = _object(payload, "Inventory update")
        with self.bridge._target_lock:
            revision = payload.get("revision")
            if type(revision) is not int or revision != self.data["revision"]:
                raise RevisionConflict("Inventory changed; refresh and retry")
            data = deepcopy(self.data)
            op = payload.get("op")
            if not data["managed"] and self._legacy_targets() and op != "import":
                raise InventoryError("Import and map the existing bridge targets before making changes")
            if op == "import":
                self._import(data, payload)
                if not data["managed"]:
                    adopted = {row["target"] for row in data["lamps"].values() if row.get("legacy")}
                    if adopted != set(self._legacy_targets()):
                        raise InventoryError("Import must map every existing bridge target")
            elif op in ("upsert", "reserve", "upsert_group"):
                table, field, builder = {"upsert": ("lamps", "lamp", self._lamp),
                                         "reserve": ("reservations", "reservation", self._reservation),
                                         "upsert_group": ("groups", "group", self._group)}[op]
                row = builder(data, payload.get(field))
                data[table][row["id"]] = row
            elif op in ("remove", "unreserve", "remove_group"):
                table = {"remove": "lamps", "unreserve": "reservations", "remove_group": "groups"}[op]
                entry_id = _id(payload.get("id"))
                data[table].pop(entry_id, None)
                if op == "remove":
                    for group in data["groups"].values():
                        if entry_id in group["members"]:
                            group["verified"] = []
            elif op == "verify_group":
                group = data["groups"].get(_id(payload.get("id")))
                if (group is None or set(_membership(payload.get("members"))) != set(group["members"])
                        or not self._group_members_active(data, group) or payload.get("confirmed") is not True):
                    raise InventoryError("Confirm the group's exact current physical membership")
                verified = _operations(payload.get("verified"))
                for operation in set(verified) - set(group["verified"]):
                    if self._pilot_key(group, operation) not in self.pilots:
                        raise InventoryError("Run the group operation's pilot before verifying it")
                group["verified"] = verified
            else:
                raise InventoryError("Unknown inventory operation")

            data["managed"] = True
            if payload.get("preview") is True:
                if op != "import":
                    raise InventoryError("Preview is available for import")
                return deepcopy(self._public(data))
            if data != self.data:
                data["revision"] += 1
                self._save(data)
                # Pilots prove the exact profile at the moment they ran; changed groups must be tested again.
                for group_id in self.pilots.copy():
                    group = data["groups"].get(group_id[0])
                    if not group or not self._group_members_active(data, group) or self._pilot_key(group, group_id[-1]) != group_id:
                        self.pilots.remove(group_id)
            return deepcopy(self._public(self.data))

    @staticmethod
    def _group_members_active(data, group):
        return all(data["lamps"].get(member, {}).get("transport") == "beacon" for member in group["members"])

    @staticmethod
    def _pilot_key(group, operation):
        return (group["id"], group["address"], group["source_id"], frozenset(group["members"]),
                group["local_key"], group["beacon_key"], operation)

    def record_pilot(self, group, operation):
        if self.data["managed"]:
            self.pilots.add(self._pilot_key(group, operation))

    def groups(self):
        with self.bridge._target_lock:
            if not self.data["managed"]:
                return self.bridge._legacy_groups()
            return {name: group for name, group in self.data["groups"].items()
                    if self._group_members_active(self.data, group)}

    def beacon_ready(self):
        with self.bridge._target_lock:
            return any(lamp.get("beacon_key") and lamp.get("node_id") is not None
                       for lamp in self.data["lamps"].values())

    def target(self, target):
        if not self.data["managed"]:
            return self._legacy_profile(target)
        for row in self.data["lamps"].values():
            if row["transport"] == "beacon" and row["target"] == target:
                return row
        raise InventoryError("Unknown Beacon target")

    def identify(self, payload):
        payload = _object(payload, "Identify request")
        with self.bridge._target_lock:
            self.bridge._ensure_ready()
            if "lamp" in payload:
                if not self.data["managed"] and self._legacy_targets():
                    raise InventoryError("Import and map the existing bridge targets before identifying drafts")
                data = deepcopy(self.data)
                lamp = self._lamp(data, payload["lamp"])
                if lamp["transport"] != "beacon":
                    raise InventoryError("Select a Beacon lamp to identify")
                if data != self.data:
                    self._save(data)
                result = self.bridge._identify_profile(lamp, IDENTIFY_DPS)
                return {**result, "source_id": lamp["source_id"]}
            row = self.data["lamps"].get(_id(payload.get("id")))
            if row is None or row["transport"] != "beacon":
                raise InventoryError("Select a mapped Beacon lamp to identify")
            return self.bridge.command({"target": row["target"], "raw_dps": IDENTIFY_DPS})
