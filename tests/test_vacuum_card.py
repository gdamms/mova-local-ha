"""Our card's provider: floors, path, settings of each task, commands answered by request id."""
import asyncio
import base64
import json
from types import SimpleNamespace

import pytest
from test_mapedit import Env, TAIL, edit_value, frame, run

from mova_local import cipher, mapdata, vacuum_card
from mova_local.vacuum_card import VacuumCard


class Forward:
    def __init__(self, file):
        self.path, self.live, self.file, self._path_saved = "", None, file, 0

    def saved_map_file(self):
        return self.file

    def clear_path(self):
        self.path = ""

    def _set_path(self, path):
        self.path = path


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(vacuum_card, "WAIT", 0)
    e = Env(tmp_path)
    e.robot = SimpleNamespace(cache={(4, 7): (0, 0)})
    e.forward = Forward(e.file)

    async def request_frame():
        e.forward.live = e.live
        return e.live
    e.card = VacuumCard(e.robot, e.store, e.forward, e.p, request_frame, "dreame.vacuum.r9445a")
    e.ctx.map, e.ctx.commands = None, SimpleNamespace()
    e.ctx.on_map_edit = lambda: None
    list(e.card.configs(e.ctx))
    return e


def send(e, name, **params):
    run(e.card.send_commands[name](e.ctx, {"req": "a1", **params}))
    return e.card.states(e.ctx)["card_reply"][1]["replies"]["a1"]


def live(e, kind, tr, n=0):
    f = frame(7, {"tr": tr})
    e.forward.live = SimpleNamespace(**{k: getattr(f, k) for k in ("tail", "pixels", "width", "height", "map_id")}, frame_type=ord(kind), n=n)
    e.card.on_publish()


def test_floors(env):
    configs = {s: c for _, s, c in env.card.configs(env.ctx)}
    assert configs["selected_map"]["options"] == ["7", "8"]
    state, attributes, _ = env.card.states(env.ctx)["maps"]
    assert state == "7" and [m["name"] for m in attributes["maps"]] == ["Ground", "Upstairs"]
    one = attributes["maps"][0]
    assert (one["w"], one["h"], one["grid"], attributes["maps"][1]["angle"]) == (3, 1, 50, 90)
    assert one["rooms"][0]["name"] == "Atelier" and one["rooms"][1]["label"] == [-25, -75]
    assert {"k": "nogo", "p": [1, 2, 3, 4]} in one["items"] and any(i["k"] == "carpet" for i in one["items"])
    json.dumps(attributes)


def test_path_restarts_with_each_task(env):
    env.card.states(env.ctx)
    env.card.path.parts.append((0, "S1,1"))  # an old task
    env.robot.cache[(4, 7)] = (1, 0)
    env.card.on_publish()
    live(env, "I", "S5,5")
    live(env, "P", "l1,0")
    live(env, "P", "l2,0")
    assert env.card.path.text == "S5,5l1,0l2,0"
    live(env, "I", "S5,5l1,0l2,0l3,3")
    assert env.card.path.text == "S5,5l1,0l2,0l3,3"
    env.robot.cache[(4, 7)] = (0, 0)
    env.card.on_publish()
    assert env.forward.path == env.card.path.text and env.card.runs[-1]["end"]


def test_long_path_is_cut(env):
    env.card.path.parts.append((0, "l1,1" * 1200))
    env.card.path._join()
    a = env.card.states(env.ctx)["live"][1]
    assert [len(a[k]) for k in ("p0", "p1", "p2")] == [2000, 2000, 800]


def test_settings_of_a_task(env):
    import time
    c = env.robot.cache
    c.update({(4, 23): (2, 0), (4, 4): (2, 0), (28, 1): (16, 0), (4, 50): (json.dumps(
        [{"k": "SuctionMax", "v": 1}, {"k": "CleanRoute", "v": 1}, {"k": "SmartHost", "v": 0}]), 0)})
    env.ctx.commands.last_repeats = (time.time(), 3)
    env.card.on_publish()
    c[(4, 7)] = (1, 0)
    env.card.on_publish()
    r = env.card.runs[-1]
    assert r["suction"] == 5 and r["repeats"] == 3 and r["order"] == "sweeping" and "water" not in r
    assert json.loads((env.store.root / "card_runs.json").read_text()) == env.card.runs


