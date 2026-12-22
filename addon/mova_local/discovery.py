"""Optional HA MQTT discovery (RULES §3): the `extras` set, i.e. the antiscalant sensor (31.2) and its
reset button (31/1), plus the buttons, sensors and voice-pack select of EXTRAS §4; with `discovery_set: all`
also the entities of ENTITIES §5 (states from entities.py). Never a self-test, factory-test or "water check"
entity (R12).

A small stdlib MQTT 3.1.1 client to HA's broker (not the robot broker). It connects only once the DID is
known from config or the persisted file (§3.1), so no topic or unique id is built from a placeholder.
The reset goes through robot.call, so the guard sees it like every other robot command.
"""
import asyncio
import contextlib
import dataclasses
import json
import logging
import re
import threading
from datetime import datetime, timezone

from . import entities as ent
from . import hass_ws, mapimg
from .provider import Context, RateLimited
from . import mqtt_codec as m
from . import say
from . import extras as x
from . import voices as v
from .broker import RobotOffline
from .forward import TAIL_POINTS
from .guard import INTERNAL, Denied
from .robot import RobotError
from .tables import ACTIONS, PROPERTIES

log = logging.getLogger(__name__)
RETRY_AFTER = 1.1  # provider.Context.call's default per-key period, plus a margin

BASE = "mova_local"  # inferred: RULES §3 gives mova_local/<DID> as the example base topic; also the client id stem
DID_FILE = "discovery_did"  # inferred: last DID configs were published for, so a change can clear them (§3.1)
GATHER = 0.1  # s
TICK = 2.0  # inferred: seconds between availability/sensor checks and the longest wait for a packet
KEEPALIVE = 60  # inferred
CONNECT_TIMEOUT = 10.0  # inferred
BACKOFF_MAX = 30.0  # inferred: reconnect backoff 1, 2, 4 ... 30 s
ANTISCALANT = PROPERTIES["scale_inhibitor_left"]  # 31.2
RESET = ACTIONS["reset_scale_inhibitor"]  # 31/1
MAP_EDIT = ACTIONS["update_map_data"]  # 6/2 "ME"
# EXTRAS §4.2: suffix -> (name, (siid, aiid), in); mop again (in None) runs EXTRAS §4.3 instead
BUTTONS = {
    "voice_test_sound": ("Voice test sound", ACTIONS["play_sound"], []),
    "find_pet": ("Find pet", ACTIONS["start_custom"], [{"piid": 1, "value": 22}, {"piid": 10, "value": '{"findpet":""}'}]),
    "mop_again_dirty_areas": ("Mop again (dirty areas)", None, None),
    "cancel_mop_again": ("Cancel mop again", MAP_EDIT, [{"piid": 4, "value": '{"cr":0}'}]),
    "skip_current_area": ("Skip current area", MAP_EDIT, [{"piid": 4, "value": '{"skipclean":1}'}]),
}
SENSORS = {"schedules": "Schedules", "extra_zone_status": "Extra zone status",
           "second_clean_status": "Second clean status"}  # EXTRAS §4.5
SECOND_CLEAN = PROPERTIES["second_cleaning_status"]  # 27.8
AREA_STATUS = PROPERTIES["add_cleaning_area_status"]  # 27.10
AREA_RESULT = PROPERTIES["add_cleaning_area_result"]  # 27.11
STORED = "discovery_topics.json"  # ENTITIES E11: config topics published in the last session
INTERLOCK_TIMEOUT = 10.0  # inferred
RECHECK = 300.0  # seconds between id checks while the `all` set is blocked or the check failed
HISTORY_READ = 64  # inferred: newest stored 4.1 events read for cleaning_history (it shows 20)
MAP_SILENCE = 60.0  # ENTITIES §6.4: ask for a map again after this long without a live frame while cleaning
NO_SEGMENTS = {"completed_segments": None, "current_segment": None}
IMAGE_MAX = 1_000_000  # ENTITIES §6.6: bytes; a bigger image is not published (mqtt_codec.MAX_PACKET is 2 MiB)
# provider.py: what a provider entity may be, and which config keys the seam writes itself
PROVIDER_COMPONENTS = ("sensor", "binary_sensor", "switch", "select", "number", "text", "button", "camera")
PHOTO_EVENT = "{base}/event/photo/event"  # photo_export.py: one non-retained message per exported photo
PHOTO_EVENTS = ("pet", "obstacle", "album")  # album: album.py
SUFFIX = re.compile(r"(?!shadow_)[a-z0-9_]{1,64}")
SEAM_KEYS = {"unique_id", "default_entity_id", "object_id", "device", "platform", "~"}


def slug(name):
    """EXTRAS §4.1 <P>: lower case, runs outside a-z0-9 become _, trimmed."""
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


