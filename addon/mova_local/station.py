"""PHASE2 F2: station cycle buttons, clear warning, consumable reset buttons and the read-only sensors of A8, as one
provider (provider.py).

Wiring (slice W, __main__.py), one line in the providers list:
    station.Station(robot)        # robot: the Robot; only its dev_start `firmware` is read (firmware_version)

What it publishes (existence rule, PHASE2 §A: an entity only once the robot answered its property with a value):
- Buttons, class M (§A4 station table, action 4/4 piid 10): manual_dust_bag_drying ("14,1" start, "14,0" stop; a
  running mop drying is stopped first with "3,0", as upstream), water_tank_draining ("7,1"), base_station_cleaning
  ("5,1"; stop it with vacuum.stop, which sends 4/2 while 4.7 is station cleaning [inferred]).
- clear_warning, class H: 4.60 = 0 after a drainage, else action 4/3 piid 10 = "[<code>]" for a warning the app can
  clear, else 4.41 = 1 for low water.
- acknowledge_self_clean_error, class H (phase 3, settings.md StationCleanPage): 28.32 = 0, available only while
  28.32 is not 0.
- reset_<part>, class X (§A7, §B4 X reset row): action <siid>/1 with in []; disabled by default, entity category
  config, one press per 60 s per button; the part's percent and hours are read fresh and logged before the press
  and read again after it.
- Sensors (§A8): dust_bag_drying_status, dust_bag_drying_left, dust_collection, relocation_status, status (4.1),
  task_type, stream_status, firmware_version, mapping_time, washing_what; binary sensors charging_state,
  lds_status, maintenance (a part at or below 5 %, as upstream). Percent and hours sensors of the PARTS that
  entities.py and the extras don't cover, named as their properties, once the part was counted above 0 (#12).
No route and no send_command. base_station_self_repair (a siid 99 `bittest` write) is class N: nothing here builds
it. Already published elsewhere, so not here: reset_antiscalant (31/1), start_auto_empty, self_clean, manual_drying.
Left out: empty_water_tank ("9,1", [absent]: no property to apply the existence rule to); cruising_history
(upstream builds it from cloud events of 4.5, which this add-on does not keep) [unpinned].

Logs carry codes only (E10), except the reset counters, which §B4 asks for.
Sources: Tasshack dreame-vacuum v2.0.3 (MIT), cited per row as [T file:line].
"""
import asyncio
import logging
import math
import time

from . import entities as ent
from . import tables as t
from .provider import RateLimited

log = logging.getLogger(__name__)

RESET_PERIOD = 60.0  # §B4: one press per 60 s per reset button
MAINTENANCE_LEFT = 5  # percent at or below which a part needs care [T coordinator.py:98]
WASH = t.ACTIONS["start_washing"]  # 4/4 [T dreame/device.py:5392-5405]
CLEAR = t.ACTIONS["clear_warning"]  # 4/3 [T dreame/device.py:5866-5926]
DRAINAGE, LOW_WATER, AUTO_REFILL = (4, 60), (4, 41), (4, 51)
SELF_CLEAN_ERROR = t.PROPERTIES["self_cleaning_problem"]  # 28.32
DUST_BAG_DRYING, DUST_BAG_DRYING_LEFT, DUST_BOX = (27, 18), (27, 17), (27, 19)
STATION_CLEANING_TASK, SELF_REPAIR_STATUSES = 27, (15, 1501)  # 4.7; 4.1 self repair, water check

