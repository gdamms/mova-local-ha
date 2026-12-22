"""Robot side of the broker: request/reply calls, property cache, core poll, dev_start and query replies,
and the only writer of `/ctrl/` (PROTOCOL §4.3-§5).

Every command to the robot leaves through _send_ctrl, which publishes the guard's canonical params
and nothing else (RULES R1-R4). Robot payloads are data (R5): bad JSON or odd shapes are logged, never raised.
"""
import asyncio
import itertools
import json
import logging
import time

from . import entities, queries
from .broker import RobotOffline
from .guard import INTERNAL, TOP_LEVEL, Denied
from .tables import PROPERTIES

log = logging.getLogger(__name__)

CALL_TIMEOUT = 8.0  # PROTOCOL §4.3: the reference's own calls
BLOCK = 12  # PROTOCOL §4.4: get_properties in blocks of at most 12
POLL_DELAY = 4.0  # PROTOCOL §4.4: first core read about 4 s after connect
POLL_RETRY = 15.0  # a read that failed is tried again soon, not only at the next safety tick or dev_start:
# right after a reconnect the robot sends dev_start at once but answers get_properties only a little later
# (observed fw 4.3.9: the first read after the daily reconnect times out), so one failed read must not leave
# the cache stale and `polled` False until SAFETY_IDLE
RECENT_EVENTS = 256  # inferred: identical events within the last 256 are resends (a clean record has a unique start time)
EVENT_MAX = 64 * 1024  # inferred: cap on one stored event (about 1 KB per clean, HA-INTEGRATION §6)

# PROTOCOL §4.4 step 5, by table name.
# inferred: RULES §3.3 calls 11.2 and 16.2 the life level, the table calls 11.1 and 16.1 "*_left";
# both piids of each consumable are read until the robot shows which is which.
# inferred: "station status" is read as self_wash_base_status (4.25); the spec names no property.
CORE = tuple(PROPERTIES[n] for n in (
    "state", "error", "battery_level", "charging_status", "task_status",
    "cleaning_time", "cleaned_area", "cleaning_progress", "suction_level", "water_volume", "cleaning_mode",
    "main_brush_left", "main_brush_time_left", "side_brush_left", "side_brush_time_left",
    "filter_left", "filter_time_left", "sensor_dirty_left", "sensor_dirty_time_left",
    "scale_inhibitor_time_left", "scale_inhibitor_left",
    "first_cleaning_date", "total_cleaning_time", "cleaning_count", "total_cleaned_area", "total_runtime",
    "self_wash_base_status",
))
# EXTRAS §4.5: read at connect for the discovery sensors and the voice-pack state; kept out of CORE,
# which is all the unauthenticated /api/state shows.
EXTRA = tuple(PROPERTIES[n] for n in (
    "schedule", "second_cleaning_status", "add_cleaning_area_status", "add_cleaning_area_result",
    "voice_packet_id", "voice_change_status",
    # 7.10/7.15: listen-language value and option list; read here so `extras` has them at connect too
    # (the settings select is only published with `all`; the compat path serves iotstatus/props).
    "voice_assistant_language", "listen_language",
))
# ENTITIES §4.1: every property the `all` entities read that CORE and EXTRA do not. "9.1 to 16.2" is read as the
# consumables only (all in CORE already); 28.47 (full-battery level) is added because §5.2 uses it.
ENTITY = ((4, 1), (4, 6), (4, 17), (4, 18), (4, 26), (4, 40), (4, 41), (4, 45), (4, 50), (4, 52), (4, 53), (4, 58),
          (4, 64), (15, 3), (15, 5), (27, 1), (27, 2), (27, 3), (27, 4), (27, 5), (27, 15), (28, 1), (28, 46),
          (28, 47), (30, 1), (30, 2))
SAFETY_BUSY = 60.0  # ENTITIES §4.1 [inferred]: seconds between safety polls while a task is open or off the dock
SAFETY_IDLE = 300.0  # docked, no task