async def interlock(p, did):
    """ENTITIES E13: True when HA's entity registry has no sensor.<P>_state, or has it as this add-on's own MQTT
    entity. Anything else holds the ids. Fails closed on any error, timeout or a missing token."""
    token = say.ha_token()
    if not p or token is None:
        log.warning("all-set entities not published: no Home Assistant API token for the id check (E13)")
        return False
    entity = f"sensor.{p}_state"
    try:
        msg = await asyncio.wait_for(hass_ws.call(say.HA_WS, token, {"type": "config/entity_registry/get",
                                                                 "entity_id": entity}), INTERLOCK_TIMEOUT)
    except (*say.ERRORS, TimeoutError) as e:  # PermissionError (auth refused) is an OSError
        log.warning("all-set entities not published: the id check failed (%s); tried again in %.0f s",
                    type(e).__name__, RECHECK)
        return False
    entry, error = msg.get("result"), msg.get("error")
    if msg.get("success") is True and isinstance(entry, dict):
        if entry.get("platform") == "mqtt" and entry.get("unique_id") == f"{BASE}_{did}_state":
            log.info("%s is this add-on's own MQTT entity: all-set entities published", entity)
            return True
        log.error("all-set entities not published: %s is held by another entity in Home Assistant (remove the "
                  "integration's config entry first, ENTITIES §8); checked again every %.0f s", entity, RECHECK)
        return False
    if msg.get("success") is False and isinstance(error, dict) and error.get("code") == "not_found":
        return True
    log.warning("all-set entities not published: the id check got no usable answer; tried again in %.0f s", RECHECK)
    return False


def _seam_key(key):
    return not isinstance(key, str) or key in SEAM_KEYS or key.startswith("availability") or "topic" in key


