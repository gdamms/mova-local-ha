"""Slice 6: map-id rewrite of live frames and path collection (PROTOCOL §4.5 steps 3-4)."""
import asyncio
import json
import os

from conftest import DID, Client, http_request
from test_cloud_api import INTEGRATION, ROBOT_STATUS, SEND, api, app_ctx, command, ctrl, dumps, reply, run
from test_frames import inflate, raw_frame, to_text

from mova_local.forward import PATH_FILE, PATH_MAX


def saved_list(*maps):
    return json.dumps({"curr_id": 1, "mapstr": [{"map": m, "name": "m", "angle": 0} for m in maps]}).encode()


def write_saved(tmp_path, body):
    d = tmp_path / "uploads" / "ali_dreame" / DID
    d.mkdir(parents=True, exist_ok=True)
    (d / "9").write_bytes(body)
    return d / "9"


def push(*values, siid=6, piid=1):
    params = [{"did": DID, "siid": siid, "piid": piid, "value": v} for v in values]
    return dumps({"id": 1, "did": int(DID), "data": {"id": 1, "method": "properties_changed", "params": params}})


async def integration(bport, n):
    ha = await Client.open(bport, "p_" + str(n) * 32)
    await ha.subscribe(INTEGRATION)
    return ha


def values(pkt):
    return [p["value"] for p in json.loads(pkt.payload)["data"]["params"]]


def test_only_map_id_bytes_change(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, bport):
            ha = await integration(bport, 5)
            live_raw = raw_frame(map_id=5)
            live = to_text(live_raw)
            # no saved map yet: forwarded byte for byte
            await c.publish(ROBOT_STATUS, push(live))
            assert (await ha.recv()).payload == push(live)
            # saved map: an undecodable entry first, then map id 0x1234
            write_saved(tmp_path, saved_list("!!", "ab,key", to_text(raw_frame(map_id=0x1234))))
            await c.publish(ROBOT_STATUS, push(live, "short-not-a-frame"))
            got = values(await ha.recv())
            assert inflate(got[0]) == (0x1234).to_bytes(2, "little") + live_raw[2:]
            assert got[1] == "short-not-a-frame"  # undecodable: unchanged, not dropped
            # encrypted frames and other properties pass unchanged
            for payload in (push(live + ",k"), push(live, siid=6, piid=3), b'{"data":{"method":"event_occured"}}', b"\xff"):
                await c.publish(ROBOT_STATUS, payload)
                assert (await ha.recv()).payload == payload
            # a new /9 (other map id) is picked up
            f = write_saved(tmp_path, saved_list(to_text(raw_frame(map_id=9))))
            os.utime(f, ns=(1, 1))
            await c.publish(ROBOT_STATUS, push(live))
            assert inflate(values(await ha.recv())[0])[:2] == (9).to_bytes(2, "little")
            ha.close()
    run(go())


def test_served_live_frames_get_the_saved_map_id(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path, robot=False) as (app, c, aport, _):
            live_raw = raw_frame(map_id=5)
            d = tmp_path / "uploads" / "ali_dreame" / DID
            d.mkdir(parents=True)
            for name, body in (("0", to_text(live_raw)), ("1", to_text(live_raw) + ",k"), ("8", to_text(live_raw))):
                (d / name).write_text(body)

            async def get(name):
                status, _, body = await http_request(aport, "GET", f"/files/ali_dreame//{DID}/{name}&current=1")
                assert status == 200
                return body.decode()
            assert await get("0") == to_text(live_raw)  # no saved map yet: served as stored
            write_saved(tmp_path, saved_list(to_text(raw_frame(map_id=0x1234))))
            assert inflate(await get("0")) == (0x1234).to_bytes(2, "little") + live_raw[2:]
            assert await get("1") == to_text(live_raw) + ",k"  # encrypted: unchanged
            assert await get("8") == to_text(live_raw)  # not a live object
    run(go())


def test_saved_map_needs_a_full_frame(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path, robot=False) as (app, c, aport, bport):
            for body in (b"not json", b"[]", json.dumps({"mapstr": "x"}).encode(), saved_list("!!")):
                write_saved(tmp_path, body)
                os.utime(tmp_path / "uploads" / "ali_dreame" / DID / "9", ns=(len(body), len(body)))
                assert app.forward.saved_map() is None
            write_saved(tmp_path, saved_list(to_text(raw_frame(map_id=3))))
            assert app.forward.saved_map().map_id == 3  # positive control
    run(go())


