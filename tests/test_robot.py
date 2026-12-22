import asyncio
import json
import logging

import pytest
from conftest import DID, MODEL, UID, Client, running

from mova_local import entities
from mova_local.broker import Broker, RobotOffline
from mova_local.config import Config
from mova_local.guard import DEBUG, INTERNAL, RELAY, Denied, Guard
from mova_local.robot import Robot
from mova_local.store import LEDGER, Store
from mova_local.tables import PROPERTIES

ROBOT = f"device_{DID}"
CTRL, RESULT = f"/ctrl/{DID}/", f"/result/{DID}/"
PAIR = f"/pair/{DID}/{UID}/{MODEL}/"
QUERY = f"/query/{DID}/{UID}/{MODEL}/eu/"
NOW = 1_800_000_000.5
CFG = Config(advertise_host="192.0.2.10", tls_cert_file="unused", tls_key_file="unused")
CFG_ALL = Config(advertise_host="192.0.2.10", tls_cert_file="unused", tls_key_file="unused", discovery_set="all")


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


def dumps(obj):
    return json.dumps(obj).encode()


async def setup(tls_files, tmp_path, stack):
    b = Broker(DID)
    robot = Robot(b, Guard(Store(tmp_path)), CFG, clock=lambda: NOW, poll_delay=60)
    _, port = await stack.enter_async_context(running(tls_files, broker=b))
    client = await Client.open(port, ROBOT)
    await client.subscribe(CTRL, RESULT)
    return b, robot, client


def with_robot(tls_files, tmp_path, body):
    async def go():
        from contextlib import AsyncExitStack
        async with AsyncExitStack() as stack:
            await body(*await setup(tls_files, tmp_path, stack))
    run(go())


def test_dev_start_reply_keeps_firmware_not_uid(tls_files, tmp_path):
    async def body(b, robot, c):
        params = {"ver": "4.3.9_0000", "uid": UID, "model": MODEL, "did": DID, "domain": "x"}
        await c.publish(PAIR, dumps({"id": 42, "data": {"method": "dev_start", "params": params}}))
        pkt = await c.recv()
        assert pkt.topic == RESULT and json.loads(pkt.payload) == {"id": 42}
        assert robot.firmware == "4.3.9_0000"
        assert UID not in json.dumps(robot.state())  # R7: the robot's uid is never adopted
    with_robot(tls_files, tmp_path, body)


def test_dev_start_id_under_data(tls_files, tmp_path):
    async def body(b, robot, c):
        await c.publish(PAIR, dumps({"data": {"id": 43, "method": "dev_start", "params": {}}}))
        assert json.loads((await c.recv()).payload) == {"id": 43}
    with_robot(tls_files, tmp_path, body)


def test_local_query_time(tls_files, tmp_path):
    async def body(b, robot, c):
        await c.publish(QUERY, dumps({"id": 7, "data": {"method": "local.query_time"}}))
        pkt = await c.recv()
        assert pkt.topic == RESULT
        assert json.loads(pkt.payload) == {"id": 7, "method": "local.time", "params": int(NOW)}
    with_robot(tls_files, tmp_path, body)


def test_robot_garbage_is_data(tls_files, tmp_path):
    async def body(b, robot, c):
        for payload in (b"\xff\xfe", b"not json", b"[1,2]", dumps({"id": "x", "data": "y"}),
                        dumps({"id": 5, "data": {"method": "something.else"}}),
                        dumps({"data": {"method": "local.query_time"}})):  # no id: no reply possible
            await c.publish(QUERY, payload)
        await c.publish(f"/query/2000000002/{UID}/{MODEL}/eu/", dumps({"id": 6, "data": {"method": "local.query_time"}}))
        await c.nothing()
        await c.publish(QUERY, dumps({"id": 8, "data": {"method": "local.query_time"}}))  # positive control
        assert json.loads((await c.recv()).payload)["id"] == 8
    with_robot(tls_files, tmp_path, body)


