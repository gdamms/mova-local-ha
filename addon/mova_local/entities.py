"""Entity states for the `all` discovery set (ENTITIES §4.2, §5): pure functions of the robot's property cache.

No I/O and no logging: robot values are data (R5). Every function here takes `cache` in the shape of
robot.cache ({(siid, piid): (value, time)}) and never raises on odd values (E7): a missing value or a value of
the wrong type gives no state (None), a known int that misses its table gives "unknown".
"""
import json
import time
from datetime import datetime, timezone

from . import tables as t
from .tables import ErrorCode, State

HISTORY_MAX = 20  # §5.2 [inferred cap]
FULL_BATTERY = 100  # §5.2: 28.47 default
UNKNOWN = "unknown"


def raw(cache, key):
    return cache.get(key, (None,))[0]


def absent(cache, key):
    """True once a property read answered that the robot has no such property (robot._cache_items)."""
    return (ABSENT, *key) in cache


ABSENT = "absent"  # cache key (ABSENT, siid, piid): never a (siid, piid) of the robot
INT_MIN, INT_MAX = -2 ** 63, 2 ** 64 - 1  # robot ints are 32/64-bit; anything wider is no value (audit 6)


def num(cache, key):
    """A plain int (bools are not ints) within 64 bits, else None."""
    value = raw(cache, key)
    return value if type(value) is int and INT_MIN <= value <= INT_MAX else None


def _name(table, value):
    return None if value is None else table.get(value, UNKNOWN)


def _text(name):
    return name.replace("_", " ").capitalize()


