"""Slice 9: obstacle photos with the 4/6 ledger (HA-INTEGRATION §7, RULES R2/R3)."""
import asyncio
import json

from conftest import DID, Client, http_request
from test_cloud_api import CTRL, RESULT, app_ctx, ctrl, reply, run

from mova_local import cipher, photos
from mova_local.guard import Guard
from mova_local.store import Store

PATH = "/file-bridge/user/getDeiviceFile"
JPEG = b"\xff\xd8\xff\xe0" + b"photo-bytes"


def body(filename):
    return json.dumps({"did": DID, "uid": "", "fileinfo": json.dumps({"filename": filename, "type": "obstacle"}),
                       "sign": "x", "timestamp": 0}).encode()


async def device_file(aport, filename=None, raw=None):
    status, _, data = await http_request(aport, "POST", PATH, raw if raw is not None else body(filename))
    return status, data


async def put(app, name, data=JPEG):
    port = app.uploads.sockets[0].getsockname()[1]
    status, _, _ = await http_request(port, "PUT", f"/upload/camera/{name}?Expires=1", data, tls=False)
    assert status == 200


def ledger(tmp_path):
    f = tmp_path / "ai_image_requests.txt"
    return f.read_text().splitlines() if f.exists() else []


def test_photo_requested_once_then_served_from_cache(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, _):
            seen = []
            send = app.broker.send_to_robot

            def spy(topic, payload):
                seen.append((topic, list(ledger(tmp_path))))  # ledger as it is at the moment of the publish
                send(topic, payload)
            app.broker.send_to_robot = spy

            task = asyncio.create_task(device_file(aport, "data/record/ai_image/42.jpg"))
            cmd = await ctrl(c)
            assert cmd["method"] == "action" and cmd["params"]["siid"] == 4 and cmd["params"]["aiid"] == 6
            value = json.loads(cmd["params"]["in"][0]["value"])
            assert value == {"name": "/data/record/ai_image/42.jpg", "object": "aiimg_42.jpg", "pwd": ""}
            assert seen == [(CTRL, ["/data/record/ai_image/42.jpg"])]  # ledger line on disk before the publish
            await reply(c, cmd["id"], {"code": 0, "out": []})
            await put(app, "aiimg_42.jpg")
            assert await task == (200, JPEG)
            assert (tmp_path / "uploads/data/record/ai_image/42.jpg").read_bytes() == JPEG
            assert not (tmp_path / "uploads/camera/aiimg_42.jpg").exists()
            assert await device_file(aport, "data/record/ai_image/42.jpg") == (200, JPEG)
            await c.nothing()
            assert len(seen) == 1  # robot-publish counter unchanged by the second request
    run(go())


def test_late_arrival_is_picked_up_on_a_later_call(tls_files, tmp_path, monkeypatch):
    monkeypatch.setattr(photos, "ANSWER_WITHIN", 0.3)

    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, _):
            task = asyncio.create_task(device_file(aport, "data/record/ai_image/7.jpg"))
            await reply(c, (await ctrl(c))["id"], {"code": 0, "out": []})
            assert (await task)[0] == 404  # nothing uploaded in time
            assert (await device_file(aport, "data/record/ai_image/7.jpg"))[0] == 404  # ledger: never asked again
            await c.nothing()
            await put(app, "aiimg_7.jpg")  # arrives late
            assert await device_file(aport, "data/record/ai_image/7.jpg") == (200, JPEG)
            await c.nothing()
    run(go())


def test_timeout_still_waits_for_the_upload(tls_files, tmp_path, monkeypatch):
    monkeypatch.setattr(photos, "UPLOAD_TIMEOUT", 0.1)

    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, _):
            task = asyncio.create_task(device_file(aport, "data/record/ai_image/8.jpg"))
            await ctrl(c)  # never answered
            await asyncio.sleep(0.3)
            await put(app, "aiimg_8.jpg")
            assert await task == (200, JPEG)
            await c.nothing()
    run(go())


def test_robot_refusal_is_404_at_once_and_never_retried(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, _):
            task = asyncio.create_task(device_file(aport, "data/record/ai_image/9.jpg"))
            await reply(c, (await ctrl(c))["id"], {"code": -3, "out": []})
            assert (await asyncio.wait_for(task, 2))[0] == 404  # well before the 12 s poll
            assert (await device_file(aport, "data/record/ai_image/9.jpg"))[0] == 404
            await c.nothing()
    run(go())


def test_ledgered_path_is_never_requested(tls_files, tmp_path):
    (tmp_path / "ai_image_requests.txt").write_text("data/record/ai_image/5.jpg\n")  # copied reference ledger
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, _):
            assert (await device_file(aport, "data/record/ai_image/5.jpg"))[0] == 404
            await c.nothing()
    run(go())


