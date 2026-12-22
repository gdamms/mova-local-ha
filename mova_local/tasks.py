"""Cleaning tasks (PHASE2 §A4, slice F3): zone, spot, go-to, follow path, shortcuts. Class M.

Provider `Tasks` (provider.py seam). Wiring line for slice W: `providers = [..., tasks.Tasks(), ...]` (no
constructor arguments).

send_commands (`vacuum.send_command`, closed style of ENTITIES §2.3: unknown keys refused, booleans and floats are
not ints, every refusal logged by reason only, never a value):
    clean_zone      {"zones": [[x0,y0,x1,y1], ...] or one flat [x0,y0,x1,y1], "repeats": 1..3}
                    -> 4/1 piid 1 = 19, piid 10 = {"areas":[[x0,y0,x1,y1,repeats,suction,water],...]}
                    [T dreame/device.py:4763-4884]
    clean_spot      {"points": [[x,y], ...] or one flat [x,y], "repeats": 1..3}
                    -> 4/1 piid 1 = 20, piid 10 = {"points":[[x,y,repeats,suction,water],...]} [T :4988-5095]
    goto            {"x": x, "y": y} -> 4/1 piid 1 = 23, piid 10 = {"tpoint":[[x,y,0,0]]} [T :5115-5135, the
                    "cruising" branch; the tiny-zone fallback for robots without cruising is not ported]
    follow_path     {"points": [[x,y], ...] 1..20} -> 4/1 piid 1 = 22, piid 10 = {"tpoint":[[x,y,0,1],...]}
                    [T :5199-5271; the predefined-points fallback needs map data and is not ported]
    start_shortcut  {"id": 25..128, present in 4.48} -> 4/1 piid 1 = 25, piid 10 = "<id>" [T :5273-5330]
Coordinates are robot millimetres, ints within the int16 range of the map frame header (frames._HEADER: robot
and charger x/y are int16). Whether a point is inside the map is not checked here (Tasshack does it from its map
model; F4's model has no bounds). The 4/1 status comes from the fixed STATUS table, never from params, so no input
can reach fast mapping (21) or mapping (2): those stay ingress-only with a ticket (guard R14).

Suction and water in the area and point items: as `commands._clean_segment` (cached 4.4, default 1; the humidity
level 1..3 from 28.1, else byte 2 of 4.23; default 2). Tasshack takes `status.suction_level` and `status.water_volume`
[T dreame/device.py:4779-4791, 5004-5012], and on a self-wash base `water_volume` is the mop pad humidity level
derived from the wetness level [T dreame/device.py:8151-8166].

CleanGenius (Q10): Tasshack turns 4.50 SmartHost off before a zone or spot clean and writes the old value back
when the clean is over [T dreame/device.py:4853-4860, 5065-5071, restore 1289-1293, 1449-1453]. Here that path
runs only when CLEANGENIUS_OFF_FIRST is True; the live test decides. Limit: the restore lives in the command's
task, so an add-on restart during the clean leaves CleanGenius off.

Sensor `shortcuts` (4.48, existence rule): state = number of shortcuts, attribute `shortcuts` = [{"id", "name",
"running"}], names base64-decoded [T dreame/device.py:5674-5700]. Creating, editing, renaming, pinning and deleting
shortcuts (4/8) live in shortcuts.py (PLAN3 slice B); delete is class X, ingress only.
"""
import asyncio
import base64
import binascii
import functools
import json
import logging
import time

from . import entities as ent
from .commands import CLEAN_PERIOD, FAN, WATER_LEVEL

log = logging.getLogger(__name__)

