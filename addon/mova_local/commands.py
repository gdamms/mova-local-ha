"""Commands of the `all` entities (ENTITIES §5.1, §5.5, §5.6, §7): HA payload -> one fixed robot call.

Every call goes through robot.call with the INTERNAL origin, so the guard sees it (§7.1). Handlers build robot
params from table keys and validated ints only: no HA string reaches the robot (§7.4). Payloads are never
logged (E10). Entry points are synchronous and never raise; the work runs in tasks.
"""
import asyncio
import collections
import json
import logging
import math
import time
from random import randrange

from . import entities as ent
from .broker import RobotOffline
from .guard import INTERNAL, Denied
from .robot import RobotError
from .tables import ACTIONS

log = logging.getLogger(__name__)

QUICK_DELAY = 0.3  # s: the written property alone is read this soon; the REFRESH_DELAY read still follows
REFRESH_DELAY = 2.0  # §4.1: one read of the state properties and the written one, 2 s after a command
REFRESH = ((2, 1), (3, 2), (4, 1), (4, 7), (4, 25))
PER_TOPIC = 1.0  # §7.6: one per second per topic
GLOBAL_MAX, GLOBAL_WINDOW = 20, 10.0  # §7.6: all classes together, except the never-dropped ones
ERRORS = (Denied, RobotOffline, RobotError, TimeoutError)

START, PAUSE, CHARGE, STOP = ACTIONS["start"], ACTIONS["pause"], ACTIONS["charge"], ACTIONS["stop"]
LOCATE, WASH, AUTO_EMPTY = ACTIONS["locate"], ACTIONS["start_washing"], ACTIONS["start_auto_empty"]
FAN = (4, 4)
AUTO_MOUNT = (4, 45)
CLEAN, REQUEST_MAP = ACTIONS["start_custom"], ACTIONS["request_map"]
REMOTE = (4, 15)
MAP_EDIT = ACTIONS["update_map_data"]  # 6/2
SELECT_MAP_WAIT = 1.5  # PROTOCOL §9: seconds between the saved-map selection and the room clean
MAP_REQUEST = '{"req_type":1,"frame_type":"I","force_type":1}'  # §1, as extras.py sends it
ROOM_CLEAN = 18  # §1: 4/1 piid 1 for a room clean
MAX_ROOMS, MAX_REPEATS = 32, 3  # §2.3
ROTATION, VELOCITY = 180, 300  # §2.3 bounds [inferred]
CLEAN_PERIOD, MAP_PERIOD, STEP_PERIOD = 5.0, 3.0, 0.2  # §7.6
WATCHDOG = 2.5  # §7.7: a 0/0 step this long after the last non-zero one
AUDIO_GAP = 30.0  # §2.3: audio "true" on the first step after this many seconds without one
WATER_LEVEL = {"slightly_dry": 1, "moist": 2, "wet": 3}  # §2.3: the humidity select's level, 1..3
PAYLOAD_MAX = 32768  # a map edit (vacuum_card.py) holds whole lists
FRESH = ((4, 25), (4, 1), (4, 7), (4, 17))  # read right before routing stop and pause: station, status, task
FRESH_TIMEOUT = 2.0  # a stop is never held longer than this; a failed read sends the plain call
ORDER_WAIT = FRESH_TIMEOUT + 0.5  # an immediate command waits at most this for the one before it to go out
COALESCE = 1.0  # an identical stop, pause, dock or 0/0 within this many seconds goes out once
REMOTE_MAX = 60  # inferred: remote steps per GLOBAL_WINDOW in their own bucket (5 per s at STEP_PERIOD)
BUILT_IN_COMMANDS = frozenset({"clean_segment", "remote_control_move_step", "request_map"})  # §2.3


class RateLimited(Exception):
    """A provider call refused by the rate limiter; nothing was sent."""


def action(pair, value=None):
    """(method, params, written property) for an action; value is the fixed piid 10 string of 4/4."""
    ins = [] if value is None else [{"piid": 10, "value": value}]
    return "action", {"siid": pair[0], "aiid": pair[1], "in": ins}, None