# part -> (name, left property, time-left property). Upstream consumable keys [T const.py:33-50]
PARTS = {
    "main_brush": ("Main Brush", "main_brush_left", "main_brush_time_left"),
    "side_brush": ("Side Brush", "side_brush_left", "side_brush_time_left"),
    "filter": ("Filter", "filter_left", "filter_time_left"),
    "sensor": ("Sensor", "sensor_dirty_left", "sensor_dirty_time_left"),
    "tank_filter": ("Tank Filter", "tank_filter_left", "tank_filter_time_left"),
    "mop_pad": ("Mop Pad", "mop_pad_left", "mop_pad_time_left"),
    "silver_ion": ("Silver Ion", "silver_ion_left", "silver_ion_time_left"),
    "detergent": ("Detergent", "detergent_left", "detergent_time_left"),
    "squeegee": ("Squeegee", "squeegee_left", "squeegee_time_left"),
    "dirty_water_channel": ("Dirty Water Channel", "dirty_water_channel_dirty_left",
                            "dirty_water_channel_dirty_time_left"),
    "onboard_dirty_water_tank": ("Onboard Dirty Water Tank", "onboard_dirty_water_tank_left",
                                 "onboard_dirty_water_tank_time_left"),
    "deodorizer": ("Deodorizer", "deodorizer_left", "deodorizer_time_left"),
    "wheel": ("Wheel", "wheel_dirty_left", "wheel_dirty_time_left"),
    "scale_inhibitor": ("Scale Inhibitor", "scale_inhibitor_left", "scale_inhibitor_time_left"),
    "fluffing_roller": ("Fluffing Roller", "fluffing_roller_dirty_left", "fluffing_roller_dirty_time_left"),
    "roller_mop_filter": ("Roller Mop Filter", "roller_mop_filter_dirty_left", "roller_mop_filter_dirty_time_left"),
    "water_outlet_filter": ("Water Outlet Filter", "water_outlet_filter_dirty_left",
                            "water_outlet_filter_dirty_time_left"),
    "track_cleaning": ("Track Cleaning", "track_cleaning_left", "track_cleaning_time_left"),
    "washboard_cleaning": ("Washboard Cleaning", "washboard_cleaning_left", "washboard_cleaning_time_left"),
    "filter_cleaning": ("Filter Cleaning", "filter_cleaning_left", "filter_cleaning_time_left"),
}
SENSOR_NAMES = {k: (left, hours) for k, (_, left, hours) in PARTS.items()}  # sensor suffixes = property names
PARTS = {k: (name, t.PROPERTIES[left], t.PROPERTIES[hours]) for k, (name, left, hours) in PARTS.items()}
# parts whose percent and hours sensors are published here, named as their properties (#12); five have theirs
# in entities.py (ENTITIES §5.2) and scale_inhibitor in discovery.py's extras
SENSOR_PARTS = tuple(p for p, (_, left, _) in PARTS.items()
                     if left not in ent.INTS.values() and p != "scale_inhibitor")
# reset_<part> -> action [T button.py:38-186]; 31/1 is discovery.py's reset_antiscalant
RESETS = {part: t.ACTIONS[f"reset_{part}"] for part in PARTS if part != "scale_inhibitor"}

# Warnings the app can clear [T dreame/device.py:5891-5905]
E = t.ErrorCode
CLEARABLE = {int(c) for c in (E.BATTERY_LOW, E.REMOVE_MOP, E.MOP_REMOVED_2, E.LOW_BATTERY_TURN_OFF, E.SLIPPERY_FLOOR,
                               E.UNKNOWN_ERROR, E.CLEAN_MOP_PAD, E.STATION_DISCONNECTED, E.DUST_BAG_FULL,
                               E.SELF_TEST_FAILED, E.ONBOARD_WATER_TANK_EMPTY, E.ONBOARD_DIRTY_WATER_TANK_FULL)}


# §A8 name tables (ENTITIES E4): upstream names are the lower-case member names [T dreame/const.py:968-974,
# 1131-1136, 1197-1203, 1344-1387, 1427-1431]; DustCollection.NEVER has no name upstream (reads "unknown").
def _names(enum, skip=()):
    return {int(m): m.name.lower() for m in enum if m not in skip}


DUST_BAG_DRYING_NAMES = _names(t.DustBagDryingStatus)
DUST_COLLECTION_NAMES = _names(t.DustCollection, (t.DustCollection.NEVER,))
RELOCATION_NAMES = _names(t.RelocationStatus)
STREAM_NAMES = _names(t.StreamStatus)
TASK_TYPE_NAMES = _names(t.TaskType)