def test_heartbeat_sets_last_seen(tls_files, tmp_path):
    async def body(b, robot, c):
        assert robot.state() == {"online": True, "last_seen": None, "firmware": None, "properties": {}}
        await c.publish(f"/w/{DID}/", b"{}")
        assert robot.state()["last_seen"] == NOW
    with_robot(tls_files, tmp_path, body)


def test_ctrl_goes_through_the_guard(tls_files, tmp_path):
    async def body(b, robot, c):
        for origin in (RELAY, DEBUG, INTERNAL):  # PLAN §3 R1: each origin
            for method, params in (("miIO.restore", {}), ("get_properties", [{"siid": 2, "piid": 1, "x": 1}])):
                with pytest.raises(Denied):
                    robot._send_ctrl(method, params, origin)
        await c.nothing()  # zero bytes reached the robot
        rid = robot._send_ctrl("get_properties", [{"did": "999", "siid": 3, "piid": 1}], INTERNAL)
        pkt = await c.recv()
        msg = json.loads(pkt.payload)
        assert pkt.topic == CTRL and msg["id"] == rid and msg["did"] == DID and msg["from"] == "userIot"
        assert msg["method"] == "get_properties" and msg["params"] == [{"did": DID, "siid": 3, "piid": 1}]
        assert isinstance(msg["mid"], int)
    with_robot(tls_files, tmp_path, body)


def test_offline_upload_does_not_burn_the_ledger(tls_files, tmp_path):
    value = json.dumps({"name": "/data/record/ai_image/1.jpg", "object": "a.jpg", "pwd": ""})
    upload = {"siid": 4, "aiid": 6, "in": [{"piid": 10, "value": value}]}
    robot = Robot(Broker(DID), Guard(Store(tmp_path / "offline")), CFG)
    with pytest.raises(RobotOffline):
        robot._send_ctrl("action", upload, DEBUG)
    assert not (tmp_path / "offline" / LEDGER).exists()

    async def body(b, robot, c):  # positive control: the same call online is sent and ledgered
        robot._send_ctrl("action", upload, DEBUG)
        assert (await ctrl(c))["params"]["siid"] == 4
        assert (tmp_path / "online" / LEDGER).read_text().strip() == "/data/record/ai_image/1.jpg"
    with_robot(tls_files, tmp_path / "online", body)


def test_robot_logs_hide_ids(tls_files, tmp_path, caplog):
    async def body(b, robot, c):
        await c.publish(PAIR, dumps({"id": 1, "data": {"method": "dev_start", "params": {"uid": UID, "did": DID}}}))
        await c.recv()
    with caplog.at_level(logging.DEBUG, logger="mova_local"):
        with_robot(tls_files, tmp_path, body)
    assert "robot dev_start" in caplog.text
    assert UID not in caplog.text and DID not in caplog.text


# slice 3: calls, blocks of 12, cache, offline


RECV = f"/recv/{DID}/{UID}/{MODEL}/eu/"
STATUS = f"/status/{DID}/{UID}/{MODEL}/eu/"


async def ctrl(c):
    pkt = await c.recv()
    assert pkt.topic == CTRL
    return json.loads(pkt.payload)


async def reply(c, rid, result, top_id=True):
    msg = {"did": int(DID), "data": {"id": rid, "result": result}}
    if top_id:
        msg["id"] = rid
    await c.publish(RECV, dumps(msg))


def items_for(cmd, values):
    """A robot's get_properties answer: values[(siid, piid)], code -1 where missing."""
    out = []
    for p in cmd["params"]:
        key = (p["siid"], p["piid"])
        out.append({"did": DID, "siid": key[0], "piid": key[1], "code": 0, "value": values[key]}
                   if key in values else {"did": DID, "siid": key[0], "piid": key[1], "code": -1})
    return out


def test_call_matches_replies_by_id(tls_files, tmp_path):
    async def body(b, robot, c):
        t1 = asyncio.create_task(robot.call("action", {"siid": 7, "aiid": 1, "in": []}, timeout=2))
        t2 = asyncio.create_task(robot.call("action", {"siid": 2, "aiid": 2, "in": []}, timeout=2))
        m1, m2 = await ctrl(c), await ctrl(c)
        assert m1["id"] != m2["id"]
        await reply(c, m2["id"], {"code": 0, "out": [], "aiid": 2})
        await reply(c, m1["id"], {"code": 0, "out": [], "aiid": 1}, top_id=False)  # id under data only
        assert (await t1)["aiid"] == 1 and (await t2)["aiid"] == 2
        assert robot._pending == {}
    with_robot(tls_files, tmp_path, body)