def test_concurrent_requests_send_once(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, _):
            tasks = [asyncio.create_task(device_file(aport, "data/record/ai_image/11.jpg")) for _ in range(3)]
            await reply(c, (await ctrl(c))["id"], {"code": 0, "out": []})
            await put(app, "aiimg_11.jpg")
            assert [await t for t in tasks] == [(200, JPEG)] * 3
            await c.nothing()
    run(go())


def test_bad_names_never_reach_the_robot(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, _):
            for name in ("data/config/region", "data/record/ai_image/../x.jpg", "data/record/ai_image/.x.jpg",
                         "//data/record/ai_image/1.jpg", "data/record/ai_image/1.png", "tmp/x.jpg",
                         "data/record/ai_image/" + "a" * 119 + ".jpg", None, 5):
                assert (await device_file(aport, name))[0] == 404
            for raw in (b"{}", b'{"fileinfo": "not json"}', b'{"fileinfo": 3}', b"[]"):
                assert (await device_file(aport, raw=raw))[0] == 404
            await c.nothing()
            assert ledger(tmp_path) == []
            # positive control: a valid name does reach the robot
            task = asyncio.create_task(device_file(aport, "data/record/ai_image/" + "a" * 118 + ".jpg"))
            await reply(c, (await ctrl(c))["id"], {"code": -2})
            assert (await task)[0] == 404
    run(go())


def test_offline_robot_does_not_burn_the_path(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path, robot=False) as (app, c, aport, bport):
            assert (await device_file(aport, "data/record/ai_image/3.jpg"))[0] == 404
            assert ledger(tmp_path) == []
            robot = await Client.open(bport, f"device_{DID}")
            await robot.subscribe(CTRL, RESULT)
            task = asyncio.create_task(device_file(aport, "data/record/ai_image/3.jpg"))
            await reply(robot, (await ctrl(robot))["id"], {"code": 0})
            await put(app, "aiimg_3.jpg")
            assert await task == (200, JPEG)
            robot.close()
    run(go())


def test_switch_off_serves_cache_but_never_asks(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path, obstacle_photos=False) as (app, c, aport, _):
            assert (await device_file(aport, "data/record/ai_image/1.jpg"))[0] == 404
            await c.nothing()
            await put(app, "aiimg_1.jpg")
            assert await device_file(aport, "data/record/ai_image/1.jpg") == (200, JPEG)
            assert ledger(tmp_path) == []
    run(go())


def test_leading_slash_name_from_the_integration(tls_files, tmp_path):
    # observed live: the integration sends "/data/record/ai_image/<id>.jpg"
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, _):
            task = asyncio.create_task(device_file(aport, "/data/record/ai_image/7.jpg"))
            cmd = await ctrl(c)
            assert json.loads(cmd["params"]["in"][0]["value"])["name"] == "/data/record/ai_image/7.jpg"
            await reply(c, cmd["id"], {"code": 0, "out": []})
            await put(app, "aiimg_7.jpg")
            assert await task == (200, JPEG)
            assert await device_file(aport, "data/record/ai_image/7.jpg") == (200, JPEG)  # same cache either way
            await c.nothing()
            assert ledger(tmp_path) == ["/data/record/ai_image/7.jpg"]
    run(go())


def test_keep_always_sends_a_pwd_and_asks_once_per_key(tmp_path, monkeypatch):
    """Photos(keep=True): never an empty pwd, with which the robot deletes its file; the key tells reused names apart."""
    store, sent = Store(tmp_path), []

    class Robot:
        async def call(self, method, params, timeout, origin):
            value = json.loads(params["in"][0]["value"])
            Guard(store).check(method, params, origin)
            sent.append(value)
            arrival = store.resolve_upload("camera/" + value["object"])
            arrival.parent.mkdir(parents=True, exist_ok=True)
            arrival.write_bytes(cipher._openssl(["enc", "-aes-128-ecb", "-K", cipher._md5hex(value["pwd"])], JPEG))
            return {"code": 0}
    name = "data/record/ai_image/6.jpg"

    async def go():
        p = photos.Photos(Robot(), store, keep=True)
        assert await p.get(name, "11", ask=False) is None and sent == []
        with monkeypatch.context() as m:  # no openssl to open the copy: not asked for
            m.setattr(cipher, "openssl_path", lambda: None)
            assert await p.get(name, "11") is None and sent == []
        with monkeypatch.context() as m:  # the pwd could not be recorded: not asked for
            m.setattr(store, "upload_pwd_set", lambda *a: False)
            assert await p.get(name, "11") is None and sent == []
        assert await p.get(name, "11") == JPEG and await p.get(name, "11") == JPEG
        assert await p.get(name, "12") == JPEG  # the same file name in a later clean
    run(go())
    assert [v["object"] for v in sent] == ["aiimg_6-11.jpg", "aiimg_6-12.jpg"]
    assert all(v["name"] == "/" + name and len(v["pwd"]) == 32 for v in sent)
