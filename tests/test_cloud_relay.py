"""The relay to the vendor's cloud: what leaves, what never does, and to whom."""
import asyncio
import json
import ssl
import subprocess
from types import SimpleNamespace

import pytest
from conftest import DID, MODEL, UID

from mova_local import cloud_relay
from mova_local import mqtt_codec as m
from mova_local.cloud_relay import CloudRelay, allowed, asked, of_maps, outward, parse, put
from mova_local.guard import INTERNAL, Denied, Guard
from mova_local.store import Store

STATUS, PAIR = f"/status/{DID}/{UID}/{MODEL}/eu/", f"/pair/{DID}/{UID}/{MODEL}/"
HOST = "10000.mt.eu.cloud.test"


def msg(method, params, n=5):
    return json.dumps({"id": n, "did": int(DID), "data": {"id": n, "method": method, "params": params}}).encode()


def prop(siid, piid, value=1):
    return {"did": DID, "siid": siid, "piid": piid, "value": value}


START = msg("dev_start", {"ver": "4.3.9"})


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 15))


def test_what_may_leave():
    ok = msg("properties_changed", [prop(2, 1), prop(3, 1, 64)])
    assert json.loads(outward(STATUS, ok, DID)) == json.loads(ok)
    mixed = json.loads(outward(STATUS, msg("properties_changed", [prop(6, 1, "map"), prop(3, 1), prop(10001, 1), prop(10001, 1003), prop(10001, 1102)]), DID))
    assert [p["siid"] for p in mixed["data"]["params"]] == [3, 10001] and mixed["data"]["params"][1]["piid"] == 1
    assert outward(PAIR, START, DID) == START and outward(f"/w/{DID}/", b"x", DID) == b"x"
    for topic, payload in ((STATUS, msg("properties_changed", [prop(6, 1)])), (STATUS, msg("event_occured", {"siid": 4})),
                           (STATUS, msg("_sync.update_vacuum_mapinfo", {})), (STATUS, b"{"), (STATUS, b"[1]"),
                           (f"/query/{DID}/u/m/eu/", msg("oss_upload_url", {})), (f"/recv/{DID}/u/m/eu/", ok),
                           (PAIR, msg("other", {})), (STATUS.replace(DID, "42"), ok)):
        assert outward(topic, payload, DID) is None


def test_asked_holds_no_value():
    order = json.dumps({"id": 1, "method": "action", "params": {"did": DID, "siid": 2, "aiid": 1, "in": [{"value": "secret"}]}})
    assert asked(f"/ctrl/{DID}/", order.encode()) == "ctrl action 2/1"
    assert asked(f"/ctrl/{DID}/", b'{"id":1,"method":"get_properties","params":[{"siid":3,"piid":1}]}') == "ctrl get_properties 3/1"
    assert asked(f"/result/{DID}/", b'{"id":1}') == "result answer"
    assert asked(f"/ctrl/{DID}/", b'{"method":"a b"}') == asked(f"/ctrl/{DID}/", b"\xff") == "ctrl ?"


def order(method, params, n=7):
    return json.dumps({"id": n, "method": method, "params": params}).encode()


def act(siid, aiid, *given):
    return {"siid": siid, "aiid": aiid, "in": [{"piid": p, "value": v} for p, v in given]}