class Discovery:
    def __init__(self, cfg, broker, robot, store, extras, voices=None, forward=None, ctx=None, photos=None):
        """ctx: the provider Context (provider.py), shared with web; without one, no providers (0.1.9).
        photos: the photo_export.PhotoExport when `photo_export` is on: its image and event entities."""
        self.photos = photos
        self.cfg, self.broker, self.robot, self.store, self.extras, self.voices = cfg, broker, robot, store, extras, voices
        self.forward = forward  # saved map (upload /9) and newest live frame (ENTITIES §6)
        self._map = (None, None)  # (saved-map Frame, SavedMap or None built from it)
        self._clean = (None, None)  # (SavedMap it was built from, cleaned SavedMap or None): map_clean camera
        self._clean_busy = False  # its cleanup thread runs
        self._clean_stop = threading.Event()  # stop(): the cleanup gives up at its next step
        self._cleaning, self._quiet_since, self._seen = False, 0.0, None  # §6.4 map request timing
        self._packs = []  # voice catalogue as of the last configs(): the select's options
        self._resend = False  # republish the select state after an install (EXTRAS §5.2 step 6)
        self._task = None
        self._tasks = set()
        self._connected = False
        self._changed = asyncio.Event()
        robot.changed = self._changed.set
        self._mode = None  # this session's `all` set: None (off), "shadow" (E12) or "real"
        self._history = None  # stored 4.1 events, newest first; None = read again
        self._failed = set()  # (state part, error type) already logged once
        self.ctx = ctx if ctx is not None else Context(robot)
        self.commands = self.ctx.commands  # the one rate limiter, shared with provider routes
        self.commands.rooms, self.commands.saved_map_id = self._room_ids, self._select_map_id
        self.commands.segments = self._segment_rooms
        self._entities = {}  # provider suffix -> component, as of the last provider_configs()
        for p in self.ctx.providers:
            for key in getattr(p, "commands", {}):
                component, _, suffix = key.partition("/") if isinstance(key, str) else ("", "", "")
                if component not in PROVIDER_COMPONENTS or not SUFFIX.fullmatch(suffix):
                    raise ValueError(f"provider command key {key!r} is not <component>/<suffix>")

    def start(self):
        self.robot.on_event(self._on_event)
        self._task = asyncio.get_running_loop().create_task(self._run())

    def _on_event(self, siid, eiid, arguments):
        if (siid, eiid) == (4, 1):
            self._history = None  # a cleaning record: cleaning_history reads the store again

    async def stop(self):
        await self.commands.stop()
        self._clean_stop.set()  # cancelling does not end a thread, and asyncio.run waits for it
        for t in [self._task, *self._tasks]:
            if t is not None:
                t.cancel()
        await asyncio.gather(*[t for t in [self._task, *self._tasks] if t is not None], return_exceptions=True)

    # map (ENTITIES §6)

    def saved(self):
        """SavedMap of forward's saved-map frame, built again only when that frame changes (upload /9's stat key)."""
        frame = self.forward.saved_map() if self.forward is not None else None
        if frame is self._map[0]:
            return self._map[1]
        old, new = self._map[1], None
        if frame is not None:
            try:
                new = mapimg.build(frame, self.cfg.map_layout or None, datetime.now(timezone.utc).isoformat())
            except Exception as e:  # robot data: a map the model cannot read must not stop discovery
                log.warning("saved map not usable: %s", type(e).__name__)
        if new is not None and old is not None and new.png == old.png:
            new = dataclasses.replace(new, updated_at=old.updated_at)  # same picture: the page keeps its image
        if new is not None and len(new.png) > IMAGE_MAX:
            log.warning("map image of %d bytes is over the %d byte cap; camera left unavailable", len(new.png), IMAGE_MAX)
        self._map = (frame, new)
        return new

    def _room_ids(self):
        saved = self._map[1]
        return None if saved is None else {int(k) for k in saved.rooms}

    def _segment_rooms(self):
        """§2.3: HA segment id -> room id of the saved map, or None."""
        saved = self._map[1]
        return None if saved is None else {k: r["room_id"] for k, r in mapimg.ha_segments(saved).items()}

    def _select_map_id(self):
        """PROTOCOL §9: the saved map id to select before a room clean, when the option is on."""
        saved = self._map[1]
        return saved.map_id if saved is not None and self.cfg.select_saved_map_before_room_clean else None

    def saved_clean(self):
        """The cleaned SavedMap for the map_clean camera (reflection artefacts removed), or None. Built again only when
        the saved map itself changes, in a thread and one at a time: the first tick after it takes the newest map, so
        nothing queues. Until then the last cleaned picture stays, unless it is of another map."""
        saved = self.saved()
        if saved is None:
            return None
        if self._clean[0] is not saved and not self._clean_busy:
            self._clean_busy = True
            self._spawn(self._build_clean(self._map[0], saved))
        clean = self._clean[1]
        return clean if clean is not None and clean.map_id == saved.map_id else None

    async def _build_clean(self, frame, saved):
        """A cleanup fault leaves the cleaned camera offline and never disturbs the raw camera."""
        clean = None
        try:
            _, image = mapimg.decode_cells(frame.pixels, saved.layout)
            built = await asyncio.to_thread(mapimg.build_clean, saved, image, saved.updated_at, self._clean_stop)
            clean = built[0] if built is not None else None
        except Exception as e:  # robot data: a map the cleanup cannot handle must not stop discovery
            log.warning("map cleanup not usable: %s", type(e).__name__)
        finally:
            self._clean_busy = False
        self._clean = (saved, clean)

    def _map_tick(self, cleaning, now):
        """§6.4: one request on entering cleaning, another after MAP_SILENCE without a live frame while cleaning.
        Sent as the request_map command, so its 3 s limit and its one-waiting-request rule apply."""
        live = self.forward.live if self.forward is not None else None
        if live is not self._seen:
            self._seen, self._quiet_since = live, now
        if cleaning and (not self._cleaning or now - self._quiet_since >= MAP_SILENCE):
            self._quiet_since = now
            self.commands.send_command(b"request_map")
        self._cleaning = cleaning

    # topics and payloads

    def _device(self, did):
        # inferred: entity names, manufacturer and icon; RULES §3 lists only the device block's fields
        device = {"identifiers": [f"{BASE}_{did}"], "name": self.cfg.device_name, "manufacturer": self.cfg.manufacturer,
                  "model": self.cfg.device_model}
        if self.robot.firmware:
            device["sw_version"] = self.robot.firmware
        return device

    def configs(self, did):
        """Retained discovery configs: {topic: payload dict}. The extras entities, plus this session's `all` set."""
        out = self._extras_configs(did)
        if self._mode is not None:
            out.update(self.all_configs(did, self._mode == "shadow"))
            out.update(self.provider_configs(did, self._mode == "shadow"))
        return out

    def _built_in_suffixes(self):
        return {*ent.SENSORS, *ent.BUTTONS, *ent.SELECTS, "vacuum", "auto_mount_mop", "problem", "map", "map_clean",
                "antiscalant", "reset_antiscalant", "voice_pack", "last_photo", "photo", *BUTTONS, *SENSORS}

    def _provider_name(self, p):
        return str(getattr(p, "name", type(p).__name__))[:32]

    def provider_configs(self, did, shadow):
        """Configs of the providers' entities (provider.py); a bad or clashing entity is skipped and logged once."""
        base, prefix, p = f"{BASE}/{did}", self.cfg.discovery_prefix, slug(self.cfg.device_name)
        device, mark = self._device(did), "shadow_" if shadow else ""
        taken, out, entities = self._built_in_suffixes(), {}, {}
        for provider in self.ctx.providers:
            name = self._provider_name(provider)
            with self._part(f"provider {name}"):
                commands = getattr(provider, "commands", {})
                for component, suffix, config in provider.configs(self.ctx):
                    if component not in PROVIDER_COMPONENTS or not isinstance(suffix, str) \
                            or not SUFFIX.fullmatch(suffix) or suffix in taken or not isinstance(config, dict) \
                            or any(_seam_key(k) for k in config):
                        self._once(f"provider {name} entity", f"{component}/{str(suffix)[:64]} skipped")
                        continue
                    taken.add(suffix)
                    entities[suffix] = component
                    uid = f"{BASE}_{did}_{mark}{suffix}"
                    cfg = {**config, "unique_id": uid, **({"default_entity_id": f"{component}.{p}_{mark}{suffix}"} if p else {}),
                           "availability": [{"topic": f"{base}/availability"}, {"topic": f"{base}/avail/{suffix}"}],
                           "availability_mode": "all", "device": device}
                    if component == "camera":
                        cfg["topic"] = f"{base}/camera/{suffix}/image"
                    elif component != "button":
                        cfg["state_topic"] = f"{base}/{component}/{suffix}/state"
                    if component != "button":
                        cfg["json_attributes_topic"] = f"{base}/{component}/{suffix}/attributes"
                    if f"{component}/{suffix}" in commands:
                        cfg["command_topic"] = f"{base}/{component}/{suffix}/{'press' if component == 'button' else 'set'}"
                        if component == "button":
                            cfg["payload_press"] = "press"
                    out[f"{prefix}/{component}/{uid}/config"] = cfg
        self._entities = entities
        return out

    def _once(self, part, what):
        if (part, what) not in self._failed:
            self._failed.add((part, what))
            log.warning("%s: %s (see provider.py for the rules)", part, what)

    def _extras_configs(self, did):
        base, prefix = f"{BASE}/{did}", self.cfg.discovery_prefix
        common = {"availability_topic": f"{base}/availability", "device": self._device(did)}
        p = slug(self.cfg.device_name)

        def pinned(component, suffix):  # EXTRAS §4.1: ids pinned with default_entity_id
            pin = {"default_entity_id": f"{component}.{p}_{suffix}"} if p else {}
            return {"unique_id": f"{BASE}_{did}_{suffix}", **pin}
        out = {
            f"{prefix}/sensor/{BASE}_{did}_antiscalant/config": {
                "name": "Antiscalant", "unique_id": f"{BASE}_{did}_antiscalant",
                "state_topic": f"{base}/sensor/antiscalant/state", "unit_of_measurement": "%",
                "state_class": "measurement", "icon": "mdi:water-opacity", **common},
            f"{prefix}/button/{BASE}_{did}_reset_antiscalant/config": {
                "name": "Reset antiscalant", "unique_id": f"{BASE}_{did}_reset_antiscalant",
                "command_topic": f"{base}/button/reset_antiscalant/press", "payload_press": "press", **common},
        }
        for suffix, (name, _, _) in BUTTONS.items():
            out[f"{prefix}/button/{BASE}_{did}_{suffix}/config"] = {
                "name": name, **pinned("button", suffix), "command_topic": f"{base}/button/{suffix}/press",
                "payload_press": "press", **common}
        for suffix, name in SENSORS.items():
            out[f"{prefix}/sensor/{BASE}_{did}_{suffix}/config"] = {
                "name": name, **pinned("sensor", suffix), "state_topic": f"{base}/sensor/{suffix}/state",
                "json_attributes_topic": f"{base}/sensor/{suffix}/attributes", **common}
        self._packs = v.catalogue() if self.voices is not None else []
        if self._packs:  # EXTRAS §4.6: only with at least one pack that has a file
            out[f"{prefix}/select/{BASE}_{did}_voice_pack/config"] = {
                "name": "Voice pack", **pinned("select", "voice_pack"), "command_topic": f"{base}/select/voice_pack/set",
                "state_topic": f"{base}/select/voice_pack/state", "options": [e["label"] for e in self._packs], **common}
        return out

    def all_configs(self, did, shadow):
        """ENTITIES §5 configs (E2, E3, E6, E8, E12). Shadow ids carry `shadow` in front of the suffix."""
        base, prefix, p = f"{BASE}/{did}", self.cfg.discovery_prefix, slug(self.cfg.device_name)
        device, mark = self._device(did), "shadow_" if shadow else ""
        out = {}

        def add(component, suffix, cfg, extra_availability=False):
            uid = f"{BASE}_{did}_{mark}{suffix}"
            eid = f"vacuum.{p}{'_shadow' if shadow else ''}" if component == "vacuum" else f"{component}.{p}_{mark}{suffix}"
            avail = {"availability": [{"topic": f"{base}/availability"}, {"topic": f"{base}/avail/{suffix}"}],
                     "availability_mode": "all"} if extra_availability else {"availability_topic": f"{base}/availability"}
            out[f"{prefix}/{component}/{uid}/config"] = {
                **cfg, "unique_id": uid, **({"default_entity_id": eid} if p else {}), **avail, "device": device}

        for suffix, (name, unit, dclass, sclass, attributes) in ent.SENSORS.items():
            cfg = {"name": name, "state_topic": f"{base}/sensor/{suffix}/state"}
            if attributes:
                cfg["json_attributes_topic"] = f"{base}/sensor/{suffix}/attributes"
            for key, value in (("unit_of_measurement", unit), ("device_class", dclass), ("state_class", sclass)):
                if value:
                    cfg[key] = value
            add("sensor", suffix, cfg, suffix in ent.EXTRA_AVAILABILITY)
        add("vacuum", "vacuum", {
            "name": None, "state_topic": f"{base}/vacuum/state", "command_topic": f"{base}/vacuum/command",
            "set_fan_speed_topic": f"{base}/vacuum/set_fan_speed", "fan_speed_list": list(ent.FAN_SPEEDS),
            "send_command_topic": f"{base}/vacuum/send_command", "json_attributes_topic": f"{base}/vacuum/attributes",
            "clean_segments_command_topic": f"{base}/vacuum/clean_segments",  # §2.3 vacuum.clean_area
            "supported_features": ["start", "pause", "stop", "return_home", "locate", "status", "fan_speed",
                                   "send_command"]})
        for suffix, name in ent.BUTTONS.items():
            add("button", suffix, {"name": name, "command_topic": f"{base}/button/{suffix}/press",
                                   "payload_press": "press"}, True)
        for suffix, (name, _) in ent.SELECTS.items():
            add("select", suffix, {"name": name, "options": list(ent.select_options(suffix, self.cfg.device_model)), "state_topic": f"{base}/select/{suffix}/state",
                                   "command_topic": f"{base}/select/{suffix}/set",
                                   "json_attributes_topic": f"{base}/select/{suffix}/attributes"}, True)
        add("switch", "auto_mount_mop", {
            "name": "Auto Mop Mounting", "state_topic": f"{base}/switch/auto_mount_mop/state",
            "command_topic": f"{base}/switch/auto_mount_mop/set", "payload_on": "on", "payload_off": "off",
            "json_attributes_topic": f"{base}/switch/auto_mount_mop/attributes"})
        add("binary_sensor", "problem", {
            "name": "Problem", "device_class": "problem", "state_topic": f"{base}/binary_sensor/problem/state",
            "payload_on": "on", "payload_off": "off", "json_attributes_topic": f"{base}/binary_sensor/problem/attributes"})
        add("camera", "map", {"name": "Current Map", "topic": f"{base}/camera/map/image",
                              "json_attributes_topic": f"{base}/camera/map/attributes"}, True)  # §6.6
        if self.cfg.map_clean:  # mapclean.py
            add("camera", "map_clean", {"name": "Current Map (cleaned)", "topic": f"{base}/camera/map_clean/image",
                                        "json_attributes_topic": f"{base}/camera/map_clean/attributes"}, True)
        if self.photos is not None:  # photo_export.py
            add("image", "last_photo", {"name": "Last photo", "image_topic": f"{base}/image/last_photo/image",
                                        "content_type": "image/jpeg", "icon": "mdi:image-search",
                                        "json_attributes_topic": f"{base}/image/last_photo/attributes"})
            add("event", "photo", {"name": "Photo", "state_topic": PHOTO_EVENT.format(base=base),
                                   "event_types": list(PHOTO_EVENTS), "icon": "mdi:camera-iris"})
        return out

    @contextlib.contextmanager
    def _part(self, name):
        """A state part that raises on robot data is skipped and logged once (type only); the rest goes on."""
        try:
            yield
        except Exception as e:
            if (name, type(e).__name__) not in self._failed:
                self._failed.add((name, type(e).__name__))
                log.warning("state of %s skipped: %s from a robot value", name, type(e).__name__)

    def all_states(self, did):
        """ENTITIES §5 states, attributes and extra availability: {topic: bytes}."""
        base, c = f"{BASE}/{did}", self.robot.cache
        if self._history is None:
            self._history = self.store.read_events(limit=HISTORY_READ, siid=4, eiid=1)
        out = {}
        room, segments = None, NO_SEGMENTS
        with self._part("map"):
            room, segments = self._map_states(base, c, out)
        with self._part("sensors"):
            self._sensor_states(base, c, room, out)
        with self._part("problem"):
            state, attributes = ent.problem(c)
            if state is not None:
                out[f"{base}/binary_sensor/problem/state"] = state.encode()
                out[f"{base}/binary_sensor/problem/attributes"] = _json(attributes)
        with self._part("vacuum"):
            state, attributes = ent.vacuum(c, segments["completed_segments"], segments["current_segment"],
                                           self.cfg.device_model)
            saved = self._map[1]
            if state is not None and saved is not None and saved.rooms:  # §2.3: HA keeps the last non-empty list
                state = {**state, "segments": {k: r["name"] for k, r in mapimg.ha_segments(saved).items()}}
            if state is not None:
                out[f"{base}/vacuum/state"] = _json(state)
            out[f"{base}/vacuum/attributes"] = _json(attributes)
        for suffix in ent.BUTTONS:
            with self._part(suffix):
                out[f"{base}/avail/{suffix}"] = b"online" if ent.button_available(c, suffix) else b"offline"
        for suffix in ent.SELECTS:
            with self._part(suffix):
                key, value = ent.select(c, suffix, self.cfg.device_model)
                if key is not None:
                    out[f"{base}/select/{suffix}/state"] = key.encode()
                    out[f"{base}/select/{suffix}/attributes"] = _json({"value": value})
                out[f"{base}/avail/{suffix}"] = b"online" if ent.select_available(c, suffix) else b"offline"
        if self.photos is not None and self.photos.last is not None:
            jpeg, sidecar = self.photos.last
            if len(jpeg) <= IMAGE_MAX:  # retained, so HA shows it again after a restart
                out[f"{base}/image/last_photo/image"] = jpeg
                out[f"{base}/image/last_photo/attributes"] = _json(sidecar)
        with self._part("auto_mount_mop"):
            state, attributes = ent.switch(c)
            if state is not None:
                out[f"{base}/switch/auto_mount_mop/state"] = state.encode()
                out[f"{base}/switch/auto_mount_mop/attributes"] = _json(attributes)
        return out

    def _map_states(self, base, c, out):
        """Camera image, attributes and availability into out; returns (room under the robot, vacuum segments)."""
        saved, live = self.saved(), self.forward.live if self.forward is not None else None
        dock, task = ent.on_dock(c), ent.task_open(c)
        room, segments = None, NO_SEGMENTS
        out[f"{base}/avail/map"] = b"offline"
        if saved is not None:
            name, attributes = mapimg.current_room_sensor(saved, live, dock)
            room = None if name is None else (attributes["room_id"], name)
            segments = mapimg.vacuum_attributes(saved, live, dock, task)
            attributes = mapimg.camera_attributes(saved, live, dock, task)
            if self.forward is not None:  # the newest points only (ENTITIES §6.7); the rest from GET /api/map/path
                attributes["live_path"] = self.forward.path_view(tail=TAIL_POINTS)
            out[f"{base}/camera/map/attributes"] = _json(attributes)
            if len(saved.png) <= IMAGE_MAX:  # the session's sent-dedupe publishes it again only when the bytes change
                out[f"{base}/camera/map/image"] = saved.png
                out[f"{base}/avail/map"] = b"online"
        if self.cfg.map_clean:
            out[f"{base}/avail/map_clean"] = b"offline"
            clean = self.saved_clean()
            if clean is not None and len(clean.png) <= IMAGE_MAX:
                out[f"{base}/camera/map_clean/attributes"] = _json(mapimg.camera_attributes(clean, live, dock, task))
                out[f"{base}/camera/map_clean/image"] = clean.png
                out[f"{base}/avail/map_clean"] = b"online"
        return room, segments

    def _sensor_states(self, base, c, room, out):
        for suffix, (state, attributes, available) in ent.sensors(c, self._history, room).items():
            if state is not None:
                out[f"{base}/sensor/{suffix}/state"] = state.encode()
                if ent.SENSORS[suffix][4]:
                    out[f"{base}/sensor/{suffix}/attributes"] = _json(attributes)
            if suffix in ent.EXTRA_AVAILABILITY:
                out[f"{base}/avail/{suffix}"] = b"online" if available else b"offline"

    def routes(self, did):
        """Command topics of the `all` set -> handler(payload). Subscribed at QoS 0; retained messages dropped."""
        base, cmd = f"{BASE}/{did}", self.commands
        out = {f"{base}/vacuum/command": cmd.vacuum, f"{base}/vacuum/set_fan_speed": cmd.fan_speed,
               f"{base}/vacuum/send_command": cmd.send_command, f"{base}/vacuum/clean_segments": cmd.clean_segments,
               f"{base}/switch/auto_mount_mop/set": cmd.switch}
        for suffix in ent.SELECTS:
            out[f"{base}/select/{suffix}/set"] = lambda payload, suffix=suffix: cmd.select(suffix, payload)
        for suffix in ent.BUTTONS:
            out[f"{base}/button/{suffix}/press"] = \
                lambda payload, suffix=suffix: cmd.press(suffix) if payload == b"press" else None
        for provider in self.ctx.providers:
            for key, handler in getattr(provider, "commands", {}).items():
                button = key.startswith("button/")
                topic = f"{base}/{key}/{'press' if button else 'set'}"
                if topic not in out:  # a built-in command topic is never taken over
                    out[topic] = lambda payload, h=handler, button=button, key=key: \
                        None if button and payload != b"press" else self._spawn(self._provider_command(key, h, payload))
        return out

    async def _provider_command(self, key, handler, payload):
        try:
            try:
                await handler(self.ctx, payload)
            except RateLimited:
                # live 06/12: a quick on-then-off left HA showing a state the robot never got; one retry after the
                # per-key period (1 s) sends it. A second refusal (global cap) is logged as before.
                await asyncio.sleep(RETRY_AFTER)
                await handler(self.ctx, payload)
        except Exception as e:  # E10: the type only, never the payload
            log.warning("provider command %s failed: %s", key, type(e).__name__)

    def states(self, did):
        """Retained state values to publish now: {topic: bytes}."""
        base = f"{BASE}/{did}"
        out = {f"{base}/availability": b"online" if self.broker.robot_online else b"offline"}
        if self._mode is not None:
            out.update(self.all_states(did))
            self._provider_states(base, out)
        with self._part("extras"):
            self._extras_states(base, out)
        # #12: attributes first, so an HA state trigger sees the new attributes with the new state (stable sort)
        return dict(sorted(out.items(), key=lambda item: not item[0].endswith("/attributes")))

    def _provider_states(self, base, out):
        for provider in self.ctx.providers:
            with self._part(f"provider {self._provider_name(provider)}"):
                for suffix, (state, attributes, available) in provider.states(self.ctx).items():
                    component = self._entities.get(suffix)
                    if component is None:
                        continue  # not (or not yet) an entity of this provider
                    if state is not None and component != "button":
                        topic = f"{base}/camera/{suffix}/image" if component == "camera" else \
                            f"{base}/{component}/{suffix}/state"
                        out[topic] = state if isinstance(state, bytes) else str(state).encode()
                    if attributes is not None and component != "button":
                        out[f"{base}/{component}/{suffix}/attributes"] = _json(attributes)
                    out[f"{base}/avail/{suffix}"] = b"online" if available else b"offline"

    def _extras_states(self, base, out):
        value = self.robot.cache.get(ANTISCALANT)
        if value is not None and type(value[0]) is int:  # robot data: only a plain number is shown (R5)
            out[f"{base}/sensor/antiscalant/state"] = str(value[0]).encode()
        for suffix, (state, attributes) in self.sensors().items():
            if state is not None:  # EXTRAS §4.5: an unknown value publishes no state
                out[f"{base}/sensor/{suffix}/state"] = state.encode()
                out[f"{base}/sensor/{suffix}/attributes"] = json.dumps(attributes, separators=(",", ":")).encode()
        active = self.robot.cache.get(v.VOICE_ID, (None,))[0]
        if self._packs and isinstance(active, str):  # EXTRAS §5.2: 7.2 unknown publishes no state
            # "None" is HA's MQTT select payload for an unknown option
            label = next((e["label"] for e in self._packs if e["key"].upper() == active.upper()), "None")
            out[f"{base}/select/voice_pack/state"] = label.encode()
        return out

    def sensors(self):
        """EXTRAS §4.5: {suffix: (state or None, attributes)} from the cache. Never raises (decode does not)."""
        def number(key):  # robot data: only a plain int counts as known (R5)
            value = self.robot.cache.get(key, (None,))[0]
            return value if type(value) is int else None
        schedules = self.robot.cache.get(x.SCHEDULE, (None,))[0]
        rows = [x.decode(e) for e in x.entries(schedules)] if isinstance(schedules, str) else None
        second, status, result = number(SECOND_CLEAN), number(AREA_STATUS), number(AREA_RESULT)
        zone = ({1: "going to extra area", 2: "cleaning extra area"}.get(status)
                or {1: "extra area unreachable", 2: "extra cleaning completed"}.get(result)
                or ("idle" if status is not None or result is not None else None))
        return {
            "schedules": (None if rows is None else str(len(rows)), {"schedules": rows, "robot": self.cfg.device_name}),
            "extra_zone_status": (zone, {"status": status, "result": result}),
            "second_clean_status": (None if second is None else "running" if second == 1 else "idle", {"value": second}),
        }

    # connection

    async def _run(self):
        delay = 1.0
        while True:
            did = self.broker.did
            if did is None:  # §3.1: never build discovery before the DID is known
                await asyncio.sleep(TICK)
                continue
            self._connected = False
            try:
                await self._session(did)
            except (OSError, EOFError, ValueError, TimeoutError) as e:  # ProtocolError is a ValueError
                log.warning("HA MQTT connection failed (%s); retry in %.0f s", type(e).__name__, delay)
            except Exception as e:  # never let anything end discovery for good (audit 6)
                log.warning("discovery session ended by %s; retry in %.0f s", type(e).__name__, delay)
            delay = 1.0 if self._connected else delay  # a session that got in starts the backoff over
            await asyncio.sleep(delay)
            delay = min(delay * 2, BACKOFF_MAX)

    async def _session(self, did):
        c = self.cfg
        # inferred: plain TCP; RULES §2 has no TLS option for HA's broker (port 1883 default)
        r, w = await asyncio.wait_for(asyncio.open_connection(c.mqtt_host, c.mqtt_port), CONNECT_TIMEOUT)
        conn = _Conn(r, w)
        try:
            base = f"{BASE}/{did}"
            w.write(m.build_connect(f"{BASE}_{did}", c.mqtt_username or None, c.mqtt_password or None, KEEPALIVE,
                                    will_topic=f"{base}/availability", will_message=b"offline", will_retain=True))
            ack = await conn.recv(CONNECT_TIMEOUT)
            if not isinstance(ack, m.Connack) or ack.return_code != 0:
                raise ConnectionError("HA MQTT broker refused the connection")  # never log the credentials (R6)
            self._connected = True
            self._clear_old(conn, did)
            stored = self._stored()
            self._mode = await self._all_mode(did, stored)
            loop = asyncio.get_running_loop()
            recheck = loop.time() + RECHECK if self._mode is None and self.cfg.discovery_set == "all" else None
            cleared = False
            presses = {f"{base}/button/{s}/press": s for s in ("reset_antiscalant", *BUTTONS)}
            conn.send(m.build_subscribe(1, [(t, 0) for t in presses]))  # QoS 0: a redelivered press must not run twice
            select, selectable = f"{base}/select/voice_pack/set", False
            routes = self.routes(did) if self._mode is not None else {}
            if routes:  # ENTITIES §7.5: QoS 0, its own SUBSCRIBE so the extras one stays as it was
                conn.send(m.build_subscribe(3, [(t, 0) for t in routes]))
            sent, firmware, provider_cfgs, published = {}, object(), {}, set()
            last_out = loop.time()
            while True:
                if recheck is not None and loop.time() >= recheck:  # E13: blocked or failed, asked again
                    self._mode = await self._all_mode(did, stored)
                    recheck = loop.time() + RECHECK if self._mode is None else None
                    if self._mode is not None:
                        routes = self.routes(did)
                        conn.send(m.build_subscribe(3, [(t, 0) for t in routes]))
                        firmware = object()  # publish the configs again, now with the `all` set
                pcfgs = {}
                if self._mode is not None and self.ctx.providers:
                    with self._part("provider configs"):
                        pcfgs = self.provider_configs(did, self._mode == "shadow")
                # E11 waits for the robot's first full read when providers exist: their entities follow the cache
                sweep = not cleared and (self._mode is None or not self.ctx.providers or self.robot.polled)
                # the device block carries the firmware version; provider entities appear as the cache fills
                if firmware != self.robot.firmware or pcfgs != provider_cfgs or sweep:
                    firmware, provider_cfgs = self.robot.firmware, pcfgs
                    configs = self.configs(did)
                    if sweep:  # E11: stale configs are emptied before anything new is published
                        for topic in sorted(set(stored) - set(configs)):
                            conn.publish(topic, b"")
                        cleared = True
                    for topic, payload in configs.items():
                        conn.publish(topic, json.dumps(payload, separators=(",", ":")).encode())
                    self.store.write_atomic(DID_FILE, did.encode())
                    # every topic of this session (one dropped since is swept at the next start), plus the stored
                    # ones while they wait for the sweep
                    published |= set(configs)
                    kept = published if cleared else published | set(stored)
                    self.store.write_atomic(STORED, json.dumps(sorted(kept)).encode())
                    last_out = loop.time()
                    if self._packs and not selectable:
                        conn.send(m.build_subscribe(2, [(select, 0)]))
                        selectable = True
                if self._mode is not None:
                    with self._part("map request"):
                        vacuum = ent.vacuum(self.robot.cache)[0]
                        self._map_tick(vacuum is not None and vacuum["state"] == "cleaning", loop.time())
                if self._resend:
                    self._resend = False
                    sent.pop(f"{base}/select/voice_pack/state", None)
                for topic, payload in self.states(did).items():
                    if sent.get(topic) != payload:
                        conn.publish(topic, payload)
                        sent[topic] = payload
                        last_out = loop.time()
                while self._mode is not None and self.photos is not None and self.photos.events:
                    # not retained: HA's MQTT event ignores retained messages, and a reconnect must not fire again
                    conn.send(m.build_publish(PHOTO_EVENT.format(base=base), _json(self.photos.events.popleft()), 0,
                                              None, retain=False))
                    last_out = loop.time()
                if loop.time() - last_out > KEEPALIVE / 2:
                    conn.send(m.build_pingreq())
                    last_out = loop.time()
                await w.drain()
                try:
                    pkt = await conn.recv(TICK, self._changed)
                except TimeoutError:
                    continue
                if pkt is None:  # woken by the robot: values that arrive together go out together
                    await asyncio.sleep(GATHER)
                    self._changed.clear()
                    continue
                if isinstance(pkt, m.Publish) and pkt.topic in presses and not pkt.retain and pkt.payload == b"press":
                    self._spawn(self._press(presses[pkt.topic]))  # a retained "press" is stale and ignored
                elif isinstance(pkt, m.Publish) and pkt.topic == select and selectable and not pkt.retain:
                    self._spawn(self._select(pkt.payload))  # a retained selection is stale and ignored
                elif isinstance(pkt, m.Publish) and pkt.topic in routes and not pkt.retain:
                    with self._part("command"):
                        routes[pkt.topic](pkt.payload)  # E9: a retained command is stale and ignored
        finally:
            w.close()

    def _clear_old(self, conn, did):
        """§3.1: if the DID changed, empty the old retained configs before publishing new ones."""
        file = self.store.root / DID_FILE
        old = file.read_text().strip() if file.exists() else ""
        if old and old != did and re.fullmatch(r"-?[0-9]{1,20}", old):
            for topic in self.configs(old):
                conn.publish(topic, b"")
            log.info("discovery configs of the previous device id cleared")

    def _stored(self):
        """E11: config topics of the last session. Only well-formed config topics under our prefix are trusted."""
        file = self.store.root / STORED
        try:
            topics = json.loads(file.read_text()) if file.exists() else []
        except (OSError, ValueError):
            log.warning("stored discovery topic list unreadable; nothing cleared")
            return []
        prefix = re.escape(self.cfg.discovery_prefix)
        pattern = re.compile(rf"{prefix}/[a-z_]{{1,32}}/{BASE}_-?[0-9]{{1,20}}_[a-z0-9_]{{1,64}}/config")
        return [t for t in topics if isinstance(t, str) and pattern.fullmatch(t)] if isinstance(topics, list) else []

    async def _all_mode(self, did, stored):
        if self.cfg.discovery_set != "all":
            return None
        if getattr(self.cfg, "discovery_shadow", False):
            return "shadow"
        if set(self.all_configs(did, False)) & set(stored):
            return "real"  # E13: the real ids were published by this add-on before
        if not getattr(self.cfg, "entity_id_check", True):
            return "real"  # E13 turned off (plain Docker): the user checked sensor.<P>_state by hand
        return "real" if await interlock(slug(self.cfg.device_name), did) else None

    def _spawn(self, coro):
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _press(self, suffix):
        if suffix == "reset_antiscalant":
            return await self._reset()
        if suffix == "mop_again_dirty_areas":
            return await self.extras.mop_again()
        _, (siid, aiid), ins = BUTTONS[suffix]
        try:
            result = await self.robot.call("action", {"siid": siid, "aiid": aiid, "in": ins}, origin=INTERNAL)
            code = result.get("code", 0) if isinstance(result, dict) else None
            log.info("button %s pressed, robot answered code %.16r", suffix, code)  # EXTRAS §4.2: code only
        except (Denied, RobotOffline, RobotError, TimeoutError) as e:
            log.warning("button %s failed: %s", suffix, type(e).__name__)

    async def _select(self, payload):
        try:
            await self.voices.install(payload.decode("utf-8"))
        except UnicodeDecodeError:
            log.info("voice pack select: payload is not UTF-8; ignored")
        finally:
            self._resend = True

    async def _reset(self):
        try:
            result = await self.robot.call("action", {"siid": RESET[0], "aiid": RESET[1], "in": []}, origin=INTERNAL)
            if isinstance(result, dict) and result.get("code", 0) != 0:
                log.warning("antiscalant reset refused by the robot, code %.16r", result.get("code"))
                return
            await self.robot.get_properties([PROPERTIES["scale_inhibitor_time_left"], ANTISCALANT])  # inferred: refresh
        except (Denied, RobotOffline, RobotError, TimeoutError) as e:
            log.warning("antiscalant reset failed: %s", type(e).__name__)


def _json(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()


class _Conn:
    def __init__(self, reader, writer):
        self.reader, self.writer, self.buf, self.queue = reader, writer, b"", []

    def send(self, data):
        self.writer.write(data)

    def publish(self, topic, payload):
        # RULES §3: retained. inferred: QoS 0; every value is republished after a reconnect anyway
        self.writer.write(m.build_publish(topic, payload, 0, None, retain=True))

    async def recv(self, timeout, wake=None):
        """The next packet, or None once the event `wake` is set."""
        while not self.queue:
            if wake is None:
                data = await asyncio.wait_for(self.reader.read(65536), timeout)
            else:
                read, woken = asyncio.ensure_future(self.reader.read(65536)), asyncio.ensure_future(wake.wait())
                try:
                    await asyncio.wait((read, woken), timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    woken.cancel()
                    if not read.done():
                        read.cancel()  # StreamReader.read takes nothing from its buffer when cancelled
                if not read.done():
                    if wake.is_set():
                        return None
                    raise TimeoutError
                data = read.result()
            if not data:
                raise EOFError("HA MQTT broker closed the connection")
            packets, self.buf = m.parse(self.buf + data)
            self.queue.extend(packets)
        return self.queue.pop(0)
