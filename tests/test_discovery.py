"""Slice 10: HA MQTT discovery, extras only (RULES §3, R7, R12), against a small fake HA broker."""
import asyncio
import contextlib
import json
import logging

import pytest
from conftest import DID, MODEL, UID, Client
from test_cloud_api import CTRL, RESULT, ROBOT_STATUS, app_ctx, ctrl, dumps, reply, run

from mova_local import discovery
from mova_local import mqtt_codec as m

BASE = f"mova_local/{DID}"
SENSOR_CFG = f"homeassistant/sensor/mova_local_{DID}_antiscalant/config"
BUTTON_CFG = f"homeassistant/button/mova_local_{DID}_reset_antiscalant/config"
PRESS = f"{BASE}/button/reset_antiscalant/press"
NEW_BUTTONS = ("voice_test_sound", "find_pet", "mop_again_dirty_areas", "cancel_mop_again", "skip_current_area")
NEW_SENSORS = ("schedules", "extra_zone_status", "second_clean_status")


def all_configs(did=DID):
    """The antiscalant pair plus the EXTRAS §4 buttons and sensors."""
    return ({f"homeassistant/sensor/mova_local_{did}_antiscalant/config",
             f"homeassistant/button/mova_local_{did}_reset_antiscalant/config"}
            | {f"homeassistant/button/mova_local_{did}_{s}/config" for s in NEW_BUTTONS}
            | {f"homeassistant/sensor/mova_local_{did}_{s}/config" for s in NEW_SENSORS})


ALL_CFG = all_configs()
PRESSES = (PRESS, *(f"{BASE}/button/{s}/press" for s in NEW_BUTTONS))
SECRET = "mqtt-pw-placeholder"


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(discovery, "TICK", 0.05)


class FakeHA:
    """Records CONNECTs, PUBLISHes and SUBSCRIBEs; keeps a retained store like a real broker."""

    def __init__(self):
        self.connects, self.pubs, self.subs, self.writers = [], [], [], []
        self.retained = {}

    async def handle(self, r, w):
        self.writers.append(w)
        buf = b""
        try:
            while data := await r.read(65536):
                pkts, buf = m.parse(buf + data)
                for p in pkts:
                    if isinstance(p, m.Connect):
                        self.connects.append(p)
                        w.write(m.build_connack(0))
                    elif isinstance(p, m.Publish):
                        self.pubs.append(p)
                        if p.retain:
                            if p.payload:
                                self.retained[p.topic] = p.payload
                            else:
                                self.retained.pop(p.topic, None)
                    elif isinstance(p, m.Subscribe):
                        self.subs.append(p)
                        w.write(m.build_suback(p.packet_id, [q for _, q in p.topics]))
                    elif isinstance(p, m.Simple) and p.kind == m.PINGREQ:
                        w.write(m.build_pingresp())
        except (ConnectionError, m.ProtocolError):
            pass
        finally:
            w.close()

    def send(self, topic, payload, retain=False):
        for w in self.writers:
            if not w.is_closing():
                w.write(m.build_publish(topic, payload, 0, None, retain))

    def drop(self):
        for w in self.writers:
            w.close()

    async def until(self, cond, timeout=3.0):
        async with asyncio.timeout(timeout):
            while not cond():
                await asyncio.sleep(0.02)


@contextlib.asynccontextmanager
async def ha_ctx(tls_files, tmp_path, robot=True, **kw):
    ha = FakeHA()
    server = await asyncio.start_server(ha.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        async with app_ctx(tls_files, tmp_path, robot=robot, mqtt_host="127.0.0.1", mqtt_port=port,
                           mqtt_username="ha-user", mqtt_password=SECRET, **kw) as ctx:
            yield ha, ctx
    finally:
        server.close()
        ha.drop()


def config_topics(ha):
    return {t for t in ha.retained if t.endswith("/config")}


def test_extras_published_with_the_real_did(tls_files, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)

    async def go():
        async with ha_ctx(tls_files, tmp_path) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: ha.retained.get(f"{BASE}/availability") == b"online")
            [conn] = ha.connects
            assert (conn.client_id, conn.username, conn.has_password) == (f"mova_local_{DID}", "ha-user", True)
            assert (conn.will_topic, conn.will_message, conn.will_retain) == (f"{BASE}/availability", b"offline", True)
            # exactly the extras entities, nothing else (no self-test or factory-test entity, R12)
            assert config_topics(ha) == ALL_CFG
            sensor, button = json.loads(ha.retained[SENSOR_CFG]), json.loads(ha.retained[BUTTON_CFG])
            assert sensor["unique_id"] == f"mova_local_{DID}_antiscalant"
            assert sensor["state_topic"] == f"{BASE}/sensor/antiscalant/state" and sensor["unit_of_measurement"] == "%"
            assert button["unique_id"] == f"mova_local_{DID}_reset_antiscalant"
            assert (button["command_topic"], button["payload_press"]) == (PRESS, "press")
            for cfg in (sensor, button):
                assert cfg["availability_topic"] == f"{BASE}/availability"
                assert cfg["device"]["identifiers"] == [f"mova_local_{DID}"] and cfg["device"]["model"] == MODEL
            assert all(p.retain for p in ha.pubs)
            assert [s.topics for s in ha.subs] == [tuple((t, 0) for t in PRESSES)]
            assert not any("unknown" in p.topic or b"unknown" in p.payload for p in ha.pubs)

            # sensor state from a robot push (31.2)
            await c.publish(ROBOT_STATUS, dumps({"id": 1, "data": {"method": "properties_changed",
                                                                   "params": [{"did": DID, "siid": 31, "piid": 2, "value": 73}]}}))
            await ha.until(lambda: ha.retained.get(f"{BASE}/sensor/antiscalant/state") == b"73")
            # firmware from dev_start lands in the device block
            await c.publish(f"/pair/{DID}/{UID}/{MODEL}/", dumps({"id": 2, "data": {"method": "dev_start", "params": {"ver": "4.3.9_9"}}}))
            await ha.until(lambda: json.loads(ha.retained[SENSOR_CFG])["device"].get("sw_version") == "4.3.9_9")
            assert config_topics(ha) == ALL_CFG
            # robot leaves: availability follows
            c.close()
            await ha.until(lambda: ha.retained.get(f"{BASE}/availability") == b"offline")
        assert SECRET not in caplog.text
    run(go())