def test_closed_list():
    def ok(method, params):
        got = parse(order(method, params))
        return got is not None and allowed(*got[1:])
    for good in (act(2, 1), act(2, 2), act(3, 1), act(4, 1, (1, 18), (10, "{}")), act(4, 2), act(4, 4, (10, "2,1")), act(4, 4, (10, "5,1")),
                 act(7, 1), act(15, 1)):
        assert ok("action", good), good
    assert ok("set_properties", [prop(4, 4, 2)]) and ok("set_properties", [prop(28, 1, 9), prop(7, 1, 40)])
    for bad in (act(4, 1, (1, 21)), act(4, 1, (1, 23)), act(4, 1, (1, 28)), act(4, 1, (1, "18")), act(4, 1, (1, 18), (1, 21)), act(4, 1),
                act(4, 4, (10, "9,1")), act(4, 4, (10, "2,1;x")), act(4, 4), act(4, 6, (10, "{}")), act(4, 8, (10, "{}")), act(6, 1), act(6, 2, (4, "{}")),
                act(6, 3), act(14, 1, (5, "k")), act(99, 1), act(10001, 1), act(10001, 4), act(10001, 7), act(77, 1)):
        assert not ok("action", bad), bad
    for siid, piid in ((7, 4), (8, 1), (6, 7), (6, 10), (14, 4), (99, 11), (10001, 1), (28, 13), (28, 35), (28, 79), (4, 15), (4, 24), (77, 1)):
        assert not ok("set_properties", [prop(siid, piid)]) and not ok("set_properties", [prop(4, 4), prop(siid, piid)])
    for method in ("miIO.ota", "ota", "_otc.upgrade", "miIO.restore", "vendor_lic", "miIO.config_tz", "get_file_data", "x"):
        assert parse(order(method, {"url": "http://x"})) is None and parse(order(method, [prop(4, 4)])) is None
    for raw in (b"[1]", b"\xff", b"{}", order("action", {}, "7"), order("action", []), order("get_properties", []), order("set_properties", [{"siid": 4, "piid": 4}])):
        assert parse(raw) is None
    assert parse(order("action", {**act(2, 1), "url": "x"}))[2] == act(2, 1)


def test_password_is_not_shown():
    packets, _ = m.parse(m.build_connect("device_1", "1", "hidden-word"))
    assert packets[0].password.reveal() == b"hidden-word" and "hidden" not in repr(packets[0])


@pytest.fixture(scope="module")
def cert(tmp_path_factory):
    d = tmp_path_factory.mktemp("cloud")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                    "-keyout", d / "k.pem", "-out", d / "c.pem", "-days", "1", "-subj", "/CN=x",
                    "-addext", f"subjectAltName=DNS:{HOST}"], check=True, capture_output=True)
    return d / "c.pem", d / "k.pem"


class Cloud:
    def __init__(self, cert, code=0):
        self.cert, self.code, self.got, self.raw, self.logins, self.writer, self.closed = cert, code, [], b"", 0, None, 0

    async def __aenter__(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*self.cert)
        self.server = await asyncio.start_server(self.serve, "127.0.0.1", 0, ssl=ctx)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_):
        self.server.close()

    async def serve(self, r, w):
        self.writer, buf = w, b""
        try:
            while data := await r.read(65536):
                self.raw += data
                packets, buf = m.parse(buf + data)
                for p in packets:
                    self.got.append(p)
                    if isinstance(p, m.Connect):
                        self.logins += 1
                        w.write(m.build_connack(self.code))
                    elif isinstance(p, m.Subscribe):
                        w.write(m.build_suback(p.packet_id, [1] * len(p.topics)))
                    elif isinstance(p, m.Publish) and p.qos:
                        w.write(m.build_puback(p.packet_id))
        except OSError:
            pass
        self.closed += 1
        w.close()

    def published(self):
        return [(p.topic.split("/")[1], p.payload) for p in self.got if isinstance(p, m.Publish)]


class Local:
    """Our broker, as the relay sees it."""

    def __init__(self):
        self.did, self.robot_online, self.sent = DID, True, []

    def on_robot_login(self, cb):
        self.login = cb

    def on_robot_publish(self, cb):
        self.publish = cb

    def on_robot_state(self, cb):
        self.state = cb

    def send_to_robot(self, *a):
        self.sent.append(a)


