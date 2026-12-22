"""Robot `/status/` pushes to the integration's status topic (PROTOCOL §4.4 step 6, §4.5): uid rewrite,
map-id rewrite of live frames (6.1), and path collection for the synthetic I-frame.

No generic fan-out (PLAN §1), so this is the only path a robot push takes to the integration: every
`/status/<DID>/...` publish from the robot session is copied to `/status/<DID>/<UID>/<MODEL>/<REGION>/`,
also when the robot's own topic already equals it (§4.5 step 2 assumed fan-out covered that case).
"""
import dataclasses
import itertools
import json
import logging
import time

from . import frames

log = logging.getLogger(__name__)

PATH_FILE = "map_path.txt"  # RULES §2
PATH_MAX = 120000  # PROTOCOL §4.5 step 4 keeps 30,000 characters; a whole vacuum-then-mop clean is longer
PATH_PERIOD = 30.0  # s between two writes of the path to the disk, often an SD card

# inferred (stub): saved-map pixel -> frame-map pixel. The spec gives only "the low 6 bits are the room id"
# for saved maps [unverified] (PROTOCOL §7) and p >> 2 = room 1..60, 61 unknown, 62 floor, 63 wall for frame
# maps (HA-INTEGRATION §5.2). So room ids 1..60 move to p >> 2 (rooms 7 and up included); the low-6-bit values
# 0 and 61..63 are carried over the same way, which is right only if saved maps use the same codes there;
# carpet and any upper-bit meaning are dropped. Replace once the saved-map encoding is known (PLAN §8 item 6).
_SAVED_TO_FRAME = bytes((p & 0x3F) << 2 for p in range(256))


