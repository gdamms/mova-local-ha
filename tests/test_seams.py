"""PHASE2 §E S0: the provider seam (mova_local/provider.py) end to end, with a minimal example provider.

ChildLock below is the reference example for provider authors: copy its shape. Fixtures are built by code.
"""
import asyncio
import contextlib
import dataclasses
import json
from types import SimpleNamespace

import pytest
from conftest import DID, http_request
from test_cloud_api import ROBOT_STATUS, app_ctx, cfg, ctrl, dumps, reply, run
from test_discovery import FakeHA

from mova_local import commands, discovery, httpd, web
from mova_local.discovery import Discovery
from mova_local.provider import Context, RateLimited
from mova_local.store import Store

BASE = f"mova_local/{DID}"
P = "mova_v50"


# ---- the example provider -------------------------------------------------------------------------------------

CHILD_LOCK = (4, 27)  # tables.PROPERTIES["child_lock"]


async def on_child_lock(ctx, payload):
    """HA switch command: b"ON" / b"OFF" -> 4.27 = 1 / 0. Anything else is refused (logged by the seam's caller)."""
    value = {b"ON": 1, b"OFF": 0}.get(payload)
    if value is None or ctx.value(*CHILD_LOCK) is None:
        return  # not our payload, or the robot has no child lock
    await ctx.call("set_properties", [{"siid": CHILD_LOCK[0], "piid": CHILD_LOCK[1], "value": value}])


async def on_beep(ctx, params):
    """vacuum.send_command "child_lock_beep" (no parameters): locate (7/1)."""
    if params:
        return
    await ctx.call("action", {"siid": 7, "aiid": 1, "in": []})


async def on_get(ctx, req, body):
    return 200, {"child_lock": ctx.value(*CHILD_LOCK)}, {}


async def on_post(ctx, req, body):
    if set(body) != {"on"} or type(body["on"]) is not bool:
        return 400, {"ok": False, "error": 'body must be {"on": true|false}'}, {}
    result = await ctx.call("set_properties", [{"siid": CHILD_LOCK[0], "piid": CHILD_LOCK[1], "value": int(body["on"])}])
    return 200, {"ok": True, "result": result}, {}


class ChildLock:
    name = "child_lock"
    poll = (CHILD_LOCK,)
    commands = {"switch/child_lock": on_child_lock}
    send_commands = {"child_lock_beep": on_beep}
    routes = {("GET", "/api/child_lock"): (on_get, "ha"), ("POST", "/api/child_lock"): (on_post, "ha")}

    def configs(self, ctx):
        if ctx.value(*CHILD_LOCK) is not None:  # existence rule: only once the robot answered with a value
            yield "switch", "child_lock", {"name": "Child Lock", "icon": "mdi:lock"}

    def states(self, ctx):
        value = ctx.value(*CHILD_LOCK)
        if type(value) is not int:
            return {}
        return {"child_lock": ("ON" if value else "OFF", {"value": value}, True)}


# ---- harness --------------------------------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(discovery, "TICK", 0.05)
    monkeypatch.setattr(commands, "REFRESH_DELAY", 0.05)


SHADOW = dict(device_name="MOVA V50", discovery_set="all", discovery_shadow=True)


@contextlib.asynccontextmanager
async def seam_ctx(tls_files, tmp_path, providers, polled=True, stored=None, **kw):
    """The real app (robot client c on the real broker and guard), plus a Discovery and a web listener that get the
    providers the way slice W will wire them."""
    ha = FakeHA()
    server = await asyncio.start_server(ha.handle, "127.0.0.1", 0)
    try:
        async with app_ctx(tls_files, tmp_path, **{**SHADOW, **kw}) as (app, c, aport, bport):
            app.robot.providers = tuple(providers)
            app.robot.polled = polled
            if stored is not None:
                app.store.write_atomic(discovery.STORED, json.dumps(stored).encode())
            ctx = Context(app.robot, providers)
            dcfg = dataclasses.replace(cfg(tls_files, **{**SHADOW, **kw}), mqtt_host="127.0.0.1",
                                       mqtt_port=server.sockets[0].getsockname()[1])
            disc = Discovery(dcfg, app.broker, app.robot, app.store, app.extras, None, app.forward, ctx=ctx)
            disc.start()
            wserver = await web.serve("127.0.0.1", 0, app.robot.state, ctx=ctx)
            try:
                yield SimpleNamespace(app=app, c=c, ha=ha, disc=disc, ctx=ctx, web=wserver)
            finally:
                await httpd.stop(wserver)
                await disc.stop()
    finally:
        server.close()
        ha.drop()