class FakeRobot:
    def __init__(self):
        self.cache, self.calls, self.reads, self.fail = {(3, 1): (64, 0), (6, 1): ("map", 0)}, [], [], None
        self.maps = None

    def changed(self):
        pass

    async def call(self, method, params, timeout=8, origin=None):
        self.calls.append((method, params, origin))
        if self.fail:
            raise self.fail
        return {"code": 0, "out": []} if method == "action" else [{"siid": p["siid"], "piid": p["piid"], "code": 0} for p in params]

    async def get_properties(self, pairs, timeout=8, origin=None):
        if pairs == [(6, 8)]:  # the list of maps, read at each connection
            if self.maps:
                self.cache[6, 8] = (self.maps, 0)
            return
        self.reads.append(list(pairs))
        for q in pairs:
            self.cache[q] = (5, 0) if q != (4, 99) else self.cache.pop(q, (0, 0))
        self.cache.pop((4, 99), None)


def build(tmp_path, cloud, cert, monkeypatch, host=HOST):
    def trust():
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_verify_locations(cert[0])
        return ctx
    store = Store(tmp_path)
    local = Local()
    robot = FakeRobot()
    relay = CloudRelay(local, robot, store, host, cloud.port, ((3, 1), (6, 1), (2, 1)))
    relay._tls = trust
    relay._waits = (0.05,)

    async def addresses():
        return ["127.0.0.1"]
    relay._addresses = addresses
    return relay, local


async def until(f):
    while not f():
        await asyncio.sleep(0.01)


def robot_connects(local):
    local.login(DID, m.Secret(b"hidden-word"))
    local.state(True)
    local.publish(PAIR, START)
    local.publish(STATUS, msg("properties_changed", [prop(2, 1)]))


def link(relay):
    return relay.states(None)["cloud_relay"][1]["link"]


def test_off_by_default_then_on_and_off(tmp_path, cert, monkeypatch):
    async def go():
        async with Cloud(cert) as cloud:
            relay, local = build(tmp_path, cloud, cert, monkeypatch)
            robot_connects(local)
            await asyncio.sleep(0.1)
            assert cloud.raw == b"" and link(relay) == "off" and relay.states(None)["cloud_relay"][0] == "OFF"

            await relay._set(None, b"ON")
            await until(lambda: len(cloud.published()) >= 2)
            hello, sub = cloud.got[0], cloud.got[1]
            assert (hello.client_id, hello.username, hello.password.reveal()) == (f"device_{DID}", DID, b"hidden-word")
            assert [t for t, _ in sub.topics] == [f"/ctrl/{DID}/", f"/result/{DID}/"]
            first, snap = cloud.published()
            assert first == ("pair", START)
            assert json.loads(snap[1])["data"]["params"] == [prop(3, 1, 64)]

            for t, p in ((STATUS, msg("event_occured", {})), (f"/recv/{DID}/u/m/eu/", b"{}"), (STATUS, msg("properties_changed", [prop(6, 10)])),
                         (STATUS, msg("properties_changed", [prop(3, 1, 65)]))):
                local.publish(t, p)
            await until(lambda: len(cloud.published()) >= 3)
            await asyncio.sleep(0.05)
            assert len(cloud.published()) == 3 and b'"value": 65' in cloud.published()[2][1].replace(b'":65', b'": 65')

            cloud.writer.write(m.build_publish(f"/ctrl/{DID}/", b'{"id":1,"method":"action","params":{"siid":2,"aiid":1}}', 1, 9))
            await until(lambda: relay.asked)
            assert relay.asked == {"ctrl action 2/1": 1} and local.sent == []
            await until(lambda: m.Ack(m.PUBACK, 9) in cloud.got)
            await until(lambda: len(cloud.published()) >= 4)
            assert cloud.got[-1].topic == f"/recv/{DID}/{UID}/{MODEL}/eu/" and local.sent == []

            assert json.loads((tmp_path / cloud_relay.FILE).read_bytes()) == {"on": True}
            await relay._set(None, b"OFF")
            await until(lambda: cloud.closed == 1)
            assert link(relay) == "off"
            local.publish(STATUS, msg("properties_changed", [prop(3, 1, 66)]))
            await asyncio.sleep(0.1)
            assert cloud.logins == 1
    run(go())


