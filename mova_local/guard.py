"""The single gate in front of every robot publish (RULES R1-R4, R12; PHASE2 §B2 R13-R16, R4a; R17; PLAN3 §2 R13,
R16-R20).

check() validates and returns a canonical copy of the params. The caller must publish
that copy, never its own input: only keys the guard has read can reach the robot.

Phase 3 (PLAN3 §2):
- R13: free keys add asa, hide_sneak; carpetmaterial and carpettassel are gone. cm must be an empty object with a
  plain int mapid, 0 <= mapid < 2**31, ticket or not (mapid -1 is the open temporary map; audit 06/12).
  Slice F adds mapfurniture_v2 and obstacleconfirm (furniture.md); the v1 mapfurniture/mfet form stays denied.
  The wall editor adds wallInfoV3 and doorInfoV3 (WallEditPage); its v2 form wallInfoV2 stays denied.
- R16: 28.13 and 28.35 (debug writes) join the engineering list.
- R17: siid 10001 actions only aiid 1-5 (10001/7 is the debug vendor override), and no 10001 property is ever
  written (audit 06/12). 10001/4 is one item, internal only (never the relay or the debug endpoint).
  piid 1102 is the verify (keys a subset of oldcode, lazymode, session).
  piid 1101 with oldcode (PIN change) needs a "pin" ticket and exactly oldcode, newcode, session (strings).
  PIN removal and first set (camera.py; the option camera_pin_remove), every body with a session and nothing extra:
  piid 1100 (state read) exactly {session}; piid 1103 (remove the PIN, the robot deletes its pictures) exactly
  {session} with a "pin_remove" ticket; piid 1101 without oldcode (first set) exactly {newcode: sha256 hex,
  session} with a "pin_set" ticket; piid 1104 (arm the button reset) exactly {value: 0 or 1, session} with a
  "pin_arm" ticket. Every other piid or form is denied from every origin.
  4/8 is internal only: one piid 10 item, {"cmd", "params"?}, cmd one of SHORTCUT_COMMANDS, params an object;
  EDIT_COMMAND needs params.type an int 1-4, and type 4 (delete, class X) needs a "shortcut" ticket.
- R18: 6.7 (multi-floor) is written alone, value 0 or 1, with a "multi_floor" ticket (so internal only).
- R19: 4/1 piid 1 must be a plain int 0..65535 (a firmware may read "0x1c" or a 32-bit wrap as 28 or 21; audit
  06/12), and 28 (automation) is denied from every origin.
- R20: 10001/3 is one piid 9 item {"value": "40".."101", "session"?}; 7/2 `in` is empty or one piid 4 item 684-688;
  miIO.config_tz is internal only with exactly {"tz": an IANA-looking name}.
- R22 (album export): a 4/6 of a /data/fileManage/ name is internal only, with a pwd [A-Za-z0-9]{16,32} (the robot
  then keeps its file), a fresh album_<hex> object, and a rate limit; the name is conf.json or a file the last
  conf.json listed (issue_album). No empty pwd there ever. 14/1 (album key exchange) is internal only, one piid 5
  base64 DER public key, at most once per 24 h and KEY_TOTAL times ever (album_key_requests.jsonl, removed by hand
  to allow more). Both are refused while /data/album_halted exists (or the halt could not be written, or
  album_export.json does not parse) and until /data/pwd_proven exists (an obstacle photo fetched with a pwd came
  back ECB-encrypted on the firmware the robot reports now), and while album_export is off or album_iv empty
  (store.album_enabled). An ai_image 4/6 may carry such a pwd too, internal only, still ledgered once ever (R3).
  The photo canary: before pwd_proven, the one album 4/6 allowed is the file a Take photo just made
  (issue_photo_canary: /data/image/upload/<17 digits>.jpg -> /data/fileManage/<same>.jpg, recorded in
  /data/photo_canary.json on the firmware the robot reports), with such a pwd, while no other canary is in flight
  (store.canary_pending), no canary failed, and that name was never in the album request log (once ever).
Ticket kinds: map, restore, mapping, pin, pin_remove, pin_set, pin_arm, shortcut, multi_floor (guard.issue_edit).
"""
import base64
import binascii
import hashlib
import json
import math
import re
import time

RELAY, DEBUG, INTERNAL = "relay", "debug", "internal"
ORIGINS = {RELAY, DEBUG, INTERNAL}

# PLAN §1: everything off this list is denied, miIO.restore included (R1).
METHODS = {"get_properties", "set_properties", "action", "wifi.info", "vendor_lic", "miIO.config_tz",
           "get_file_memory", "get_file_data"}

# Exact key sets (PROTOCOL §4.3). Any other key, a case variant included, is denied: a firmware
# parser that matches keys loosely must never see a second spelling.
FACTORY_SIID = 99  # R12: factory/test service, read-only
ACTION_KEYS = ("did", "siid", "aiid", "in")
IN_KEYS = ("piid", "value")
GET_KEYS = ("did", "siid", "piid")
SET_KEYS = ("did", "siid", "piid", "value")
UPLOAD_KEYS = ("name", "object", "pwd")
TX_KEYS = ("vendor", "productKey", "deviceName", "deviceSecret")