def set_prop(key, value):
    return "set_properties", [{"siid": key[0], "piid": key[1], "value": value}], key


def fresh(build, keys, fallback=None):
    """Mark build to run after a fresh read of keys; on a failed read run fallback instead, or nothing."""
    build.fresh, build.fallback = keys, fallback
    return build


def word(payload, limit=64):
    """A short ASCII command word, or None."""
    if not isinstance(payload, bytes) or len(payload) > limit:
        return None
    try:
        return payload.decode("ascii")
    except UnicodeDecodeError:
        return None


class Commands:
    def __init__(self, robot, rooms=lambda: None, saved_map_id=lambda: None, segments=lambda: None):
        """rooms(): room ids of the current map (§6.5), or None while no map is known. saved_map_id(): the map id
        to select before a room clean (option select_saved_map_before_room_clean, PROTOCOL §9), or None.
        segments(): HA segment id -> room id of the current map (§2.3), or None while no map is known."""
        self.robot, self.rooms, self.saved_map_id, self.segments = robot, rooms, saved_map_id, segments
        self._map_waiting = False  # a 6/1 request waits for its reply
        self._last_step = -math.inf  # loop time of the last remote step sent
        self._last_move = -math.inf  # loop time of the last non-zero remote step sent
        self._remote_epoch = 0  # bumped by stop, pause, dock and 0/0: a move built before it is never sent
        self._never_dropped = {}  # stop, pause, dock, 0/0 -> loop time last accepted (COALESCE)
        self._watchdog = None
        self._last = {}  # rate-limit key -> loop time of the last send
        self._waiting = {}  # key -> builder waiting for its slot ("replace" keys)
        self._sent = collections.defaultdict(collections.deque)  # bucket -> loop times of capped sends in the window
        self._cap_logged = -math.inf
        self._refresh, self._refresh_task = set(), None
        self._tasks = set()
        self._order = None  # future of the latest immediate command: done once it went out (or gave up)
        self.extra = {}  # provider send_commands: name -> async handler(params), ctx bound (provider.Context)

    async def stop(self):
        """Shutdown: cancel the work; one final 0/0 only when a move went out within the last WATCHDOG seconds."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if asyncio.get_running_loop().time() - self._last_move < WATCHDOG:
            await self._call(*self._step(0, 0))

    # entry points

    def vacuum(self, payload):
        """§5.1 vacuum commands. pause, stop and return_to_base are never dropped or delayed (§7.6)."""
        c, w = self.robot.cache, word(payload)
        if w == "start":
            self._limited("start", "drop", lambda: action(WASH, "1,1") if ent.washing_paused(c) else action(START))
        elif w in ("pause", "stop", "return_to_base"):
            self._drop_remote()  # no queued move and no watchdog 0/0 after these
            self._last_move = -math.inf  # nor a shutdown 0/0
            if self._coalesced(w):
                return
            if w == "pause":
                self._now(fresh(lambda: action(WASH, "1,0") if ent.washing(c) else action(PAUSE), FRESH,
                                lambda: action(PAUSE)))
            elif w == "stop":
                self._now(fresh(lambda: action(WASH, "3,0") if ent.drying(c) and not ent.task_open(c)
                                else action(STOP), FRESH, lambda: action(STOP)))
            else:
                self._now(lambda: action(CHARGE))
        elif w == "locate":
            self._limited("locate", "drop", lambda: action(LOCATE))
        else:
            log.info("vacuum command refused: not a supported command word")

    def fan_speed(self, payload):
        w = word(payload)
        if w not in ent.FAN_SPEEDS:
            log.info("fan speed refused: not one of the listed speeds")
            return
        self._limited("fan_speed", "replace", lambda: set_prop(FAN, ent.FAN_SPEEDS.index(w)))

    def press(self, suffix):
        """§5.5 buttons; a press while unavailable is refused."""
        c = self.robot.cache
        if not ent.button_available(c, suffix):
            log.info("button %s refused: unavailable", suffix)
            return
        if suffix == "start_auto_empty":
            build = lambda: action(AUTO_EMPTY)  # noqa: E731
        elif suffix == "self_clean":
            build = lambda: action(WASH, "1,0" if ent.washing(c) else "1,1" if ent.washing_paused(c) else "2,1")  # noqa: E731
        else:
            build = lambda: action(WASH, "3,0" if ent.drying(c) else "3,1")  # noqa: E731
        self._limited(f"button/{suffix}", "drop", build)

    def switch(self, payload):
        """§5.6 auto mop mounting: "on" / "off" -> 4.45 = 1 / 0."""
        value = {"on": 1, "off": 0}.get(word(payload))
        if value is None:
            log.info("switch refused: payload is not on or off")
            return
        self._limited("switch/auto_mount_mop", "replace", lambda: set_prop(AUTO_MOUNT, value))

    def select(self, suffix, payload):
        """§5.4: an option of the select -> one property write. Refused when unavailable or not an option."""
        c, option = self.robot.cache, word(payload)
        model = getattr(getattr(self.robot, "cfg", None), "device_model", None)
        if suffix not in ent.SELECTS or option not in ent.select_options(suffix, model):
            log.info("select %s refused: not one of its options", suffix if suffix in ent.SELECTS else "?")
            return
        target = ent.select_write(c, suffix, option, model) if ent.select_available(c, suffix) else None
        if target is None:
            log.info("select %s refused: unavailable", suffix)
            return

        def build():  # values read at send time, so a waiting write keeps the newest other bytes of 4.23
            write = ent.select_write(c, suffix, option, model) if ent.select_available(c, suffix) else None
            return None if write is None or write[0] != target[0] else set_prop(*write)  # moved by the read: refused
        if target[0] == (4, 23):  # the other bytes of 4.23 come from a read right before the write
            fresh(build, ((4, 23),))
        self._limited(f"select/{suffix}", "replace", build)

    def send_command(self, payload):
        """§2.3: a closed table; the bare command word or one JSON object {"command": ..., params}."""
        parsed = _command(payload)
        if parsed is None:
            log.info("send_command refused: not a command word or a JSON object with a command")
            return
        name, params = parsed
        if name == "clean_segment":
            self._clean_segment(params)
        elif name == "remote_control_move_step":
            self._remote_step(params)
        elif name == "request_map" and not params:
            if self._map_waiting:
                return  # §6.4: a request while one waits for its reply is dropped
            if ent.on_dock(self.robot.cache) and not ent.task_open(self.robot.cache):
                log.info("request_map skipped: docked with no task, the robot does not answer")  # §6.4
                return
            self._limited("request_map", "drop", lambda: ("action", {
                "siid": REQUEST_MAP[0], "aiid": REQUEST_MAP[1], "in": [{"piid": 2, "value": MAP_REQUEST}]}, None),
                MAP_PERIOD)
        elif name in self.extra:
            self._spawn(self._provider_send(name, params))
        else:
            log.info("send_command %.40r refused: not in the command table", name)

    def clean_segments(self, payload):
        """§2.3 `vacuum.clean_area`: a JSON list of segment ids -> one clean_segment of their rooms, in that order.
        Ids of another saved map are left out, as the integration does [Tasshack: vacuum.py `async_clean_segments`],
        and so are ids of a room the map no longer has [inferred]; with none left the command is refused."""
        ids, known = _segment_ids(payload), self.segments()
        rooms = [known[i] for i in ids if i in known] if ids and known else []
        why = ("not a JSON list of segment ids" if not ids else "no map yet" if known is None else
               "no segment of the current map" if not rooms else None)
        if why:
            log.info("clean_segments refused: %s", why)
            return
        if len(rooms) < len(ids):
            log.info("clean_segments: %d of %d segments not on the current map, left out", len(ids) - len(rooms),
                     len(ids))
        self._clean_segment({"segments": rooms})

    async def _provider_send(self, name, params):
        try:
            await self.extra[name](params)
        except Exception as e:  # a provider bug or a refused call ends this command only
            log.warning("send_command %.40r failed: %s", name, type(e).__name__)

    async def provider_call(self, method, params, key=None, period=PER_TOPIC):
        """provider.Context.call: see its docstring. Writes share the global cap and get the read-back."""
        if method == "get_properties":
            return await self.robot.get_properties([(i["siid"], i["piid"]) for i in params])
        if key is None:
            ids = [params] if isinstance(params, dict) else params
            key = (method, tuple(tuple(i.get(k) for k in ("siid", "aiid", "piid")) for i in ids if isinstance(i, dict)))
        now = asyncio.get_running_loop().time()
        if now < self._last.get(("provider", key), -math.inf) + period or not self._cap(now):
            raise RateLimited(f"{method}: rate limit")
        self._last[("provider", key)] = now
        result = await self.robot.call(method, params, origin=INTERNAL)
        self._read_later([(i["siid"], i["piid"]) for i in params if isinstance(i, dict)]
                         if method == "set_properties" else [])
        return result

    def _clean_segment(self, params):
        segments, repeats = params.get("segments"), params.get("repeats", 1)
        ids = [segments] if type(segments) is int else segments
        rooms = self.rooms()
        why = ("unknown parameter" if set(params) - {"segments", "repeats"} else
               "segments must be 1 to 32 distinct room ids" if not (
                   isinstance(ids, list) and 1 <= len(ids) <= MAX_ROOMS and all(type(i) is int for i in ids)
                   and len(set(ids)) == len(ids)) else
               "repeats must be 1 to 3" if not (type(repeats) is int and 1 <= repeats <= MAX_REPEATS) else
               "no map yet" if rooms is None else
               "a room is not on the current map" if not set(ids) <= set(rooms) else None)
        if why:
            log.info("clean_segment refused: %s", why)
            return
        self.last_repeats = (time.time(), repeats)  # read by vacuum_card
        c = self.robot.cache

        def build():
            suction = ent.num(c, FAN)
            suction = suction if suction in range(4) else 1
            water = WATER_LEVEL.get(ent.select(c, "mop_pad_humidity")[0], 2)
            selects = json.dumps({"selects": [[i, repeats, suction, water, 1] for i in ids]}, separators=(",", ":"))
            return "action", {"siid": CLEAN[0], "aiid": CLEAN[1], "in": [
                {"piid": 1, "value": ROOM_CLEAN}, {"piid": 10, "value": selects}]}, None
        self._limited("clean_segment", "refuse", build, CLEAN_PERIOD)

    def _remote_step(self, params):
        rotation, velocity = params.get("rotation"), params.get("velocity")
        if set(params) != {"rotation", "velocity"} or type(rotation) is not int or type(velocity) is not int \
                or not (-ROTATION <= rotation <= ROTATION and -VELOCITY <= velocity <= VELOCITY):
            log.info("remote_control_move_step refused: rotation and velocity must be ints within bounds")
            return
        if rotation == 0 and velocity == 0:
            self._drop_remote()  # a stop drops a waiting move
            if asyncio.get_running_loop().time() - self._last_move > WATCHDOG:
                log.info("remote stop refused: no move was sent in the last %.1f s", WATCHDOG)
                return
            if not self._coalesced("remote_stop"):
                self._now(lambda: self._step(0, 0))
            return
        c = self.robot.cache
        if ent.washing(c) or ent.drying(c) or ent.has_error(c):
            log.info("remote_control_move_step refused: washing, drying or in error")
            return
        epoch = self._remote_epoch
        self._limited("remote_step", "replace",
                      lambda: self._step(velocity, rotation) if epoch == self._remote_epoch else None, STEP_PERIOD,
                      "remote")

    def _drop_remote(self):
        self._remote_epoch += 1  # also a move already spawned but not yet sent
        self._waiting.pop("remote_step", None)
        self._disarm()

    def _coalesced(self, key):
        """True when the same never-dropped command was accepted within COALESCE seconds (it is not sent)."""
        now = asyncio.get_running_loop().time()
        if now - self._never_dropped.get(key, -math.inf) < COALESCE:
            log.info("%s within %.0f s of the same one: sent once", key, COALESCE)
            return True
        self._never_dropped[key] = now
        return False

    def _step(self, velocity, rotation):
        """The 4.15 string, built at send time: audio on the first step after AUDIO_GAP, a fresh random."""
        now = asyncio.get_running_loop().time()
        audio = "true" if now - self._last_step > AUDIO_GAP else "false"
        self._last_step = now
        if velocity or rotation:
            self._last_move = now
            self._arm()
        value = '{"spdv":%d,"spdw":%d,"audio":"%s","random":%d}' % (velocity, rotation, audio, randrange(65535))
        return set_prop(REMOTE, value)

    def _arm(self):
        self._disarm()
        self._watchdog = self._spawn(self._watch())

    def _disarm(self):
        if self._watchdog is not None and self._watchdog is not asyncio.current_task():
            self._watchdog.cancel()
        self._watchdog = None

    async def _watch(self):
        """§7.7: silence after a move means the page or the link is gone: stop once."""
        await asyncio.sleep(WATCHDOG)
        if "remote_step" in self._waiting:
            return  # a newer move is about to go out and re-arms this
        self._watchdog = None
        log.info("remote control: no step for %.1f s, sending a stop", WATCHDOG)
        epoch = self._remote_epoch
        error = await self._send(lambda: self._step(0, 0))
        if isinstance(error, (RobotOffline, TimeoutError)) and epoch == self._remote_epoch:  # no stop/dock since
            log.info("remote control: stop not delivered, sending it once more")
            await self._send(lambda: self._step(0, 0))

    # rate limits (§7.6)

    def _now(self, build):
        """Immediate commands reach the robot in arrival order (stop then dock stays stop then dock)."""
        prev, mine = self._order, asyncio.get_running_loop().create_future()
        self._order = mine
        self._spawn(self._send(build, after=prev, done=mine))

    def _limited(self, key, mode, build, period=PER_TOPIC, bucket="global"):
        """mode "drop": excess is dropped; "refuse": dropped and logged; "replace": the newest waits for its slot."""
        now = asyncio.get_running_loop().time()
        due = self._last.get(key, -math.inf) + period
        if mode == "replace" and (key in self._waiting or now < due):
            if key not in self._waiting:
                self._spawn(self._later(key, due - now, bucket))
            self._waiting[key] = build
            return
        if now < due:
            if mode == "refuse":
                log.info("%s refused: rate limit", key)
            return
        if self._cap(now, bucket):
            self._last[key] = now
            self._spawn(self._send(build))

    async def _later(self, key, delay, bucket):
        await asyncio.sleep(delay)
        build = self._waiting.pop(key, None)
        now = asyncio.get_running_loop().time()
        if build is not None and self._cap(now, bucket):
            self._last[key] = now
            await self._send(build)

    def _cap(self, now, bucket="global"):
        sent = self._sent[bucket]
        while sent and sent[0] <= now - GLOBAL_WINDOW:
            sent.popleft()
        if len(sent) >= (REMOTE_MAX if bucket == "remote" else GLOBAL_MAX):
            if self._cap_logged <= now - GLOBAL_WINDOW:
                log.warning("command refused: more than %d robot commands in %.0f s", GLOBAL_MAX, GLOBAL_WINDOW)
                self._cap_logged = now
            return False
        sent.append(now)
        return True

    # robot

    async def _send(self, build, after=None, done=None):
        """Run one built call. Returns the error it failed with, else None.
        after/done order immediate commands: wait (bounded) for the previous one to go out, then mark this one out."""
        try:
            if getattr(build, "fresh", None) and not await self._read_fresh(build.fresh):
                build = build.fallback
                if build is None:
                    log.info("command refused: the read right before it failed")
                    return None
            item = build()
            if item is None:
                return None
            if after is not None and not after.done():
                try:
                    await asyncio.wait_for(asyncio.shield(after), ORDER_WAIT)
                except TimeoutError:
                    pass
            if done is not None and not done.done():
                done.set_result(None)  # set just before our publish; a waiter runs only after we yield inside it
            return await self._dispatch(*item)
        finally:
            if done is not None and not done.done():
                done.set_result(None)

    async def _dispatch(self, method, params, written):
        if method == "action" and (params["siid"], params["aiid"]) == CLEAN and (map_id := self.saved_map_id()) is not None:
            await self._call("action", {"siid": MAP_EDIT[0], "aiid": MAP_EDIT[1], "in": [
                {"piid": 4, "value": json.dumps({"sm": {}, "mapid": map_id}, separators=(",", ":"))}]}, None)
            await asyncio.sleep(SELECT_MAP_WAIT)
        if method == "action" and (params["siid"], params["aiid"]) == REQUEST_MAP:
            self._map_waiting = True
            try:
                return await self._call(method, params, written)
            finally:
                self._map_waiting = False
        return await self._call(method, params, written)

    async def _read_fresh(self, keys):
        """True when every key was read with code 0 within FRESH_TIMEOUT (the cache then holds the new values)."""
        try:
            items = await asyncio.wait_for(self.robot.get_properties(list(keys), FRESH_TIMEOUT), FRESH_TIMEOUT)
        except Exception as e:  # any failure, expected or not, falls back: a stop must never be swallowed here
            log.info("read before the command failed: %s", type(e).__name__)
            return False
        if not isinstance(items, list):
            return False
        ok = {(i.get("siid"), i.get("piid")) for i in items
              if isinstance(i, dict) and i.get("code") == 0 and "value" in i}  # as robot._cache_items caches
        return set(keys) <= ok

    async def _call(self, method, params, written):
        what = f"{method} {params['siid']}/{params['aiid']}" if method == "action" else \
            f"{method} {written[0]}.{written[1]}"
        try:
            result = await self.robot.call(method, params, origin=INTERNAL)
        except ERRORS as e:
            log.warning("%s failed: %s", what, type(e).__name__)
            return e
        if isinstance(result, list):  # set_properties: one item per property
            code = next((r.get("code") for r in result if isinstance(r, dict)), None)
        else:
            code = result.get("code", 0) if isinstance(result, dict) else None
        if code != 0:
            log.warning("%s: robot answered code %.16r", what, code)
        else:
            log.info("%s sent", what)
        if written == REMOTE:
            return None  # no read-back of remote steps
        if written is not None:
            self._spawn(self._read_soon(written))
        self._read_later([] if written is None else [written])

    async def _read_soon(self, written):
        await asyncio.sleep(QUICK_DELAY)
        try:
            await self.robot.get_properties([written])
        except ERRORS as e:
            log.info("quick read-back failed: %s", type(e).__name__)

    def _read_later(self, written):
        """§4.1: the state properties and the written ones, read REFRESH_DELAY after the command."""
        self._refresh.update(REFRESH)
        self._refresh.update(written)
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = self._spawn(self._read_back())

    async def _read_back(self):
        while self._refresh:  # commands answered during a read get their own read after it
            await asyncio.sleep(REFRESH_DELAY)
            keys = list(REFRESH) + sorted(self._refresh - set(REFRESH))
            self._refresh = set()
            try:
                await self.robot.get_properties(keys)
            except ERRORS as e:
                log.info("read-back after a command failed: %s", type(e).__name__)

    def _spawn(self, coro):
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task


def _command(payload):
    """(name, params) from a send_command payload, or None. Duplicate JSON keys are refused."""
    if not isinstance(payload, bytes) or not payload or len(payload) > PAYLOAD_MAX:
        return None
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not text.startswith("{"):
        return (text, {}) if text.isascii() and text.replace("_", "").isalnum() and len(text) <= 64 else None
    try:
        obj = json.loads(text, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("command"), str):
        return None
    name = obj.pop("command")
    return name, obj


def _segment_ids(payload):
    """The segment ids of a clean_segments payload (a JSON list of strings), or None."""
    if not isinstance(payload, bytes) or len(payload) > PAYLOAD_MAX:
        return None
    try:
        ids = json.loads(payload.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    return ids if isinstance(ids, list) and all(isinstance(i, str) for i in ids) else None


def _unique(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)
