"""What a dashboard card or an app outside Home Assistant needs beyond the usual entities (option external_app, off by
default): the saved maps, the path under way, past cleans, photos of the objects found, and commands that are answered.

Entities (all with large or fast-changing attributes: leave them out of Home Assistant's recorder)
    select selected_map     the saved map in use; its options are map ids
    sensor maps             state = id of the map in use; attributes: maps (every saved floor: cells, rooms, things), and
                            mapping (the map being drawn) while the robot maps
    sensor live             state = length of the path; attributes: p0, p1, ... (the path of the current task, cut in pieces so
                            that Home Assistant only sends the last one again) and obstacles
    sensor card_runs        attribute runs: the settings each task started with, which the robot's own records do not hold
    sensor card_reply       attribute replies: {request id: {"ok", "error"?}}, the last ones

send_commands, each with "req", an id chosen by the card and answered in card_reply:
    map_save        {"map_id", "zones"?, "thresholds"?, "curtains"?, "low_lying"?, "carpets"?}: each one the body of the mapedit
                    route of that name, without map_id. Sent one after the other: the robot must upload its map in between
    start_mapping   {"mode": "fast" | "clean"}: with mapedit's checks and backup
    past            {"starts": [..]}: the path of one past clean, from the maps the robot uploads after each task (a clean that
                    vacuums then mops is two tasks). The answer also holds "past": {"map_id", "path", "obstacles"}
    photo           {"photo": id}: the photo of an object found, id as in live's obstacles. Always asked for with a pwd, so
                    that the robot keeps its own; kept in the uploads folder, where those of each clean are copied when it ends. The answer also holds "photo", the JPEG in base64
    schedule, schedule_enable, schedule_delete, obstacle_ignore: as POST /api/extras/<name>
"""
import asyncio
import base64
import collections
import json
import logging
import re
import time

from . import entities as ent
from . import gallery, mapdata, mapedit, mapimg, station
from .photos import Photos
from .store import EVENTS

log = logging.getLogger(__name__)

RUNS_FILE, RUNS_MAX = "card_runs.json", 40
PIECE = 2000  # characters of the path in one attribute
PATH_MAX = 400000
LEAD = 15.0  # s: a frame this much older than the seen start of a task still belongs to it
REPEATS_AGE = 120.0  # s between our clean command and the task it opened
EDITS = ("zones", "thresholds", "curtains", "low_lying", "carpets")
WAIT, TRIES = 2.0, 30  # for the robot to upload its map between two edits
MAPPING_PERIOD = 6.0
REPLIES = 12
PAST_MAX, PAST_EVENTS = 6, 200
FLOOR, WALL = 63, 191  # cells of a map being drawn: no room yet
PHOTO = re.compile(r"/?data/record/ai_image/([0-9]{1,6})\.jpg")
KEY = re.compile(r"[0-9]{1,20}")
PHOTO_ID = re.compile(r"[0-9]{1,6}-[0-9]{1,20}")
TAKEN = re.compile(r"([0-9]{1,6})\.jpg-([0-9]{9,11})")
RECORDS, KEEP_TASKS = 24, 4
KEEP_TRIES, KEEP_AGAIN = 5, 120.0  # s between two tries
EXTRAS = ("schedule", "schedule_enable", "schedule_delete", "obstacle_ignore")


def _text(v):
    """A name or an angle of the map list: plain, or as JSON text."""
    try:
        v = json.loads(v)
    except (TypeError, ValueError):
        pass
    return v


def _crop(pixels, w, h):
    rows = [pixels[y * w:(y + 1) * w] for y in range(h)]
    ys = [y for y, r in enumerate(rows) if any(r)]
    if not ys:
        return None
    xs = [x for x in range(w) if any(r[x] for r in rows[ys[0]:ys[-1] + 1])]
    x0, x1, y0, y1 = max(0, xs[0] - 1), min(w, xs[-1] + 2), max(0, ys[0] - 1), min(h, ys[-1] + 2)
    return x0, y0, x1 - x0, y1 - y0, b"".join(r[x0:x1] for r in rows[y0:y1])