# R2 names. ai_image ids follow HA-INTEGRATION §7, capped and never starting with a dot.
AI_IMAGE = re.compile(r"/data/record/ai_image/(?!\.)[A-Za-z0-9_.-]{1,128}\.jpg")
# R22: a /data/fileManage/ name is never issued here: with an empty pwd the robot deletes the album file
ISSUABLE = (re.compile(r"/data/log/ai_record/[A-Za-z0-9_-]{1,128}\.h264"),)
# R22 (album export, firmware analysis 07/12, unverified live). fds_hook.sh:265-279, 363, 405: with a non-empty pwd
# the robot uploads an encrypted /tmp copy and deletes only the copy; with an empty pwd it deletes the original.
# The pwd is pasted into a shell line (msgcvt DoFdsFileUpload "PASSWD='%s'"), so it is plain alphanumerics.
ALBUM_DIR = "/data/fileManage/"
ALBUM_INDEX = ALBUM_DIR + "conf.json"
ALBUM_NAME = re.compile(r"[0-9A-Za-z_-]{1,64}\.(jpg|gif)")
ALBUM_PWD = re.compile(r"[A-Za-z0-9]{16,32}")
ALBUM_OBJECT = re.compile(r"album_[0-9a-f]{32}\.(json|jpg|gif)")
TAKEN_PHOTO = re.compile(r"/data/image/upload/([0-9]{17})\.jpg")  # a Take photo reply path (takephoto.py)
ALBUM_INDEX_PERIOD = 600.0  # s: conf.json at most once per 10 min
ALBUM_FILE_TRIES, ALBUM_FILE_PERIOD = 3, 86400.0  # each album file at most 3 requests per day
KEY_PERIOD, KEY_TOTAL = 86400.0, 3  # 14/1 at most once a day, 3 times in all
# 14/1 (msgcvt MsgConfig::ActPrivateKey, CalPrivateKey): in = one piid 5 item, the base64 DER of an RSA public key
# (convertToPEM wraps it in BEGIN/END PUBLIC KEY); the reply is the album file key, RSA-OAEP encrypted with it.
KEY_EXCHANGE, KEY_PIID = (14, 1), 5
PUBLIC_KEY = re.compile(r"[A-Za-z0-9+/]{200,2000}={0,2}")
OBJECT = re.compile(r"(?!\.)[A-Za-z0-9_.-]{1,128}")
KEYED_PHOTO = re.compile(r"aiimg_[0-9]{1,6}-[0-9]{1,20}\.jpg")  # photos.py: file number and the robot's key of the photo
ISSUE_TTL = 120.0  # seconds an issued clip/photo name stays valid
DID = re.compile(r"-?[0-9]{1,20}")  # a DID can be negative (issue #1)
TX_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
TX_SECRET_MIN = 16  # decoded bytes

# PHASE2 §B2
MAP_EDIT, CLEAN = (6, 2), (4, 1)
RESTORE, RESTORE_DATA = (6, 10), (6, 16)
# R13: top-level keys of a 6/2 edit. Free keys pass from every origin; ticket keys need an INTERNAL ticket (R14).
FREE_KEYS = frozenset({"nsr", "cleanOrder", "cleanareaorder", "customeClean", "nsm", "asa", "hide_sneak",
                       "carpetcleanset", "delsr", "vw", "vws", "cpt", "curtain", "spoint", "tpoint", "obstacleignore",
                       "wrp", "nrism", "smra", "sm", "mapid", "RoomMopType", "addclean", "cr", "skipclean",
                       "mapfurniture_v2", "obstacleconfirm", "wallInfoV3", "doorInfoV3"})
TICKET_KEYS = frozenset({"msr", "dsrid", "cw", "cm"})
FAST_MAPPING, MAPPING, MAPPING_FLAG = 21, 2, 3  # 4/1 piid 1 = 21, or piid 1 = 2 with piid 10 = "3"
# R16: siid 28 health-check, alarm, shielding, test, demo, store and memory-reset switches (tables.py names)
ENGINEERING_SIID = 28
ENGINEERING_PIIDS = frozenset({13, 23, 26, 31, 33, 34, 35, 41, 79, 85, 93, 94, 103, 108})  # 13, 35: debug (PLAN3)
TICKET_TTL = 120.0
MAX_DEPTH = 16  # inferred: map edits nest a few levels (objects of lists of lists); deeper is refused
TICKET_KINDS = ("map", "restore", "mapping", "pin", "pin_remove", "pin_set", "pin_arm", "shortcut", "multi_floor")
DIGEST = re.compile(r"[0-9a-f]{64}")
VAULT_NAME = OBJECT  # a map-vault file name: same shape as an upload object name, no path
SETUP_FILE = "setup.json"  # R4a (a): keys tx_product_key, tx_device_name, tx_device_secret (base64 text)
LICENCE_READ, CAMERA_PIN, SHORTCUTS = (10001, 5), (10001, 4), (4, 8)  # R17
PIN_VERIFY, PIN_CHANGE = 1102, 1101
PIN_STATE, PIN_REMOVE, PIN_ARM = 1100, 1103, 1104  # state read, remove, arm the button reset (vendor app, Monitor)
PIN_VERIFY_KEYS = {"oldcode", "lazymode", "session"}
PIN_CHANGE_KEYS = {"oldcode", "newcode", "session"}
# piid -> (exact keys, ticket kind) of the removal and first-set forms; 1101 here is the form without oldcode
PIN_FORMS = {PIN_STATE: ({"session"}, None), PIN_REMOVE: ({"session"}, "pin_remove"),
             PIN_CHANGE: ({"newcode", "session"}, "pin_set"), PIN_ARM: ({"value", "session"}, "pin_arm")}