def _shape(params):
    """Params for a log line: keys, numbers and short strings only; robot data stays data (R5)."""
    if not isinstance(params, dict):
        return type(params).__name__
    return {str(k)[:32]: v if isinstance(v, (int, float, bool)) or (isinstance(v, str) and len(v) <= 24)
            else type(v).__name__ for k, v in list(params.items())[:12]}

class RobotError(Exception):
    """The robot answered a call with an error instead of a result."""


def _json(payload):
    try:
        msg = json.loads(payload)
    except (ValueError, UnicodeDecodeError):
        return None
    return msg if isinstance(msg, dict) else None


def _msg_id(msg, data):
    # PROTOCOL §5: the id may sit at data.id instead of the top level.
    # inferred: the same fallback is used for /recv/ replies (§4.3 only names the top-level id).
    for v in (msg.get("id"), data.get("id")):
        if type(v) is int and v >= 0:
            return v
    return None


def _with_did(params, did):
    # inferred: one robot per add-on, so the robot's own DID is written into every item, overriding the caller's.
    if isinstance(params, dict) and "siid" in params:
        return {**params, "did": did}
    if isinstance(params, list):
        return [{**p, "did": did} if isinstance(p, dict) else p for p in params]
    return params


class Robot:
    def __init__(self, broker, guard, cfg, clock=time.time, poll_delay=POLL_DELAY, providers=()):
        self.broker, self.guard, self.cfg, self._clock, self._poll_delay = broker, guard, cfg, clock, poll_delay
        self.providers = tuple(providers)  # their `poll` pairs are read with ENTITY (provider.py)
        self.polled = False  # True once a full read (CORE, EXTRA and, for `all`, ENTITY) has succeeded
        self.firmware = None
        self.remember_firmware = lambda fw: None  # __main__: persist it, the robot reports it only now and then
        self.otc = {}  # last _otc.info params from the robot (HA-INTEGRATION §3.4)
        self.last_seen = None
        self.connected_at = None  # epoch s of the last robot connect or takeover: the cache may predate it
        self.cache = {}  # (siid, piid) -> (value, update time in ms)
        self.changed = lambda: None  # discovery: something new to publish, without waiting for its next tick
        self._pending = {}  # call id -> future
        self._seen_kinds = set()
        self._recent_events = {}  # insertion-ordered set of recent event keys  # (topic kind, method) pairs already logged once
        self._tasks = set()
        self._ids = itertools.count(1001)  # PROTOCOL §4.3: the reference starts ids at 1001
        self._mids = itertools.count(int(clock()))  # a separate increasing integer, time-derived
        self._props_cbs = []
        self._wake = None  # set to ask the poll loop for a full read (dev_start)
        self._event_cbs = []
        broker.on_robot_publish(self._on_publish)
        broker.on_robot_state(self._on_state)

    def entity_pairs(self, skip=()):
        """ENTITY plus every provider poll pair not in CORE, ENTITY or `skip`, in order.

        A full read passes EXTRA as `skip` (those were just read); the timed safety poll passes nothing,
        so provider pairs that also sit in EXTRA (7.10/7.15) are still refreshed there.
        """
        known = set(CORE) | set(ENTITY) | set(skip)
        pairs = [pair for p in self.providers for pair in getattr(p, "poll", ())]
        good = [pair for pair in pairs if isinstance(pair, tuple) and len(pair) == 2 and all(type(i) is int for i in pair)]
        if len(good) != len(pairs):
            log.warning("provider poll pairs that are not (siid, piid) skipped")
        return ENTITY + tuple(dict.fromkeys(pair for pair in good if pair not in known))

    def on_properties(self, cb):
        """cb(items) with the raw items of every get_properties reply, after the cache update."""
        self._props_cbs.append(cb)

    def on_event(self, cb):
        """cb(siid, eiid, arguments) for every valid event_occured push (HA-INTEGRATION §6)."""
        self._event_cbs.append(cb)

    def state(self):
        """Snapshot for GET /api/state. Online = a device_* session exists now (RULES §4)."""
        # inferred: only the core properties, keyed "siid.piid"; other cached values (serial number, map blobs)
        # stay out of an unauthenticated endpoint.
        props = {f"{s}.{p}": self.cache[(s, p)][0] for s, p in CORE if (s, p) in self.cache}
        return {"online": self.broker.robot_online, "last_seen": self.last_seen, "firmware": self.firmware,
                "properties": props}

    # robot-bound

    async def call(self, method, params, timeout=CALL_TIMEOUT, origin=INTERNAL):
        """Send one command and wait for its /recv/ reply; returns data.result.

        Raises at once: Denied (guard), RobotOffline (not connected, or it drops while waiting).
        Raises TimeoutError after timeout (some methods never get a reply, PROTOCOL §4.3).
        """
        rid = self._send_ctrl(method, params, origin)
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut  # no await since the publish: the reply cannot have been read yet
        try:
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(rid, None)

    async def get_properties(self, pairs, timeout=CALL_TIMEOUT, origin=INTERNAL):
        """Read (siid, piid) pairs in blocks of BLOCK, one block at a time. Returns the robot's items, cache updated."""
        out = []
        for i in range(0, len(pairs), BLOCK):  # inferred: sequential, one block in flight, gentler on the robot
            block = [{"siid": s, "piid": p} for s, p in pairs[i:i + BLOCK]]
            result = await self.call("get_properties", block, timeout, origin)
            if isinstance(result, list):
                self._cache_items(result, need_code=True)
                got = {(it.get("siid"), it.get("piid")) for it in result
                       if isinstance(it, dict) and type(it.get("siid")) is int and type(it.get("piid")) is int}
                for pair in pairs[i:i + BLOCK]:
                    if pair not in got:  # left out of the answer: the robot has no such property either
                        self.cache[(entities.ABSENT, *pair)] = int(self._clock() * 1000)
                for cb in self._props_cbs:  # PROTOCOL §4.4 step 6, core poll and relay alike
                    try:
                        cb(result)
                    except Exception:
                        log.exception("properties callback failed")
                out.extend(result)
            else:
                log.warning("get_properties reply is not a list")
        return out

    def _cache_items(self, items, need_code):
        now = int(self._clock() * 1000)
        for it in items:
            if not isinstance(it, dict):
                continue
            key = (it.get("siid"), it.get("piid"))
            if not all(type(k) is int for k in key):
                continue
            code = it.get("code")
            if need_code and type(code) is int and code != 0:
                self.cache[(entities.ABSENT, *key)] = now  # the robot has no such property (entities.absent)
                continue
            if "value" not in it or (need_code and code != 0):
                continue  # PROTOCOL §4.3: code 0 means valid
            if self.cache.get(key, (None,))[0] != it["value"]:
                self.changed()
            self.cache[key] = (it["value"], now)
            self.cache.pop((entities.ABSENT, *key), None)

    def _send_ctrl(self, method, params, origin):
        """Guard, then publish one command on /ctrl/<DID>/. Returns its id. No await between check and publish."""
        did = self.broker.did
        topic = f"/ctrl/{did}/"
        # inferred: reachability first, because a passing 4/6 check is ledgered for good (R3) and must not be wasted.
        if did is None or not self.broker.robot_reachable(topic):
            raise RobotOffline("robot not connected or not subscribed to /ctrl/")
        if method == "vendor_lic" and getattr(self.cfg, "hub_stock_licence", False):  # here, so that no origin gets around it
            raise Denied("R4", "hub_stock_licence is on: the robot keeps its own licence")
        safe = self.guard.check(method, _with_did(params, did), origin)
        rid = next(self._ids)
        envelope = {"mid": next(self._mids), "did": did, "id": rid, "method": method, "from": "userIot"}
        envelope.update(safe if method in TOP_LEVEL else {"params": safe})  # R21: fields beside "method"
        self.broker.send_to_robot(topic, json.dumps(envelope, separators=(",", ":")).encode())
        return rid

    def _reply(self, rid, body):
        try:
            self.broker.send_to_robot(f"/result/{self.broker.did}/",
                                      json.dumps({"id": rid, **body}, separators=(",", ":")).encode())
        except RobotOffline:
            log.warning("no reply sent: robot not connected or not subscribed to /result/")

    # robot publishes

    def _on_state(self, online):
        # Called on connect, takeover (online twice in a row) and disconnect.
        # inferred: every change starts clean, waiting calls fail and polls restart, takeover included.
        log.info("robot %s", "online" if online else "offline")
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(RobotOffline("robot connection changed"))  # fail at once, no timeout wait
        for task in list(self._tasks):
            task.cancel()
        self._wake = None
        if online:
            self.connected_at = self._clock()
            self._wake = asyncio.Event()
            self._spawn(self._poll(self._poll_delay, self._wake))

    def _spawn(self, coro):
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _poll(self, delay, wake):
        """The one poll loop (ENTITIES §4.1): a full read after connect and after each dev_start, else the safety
        poll (CORE + ENTITY). One read in flight at a time; a failed read is logged and tried again after
        POLL_RETRY, doubling up to the safety tick (SAFETY_IDLE without one) while it keeps failing."""
        await _woken(wake, delay)
        full = True
        entity = getattr(self.cfg, "discovery_set", None) == "all"  # the ENTITY block and timed polls serve `all` only
        retry = POLL_RETRY
        while True:
            wake.clear()
            failed = False
            try:
                items = await self.get_properties(CORE)
                if full:
                    log.info("core properties read: %d values", len(items))
                    await self.get_properties(EXTRA)
                if entity:
                    await self.get_properties(self.entity_pairs(EXTRA if full else ()))
                self.polled = self.polled or full
                full = False
            except (RobotOffline, RobotError, TimeoutError, Denied) as e:
                log.warning("property poll failed: %s", type(e).__name__)  # a failed full read stays full
                failed = True
            busy = entities.task_open(self.cache) or not entities.on_dock(self.cache)
            tick = (SAFETY_BUSY if busy else SAFETY_IDLE) if entity else None
            if failed:  # soon, then doubling up to the tick: a failure that stays must not loop every POLL_RETRY
                cap = tick or SAFETY_IDLE
                wait, retry = min(retry, cap), min(retry * 2, cap)
            else:
                wait, retry = tick, POLL_RETRY
            full = await _woken(wake, wait) or full

    def _on_publish(self, topic, payload):
        parts = topic.split("/")
        # Match by prefix and DID, never by uid (PROTOCOL §4.2).
        if len(parts) < 3 or parts[0] or parts[2] != self.broker.did:
            log.info("ignored a robot publish on an unexpected topic")
            return
        self.last_seen = self._clock()  # inferred: any robot publish counts as seen, not only /w/
        kind = parts[1]
        seen = (kind[:16], "")
        if seen not in self._seen_kinds and len(self._seen_kinds) < 64:
            self._seen_kinds.add(seen)
            log.info("first robot publish on /%s/", seen[0])
        if kind == "w":
            return  # heartbeat: last seen only
        msg = _json(payload)
        if msg is None:
            log.info("ignored a non-JSON robot publish on /%s/", kind)
            return
        data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
        method = data.get("method")
        params = data.get("params")
        key = (kind[:16], str(method)[:48])
        if key not in self._seen_kinds and len(self._seen_kinds) < 64:
            self._seen_kinds.add(key)
            log.info("first robot publish on /%s/ method %r, top-level keys %s, data keys %s",
                     key[0], key[1], sorted(msg)[:8], sorted(data)[:8])
        rid = _msg_id(msg, data)
        if kind == "pair" and method == "dev_start":
            self._dev_start(rid, params)
        elif kind == "query" or method == "oss_upload_url":  # PROTOCOL §5: oss_upload_url on any topic
            self._query(rid, method, params)
        else:
            self._other(kind, msg, data, method, params)

    def _dev_start(self, rid, params):
        # PROTOCOL §4.4: keep ver, never adopt params.uid (R7).
        if isinstance(params, dict) and isinstance(params.get("ver"), str):
            self.firmware = params["ver"][:64]  # inferred: capped, it is robot data (R5)
            self.remember_firmware(self.firmware)
        log.info("robot dev_start, firmware %s", self.firmware)
        if rid is None:
            log.warning("dev_start without an id; no reply possible")
        else:
            self._reply(rid, {})
        if self._wake is not None:  # PROTOCOL §4.4 step 5: read again after dev_start, after any read in flight
            self._wake.set()

    def _query(self, rid, method, params):
        body = queries.reply_for(method, params, self.cfg, self.broker.did, self._clock())
        if body is None:
            log.info("robot query %.64r: no reply, params %.160r", method, _shape(params))
        elif rid is None:
            log.warning("robot query %.64r without an id; no reply possible", method)
        else:
            self._reply(rid, body)

    def _other(self, kind, msg, data, method, params):
        if kind == "recv":
            self._resolve(msg, data)
        elif kind == "status" and method == "properties_changed" and isinstance(params, list):
            self._cache_items(params, need_code=False)
        elif kind == "status" and method == "event_occured":
            self._event(params)
            rid = _msg_id(msg, data)
            if rid is not None:  # observed fw 4.3.9: without an ack the robot resends every event every 30 s
                self._reply(rid, {"result": "ok"})
        elif kind == "status" and method == "_otc.info" and isinstance(params, dict):
            # PROTOCOL §4.3 says params.params.fw_ver; live 07/12 that form never set the firmware, so take either
            self.otc = params["params"] if isinstance(params.get("params"), dict) else params
            if isinstance(self.otc.get("fw_ver"), str) and self.otc["fw_ver"][:64] != self.firmware:
                self.firmware = self.otc["fw_ver"][:64]  # sent only now and then (07/12: once in 15 min, none in 15 after)
                self.remember_firmware(self.firmware)
                log.info("robot firmware from _otc.info (keys %s)", sorted(self.otc)[:16])
        else:
            log.debug("robot publish on /%s/ method %.64r", kind, method)

    def _event(self, params):
        if isinstance(params, dict):
            log.info("robot event %r.%r with %d arguments", params.get("siid"), params.get("eiid"),
                     len(params.get("arguments") or []) if isinstance(params.get("arguments"), list) else -1)
        # PROTOCOL §4.3: params = {siid, eiid, arguments: [{piid, value}, ...]}; robot data, checked first (R5).
        if not (isinstance(params, dict) and type(params.get("siid")) is int and type(params.get("eiid")) is int
                and isinstance(params.get("arguments"), list)
                and len(json.dumps(params["arguments"], separators=(",", ":"))) <= EVENT_MAX):
            log.info("ignored a malformed event_occured push")
            return
        key = json.dumps([params["siid"], params["eiid"], params["arguments"]], separators=(",", ":"))
        if key in self._recent_events:
            return  # a resend of an event already stored (the robot resends until acked)
        self._recent_events[key] = None
        while len(self._recent_events) > RECENT_EVENTS:
            self._recent_events.pop(next(iter(self._recent_events)))
        for cb in self._event_cbs:
            try:
                cb(params["siid"], params["eiid"], params["arguments"])
            except Exception:
                log.exception("event callback failed")

    def _resolve(self, msg, data):
        # PROTOCOL §4.3: match on the top-level id, resolve with data.result.
        fut = self._pending.get(_msg_id(msg, data))
        if fut is None or fut.done():
            log.info("robot reply for no waiting call (late or unknown id)")
        elif "result" not in data and "error" in data:
            # inferred: a reply carrying "error" and no "result" fails the call.
            fut.set_exception(RobotError(str(data["error"])[:200]))
        else:
            fut.set_result(data.get("result"))  # inferred: neither result nor error resolves to None


async def _woken(event, timeout):
    """True when event is set within timeout, False when the time runs out."""
    try:
        await asyncio.wait_for(event.wait(), timeout)
        return True
    except TimeoutError:
        return False