ENUM_SENSORS = {  # suffix -> (name, property, names, icon)  [T sensor.py:88-156, 584]
    "dust_bag_drying_status": ("Dust Bag Drying Status", DUST_BAG_DRYING, DUST_BAG_DRYING_NAMES, "mdi:fire-circle"),
    "dust_collection": ("Dust Collection", (15, 3), DUST_COLLECTION_NAMES, "mdi:delete-sweep"),
    "relocation_status": ("Relocation Status", (4, 20), RELOCATION_NAMES, "mdi:map-marker-radius"),
    "status": ("Status", (4, 1), t.STATUS_NAMES, "mdi:vacuum"),  # upstream entity id was status_2; no consumer
    "task_type": ("Task Type", (4, 58), TASK_TYPE_NAMES, "mdi:sitemap"),
    "stream_status": ("Stream Status", (10001, 1), STREAM_NAMES, "mdi:webcam"),
}
STATION_BUTTONS = {  # suffix -> (name, existence property, config extras) [T button.py:205-290]
    "manual_dust_bag_drying": ("Manual Dust Bag Drying", DUST_BAG_DRYING, {"icon": "mdi:fire"}),
    "water_tank_draining": ("Water Tank Draining", DRAINAGE, {"icon": "mdi:pump", "entity_category": "diagnostic"}),
    # existence: the self-wash base status; upstream gates this on a model flag (self-wash base, gen 5) [inferred]
    "base_station_cleaning": ("Base Station Cleaning", (4, 25),
                              {"icon": "mdi:car-wash", "entity_category": "diagnostic"}),
    "clear_warning": ("Clear Warning", (2, 2),
                      {"icon": "mdi:clipboard-check-outline", "entity_category": "diagnostic"}),
    "acknowledge_self_clean_error": ("Acknowledge Self-Clean Error", SELF_CLEAN_ERROR,
                                     {"icon": "mdi:alert-remove-outline", "entity_category": "diagnostic"}),
}


# predicates, pure functions of the cache (unknown inputs make each one false) [T dreame/device.py]

def draining(c):
    return ent.num(c, DRAINAGE) == t.DrainageStatus.DRAINING  # :9340


def draining_complete(c):
    return ent.num(c, DRAINAGE) in (t.DrainageStatus.DRAINING_SUCCESS, t.DrainageStatus.DRAINING_FAILED)  # :9345


def self_repairing(c):
    return ent.num(c, (4, 1)) in SELF_REPAIR_STATUSES or ent.num(c, (2, 1)) == t.State.WATER_CHECK  # :9356


def auto_emptying(c):
    return ent.num(c, (15, 5)) == t.AutoEmptyStatus.ACTIVE  # :9671


def dust_bag_drying(c):
    return ent.num(c, DUST_BAG_DRYING) in (t.DustBagDryingStatus.DRYING, t.DustBagDryingStatus.PAUSED)  # :9852


def low_water(c):
    """4.41 above "dismissed" on a self-wash base without auto refilling [T :8985]; 1 = dismissed, as ENTITIES §5.3."""
    refill = ent.raw(c, AUTO_REFILL)
    level = ent.num(c, LOW_WATER)
    return ent.num(c, (4, 25)) is not None and not (type(refill) in (int, bool) and refill) \
        and level is not None and level > t.LowWaterWarning.NO_WATER_LEFT_DISMISS


def dust_bag_drying_available(c):  # [T dreame/device.py:9871-9884]
    return ent.on_dock(c) and ent.num(c, (4, 7)) != STATION_CLEANING_TASK and not auto_emptying(c) \
        and not ent.washing(c) and not ent.washing_paused(c) \
        and ent.num(c, (27, 3)) != t.DustBagStatus.NOT_INSTALLED and ent.num(c, DUST_BOX) != 1


def draining_available(c):  # [T dreame/device.py:10187-10198]
    refill = ent.raw(c, AUTO_REFILL)
    return type(refill) in (int, bool) and bool(refill) and not self_repairing(c) and not draining(c) \
        and not ent.drying(c) and not ent.washing(c) and not ent.washing_paused(c) and not ent.task_open(c)


def station_cleaning_available(c):  # [T dreame/types.py:2389-2398]; task_open covers started, paused, station cleaning
    return ent.on_dock(c) and not ent.task_open(c) and not draining(c) and not self_repairing(c) \
        and not ent.washing(c) and not ent.washing_paused(c) and not ent.drying(c) and not auto_emptying(c)


def clear_warning_available(c):  # [T button.py:205-213]
    return ent.warning(c) or low_water(c) or draining_complete(c)


def fast_mapping(c):  # [T dreame/device.py:9311-9337]
    task = ent.num(c, (4, 7))
    stopped = ent.num(c, (2, 1)) in (t.State.PAUSED, t.State.ERROR, t.State.IDLE)
    return task == t.TaskStatus.FAST_MAPPING or ent.num(c, (4, 1)) == t.Status.FAST_MAPPING or (
        task == t.TaskStatus.MAP_CLEANING_PAUSED and stopped)


def counted_parts(c):
    """Parts whose percent or hours read above 0 now."""
    return {part for part, (_, left, hours) in PARTS.items() if (ent.num(c, left) or 0) > 0 or (ent.num(c, hours) or 0) > 0}