def test_orders_and_questions(tmp_path, cert, monkeypatch):
    async def go():
        monkeypatch.setattr(cloud_relay, "READ_BACK", 0)
        async with Cloud(cert) as cloud:
            relay, local = build(tmp_path, cloud, cert, monkeypatch)
            robot, n = relay.robot, 0
            robot_connects(local)
            await relay._set(None, b"ON")
            await until(lambda: len(cloud.published()) >= 2)

            async def tell(method, params, rid, retain=False):
                cloud.writer.write(m.build_publish(f"/ctrl/{DID}/", order(method, params, rid), 0, retain=retain))
                before = len(cloud.published())
                try:
                    async with asyncio.timeout(0.4):
                        await until(lambda: len(cloud.published()) > before)
                except TimeoutError:
                    return None
                return json.loads(cloud.published()[-1][1])["data"]
            got = await tell("action", act(2, 1), 11)
            assert got == {"id": 11, "result": {"code": 0, "out": []}} and robot.calls == [("action", act(2, 1), "relay")]
            assert await tell("action", act(2, 1), 11) is None and len(robot.calls) == 1  # the same message again
            assert await tell("action", act(2, 1), 12, retain=True) is None and len(robot.calls) == 1
            got = await tell("set_properties", [prop(4, 4, 2)], 13)
            assert got["result"][0]["code"] == 0 and robot.calls[-1][1] == [{"siid": 4, "piid": 4, "value": 2}]
            await until(lambda: robot.reads == [[(4, 4)]])
            for bad in (("action", act(6, 2, (4, "{}"))), ("set_properties", [prop(7, 4)])):
                n += 1
                got = await tell(*bad, 20 + n)
                assert json.dumps(got).count("-4003") == 1 and len(robot.calls) == 2
            assert await tell("miIO.ota", {"url": "x"}, 30) is None and len(robot.calls) == 2

            got = await tell("get_properties", [prop(3, 1), prop(6, 1), prop(27, 9), prop(6, 10), prop(4, 99)], 31)
            assert [i.get("value", i["code"]) for i in got["result"]] == [64, -4001, 5, -4001, -4001]
            assert robot.reads[-1] == [(27, 9), (4, 99)]

            robot.fail = cloud_relay.RobotOffline("x")
            assert (await tell("action", act(2, 2), 32))["result"]["code"] == cloud_relay.NO_ORDER
            robot.fail = None
            monkeypatch.setattr(cloud_relay, "ORDER_MAX", 0)
            calls = len(robot.calls)
            assert (await tell("action", act(2, 2), 33))["result"]["code"] == cloud_relay.NO_ORDER and len(robot.calls) == calls
            attrs = relay.states(None)["cloud_relay"][1]
            assert attrs["done"] == 2 and attrs["refused"] == 4 and link(relay) == "connected"
            await relay.stop()
    run(go())


def test_which_messages_speak_of_maps():
    push = msg("properties_changed", [prop(6, 1, "frame"), prop(3, 1), prop(6, 10, "x"), prop(10001, 1)])
    assert [(p["siid"], p["piid"]) for p in json.loads(of_maps(STATUS, push, DID))["data"]["params"]] == [(6, 1)]
    clean = msg("event_occured", {"siid": 4, "eiid": 1, "arguments": [{"piid": 1, "value": 3}]})
    assert of_maps(STATUS, clean, DID) == clean
    for payload in (msg("event_occured", {"siid": 4, "arguments": [{"piid": 1, "value": "/data/x.jpg"}]}), msg("event_occured", {"siid": 10001}),
                    msg("properties_changed", [prop(3, 1)]), msg("_otc.info", {}), b"{"):
        assert of_maps(STATUS, payload, DID) is None
    assert of_maps(f"/query/{DID}/u/m/eu/", push, DID) is None