SHORTCUT_COMMANDS = ("EDIT_COMMAND", "GET_COMMANDS", "GET_COMMAND_BY_ID", "GET_COMMAND_AREA_IDS")  # tasks.md, the only 4
SHORTCUT_DELETE = 4  # EDIT_COMMAND type 1 create, 2 edit, 3 rename, 4 delete
MULTI_FLOOR = (6, 7)  # R18
AUTOMATION = 28  # R19: 4/1 piid 1
CAMERA_SIID, CAMERA_AIIDS = 10001, frozenset({1, 2, 3, 4, 5})  # R17: video, audio, fill light, PIN, licence read
FILL_LIGHT, FILL_LIGHT_PIID, FILL_LIGHT_RANGE = (10001, 3), 9, range(40, 102)  # R20: 101 = auto
FILL_LIGHT_VALUE = re.compile(r"[1-9][0-9]{1,2}")
SESSION = re.compile(r"[A-Za-z0-9]{1,64}")  # inferred: the camera session is hex; Tasshack adds it to 10001/3
TEASE, TEASE_PIID, TEASE_SOUNDS = (7, 2), 4, range(684, 689)  # R20: meow, woof, footsteps, purring, tick-tock
TIME_ZONE = "miIO.config_tz"
# R21 (album probe, firmware analysis 06/12): the robot's album storage figure, and the album LIST request. The
# robot reads the list request's fields beside "method", not in "params" (TOP_LEVEL); it answers "ok" and then tries
# to send the list by HTTPS to a vendor host. No file is ever requested: any type but "list" is denied.
FILE_MEMORY, FILE_DATA = "get_file_memory", "get_file_data"
TOP_LEVEL = frozenset({FILE_DATA})  # methods whose checked value is published as top-level fields, with no params
ALBUM_LIST = {"fileinfo": '{"filename":"","type":"list"}', "updatekey": "probe", "sevice": "file-bridge"}
IANA = re.compile(r"[A-Z][A-Za-z_+-]{0,30}(/[A-Za-z0-9_+-]{1,30}){0,2}")
LICENCE_BACKUP_FILE = "secrets/licence_backup.json"  # R4a (b): the robot's original licence object, as read


class Denied(Exception):
    def __init__(self, rule, reason):
        super().__init__(f"{rule}: {reason}")
        self.rule = rule


class Throttled(Denied):
    """R22: an album request refused by its rate limit only; nothing was sent or logged."""


def _deny_unless(ok, rule, reason):
    if not ok:
        raise Denied(rule, reason)


def _strict_utf8(obj):
    """Every string, keys included, must encode as UTF-8 (no lone surrogates)."""
    if isinstance(obj, str):
        try:
            obj.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return True
    if isinstance(obj, dict):
        return all(_strict_utf8(k) and _strict_utf8(v) for k, v in obj.items())
    if isinstance(obj, list):
        return all(_strict_utf8(v) for v in obj)
    return True


def _keys(obj, allowed, required):
    """obj is a dict with str keys, a subset of allowed that includes required."""
    return isinstance(obj, dict) and all(isinstance(k, str) for k in obj) \
        and set(obj) <= set(allowed) and set(required) <= set(obj)


def _id(v):
    return type(v) is int and 0 < v < 65536


def _scalar(v):
    return isinstance(v, (str, bool, int)) or (type(v) is float and math.isfinite(v))


def _did_ok(obj):
    return "did" not in obj or (isinstance(obj["did"], str) and DID.fullmatch(obj["did"]) is not None)


def _canon(obj, order):
    return {k: obj[k] for k in order if k in obj}


def _no_duplicates(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")  # the firmware may read the other copy
    return dict(pairs)


def _no_constant(name):
    raise ValueError(f"{name} is not JSON")


def _depth(obj):
    depth, level = 0, [obj]
    while level:
        depth += 1
        level = [v for o in level for v in (o.values() if isinstance(o, dict) else o if isinstance(o, list) else ())]
    return depth


def _object(text):
    """A JSON object from a robot-bound string: no duplicate keys, no NaN/Infinity, bounded depth. None if not."""
    if not isinstance(text, str):
        return None
    try:
        obj = json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) and _depth(obj) <= MAX_DEPTH else None


def _compact(obj):
    return json.dumps(obj, separators=(",", ":"))


def _without_did(params):
    if isinstance(params, dict):
        return {k: v for k, v in params.items() if k != "did"}
    if isinstance(params, list):
        return [_without_did(p) for p in params]
    return params