def test_call_timeout_and_late_reply(tls_files, tmp_path):
    async def body(b, robot, c):
        with pytest.raises(TimeoutError):
            await robot.call("wifi.info", {}, timeout=0.05)
        m1 = await ctrl(c)
        assert robot._pending == {}
        await reply(c, m1["id"], {})  # late: ignored, no error
    with_robot(tls_files, tmp_path, body)


def test_call_error_reply(tls_files, tmp_path):
    from mova_local.robot import RobotError

    async def body(b, robot, c):
        task = asyncio.create_task(robot.call("wifi.info", {}, timeout=2))
        rid = (await ctrl(c))["id"]
        await c.publish(RECV, dumps({"id": rid, "data": {"id": rid, "error": {"code": -1}}}))
        with pytest.raises(RobotError):
            await task
    with_robot(tls_files, tmp_path, body)


def test_offline_robot_fails_at_once(tmp_path):
    async def go():
        robot = Robot(Broker(DID), Guard(Store(tmp_path)), CFG)
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        with pytest.raises(RobotOffline):
            await robot.call("get_properties", [{"siid": 3, "piid": 1}], timeout=30)
        assert loop.time() - t0 < 0.5 and robot._pending == {}
    run(go())


def test_disconnect_fails_waiting_calls_at_once(tls_files, tmp_path):
    async def body(b, robot, c):
        task = asyncio.create_task(robot.call("get_properties", [{"siid": 3, "piid": 1}], timeout=30))
        await ctrl(c)
        t0 = asyncio.get_running_loop().time()
        c.close()
        with pytest.raises(RobotOffline):
            await task
        assert asyncio.get_running_loop().time() - t0 < 1
    with_robot(tls_files, tmp_path, body)


def test_denied_call_sends_nothing(tls_files, tmp_path):
    async def body(b, robot, c):
        with pytest.raises(Denied):
            await robot.call("miIO.restore", {}, timeout=1, origin=RELAY)
        await c.nothing()
        task = asyncio.create_task(robot.call("wifi.info", {}, timeout=1))  # positive control
        await reply(c, (await ctrl(c))["id"], {"ok": 1})
        assert await task == {"ok": 1}
    with_robot(tls_files, tmp_path, body)


def test_get_properties_in_blocks_of_12_and_cache(tls_files, tmp_path):
    pairs = [(2, 1), (3, 1)] + [(12, n) for n in range(1, 24)] + [(6, 3)]  # 26 pairs -> 12 + 12 + 2
    values = {k: 10 * k[0] + k[1] for k in pairs if k != (12, 5)}
    values[(6, 3)] = "obj-name"

    async def body(b, robot, c):
        task = asyncio.create_task(robot.get_properties(pairs, timeout=2))
        sizes = []
        for _ in range(3):
            cmd = await ctrl(c)
            assert cmd["method"] == "get_properties" and all(p["did"] == DID for p in cmd["params"])
            sizes.append(len(cmd["params"]))
            await reply(c, cmd["id"], items_for(cmd, values))
        items = await task
        assert sizes == [12, 12, 2] and len(items) == 26
        assert robot.cache[(3, 1)] == (31, int(NOW * 1000))
        assert (12, 5) not in robot.cache  # code -1 is not cached
        props = robot.state()["properties"]
        assert props["3.1"] == 31 and "6.3" not in props and (6, 3) in robot.cache
    with_robot(tls_files, tmp_path, body)


def test_properties_changed_updates_cache(tls_files, tmp_path):
    async def body(b, robot, c):
        push = {"id": 101, "did": int(DID), "data": {"id": 101, "method": "properties_changed",
                                                     "params": [{"did": DID, "siid": 3, "piid": 1, "value": 80},
                                                                {"siid": "x", "piid": 1, "value": 1}, "junk"]}}
        await c.publish(STATUS, dumps(push))
        assert robot.cache == {(3, 1): (80, int(NOW * 1000))}
    with_robot(tls_files, tmp_path, body)


