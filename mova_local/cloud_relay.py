"""Relay to the vendor's cloud: the robot stays connected here, and we connect to the cloud in its
name, so that the vendor's app can live beside ours. Off by default (switch cloud_relay).

What leaves: the robot's dev_start, its heartbeat, its events (the history), properties_changed without what is held back
(PIN, album, keys), and its maps: a map file the robot uploads here is copied to the address the cloud gives for it, then
only is it announced. Photos, clips and log packs are not. What may come in: the orders of a closed list, ACTIONS and SETTINGS below, for cleaning, the station and the
settings of both, and what opens the live video. They still go through the guard, as its RELAY origin. Everything else is refused here, known or not:
updates and any other method, voice packs, map edits, mapping, patrols, files, keys, the factory service. An unknown
number is a refusal, so a new trick of the vendor's cloud does not get through by being new.
Its questions are answered from what the robot last told us, or by asking the robot, except for what is held back.

The robot's password is only held in memory, from its last CONNECT, and is given to nobody but a server whose certificate
comes from the vendor's root *and* bears the name we asked for: the key of our own chain is public, its name is not theirs.
"""
import asyncio
import collections
import hashlib
import http.client
import ipaddress
import json
import logging
import re
import ssl
import time
import urllib.parse

from . import mqtt_codec as m
from . import entities
from .guard import INTERNAL, RELAY, Denied
from .preflight import dns_query
from .robot import RobotError, RobotOffline
from .tables import ACTIONS as A, PROPERTIES as P

log = logging.getLogger(__name__)

FILE = "cloud_relay.json"
RESOLVERS = ("1.1.1.1", "9.9.9.9")  # not the house's: there the name is ours
HELD = {14, 99}  # keys and network, factory service
CAMERA = 10001
CAMERA_OUT = {(CAMERA, n) for n in (1, 2, 6, 7, 9, 10, 11, 99, 1103, 1104)}  # its state; not the PIN, uploads, clips
# The live video itself goes from the robot to the vendor's video service, not through us: we only pass the opening,
# the PIN check, the sound and the light. Not a clip, a photo, a change of PIN or of licence.
VIEW = {1: {"monitor", "intercom"}, 6: {"keep_alive"}}  # 10001/1: piid -> operType
PIN = {1100, 1102}  # 10001/4: read whether there is one, check it
CAMERA_WAIT = 12.0  # s
MAPS = 6
MAPS_OUT = {(6, n) for n in (1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 13, 14)}  # not the restore (10, 16) nor the Wi-Fi map (15)
EVENTS = {2, 4}  # siid of the events that leave: faults and cleanings
CLOUD_FILES = (".aliyuncs.com", ".dreame.tech")  # where a map may be copied
FILE_MAX, FILE_WAIT = 8 << 20, 20.0  # bytes; s for an address, and for the copy
ACTIONS = {A[n] for n in (
    "start", "pause", "charge", "start_custom", "stop", "clear_warning", "start_washing", "start_auto_empty", "locate", "play_sound",
    "delete_dnd_task", "delete_scheduled_task", "reset_main_brush", "reset_side_brush", "reset_filter", "reset_sensor",
    "reset_wheel", "reset_scale_inhibitor", "reset_mop_pad", "reset_silver_ion", "reset_detergent")}