def test_map_save_waits_between_edits(env):
    async def go():
        task = asyncio.ensure_future(env.card.send_commands["map_save"](env.ctx, {
            "req": "a1", "map_id": 7, "zones": {"no_go": [[0, 0, 500, 500]], "walls": [], "no_mop": []},
            "carpets": {"remove": [1]}}))
        while not env.ctx.robot_calls():
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert len(env.ctx.robot_calls()) == 1
        env.new_upload_of_9()
        await task
    run(go())
    assert [next(iter(edit_value(c))) for c in env.ctx.robot_calls()] == ["vw", "cpt"]
    assert env.card.replies["a1"] == {"ok": True}


def test_refusals_are_answered(env):
    assert send(env, "map_save", map_id=99, zones={})["ok"] is False
    assert send(env, "map_save", map_id=7, rooms={})["error"] == "unknown or missing keys"
    assert send(env, "schedule_delete", id=1) == {"ok": False, "error": "not ready"}
    env.ctx.cache[(4, 7)] = (1, 0)
    assert send(env, "map_save", map_id=7, zones={})["error"] == "not while a task is open"
    assert env.ctx.robot_calls() == []


def test_extras(env):
    async def handle(name, body):
        return (200, {"ok": True}, {}) if body == {"id": 1} else (409, {"ok": False, "error": "no"}, {})
    env.card.extras = SimpleNamespace(handle=handle)
    assert send(env, "schedule_delete", id=1) == {"ok": True}
    assert send(env, "schedule_delete", id=2) == {"ok": False, "error": "no"}


def test_start_mapping_backs_up_first(env):
    assert send(env, "start_mapping", mode="clean") == {"ok": True}
    calls = [(p["siid"], p["aiid"]) for _, p in env.ctx.robot_calls()]
    assert calls == [(6, 3), (4, 1)]
    env.ctx.props[(6, 7)] = 0
    assert "multi-floor" in send(env, "start_mapping", mode="fast")["error"]


def test_select(env):
    run(env.card.commands["select/selected_map"](env.ctx, b"8"))
    assert edit_value(env.ctx.robot_calls()[0]) == {"sm": {}, "mapid": 8}
    run(env.card.commands["select/selected_map"](env.ctx, b"x"))
    assert len(env.ctx.robot_calls()) == 1


def test_past_clean(env, monkeypatch):
    def record(start, name):
        env.store.append_event(4, 1, [{"piid": 8, "value": start}, {"piid": 9, "value": name}])
    record(100, "a//one.bin")
    record(200, "a//two.bin")
    record(300, "a//lost.bin")
    tails = {"a//one.bin": {"tr": "S1,1L2,2", "curid": "7"}, "a//two.bin": {"tr": "M3,3L1,1", "curid": "7"}}
    monkeypatch.setattr(env.card.gallery, "_stored_frame",
                        lambda obj: (frame(7, tails[obj]), None) if obj in tails else (None, "not stored"))
    assert send(env, "past", starts=[200, 100]) == {"ok": True, "past": {"map_id": "7", "path": "S1,1L2,2M3,3L1,1", "obstacles": []}}
    run(env.card.send_commands["past"](env.ctx, {"req": "b2", "starts": [300]}))
    replies = env.card.states(env.ctx)["card_reply"][1]["replies"]
    assert replies["a1"] == {"ok": True}  # the large part is only in the last answer
    assert replies["b2"]["ok"] is False
    for bad in ([], ["100"], [True], [1] * 7, None):
        assert not send(env, "past", starts=bad)["ok"]