class Forward:
    def __init__(self, broker, store, uid, model, region):
        self.broker, self.store, self.uid, self.model, self.region = broker, store, uid, model, region
        self._ids = itertools.count(1)  # inferred: ids of synthetic pushes; the integration does not match them
        self._saved = (None, None)  # (stat key of upload /9, saved map Frame or None)
        self.live = None  # latest decodable live frame (header source for the synthetic I-frame)
        self._tails = set()  # (frame type, tail key names) already logged (#12)
        file = store.root / PATH_FILE
        self.path = file.read_text(errors="replace")[-PATH_MAX:] if file.exists() else ""
        self._path_saved = float("-inf")
        broker.on_robot_publish(self._on_publish)

    def topic(self):
        """The integration's one subscription (PROTOCOL §4.2). uid from config only (R7)."""
        did = self.broker.did
        return None if did is None else f"/status/{did}/{self.uid}/{self.model}/{self.region}/"

    def _on_publish(self, topic, payload):
        parts = topic.split("/")
        # Match by prefix and DID, never by uid (PROTOCOL §4.2).
        if len(parts) < 3 or parts[0] or parts[1] != "status" or parts[2] != self.broker.did:
            return
        # inferred: copied even when the robot's topic equals the integration's (no fan-out delivers it otherwise)
        self.broker.send_to_subscribers(self.topic(), self.transform(payload))

    def transform(self, payload):
        """Map-id rewrite of every 6.1 value in a properties_changed push; anything else passes as it came."""
        try:
            msg = json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            return payload
        data = msg.get("data") if isinstance(msg, dict) else None
        params = data.get("params") if isinstance(data, dict) else None
        if data is None or data.get("method") != "properties_changed" or not isinstance(params, list):
            return payload
        changed = False
        for it in params:
            if not (isinstance(it, dict) and it.get("siid") == 6 and it.get("piid") == 1
                    and isinstance(it.get("value"), str)):
                continue
            self._collect(it["value"])
            new = self.with_saved_map_id(it["value"])
            if new != it["value"]:
                it["value"], changed = new, True
        return json.dumps(msg, separators=(",", ":")).encode() if changed else payload

    def with_saved_map_id(self, text):
        """A live frame carrying the saved map's id (PROTOCOL §4.5 step 3). Unchanged while there is no saved map
        and when the frame does not decode: forwarded as it came, never dropped."""
        saved = self.saved_map()
        if saved is None:
            return text
        try:
            return frames.with_map_id(text, saved.map_id)
        except ValueError:
            return text

    def saved_map_file(self):
        """Path of the stored upload /9, or None while the DID is unknown."""
        if self.broker.did is None:
            return None
        try:
            return self.store.resolve_upload(f"ali_dreame/{self.uid}/{self.broker.did}/9")
        except ValueError:
            return None

    def saved_map(self):
        """The robot's current map in upload /9 as a Frame: the decodable mapstr[].map whose map id is curr_id (as
        mapdata.saved_maps selects it), else the first decodable one (ENTITIES §6.1), or None (PROTOCOL §4.5 step 3).
        Issue #10: with several saved maps the first entry need not be the current one."""
        file = self.saved_map_file()
        try:
            st = file.stat() if file else None
        except OSError:
            st = None
        if st is None:
            return None
        # inferred: re-read when /9 changes (a new or edited map), not only until first found
        key = (st.st_mtime_ns, st.st_size)
        if self._saved[0] == key:
            return self._saved[1]
        found = None
        try:
            doc = json.loads(file.read_bytes())
        except (OSError, ValueError):
            doc = None
        maps = doc.get("mapstr") if isinstance(doc, dict) else None
        current = doc.get("curr_id") if isinstance(doc, dict) else None
        first = None
        for entry in maps if isinstance(maps, list) else []:
            blob = entry.get("map") if isinstance(entry, dict) else None
            try:
                frame = frames.decode(blob) if isinstance(blob, str) else None
            except ValueError:
                continue  # inferred: "decodable" = a full frame (header and pixels), as the synthetic frame needs
            if frame is None:
                continue
            first = first or frame
            if current is not None and str(frame.map_id) == str(current):
                found = frame
                break
        matched = found is not None
        found = found or first
        self._saved = (key, found)
        if found is None:
            log.info("saved map not found in upload /9")
        else:
            log.info("saved map %s (%s)", found.map_id, "curr_id" if matched else "first entry, no curr_id match")
        return found

    def _collect(self, text):
        """PROTOCOL §4.5 step 4: append the frame tail's `tr` to the persisted path unless it already ends with it."""
        try:
            frame = frames.decode(text)
        except ValueError:
            return
        self.live = frame
        sig = (frame.frame_type, tuple(sorted(k[:40] for k in _tail(frame))))
        if sig not in self._tails and len(self._tails) < 64:  # #12: which keys carry the room progress; names only
            self._tails.add(sig)
            log.info("live frame type %s, tail keys %r", sig[0], ",".join(sig[1])[:600])
        tr = _tail(frame).get("tr")  # inferred: padding around the JSON tail is tolerated
        if isinstance(tr, str) and tr and not self.path.endswith(tr):
            self._set_path((self.path + tr)[-PATH_MAX:])

    def synthetic_iframe(self, now=None):
        """A saved-map I-frame the integration accepts as the current map (HA-INTEGRATION §5.2), or None.

        Saved map id and geometry kept; frame id and robot pose from the latest live frame, so the next
        P-frame (frame id + 1) fits; tail ris=2, fsm=1, rpur=1, tr = collected path.
        """
        saved = self.saved_map()
        if saved is None:
            return None
        live = self.live
        tail = _tail(saved)
        tail.update({"ris": 2, "fsm": 1, "rpur": 1, "tr": self.path})
        stamp = _tail(live).get("timestamp_ms") if live else None
        # inferred: with no live frame since start (the usual docked case) the header keeps the saved map's
        # own frame id and pose, and timestamp_ms is now; the spec names no source for that case.
        tail["timestamp_ms"] = stamp if type(stamp) is int else int((time.time() if now is None else now) * 1000)
        src = live or saved
        frame = dataclasses.replace(saved, frame_id=src.frame_id, frame_type=ord("I"), robot_x=src.robot_x,
                                    robot_y=src.robot_y, robot_angle=src.robot_angle,
                                    pixels=saved.pixels.translate(_SAVED_TO_FRAME),
                                    tail=json.dumps(tail, separators=(",", ":")).encode())
        return frames.encode(frame)

    def clear_path(self):
        """A new clean starts (action 2/1)."""
        self._set_path("")

    def _set_path(self, path):
        self.path = path
        now = time.monotonic()
        if path and now - self._path_saved < PATH_PERIOD:
            return
        self._path_saved = now
        try:
            self.store.write_atomic(PATH_FILE, path.encode())
        except OSError as e:  # never let a disk error stop the push itself
            log.warning("map path not saved: %s", type(e).__name__)

    def push_properties(self, items):
        """PROTOCOL §4.4 step 6: valid get_properties values (code 0, siid not 6) as one properties_changed push."""
        did = self.broker.did
        params = [{"did": did, "siid": it["siid"], "piid": it["piid"], "value": it["value"]}
                  for it in items if isinstance(it, dict) and it.get("code") == 0 and "value" in it
                  and type(it.get("siid")) is int and type(it.get("piid")) is int and it["siid"] != 6]
        if did is None or not params:
            return
        n = next(self._ids)
        # Envelope as the robot's own pushes (PROTOCOL §4.3): numeric did at the top, string did in params.
        msg = {"id": n, "did": int(did), "data": {"id": n, "method": "properties_changed", "params": params}}
        self.broker.send_to_subscribers(self.topic(), json.dumps(msg, separators=(",", ":")).encode())


def _tail(frame):
    try:
        tail = json.loads(frame.tail.decode("utf-8").strip(" \t\r\n\x00"))
    except (ValueError, UnicodeDecodeError):
        return {}
    return tail if isinstance(tail, dict) else {}