CLEANS = {2, 18, 19, 20, 25}  # 4/1 piid 1: everywhere, rooms, zones, spot, shortcut. Not 21 (mapping), 23 (patrol, camera)
STATION = re.compile(r"[1235],[01]|14,[01]")  # 4/4 piid 10: wash, dry, clean the station, dry the dust bag
SETTINGS = {P[n] for n in (
    "off_peak_charging", "suction_level", "water_volume", "resume_cleaning", "carpet_boost", "obstacle_avoidance",
    "ai_obstacle_detection", "cleaning_mode", "customized_cleaning", "child_lock", "carpet_sensitivity", "tight_mopping",
    "carpet_recognition", "self_clean", "carpet_cleaning", "auto_add_detergent", "drying_time", "auto_mount_mop",
    "mop_wash_level", "intelligent_recognition", "auto_switch_settings", "auto_water_refilling", "pet_detective",
    "dnd", "dnd_start", "dnd_end", "dnd_task", "volume", "schedule", "auto_dust_collecting", "auto_empty_frequency",
    "wetness_level", "clean_carpets_first", "auto_lds_coverage", "cleangenius_mode", "quick_wash_mode", "water_temperature",
    "clean_efficiency", "dnd_disable_resume_cleaning", "dnd_disable_auto_empty", "dnd_reduce_volume",
    "dynamic_obstacle_cleaning", "human_noise_reduction", "pet_care", "smart_mop_washing", "mop_after_vacuum",
    "small_area_fast_clean", "silent_drying", "hair_compression", "side_brush_carpet_rotate", "obstacle_crossing",
    "bow_before_edge", "detergent_a", "detergent_b", "detergent_c", "mop_temperature", "battery_charge_level",
    "dust_bag_drying", "low_lying_area_frequency", "mopping_with_detergent", "pressurized_cleaning", "scraper_frequency",
    "realtime_particle_detect", "ring_light_always_on", "power_saving", "narrow_wall_cleaning",
    "intelligent_stain_cleaning", "auto_empty_area", "minimal_voice_prompts", "clearance_leg_obstacle_crossing",
    "mop_scrubbing_speed", "stain_recognition", "dynamic_edge_extension", "stain_recognition_sensitivity")}
ORDER_MAX, ORDER_WINDOW = 40, 60.0  # orders per window
JOBS_MAX = 30  # orders and questions waiting for the robot
OLD = 20.0  # s: an order that waited longer is not carried out any more
READ_BACK = 0.6  # s
WAITS = (5, 30, 120, 600)  # s between two tries
SHORT, SHORT_MAX = 30.0, 4  # this many sessions in a row closed within SHORT s: the cloud does not want us
TIMEOUT, KEEPALIVE, QUEUE = 15.0, 30, 200
BLOCK = 20  # properties in one message of the first snapshot
ASK_MAX = 100  # properties in one question
NO_VALUE, NO_ORDER = -4001, -4003  # inferred: MIoT codes, "cannot be read" and "cannot be done"
NAME = re.compile(r"[A-Za-z0-9_.]{1,48}")
ROOT = """\
-----BEGIN CERTIFICATE-----
MIIDDzCCAfegAwIBAgIJAPvMK3fFXUEgMA0GCSqGSIb3DQEBCwUAMB0xGzAZBgNV
BAMMEkdsb2JhbFNpZ24gUm9vdCBDQTAgFw02OTEyMzExNjAwMDBaGA8yOTY5MDUw
MjE2MDAwMFowHTEbMBkGA1UEAwwSR2xvYmFsU2lnbiBSb290IENBMIIBIjANBgkq
hkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAtdVI+1rZpIpB8YlmnzWFnvJyGzlBbxEh
RwgSanox6OypwX27htEFFJzMxz5YGv9nABm3b3SUB+0zcAkJYw/Q9lZoT1w0m9Cr
5KJMxofpD8JjsZWFE5hvJ5NIyRS4tOgimGsIfvHGMzihZ9sLnq7kBtX7u5hIv/A5
eSvifaroS2NombTFMQrV6ZNIvpFALbMUbp02+mexm7P59c7OzJVupQAWJSFOepIu
UwhyYLe1oR/HTiKcIuzDSp49QxhSNYuLpSUOYo/YU4GTMoKEhXD7u+AyeOzuHrnV
H7+/U7TlXFtMkyt+ZwQw+s8+/jzi4v9jG5XL82uVbr2FN0EC0PEhrwIDAQABo1Aw
TjAdBgNVHQ4EFgQUQXiLQz2aun8vl2Hy1RCja8nZ4qMwHwYDVR0jBBgwFoAUQXiL
Qz2aun8vl2Hy1RCja8nZ4qMwDAYDVR0TBAUwAwEB/zANBgkqhkiG9w0BAQsFAAOC
AQEAaAuVj1RNRRXfV7wk2VtLr6aKPoi7mlG9OSijHxAbmwV1KMyGR6gUpqToBpe/
xQN+AjJK1Unex0hkN7+RZhpe8ajWqtniZ+oq9Xd+be0JW2KqZmA18r5arJj4DiCt
Asa557/RNxuiIMc/uwvPtVq2C9uPX562esS02e2bRODH+l+aKcFzeCKotccJGej7
NrfwypYpmoqrwko/4pe9cMBc3O1CLl2ZYy+YreHMFitmL6xGnC4a6HuTcZgK/ntj
zewB8u+e2dMQwnBclahtLtb8oMmCHCWlgMTVU1MrjlWldvULalpMnIE5gsHKNXeC
z0PJitlGIfun4TuQQhVCf5B2aA==
-----END CERTIFICATE-----
"""