def test_press_resets_through_the_guard(tls_files, tmp_path):
    async def go():
        async with ha_ctx(tls_files, tmp_path) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: ha.subs)
            checks = []
            real = app.robot.guard.check
            app.robot.guard.check = lambda method, params, origin: checks.append((method, origin)) or real(method, params, origin)
            ha.send(PRESS, b"press", retain=True)  # a stale retained press: ignored
            ha.send(PRESS, b"other")
            await c.nothing(0.3)
            ha.send(PRESS, b"press")
            cmd = await ctrl(c)
            assert cmd["method"] == "action" and cmd["params"] == {"did": DID, "siid": 31, "aiid": 1, "in": []}
            assert checks == [("action", "internal")]
            await reply(c, cmd["id"], {"code": 0, "out": []})
            cmd = await ctrl(c)  # the sensor is read back at once
            assert cmd["method"] == "get_properties" and [(p["siid"], p["piid"]) for p in cmd["params"]] == [(31, 1), (31, 2)]
            await reply(c, cmd["id"], [{"did": DID, "siid": 31, "piid": 2, "value": 100, "code": 0}])
            await ha.until(lambda: ha.retained.get(f"{BASE}/sensor/antiscalant/state") == b"100")
    run(go())


def test_nothing_published_until_the_did_is_known(tls_files, tmp_path):
    async def go():
        async with ha_ctx(tls_files, tmp_path, robot=False, device_id="") as (ha, (app, c, aport, bport)):
            await asyncio.sleep(0.3)
            assert ha.connects == [] and ha.pubs == []
            robot = await Client.open(bport, f"device_{DID}")  # learned from the CONNECT (R7)
            await robot.subscribe(CTRL, RESULT)
            # positive control: the same check finds the configs once the DID is real
            await ha.until(lambda: config_topics(ha) == ALL_CFG)
            assert not any("unknown" in p.topic or b"unknown" in p.payload for p in ha.pubs)
            robot.close()
    run(go())


def test_old_did_configs_are_cleared_first(tls_files, tmp_path):
    (tmp_path / "discovery_did").write_text("2000000002")
    old = all_configs("2000000002")

    async def go():
        async with ha_ctx(tls_files, tmp_path) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: {SENSOR_CFG, BUTTON_CFG} <= set(ha.retained))
            topics = [p.topic for p in ha.pubs]
            assert {p.topic for p in ha.pubs if p.payload == b""} == old
            assert max(topics.index(t) for t in old) < topics.index(SENSOR_CFG)  # cleared before the new ones
            assert (tmp_path / "discovery_did").read_text() == DID
    run(go())


def test_old_negative_did_configs_are_cleared(tls_files, tmp_path):
    (tmp_path / "discovery_did").write_text("-2000000002")  # issue #1
    old = all_configs("-2000000002")

    async def go():
        async with ha_ctx(tls_files, tmp_path) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: {SENSOR_CFG, BUTTON_CFG} <= set(ha.retained))
            assert {p.topic for p in ha.pubs if p.payload == b""} == old
    run(go())


def test_reconnect_publishes_again(tls_files, tmp_path):
    async def go():
        async with ha_ctx(tls_files, tmp_path) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: len(ha.connects) == 1 and SENSOR_CFG in ha.retained)
            ha.drop()
            ha.retained.clear()
            await ha.until(lambda: len(ha.connects) == 2 and config_topics(ha) == ALL_CFG)
            await ha.until(lambda: ha.retained.get(f"{BASE}/availability") == b"online")
    run(go())


def test_no_mqtt_host_no_discovery(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path, robot=False) as (app, c, aport, bport):
            assert app.discovery is None
    run(go())


def test_a_change_wakes_the_wait_for_a_packet():
    """_Conn.recv returns None as soon as the event is set, and loses nothing that arrives around it."""
    async def go():
        reader, wake = asyncio.StreamReader(), asyncio.Event()
        conn = discovery._Conn(reader, None)
        asyncio.get_running_loop().call_later(0.02, wake.set)
        assert await asyncio.wait_for(conn.recv(5, wake), 1) is None
        wake.clear()
        packet = m.build_publish("a/b", b"x", 0, None)
        reader.feed_data(packet[:3])
        with pytest.raises(TimeoutError):
            await conn.recv(0.05, wake)
        reader.feed_data(packet[3:])
        assert (await conn.recv(1, wake)).payload == b"x"
    asyncio.run(go())