def things(model):
    """What lies on a saved map, in the card's words."""
    def box(q):
        return [q["x0"], q["y0"], q["x1"], q["y1"]]
    th, carpets = model["thresholds"] or {}, model["carpets"] or {}
    out = [{"k": k, "p": box(q)} for k, rows in (
        ("wall", model["walls"]), ("nogo", model["no_go"]), ("nomop", model["no_mop"]), ("sill", th.get("vwsl")),
        ("step", th.get("npthrsd")), ("ramp", th.get("ramp")), ("cliff", th.get("cliff")), ("curtain", model["curtains"]))
        for q in rows or ()]
    out += [{"k": "carpet", "p": box(q), "id": q["id"],
             "shape": "ellipse" if q["shape"] == 1 else "rect", "type": q["carpet_type"] or 7} for q in carpets.get("added") or ()]
    out += [{"k": "low", "p": box(q), "roi": q["roi"]} for q in model["low_lying"] or () if not q["hide"]]
    out += [{"k": "furniture", "p": box(q), "type": q["type"]} for q in model["furniture"] or () if not q["hidden"]]
    return out


def _photo_id(o):
    """File number and the robot's key: the numbers start again, so the first alone would name another photo later."""
    file = PHOTO.fullmatch(o.get("file") or "")
    return f"{file[1]}-{o['key']}" if file and KEY.fullmatch(o.get("key") or "") else None


def obstacles(model):
    out = []
    for o in (model or {}).get("obstacles") or ():
        photo = _photo_id(o)
        out.append({"x": round(o["x"]), "y": round(o["y"]), "type": o["type"], "possibility": o["possibility"],
                    "ignore": o["ignore"], **({"photo": photo} if photo else {})})
    return out


def _shape(f, crop):
    x0, y0, w, h, cells = crop
    return {"left": f.left + x0 * f.grid_size, "top": f.top + y0 * f.grid_size, "grid": f.grid_size, "w": w, "h": h,
            "cells": base64.b64encode(cells).decode(),
            "charger": None if f.charger_x == 32767 else [f.charger_x, f.charger_y, f.charger_angle]}