async def push(c, *items):
    await c.publish(ROBOT_STATUS, dumps({"id": 1, "data": {"method": "properties_changed", "params": [
        {"did": DID, "siid": s, "piid": p, "value": v} for (s, p), v in items]}}))


async def post(port, path, body):
    status, _, data = await http_request(port, "POST", path, json.dumps(body).encode(),
                                         {"Content-Type": "application/json"}, tls=False)
    return status, json.loads(data)


CONFIG = f"homeassistant/switch/mova_local_{DID}_shadow_child_lock/config"


# ---- discovery ------------------------------------------------------------------------------------------------

def test_switch_config_state_and_command(tls_files, tmp_path):
    async def go():
        async with seam_ctx(tls_files, tmp_path, [ChildLock()]) as s:
            await s.ha.until(lambda: f"{BASE}/availability" in s.ha.retained)
            await asyncio.sleep(0.2)
            assert CONFIG not in s.ha.retained  # existence rule: no value yet, no entity
            await push(s.c, (CHILD_LOCK, 1))
            await s.ha.until(lambda: CONFIG in s.ha.retained)
            assert json.loads(s.ha.retained[CONFIG]) == {
                "name": "Child Lock", "icon": "mdi:lock",
                "unique_id": f"mova_local_{DID}_shadow_child_lock", "default_entity_id": f"switch.{P}_shadow_child_lock",
                "state_topic": f"{BASE}/switch/child_lock/state",
                "json_attributes_topic": f"{BASE}/switch/child_lock/attributes",
                "command_topic": f"{BASE}/switch/child_lock/set",
                "availability": [{"topic": f"{BASE}/availability"}, {"topic": f"{BASE}/avail/child_lock"}],
                "availability_mode": "all",
                "device": json.loads(s.ha.retained[CONFIG])["device"]}
            await s.ha.until(lambda: s.ha.retained.get(f"{BASE}/switch/child_lock/state") == b"ON")
            assert json.loads(s.ha.retained[f"{BASE}/switch/child_lock/attributes"]) == {"value": 1}
            assert s.ha.retained[f"{BASE}/avail/child_lock"] == b"online"
            await push(s.c, (CHILD_LOCK, 0))
            await s.ha.until(lambda: s.ha.retained.get(f"{BASE}/switch/child_lock/state") == b"OFF")  # follows the cache

            await s.ha.until(lambda: any(f"{BASE}/switch/child_lock/set" in [t for t, _ in p.topics] for p in s.ha.subs))
            s.ha.send(f"{BASE}/switch/child_lock/set", b"ON", retain=True)  # retained: stale, ignored
            await s.c.nothing(0.3)
            s.ha.send(f"{BASE}/switch/child_lock/set", b"ON")
            cmd = await ctrl(s.c)
            assert (cmd["method"], cmd["params"]) == ("set_properties", [{"did": DID, "siid": 4, "piid": 27, "value": 1}])
            await reply(s.c, cmd["id"], [{"siid": 4, "piid": 27, "code": 0}])
            cmd = await ctrl(s.c)  # the read-back 2 s later (shortened here): state properties and the written one
            assert cmd["method"] == "get_properties" and {"did": DID, "siid": 4, "piid": 27} in cmd["params"]
            await reply(s.c, cmd["id"], [])
            await s.c.nothing(0.3)  # exactly once
    run(go())


def test_send_command_name_reaches_the_robot(tls_files, tmp_path):
    async def go():
        async with seam_ctx(tls_files, tmp_path, [ChildLock()]) as s:
            topic = f"{BASE}/vacuum/send_command"
            await s.ha.until(lambda: any(topic in [t for t, _ in p.topics] for p in s.ha.subs))
            s.ha.send(topic, b'{"command": "child_lock_beep", "x": 1}')  # its handler refuses parameters
            await s.c.nothing(0.3)
            s.ha.send(topic, b"child_lock_beep")
            cmd = await ctrl(s.c)
            assert (cmd["method"], cmd["params"]) == ("action", {"did": DID, "siid": 7, "aiid": 1, "in": []})
    run(go())


