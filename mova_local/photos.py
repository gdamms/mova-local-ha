"""Obstacle photos for getDeiviceFile (HA-INTEGRATION §7): cache, one 4/6 per path ever, late arrivals.

The 4/6 goes through robot.call, so the guard checks it and writes the ledger line before the publish
(RULES R2, R3). This module never touches the ledger itself and never retries.

The pwd canary (RULES R22), one photo, once per firmware: while album export is on with an album_iv, /data/pwd_proven
does not hold the robot's current firmware, no canary failed or halted the album, and no other canary request is in
flight, a Photos made with pwd=True (the gallery's, shared with photo_export) sends a random pwd, recorded in /data
first (store.upload_pwd_set, never replaced). The robot should then upload an AES-128-ECB copy (key MD5(pwd)) and keep
its file. An arrival that decrypts to a JPEG proves it (/data/pwd_proven; album.py waits for that). One that comes
back plain halts the album export (/data/album_halted) and is still served. One that is neither is kept in
/data/album_quarantine/ and ends the canary (/data/pwd_canary_failed; that one photo is lost: R3 never asks twice).
Every other request is sent with an empty pwd, as before. Late arrivals get the same handling.
"""
import asyncio
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time

from . import cipher
from .broker import RobotOffline
from .guard import INTERNAL, Denied
from .robot import RobotError

log = logging.getLogger(__name__)

# HA-INTEGRATION §7 pattern; the id is capped so the object name aiimg_<id>.jpg fits the guard's 128 characters.
FILENAME = re.compile(r"data/record/ai_image/((?!\.)[A-Za-z0-9_.-]{1,118})\.jpg")
UPLOAD_TIMEOUT = 10.0  # §7: action timeout 10 s
ANSWER_WITHIN = 12.0  # §7: the integration's call times out after 15 s
POLL = 0.25  # inferred: seconds between checks for the uploaded file
JPEG = b"\xff\xd8\xff"
_TAKE = threading.Lock()  # every Photos of the process (gallery's and photo_export's) takes arrivals one at a time