def test_core_poll_after_connect_and_dev_start(tls_files, tmp_path):
    from mova_local.robot import CORE, EXTRA

    async def go():
        b = Broker(DID)
        robot = Robot(b, Guard(Store(tmp_path)), CFG_ALL, clock=lambda: NOW, poll_delay=0.3)
        async with running(tls_files, broker=b) as (_, port):
            c = await Client.open(port, ROBOT)
            await c.subscribe(CTRL, RESULT)
            values = {k: 1 for k in CORE}
            values[PROPERTIES["battery_level"]] = 77
            seen = []
            for _ in range(3):  # 27 core properties -> 12 + 12 + 3
                cmd = await ctrl(c)
                seen += [(p["siid"], p["piid"]) for p in cmd["params"]]
                await reply(c, cmd["id"], items_for(cmd, values))
            assert seen == list(CORE)
            cmd = await ctrl(c)  # EXTRAS §4.5: the extras list, read right after the core
            assert [(p["siid"], p["piid"]) for p in cmd["params"]] == list(EXTRA) == \
                [(8, 2), (27, 8), (27, 10), (27, 11), (7, 2), (7, 3), (7, 10), (7, 15)]
            await reply(c, cmd["id"], items_for(cmd, {k: 1 for k in EXTRA}))
            await asyncio.sleep(0.05)
            assert robot.state()["properties"]["3.1"] == 77
            assert all(k in robot.cache for k in EXTRA)
            assert not {f"{s}.{p}" for s, p in EXTRA} & set(robot.state()["properties"])  # not on /api/state
            await answer_entity(c)  # ENTITIES §4.1: the entity block, right after the extras
            await c.publish(PAIR, dumps({"id": 9, "data": {"method": "dev_start", "params": {}}}))
            assert (await c.recv()).topic == RESULT
            assert (await ctrl(c))["params"][0]["siid"] == CORE[0][0]  # read again after dev_start
    run(go())


@pytest.mark.parametrize("discovery_set, entity", [("extras", False), ("all", True)])
def test_voice_language_pairs_on_extras_connect_and_all_safety_poll(
        tls_files, tmp_path, monkeypatch, discovery_set, entity):
    """7.10/7.15 are read at connect for extras (the compat path) and, for all, a provider poll keeps
    them in the timed safety poll instead of being deduped away by entity_pairs()."""
    import dataclasses
    from types import SimpleNamespace
    from mova_local import robot as r

    monkeypatch.setattr(r, "SAFETY_IDLE", 0.2)
    monkeypatch.setattr(r, "SAFETY_BUSY", 0.2)

    async def go():
        b = Broker(DID)
        cfg = dataclasses.replace(CFG, discovery_set=discovery_set)
        robot = Robot(b, Guard(Store(tmp_path)), cfg, clock=lambda: NOW, poll_delay=0.3,
                      providers=(SimpleNamespace(poll=((7, 10), (7, 15))),))
        async with running(tls_files, broker=b) as (_, port):
            c = await Client.open(port, ROBOT)
            await c.subscribe(CTRL, RESULT)
            for block in [r.CORE, r.EXTRA] + ([r.ENTITY] if entity else []):
                seen = []
                while len(seen) < len(block):
                    cmd = await ctrl(c)
                    seen += [(p["siid"], p["piid"]) for p in cmd["params"]]
                    await reply(c, cmd["id"], items_for(cmd, {(3, 2): 1, (4, 7): 0}))
                assert seen == list(block)  # EXTRA carries 7.10/7.15; no duplicate provider pairs
                if block is r.EXTRA:
                    assert {(7, 10), (7, 15)} <= set(seen)
            if not entity:
                await c.nothing(0.5)  # extras: no ENTITY block and no timed poll
                return
            seen, want = [], list(r.CORE) + list(r.ENTITY) + [(7, 10), (7, 15)]
            while len(seen) < len(want):
                cmd = await ctrl(c)
                seen += [(p["siid"], p["piid"]) for p in cmd["params"]]
                await reply(c, cmd["id"], items_for(cmd, {(3, 2): 1, (4, 7): 0}))
            assert seen == want
    run(go())