CLEANGENIUS_OFF_FIRST = False  # Q10 unknown: True = Tasshack's off-then-restore around zone and spot cleans
STATUS = {"clean_zone": 19, "clean_spot": 20, "follow_path": 22, "goto": 23, "start_shortcut": 25}  # tables.Status
GENIUS_TASKS = ("clean_zone", "clean_spot")
CLEAN = (4, 1)  # tables.ACTIONS["start_custom"]
SHORTCUTS = (4, 48)  # tables.PROPERTIES["shortcuts"]
AUTO_SWITCH = (4, 50)
SMART_HOST = "SmartHost"  # tables.AutoSwitchProperty.CLEANGENIUS
COORD = 32767  # int16, as the frame header's robot and charger positions
ZONE_MIN = 100  # mm; a side must be longer [inferred: Tasshack refuses <= 2 x grid size, 50 mm grid, :4832-4837]
MAX_ZONES, MAX_SPOTS, MAX_PATH, MAX_REPEATS = 10, 10, 20, 3  # zones and spots [inferred]; path [T :5261]
SHORTCUT_IDS = range(25, 129)  # [T :5278]
MAX_SHORTCUTS, NAME_MAX, VALUE_MAX = 64, 64, 65536
TASK_KEY = "tasks"  # one rate-limit key for every task: one start per CLEAN_PERIOD
WATCH, OPEN_WAIT, TASK_MAX = 5.0, 60.0, 8 * 3600.0  # s: cache check period; task seen open; give up waiting


class Refused(ValueError):
    pass


def _check(ok, why):
    if not ok:
        raise Refused(why)


def _coord(v):
    return type(v) is int and -COORD <= v <= COORD


def _items(value, size, most, what):
    """A list of `size`-int items (one flat item allowed), each coordinate within bounds."""
    if isinstance(value, list) and len(value) == size and all(type(v) is int for v in value):
        value = [value]
    _check(isinstance(value, list) and 1 <= len(value) <= most, f"{what} must be 1 to {most} items")
    _check(all(isinstance(i, list) and len(i) == size and all(_coord(v) for v in i) for i in value),
           f"each {what[:-1]} must be {size} ints within +-{COORD} mm")
    return value


def _repeats(params):
    r = params.get("repeats", 1)
    _check(type(r) is int and 1 <= r <= MAX_REPEATS, "repeats must be 1 to 3")
    return r


def _settings(c):
    """(suction, water) exactly as commands._clean_segment builds them."""
    suction = ent.num(c, FAN)
    return (suction if suction in range(4) else 1), WATER_LEVEL.get(ent.select(c, "mop_pad_humidity")[0], 2)


def _keys(params, allowed, required):
    _check(set(params) <= set(allowed), "unknown parameter")
    _check(set(required) <= set(params), f"{', '.join(required)} required")


def payload(name, params, c):
    """The piid 10 string for a task, or Refused(reason)."""
    js = functools.partial(json.dumps, separators=(",", ":"))
    if name == "clean_zone":
        _keys(params, ("zones", "repeats"), ("zones",))
        zones, r = _items(params["zones"], 4, MAX_ZONES, "zones"), _repeats(params)
        _check(all(abs(z[2] - z[0]) > ZONE_MIN and abs(z[3] - z[1]) > ZONE_MIN for z in zones),
               f"each zone side must be longer than {ZONE_MIN} mm")
        return js({"areas": [z + [r, *_settings(c)] for z in zones]})
    if name == "clean_spot":
        _keys(params, ("points", "repeats"), ("points",))
        points, r = _items(params["points"], 2, MAX_SPOTS, "points"), _repeats(params)
        return js({"points": [p + [r, *_settings(c)] for p in points]})
    if name == "goto":
        _keys(params, ("x", "y"), ("x", "y"))
        _check(_coord(params["x"]) and _coord(params["y"]), f"x and y must be ints within +-{COORD} mm")
        return js({"tpoint": [[params["x"], params["y"], 0, 0]]})
    if name == "follow_path":
        _keys(params, ("points",), ("points",))
        return js({"tpoint": [p + [0, 1] for p in _items(params["points"], 2, MAX_PATH, "points")]})
    _keys(params, ("id",), ("id",))  # start_shortcut
    sid, known = params["id"], shortcuts(ent.raw(c, SHORTCUTS))
    _check(type(sid) is int and sid in SHORTCUT_IDS, "id must be an int 25 to 128")
    _check(known is not None, "no shortcut list from the robot")
    _check(any(s["id"] == sid for s in known), "id is not in the robot's shortcut list")
    return str(sid)