class Refused(Exception):
    """The cloud answered and does not want us: no use trying again by ourselves."""


def tls():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # checks the chain and the name
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_verify_locations(cadata=ROOT)
    return ctx


def outward(topic, payload, did):
    """What the cloud may read of one robot publish, or None."""
    parts = topic.split("/")
    if len(parts) < 3 or parts[0] or parts[2] != did:
        return None
    if parts[1] == "w":
        return payload
    if parts[1] not in ("pair", "status"):
        return None
    try:
        msg = json.loads(payload)
        data = msg["data"]
        method, params = data["method"], data["params"]
    except (ValueError, TypeError, KeyError, RecursionError):
        return None
    if parts[1] == "pair":
        return payload if method == "dev_start" else None
    if method != "properties_changed" or not isinstance(params, list):
        return None
    keep = [p for p in params if isinstance(p, dict) and type(p.get("siid")) is int and p["siid"] != MAPS and not held((p["siid"], p.get("piid")))]
    if not keep:
        return None
    return json.dumps({**msg, "data": {**data, "params": keep}}, separators=(",", ":")).encode()


def asked(topic, payload):
    """The kind of a message of the cloud, without any of its values."""
    kind = topic.strip("/").split("/")[0][:8]
    try:
        msg = json.loads(payload)
        method, params = msg.get("method"), msg.get("params")
    except (ValueError, AttributeError, RecursionError):
        return f"{kind} ?"
    if not isinstance(method, str) or not NAME.fullmatch(method):
        return f"{kind} answer" if isinstance(msg.get("id"), int) and method is None else f"{kind} ?"
    first = params[0] if isinstance(params, list) and params else params
    if isinstance(first, dict) and type(first.get("siid")) is int:
        n = first.get("aiid", first.get("piid"))
        return f"{kind} {method} {first['siid']}/{n if type(n) is int else '?'}"
    return f"{kind} {method}"


def held(pair):
    return pair[0] in HELD or (pair[0] == MAPS and pair not in MAPS_OUT) or (pair[0] == CAMERA and pair not in CAMERA_OUT)


def of_maps(topic, payload, did):
    """The part of one robot publish that speaks of maps or of the past, or None. It waits for the files it names."""
    parts = topic.split("/")
    if len(parts) < 3 or parts[0] or parts[1] != "status" or parts[2] != did:
        return None
    try:
        msg = json.loads(payload)
        data = msg["data"]
        method, params = data["method"], data["params"]
    except (ValueError, TypeError, KeyError, RecursionError):
        return None
    if method == "event_occured":
        return payload if isinstance(params, dict) and params.get("siid") in EVENTS and b".jpg" not in payload else None
    if method == "_sync.update_vacuum_mapinfo":
        return payload
    if method != "properties_changed" or not isinstance(params, list):
        return None
    keep = [p for p in params if isinstance(p, dict) and (p.get("siid"), p.get("piid")) in MAPS_OUT]
    return json.dumps({**msg, "data": {**data, "params": keep}}, separators=(",", ":")).encode() if keep else None


def put(url, body):
    """PUT one file at a presigned address. No Content-Type: the signature covers it."""
    u = urllib.parse.urlsplit(url)
    host = u.hostname or ""
    if u.scheme not in ("http", "https") or not host.endswith(CLOUD_FILES) or u.port not in (None, 80, 443) or u.username:
        raise ValueError(f"not a place for maps: {u.scheme}://{host[:80]}")
    kind = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    link = kind(host, u.port, timeout=FILE_WAIT)
    try:
        link.request("PUT", (u.path or "/") + ("?" + u.query if u.query else ""), body=body)
        answer = link.getresponse()
        answer.read(2000)
        return answer.status
    finally:
        link.close()