async def answer_entity(c, values=None):
    """Answer the ENTITY read: blocks of 12, in order, nothing else in between."""
    from mova_local.robot import ENTITY
    seen = []
    while len(seen) < len(ENTITY):
        cmd = await ctrl(c)
        assert cmd["method"] == "get_properties" and len(cmd["params"]) <= 12
        seen += [(p["siid"], p["piid"]) for p in cmd["params"]]
        await reply(c, cmd["id"], items_for(cmd, values or {}))
    assert seen == list(ENTITY)


def test_entity_block_lists_what_the_entities_read():
    from mova_local.robot import CORE, ENTITY, EXTRA
    assert len(ENTITY) == len(set(ENTITY)) and not set(ENTITY) & (set(CORE) | set(EXTRA))
    assert {(4, 1), (4, 6), (4, 17), (4, 18), (4, 26), (4, 40), (4, 41), (4, 45), (4, 50), (4, 52), (4, 53), (4, 58),
            (4, 64), (15, 3), (15, 5), (27, 1), (27, 2), (27, 3), (27, 4), (27, 5), (27, 15), (28, 1), (28, 46),
            (28, 47), (30, 1), (30, 2)} == set(ENTITY)
    assert not any(s == 99 for s, _ in ENTITY)


def test_safety_poll_one_at_a_time(tls_files, tmp_path, monkeypatch):
    from mova_local import robot as r

    async def go():
        b = Broker(DID)
        robot = Robot(b, Guard(Store(tmp_path)), CFG_ALL, clock=lambda: NOW, poll_delay=0)
        monkeypatch.setattr(r, "SAFETY_IDLE", 0.6)  # docked, no task
        monkeypatch.setattr(r, "SAFETY_BUSY", 0.05)
        async with running(tls_files, broker=b) as (_, port):
            c = await Client.open(port, ROBOT)
            await c.subscribe(CTRL, RESULT)
            docked = {(3, 2): 1, (4, 7): 0, (4, 1): 6}
            for block in (r.CORE, r.EXTRA, r.ENTITY):
                seen = []
                while len(seen) < len(block):
                    cmd = await ctrl(c)
                    seen += [(p["siid"], p["piid"]) for p in cmd["params"]]
                    await reply(c, cmd["id"], items_for(cmd, docked))
                assert seen == list(block)
            # a dev_start while nothing is in flight: one full read again, not two
            await c.publish(PAIR, dumps({"id": 9, "data": {"method": "dev_start", "params": {}}}))
            assert (await c.recv()).topic == RESULT
            first = await ctrl(c)
            assert first["params"][0]["siid"] == r.CORE[0][0]
            # while that read is in flight (no reply yet), neither a dev_start nor the timer starts another one
            await c.publish(PAIR, dumps({"id": 10, "data": {"method": "dev_start", "params": {}}}))
            assert (await c.recv()).topic == RESULT
            await c.nothing(0.5)
            await reply(c, first["id"], items_for(first, docked))
            # the dev_start that came in flight is honoured afterwards: a full read (CORE, EXTRA, ENTITY) runs on
            for block in (r.CORE[12:], r.EXTRA, r.ENTITY):
                seen = []
                while len(seen) < len(block):
                    cmd = await ctrl(c)
                    seen += [(p["siid"], p["piid"]) for p in cmd["params"]]
                    await reply(c, cmd["id"], items_for(cmd, docked))
                assert seen == list(block)
            for block in (r.CORE, r.EXTRA, r.ENTITY):  # the requested second full read
                seen = []
                while len(seen) < len(block):
                    cmd = await ctrl(c)
                    seen += [(p["siid"], p["piid"]) for p in cmd["params"]]
                    await reply(c, cmd["id"], items_for(cmd, docked))
            # docked and idle: the safety poll reads CORE + ENTITY after SAFETY_IDLE
            t0 = asyncio.get_running_loop().time()
            seen = []
            while len(seen) < len(r.CORE) + len(r.ENTITY):
                cmd = await ctrl(c)
                seen += [(p["siid"], p["piid"]) for p in cmd["params"]]
                await reply(c, cmd["id"], items_for(cmd, {**docked, (4, 7): 1}))  # a task opens
            assert seen == list(r.CORE) + list(r.ENTITY)
            assert asyncio.get_running_loop().time() - t0 >= 0.5
            t0 = asyncio.get_running_loop().time()
            await ctrl(c)  # task open: the next one comes after SAFETY_BUSY
            assert asyncio.get_running_loop().time() - t0 < 0.45
            c.close()
    run(go())