def test_saved_map_is_the_current_map(tls_files, tmp_path):
    """Issue #10: three saved maps, the current one (curr_id) last; it wins over the first decodable entry."""
    def body(curr):
        maps = [to_text(raw_frame(map_id=i)) for i in (61, 25, 3)]
        return json.dumps({"curr_id": curr, "mapstr": [{"map": m, "name": "m", "angle": 0} for m in ["!!", *maps]]}).encode()

    async def go():
        async with app_ctx(tls_files, tmp_path, robot=False) as (app, c, aport, bport):
            for n, (curr, want) in enumerate(((3, 3), ("25", 25), (99, 61), (None, 61))):
                f = write_saved(tmp_path, body(curr))
                os.utime(f, ns=(n + 1, n + 1))  # a new stat key: re-read
                assert app.forward.saved_map().map_id == want, curr
            assert frames_map_id(app.forward.with_saved_map_id(to_text(raw_frame(map_id=7)))) == 61
    run(go())


def frames_map_id(text):
    from mova_local import frames
    return frames.decode(text).map_id


def test_path_collected_deduplicated_capped_and_cleared(tls_files, tmp_path, monkeypatch):
    monkeypatch.setattr("mova_local.forward.PATH_PERIOD", 0)
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, bport):
            ha = await integration(bport, 6)
            for tr in ("M1,2", "M1,2", "L3,4"):
                await c.publish(ROBOT_STATUS, push(to_text(raw_frame(tail=json.dumps({"tr": tr}).encode()))))
                await ha.recv()
            assert app.forward.path == "M1,2L3,4"
            assert (tmp_path / PATH_FILE).read_text() == "M1,2L3,4"
            big = "x" * (PATH_MAX - 2)
            await c.publish(ROBOT_STATUS, push(to_text(raw_frame(tail=json.dumps({"tr": big}).encode()))))
            await ha.recv()
            assert len(app.forward.path) == PATH_MAX and app.forward.path.startswith("L3,4"[2:] + "x")
            # a relayed 2/1 (start) clears it
            task = asyncio.create_task(api(aport, SEND, command(70, "action", {"did": DID, "siid": 2, "aiid": 1, "in": []})))
            await reply(c, (await ctrl(c))["id"], {"code": 0, "out": []})
            assert (await task)[1]["code"] == 0
            assert app.forward.path == "" and (tmp_path / PATH_FILE).read_text() == ""
            ha.close()
    run(go())


def test_path_survives_a_restart(tls_files, tmp_path):
    (tmp_path / PATH_FILE).write_text("M9,9")

    async def go():
        async with app_ctx(tls_files, tmp_path, robot=False) as (app, c, aport, bport):
            assert app.forward.path == "M9,9"
    run(go())


def test_other_action_keeps_the_path(tls_files, tmp_path):
    (tmp_path / PATH_FILE).write_text("M9,9")

    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, bport):
            task = asyncio.create_task(api(aport, SEND, command(71, "action", {"did": DID, "siid": 2, "aiid": 2, "in": []})))
            await reply(c, (await ctrl(c))["id"], {"code": 0, "out": []})
            await task
            assert app.forward.path == "M9,9"
    run(go())


def test_live_tail_keys_logged_once_per_key_set_names_only(tls_files, tmp_path, caplog):
    """#12: which tail keys a model sends during a task, without their values."""
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, bport):
            ha = await integration(bport, 6)
            tails = ({"combinenotcleanedarea": [[7]], "tr": "M1,2"}, {"combinenotcleanedarea": [[7]], "tr": "L3,4"},
                     {"combinecleanedarea": [[7]], "combinenotcleanedarea": [], "tr": "L5,6"})
            for tail in tails:
                await c.publish(ROBOT_STATUS, push(to_text(raw_frame(tail=json.dumps(tail).encode()))))
                await ha.recv()
            ha.close()
    with caplog.at_level("INFO", logger="mova_local.forward"):
        run(go())
    lines = [r.getMessage() for r in caplog.records if "tail keys" in r.getMessage()]
    assert len(lines) == 2
    assert "'combinenotcleanedarea,tr'" in lines[0] and "'combinecleanedarea,combinenotcleanedarea,tr'" in lines[1]
    assert not any("M1,2" in line or "[[7]]" in line for line in lines)