def floor(entry):
    """One saved map (mapdata.saved_maps) for the card, or None."""
    f = entry["frame"]
    crop = _crop(f.pixels, f.width, f.height) if f is not None else None
    if crop is None:
        return None
    x0, y0, w, _, cells = crop
    model, sums = mapdata.from_frame(f), {}
    for i, c in enumerate(cells):
        if c & 63:
            s = sums.setdefault(c & 63, [0, 0, []])
            s[0] += i % w
            s[1] += i // w
            s[2].append(i)
    rooms = []
    for rid, (sx, sy, own) in sorted(sums.items()):
        r = model["rooms"].get(str(rid))
        if r is None:
            continue
        mx, my = sx / len(own), sy / len(own)
        i = min(own, key=lambda i: (i % w - mx) ** 2 + (i // w - my) ** 2)  # the cell of the room closest to its middle
        half = f.grid_size // 2
        rooms.append({"id": rid, "type": r["type"], "index": r["index"], "near": r["neighbours"] or [],
                      "label": [f.left + (x0 + i % w) * f.grid_size + half, f.top + (y0 + i // w) * f.grid_size + half],
                      **({"name": r["custom_name"]} if r["custom_name"] else {})})
    name = _text(entry["name"])
    return {"id": f.map_id, "name": str(name).strip() if name else "", "angle": entry["rotation"], **_shape(f, crop),
            "rooms": rooms, "items": things(model)}


def drawing(f):
    """The map being drawn, from a full live frame, or None."""
    if f is None or f.frame_type != ord("I") or not f.width * f.height:
        return None
    room, image = mapimg.decode_cells(f.pixels, mapimg.layout_for(mapimg.tail_json(f)))
    crop = _crop(bytes(WALL if i == 255 else FLOOR if r else 0 for r, i in zip(room, image)), f.width, f.height)
    return None if crop is None else {"id": 0, "name": "", "angle": 0, **_shape(f, crop), "rooms": [], "items": []}


class Path:
    """The path of the task under way, from the live frames (tail key `tr`)."""

    def __init__(self):
        self.parts = collections.deque()  # (time, text)
        self.text = ""

    def take(self, frame, now):
        tr = mapimg.tail_json(frame).get("tr")
        if not isinstance(tr, str) or not tr or self.text.endswith(tr):
            return
        if frame.frame_type == ord("I") and (tr[:40] == self.text[:40] or len(tr) >= len(self.text)):
            self.parts.clear()  # a full frame holds the whole path
        self.parts.append((now, tr))
        self._join()

    def start(self, now):
        """A new task: what is older is another task's."""
        while self.parts and self.parts[0][0] < now - LEAD:
            self.parts.popleft()
        self._join()

    def _join(self):
        self.text = "".join(t for _, t in self.parts)[-PATH_MAX:]


class VacuumCard:
    name = "vacuum_card"
    poll = ()
    routes = {}

    def __init__(self, robot, store, forward, edit, request_frame, model=None):
        """request_frame: async, asks the robot for a full live frame (__main__.request_frame)."""
        self.robot, self.store, self.forward, self.edit, self.model = robot, store, forward, edit, model
        self.request_frame = request_frame
        self.senders = ()
        self.extras = None  # set by __main__ once built
        self.gallery = gallery.Gallery(store, lambda: None)  # reads the stored maps
        self.photos = Photos(robot, store, keep=True)
        self.path = Path()
        self.replies = collections.OrderedDict()
        self._seen = self._open = None
        self._maps = (None, None, [])  # (stat key of /9, current id, floors)
        self._saved_obstacles = []
        self._last = (None, [])  # ((map id, last task), what the last clean of this map found)
        self._ended = (None, [])  # (stat key of the events, _ends)
        self._records = collections.OrderedDict()
        self._live_photos = ()
        self._kept, self._keeping = (None, 0, 0.0), None  # (last task, tries, not before)
        self._mapped, self._asked, self._task = None, 0.0, None
        self._lock = asyncio.Lock()
        try:
            runs = json.loads((store.root / RUNS_FILE).read_bytes())
            self.runs = [r for r in runs if isinstance(r, dict)] if isinstance(runs, list) else []
        except (OSError, ValueError):
            self.runs = []
        self.commands = {"select/selected_map": self._select}
        self.send_commands = {n: self._answered(n, f) for n, f in (
            ("map_save", self._map_save), ("past", self._past), ("photo", self._photo),
            ("start_mapping", self._start_mapping),
            *((n, self._extra(n)) for n in EXTRAS))}

    # ---- what the robot sends

    def on_publish(self, *_):
        """After every robot publish: forward.live is then this push's frame."""
        now, c = time.time(), self.robot.cache
        task = ent.task_open(c) if (4, 7) in c else None
        if task is not None and task != self._open:
            if task and self._open is None:  # we start in the middle of a task: what was kept on disk
                self.path.parts.append((now, self.forward.path))
                self.path._join()
            elif task:
                self.path.start(now)
                self.forward.clear_path()  # otherwise only done for the integration's own cleans
                self.forward._set_path(self.path.text)
                self._begin(now)
            elif self._open:
                self.forward._path_saved = float("-inf")  # the end of the path must reach the disk
                self.forward._set_path(self.path.text)
                if self.runs:
                    self.runs[-1]["end"] = int(now)
                    self._save_runs()
            self._open = task
        live = self.forward.live
        if live is not None and live is not self._seen:
            self._seen = live
            self.path.take(live, now)

    def _begin(self, now):
        self.runs = [*self.runs, {"start": int(now), **self.settings(now)}][-RUNS_MAX:]
        self._save_runs()

    def settings(self, now):
        """The levels of the moment, as the card shows them: suction 1-5 (5 = Max+), water 1-32, 0 = not done."""
        c = self.robot.cache
        mode, auto = ent.mode(c), ent.select(c, "cleangenius")[0]
        out = {}
        sent = max((x.last_repeats for x in self.senders if hasattr(x, "last_repeats")), default=None)
        if sent and now - sent[0] < REPEATS_AGE:
            out["repeats"] = sent[1]
        if auto and auto != "off":
            return {"auto": auto}
        suction, water, route = ent.num(c, (4, 4)), ent.num(c, (28, 1)), ent.select(c, "cleaning_route", self.model)[0]
        if mode != "mopping" and suction in range(4):
            out["suction"] = 5 if ent.auto_switch(c, "SuctionMax") == 1 else suction + 1
        if mode != "sweeping" and water:
            out["water"] = water
        return {**out, **({"order": mode} if mode else {}), **({"route": route} if route else {})}

    def _save_runs(self):
        try:
            self.store.write_atomic(RUNS_FILE, json.dumps(self.runs, separators=(",", ":")).encode())
        except OSError as e:
            log.warning("card runs not saved: %s", type(e).__name__)

    # ---- entities

    def _floors(self):
        path = self.forward.saved_map_file()
        try:
            st = path.stat()
            key = (st.st_mtime_ns, st.st_size)
            if key != self._maps[0]:
                saved = mapdata.saved_maps(path.read_bytes())
                floors = [f for f in map(floor, saved["maps"]) if f]
                current = next((m for m in saved["maps"] if m["selected"]), None)
                self._maps = (key, current["map_id"] if current else None, floors)
                self._saved_obstacles = obstacles(mapdata.from_frame(current["frame"])) if current and current["frame"] else []
        except (AttributeError, OSError):
            pass
        return self._maps[1], self._maps[2]

    def _mapping(self):
        c = self.robot.cache
        return bool(station.fast_mapping(c)) or "mapping" in (ent.state(c)[0] or "")

    def configs(self, ctx):
        self.senders = (ctx, ctx.commands)  # clean_segment is built in, the other cleans are in tasks.py
        _, floors = self._floors()
        if not floors:  # the card needs a saved map anyway
            return
        yield "select", "selected_map", {"name": "Selected Map", "icon": "mdi:layers", "options": [str(f["id"]) for f in floors]}
        for suffix, name in (("maps", "Maps"), ("live", "Live Path"), ("card_runs", "Card Runs"), ("card_reply", "Card Reply")):
            yield "sensor", suffix, {"name": name, "entity_category": "diagnostic"}

    def states(self, ctx):
        self.on_publish()
        current, floors = self._floors()
        out, path = {}, self.path.text
        if floors:
            attributes = {"maps": floors}
            if self._mapping():
                self._watch_mapping()
                if self._mapped:
                    attributes["mapping"] = self._mapped
            else:
                self._mapped = None
            state = None if current is None else str(current)
            out["maps"] = (state, attributes, True)
            out["selected_map"] = (state, None, state is not None)
        seen = ctx.map if ctx.map is not None and ctx.map.get("obstacles") is not None else None
        shown = obstacles(seen) if seen else self._saved_obstacles or self._last_found(current)
        self._live_photos = [o["photo"] for o in shown if seen and o.get("photo")]
        self._keep_photos()
        out["live"] = (str(len(path)), {**{f"p{n}": path[i:i + PIECE] for n, i in enumerate(range(0, len(path), PIECE))},
                                        "obstacles": shown}, True)
        out["card_runs"] = (str(len(self.runs)), {"runs": self.runs}, True)
        out["card_reply"] = (next(reversed(self.replies), "none"), {"replies": {k: dict(v) for k, v in self.replies.items()}}, True)
        return out

    def _ends(self):
        """(start, file of its map, time of its end) of the last tasks, newest first."""
        try:
            st = (self.store.root / EVENTS).stat()
        except OSError:
            return []
        if (st.st_mtime_ns, st.st_size) != self._ended[0]:
            out = []
            for ev in self.store.read_events(limit=PAST_EVENTS, siid=4, eiid=1):
                args = {a["piid"]: a.get("value") for a in ev.get("arguments") or () if isinstance(a, dict) and "piid" in a}
                if isinstance(args.get(9), str) and args[9]:
                    out.append((args.get(8), args[9], ev.get("t") or 0))
            self._ended = ((st.st_mtime_ns, st.st_size), out)
        return self._ended[1]

    def _record(self, name):
        """(map id, path, objects) of one task, from the map the robot uploaded at its end; None when it is not here."""
        if name not in self._records:
            frame = self.gallery._stored_frame(name)[0]
            if frame is None:
                return None  # may still come
            tail = mapimg.tail_json(frame)
            self._records[name] = (str(tail.get("curid")), tail.get("tr") if isinstance(tail.get("tr"), str) else "",
                                   obstacles(mapdata.from_frame(frame)))
            while len(self._records) > RECORDS:
                self._records.popitem(last=False)
        return self._records[name]

    def _last_found(self, map_id):
        """The objects of the last clean of this map: after a start, until the robot sends a frame. The saved map does not
        hold them, the one uploaded at the end of a clean does."""
        ends = self._ends()
        if self._last[0] != (map_id, ends[:1]):
            records = (self._record(name) for _, name, _ in ends)
            self._last = ((map_id, ends[:1]), next((r[2] for r in records if r and r[0] == str(map_id)), []))
        return self._last[1]

    def _in_robot(self):
        """Photo ids whose files the robot should still hold. It takes the same names again in a later task; each photo it
        takes also comes here (for its cloud, encrypted) as camera/<number>.jpg-<time>, which tells when that happened."""
        if self._open is None or self._open:
            return []
        taken = {}
        try:
            for p in (self.store.uploads / "camera").iterdir():
                if m := TAKEN.fullmatch(p.name):
                    taken[m[1]] = max(taken.get(m[1], 0), int(m[2]))
        except OSError:
            pass
        out, newer = [], set()
        for i, (_, name, end) in enumerate(self._ends()[:KEEP_TASKS]):
            record = self._record(name)
            ids = [o["photo"] for o in (record[2] if record else ()) if o.get("photo")]
            for photo in ids:
                n = photo.split("-")[0]
                if n not in newer and (taken[n] <= end if n in taken else i == 0):
                    out.append(photo)
            newer.update(p.split("-")[0] for p in ids)
        return out

    def _keep_photos(self):
        """The photos of the last tasks, copied before a later one replaces them."""
        ends, now = self._ends(), time.monotonic()
        if not ends or self._open is None or self._open or (self._keeping is not None and not self._keeping.done()):
            return
        name = ends[0][1]
        if self._kept[0] != name:
            self._kept = (name, 0, 0.0)
        _, tries, at = self._kept
        if tries >= KEEP_TRIES or now < at or not getattr(getattr(self.robot, "broker", None), "robot_online", False) or self._record(name) is None:
            return

        async def keep():
            missing = 0
            for photo in self._in_robot():
                if self._open:
                    return
                try:
                    missing += await self._photo_bytes(photo, True) is None
                except Exception as e:  # tried again later
                    log.info("photo of an object not kept: %s", type(e).__name__)
                    missing += 1
            self._kept = (name, tries + 1 if missing else KEEP_TRIES, time.monotonic() + KEEP_AGAIN)
        self._keeping = asyncio.get_running_loop().create_task(keep())

    async def _photo_bytes(self, photo, ask):
        number, key = photo.split("-")
        return await self.photos.get(f"data/record/ai_image/{number}.jpg", key, ask)

    def _watch_mapping(self):
        """The map being drawn: a full frame every few seconds, the ones in between only hold what has changed."""
        now = time.monotonic()
        if now - self._asked < MAPPING_PERIOD or (self._task is not None and not self._task.done()):
            return
        self._asked = now

        async def ask():
            try:
                self._mapped = drawing(await self.request_frame()) or self._mapped
            except Exception as e:  # shown again at the next one
                log.info("no frame of the map being drawn: %s", type(e).__name__)
        self._task = asyncio.get_running_loop().create_task(ask())

    # ---- commands

    def _answered(self, name, handler):
        async def run(ctx, params):
            req = params.pop("req", None)
            if not (isinstance(req, str) and req.isalnum() and len(req) <= 32):
                log.info("%s refused: req must be a short id", name)
                return
            try:
                async with self._lock:
                    error = await handler(ctx, params)
            except mapedit.Refused as e:
                error = e.error
            except Exception as e:  # the type only (E10)
                error = type(e).__name__
            data, error = (error, None) if isinstance(error, dict) else ({}, error)
            if error:
                log.info("%s not done: %s", name, error)
            for old in self.replies.values():
                old.pop("past", None)  # large: only in the last answer
                old.pop("photo", None)
            self.replies[req] = {"ok": not error, **data, **({"error": str(error)[:200]} if error else {})}
            while len(self.replies) > REPLIES:
                self.replies.popitem(last=False)
            getattr(self.robot, "changed", lambda: None)()
        return run

    def _extra(self, name):
        async def run(ctx, params):
            if self.extras is None:
                return "not ready"
            status, body, _ = await self.extras.handle(name, params)
            if status != 200:
                return body.get("error") or f"error {status}"
            if name == "obstacle_ignore":
                ctx.on_map_edit()  # the next full frame shows it
        return run

    async def _past(self, ctx, params):
        starts = params.get("starts")
        mapedit._need(set(params) == {"starts"} and isinstance(starts, list) and 1 <= len(starts) <= PAST_MAX
                      and all(type(t) is int for t in starts), "starts: 1 to 6 integers")
        path, map_id, objects = "", None, {}
        for start, name in sorted({s: n for s, n, _ in reversed(self._ends()) if s in starts}.items()):
            record = self._record(name)
            if record is None or not record[1] or map_id not in (None, record[0]):
                continue
            map_id, path = record[0], path + record[1]
            objects.update({o.get("photo") or (o["x"], o["y"], o["type"]): o for o in record[2]})
        if not path:
            return "no map of this clean"
        return {"past": {"map_id": map_id, "path": path[:PATH_MAX], "obstacles": list(objects.values())}}

    async def _photo(self, ctx, params):
        photo = params.get("photo")
        mapedit._need(set(params) == {"photo"} and isinstance(photo, str) and PHOTO_ID.fullmatch(photo) is not None, "photo: an id")
        # an older one is only served from here: under the same file name the robot has another photo by now
        data = await self._photo_bytes(photo, photo in self._live_photos or photo in self._in_robot())
        return "no photo" if data is None else {"photo": base64.b64encode(data).decode()}

    async def _select(self, ctx, payload):
        try:
            await self.edit._select(ctx, {"map_id": int(payload)})
        except ValueError:
            log.info("selected_map refused: not a map id")
        except mapedit.Refused as e:
            log.info("selected_map refused: %s", e.error)

    async def _map_save(self, ctx, params):
        map_id = params.pop("map_id", None)
        mapedit._need(params and set(params) <= set(EDITS) and all(isinstance(v, dict) for v in params.values()),
                      "unknown or missing keys")
        mapedit._need(not ent.task_open(ctx.cache), "not while a task is open", 409)
        entry = self.edit._entry(self.edit._saved()[0], map_id)
        if not entry["selected"]:
            await self.edit._select(ctx, {"map_id": map_id})
            for _ in range(TRIES):
                if self.edit._entry(self.edit._saved()[0], map_id)["selected"]:
                    break
                await asyncio.sleep(WAIT)
        for name in EDITS:
            if name not in params:
                continue
            for n in range(TRIES):
                try:
                    await getattr(self.edit, f"_{name}")(ctx, {"map_id": map_id, **params[name]})
                    break
                except mapedit.Refused as e:
                    if not e.error.startswith("waiting for") or n == TRIES - 1:
                        raise
                await asyncio.sleep(WAIT)
            await asyncio.sleep(1.1)  # the limiter lets one map edit a second through

    async def _start_mapping(self, ctx, params):
        """As mapedit's own route, for which this is a deliberate shortcut: the card asks for two taps."""
        mapedit._need(set(params) == {"mode"} and params["mode"] in mapedit.MAPPING, "mode must be fast or clean")
        if self.forward.live is None:  # its checks need one
            await self.request_frame()
        entry, data = self.edit._selected()
        await self.edit._x_send(ctx, "mapping", "action", mapedit.mapping_params(params["mode"]),
                                entry["map_id"] if entry else None, data, multi_floor=mapedit.MAPPING_NEEDS)