def shortcuts(value):
    """4.48 (a JSON list of {"id", "name" base64, "state"}) -> [{"id", "name", "running"}]; None if unreadable.
    Bad items are skipped; names are capped at NAME_MAX characters. Never raises."""
    if not isinstance(value, str) or len(value) > VALUE_MAX:
        return None
    if value == "":
        return []
    try:
        items = json.loads(value)
    except (ValueError, RecursionError):
        return None
    if not isinstance(items, list):
        return None
    out = []
    for i in items[:MAX_SHORTCUTS]:
        if not (isinstance(i, dict) and type(i.get("id")) is int and i["id"] in SHORTCUT_IDS
                and isinstance(i.get("name"), str) and len(i["name"]) <= VALUE_MAX):
            continue
        try:
            name = base64.b64decode("".join(i["name"].split()), validate=True).decode("utf-8")  # line breaks allowed
        except (binascii.Error, ValueError):
            continue
        out.append({"id": i["id"], "name": name[:NAME_MAX], "running": i.get("state") in ("0", "1")})  # [T :5683-5687]
    return out


def _smart_host(v):
    return [{"siid": AUTO_SWITCH[0], "piid": AUTO_SWITCH[1], "value": json.dumps({"k": SMART_HOST, "v": v},
                                                                              separators=(",", ":"))}]


def _ok(result, what):
    code = result.get("code", 0) if isinstance(result, dict) else \
        next((r.get("code") for r in result if isinstance(r, dict)), None) if isinstance(result, list) else None
    if code != 0:
        log.warning("%s: robot answered code %.16r", what, code)
    return code == 0


async def _run(name, ctx, params):
    try:
        value = payload(name, params, ctx.cache)
    except Refused as e:
        log.info("%s refused: %s", name, e)
        return
    previous = ent.auto_switch(ctx.cache, SMART_HOST)
    genius = CLEANGENIUS_OFF_FIRST and name in GENIUS_TASKS and previous is not None and previous > 0
    if genius:
        genius = _ok(await ctx.call("set_properties", _smart_host(0), key="genius_off"), "CleanGenius off")
    try:
        result = await ctx.call("action", {"siid": CLEAN[0], "aiid": CLEAN[1], "in": [
            {"piid": 1, "value": STATUS[name]}, {"piid": 10, "value": value}]}, key=TASK_KEY, period=CLEAN_PERIOD)
    except Exception:  # a cancel at shutdown skips the restore (see the limit above)
        if genius:
            await _restore(ctx, previous)
        raise
    started = _ok(result, name)
    if started:
        ctx.last_repeats = (time.time(), params.get("repeats", 1))  # read by vacuum_card
        log.info("%s sent", name)
    if genius:
        if started:
            await _after_task(ctx)
            if ent.auto_switch(ctx.cache, SMART_HOST) not in (0, None, previous):
                log.info("CleanGenius was changed during the task: left as it is")
                return
        await _restore(ctx, previous)


async def _after_task(ctx):
    """Wait, on the cache only, until the task was seen open and then closed (or never opened)."""
    loop = asyncio.get_running_loop()
    end = loop.time() + OPEN_WAIT
    while not ent.task_open(ctx.cache):
        if loop.time() > end:
            return
        await asyncio.sleep(WATCH)
    end = loop.time() + TASK_MAX
    while ent.task_open(ctx.cache) and loop.time() < end:
        await asyncio.sleep(WATCH)


async def _restore(ctx, previous):
    for attempt in range(2):
        try:
            _ok(await ctx.call("set_properties", _smart_host(previous), key="genius_restore"), "CleanGenius restore")
            return
        except Exception as e:  # rate cap or robot away: one more try, then say so
            log.warning("CleanGenius restore failed: %s", type(e).__name__)
            if attempt == 0:
                await asyncio.sleep(WATCH)
    log.warning("CleanGenius left off: set it back in its select")


class Tasks:
    name = "tasks"
    poll = (SHORTCUTS,)
    commands = {}
    routes = {}
    send_commands = {n: functools.partial(_run, n) for n in STATUS}

    def configs(self, ctx):
        if ctx.value(*SHORTCUTS) is not None:
            yield "sensor", "shortcuts", {"name": "Shortcuts", "icon": "mdi:playlist-play"}

    def states(self, ctx):
        value = ctx.value(*SHORTCUTS)
        if value is None:
            return {}
        items = shortcuts(value)
        if items is None:
            return {"shortcuts": (None, None, False)}
        return {"shortcuts": (str(len(items)), {"shortcuts": items}, True)}