def test_files_only_go_to_the_vendor_store():
    for url in ("https://evil.test/x", "https://x.aliyuncs.com.evil.test/x", "file:///etc/passwd", "http://127.0.0.1/x", "https://a@x.aliyuncs.com/x",
                "https://x.aliyuncs.com:8443/x", "https://aliyuncs.com/x", ""):
        with pytest.raises(ValueError):
            put(url, b"map")


def test_maps_are_copied_then_announced(tmp_path, cert, monkeypatch):
    async def go():
        async with Cloud(cert) as cloud:
            relay, local = build(tmp_path, cloud, cert, monkeypatch)
            puts, there = [], "ali_dreame/VA1/x/9"

            def store(url, body):
                puts.append((url, body))
                return 200
            relay._put = store
            relay.robot.maps = json.dumps({"object_name": f"ali_dreame//{DID}/9", "from": "read"})
            file = relay.store.resolve_upload(f"ali_dreame//{DID}/9")
            file.parent.mkdir(parents=True)
            file.write_bytes(b'{"mapstr":[]}')
            (file.parent / "9.part").write_bytes(b"x")

            async def answer_address():
                await until(lambda: any(k == "query" for k, _ in cloud.published()))
                q = json.loads([p for k, p in cloud.published() if k == "query"][-1])
                assert q["data"]["method"] == "_sync.gen_tmp_presigned_url" and q["data"]["params"] == {"indexes": [9]}
                await asyncio.sleep(0.05)
                assert not any(b"object_name" in p for _, p in cloud.published())  # the announcement waits for the file
                cloud.writer.write(m.build_publish(f"/result/{DID}/", json.dumps(
                    {"id": q["id"], "result": {"urls": [{"url": "https://b.aliyuncs.com/o?Signature=s", "obj_name": there, "index": 9}]}}).encode(), 0))
            robot_connects(local)
            await relay._set(None, b"ON")
            await until(lambda: link(relay) == "connected")
            here = f"ali_dreame//{DID}/9"
            local.publish(STATUS, msg("properties_changed", [prop(6, 8, json.dumps({"object_name": here, "other": here + "1"}))]))
            await answer_address()
            await until(lambda: any(b"object_name" in p for _, p in cloud.published()))
            assert puts == [("https://b.aliyuncs.com/o?Signature=s", b'{"mapstr":[]}')]
            await until(lambda: sum(b"object_name" in p for _, p in cloud.published()) == 2)
            read, said = (json.loads(json.loads(p)["data"]["params"][0]["value"]) for _, p in cloud.published() if b"object_name" in p)
            assert read == {"object_name": there, "from": "read"}
            assert said == {"object_name": there, "other": here + "1"}
            n = len(cloud.published())
            relay.on_stored("/iot/tmp/000000/", here, file)  # the same file again
            relay.on_stored("/upload/", "camera/1", file.with_name("1"))
            relay.on_stored("/device-log/pack/000000/", here, file)
            await asyncio.sleep(0.1)
            assert len(puts) == 1 and len(cloud.published()) == n and relay.states(None)["cloud_relay"][1]["maps"] == 1
            await relay.stop()
    run(go())


def test_live_video_orders():
    def ok(aiid, piid, body):
        got = parse(order("action", act(10001, aiid, (piid, body if isinstance(body, str) else json.dumps(body)))))
        return allowed(*got[1:])
    for good in ((1, 1, {"operType": "monitor", "operation": "start", "session": "a"}), (1, 1, {"operType": "intercom"}), (1, 6, {"operType": "keep_alive"}),
                 (2, 2, {"operation": "start"}), (3, 9, {"value": "60"}), (4, 1100, {"session": "a"}), (4, 1102, {"oldcode": "x", "session": "a"})):
        assert ok(*good), good
    for bad in ((1, 4, {"operType": "aiReport"}), (1, 5, {"operType": "takephoto"}), (1, 1, {"operType": "aiReport"}), (1, 1, {}), (1, 1, "x"), (1, 1, "[]"),
                (4, 1101, {"newcode": "x"}), (4, 1103, {"session": "a"}), (4, 1104, {"value": 1}), (5, 1151, {}), (7, 11, {}), (9, 1, {})):
        assert not ok(*bad), bad