def test_provider_entities_only_in_the_all_set(tls_files, tmp_path):
    async def go():
        async with seam_ctx(tls_files, tmp_path, [ChildLock()], discovery_set="extras") as s:
            await push(s.c, (CHILD_LOCK, 1))
            await s.ha.until(lambda: f"{BASE}/availability" in s.ha.retained)
            await asyncio.sleep(0.3)
            assert not any("child_lock" in t for t in s.ha.retained)
    run(go())


def test_restart_keeps_provider_entities_until_the_first_full_read(tls_files, tmp_path):
    stale = f"homeassistant/sensor/mova_local_{DID}_shadow_gone/config"

    async def go():
        async with seam_ctx(tls_files, tmp_path, [ChildLock()], polled=False, stored=[CONFIG, stale]) as s:
            await s.ha.until(lambda: f"{BASE}/availability" in s.ha.retained)
            await asyncio.sleep(0.3)
            emptied = {p.topic for p in s.ha.pubs if p.retain and not p.payload}
            assert CONFIG not in emptied and stale not in emptied  # nothing cleared before the robot was read
            stored = json.loads((tmp_path / discovery.STORED).read_text())
            assert CONFIG in stored and stale in stored  # still remembered for the later sweep
            await push(s.c, (CHILD_LOCK, 1))
            s.app.robot.polled = True  # the first full read is done
            await s.ha.until(lambda: stale in {p.topic for p in s.ha.pubs if p.retain and not p.payload})
            await s.ha.until(lambda: CONFIG in s.ha.retained)  # sent right after the emptied ones
            assert CONFIG not in {p.topic for p in s.ha.pubs if p.retain and not p.payload}
    run(go())


def test_an_entity_dropped_mid_session_stays_stored_for_the_next_sweep(tls_files, tmp_path):
    prov = Fixed(("sensor", "kept", {"name": "Kept"}), ("sensor", "dropped", {"name": "Dropped"}))
    dropped = f"homeassistant/sensor/mova_local_{DID}_shadow_dropped/config"

    async def go():
        async with seam_ctx(tls_files, tmp_path, [prov]) as s:
            await s.ha.until(lambda: dropped in s.ha.retained)
            prov._configs = prov._configs[:1]
            await asyncio.sleep(0.3)
            assert dropped in json.loads((tmp_path / discovery.STORED).read_text())  # swept at the next start
            assert dropped not in {p.topic for p in s.ha.pubs if not p.payload}  # not deleted within the session
    run(go())


class Fixed:
    """Provider returning fixed configs, for the rejection rules."""

    def __init__(self, *configs, name="fixed"):
        self.name, self._configs = name, configs
        self.poll, self.commands, self.send_commands, self.routes = (), {}, {}, {}

    def configs(self, ctx):
        return self._configs

    def states(self, ctx):
        return {c[1]: ("1", None, True) for c in self._configs}


def _disc(tmp_path, *providers):
    robot = SimpleNamespace(cache={}, firmware=None, on_event=lambda cb: None, polled=True)
    broker = SimpleNamespace(did=DID, robot_online=True)
    d = Discovery(cfg(("c", "k"), **SHADOW), broker, robot, Store(tmp_path), None, ctx=Context(robot, providers))
    d._mode = "shadow"
    return d


@pytest.mark.parametrize("bad", [
    ("sensor", "state", {"name": "x"}),  # a built-in suffix
    ("sensor", "antiscalant", {"name": "x"}),  # an extras suffix
    ("sensor", "shadow_x", {"name": "x"}),
    ("sensor", "Bad", {"name": "x"}), ("sensor", "a/b", {"name": "x"}), ("sensor", "x" * 65, {"name": "x"}),
    ("vacuum", "x", {"name": "x"}), ("light", "x", {"name": "x"}),
    ("sensor", "x", {"state_topic": "evil"}), ("sensor", "x", {"command_topic": "evil"}),
    ("sensor", "x", {"unique_id": "evil"}), ("sensor", "x", {"default_entity_id": "sensor.evil"}),
    ("sensor", "x", {"device": {}}), ("sensor", "x", {"availability": []}), ("sensor", "x", {"~": "evil"}),
    ("sensor", "x", "not a dict"),
])
def test_rejected_configs(tmp_path, bad):
    good = ("sensor", "fine", {"name": "Fine"})
    d = _disc(tmp_path, Fixed(bad, good))
    topics = d.configs(DID)
    assert f"homeassistant/sensor/mova_local_{DID}_shadow_fine/config" in topics  # positive control
    if bad[1] == "state":  # the built-in sensor keeps its own config
        assert topics[f"homeassistant/sensor/mova_local_{DID}_shadow_state/config"]["name"] == "State"
    else:
        assert not any(t.endswith(f"_shadow_{bad[1]}/config") for t in topics)