def _iso(epoch):
    try:
        return datetime.fromtimestamp(epoch, timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


# §4.2 derived predicates; unknown inputs make each one false

def washing(c):
    return num(c, (4, 25)) in (1, 5)


def washing_paused(c):
    return num(c, (4, 25)) == 4


def drying(c):
    return num(c, (4, 25)) == 2


def on_dock(c):
    return (num(c, (3, 2)) in (1, 3) or washing(c) or drying(c) or washing_paused(c)) and num(c, (4, 1)) != 3


def task_open(c):
    task, paused, status = num(c, (4, 7)), raw(c, (4, 17)), num(c, (4, 1))
    return (task is not None and task not in (0, 11)) or (type(paused) in (int, bool) and bool(paused)) \
        or status in (2, 4, 18, 19, 20, 21, 22, 23, 25)


def charging_status(c):
    """3.2 with the full-battery rule: 1 reads 3 (completed) once 3.1 reaches 28.47 (default 100)."""
    status, battery, full = num(c, (3, 2)), num(c, (3, 1)), num(c, (28, 47))
    if status == 1 and battery is not None and battery >= (full if full is not None else FULL_BATTERY):
        return 3
    return status


def error_code(c):
    code = num(c, (2, 2))
    if code is None:
        return None
    if code not in ErrorCode._value2member_map_ or code in (ErrorCode.UNKNOWN_ERROR, ErrorCode.UNKNOWN_WARNING,
                                                            ErrorCode.REMOVE_MOP) \
            or (code == ErrorCode.BATTERY_LOW and num(c, (3, 2)) == 1):
        return 0
    return code


def warning(c):
    return error_code(c) in t.WARNING_ERROR_CODES


def has_error(c):
    return error_code(c) not in (None, 0) and not warning(c)


def auto_switch(c, k):
    """One setting from 4.50 (a JSON list of {"k": key, "v": int}); None when absent or malformed."""
    value = raw(c, (4, 50))
    if not isinstance(value, str) or len(value) > 65536:
        return None
    try:
        items = json.loads(value)
    except (ValueError, RecursionError):
        return None
    if not isinstance(items, list):
        return None
    for item in items:
        if isinstance(item, dict) and item.get("k") == k and type(item.get("v")) is int:
            return item["v"]
    return None


def genius(c):
    value = auto_switch(c, t.AutoSwitchProperty.CLEANGENIUS.value)
    return value is not None and value > 0


def custom(c):
    value = raw(c, (4, 26))
    return type(value) in (int, bool) and bool(value) and not genius(c)


MODE_BITS = {0: "sweeping_and_mopping", 1: "mopping", 2: "sweeping", 3: "mopping_after_sweeping"}  # §1, 4.23 bits 0-1


def mode(c):
    value = num(c, (4, 23))
    return None if value is None else MODE_BITS[value & 3]


# §5.2 sensors

def state(c):
    """(key, raw 2.1) of sensor.<P>_state; key None when 2.1 is not an int."""
    value = num(c, (2, 1))
    if value is None:
        return None, None
    if has_error(c):
        return "error", value
    if value == 0:
        return "charging_completed", value
    if value == State.IDLE:
        if task_open(c):
            return "paused", value
        if on_dock(c):
            status = charging_status(c)
            for test, name in ((washing, "washing"), (washing_paused, "washing_paused"), (drying, "drying")):
                if test(c):
                    return name, value
            if status == 1:
                return "charging", value
            if status == 3:
                return "charging_completed", value
    member = State._value2member_map_.get(value)
    return (member.name.lower() if member is not None and value >= 0 else UNKNOWN), value


def faults(c):
    value = raw(c, (4, 18))
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        return []
    parts = value.split(",")
    if not all(p.strip().isdigit() for p in parts):
        return []
    codes = [int(p) for p in parts]
    return [code for code in codes if code != 0 and code in t.ERROR_NAMES]


def mop_pad(c):
    tank, station = num(c, (4, 6)), num(c, (4, 52))
    if tank is None:
        return None
    if tank in (1, 3):
        return "installed"
    if tank in (2, 10):
        return "mop_installed"
    if tank == 0:
        return "in_station" if station in (1, 4) else "not_installed"
    return UNKNOWN


def drying_left(c):
    progress, hours = num(c, (4, 64)), num(c, (4, 40))
    if progress is None or hours is None or not 0 <= progress <= 100 or hours < 0:
        return None
    return hours * 60 * (100 - progress) // 100  # ints only: no float overflow


def cleaning_history(events):
    """§5.2 cleaning_history: (state, attributes) from 4.1 events, newest first; (None, {}) when none is usable."""
    out, newest = {}, None
    year = time.localtime().tm_year
    for ev in events or ():
        if len(out) >= HISTORY_MAX:
            break
        record = _record(ev.get("arguments") if isinstance(ev, dict) else None)
        if record is None:
            continue
        start = record["timestamp"]
        local = time.localtime(start)
        key = time.strftime("%m-%d %H:%M" if local.tm_year == year else "%Y-%m-%d %H:%M", local)
        if key in out:
            continue
        out[key] = record
        newest = newest if newest is not None else start
    return (None if newest is None else _iso(newest)), out


def _record(arguments):
    if not isinstance(arguments, list):
        return None
    args = {a["piid"]: a.get("value") for a in arguments if isinstance(a, dict) and type(a.get("piid")) is int}
    start = args.get(8)
    if type(start) is not int or start <= 0 or _iso(start) is None:
        return None
    rec = {"timestamp": float(start)}
    for piid, field, unit in ((2, "cleaning_time", "min"), (3, "cleaned_area", "m²")):
        rec[field] = f"{args[piid] if type(args.get(piid)) is int else 0} {unit}"
    if type(args.get(1)) is int:
        rec["status"] = _text(t.STATUS_NAMES.get(args[1], UNKNOWN))
    if type(args.get(13)) in (int, bool):
        rec["completed"] = args[13] == 1 or args[13] is True
    props = _json_object(args.get(10))
    method = props.get("cmc")
    if type(method) is int:
        member = t.CleanupMethod._value2member_map_.get(method, t.CleanupMethod.OTHER)
        rec["cleanup_method"] = _text(member.name)
    blocked = _blocked(props.get("area_clean_detail"))
    if blocked:
        rec["blocked_rooms"] = blocked
    if type(props.get("multime")) is int:
        rec["multiple_cleaning_time"] = props["multime"]
    if "pet" in props:
        rec["pet"] = bool(props["pet"]) if type(props["pet"]) in (int, bool) else False
    return rec


def _json_object(value):
    if not isinstance(value, str) or len(value) > 65536:
        return {}
    try:
        obj = json.loads(value)
    except (ValueError, RecursionError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _blocked(detail):
    if not isinstance(detail, str) or len(detail) < 2 or len(detail) > 65536:
        return {}
    try:
        items = json.loads(detail)
    except (ValueError, RecursionError):
        return {}
    out = {}
    for item in items if isinstance(items, list) else ():
        if isinstance(item, list) and len(item) > 1 and type(item[0]) is int and type(item[1]) is int:
            reason = t.ObstacleReason._value2member_map_.get(item[1])
            if reason is not None:
                out[str(item[0])] = _text(reason.name)
    return out


# suffix -> (name, unit, device class, state class, has attributes); E3, E6
SENSORS = {
    "state": ("State", None, None, None, True),
    "task_status": ("Task Status", None, None, None, True),
    "battery_level": ("Battery Level", "%", "battery", "measurement", True),
    "charging_status": ("Charging Status", None, None, None, True),
    "cleaning_progress": ("Cleaning Progress", "%", None, None, False),
    "cleaning_time": ("Cleaning Time", "min", "duration", None, False),
    "cleaned_area": ("Cleaned Area", "m²", "area", None, False),
    "current_room": ("Current Room", None, None, None, True),
    "error": ("Error", None, None, None, True),
    "clean_water_tank_status": ("Clean Water Tank Status", None, None, None, True),
    "dirty_water_tank_status": ("Dirty Water Tank Status", None, None, None, True),
    "dust_bag_status": ("Dust Bag Status", None, None, None, True),
    "detergent_status": ("Detergent Status", None, None, None, True),
    "station_drainage_status": ("Station Drainage Status", None, None, None, True),
    "hot_water_status": ("Hot Water Status", None, None, None, True),
    "self_wash_base_status": ("Self-Wash Base Status", None, None, None, True),
    "auto_empty_status": ("Auto Empty Status", None, None, None, True),
    "low_water_warning": ("Low Water Warning", None, None, None, True),
    "drying_progress": ("Drying Progress", "%", None, None, False),
    "drying_left": ("Drying Left", "min", "duration", None, False),
    "mop_pad": ("Mop Pad", None, None, None, False),
    "main_brush_left": ("Main Brush", "%", None, None, False),
    "side_brush_left": ("Side Brush", "%", None, None, False),
    "filter_left": ("Filter", "%", None, None, False),
    "sensor_dirty_left": ("Sensor Cleaning", "%", None, None, False),
    "wheel_dirty_left": ("Wheel Cleaning", "%", None, None, False),
    "main_brush_time_left": ("Main Brush Time Left", "h", "duration", None, False),
    "side_brush_time_left": ("Side Brush Time Left", "h", "duration", None, False),
    "filter_time_left": ("Filter Time Left", "h", "duration", None, False),
    "sensor_dirty_time_left": ("Sensor Dirty Time Left", "h", "duration", None, False),
    "wheel_dirty_time_left": ("Wheel Dirty Time Left", "h", "duration", None, False),
    "cleaning_count": ("Cleaning Count", "x", None, "total_increasing", False),
    "total_cleaned_area": ("Total Cleaned Area", "m²", "area", "total_increasing", False),
    "total_cleaning_time": ("Total Cleaning Time", "min", "duration", "total_increasing", False),
    "first_cleaning_date": ("First Cleaning Date", None, "timestamp", None, True),
    "cleaning_history": ("Cleaning History", None, "timestamp", None, True),
}
# §5.2 "Extra availability": these sensors also list <base>/avail/<suffix>
EXTRA_AVAILABILITY = {"cleaning_progress", "current_room", "drying_progress", "drying_left", "cleaning_history"}

ENUMS = {  # suffix -> (property, name table)
    "task_status": ((4, 7), t.TASK_STATUS_NAMES),
    "clean_water_tank_status": ((27, 1), t.CLEAN_WATER_TANK_STATUS_NAMES),
    "dirty_water_tank_status": ((27, 2), t.DIRTY_WATER_TANK_STATUS_NAMES),
    "dust_bag_status": ((27, 3), t.DUST_BAG_STATUS_NAMES),
    "detergent_status": ((27, 4), t.DETERGENT_STATUS_NAMES),
    "station_drainage_status": ((27, 5), t.STATION_DRAINAGE_STATUS_NAMES),
    "hot_water_status": ((27, 15), t.HOT_WATER_STATUS_NAMES),
    "self_wash_base_status": ((4, 25), t.SELF_WASH_BASE_STATUS_NAMES),
    "auto_empty_status": ((15, 5), t.AUTO_EMPTY_STATUS_NAMES),
    "low_water_warning": ((4, 41), t.LOW_WATER_WARNING_NAMES),
}
INTS = {  # suffix -> property; state is the plain int
    "cleaning_progress": (4, 63), "cleaning_time": (4, 2), "cleaned_area": (4, 3), "drying_progress": (4, 64),
    "main_brush_left": (9, 2), "main_brush_time_left": (9, 1), "side_brush_left": (10, 2),
    "side_brush_time_left": (10, 1), "filter_left": (11, 1), "filter_time_left": (11, 2),
    "sensor_dirty_left": (16, 1), "sensor_dirty_time_left": (16, 2), "wheel_dirty_left": (30, 2),
    "wheel_dirty_time_left": (30, 1), "cleaning_count": (12, 3), "total_cleaned_area": (12, 4),
    "total_cleaning_time": (12, 2),
}


def sensors(c, history=None, room=None):
    """{suffix: (state or None, attributes or None, available)} for every sensor of §5.2.

    history: 4.1 event records, newest first (store.read_events). room: (room_id, name) under the robot, from the
    map model (§6.5, built in slice 7); None until a map exists.
    """
    out = {}
    for suffix, (key, table) in ENUMS.items():
        value = num(c, key)
        out[suffix] = (_name(table, value), {"value": value}, True)
    for suffix, key in INTS.items():
        value = num(c, key)
        out[suffix] = (None if value is None else str(value), None, True)
    open_, dry = task_open(c), drying(c)
    out["cleaning_progress"] = (*out["cleaning_progress"][:2], open_)
    out["drying_progress"] = (*out["drying_progress"][:2], dry)
    left = drying_left(c)
    out["drying_left"] = (None if left is None else str(left), None, dry)
    key, value = state(c)
    out["state"] = (key, {"value": value}, True)
    battery = num(c, (3, 1))
    out["battery_level"] = (None if battery is None else str(battery), {"value": battery}, True)
    status = num(c, (3, 2))
    out["charging_status"] = (_name(t.CHARGING_STATUS_NAMES, charging_status(c)), {"value": status}, True)
    code = error_code(c)
    name = _name(t.ERROR_NAMES, code)
    out["error"] = (name, {"value": code, "faults": faults(c), "description": name and _text(name)}, True)
    out["mop_pad"] = (mop_pad(c), None, True)
    first = num(c, (12, 1))
    out["first_cleaning_date"] = (None if first is None else _iso(first), {"value": first}, True)
    newest, records = cleaning_history(history)
    out["cleaning_history"] = (newest, records, newest is not None)
    if room is None:
        out["current_room"] = (None, {"room_id": None, "room_name": None, "room_icon": None}, False)
    else:
        out["current_room"] = (room[1], {"room_id": room[0], "room_name": room[1], "room_icon": "mdi:home-outline"},
                               True)
    return out


# §5.3

DOCK_PROBLEMS = (  # (property, values, prefix)
    ((27, 1), (1, 2), "clean_water_tank_", t.CLEAN_WATER_TANK_STATUS_NAMES),
    ((27, 2), (1,), "dirty_water_tank_", t.DIRTY_WATER_TANK_STATUS_NAMES),
    ((27, 4), (2,), "detergent_", t.DETERGENT_STATUS_NAMES),
    ((27, 3), (1, 2), "dust_bag_", t.DUST_BAG_STATUS_NAMES),
)


def problem(c):
    """(state "on"/"off" or None, {"type", "code"}) of binary_sensor.<P>_problem."""
    code = error_code(c)
    if code is None:
        return None, {"type": None, "code": None}
    if code != 0:
        return "on", {"type": "warning" if warning(c) else "error", "code": t.ERROR_NAMES.get(code, UNKNOWN)}
    low = num(c, (4, 41))
    if low is not None and low > 1:
        return "on", {"type": "low_water", "code": t.LOW_WATER_WARNING_NAMES.get(low, UNKNOWN)}
    for key, values, prefix, table in DOCK_PROBLEMS:
        value = num(c, key)
        if value in values:
            return "on", {"type": "dock", "code": prefix + table[value]}
    return "off", {"type": None, "code": None}


# §5.1 vacuum

FAN_SPEEDS = ("silent", "standard", "strong", "turbo")  # 4.4 = 0..3; the integration renames quiet to silent


def vacuum(c, completed=None, current=None, model=None):
    """(state JSON dict or None, attributes) of vacuum.<P>. completed, current: room ids from the map (slice 7)."""
    key, _ = state(c)
    keys = {s: select(c, s, model)[0] for s in SELECTS}  # §5.1: shown even when the select is unavailable
    attrs = {s: k and _text(k) for s, k in keys.items()}
    attrs.update({"completed_segments": completed if task_open(c) else None, "current_segment": current,
                  "vacuum_state": key})
    if key is None:
        return None, attrs
    member = State.__members__.get(key.upper())
    ha = "idle" if member is None else t.VACUUM_STATES.get(int(member), "idle")
    if member == State.WAITING_FOR_TASK and on_dock(c):
        ha = "docked"
    attrs["skip_area_available"] = task_open(c) and ha == "cleaning" and not washing(c)
    out = {"state": ha}
    fan = num(c, (4, 4))
    if fan is not None and 0 <= fan < len(FAN_SPEEDS):
        out["fan_speed"] = FAN_SPEEDS[fan]
    return out, attrs


# §5.5 buttons, §5.6 switch

BUTTONS = {"start_auto_empty": "Start Auto Empty", "self_clean": "Self Clean", "manual_drying": "Manual Drying"}


def button_available(c, suffix):
    if suffix == "start_auto_empty":
        return num(c, (15, 3)) == 1 and not washing(c)
    if suffix == "self_clean":  # fails closed: error code and station state must be known (audit 5)
        return num(c, (2, 2)) is not None and num(c, (4, 25)) is not None and not has_error(c)
    if suffix == "manual_drying":
        return drying(c) or (on_dock(c) and not task_open(c) and not washing(c) and not washing_paused(c))
    return False


def switch(c):
    value = num(c, (4, 45))
    return {1: "on", 0: "off"}.get(value), {"value": value}


# §5.4 selects

SELECTS = {
    "cleangenius": ("CleanGenius", ("off", "routine_cleaning", "deep_cleaning")),
    "cleaning_mode": ("Cleaning Mode", ("sweeping", "mopping", "sweeping_and_mopping", "mopping_after_sweeping")),
    "suction_level": ("Suction Level", ("quiet", "standard", "strong", "turbo")),
    "mop_pad_humidity": ("Mop Pad Humidity", ("slightly_dry", "moist", "wet")),
    "cleaning_route": ("Route", ("quick", "standard")),
    "mop_temperature": ("Mop Temperature", ("normal", "warm")),
}
SMART_HOST, CLEAN_ROUTE = t.AutoSwitchProperty.CLEANGENIUS.value, t.AutoSwitchProperty.CLEANING_ROUTE.value
HUMIDITY_WRITE = {"slightly_dry": 5, "moist": 16, "wet": 27}  # §1, 28.1
ROUTE_WRITE = {"quick": int(t.CleaningRoute.QUICK), "standard": int(t.CleaningRoute.STANDARD),
               "intensive": int(t.CleaningRoute.INTENSIVE), "deep": int(t.CleaningRoute.DEEP)}
# #29: on the V50 Ultra (fw 4.3.9) the vendor app offers all four routes in every cleaning mode. Other models keep
# Tasshack's two until a user confirms the same there.
FOUR_ROUTES = ("quick", "standard", "intensive", "deep")
FOUR_ROUTE_MODELS = {"mova.vacuum.r2582a"}
# The vendor app offers all four in Mopping and Mopping after sweeping only, quick and standard in the other modes:
# Dreame L50 Pro Ultra (fw 4.3.9_1911), MOVA E40 Ultra and E30 Ultra (#29), Dreame X40 Master (#52).
MOP_ROUTE_MODELS = {"dreame.vacuum.r9445a", "mova.vacuum.r9504a", "mova.vacuum.r2427a", "dreame.vacuum.r2473"}


def select_options(suffix, model=None):
    """The options of a select on this robot model."""
    if suffix == "cleaning_route" and model in FOUR_ROUTE_MODELS | MOP_ROUTE_MODELS:
        return FOUR_ROUTES
    return SELECTS[suffix][1]


def group_humidity(c):
    """Byte 2 of 4.23 when it is a humidity level (1..3) and the robot answered that it has no 28.1, else None (§5.4)
    [T dreame/device.py:1049-1078]; observed on r2257o: no 28.1, 4.23 = 0x030000 while the integration showed wet."""
    if num(c, (28, 1)) is not None or not absent(c, (28, 1)):  # 28.1 wins; one not read yet may still come
        return None
    group = num(c, (4, 23))
    level = None if group is None or not 0 <= group <= 0xFFFFFFFF else (group >> 16) & 0xFF
    return level if level in t.MOP_PAD_HUMIDITY_NAMES else None


def humidity(value):
    """28.1 wetness -> humidity key: below 6 slightly dry, above 26 wet, else moist (§5.4)."""
    return None if value is None else "slightly_dry" if value < 6 else "wet" if value > 26 else "moist"


def select(c, suffix, model=None):
    """(current option or None, raw robot value) of one select. A value that is no option gives None."""
    if suffix == "cleangenius":
        value = auto_switch(c, SMART_HOST)
        key = t.CLEANGENIUS_NAMES.get(value)
    elif suffix == "cleaning_mode":
        value, key = num(c, (4, 23)), mode(c)
    elif suffix == "suction_level":
        value = num(c, (4, 4))
        key = t.SUCTION_LEVEL_NAMES.get(value)
    elif suffix == "mop_pad_humidity":
        value = num(c, (28, 1))
        key = humidity(value)
        level = group_humidity(c)
        if level is not None:  # no 28.1: the level in byte 2 of 4.23
            value, key = level, t.MOP_PAD_HUMIDITY_NAMES[level]
    elif suffix == "cleaning_route":
        value = auto_switch(c, CLEAN_ROUTE)
        key = {4: "quick", 1: "standard"}.get(value)
        if model in FOUR_ROUTE_MODELS:
            key = t.CLEANING_ROUTE_NAMES.get(value)
        elif value in (2, 3) and mode(c) in ("sweeping", "sweeping_and_mopping"):
            key = "standard"  # [Tasshack: cleaning_route]
        elif model in MOP_ROUTE_MODELS:
            key = t.CLEANING_ROUTE_NAMES.get(value)
    elif suffix == "mop_temperature":
        value = num(c, (28, 46))
        key = t.MOP_TEMPERATURE_NAMES.get(value)
    else:
        return None, None
    return key, value


def select_available(c, suffix, humidity=False):
    """§5.4 extra availability (all must hold). humidity: mop_temperature's rules without its own property."""
    smart = auto_switch(c, SMART_HOST)
    if suffix == "cleangenius":  # fails closed: its own setting and the task state must be known (audit 5)
        return smart is not None and num(c, (4, 7)) is not None and not task_open(c)
    if suffix in ("suction_level", "mop_pad_humidity", "mop_temperature") and (
            smart is None or raw(c, (4, 26)) is None or mode(c) is None
            or (suffix == "mop_pad_humidity" and num(c, (4, 7)) is None)
            or (suffix == "mop_temperature" and not humidity and num(c, (28, 46)) is None)):
        return False  # fails closed on an unknown gate input (audit 5); 28.46: a model may never send it (#3)
    if genius(c) or custom(c):
        return False
    m = mode(c)
    if suffix == "cleaning_mode":
        return not (task_open(c) and m == "mopping_after_sweeping")
    if suffix == "suction_level":
        return m != "mopping"
    if suffix == "mop_pad_humidity":
        return not task_open(c) and m != "sweeping"
    if suffix == "cleaning_route":
        route = auto_switch(c, CLEAN_ROUTE)
        return not task_open(c) and route is not None and route > 0
    if suffix == "mop_temperature":
        return m != "sweeping"
    return False


def select_write(c, suffix, option, model=None):
    """(property, value) to write for an option, or None (unknown option, or 4.23 unknown for the mode)."""
    if suffix not in SELECTS or option not in select_options(suffix, model):
        return None
    if suffix == "cleangenius":
        return (4, 50), json.dumps({"k": SMART_HOST, "v": SELECTS[suffix][1].index(option)}, separators=(",", ":"))
    if suffix == "cleaning_route":
        if model in MOP_ROUTE_MODELS and option in ("intensive", "deep") and mode(c) not in (
                "mopping", "mopping_after_sweeping"):
            return None
        return (4, 50), json.dumps({"k": CLEAN_ROUTE, "v": ROUTE_WRITE[option]}, separators=(",", ":"))
    if suffix == "cleaning_mode":
        group = num(c, (4, 23))
        if group is None or not 0 <= group <= 0xFFFFFFFF:
            return None
        bits = next(b for b, name in MODE_BITS.items() if name == option)
        return (4, 23), (group & ~3) | bits  # §5.4: bits 0-1 replaced, the other bytes kept
    if suffix == "suction_level":
        return (4, 4), SELECTS[suffix][1].index(option)
    if suffix == "mop_pad_humidity":
        if group_humidity(c) is not None:  # §5.4: byte 2 replaced, the other bytes kept
            return (4, 23), (num(c, (4, 23)) & ~0xFF0000) | (t.MopPadHumidity[option.upper()] << 16)
        return (28, 1), HUMIDITY_WRITE[option]
    return (28, 46), SELECTS[suffix][1].index(option)  # mop_temperature