def test_failed_poll_retries_after_poll_retry_not_the_safety_tick(tls_files, tmp_path, monkeypatch):
    """A read that fails right after a reconnect (the robot answers dev_start at once but get_properties a little
    later) is tried again after POLL_RETRY, not SAFETY_IDLE. Otherwise the cache stays stale and `polled` False
    for the whole idle interval (observed fw 4.3.9: ~5 min after the daily reconnect)."""
    from mova_local import robot as r

    async def go():
        b = Broker(DID)
        robot = Robot(b, Guard(Store(tmp_path)), CFG_ALL, clock=lambda: NOW, poll_delay=0)
        monkeypatch.setattr(r, "SAFETY_IDLE", 30.0)  # must not be reached
        monkeypatch.setattr(r, "SAFETY_BUSY", 30.0)
        monkeypatch.setattr(r, "POLL_RETRY", 0.1)  # the retry the failed read uses
        async with running(tls_files, broker=b) as (_, port):
            c = await Client.open(port, ROBOT)
            await c.subscribe(CTRL, RESULT)
            docked = {(3, 2): 1, (4, 7): 0, (4, 1): 6}
            # first read fails: the robot answers the first CORE block with an error (stands in for the TimeoutError
            # seen live; both land in the same `failed` path, and an error reply avoids the 8 s call timeout here)
            first = await ctrl(c)
            assert first["params"][0]["siid"] == r.CORE[0][0]
            await c.publish(RECV, dumps({"id": first["id"], "data": {"id": first["id"], "error": {"code": -1}}}))
            assert not robot.polled
            t0 = asyncio.get_running_loop().time()
            # the retry comes after POLL_RETRY, well before SAFETY_IDLE; answer it in full this time
            for block in (r.CORE, r.EXTRA, r.ENTITY):
                seen = []
                while len(seen) < len(block):
                    cmd = await ctrl(c)
                    seen += [(p["siid"], p["piid"]) for p in cmd["params"]]
                    await reply(c, cmd["id"], items_for(cmd, docked))
                assert seen == list(block)
            assert asyncio.get_running_loop().time() - t0 < 20  # not the 30 s SAFETY_IDLE
            await asyncio.sleep(0.05)
            assert robot.polled  # the full read completed on the retry
            c.close()
    run(go())


def test_a_failed_poll_that_keeps_failing_backs_off_to_the_safety_tick(tls_files, tmp_path, monkeypatch):
    """A read that keeps failing (an error the robot repeats, a guard denial) is tried again after POLL_RETRY, then
    after twice that, up to the safety tick, not every POLL_RETRY forever."""
    from mova_local import robot as r

    async def go():
        b = Broker(DID)
        robot = Robot(b, Guard(Store(tmp_path)), CFG_ALL, clock=lambda: NOW, poll_delay=0.1)  # the client subscribes first
        monkeypatch.setattr(r, "SAFETY_IDLE", 0.8)
        monkeypatch.setattr(r, "SAFETY_BUSY", 0.8)
        monkeypatch.setattr(r, "POLL_RETRY", 0.2)
        async with running(tls_files, broker=b) as (_, port):
            c = await Client.open(port, ROBOT)
            await c.subscribe(CTRL, RESULT)
            times = []
            for _ in range(5):
                cmd = await ctrl(c)
                times.append(asyncio.get_running_loop().time())
                await c.publish(RECV, dumps({"id": cmd["id"], "data": {"id": cmd["id"], "error": {"code": -1}}}))
            gaps = [t1 - t0 for t0, t1 in zip(times, times[1:])]  # about 0.2, 0.4, 0.8, 0.8
            assert gaps[0] < 0.35 and 0.3 < gaps[1] < 0.6 and gaps[2] > 0.65 and 0.65 < gaps[3] < 1.2, gaps
            assert not robot.polled
            c.close()
    run(go())