def test_photo_always_has_a_pwd(env, tmp_path, monkeypatch):
    jpeg, sent = b"\xff\xd8\xff\xe0 a photo", []

    async def call(method, params, timeout, origin):
        value = json.loads(params["in"][0]["value"])
        sent.append(value)
        arrival = env.store.resolve_upload("camera/" + value["object"])
        arrival.parent.mkdir(parents=True, exist_ok=True)
        arrival.write_bytes(cipher._openssl(["enc", "-aes-128-ecb", "-K", cipher._md5hex(value["pwd"])], jpeg))
        return {"code": 0}
    env.robot.call = call
    row = ["1", "2", "142", "0.9", "", "/data/record/ai_image/6.jpg", "11"]
    model = {"obstacles": [mapdata._obstacle(0, row), mapdata._obstacle(1, row[:4]), mapdata._obstacle(2, [*row[:5], "/etc/6.jpg", "11"])]}
    assert [o.get("photo") for o in vacuum_card.obstacles(model)] == ["6-11", None, None]
    env.ctx.map = model
    env.card.states(env.ctx)
    monkeypatch.setattr(env.store, "firmware", lambda: "1", raising=False)
    for bad in ("../x", "6-12", 6, "", None):
        assert not send(env, "photo", photo=bad)["ok"]
    with monkeypatch.context() as m:  # no way to open it: not asked for
        m.setattr(cipher, "openssl_path", lambda: None)
        assert not send(env, "photo", photo="6-11")["ok"] and sent == []
    with monkeypatch.context() as m:
        m.setattr(env.store, "upload_pwd_set", lambda *a: False)
        assert not send(env, "photo", photo="6-11")["ok"] and sent == []
    assert send(env, "photo", photo="6-11") == {"ok": True, "photo": base64.b64encode(jpeg).decode()}
    assert sent[0]["name"] == "/data/record/ai_image/6.jpg" and len(sent[0]["pwd"]) == 32
    assert sent[0]["object"] == "aiimg_6-11.jpg"
    assert send(env, "photo", photo="6-11")["ok"] and len(sent) == 1  # kept
    model["obstacles"][0]["key"] = "12"  # the same file name at the next clean
    env.card.states(env.ctx)
    assert send(env, "photo", photo="6-12")["ok"] and len(sent) == 2


def test_objects_of_the_last_clean_after_a_start(env, monkeypatch):
    def tail(map_id, n):
        return {"curid": map_id, "ai_obstacle": [["1", "2", "142", "0.9", "", f"/data/record/ai_image/{n}.jpg", "11"]]}
    tails = {"old": tail("7", 1), "new": tail("7", 2), "other": tail("8", 3)}
    for name in (*tails, "lost"):
        env.store.append_event(4, 1, [{"piid": 8, "value": 1}, {"piid": 9, "value": name}])
    monkeypatch.setattr(env.card.gallery, "_stored_frame",
                        lambda obj: (frame(7, tails[obj]), None) if obj in tails else (None, "not stored"))
    shown = lambda: [o["photo"] for o in env.card.states(env.ctx)["live"][1]["obstacles"]]
    assert shown() == ["2-11"]
    env.ctx.map = {"obstacles": []}  # the robot's own word replaces it
    assert shown() == []


def test_photos_are_kept_at_the_end_of_a_clean(env, monkeypatch):
    def tail(*photos):
        return {"curid": "7", "tr": "S1,1", "ai_obstacle": [
            [str(k), "2", "142", "0.9", "", f"/data/record/ai_image/{n}.jpg", str(k)] for n, k in photos]}
    tails = {"a": tail((1, 11), (6, 16)), "b": tail((1, 21), (2, 22))}
    for start, name in ((100, "a"), (200, "b")):
        env.store.append_event(4, 1, [{"piid": 8, "value": start}, {"piid": 9, "value": name}], t=1700000000 + start)
    monkeypatch.setattr(env.card.gallery, "_stored_frame", lambda obj: (frame(7, tails[obj]), None))
    camera = env.store.uploads / "camera"
    camera.mkdir(parents=True)
    for name in ("1.jpg-1700000050", "6.jpg-1700000060", "1.jpg-1700000150", "2.jpg-1700000160"):
        (camera / name).write_bytes(b"x")
    asked = []

    async def get(filename, key=None, ask=True):
        asked.append((filename[-5:], key, ask))
        return b"jpeg" if ask else None
    env.card.photos.get = get
    env.robot.broker = SimpleNamespace(robot_online=True)

    async def go():
        env.card.states(env.ctx)
        await env.card._keeping
        env.card.states(env.ctx)
        await env.card._keeping
    run(go())
    assert asked == [("1.jpg", "21", True), ("2.jpg", "22", True), ("6.jpg", "16", True)]  # 1.jpg of the first is gone; once
    env.robot.broker.robot_online = False
    del asked[:]
    past = send(env, "past", starts=[100])["past"]
    assert [o["photo"] for o in past["obstacles"]] == ["1-11", "6-16"]
    assert not send(env, "photo", photo="1-11")["ok"] and asked == [("1.jpg", "11", False)]  # never another object's photo
    (camera / "6.jpg-1700000300").write_bytes(b"x")  # taken again since
    assert env.card._in_robot() == ["1-21", "2-22"]
    env.card._open = True
    assert env.card._in_robot() == []