def maintenance_items(c, tracked=None):
    """Parts at or below MAINTENANCE_LEFT percent [T coordinator.py:696-704]. With `tracked` (parts ever seen above 0),
    a part reading 0 % and 0 h that was never above 0 is left out: some models report counters they do not keep
    (issue #3, P10 Pro Ultra wheel). A part already at 0/0 when the add-on is first installed is left out too."""
    out = []
    for part, (_, left, hours) in PARTS.items():
        v = ent.num(c, left)
        if v is None or not 0 <= v <= MAINTENANCE_LEFT:
            continue
        if tracked is not None and v == 0 and not ent.num(c, hours) and part not in tracked:
            continue
        out.append(part)
    return out


def _code(result):
    return result.get("code") if isinstance(result, dict) else None


def _counters(items, left, hours):
    """(percent, hours) from a get_properties reply; each an int or None."""
    got = {(i.get("siid"), i.get("piid")): i.get("value")
           for i in items or () if isinstance(i, dict) and i.get("code") == 0}
    return tuple(v if type(v) is int else None for v in (got.get(left), got.get(hours)))


BASE_STARTS = 60.0  # s [inferred]: a base cleaning that was accepted has begun by then


class Station:
    name = "station"
    poll = tuple(dict.fromkeys((
        (2, 1), (2, 2), (3, 1), (3, 2), (4, 1), (4, 2), (4, 7), (4, 17), (4, 20), (4, 25), (4, 41), (4, 51), (4, 58),
        DRAINAGE, (15, 3), (15, 5), (27, 3), DUST_BAG_DRYING_LEFT, DUST_BAG_DRYING, DUST_BOX, (28, 4), (28, 47),
        SELF_CLEAN_ERROR,
        (10001, 1), *(k for _, left, hours in PARTS.values() for k in (left, hours)))))
    send_commands = {}
    routes = {}

    def __init__(self, robot, store=None):
        self._robot = robot
        self._store = store  # keeps the parts ever seen above 0 across restarts (maintenance_items)
        self._tracked = store.tracked_parts() if store is not None else set()
        self._saved = set(self._tracked)  # what the store holds; a failed write is tried again next round
        self._pressed = {}  # reset part -> loop time of the last press that went to the robot
        self.commands = {f"button/{s}": self._handler(getattr(self, f"_{s}")) for s in STATION_BUTTONS}
        self.commands.update({f"button/reset_{part}": self._handler(self._reset, part) for part in RESETS})

    @staticmethod
    def _handler(fn, *args):
        async def handler(ctx, payload):
            try:
                await fn(ctx, *args)
            except RateLimited:
                log.info("%s refused: rate limit", fn.__name__.strip("_"))
        return handler

    # discovery

    def configs(self, ctx):
        c = ctx.cache
        for suffix, (name, key, extra) in STATION_BUTTONS.items():
            if ent.num(c, key) is not None:
                yield "button", suffix, {"name": name, **extra}
        for part in RESETS:
            if ent.num(c, PARTS[part][1]) is not None:
                yield "button", f"reset_{part}", {"name": f"Reset {PARTS[part][0]}", "icon": "mdi:restore",
                                                   "entity_category": "config", "enabled_by_default": False}
        for suffix, (name, key, _, icon) in ENUM_SENSORS.items():
            if ent.num(c, key) is not None:
                yield "sensor", suffix, {"name": name, "icon": icon}
        if ent.num(c, DUST_BAG_DRYING_LEFT) is not None:
            yield "sensor", "dust_bag_drying_left", {"name": "Dust Bag Drying Left", "icon": "mdi:timer-sand",
                                                     "unit_of_measurement": "min", "device_class": "duration"}
        if ent.num(c, (4, 2)) is not None:
            yield "sensor", "mapping_time", {"name": "Mapping Time", "icon": "mdi:map-clock",
                                             "unit_of_measurement": "min", "device_class": "duration"}
        if ent.num(c, (4, 25)) is not None:
            yield "sensor", "washing_what", {"name": "Washing What", "entity_category": "diagnostic"}
        if isinstance(getattr(self._robot, "firmware", None), str):
            yield "sensor", "firmware_version", {"name": "Firmware Version", "icon": "mdi:chip",
                                                 "entity_category": "diagnostic"}
        if ent.num(c, (3, 2)) is not None:
            yield "binary_sensor", "charging_state", {"name": "Charging State", "device_class": "battery_charging"}
        if ent.num(c, (28, 4)) is not None:  # upstream reads LDS_STATE 28.4 for this entity [T binary_sensor.py:53-61]
            yield "binary_sensor", "lds_status", {"name": "LDS Status", "device_class": "opening"}
        counted = self._tracked | counted_parts(c)  # a counter never above 0 is one this model does not keep (#3)
        for part in SENSOR_PARTS:
            if part in counted:
                name, (left, hours) = PARTS[part][0], SENSOR_NAMES[part]
                yield "sensor", left, {"name": name, "unit_of_measurement": "%", "icon": "mdi:wrench-clock"}
                yield "sensor", hours, {"name": f"{name} Time Left", "unit_of_measurement": "h",
                                        "device_class": "duration"}
        if "scale_inhibitor" in counted:  # its percent is discovery.py's Antiscalant (#81)
            yield "sensor", "scale_inhibitor_time_left", {
                "name": "Antiscalant Time Left", "unit_of_measurement": "h", "device_class": "duration"}
        if any(ent.num(c, left) is not None for _, left, _ in PARTS.values()):
            yield "binary_sensor", "maintenance", {"name": "Maintenance", "device_class": "problem",
                                                   "entity_category": "diagnostic"}

    def states(self, ctx):
        c = ctx.cache
        out = {
            "manual_dust_bag_drying": (None, None, dust_bag_drying_available(c)),
            "water_tank_draining": (None, None, draining_available(c)),
            "base_station_cleaning": (None, None, station_cleaning_available(c)),
            "clear_warning": (None, None, clear_warning_available(c)),
            "acknowledge_self_clean_error": (None, None, ent.num(c, SELF_CLEAN_ERROR) not in (None, 0)),
        }
        out.update({f"reset_{part}": (None, None, True) for part in RESETS})
        for suffix, (_, key, names, _) in ENUM_SENSORS.items():
            value = ent.num(c, key)
            out[suffix] = (None if value is None else names.get(value, ent.UNKNOWN), {"value": value}, True)
        task_type = ent.num(c, (4, 58))
        out["task_type"] = (*out["task_type"][:2], task_type is not None and task_type > 0)  # [T dreame/types.py:2103]
        left = ent.num(c, DUST_BAG_DRYING_LEFT)  # seconds -> minutes, 1 under a minute [T sensor.py:647-656]
        out["dust_bag_drying_left"] = (None if left is None else str(left // 60 if left > 60 else 1), None,
                                       dust_bag_drying(c))
        mapping = ent.num(c, (4, 2))
        out["mapping_time"] = (None if mapping is None else str(mapping), None, fast_mapping(c))
        out["washing_what"] = (self._job(c), None, True)
        firmware = getattr(self._robot, "firmware", None)
        out["firmware_version"] = (firmware if isinstance(firmware, str) else None, None, True)
        status = ent.charging_status(c)  # charging below the full level [T dreame/device.py:9489-9494]
        out["charging_state"] = (None if status is None else "ON" if status == 1 else "OFF", None, True)
        lds = ent.num(c, (28, 4))
        out["lds_status"] = (None if lds is None else "ON" if lds else "OFF", {"value": lds}, True)
        for part in SENSOR_PARTS:
            for suffix, key in zip(SENSOR_NAMES[part], PARTS[part][1:]):
                value = ent.num(c, key)
                out[suffix] = (None if value is None else str(value), None, True)
        hours = ent.num(c, PARTS["scale_inhibitor"][2])
        out["scale_inhibitor_time_left"] = (None if hours is None else str(hours), None, True)
        self._tracked |= counted_parts(c)
        if self._store is not None and not self._tracked <= self._saved:
            try:
                self._store.remember_tracked_parts(self._tracked)
                self._saved = set(self._tracked)
            except OSError as e:
                log.warning("station: tracked parts not saved: %s", type(e).__name__)
        items = maintenance_items(c, self._tracked)
        out["maintenance"] = ("ON" if items else "OFF", {"items": items}, True)
        return out

    # commands

    async def _wash(self, ctx, suffix, value):
        result = await ctx.call("action", {"siid": WASH[0], "aiid": WASH[1], "in": [{"piid": 10, "value": value}]},
                                key=("station", value))
        log.info("%s: robot answered code %.16r", suffix, _code(result))
        return _code(result)

    async def _manual_dust_bag_drying(self, ctx):  # [T dreame/device.py:5537-5565]
        # a toggle: read its own state fresh, the seam's read-back after an action does not include 27.18
        await ctx.call("get_properties", [{"siid": s, "piid": p} for s, p in (DUST_BAG_DRYING, (4, 25))])
        c = ctx.cache
        if not dust_bag_drying_available(c):
            log.info("manual_dust_bag_drying refused: not available")
            return
        if dust_bag_drying(c):
            await self._wash(ctx, "manual_dust_bag_drying", "14,0")
            return
        if ent.drying(c) and await self._wash(ctx, "manual_dust_bag_drying", "3,0") not in (0, None):
            return  # the mop drying did not stop: do not start the dust bag
        await self._wash(ctx, "manual_dust_bag_drying", "14,1")

    async def _water_tank_draining(self, ctx):  # [T dreame/device.py:5567-5579]
        if not draining_available(ctx.cache):
            log.info("water_tank_draining refused: not available")
            return
        await self._wash(ctx, "water_tank_draining", "7,1")

    async def _base_station_cleaning(self, ctx):  # [T dreame/device.py:5597-5628], washboard branch not ported
        if not station_cleaning_available(ctx.cache):
            log.info("base_station_cleaning refused: not available")
            return
        if await self._wash(ctx, "base_station_cleaning", "5,1") in (0, None):
            self._robot.base_cleaning = time.monotonic()  # the robot calls it "washing", as it does for its mops

    def _job(self, c):
        """What is being washed: "station", "mops" or "none". A pause does not end it. Only a base cleaning asked for
        here is known: one started on the robot or in the vendor app reads "mops"."""
        busy = ent.washing(c) or ent.washing_paused(c)
        base = getattr(self._robot, "base_cleaning", None)  # when the last one was asked for, here or in cloud_relay.py
        if base is not None and not busy and time.monotonic() - base > BASE_STARTS:
            self._robot.base_cleaning = base = None
        return "none" if not busy else "mops" if base is None else "station"

    async def _clear_warning(self, ctx):  # [T dreame/device.py:5866-5940]; legacy_warnings models not ported
        c = ctx.cache
        if draining_complete(c):
            params, method = [{"siid": DRAINAGE[0], "piid": DRAINAGE[1], "value": 0}], "set_properties"
        elif ent.warning(c):
            code = ent.error_code(c)
            if code not in CLEARABLE:
                log.info("clear_warning refused: this warning cannot be cleared")
                return
            method = "action"
            params = {"siid": CLEAR[0], "aiid": CLEAR[1], "in": [{"piid": 10, "value": f"[{int(code)}]"}]}
        elif low_water(c):
            params, method = [{"siid": LOW_WATER[0], "piid": LOW_WATER[1], "value": 1}], "set_properties"
        else:
            log.info("clear_warning refused: no warning")
            return
        result = await ctx.call(method, params)
        log.info("clear_warning: robot answered code %.16r",
                 _code(result) if method == "action" else [_code(i) for i in result or ()][:1])

    async def _acknowledge_self_clean_error(self, ctx):
        if ent.num(ctx.cache, SELF_CLEAN_ERROR) in (None, 0):
            log.info("acknowledge_self_clean_error refused: no self-clean error")
            return
        result = await ctx.call("set_properties", [{"siid": SELF_CLEAN_ERROR[0], "piid": SELF_CLEAN_ERROR[1], "value": 0}])
        log.info("acknowledge_self_clean_error: robot answered code %.16r", [_code(i) for i in result or ()][:1])

    async def _reset(self, ctx, part):
        _, left, hours = PARTS[part]
        siid, aiid = RESETS[part]
        if ctx.value(*left) is None:
            log.info("reset_%s refused: the robot has no such part", part)
            return
        now = asyncio.get_running_loop().time()
        if now < self._pressed.get(part, -math.inf) + RESET_PERIOD:
            log.info("reset_%s refused: one press per %.0f s", part, RESET_PERIOD)
            return
        keys = [{"siid": left[0], "piid": left[1]}, {"siid": hours[0], "piid": hours[1]}]
        percent, h = _counters(await ctx.call("get_properties", keys), left, hours)
        if percent is None:
            log.info("reset_%s refused: the part did not answer", part)
            return
        log.info("reset_%s: before %s %%, %s h", part, percent, h)  # §B4: the counters go to the log
        self._pressed[part] = now
        result = await ctx.call("action", {"siid": siid, "aiid": aiid, "in": []}, key=("reset", part),
                              period=RESET_PERIOD)
        log.info("reset_%s: robot answered code %.16r", part, _code(result))
        percent, h = _counters(await ctx.call("get_properties", keys), left, hours)
        log.info("reset_%s: after %s %%, %s h", part, percent, h)