def test_each_new_robot_message_type_is_logged_once(caplog):
    import logging
    from mova_local.robot import Robot
    r = Robot.__new__(Robot)
    r._seen_kinds = set()
    r.broker = type("B", (), {"did": "1000000001"})()
    r.last_seen = None
    r._clock = lambda: 0
    r._other = lambda *a: None
    with caplog.at_level(logging.INFO, logger="mova_local.robot"):
        for _ in range(3):
            r._on_publish("/status/1000000001/x/m/eu/", b'{"id":1,"data":{"method":"event_occured","params":{}}}')
    lines = [m for m in caplog.messages if "first robot publish" in m]
    assert len(lines) == 2 and "event_occured" in lines[1] and "data keys ['method', 'params']" in lines[1]


def test_a_property_the_robot_lacks_is_marked_absent_until_a_value_comes(tls_files, tmp_path):
    """entities.absent: an error code or an item left out of the answer marks it; a later value clears the mark."""
    pairs = [(28, 1), (4, 23), (30, 9)]

    async def body(b, robot, c):
        task = asyncio.create_task(robot.get_properties(pairs, timeout=2))
        cmd = await ctrl(c)
        items = [i for i in items_for(cmd, {(4, 23): 0x030000}) if i["piid"] != 9]  # 28.1: code -1; 30.9: left out
        items.append({"did": DID, "siid": [30], "piid": {}, "code": 0, "value": 1})  # robot data: never a crash
        await reply(c, cmd["id"], items)
        await task
        assert entities.absent(robot.cache, (28, 1)) and entities.absent(robot.cache, (30, 9))
        assert not entities.absent(robot.cache, (4, 23)) and (28, 1) not in robot.cache
        task = asyncio.create_task(robot.get_properties([(28, 1)], timeout=2))
        cmd = await ctrl(c)
        await reply(c, cmd["id"], items_for(cmd, {(28, 1): 16}))
        await task
        assert robot.cache[(28, 1)][0] == 16 and not entities.absent(robot.cache, (28, 1))
    with_robot(tls_files, tmp_path, body)


def test_l10_ultra_error_items_without_a_piid_mark_28_1_absent(tls_files, tmp_path):
    """The reply an L10 Ultra (dreame.vacuum.r2257o, fw 4.3.9) gave to this read, items and keys in its order: the
    error items carry no piid, so only "left out of the answer" marks 28.1 and 28.46."""
    async def body(b, robot, c):
        task = asyncio.create_task(robot.get_properties([(28, 1), (4, 23), (28, 46)], timeout=2))
        cmd = await ctrl(c)
        assert [(p["siid"], p["piid"]) for p in cmd["params"]] == [(28, 1), (4, 23), (28, 46)]
        await reply(c, cmd["id"], [{"siid": 28, "did": DID, "code": -1},
                                   {"siid": 4, "did": DID, "piid": 23, "value": 196611, "code": 0},
                                   {"siid": 28, "did": DID, "code": -1}])
        await task
        assert entities.absent(robot.cache, (28, 1)) and entities.absent(robot.cache, (28, 46))
        assert robot.cache[(4, 23)][0] == 196611 and not entities.absent(robot.cache, (4, 23))
        assert (28, 1) not in robot.cache and (28, 46) not in robot.cache
    with_robot(tls_files, tmp_path, body)


def test_changed_is_called_for_new_values_only(tmp_path):
    robot, calls = Robot(Broker(DID), Guard(Store(tmp_path)), CFG), []
    robot.changed = lambda: calls.append(1)
    for value, n in ((1, 1), (1, 1), (2, 2)):
        robot._cache_items([{"siid": 2, "piid": 1, "value": value}], need_code=False)
        assert len(calls) == n