def test_the_pin_passes_the_real_guard(tmp_path):
    guard, body = Guard(Store(tmp_path)), json.dumps({"oldcode": "ab", "lazymode": 0, "session": "a1"})
    assert guard.check("action", act(10001, 4, (1102, body)), INTERNAL) and guard.check("action", act(10001, 4, (1100, '{"session":"a1"}')), INTERNAL)
    with pytest.raises(Denied):
        guard.check("action", act(10001, 4, (1101, '{"oldcode":"a","newcode":"b","session":"a1"}')), INTERNAL)


def test_connected_before_the_robot_has_spoken(tmp_path, cert, monkeypatch):
    async def go():
        async with Cloud(cert) as cloud:
            relay, local = build(tmp_path, cloud, cert, monkeypatch)
            file = relay.store.resolve_upload(f"ali_dreame//{DID}/9")
            file.parent.mkdir(parents=True)
            file.write_bytes(b"{}")
            local.login(DID, m.Secret(b"hidden-word"))
            local.state(True)
            await relay._set(None, b"ON")
            await until(lambda: link(relay) == "connected")
            await asyncio.sleep(0.05)
            assert cloud.published() == []
            local.publish(STATUS, msg("properties_changed", [prop(2, 1)]))
            await until(lambda: {"status", "query"} <= {k for k, _ in cloud.published()})
            await relay.stop()
    run(go())


def test_robot_offline_closes_the_link_and_back(tmp_path, cert, monkeypatch):
    async def go():
        async with Cloud(cert) as cloud:
            relay, local = build(tmp_path, cloud, cert, monkeypatch)
            robot_connects(local)
            await relay._set(None, b"ON")
            await until(lambda: link(relay) == "connected")
            local.robot_online = False
            local.state(False)
            await until(lambda: cloud.closed == 1)
            assert link(relay) == "waiting"
            local.robot_online = True
            robot_connects(local)
            local.state(True)  # a takeover: online twice in a row
            await until(lambda: link(relay) == "connected")
            await relay.stop()
    run(go())


def test_wrong_name_gets_no_password(tmp_path, cert, monkeypatch):
    async def go():
        async with Cloud(cert) as cloud:
            relay, local = build(tmp_path, cloud, cert, monkeypatch, host="other.cloud.test")
            robot_connects(local)
            await relay._set(None, b"ON")
            await until(lambda: link(relay) == "unsafe")
            assert cloud.raw == b"" and cloud.logins == 0
            await relay.stop()
    run(go())


def test_refused_does_not_insist(tmp_path, cert, monkeypatch):
    async def go():
        async with Cloud(cert, code=5) as cloud:
            relay, local = build(tmp_path, cloud, cert, monkeypatch)
            robot_connects(local)
            await relay._set(None, b"ON")
            await until(lambda: link(relay) == "refused")
            await asyncio.sleep(0.3)
            assert cloud.logins == 1
    run(go())


def test_sessions_closed_at_once_end_as_refused(tmp_path, cert, monkeypatch):
    async def go():
        async with Cloud(cert) as cloud:
            relay, local = build(tmp_path, cloud, cert, monkeypatch)
            robot_connects(local)
            await relay._set(None, b"ON")
            for n in range(cloud_relay.SHORT_MAX):
                await until(lambda: cloud.logins == n + 1 and link(relay) == "connected")
                cloud.writer.close()
                await until(lambda: link(relay) != "connected")
            await until(lambda: link(relay) == "refused")
            await asyncio.sleep(0.2)
            assert cloud.logins == cloud_relay.SHORT_MAX
    run(go())


def test_our_own_public_chain_is_not_the_cloud():
    """The vendor root alone is not enough: the name is checked too."""
    ctx = cloud_relay.tls()
    assert ctx.check_hostname and ctx.verify_mode == ssl.CERT_REQUIRED