def parse(payload):
    """(id, method, params) of one /ctrl/ message with only the keys we know, or None. Any other method is None too."""
    try:
        msg = json.loads(payload)
        rid, method, params = msg["id"], msg["method"], msg["params"]
    except (ValueError, TypeError, KeyError, RecursionError):
        return None
    if type(rid) is not int:
        return None
    if method in ("get_properties", "set_properties"):
        write = method == "set_properties"
        if not isinstance(params, list) or not 0 < len(params) <= ASK_MAX:
            return None
        out = []
        for it in params:
            if not (isinstance(it, dict) and type(it.get("siid")) is int and type(it.get("piid")) is int):
                return None
            if write and "value" not in it:
                return None
            out.append({k: it[k] for k in ("siid", "piid", *(("value",) if write else ()))})
        return rid, method, out
    if method == "action" and isinstance(params, dict) and type(params.get("siid")) is int and type(params.get("aiid")) is int:
        items = params.get("in", [])
        if not isinstance(items, list) or not all(isinstance(i, dict) and "piid" in i and "value" in i for i in items):
            return None
        return rid, method, {"siid": params["siid"], "aiid": params["aiid"], "in": [{"piid": i["piid"], "value": i["value"]} for i in items]}
    return None


def allowed(method, params):
    """May this order reach the robot? The guard has its own say after this."""
    if method == "set_properties":  # all or nothing
        return all((p["siid"], p["piid"]) in SETTINGS for p in params)
    if method != "action":
        return False
    pair, given = (params["siid"], params["aiid"]), params["in"]
    if pair[0] == CAMERA:
        if len(given) != 1:
            return False
        piid, body = given[0]["piid"], given[0]["value"]
        try:
            body = json.loads(body) if isinstance(body, str) else None
        except (ValueError, RecursionError):
            return False
        if not isinstance(body, dict) or type(piid) is not int:
            return False
        return (pair[1] == 1 and piid in VIEW and body.get("operType") in VIEW[piid]) or (pair[1] == 2 and piid == 2) \
            or (pair[1] == 3 and piid == 9) or (pair[1] == 4 and piid in PIN)
    if pair == A["start_custom"]:
        return [i["value"] for i in given if i["piid"] == 1 and type(i["value"]) is int and i["value"] in CLEANS] \
            == [i["value"] for i in given if i["piid"] == 1] != []
    if pair == A["start_washing"]:
        return len(given) == 1 and given[0]["piid"] == 10 and isinstance(given[0]["value"], str) \
            and STATION.fullmatch(given[0]["value"]) is not None
    return pair in ACTIONS


def refusal(method, params, did):
    if method == "action":
        return {"did": did, "siid": params["siid"], "aiid": params["aiid"], "code": NO_ORDER, "out": []}
    return [{"did": did, "siid": p["siid"], "piid": p["piid"], "code": NO_ORDER} for p in params]


def values(pairs, did, cache):
    return [{"did": did, "siid": s, "piid": p, **({"code": 0, "value": cache[s, p][0]} if (s, p) in cache and not held((s, p)) and (s, p) != (6, 1)
                                                 else {"code": NO_VALUE})} for s, p in pairs]


def reply(rid, did, result):
    return json.dumps({"id": rid, "did": int(did), "data": {"id": rid, "result": result}}, separators=(",", ":")).encode()