def digest(method, params):
    """R14 ticket digest: sha256 over the method and the params without "did" (robot.call adds it).
    Inner JSON strings are hashed as they are, so build them with json.dumps(obj, separators=(",", ":"))."""
    text = json.dumps([method, _without_did(params)], separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


def _public_key(v):
    """R22: base64 (no armour, no line breaks) of a DER SEQUENCE, the form convertToPEM wraps."""
    try:
        return isinstance(v, str) and PUBLIC_KEY.fullmatch(v) is not None \
            and base64.b64decode(v, validate=True)[:1] == b"\x30"
    except (binascii.Error, ValueError):
        return False


def _as_int(v):
    """How a lenient firmware parser could read v (atoi-like) [inferred]; None when it reads no number."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    m = re.match(r"\s*([+-]?[0-9]+)", v) if isinstance(v, str) else None
    return int(m.group(1)) if m else None


class Guard:
    def __init__(self, store, clock=time.monotonic, advertise_host="", upload_port=None, wall=time.time):
        """advertise_host and upload_port build the only URL a map restore may carry (R15); unset denies restores.
        wall: epoch clock of the persisted album request log (R22)."""
        self.store = store
        self._clock, self._wall = clock, wall
        self._issued = {}  # path -> deadline
        self._album = frozenset()  # R22: album file paths listed in the last conf.json read
        self._tickets = {}  # (kind, digest) -> (deadline, vault name or None)
        self._restore_base = f"http://{advertise_host}:{upload_port}/mapvault/" if advertise_host and upload_port else None

    def issue(self, path):
        """Allow one 4/6 upload, from the INTERNAL origin within ISSUE_TTL, of a clip or photo the add-on just made."""
        if not isinstance(path, str) or not any(p.fullmatch(path) for p in ISSUABLE):
            raise ValueError("only fresh clip or photo paths can be issued")
        self._issued[path] = self._clock() + ISSUE_TTL

    def issue_album(self, names):
        """R22: the album file names of the conf.json just read replace the previous set. Returns the paths kept."""
        self._album = frozenset(ALBUM_DIR + n for n in names if isinstance(n, str) and ALBUM_NAME.fullmatch(n))
        return self._album

    def issue_photo_canary(self, path):
        """R22 photo canary: the album file of a photo the add-on's Take photo just made (path: the robot's reply,
        exactly /data/image/upload/<17 digits>.jpg) becomes the one album name allowed before pwd_proven. Returns the
        album name, or None when one sent earlier is still outstanding."""
        m = TAKEN_PHOTO.fullmatch(path) if isinstance(path, str) else None
        if m is None:
            raise ValueError("only a Take photo reply path can be issued as the photo canary")
        name = f"{ALBUM_DIR}{m[1]}.jpg"
        return name if self.store.photo_canary_offer(name, self.store.firmware(), self._wall()) else None

    def issue_edit(self, kind, digest, name=None):
        """R14: allow one INTERNAL call within TICKET_TTL whose digest(method, params) is digest.
        kind: "map" (6/2 with msr, dsrid, cw or cm), "restore" (6.10; name = the vault file the URL must name),
        "mapping" (4/1 fast mapping or mapping), "pin" (10001/4 piid 1101 PIN change), "pin_remove" (piid 1103),
        "pin_set" (piid 1101 without oldcode), "pin_arm" (piid 1104), "shortcut" (4/8 EDIT_COMMAND type 4, delete),
        "multi_floor" (a 6.7 write)."""
        if kind not in TICKET_KINDS or not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            raise ValueError("unknown ticket kind or malformed digest")
        if (kind == "restore") != (name is not None) or (name is not None and not (
                isinstance(name, str) and VAULT_NAME.fullmatch(name))):
            raise ValueError("a restore ticket needs a vault file name; other tickets take none")
        now = self._clock()
        self._tickets = {k: v for k, v in self._tickets.items() if v[0] > now}
        self._tickets[(kind, digest)] = (now + TICKET_TTL, name)

    def revoke(self, kind, digest):
        """Drop an unused ticket (the call it was issued for failed before reaching the robot)."""
        self._tickets.pop((kind, digest), None)

    def _ticket(self, kind, method, out, origin):
        """The live ticket for these canonical params, or Denied. Consumed by the caller once every check passed."""
        _deny_unless(origin == INTERNAL, "R14", "this call needs a ticket, honoured from internal calls only")
        key = (kind, digest(method, out))
        deadline, name = self._tickets.get(key, (0, None))
        if deadline <= self._clock():
            self._tickets.pop(key, None)
            raise Denied("R14", "no valid ticket for these params")
        return key, name

    def check(self, method, params, origin):
        """Return canonical params to publish, or raise Denied. A passing 4/6 is ledgered (no retry)."""
        _deny_unless(isinstance(origin, str) and origin in ORIGINS, "R1", "unknown origin")
        _deny_unless(isinstance(method, str) and method in METHODS, "R1", "method not allowed")
        _deny_unless(_strict_utf8(params), "R5", "string is not valid UTF-8")
        if method == "vendor_lic":
            return self._licence(params, origin)
        if method == TIME_ZONE:
            _deny_unless(origin == INTERNAL and isinstance(params, dict) and set(params) == {"tz"}
                         and isinstance(params["tz"], str) and IANA.fullmatch(params["tz"]), "R20",
                         'miIO.config_tz is internal only, exactly {"tz": IANA zone name}')
            return {"tz": params["tz"]}
        if method == FILE_MEMORY:
            _deny_unless(origin in (INTERNAL, DEBUG) and params in ({}, []), "R21", "get_file_memory takes no params")
            return {}
        if method == FILE_DATA:
            _deny_unless(origin in (INTERNAL, DEBUG) and params == {"type": "list"}, "R21",
                         'get_file_data: only {"type": "list"} (the album list); a file is never requested')
            return dict(ALBUM_LIST)
        if method == "wifi.info":
            _deny_unless(params in ({}, []), "R1", "wifi.info takes no params")
            return {}
        if method == "action":
            return self._action(params, origin)
        keys = GET_KEYS if method == "get_properties" else SET_KEYS
        _deny_unless(isinstance(params, list) and params, "R1", "malformed property list")
        for item in params:
            _deny_unless(_keys(item, keys, keys[1:]) and _id(item["siid"]) and _id(item["piid"]) and _did_ok(item)
                         and (keys is GET_KEYS or _scalar(item["value"])), "R1", "malformed property item")
        out = [_canon(item, keys) for item in params]
        if keys is SET_KEYS:
            _deny_unless(not any(i["siid"] == FACTORY_SIID for i in params), "R12", "factory service write")
            _deny_unless(not any(i["siid"] == CAMERA_SIID for i in params), "R17", "camera properties are never written")
            _deny_unless(not any(i["siid"] == ENGINEERING_SIID and i["piid"] in ENGINEERING_PIIDS for i in params),
                         "R16", "engineering switch write")
            ids = [(i["siid"], i["piid"]) for i in params]
            _deny_unless(RESTORE_DATA not in ids, "R15", "restore from data is never sent")
            if RESTORE in ids:
                return self._restore(out, origin)
            if MULTI_FLOOR in ids:
                _deny_unless(len(out) == 1 and type(out[0]["value"]) is int and out[0]["value"] in (0, 1), "R18",
                             "6.7 is written alone, 0 or 1")
                self._tickets.pop(self._ticket("multi_floor", method, out, origin)[0])
        return out

    def _restore(self, out, origin):
        """R15 + R14: 6.10 alone, {"map_id": int, "map_url": our vault URL for the ticket's name}, one ticket."""
        _deny_unless(len(out) == 1, "R15", "a map restore is written alone")
        body = _object(out[0]["value"])
        _deny_unless(body is not None and set(body) == {"map_id", "map_url"} and type(body["map_id"]) is int
                     and 0 <= body["map_id"] < 2 ** 31 and isinstance(body["map_url"], str), "R15",
                     "restore value must be exactly map_id and map_url")
        _deny_unless(self._restore_base is not None, "R15", "restore URL host not configured")
        out[0]["value"] = _compact({"map_id": body["map_id"], "map_url": body["map_url"]})
        key, name = self._ticket("restore", "set_properties", out, origin)
        _deny_unless(body["map_url"] == self._restore_base + name, "R15", "restore URL is not the issued vault file")
        self._tickets.pop(key)
        return out

    def _action(self, params, origin):
        _deny_unless(not (isinstance(params, dict) and params.get("siid") == FACTORY_SIID), "R12", "factory service action")
        _deny_unless(_keys(params, ACTION_KEYS, ("siid", "aiid")) and _id(params["siid"]) and _id(params["aiid"])
                     and _did_ok(params), "R2", "malformed action")
        items = params.get("in", [])
        _deny_unless(isinstance(items, list) and all(
            _keys(i, IN_KEYS, IN_KEYS) and _id(i["piid"]) and _scalar(i["value"]) for i in items),
            "R2", "malformed action input")
        out = _canon(params, ACTION_KEYS)
        if "in" in out:
            out["in"] = [_canon(i, IN_KEYS) for i in items]
        pair = (params["siid"], params["aiid"])
        # R17 (audit 06/12): siid 10001 by closed list; 10001/7 is the vendor override on the app's debug page
        _deny_unless(params["siid"] != CAMERA_SIID or params["aiid"] in CAMERA_AIIDS, "R17", "camera action not on the list")
        # R17 (audit 05/12): the licence read returns the device secret; the camera PIN action can lock the camera;
        # the shortcut delete is class X. None of them may come from the relay or the debug endpoint.
        if pair == LICENCE_READ:
            _deny_unless(origin == INTERNAL, "R17", "licence read is internal only")
        elif pair == CAMERA_PIN:
            self._camera_pin(items, origin, out)
        elif pair == SHORTCUTS:
            self._shortcut(items, origin, out)
        elif pair == FILL_LIGHT:
            out["in"] = [{"piid": FILL_LIGHT_PIID, "value": self._fill_light(items)}]
        elif pair == TEASE:
            _deny_unless(not items or (len(items) == 1 and items[0]["piid"] == TEASE_PIID
                                       and type(items[0]["value"]) is int and items[0]["value"] in TEASE_SOUNDS),
                         "R20", "7/2 takes no input, or one piid 4 sound 684-688")
        elif pair == KEY_EXCHANGE:
            _deny_unless(origin == INTERNAL and len(items) == 1 and items[0]["piid"] == KEY_PIID
                         and _public_key(items[0]["value"]), "R22",
                         "14/1 is internal only, one piid 5 item holding a base64 DER public key")
            self._album_allowed()
            self._key_request()
        if pair == (4, 6):
            out["in"] = [{"piid": 10, "value": self._upload(items, origin)}]
        elif pair == MAP_EDIT:
            out["in"] = [{"piid": 4, "value": self._map_edit(items, origin, out)}]
        elif pair == CLEAN:
            # audit 06/12: a firmware may read "0x1c" or a 32-bit wrap as 28 or 21, so piid 1 is a plain small int
            _deny_unless(all(type(i["value"]) is int and 0 <= i["value"] < 65536 for i in items if i["piid"] == 1),
                         "R19", "4/1 status is a plain int")
            _deny_unless(AUTOMATION not in {_as_int(i["value"]) for i in items if i["piid"] == 1}, "R19",
                         "automation (4/1 status 28) is never sent")
            if self._mapping(items):
                self._tickets.pop(self._ticket("mapping", "action", out, origin)[0])
        return out

    def _camera_pin(self, items, origin, out):
        """R17: one item, internal only. 1102 verify; 1101 with oldcode: change (pin ticket, exact keys); the
        PIN_FORMS (state read, removal, first set, arm), each an exact body with its own ticket; nothing else."""
        _deny_unless(origin == INTERNAL and len(items) == 1, "R17", "only the internal camera PIN verify is sent")
        piid, body = items[0]["piid"], _object(items[0]["value"])
        if piid == PIN_VERIFY:
            _deny_unless(set(body or {"x"}) <= PIN_VERIFY_KEYS
                         and all(isinstance(body[k], str) for k in ("oldcode", "session") if k in body)
                         and body.get("lazymode", 0) in (0, 1) and type(body.get("lazymode", 0)) is int,
                         "R17", "only the internal camera PIN verify is sent")
            out["in"] = [{"piid": PIN_VERIFY, "value": _compact(body)}]  # audit 06/12: publish what was read
            return
        if piid == PIN_CHANGE and body is not None and "oldcode" in body:
            _deny_unless(set(body) == PIN_CHANGE_KEYS and all(isinstance(v, str) for v in body.values()), "R17",
                         "a camera PIN change is exactly oldcode, newcode, session")
            kind = "pin"
        else:
            keys, kind = PIN_FORMS.get(piid, (None, None))
            _deny_unless(keys is not None and body is not None and set(body) == keys
                         and isinstance(body["session"], str) and SESSION.fullmatch(body["session"])
                         and (piid != PIN_CHANGE or (isinstance(body["newcode"], str)
                                                     and DIGEST.fullmatch(body["newcode"])))
                         and (piid != PIN_ARM or (type(body["value"]) is int and body["value"] in (0, 1))),
                         "R17", "this camera PIN action is never sent in this form")
        out["in"] = [{"piid": piid, "value": _compact(body)}]
        if kind is not None:
            self._tickets.pop(self._ticket(kind, "action", out, origin)[0])

    def _shortcut(self, items, origin, out):
        """R17: 4/8 internal only, one piid 10 {"cmd", "params"?}; deleting a shortcut needs a ticket."""
        _deny_unless(origin == INTERNAL, "R17", "shortcut commands are internal only")
        body = _object(items[0]["value"]) if len(items) == 1 and items[0]["piid"] == 10 else None
        _deny_unless(body is not None and "cmd" in body and set(body) <= {"cmd", "params"}
                     and body["cmd"] in SHORTCUT_COMMANDS and isinstance(body.get("params", {}), dict), "R17",
                     "a shortcut call is one piid 10 item {cmd, params} with a known cmd")
        kind = body.get("params", {}).get("type")
        _deny_unless(body["cmd"] != "EDIT_COMMAND" or (type(kind) is int and 1 <= kind <= SHORTCUT_DELETE), "R17",
                     "EDIT_COMMAND type must be an int 1 to 4")
        out["in"] = [{"piid": 10, "value": _compact(body)}]
        if body["cmd"] == "EDIT_COMMAND" and kind == SHORTCUT_DELETE:
            self._tickets.pop(self._ticket("shortcut", "action", out, origin)[0])

    @staticmethod
    def _fill_light(items):
        """R20: 10001/3 is one piid 9 item {"value": "40".."101"} (camera.md; Tasshack device.py:6171-6182 adds
        "session", device.py:3766-3783); returns the canonical text."""
        body = _object(items[0]["value"]) if len(items) == 1 and items[0]["piid"] == FILL_LIGHT_PIID else None
        _deny_unless(body is not None and "value" in body and set(body) <= {"value", "session"}
                     and isinstance(body["value"], str) and FILL_LIGHT_VALUE.fullmatch(body["value"])
                     and int(body["value"]) in FILL_LIGHT_RANGE
                     and ("session" not in body or (isinstance(body["session"], str)
                                                    and SESSION.fullmatch(body["session"]))),
                     "R20", '10001/3 is one piid 9 item {"value": "40" to "101"}')
        return _compact(body)

    @staticmethod
    def _mapping(items):
        """R14: a fast mapping (piid 1 = 21) or a clean while mapping (piid 1 = 2, piid 10 = "3"), loosely read."""
        status = {_as_int(i["value"]) for i in items if i["piid"] == 1}
        flags = {_as_int(i["value"]) for i in items if i["piid"] == 10}
        return FAST_MAPPING in status or (MAPPING in status and MAPPING_FLAG in flags)

    def _map_edit(self, items, origin, out):
        """R13: one piid 4 string holding a JSON object of allowlisted keys; returns its canonical text."""
        _deny_unless(len(items) == 1 and items[0]["piid"] == 4, "R13", "a map edit is one piid 4 item")
        body = _object(items[0]["value"])
        _deny_unless(body is not None, "R13", "map edit value is not one JSON object")
        _deny_unless(set(body) <= FREE_KEYS | TICKET_KEYS, "R13", "map edit key not on the allowlist")
        _deny_unless(set(body) - {"mapid"}, "R13", "map edit with nothing to edit")  # inferred: mapid alone
        _deny_unless("cm" not in body or (body["cm"] == {} and type(body.get("mapid")) is int
                                          and 0 <= body["mapid"] < 2 ** 31),
                     "R13", "cm needs an empty object and a plain map id (-1 is the open temporary map)")
        canonical = _compact(body)
        if set(body) & TICKET_KEYS:
            ticketed = {**out, "in": [{"piid": 4, "value": canonical}]}
            self._tickets.pop(self._ticket("map", "action", ticketed, origin)[0])
        return canonical

    def _upload(self, items, origin):
        _deny_unless(len(items) == 1 and items[0]["piid"] == 10 and isinstance(items[0]["value"], str),
                     "R2", "malformed upload request")
        try:
            body = json.loads(items[0]["value"], object_pairs_hook=_no_duplicates)
        except ValueError:
            raise Denied("R2", "upload value is not valid JSON") from None
        _deny_unless(_keys(body, UPLOAD_KEYS, UPLOAD_KEYS) and isinstance(body["pwd"], str)
                     and isinstance(body["object"], str) and OBJECT.fullmatch(body["object"])
                     and isinstance(body["name"], str), "R2", "upload value has the wrong shape")
        name, pwd = body["name"], body["pwd"]
        if "fileManage" in name:  # any spelling of the album folder: never the empty-pwd path below (R22)
            return self._album_upload(body, origin)
        photo = AI_IMAGE.fullmatch(name) is not None
        # R22 canary: an obstacle photo may be fetched with a pwd (the robot then sends an ECB copy)
        _deny_unless(pwd == "" or (photo and origin == INTERNAL and ALBUM_PWD.fullmatch(pwd) is not None), "R2",
                     "upload value has the wrong shape")
        issued = origin == INTERNAL and self._issued.get(name, 0) > self._clock()
        _deny_unless(photo or issued, "R2", "file not on the upload allowlist")
        canonical = json.dumps(_canon(body, UPLOAD_KEYS), separators=(",", ":"))
        try:
            # the robot reuses its photo names at each clean, and keeps a file fetched with a pwd: once per photo then
            keyed = photo and pwd and KEYED_PHOTO.fullmatch(body["object"])
            fresh = self.store.ledger_add(f"{name}#{body['object']}" if keyed else name)
        except (OSError, ValueError):
            raise Denied("R3", "ledger unavailable") from None
        _deny_unless(fresh, "R3", "file already requested once")
        self._issued.pop(name, None)
        return canonical

    def _album_upload(self, body, origin):
        """R22: a keep-original copy of conf.json or of a file the last conf.json listed. Internal only, pwd
        [A-Za-z0-9]{16,32} (never empty: that deletes the album file), an object never used before, rate-limited.
        Each passing request is appended to the album request log before it is published (no R3 ledger line: the
        robot keeps the file)."""
        name, obj, pwd = body["name"], body["object"], body["pwd"]
        _deny_unless(origin == INTERNAL, "R22", "album uploads are internal only")
        _deny_unless(ALBUM_PWD.fullmatch(pwd) is not None, "R22", "album uploads need a pwd of 16-32 letters/digits")
        canary = not self.store.pwd_proven()
        self._album_allowed(proof=not canary)
        index = name == ALBUM_INDEX
        if canary:
            self._photo_canary(name, obj)
        else:
            _deny_unless(index or name in self._album, "R22", "album file not listed in the last conf.json")
        ext = "json" if index else name.rsplit(".", 1)[1]
        _deny_unless(ALBUM_OBJECT.fullmatch(obj) is not None and obj.endswith("." + ext), "R22",
                     "album object must be album_<32 hex>.<ext of the file>")
        now = self._wall()
        period, tries = (ALBUM_INDEX_PERIOD, 1) if index else (ALBUM_FILE_PERIOD, ALBUM_FILE_TRIES)
        refused = []

        def accept(entries):
            if any(e.get("object") == obj for e in entries):
                refused.append("object already used")
            elif canary and any(e.get("name") == name for e in entries):
                refused.append("the photo canary file was requested before (once ever)")
            # a future time (clock set back) counts as recent: the limit only gets stricter
            elif sum(e.get("name") == name and now - e.get("t", now) < period for e in entries) >= tries:
                refused.append("rate")
            return not refused
        try:
            added = self.store.album_request_add({"t": now, "name": name, "object": obj}, accept)
        except (OSError, ValueError):
            raise Denied("R22", "album request log unavailable") from None
        if not added:
            if refused == ["rate"]:
                raise Throttled("R22", "album request rate limit")
            raise Denied("R22", refused[0] if refused else "album request refused")
        return json.dumps({"name": name, "object": obj, "pwd": pwd}, separators=(",", ":"))

    def _album_allowed(self, proof=True):
        _deny_unless(self.store.album_enabled, "R22", "album export is off or album_iv is empty")
        reason = self.store.album_halt_reason()
        _deny_unless(reason is None, "R22", "album export halted; remove /data/album_halted by hand to resume")
        _deny_unless(not proof or self.store.pwd_proven(), "R22", "no photo fetched with a pwd came back encrypted yet")

    def _photo_canary(self, name, obj):
        """R22: before pwd_proven, only the issued photo canary (issue_photo_canary), one canary in flight at most."""
        st = self.store
        _deny_unless(not st.canary_failed(), "R22", "a pwd canary failed; remove /data/pwd_canary_failed by hand")
        rec, fw = st.photo_canary(), st.firmware()
        _deny_unless(rec is not None and rec["name"] == name, "R22",
                     "before the pwd proof only the photo canary (a Take photo file) may be asked for")
        _deny_unless(isinstance(fw, str) and fw != "" and rec.get("fw") == fw, "R22",
                     "the photo canary was issued on another (or an unknown) firmware")
        _deny_unless(not st.canary_pending(exclude=obj), "R22", "another pwd canary is still in flight")

    def _key_request(self):
        """R22: log the 14/1 (fsynced, before the publish) unless one was sent in the last KEY_PERIOD or KEY_TOTAL
        were sent in all."""
        now = self._wall()

        def accept(entries):  # a future time (clock set back) counts as recent
            return len(entries) < KEY_TOTAL and not any(now - e["t"] < KEY_PERIOD for e in entries)
        try:
            added = self.store.key_request_add(now, accept)
        except (OSError, ValueError):
            raise Denied("R22", "album key request log unavailable") from None
        _deny_unless(added, "R22", f"14/1 at most once a day and {KEY_TOTAL} times in all "
                                   "(remove /data/album_key_requests.jsonl by hand to allow more)")

    def _licence(self, params, origin):
        if origin == INTERNAL:
            return self._setup_licence(params)
        _deny_unless(origin == DEBUG, "R4", "licence push only from the debug endpoint")
        backup = self.store.read_json(LICENCE_BACKUP_FILE)  # D4 "no backup, no switch" holds on this path too
        _deny_unless(isinstance(backup, dict) and backup, "R4", "no licence backup stored")
        return self._tx(params)

    def _setup_licence(self, params):
        """R4a: from INTERNAL only the generated tx licence of setup.json, or the stored backup object, and only
        while a backup file exists. Compared as serialised bytes (1, 1.0 and true differ)."""
        backup = self.store.read_json(LICENCE_BACKUP_FILE)
        _deny_unless(isinstance(backup, dict) and backup, "R4", "no licence backup stored")
        _deny_unless(isinstance(params, dict), "R4", "licence must be an object")
        if _compact(params) == _compact(backup):
            # the stored copy, never the caller's; a tx backup still passes every R4 field check
            return self._tx(backup) if backup.get("vendor") == "tx" else backup
        setup = self.store.read_json(SETUP_FILE)
        setup = setup if isinstance(setup, dict) else {}
        generated = {"vendor": "tx", "productKey": setup.get("tx_product_key"),
                     "deviceName": setup.get("tx_device_name"), "deviceSecret": setup.get("tx_device_secret")}
        _deny_unless(params.get("vendor") == "tx" and _keys(params, TX_KEYS, TX_KEYS)
                     and _compact(_canon(params, TX_KEYS)) == _compact(generated), "R4",
                     "licence is neither the generated one nor the backup")
        return self._tx(generated)

    @staticmethod
    def _tx(params):
        # TODO: allow vendor "ali" (rollback) once its object shape is known (PLAN §8 item 5).
        _deny_unless(isinstance(params, dict) and params.get("vendor") == "tx", "R4", "licence vendor not allowed")
        _deny_unless(_keys(params, TX_KEYS, TX_KEYS), "R4", "licence must have exactly the tx fields")
        _deny_unless(isinstance(params["productKey"], str) and TX_ID.fullmatch(params["productKey"])
                     and isinstance(params["deviceName"], str) and TX_ID.fullmatch(params["deviceName"]),
                     "R4", "licence productKey/deviceName malformed")
        secret = params["deviceSecret"]
        try:
            ok = isinstance(secret, str) and len(base64.b64decode(secret, validate=True)) >= TX_SECRET_MIN
        except (binascii.Error, ValueError):
            ok = False
        _deny_unless(ok, "R4", "deviceSecret is not strict base64 of at least 16 bytes")
        return _canon(params, TX_KEYS)