def test_duplicate_suffix_second_provider_skipped(tmp_path):
    d = _disc(tmp_path, Fixed(("sensor", "dup", {"name": "First"})), Fixed(("switch", "dup", {"name": "Second"}),
                                                                           name="second"))
    topics = d.configs(DID)
    assert topics[f"homeassistant/sensor/mova_local_{DID}_shadow_dup/config"]["name"] == "First"
    assert f"homeassistant/switch/mova_local_{DID}_shadow_dup/config" not in topics


def test_a_raising_provider_does_not_stop_the_others(tmp_path):
    class Broken(Fixed):
        def configs(self, ctx):
            raise KeyError("boom")

        def states(self, ctx):
            raise KeyError("boom")
    d = _disc(tmp_path, Broken(), Fixed(("sensor", "fine", {"name": "Fine"})))
    assert f"homeassistant/sensor/mova_local_{DID}_shadow_fine/config" in d.configs(DID)
    assert d.states(DID)[f"{BASE}/sensor/fine/state"] == b"1"


def test_button_and_camera_topics(tmp_path):
    async def press(ctx, payload):
        pass
    prov = Fixed(("button", "go", {"name": "Go"}), ("camera", "pic", {"name": "Pic"}))
    prov.commands = {"button/go": press}
    d = _disc(tmp_path, prov)
    topics = d.configs(DID)
    button = topics[f"homeassistant/button/mova_local_{DID}_shadow_go/config"]
    assert button["command_topic"] == f"{BASE}/button/go/press" and button["payload_press"] == "press"
    assert "state_topic" not in button and "json_attributes_topic" not in button
    camera = topics[f"homeassistant/camera/mova_local_{DID}_shadow_pic/config"]
    assert camera["topic"] == f"{BASE}/camera/pic/image" and "state_topic" not in camera
    assert f"{BASE}/button/go/press" in d.routes(DID)


@pytest.mark.parametrize("key", ["switch", "switch/", "switch/Bad", "vacuum/x", "switch/a/b"])
def test_bad_command_keys_refused(tmp_path, key):
    prov = Fixed()
    prov.commands = {key: on_child_lock}
    with pytest.raises(ValueError):
        _disc(tmp_path, prov)


# ---- context --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["clean_segment", "request_map", "remote_control_move_step"])
def test_send_command_names_cannot_shadow_built_ins(name):
    prov = Fixed()
    prov.send_commands = {name: on_beep}
    with pytest.raises(ValueError):
        Context(SimpleNamespace(cache={}), [prov])


def test_send_command_names_unique_across_providers():
    a, b = Fixed(), Fixed()
    a.send_commands = b.send_commands = {"x": on_beep}
    with pytest.raises(ValueError):
        Context(SimpleNamespace(cache={}), [a, b])


def test_ctx_call_is_rate_limited_and_guarded(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, bport):
            ctx = Context(app.robot, [])
            params = [{"siid": 4, "piid": 27, "value": 1}]
            task = asyncio.create_task(ctx.call("set_properties", params))
            cmd = await ctrl(c)
            await reply(c, cmd["id"], [{"siid": 4, "piid": 27, "code": 0}])
            assert await task == [{"siid": 4, "piid": 27, "code": 0}]
            with pytest.raises(RateLimited):
                await ctx.call("set_properties", params)  # same key within a second: nothing sent
            await c.nothing(0.02)
            with pytest.raises(Exception) as e:  # the guard still applies (R12)
                await ctx.call("set_properties", [{"siid": 99, "piid": 8, "value": "x"}])
            assert type(e.value).__name__ == "Denied"
            task = asyncio.create_task(ctx.call("get_properties", [{"siid": 4, "piid": 27}]))
            cmd = await ctrl(c)
            while cmd["method"] != "get_properties" or cmd["params"] != [{"did": DID, "siid": 4, "piid": 27}]:
                await reply(c, cmd["id"], [])  # the read-back of the write above
                cmd = await ctrl(c)
            await reply(c, cmd["id"], [{"siid": 4, "piid": 27, "code": 0, "value": 0}])
            await task
            assert ctx.value(*CHILD_LOCK) == 0  # reads update the cache
    run(go())