class CloudRelay:
    name = "cloud_relay"
    poll = ()
    send_commands = {}
    routes = {}

    def __init__(self, broker, robot, store, host, port, core=(), uid=""):
        self.uid = uid
        self.broker, self.robot, self.store, self.host, self.port, self.core = broker, robot, store, host, port, core
        self.commands = {"switch/cloud_relay": self._set}
        try:
            self.on = json.loads((store.root / FILE).read_bytes()).get("on") is True
        except (OSError, ValueError, AttributeError):
            self.on = False
        self.link, self.since = "off", int(time.time())  # off, waiting (for the robot), connecting, connected, unreachable, unsafe, refused
        self.sent, self.asked = 0, collections.Counter()
        self._login = self._start = self._status = None  # (username, m.Secret); dev_start; the robot's /status/ topic
        self._out = collections.deque(maxlen=QUEUE)
        self.done = self.refused = 0  # orders
        self.maps = 0  # map files copied
        self._lane, self._laned = collections.deque(maxlen=QUEUE), asyncio.Event()  # files, and what must wait for them
        self._copied, self._names = {}, {}  # index -> (mtime, size); object name here -> there
        self._waiting, self._put = {}, put  # id of a question of ours -> future
        self._jobs, self._more = collections.deque(), asyncio.Event()
        self._orders, self._done = collections.deque(), collections.deque(maxlen=50)
        self._ready, self._task, self._ids = asyncio.Event(), None, 0
        self._tls = tls
        self._waits, self._ports = WAITS, None
        broker.on_robot_login(self._robot_login)
        broker.on_robot_publish(self._robot_publish)
        broker.on_robot_state(self._robot_state)

    # ---- entity

    def configs(self, ctx):
        yield "switch", "cloud_relay", {"name": "Cloud Relay", "icon": "mdi:cloud-sync", "entity_category": "config"}

    def states(self, ctx):
        return {"cloud_relay": ("ON" if self.on else "OFF", {"link": self.link, "since": self.since, "sent": self.sent, "done": self.done, "refused": self.refused, "maps": self.maps,
                                                             "asked": dict(self.asked.most_common(30))}, True)}

    async def _set(self, ctx, payload):
        on = {b"ON": True, b"OFF": False}.get(payload)
        if on is None:
            return
        self.on = on
        self.store.write_atomic(FILE, json.dumps({"on": on}).encode())
        log.info("cloud relay switched %s", "on" if on else "off")
        await self.stop()
        self._wake()

    def _say(self, link):
        if link != self.link:
            self.link, self.since = link, int(time.time())
            log.info("cloud relay: %s", link)
            getattr(self.robot, "changed", lambda: None)()

    # ---- the robot's side

    def _robot_login(self, username, password):
        self._login = (username, password) if username and password else None

    def _robot_state(self, online):
        # the app must not show as online a robot that is not
        self._cancel()
        if online:
            self._wake()
        else:
            self._say("waiting" if self.on else "off")

    def _robot_publish(self, topic, payload):
        if topic.startswith("/status/"):
            first, self._status = self._status is None, topic
            if first and self.link == "connected":  # we were there before the robot spoke: nothing could be said for it yet
                self._begin()
        if not topic.startswith(("/pair/", "/status/", "/w/")) or not self.broker.did:
            return
        if self.link == "connected" and (late := of_maps(topic, payload, self.broker.did)) is not None:
            self._later(("say", topic, late))
        out = outward(topic, payload, self.broker.did)
        if out is None:
            return
        if topic.startswith("/pair/"):
            self._start = (topic, out)
        if self.link == "connected":
            self._out.append((topic, out))
            self._ready.set()

    def _wake(self):
        if not self.on:
            return self._say("off")
        if not (self.broker.robot_online and self._login):
            return self._say("waiting")
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run())

    def _cancel(self):
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def stop(self):
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    # ---- the cloud's side

    async def _addresses(self):
        for resolver in RESOLVERS:
            try:
                _, ips = await dns_query(resolver, self.host)
            except Exception:
                continue
            ips = [ip for ip in ips if ipaddress.ip_address(ip).is_global]  # never ourselves
            if ips:
                return ips
        raise OSError("no address")

    async def _run(self):
        tries = short = 0
        while True:
            self._say("connecting")
            began, link = time.monotonic(), "unreachable"
            try:
                await self._session()
            except Refused as e:
                log.warning("the cloud refused the relay (%s)", e)
                return self._say("refused")
            except ssl.SSLCertVerificationError:
                link = "unsafe"  # not the vendor's server: the password stayed here
            except (OSError, TimeoutError, EOFError, m.ProtocolError) as e:
                log.info("cloud relay: link lost (%s)", type(e).__name__)
            except Exception as e:  # the type only: a message could hold what was sent
                log.warning("cloud relay: failed (%s)", type(e).__name__)
            was = self.link == "connected"
            if was and time.monotonic() - began > SHORT:
                tries = short = 0
            elif was:
                short += 1
                if short >= SHORT_MAX:
                    log.warning("the cloud closed %d sessions at once", short)
                    return self._say("refused")
            self._say(link)
            await asyncio.sleep(self._waits[min(tries, len(self._waits) - 1)])
            tries += 1

    async def _session(self):
        username, password = self._login
        did = self.broker.did
        ip = (await self._addresses())[0]
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(ip, self.port, ssl=self._tls(), server_hostname=self.host), TIMEOUT)
        try:
            writer.write(m.build_connect(f"device_{did}", username, password.reveal().decode("utf-8"), KEEPALIVE))
            incoming = self._packets(reader)
            first = await asyncio.wait_for(anext(incoming), TIMEOUT)
            if not isinstance(first, m.Connack):
                raise m.ProtocolError("no CONNACK")
            if first.return_code:
                raise Refused(f"code {first.return_code}")
            writer.write(m.build_subscribe(self._id(), [(f"/ctrl/{did}/", 1), (f"/result/{did}/", 1)]))
            self._out.clear()
            self._jobs.clear()
            self._lane.clear()
            self._say("connected")
            self._out.extend([self._start] if self._start else [])
            self._begin()
            jobs = [asyncio.create_task(self._write(writer)), asyncio.create_task(self._read(incoming, writer)),
                    asyncio.create_task(self._work()),
                    asyncio.create_task(self._carry())]
            try:
                done, _ = await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
                for job in done:
                    job.result()
            finally:
                for job in jobs:
                    job.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
        finally:
            if self.link == "connected" and not writer.is_closing():
                writer.write(m.build_disconnect())
            writer.close()

    # ---- maps

    def _later(self, item):
        self._lane.append(item)
        self._laned.set()

    def _here(self, index):
        return f"ali_dreame/{self.uid}/{self.broker.did}/{index}"

    def _files(self):
        """The map files kept here, the list of maps last: it names the others."""
        try:
            found = [f for f in self.store.resolve_upload(self._here(9)).parent.iterdir() if f.name.isascii() and f.name.isdigit()]
        except (OSError, ValueError):
            return []
        return sorted(found, key=lambda f: (f.name in ("8", "9"), int(f.name)))

    def on_stored(self, prefix, obj, file):
        """A file of the robot was stored (uploads.py)."""
        if self.link == "connected" and prefix.strip("/") == "iot/tmp/000000" and file.name.isdigit() \
                and obj.replace("//", "/") == self._here(file.name).replace("//", "/"):
            self._later(("file", file))

    async def _carry(self):
        while True:
            await self._laned.wait()
            self._laned.clear()
            while self._lane:
                kind, *what = self._lane.popleft()
                if kind == "file":
                    try:
                        await self._copy(what[0])
                    except (OSError, ValueError, TimeoutError, http.client.HTTPException) as e:
                        log.warning("cloud relay: map file %s not copied (%s)", what[0].name, e if type(e) is ValueError else type(e).__name__)
                elif kind == "list":
                    await self._announce()
                else:
                    self._out.append((what[0], self._renamed(what[1])))
                    self._ready.set()

    async def _announce(self):
        """The robot's list of maps, said again: the cloud may not know the files we have just copied."""
        pair = P["map_list"]
        try:
            await self.robot.get_properties([pair], origin=RELAY)
        except (RobotOffline, RobotError, TimeoutError, Denied) as e:
            return log.info("cloud relay: no list of maps (%s)", type(e).__name__)
        if pair not in self.robot.cache or not self._status:
            return log.info("cloud relay: the robot has no list of maps")
        did, n = self.broker.did, 900100
        said = json.dumps({"id": n, "did": int(did), "data": {"id": n, "method": "properties_changed", "params": values([pair], did, self.robot.cache)}},
                          separators=(",", ":")).encode()
        out = self._renamed(said)
        log.info("cloud relay: list of maps announced, %s", "with the names of the cloud" if out != said else "as the robot says it")
        self._out.append((self._status, out))
        self._ready.set()

    def _renamed(self, payload):
        for here, there in self._names.items():
            for a, b in ((here, there), (here.replace("/", "\\/"), there.replace("/", "\\/"))):
                payload = re.sub(re.escape(a.encode()) + rb"(?![0-9])", lambda _, b=b.encode(): b, payload)
        return payload

    async def _copy(self, file):
        st = file.stat()
        index, key = int(file.name), (st.st_mtime_ns, st.st_size)
        if self._copied.get(index) == key or not self._status:
            return
        if not 0 < st.st_size <= FILE_MAX:
            raise ValueError("size")
        body = await asyncio.to_thread(file.read_bytes)
        said = await self._ask("_sync.gen_tmp_presigned_url", {"indexes": [index]})
        urls = said.get("urls") if isinstance(said, dict) else None
        entry = next((u for u in urls or () if isinstance(u, dict) and isinstance(u.get("url"), str)), None)
        if entry is None:
            raise ValueError(f"no address, keys {sorted(said)[:8] if isinstance(said, dict) else type(said).__name__}")
        sent = self._renamed(body)
        if sent != body:  # the list of maps gives the md5 of its file
            self._names[hashlib.md5(body).hexdigest()] = hashlib.md5(sent).hexdigest()
        status = await asyncio.to_thread(self._put, entry["url"], sent)
        if status not in (200, 201, 204):
            raise ValueError(f"HTTP {status}")
        there = entry.get("obj_name")
        if isinstance(there, str) and 0 < len(there) < 200 and there != self._here(index):
            self._names[self._here(index)] = there
        self._copied[index] = key
        self.maps += 1
        log.info("cloud relay: map file %d copied (%d bytes), %s name", index, len(body), "another" if self._here(index) in self._names else "same")

    async def _ask(self, method, params):
        """One question to the cloud in the robot's name."""
        n = 800000 + self._id()
        fut = self._waiting[n] = asyncio.get_running_loop().create_future()
        self._out.append(("/query/" + self._status.removeprefix("/status/"),
                          json.dumps({"id": n, "did": int(self.broker.did), "data": {"id": n, "method": method, "params": params}},
                                     separators=(",", ":")).encode()))
        self._ready.set()
        try:
            return await asyncio.wait_for(fut, FILE_WAIT)
        finally:
            self._waiting.pop(n, None)

    def _told(self, payload):
        try:
            msg = json.loads(payload)
            fut = self._waiting.get(msg["id"])
        except (ValueError, TypeError, KeyError, RecursionError):
            return
        if fut is not None and not fut.done():
            fut.set_result(msg.get("result", msg.get("data")))

    # ---- questions and orders of the cloud

    def _reply(self, rid, result):
        if self._status and isinstance(result, list) and any(isinstance(i, dict) and i.get("siid") == MAPS for i in result):
            self._later(("say", "/recv/" + self._status.removeprefix("/status/"), reply(rid, self.broker.did, result)))
        elif self._status:
            self._out.append(("/recv/" + self._status.removeprefix("/status/"), reply(rid, self.broker.did, result)))
            self._ready.set()

    def _asked(self, p):
        ask = parse(p.payload)
        if ask is None or p.retain:  # a kept message is not something anyone asks now
            return
        rid, method, params = ask
        did, cache = self.broker.did, self.robot.cache
        if method == "get_properties":
            pairs = [(i["siid"], i["piid"]) for i in params]
            unknown = [q for q in dict.fromkeys(pairs) if not held(q) and (q[0] == CAMERA or q not in cache) and (entities.ABSENT, *q) not in cache]
            if not unknown or len(self._jobs) >= JOBS_MAX:
                self._reply(rid, values(pairs, did, cache))
                return
            self._jobs.append((time.monotonic(), rid, method, (pairs, unknown)))
        else:
            if (rid, p.payload) in self._done:  # sent twice by the cloud: not carried out twice
                return
            self._done.append((rid, p.payload))
            now = time.monotonic()
            while self._orders and now - self._orders[0] > ORDER_WINDOW:
                self._orders.popleft()
            fine = allowed(method, params)
            if method == "action" and (params["siid"], params["aiid"]) == A["request_map"]:
                # asleep on its dock the robot leaves this one without an answer, and all others would wait behind it
                fine = entities.task_open(cache)
                params = {**params, "in": [i for i in params["in"] if i["piid"] == 2]}
            if not fine or len(self._orders) >= ORDER_MAX or len(self._jobs) >= JOBS_MAX:
                self.refused += 1
                self._reply(rid, refusal(method, params, did))
                return
            self._orders.append(now)
            self._jobs.append((now, rid, method, params))
        self._more.set()

    async def _work(self):
        """One thing at a time, in the order it was asked."""
        while True:
            await self._more.wait()
            self._more.clear()
            while self._jobs:
                at, rid, method, what = self._jobs.popleft()
                if method == "get_properties":
                    pairs, unknown = what
                    try:
                        await self.robot.get_properties(unknown, origin=RELAY)
                    except (RobotOffline, RobotError, TimeoutError, Denied) as e:
                        log.info("cloud relay: the robot did not say (%s)", type(e).__name__)
                    self._reply(rid, values(pairs, self.broker.did, self.robot.cache))
                elif time.monotonic() - at > OLD:
                    self._reply(rid, refusal(method, what, self.broker.did))
                else:
                    await self._order(rid, method, what)

    async def _order(self, rid, method, params):
        kind = f"action {params['siid']}/{params['aiid']}" if method == "action" else \
            "set " + " ".join(f"{p['siid']}/{p['piid']}" for p in params)
        origin, wait = RELAY, 8.0
        if method == "action" and params["siid"] == CAMERA:
            kind += f" piid {params['in'][0]['piid']}"
            wait = CAMERA_WAIT
            if params["aiid"] == 4:  # the guard lets nobody else in here, and still checks each form
                origin = INTERNAL
        try:
            result = await self.robot.call(method, params, wait, origin=origin)
        except (RobotOffline, RobotError, TimeoutError, Denied) as e:
            log.warning("cloud relay: %s failed (%s)", kind, e if isinstance(e, Denied) else type(e).__name__)
            self.refused += 1
            return self._reply(rid, refusal(method, params, self.broker.did))
        self.done += 1
        log.info("cloud relay: %s carried out", kind)
        if method == "action" and (params["siid"], params["aiid"]) == A["start_washing"] and params["in"][0]["value"] == "5,1":
            self.robot.base_cleaning = time.monotonic()  # see station.py
        self._reply(rid, result)
        if method == "set_properties":  # so that Home Assistant shows it at once
            await asyncio.sleep(READ_BACK)
            try:
                await self.robot.get_properties([(p["siid"], p["piid"]) for p in params], origin=RELAY)
            except (RobotOffline, RobotError, TimeoutError, Denied):
                pass
        getattr(self.robot, "changed", lambda: None)()

    def _id(self):
        self._ids = self._ids % 65535 + 1
        return self._ids

    def _begin(self):
        self._out.extend(self._snapshot(self.broker.did))
        self._ready.set()
        if self._status:
            for file in self._files():
                self._later(("file", file))
            self._later(("list",))

    def _snapshot(self, did):
        """What the robot last said of itself: the cloud missed it while we were off."""
        if not self._status:
            return
        known = [{"did": did, "siid": s, "piid": p, "value": self.robot.cache[s, p][0]} for s, p in self.core
                 if (s, p) in self.robot.cache and s != MAPS and not held((s, p))]
        for i in range(0, len(known), BLOCK):
            n = 900000 + i
            yield self._status, json.dumps({"id": n, "did": int(did), "data": {
                "id": n, "method": "properties_changed", "params": known[i:i + BLOCK]}}, separators=(",", ":")).encode()

    @staticmethod
    async def _packets(reader):
        buf = b""
        while True:
            packets, buf = m.parse(buf)
            for p in packets:
                yield p
            data = await asyncio.wait_for(reader.read(65536), KEEPALIVE * 2)  # it answers our pings
            if not data:
                raise EOFError
            buf += data

    async def _write(self, writer):
        while True:
            try:
                await asyncio.wait_for(self._ready.wait(), KEEPALIVE / 2)
            except TimeoutError:
                writer.write(m.build_pingreq())
            self._ready.clear()
            while self._out:
                topic, payload = self._out.popleft()
                writer.write(m.build_publish(topic, payload, 1, self._id()))
                self.sent += 1
            await writer.drain()

    async def _read(self, incoming, writer):
        async for p in incoming:
            if isinstance(p, m.Publish):
                if p.qos:
                    writer.write((m.build_puback if p.qos == 1 else m.build_pubrec)(p.packet_id))
                kind = asked(p.topic, p.payload)
                if kind in self.asked or len(self.asked) < 60:
                    if kind not in self.asked:
                        log.info("the cloud sent %s", kind)
                    self.asked[kind] += 1
                if p.topic == f"/result/{self.broker.did}/":
                    self._told(p.payload)
                elif p.topic == f"/ctrl/{self.broker.did}/":
                    self._asked(p)
            elif isinstance(p, m.Ack) and p.kind == m.PUBREL:
                writer.write(m.build_pubcomp(p.packet_id))