class Photos:
    def __init__(self, robot, store, request=True, monotonic=time.monotonic, pwd=False, keep=False):
        self.robot, self.store, self.request, self._mono = robot, store, request, monotonic
        self.pwd = pwd  # send a random pwd (the R22 canary) when openssl is there
        self.keep = keep  # every request has a pwd, or is not sent: with an empty one the robot deletes its file
        self._lock = asyncio.Lock()  # inferred: one photo request at a time is enough

    def _take(self, cache, arrival):
        """Move a finished upload into the cache (late arrivals included), then return the cached bytes or None.
        An upload sent with a pwd is decrypted first (see the module docstring)."""
        with _TAKE:
            if arrival.is_file():  # the upload server renames .part only when complete
                self._open(cache, arrival)
            return cache.read_bytes() if cache.is_file() else None

    def _open(self, cache, arrival):
        cache.parent.mkdir(parents=True, exist_ok=True)
        pwd = self.store.upload_pwd(arrival.name)
        if pwd is None:  # sent with an empty pwd: arrives plain
            os.replace(arrival, cache)
            return
        raw = arrival.read_bytes()
        if raw.startswith(JPEG):
            self.store.halt_album(f"photo {arrival.name} was fetched with a pwd but arrived without the pwd "
                                  "encryption")  # first, before anything else
            os.replace(arrival, cache)
        else:
            try:
                plain = cipher.ecb_decrypt(raw, pwd)
            except cipher.OpensslUnavailable:
                log.warning("photo %s: openssl did not run; tried again on the next call", arrival.name)
                return
            except cipher.CipherError:
                plain = b""
            if not plain.startswith(JPEG):
                self.store.fail_canary(f"photo {arrival.name} fetched with a pwd is neither plain nor decryptable")
                self.store.quarantine(arrival)
                return
            self.store.prove_pwd()
            fd, tmp = tempfile.mkstemp(dir=cache.parent, prefix=f".{cache.name}.")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(plain)
                os.replace(tmp, cache)
            except BaseException:
                os.unlink(tmp)
                raise
            arrival.unlink(missing_ok=True)
        self.store.upload_pwd_drop(arrival.name)

    def _canary(self):
        """True when this request should carry the canary pwd (module docstring)."""
        st = self.store
        fw = st.firmware()  # unknown firmware: no proof can be recorded, so no canary either
        return (self.pwd and st.album_enabled and isinstance(fw, str) and bool(fw) and "\n" not in fw
                and cipher.openssl_path() is not None and not st.pwd_proven()
                and not st.canary_failed() and not st.album_halted() and not st.canary_pending())

    def _forget(self, obj, pwd):
        """The request never left (guard denial) or the robot refused it: drop its pwd. Never after a publish that
        may have reached the robot (offline, error, timeout): its upload can still come."""
        if pwd:
            try:
                self.store.upload_pwd_drop(obj)
            except OSError:
                pass

    async def get(self, filename, key=None, ask=True):
        """JPEG bytes for data/record/ai_image/<id>.jpg, or None (the caller answers 404).
        key (keep only): the robot's own number of this photo. It uses the same file names again at each clean, so the
        photo is then cached and asked for once per name and key. ask=False: only what is here already."""
        # observed (live, fw 4.3.9): the integration sends the name with a leading slash
        m = FILENAME.fullmatch(filename.removeprefix("/")) if isinstance(filename, str) else None
        if m is None:
            log.info("photo name not accepted: %.80r", filename)
            return None
        filename = filename.removeprefix("/")
        name = f"{m[1]}-{key}" if key else m[1]
        cache = self.store.resolve_upload(f"data/record/ai_image/{name}.jpg")
        arrival = self.store.resolve_upload(f"camera/aiimg_{name}.jpg")  # /upload/camera/... (PROTOCOL §6)
        data = await asyncio.to_thread(self._take, cache, arrival)
        if data is not None or not (self.request and ask):  # inferred: obstacle_photos off still serves what is on disk
            return data
        async with self._lock:
            start = self._mono()  # the full wait starts once this request holds the lock, not while it queues
            data = await asyncio.to_thread(self._take, cache, arrival)
            if data is not None:
                return data
            obj, pwd = f"aiimg_{name}.jpg", ""
            asked = f"{filename}#{obj}" if key else filename  # as the guard writes it
            # before any pwd: asked before (R3), or a pwd request of this photo still in flight: only its upload
            if self.store.ledger_has(asked) or self.store.upload_pwd(obj) is not None:
                log.info("photo asked for before; only its upload can still come")
                return None
            if self.keep or self._canary():
                try:
                    new = secrets.token_hex(16)
                    if self.store.upload_pwd_set(obj, new, "/" + filename):  # on disk before the send
                        pwd = new
                except OSError:
                    log.info("photo pwd not recorded; fetched without one")
            if self.keep and not (pwd and cipher.openssl_path()):
                self._forget(obj, pwd)
                return None
            value = json.dumps({"name": "/" + filename, "object": obj, "pwd": pwd}, separators=(",", ":"))
            try:
                result = await self.robot.call("action", {"siid": 4, "aiid": 6, "in": [{"piid": 10, "value": value}]},
                                               UPLOAD_TIMEOUT, INTERNAL)
            except Denied as e:
                log.info("photo not requested: %s", e)  # R3: asked once already, never again
                self._forget(obj, pwd)
                return None
            except (RobotOffline, RobotError):
                # the pwd stays when the publish may have reached the robot (the guard ledgered it): its upload
                # can still come and is picked up by the late-arrival check on the next call. Not in the ledger:
                # robot.call stopped before the guard (offline), nothing left
                if not self.store.ledger_has(asked):
                    self._forget(obj, pwd)
                log.info("photo request failed")
                return None
            except TimeoutError:
                result = None  # sent: the robot may still upload, so keep watching
            if isinstance(result, dict) and result.get("code", 0) != 0:
                # inferred: -2 (file missing) or -3 (queue full) means no upload is coming
                log.info("robot refused the photo upload, code %.16r", result.get("code"))
                self._forget(obj, pwd)
                return None
            while self._mono() - start < ANSWER_WITHIN:
                await asyncio.sleep(POLL)
                data = await asyncio.to_thread(self._take, cache, arrival)
                if data is not None:
                    return data
            log.info("photo not uploaded in time; a late arrival is served on a later call")
            return None