# ---- robot poll -----------------------------------------------------------------------------------------------

def test_poll_reads_provider_pairs_with_the_entity_block(tls_files, tmp_path):
    from conftest import Client
    from test_cloud_api import CTRL, RESULT

    async def go():
        async with app_ctx(tls_files, tmp_path, robot=False, discovery_set="all") as (app, _, aport, bport):
            class Dup(Fixed):
                poll = ((4, 27), (4, 1), (2, 1))  # 4.1 is in ENTITY and 2.1 in CORE already
            app.robot.providers = (ChildLock(), Dup())
            app.robot._poll_delay = 0.2  # after the SUBSCRIBE below
            assert app.robot.polled is False
            c = await Client.open(bport, f"device_{DID}")
            await c.subscribe(CTRL, RESULT)
            reads = []
            while not app.robot.polled:
                cmd = await ctrl(c)
                reads.append([(i["siid"], i["piid"]) for i in cmd["params"]])
                await reply(c, cmd["id"], [{**i, "code": 0, "value": 0} for i in cmd["params"]])
            flat = [p for r in reads for p in r]
            assert flat.count((4, 27)) == 1 and flat.count((4, 1)) == 1 and flat.count((2, 1)) == 1
    run(go())


# ---- web routes -----------------------------------------------------------------------------------------------

def test_route_reaches_the_robot_without_discovery_and_refuses_lan_peers(tls_files, tmp_path, monkeypatch):
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, bport):
            ctx = Context(app.robot, [ChildLock()])  # no Discovery: mqtt_host is empty
            server = await web.serve("127.0.0.1", 0, app.robot.state, ctx=ctx)
            port = server.sockets[0].getsockname()[1]
            try:
                task = asyncio.create_task(post(port, "/api/child_lock", {"on": True}))
                cmd = await ctrl(c)
                assert cmd["params"] == [{"did": DID, "siid": 4, "piid": 27, "value": 1}]
                await reply(c, cmd["id"], [{"siid": 4, "piid": 27, "code": 0}])
                assert await task == (200, {"ok": True, "result": [{"siid": 4, "piid": 27, "code": 0}]})
                cmd = await ctrl(c)  # the read-back after the write, written property included
                assert cmd["method"] == "get_properties" and {"did": DID, "siid": 4, "piid": 27} in cmd["params"]
                await reply(c, cmd["id"], [])
                assert (await post(port, "/api/child_lock", {"on": 1}))[0] == 400
                monkeypatch.setattr(web, "EXTRAS_PEERS", {"172.30.32.1"})  # the test client is now a LAN peer
                status, body = await post(port, "/api/child_lock", {"on": False})
                assert status == 403 and body["ok"] is False
                await c.nothing(0.2)
            finally:
                await httpd.stop(server)
    run(go())


def test_mqtt_provider_command_retries_once_after_a_rate_limit(monkeypatch):
    from mova_local import discovery
    monkeypatch.setattr(discovery, "RETRY_AFTER", 0)
    calls = []

    async def handler(ctx, payload):
        calls.append(payload)
        if len(calls) == 1:
            raise RateLimited("x")
    fake = SimpleNamespace(ctx=None)
    asyncio.run(discovery.Discovery._provider_command(fake, "switch/x", handler, b"OFF"))
    assert calls == [b"OFF", b"OFF"]  # the quick second write still reaches the robot

    calls.clear()

    async def always(ctx, payload):
        calls.append(payload)
        raise RateLimited("x")
    asyncio.run(discovery.Discovery._provider_command(fake, "switch/x", always, b"OFF"))
    assert calls == [b"OFF", b"OFF"]  # one retry only, then logged


def test_attributes_go_out_before_their_state(tmp_path):
    """#12: HA applies a state with the attributes it has; the new ones must already be there."""
    d = _disc(tmp_path, Fixed(("sensor", "fine", {"name": "Fine"})))
    d.robot.cache.update({(4, 4): (2, 0), (4, 23): (0, 0), (2, 1): (13, 0), (3, 1): (80, 0)})
    topics = list(d.states(DID))
    pairs = [(t, t[:-len("attributes")] + "state") for t in topics if t.endswith("/attributes")]
    assert any(state in topics for _, state in pairs)  # the check below is not empty
    for attributes, state in pairs:
        if state in topics:
            assert topics.index(attributes) < topics.index(state), state
