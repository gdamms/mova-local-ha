"""Entry point: SIGTERM from the Supervisor must run stop() (R8: final interupt and monitor end)."""
import asyncio
import base64
import os
import signal
import ssl
from types import SimpleNamespace

from mova_local import cloud_relay
from mova_local import __main__ as entry
from mova_local import vacuum_card


def test_sigterm_runs_stop(monkeypatch):
    calls = []

    async def fake_start(cfg, root):
        calls.append("start")
        return "app"

    async def fake_stop(app):
        calls.append(("stop", app))

    monkeypatch.setattr(entry.config, "load", lambda path: SimpleNamespace(log_level="info"))
    monkeypatch.setattr(entry, "start", fake_start)
    monkeypatch.setattr(entry, "stop", fake_stop)

    async def go():
        task = asyncio.create_task(entry.main("opts.json", "root"))
        while not calls:
            await asyncio.sleep(0.01)
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(task, 5)

    asyncio.run(go())
    assert calls == ["start", ("stop", "app")]


# ---------------------------------------------------------------- slice W: wiring (PHASE2 §E W)

import dataclasses  # noqa: E402
import json  # noqa: E402

import pytest  # noqa: E402
from conftest import DID, Client, http_request  # noqa: E402

from mova_local import commands, discovery, gallery, hub, mapdata, mapedit, onboard, preflight, rooms  # noqa: E402
from mova_local import camera, cruise, extras, settings, shortcuts, station, takephoto, tasks, teasepet, web  # noqa: E402,E501
from mova_local.config import Config  # noqa: E402
from mova_local.frames import Frame, encode  # noqa: E402
from mova_local.ui import map as map_page  # noqa: E402
from mova_local.ui import setup as setup_page  # noqa: E402

ADV = "192.0.2.10"  # RFC 5737
PK, DN = "PKEYPLACE1", "dnplace01"
SECRET = "QUFBQUFBQUFBQUFBQUFBQQ=="  # base64 of 16 placeholder bytes


def run(coro, timeout=15):
    return asyncio.run(asyncio.wait_for(coro, timeout))


def wcfg(tls_files=None, **kw):
    base = dict(advertise_host=ADV, device_id=DID, broker_port=0, web_port=0, api_port=0, upload_http_port=0)
    if tls_files:
        base.update(tls_cert_file=tls_files[0], tls_key_file=tls_files[1])
    return Config(**{**base, **kw})


@pytest.fixture(autouse=True)
def no_supervisor(monkeypatch):
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)


class FakeHub:
    """hub.Hub stand-in: start_embedded is faked, nothing binds."""
    def __init__(self, cfg, secret, log):
        self.cfg, self.secret, self.log = cfg, secret, log
        self.status = hub.Status("running", True, "real-time video on")
        self.broker = hub.TxBroker(cfg.product_key, cfg.device_name)
        self.gw = None  # the gateway listener (hub_gateway); none here

    async def stop(self):
        self.log.append(("hub stop", self.cfg.device_ip))
        self.status = hub.Status("stopped", False, "real-time video stopped")


@pytest.fixture
def fakes(monkeypatch):
    log = []

    async def start_embedded(cfg, secret, *, mqtt_host=None):
        log.append(("hub start", cfg.device_ip, mqtt_host))
        return FakeHub(cfg, secret, log)

    class FakeDns:
        def __init__(self, names, answer_ip, bind, overrides=None):
            self.names, self.answer_ip, self.bind, self.overrides = list(names), answer_ip, bind, overrides

        def seen(self):
            return ["a.example.test"]

        def stop(self):
            log.append(("dns stop",))

    async def dns_start(names, answer_ip, bind, port=53, overrides=None):
        log.append(("dns start", answer_ip, bind))
        return FakeDns(names, answer_ip, bind, overrides)

    monkeypatch.setattr(entry.hub, "start_embedded", start_embedded)
    monkeypatch.setattr(entry.dnsd, "start", dns_start)
    return log


def test_bind_table_host_network_and_test_host(monkeypatch):
    cfg = wcfg()
    monkeypatch.setenv("SUPERVISOR_TOKEN", "a" * 40)  # under the Supervisor (plain Docker: tests/test_docker.py)
    monkeypatch.setattr(entry.preflight, "is_local", lambda ip: ip == web.SUPERVISOR_GATEWAY)
    b = entry.binds(cfg, None)
    assert b == {"broker": None, "api": ADV, "uploads": ADV, "web": ["127.0.0.1", web.SUPERVISOR_GATEWAY],
                 "hub_mqtt": None, "dns": ADV}  # PHASE2 C3
    monkeypatch.setattr(entry.preflight, "is_local", lambda ip: False)
    assert entry.binds(cfg, None)["web"] == ["127.0.0.1"]  # not on HAOS: loopback only
    assert set(entry.binds(cfg, "127.0.0.1").values()) == {"127.0.0.1"}
    b = entry.binds(wcfg(bind_host="0.0.0.0"), None)  # advertise_host forwarded to this host
    assert (b["api"], b["uploads"], b["dns"], b["broker"]) == ("0.0.0.0", "0.0.0.0", "0.0.0.0", None)


def test_dns_names():
    names = entry.dns_names(wcfg())
    assert names == ["20000.mt.eu.iot.mova-tech.com"]
    names = entry.dns_names(wcfg(hub=True, tx_product_key=PK, integration_api=True))
    assert "eu.iot.mova-tech.com" in names and f"{PK.lower()}.ap-bangkok.iothub.tencentdevices.com" in names
    assert set(entry.STUN_NAMES) <= set(names) and entry.GATEWAY_NAME in names and len(names) == len(set(names))


def test_dns_names_dreame():
    assert entry.dns_names(wcfg(vendor="dreame")) == ["10000.mt.eu.iot.dreame.tech"]
    names = entry.dns_names(wcfg(vendor="dreame", integration_api=True))
    assert "eu.iot.dreame.tech" in names and "app.mt.eu.iot.dreame.tech" in names


def test_dns_names_carry_the_integration_mqtt_name_only_with_the_api():
    assert "app.mt.eu.iot.mova-tech.com" not in entry.dns_names(wcfg())
    assert "app.mt.eu.iot.mova-tech.com" in entry.dns_names(wcfg(integration_api=True))


def test_dns_overrides_give_the_integration_names_integration_host():
    assert entry.dns_overrides(wcfg(integration_api=True)) == {}
    assert entry.dns_overrides(wcfg(integration_host="198.51.100.5")) == {}  # no API, no API name
    assert entry.dns_overrides(wcfg(integration_api=True, integration_host="198.51.100.5")) == {
        "eu.iot.mova-tech.com": "198.51.100.5", "app.mt.eu.iot.mova-tech.com": "198.51.100.5"}
    assert entry.dns_overrides(wcfg(vendor="dreame", integration_api=True, integration_host="198.51.100.5")) == {
        "eu.iot.dreame.tech": "198.51.100.5", "app.mt.eu.iot.dreame.tech": "198.51.100.5"}


def test_primary_ipv4_from_supervisor_network_info():
    info = {"interfaces": [{"primary": False, "ipv4": {"address": ["198.51.100.7/24"]}},
                           {"primary": True, "ipv4": {"address": ["not-an-ip", "192.0.2.44/24"]}}]}
    assert entry.primary_ipv4(info) == "192.0.2.44"
    assert entry.primary_ipv4({"interfaces": [{"primary": True, "ipv4": None}]}) is None
    assert entry.primary_ipv4({}) is None


def test_setup_mode_opens_only_the_web_port(tmp_path, fakes):
    async def go():
        app = await entry.start(wcfg(dns="on"), tmp_path, "127.0.0.1")
        try:
            assert app.setup_mode and app.broker._server is None
            assert app.api_server is None and app.uploads is None and app.hub is None and app.discovery is None
            assert app.dns.names == []  # setup mode: every name refused, seen() fills (O2)
            port = app.web.sockets[0].getsockname()[1]
            status, _, body = await http_request(port, "GET", "/api/state", tls=False)
            state = json.loads(body)
            assert status == 200 and state["setup_mode"] is True and state["dns"]["seen"] == ["a.example.test"]
            status, _, _ = await http_request(port, "GET", "/api/setup/status", tls=False)
            assert status == 403  # onboard routes exist, ingress only
        finally:
            await entry.stop(app)
        assert ("dns stop",) in fakes
    run(go())


def test_integration_api_off_keeps_13267_closed(tls_files, tmp_path):
    async def go():
        app = await entry.start(wcfg(tls_files), tmp_path, "127.0.0.1")
        try:
            assert not app.setup_mode and app.api_server is None and app.broker.integration_api is False
            assert app.uploads is not None and app.broker._server is not None
            bport = app.broker._server.sockets[0].getsockname()[1]
            other = await Client.open(bport, "integration-client")  # a relay client: refused (C3)
            assert other.connack.return_code != 0
            robot = await Client.open(bport, f"device_{DID}")
            assert robot.connack.return_code == 0  # positive control
            other.writer.close()
            robot.writer.close()
        finally:
            await entry.stop(app)
        app = await entry.start(wcfg(tls_files, integration_api=True), tmp_path, "127.0.0.1")
        try:
            assert app.api_server is not None
        finally:
            await entry.stop(app)
    run(go())


@pytest.mark.parametrize("own_pair", [True, False])
def test_the_api_presents_its_own_certificate_when_set(tls_files, api_tls_files, tmp_path, own_pair):
    def served(server):
        return ssl.get_server_certificate(("127.0.0.1", server.sockets[0].getsockname()[1]))

    def pem(path):
        with open(path) as f:
            return f.read()

    async def go():
        kw = dict(api_tls_cert_file=api_tls_files[0], api_tls_key_file=api_tls_files[1]) if own_pair else {}
        app = await entry.start(wcfg(tls_files, integration_api=True, **kw), tmp_path, "127.0.0.1")
        try:
            assert await asyncio.to_thread(served, app.broker._server) == pem(tls_files[0])
            assert await asyncio.to_thread(served, app.api_server) == pem((api_tls_files if own_pair else tls_files)[0])
            ctx, results = await entry.run_preflight(app)
            assert ("api_certificate" in [r["id"] for r in results]) is own_pair
        finally:
            await entry.stop(app)
    run(go(), 60)


def test_hub_dns_and_rt_url_default_and_stop_order(tls_files, tmp_path, fakes, monkeypatch):
    order = []
    real_stop = entry.Broker.stop

    async def broker_stop(self):
        order.append("broker stop")
        await real_stop(self)
    monkeypatch.setattr(entry.Broker, "stop", broker_stop)

    async def go():
        app = await entry.start(wcfg(tls_files, hub=True, dns="on", tx_product_key=PK, tx_device_name=DN,
                                     tx_device_secret=SECRET), tmp_path, "127.0.0.1")
        try:
            assert app.cfg.rt_url == "http://127.0.0.1:18080/live.flv" == app.camera.rt_url
            assert app.hub.secret == b"A" * 16 and app.hub.cfg.stun_ips == [ADV]
            assert app.dns.names == entry.dns_names(app.cfg) and app.dns.bind == "127.0.0.1"
            port = app.web.sockets[0].getsockname()[1]
            state = json.loads((await http_request(port, "GET", "/api/state", tls=False))[2])
            assert state["hub"]["state"] == "running" and state["setup_mode"] is False
            app.broker._peer_cbs[0]("192.0.2.55")  # first robot CONNECT: the hub restarts with that address
            for _ in range(100):
                if ("hub start", "192.0.2.55", "127.0.0.1") in fakes:
                    break
                await asyncio.sleep(0.01)
            assert ("hub stop", "") in fakes and app.hub.cfg.device_ip == "192.0.2.55"
        finally:
            fakes.clear()
            await entry.stop(app)
        assert fakes == [("hub stop", "192.0.2.55"), ("dns stop",)] and order == ["broker stop"]
    run(go())


def test_bad_secret_leaves_hub_failed_and_add_on_up(tls_files, tmp_path):
    async def go():
        app = await entry.start(wcfg(tls_files, hub=True, tx_product_key=PK, tx_device_name=DN,
                                     tx_device_secret="not base64!"), tmp_path, "127.0.0.1")
        try:
            assert app.hub.status.state == "failed" and "secret" in app.hub.status.line
            assert app.broker._server is not None
        finally:
            await entry.stop(app)
    run(go())


# ---- providers, routes, suffixes

def rich_cache(app):
    """A cache on which each provider yields its entities (existence rule)."""
    from test_settings import FULL
    pairs = {pair for p in app.ctx.providers for pair in getattr(p, "poll", ())}
    values = {pair: 0 for pair in pairs}
    values.update(FULL)
    return {k: (v, 0) for k, v in values.items()}


def suffixes(app):
    """(component, suffix, provider name) of every entity the providers declare, built-in suffixes first."""
    out = [("builtin", s, "builtin") for s in app_discovery(app)._built_in_suffixes()]
    for p in app.ctx.providers:
        out += [(c, s, p.name) for c, s, _ in p.configs(app.ctx)]
        out += [(k.partition("/")[0], k.partition("/")[2], p.name) for k in getattr(p, "commands", {})]
    return out


def app_discovery(app):
    return discovery.Discovery(app.cfg, app.broker, app.robot, app.store, app.extras, None, app.forward, ctx=app.ctx)


def duplicates(items):
    seen, dup = {}, []
    for component, suffix, name in items:
        if suffix in seen and seen[suffix] != (component, name):
            dup.append(suffix)
        seen.setdefault(suffix, (component, name))
    return dup


def test_startup_smoke_every_provider_route_and_suffix(tls_files, tmp_path, fakes):
    async def go():
        app = await entry.start(wcfg(tls_files, hub=True, dns="on", tx_product_key=PK, tx_device_name=DN,
                                     tx_device_secret=SECRET, mqtt_host="127.0.0.1", mqtt_port=9,
                                     discovery_set="all"), tmp_path, "127.0.0.1")
        try:
            kinds = [type(p) for p in app.ctx.providers]
            assert kinds == [tasks.Tasks, station.Station, settings.Settings, gallery.Gallery, rooms.Rooms,
                             mapedit.MapEdit, onboard.Onboard, entry.SetupRoutes, setup_page.SetupPage,
                             map_page.MapPage, shortcuts.Shortcuts, cruise.Cruise, extras.Schedules, camera.FillLight,
                             teasepet.TeasePet, cloud_relay.CloudRelay, takephoto.TakePhoto]
            edit, page = app.ctx.providers[5], app.ctx.providers[9]
            assert page._destructive() is edit.destructive_enabled is False and page._live_frame() is None
            assert app.robot.providers == app.ctx.providers and app.discovery.ctx is app.ctx
            assert app.extras.rooms == app.discovery._room_ids  # F9
            routes = web._provider_routes(app.ctx)  # raises on any clash with a built-in or another provider
            n = sum(len(getattr(p, "routes", {})) for p in app.ctx.providers)
            assert sum(len(m) for m in routes.values()) == n and n >= 40
            assert ("GET", "/api/setup/preflight") in app.ctx.providers[7].routes
            app.robot.firmware = "4.3.9_placeholder"
            app.robot.cache.update(rich_cache(app))
            items = suffixes(app)
            assert duplicates(items) == []
            assert len(list(app.ctx.providers[1].configs(app.ctx))) >= 10  # station entities really compared
            assert sum(1 for _ in app.ctx.providers[2].configs(app.ctx)) == len(settings.ENTITIES) >= 80
            assert [s for c, s, n in items if s == "dust_bag_drying"] == ["dust_bag_drying"] * 2  # F1 switch + its command
            assert {n for c, s, n in items if s == "dust_bag_drying"} == {"settings"}
            new = {("number", "video_fill_light"), ("switch", "video_fill_light_auto")}
            new |= {("button", f"tease_pet_{n}") for n in teasepet.SOUNDS}
            assert len(new) == 7 and new <= {(c, s) for c, s, n in items}  # slice D's suffixes are compared too
        finally:
            await entry.stop(app)
    run(go())


def test_external_app_is_off_by_default(tls_files, tmp_path):
    async def go():
        for kw, there in (({}, False), ({"external_app": True}, True)):
            app = await entry.start(wcfg(tls_files, **kw), tmp_path, "127.0.0.1")
            try:
                cards = [p for p in app.ctx.providers if isinstance(p, vacuum_card.VacuumCard)]
                assert len(cards) == there and all(c.extras is app.extras for c in cards)
                app.robot.cache.update(rich_cache(app))
                web._provider_routes(app.ctx)
                assert duplicates(suffixes(app)) == []
            finally:
                await entry.stop(app)
    run(go())


def test_phase3_providers_wired(tls_files, tmp_path):
    """PLAN3 W: each wiring line of slices B, C and D; a missing one fails here."""
    async def go():
        for kw in ({}, {"mqtt_host": "127.0.0.1", "mqtt_port": 9}):  # extras.map_id without discovery too
            app = await entry.start(wcfg(tls_files, **kw), tmp_path, "127.0.0.1")
            try:
                by = {type(p): p for p in app.ctx.providers}
                sel = by[rooms.Rooms].map_id  # B: rooms.Rooms(store, sel)
                assert sel.func is rooms.selected_map_id and sel.args == (app.forward.saved_map_file,)
                assert by[shortcuts.Shortcuts].map_id is sel and by[cruise.Cruise].map_id is sel  # B: two providers
                assert by[extras.Schedules].map_id is sel  # GET /api/schedules names the selected map
                saved = by[shortcuts.Shortcuts].saved_model  # room check without a live frame
                assert app.uploads_handler.on_frame is app.take_frame  # live map uploads (/1) feed the live frame
                assert saved.func is rooms.selected_model and saved.args == (app.forward.saved_map_file,)
                floor = by[rooms.Rooms].saved_model  # floor material is read from /9
                assert floor.func is rooms.selected_model and floor.args == (app.forward.saved_map_file,)
                assert app.extras.map_id is sel  # B: app.extras.map_id = sel (else room schedules answer 409)
                assert sel() is None and app.extras.map_id() is None  # no /9 yet: no selected map
                assert by[shortcuts.Shortcuts].guard is app.guard and by[shortcuts.Shortcuts].store is app.store
                onb = by[onboard.Onboard]
                assert onb.camera is app.camera and by[camera.FillLight].camera is app.camera  # D
                assert isinstance(by[teasepet.TeasePet], teasepet.TeasePet)
                routes = web._provider_routes(app.ctx)
                for method, path in (("GET", "/api/settings/dnd"), ("POST", "/api/settings/dnd"),
                                     ("POST", "/api/settings/time_zone"),  # C: Settings.routes
                                     ("GET", "/api/shortcuts"), ("POST", "/api/shortcuts/delete"),
                                     ("GET", "/api/cruise"), ("POST", "/api/cruise/create"),
                                     ("POST", "/api/setup/camera/pin"), ("POST", "/api/setup/camera/pin_latch/clear"),
                                     ("POST", "/api/mapedit/x/multi_floor"), ("POST", "/api/mapedit/thresholds")):
                    assert method in routes[path], (method, path)
                assert routes["/api/shortcuts/delete"]["POST"][1] == "ingress"  # class X: never "ha"
            finally:
                await entry.stop(app)
    run(go())


def test_extras_map_id_default_answers_409_without_wiring(tmp_path):
    """Negative control for the wiring test: an Extras left with its default map_id refuses room schedules."""
    from mova_local.store import Store
    ex = extras.Extras(SimpleNamespace(cache={}), Store(tmp_path), rooms=lambda: [1])
    body = {"time": "03:00", "days": [], "enabled": False, "kind": "rooms",
            "rooms": [{"room": 1, "times": 1, "route": 1, "suction": 1, "clean_type": 0, "water": 20}]}
    status, answer, _ = run(ex.schedule(body))
    assert status == 409 and "map id" in answer["error"]


def test_duplicate_suffix_check_can_fail():
    items = [("builtin", "self_clean", "builtin"), ("switch", "child_lock", "settings"),
             ("switch", "child_lock", "settings"), ("button", "self_clean", "station")]
    assert duplicates(items) == ["self_clean"]


def test_map_destructive_feeds_mapedit(tls_files, tmp_path):
    async def go():
        for on in (False, True):
            app = await entry.start(wcfg(tls_files, map_destructive=on), tmp_path, "127.0.0.1")
            try:
                edit = next(p for p in app.ctx.providers if isinstance(p, mapedit.MapEdit))
                assert edit.destructive_enabled is on and app.uploads_handler.vault is edit.vault
            finally:
                await entry.stop(app)
    run(go())


def test_room_and_map_edit_journals_are_apart(tmp_path):
    assert rooms.JOURNAL != mapedit.JOURNAL  # F5 undo would take an F6 line ("kind", no "id") as its newest edit
    from mova_local.store import Store
    store = Store(tmp_path)
    (tmp_path / rooms.JOURNAL).write_text(json.dumps({"time": 1, "kind": "nsm", "payload": {}, "inverse": {}}) + "\n")
    edit = mapedit.MapEdit(None, store, None, lambda: None, lambda: None, ADV, 19980)
    assert edit._journal() == ([], set(), set())


# ---- ctx.map from live frames, refresh after 6/2

def frame(kind="I", tail=None, map_id=3):
    t = json.dumps(tail or {}).encode()
    w, h, px = (2, 2, b"\x01\x02\x00\x80") if kind == "I" else (0, 0, b"")
    return Frame(map_id, 1, ord(kind), 0, 0, 0, 0, 0, 0, 50, w, h, -100, -100, px, t)


def push_frame(app, f):
    payload = json.dumps({"id": 1, "data": {"method": "properties_changed", "params": [
        {"did": DID, "siid": 6, "piid": 1, "value": encode(f)}]}}).encode()
    for cb in app.broker._publish_cbs:
        cb(f"/status/{DID}/uid/model/eu/", payload)


def test_ctx_map_follows_live_frames_and_p_frames_keep_the_rest():
    old = mapdata.from_frame(frame(tail={"seg_inf": {"1": {"type": 1}, "2": {}}, "cleanareaorder": [{"2": 1}],
                                         "vw": {"line": [], "rect": [], "mop": []}}))
    new = entry.map_model(old, frame("P", {"ai_obstacle": []}))
    assert list(new["rooms"]) == ["1", "2"] and new["sequence"]["order"] == [2] and new["walls"] == []
    assert new["obstacles"] == [] and new["raw"]["seg_inf"] and "ai_obstacle" in new["raw"]
    assert entry.map_model(None, frame("P", {"ai_obstacle": []}))["rooms"] == {}
    replaced = entry.map_model(old, frame(tail={"seg_inf": {"1": {}}}))
    assert replaced["walls"] is None and replaced["sequence"]["form"] is None  # an I-frame replaces


DOCKED = {(4, 25): (0, 0), (2, 1): (6, 0), (4, 1): (0, 0), (4, 7): (0, 0)}  # charging on the dock, no task


def test_live_frame_sets_ctx_map_and_a_6_2_reply_fetches_a_frame_even_docked(tls_files, tmp_path, monkeypatch):
    calls = []
    frame_reply = {"code": 0, "out": [{"piid": 1, "value": encode(frame(tail={"seg_inf": {"3": {}}}, map_id=8))}]}
    edit_code = [0]

    async def go():
        monkeypatch.setattr(entry, "EDIT_REFRESH_DELAY", 0.0)
        app = await entry.start(wcfg(tls_files), tmp_path, "127.0.0.1")
        try:
            assert app.ctx.map is None
            push_frame(app, frame(tail={"seg_inf": {"1": {}, "2": {}}}, map_id=7))
            assert app.ctx.map["map_id"] == 7 and list(app.ctx.map["rooms"]) == ["1", "2"]
            app.robot.cache.update(DOCKED)

            async def provider_call(method, params, key=None, period=1.0):
                calls.append(((params["siid"], params["aiid"]), key))
                return {"code": edit_code[0]} if params["aiid"] == 2 else frame_reply
            monkeypatch.setattr(app.ctx.commands, "provider_call", provider_call)
            await app.ctx.call("action", {"siid": 6, "aiid": 2, "in": [{"piid": 4, "value": "{}"}]})
            for _ in range(200):
                if app.ctx.map["map_id"] == 8:
                    break
                await asyncio.sleep(0.01)
            assert app.ctx.map["map_id"] == 8 and app.forward.live.map_id == 8
            assert calls == [((6, 2), None), ((6, 1), ("map_refresh",))]
            edit_code[0] = 7  # the robot refused the edit: no refresh
            await app.ctx.call("action", {"siid": 6, "aiid": 2, "in": [{"piid": 4, "value": "{}"}]})
            await app.ctx.call("action", {"siid": 4, "aiid": 1, "in": []})
            await asyncio.sleep(0.05)
            assert [c for c, _ in calls].count((6, 1)) == 1
        finally:
            await entry.stop(app)
    run(go())


def test_host_network_binds(tls_files, tmp_path, monkeypatch):
    """main() passes no host: the C3 binds (web list, uploads on advertise_host, broker on all) really open."""
    monkeypatch.setattr(entry.preflight, "is_local", lambda ip: False)  # no Supervisor network here

    def addrs(server):
        return {s.getsockname()[0] for s in server.sockets}

    async def go():
        app = await entry.start(wcfg(advertise_host="127.0.0.1"), tmp_path)  # setup mode
        try:
            assert app.setup_mode and addrs(app.web) == {"127.0.0.1"} and app.broker._server is None
        finally:
            await entry.stop(app)
        app = await entry.start(wcfg(tls_files, advertise_host="127.0.0.1", integration_api=True), tmp_path)
        try:
            assert addrs(app.web) == {"127.0.0.1"} and addrs(app.uploads) == {"127.0.0.1"}
            assert addrs(app.api_server) == {"127.0.0.1"}
            assert addrs(app.broker._server) & {"0.0.0.0", "::"}  # every interface (R11)
        finally:
            await entry.stop(app)
    run(go())


def test_start_logs_a_failed_advertise_host_check(tls_files, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(entry.preflight, "is_local", lambda ip: True)

    async def go():
        app = await entry.start(wcfg(tls_files, advertise_host="192.0.2.1", bind_host="127.0.0.1"), tmp_path)
        await entry.stop(app)
    run(go())
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1 and "192.0.2.1" in errors[0] and "bind_host 127.0.0.1" in errors[0]


# ---- setup routes: preflight and restart

@pytest.fixture
def ingress_is_loopback(monkeypatch):
    monkeypatch.setattr(web, "INGRESS_PEERS", {"127.0.0.1"})


def test_preflight_route_runs_at_most_every_10_s(tls_files, tmp_path, monkeypatch, ingress_is_loopback):
    runs = []

    async def run_all(ctx):
        runs.append(ctx)
        return [preflight.Result("advertise_host", True, "ok", "fine"),
                preflight.Result("video", True, "ok", "frame")]
    monkeypatch.setattr(entry.preflight, "run_all", run_all)

    async def go():
        app = await entry.start(wcfg(tls_files), tmp_path, "127.0.0.1")
        try:
            port = app.web.sockets[0].getsockname()[1]
            status, _, body = await http_request(port, "GET", "/api/setup/preflight", tls=False)
            first = json.loads(body)
            assert status == 200 and first["ok"] is True and first["checks"][-1]["id"] == "video"
            assert first["dns_names"] == entry.dns_names(app.cfg)  # the running config's names
            assert len(runs) == 1 and runs[0].broker_stats is not None and runs[0].hub is None
            await http_request(port, "GET", "/api/setup/preflight", tls=False)
            assert len(runs) == 1  # cached for 10 s
            app.setup_routes.at -= entry.PREFLIGHT_PERIOD
            await http_request(port, "GET", "/api/setup/preflight", tls=False)
            assert len(runs) == 2
            monkeypatch.setattr(web, "INGRESS_PEERS", {"172.30.32.2"})
            assert (await http_request(port, "GET", "/api/setup/preflight", tls=False))[0] == 403  # loopback
        finally:
            await entry.stop(app)
    run(go())


def test_preflight_held_ports_come_from_start_up(tls_files, tmp_path):
    async def go():
        app = await entry.start(wcfg(tls_files, broker_port=0, web_port=0), tmp_path, "127.0.0.1")
        try:
            app.port_results = [preflight.Result("port:19974/tcp", True, "ok", "free",
                                                 {"port": 19974, "proto": "tcp", "host": "all"})]
            app.held = {(19974, "tcp")}
            app.ports = [(19974, "tcp", ""), (1, "tcp", "")]
            ctx, results = await entry.run_preflight(app)
            assert ctx.ports == [(1, "tcp", "")]  # held ports are not tested again (they would read in_use)
            assert [r["id"] for r in results].count("port:19974/tcp") == 1
            ids = [r["id"] for r in results]
            assert ids.index("port:19974/tcp") < ids.index("advertise_host")
        finally:
            await entry.stop(app)
    run(go(), 60)


@pytest.mark.parametrize("option, resolver", [("", None), ("192.0.2.53", "192.0.2.53")])
def test_preflight_dns_asks_the_configured_resolver(tls_files, tmp_path, monkeypatch, option, resolver):
    """#17: AdGuard Home or Pi-hole on another host than the router; empty keeps the default gateway."""
    seen = []

    async def fake_run_all(ctx):
        seen.append(ctx.resolver)
        return []
    monkeypatch.setattr(preflight, "run_all", fake_run_all)

    async def go():
        app = await entry.start(wcfg(tls_files, broker_port=0, web_port=0, dns_check_resolver=option), tmp_path,
                                "127.0.0.1")
        try:
            await entry.run_preflight(app)
            assert seen == [resolver]
        finally:
            await entry.stop(app)
    run(go(), 60)


def test_ports_list_follows_options():
    ports = entry.port_list(wcfg(broker_port=19974, upload_http_port=19980, web_port=8099), setup_mode=False)
    assert ports == [(8099, "tcp", "127.0.0.1"), (19974, "tcp", ""), (19980, "tcp", ADV)]
    ports = entry.port_list(wcfg(web_port=8099, hub=True, dns="on", integration_api=True, api_port=13267),
                            setup_mode=False)
    assert (13267, "tcp", ADV) in ports and (8883, "tcp", "") in ports and (20002, "udp", ADV) in ports
    assert (18080, "tcp", "127.0.0.1") in ports and (53, "udp", ADV) in ports
    assert entry.port_list(wcfg(web_port=8099, hub=True), setup_mode=True) == [(8099, "tcp", "127.0.0.1")]
    ports = entry.port_list(wcfg(bind_host="0.0.0.0", upload_http_port=19980, dns="on", integration_api=True,
                                 api_port=13267), setup_mode=False)
    assert {(19980, "tcp", "0.0.0.0"), (13267, "tcp", "0.0.0.0"), (53, "udp", "0.0.0.0")} <= set(ports)
    ports = entry.port_list(wcfg(bind_host="192.0.2.50", hub=True, hub_gateway="on", hub_gateway_port=18081),
                            setup_mode=False)
    assert {(20002, "udp", "192.0.2.50"), (18081, "tcp", "192.0.2.50")} <= set(ports)
    ports = entry.port_list(wcfg(bind_host="0.0.0.0", hub=True, hub_gateway="on"), setup_mode=False)
    assert {(20002, "udp", ADV), (80, "tcp", ADV)} <= set(ports)  # no one address: the hub keeps advertise_host


@pytest.mark.parametrize("kw,warns", [
    (dict(hub=True, hub_gateway="on", hub_gateway_port=18081), True),
    (dict(hub=True, hub_gateway="on"), False),
    (dict(hub=True, hub_gateway_port=18081), False),
    (dict(hub_gateway="on", hub_gateway_port=18081), False),
])
def test_start_warns_about_another_gateway_port(tls_files, tmp_path, fakes, caplog, kw, warns):
    async def go():
        app = await entry.start(wcfg(tls_files, tx_product_key=PK, tx_device_name=DN, tx_device_secret=SECRET, **kw),
                                tmp_path, "127.0.0.1")
        await entry.stop(app)
    run(go())
    assert any("forward port 80" in r.getMessage() for r in caplog.records) == warns


def test_start_hub_passes_bind_host_and_the_gateway_port(monkeypatch):
    seen = {}

    async def fake(hcfg, secret, mqtt_host=None):
        seen["cfg"] = hcfg
    monkeypatch.setattr(entry.hub, "start_embedded", fake)
    secret = base64.b64encode(bytes(range(32))).decode()
    base = dict(hub=True, tx_product_key="ABCDEFGHIJ", tx_device_name="dev", tx_device_secret=secret)
    asyncio.run(entry.start_hub(wcfg(bind_host="192.0.2.50", hub_gateway_port=18081, **base), None))
    assert (seen["cfg"].bind_ip, seen["cfg"].gateway_port, seen["cfg"].stun_ips) == ("192.0.2.50", 18081, [ADV])
    asyncio.run(entry.start_hub(wcfg(bind_host="0.0.0.0", **base), None))
    assert (seen["cfg"].bind_ip, seen["cfg"].gateway_port) == ("", 80)


def test_start_hub_takes_a_short_secret_only_with_the_option(monkeypatch):
    seen = []

    async def fake(hcfg, secret, mqtt_host=None):
        seen.append((hcfg.stock_licence, secret))
    monkeypatch.setattr(entry.hub, "start_embedded", fake)
    base = dict(hub=True, tx_product_key="ABCDEFGHIJ", tx_device_name="dev", tx_device_secret="abcdEFGH12345678")
    asyncio.run(entry.start_hub(wcfg(**base), None))
    asyncio.run(entry.start_hub(wcfg(hub_stock_licence=True, **base), None))
    assert seen == [(False, b""), (True, base64.b64decode("abcdEFGH12345678"))]


async def fake_supervisor(seen, status=200):
    async def handle(reader, writer):
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        seen.append(head)
        writer.write(f"HTTP/1.1 {status} OK\r\nContent-Length: 15\r\n\r\n{{\"result\":\"ok\"}}".encode())
        await writer.drain()
        writer.close()
    return await asyncio.start_server(handle, "127.0.0.1", 0)


def test_restart_route_asks_the_supervisor(tls_files, tmp_path, monkeypatch, ingress_is_loopback):
    seen = []

    async def go():
        server = await fake_supervisor(seen)
        monkeypatch.setattr(entry, "SUPERVISOR", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        monkeypatch.setattr(entry, "RESTART_DELAY", 0.0)
        app = await entry.start(wcfg(tls_files), tmp_path, "127.0.0.1")
        try:
            port = app.web.sockets[0].getsockname()[1]
            hdr = {"Content-Type": "application/json"}
            status, _, body = await http_request(port, "POST", "/api/setup/restart", b"{}", hdr, tls=False)
            assert status == 503 and json.loads(body)["ok"] is False and not seen  # no token
            monkeypatch.setenv("SUPERVISOR_TOKEN", "tok-placeholder")
            assert (await http_request(port, "POST", "/api/setup/restart", b'{"x":1}', hdr, tls=False))[0] == 400
            status, _, body = await http_request(port, "POST", "/api/setup/restart", b"{}", hdr, tls=False)
            assert status == 200 and json.loads(body) == {"ok": True, "restarting": True}
            for _ in range(200):
                if seen:
                    break
                await asyncio.sleep(0.01)
            assert seen[0].startswith("POST /addons/self/restart HTTP/1.1")
            assert "Authorization: Bearer tok-placeholder" in seen[0]
        finally:
            await entry.stop(app)
            server.close()
    run(go())


def test_advertise_host_from_the_supervisor(tls_files, tmp_path, monkeypatch):
    seen = []

    async def go():
        async def handle(reader, writer):
            seen.append((await reader.readuntil(b"\r\n\r\n")).decode())
            body = json.dumps({"result": "ok", "data": {"interfaces": [
                {"primary": True, "ipv4": {"address": ["127.0.0.1/8"]}}]}}).encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
            await writer.drain()
            writer.close()
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        monkeypatch.setattr(entry, "SUPERVISOR", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        monkeypatch.setenv("SUPERVISOR_TOKEN", "tok-placeholder")
        app = await entry.start(wcfg(tls_files, advertise_host=""), tmp_path, "127.0.0.1")
        try:
            assert app.cfg.advertise_host == "127.0.0.1" and seen[0].startswith("GET /network/info ")
        finally:
            await entry.stop(app)
            server.close()
    run(go())


def test_preflight_adapters(tls_files, tmp_path, fakes):
    async def go():
        app = await entry.start(wcfg(tls_files, hub=True, tx_product_key=PK, tx_device_name=DN,
                                     tx_device_secret=SECRET), tmp_path, "127.0.0.1")
        try:
            bport = app.broker._server.sockets[0].getsockname()[1]
            stats = entry.BrokerStats(app)
            assert (stats.tcp_accepted, stats.tls_failed, stats.robot_connected) == (0, 0, False)
            c = await Client.open(bport, f"device_{DID}")
            assert stats.robot_connected and stats.tcp_accepted == 1
            c.writer.close()
            check = entry.HubCheck(app)
            assert check.psk_self_test is True and check.connect_age is None and check.xp2p_age is None
            app.hub.status = hub.Status("failed", False, "real-time video off: TLS-PSK self-test failed (x)")
            assert check.psk_self_test is False
            app.camera.viewers = 1
            try:
                assert await check.pull_frame() == b""  # someone is watching: no second pull (Q15)
            finally:
                app.camera.viewers = 0
            assert await check.pull_frame() == b""  # no PIN: real-time not configured, no robot call
        finally:
            await entry.stop(app)
    run(go())


def test_mqtt_probe_and_entity_owner_without_ha(tls_files, tmp_path):
    async def go():
        assert entry.mqtt_probe(wcfg()) is None
        probe = entry.mqtt_probe(wcfg(mqtt_host="127.0.0.1", mqtt_port=9))
        with pytest.raises(OSError):
            await probe()
        with pytest.raises(LookupError):  # no token: E13 fails closed
            await entry.entity_owner(wcfg(), DID)()
    run(go())


def test_map_request_sends_6_1_even_docked_and_feeds_the_reply_frame(tls_files, tmp_path, monkeypatch,
                                                                    ingress_is_loopback):
    calls = []
    reply = {"code": 0, "out": [{"piid": 1, "value": encode(frame(tail={"seg_inf": {"1": {}, "2": {}}}, map_id=9))}]}

    async def go():
        app = await entry.start(wcfg(tls_files), tmp_path, "127.0.0.1")

        async def provider_call(method, params, key=None, period=1.0):
            calls.append((method, params))
            return reply
        monkeypatch.setattr(app.ctx.commands, "provider_call", provider_call)
        app.robot.cache.update({(4, 25): (0, 0), (2, 1): (6, 0), (4, 1): (0, 0), (4, 7): (0, 0)})  # docked, no task
        try:
            port = app.web.sockets[0].getsockname()[1]
            hdr = {"Content-Type": "application/json"}
            status, _, body = await http_request(port, "POST", "/api/map/request", b"{}", hdr, tls=False)
            assert status == 200 and json.loads(body)["ok"] is True
            assert calls == [("action", {"siid": 6, "aiid": 1, "in": [{"piid": 2, "value": commands.MAP_REQUEST}]})]
            assert app.forward.live.map_id == 9 and app.ctx.map["map_id"] == 9
            reply["out"] = []
            status, _, body = await http_request(port, "POST", "/api/map/request", b"{}", hdr, tls=False)
            assert status == 502 and app.forward.live.map_id == 9
            assert (await http_request(port, "POST", "/api/map/request", b'{"a":1}', hdr, tls=False))[0] == 400
        finally:
            await entry.stop(app)
    run(go())


# ---- HA's broker from the Supervisor when mqtt_host is empty (config.yaml services: mqtt:want)

def test_mqtt_from_supervisor_fills_only_an_empty_host():
    cfg = Config(advertise_host="192.0.2.10", tls_cert_file="c", tls_key_file="k")
    svc = {"host": "core-mosquitto", "port": 1884, "ssl": False, "username": "u", "password": "p"}
    out = entry.mqtt_from_supervisor(cfg, svc, resolves=lambda h: True)
    assert (out.mqtt_host, out.mqtt_port, out.mqtt_username, out.mqtt_password) == ("core-mosquitto", 1884, "u", "p")
    # a host-network add-on may not resolve the service name: the broker's port published on the host
    assert entry.mqtt_from_supervisor(cfg, svc, resolves=lambda h: False).mqtt_host == "127.0.0.1"
    for bad in (None, {}, {"host": ""}, {"host": 5}, dict(svc, ssl=True)):  # no service, or TLS we cannot speak
        assert entry.mqtt_from_supervisor(cfg, bad, resolves=lambda h: True) is cfg
    mine = dataclasses.replace(cfg, mqtt_host="192.0.2.20")
    assert entry.mqtt_from_supervisor(mine, svc, resolves=lambda h: True) is mine


def test_album_export_wiring(tls_files, tmp_path, monkeypatch):
    """album_export with photo_export: a provider with an ingress-only debug route, its loop, and /api/state."""
    async def go():
        app = await entry.start(wcfg(tls_files, photo_export=True, album_export=True, album_iv="ab" * 16), tmp_path,
                                "127.0.0.1")
        try:
            assert app.album in app.ctx.providers and app.album.sink is app.photo_export
            assert app.store.album_enabled is True  # R22: the guard and the photo canary read it
            app.robot.firmware = "4.3.9_test"
            assert app.store.firmware() == "4.3.9_test"
            port = app.web.sockets[0].getsockname()[1]
            state = json.loads((await http_request(port, "GET", "/api/state", tls=False))[2])
            assert state["album_export"]["exported"] == 0 and state["album_export"]["halted"] is None
            hdr = {"Content-Type": "application/json"}
            assert (await http_request(port, "POST", "/debug/album", b"{}", hdr, tls=False))[0] == 403  # loopback
            monkeypatch.setattr(web, "INGRESS_PEERS", {"127.0.0.1"})
            status, _, body = await http_request(port, "POST", "/debug/album", b"{}", hdr, tls=False)
            assert status == 409 and "dock" in json.loads(body)["error"]  # no robot: never finished on the dock
        finally:
            await entry.stop(app)
    run(go())


def test_album_export_without_photo_export_does_not_run(tls_files, tmp_path):
    async def go():
        app = await entry.start(wcfg(tls_files, album_export=True), tmp_path, "127.0.0.1")
        try:
            assert app.store.album_enabled is False  # no photo_export, no album_iv: album requests refused
            port = app.web.sockets[0].getsockname()[1]
            state = json.loads((await http_request(port, "GET", "/api/state", tls=False))[2])
            assert state["album_export"] is None and app.album.sink is None
        finally:
            await entry.stop(app)
    run(go())


# ---------------------------------------------------------------- extra_robots: two robots, one add-on

DID_B = "1000000002"  # placeholder


def test_two_robots_on_one_add_on(tls_files, tmp_path, monkeypatch):
    extra = json.dumps([{"device_name": "Robot up", "device_ip": "127.0.0.1", "device_id": DID_B,
                         "device_model": "mova.vacuum.r2582c"}])
    serve, at_open = entry.uploads.serve, []

    async def spy(host, port, handler):  # the router as it stands when the upload port opens
        at_open.append(len(handler.handlers))
        return await serve(host, port, handler)
    monkeypatch.setattr(entry.uploads, "serve", spy)

    async def go():
        app = await entry.start(wcfg(tls_files, device_name="Robot down", extra_robots=extra, photo_export=False),
                                tmp_path, "127.0.0.1")
        try:
            [up] = app.extra
            assert (up.cfg.device_name, up.broker.did, app.broker.did) == ("Robot up", DID_B, DID)
            assert up.store.root == tmp_path / "robots" / "robot_up" and app.store.root == tmp_path
            assert up.robot.providers and up.ctx is not None and not up.cfg.hub
            bport = app.broker._server.sockets[0].getsockname()[1]
            stats = entry.BrokerStats(app)
            down = await Client.open(bport, f"device_{DID}")
            assert app.broker.robot_online and not up.broker.robot_online and not stats.robot_connected
            robot_up = await Client.open(bport, f"device_{DID_B}")
            assert robot_up.connack.return_code == 0 and up.broker.robot_online and stats.robot_connected
            # each robot's commands go to that robot only
            await robot_up.subscribe(f"/ctrl/{DID_B}/#")
            await down.subscribe(f"/ctrl/{DID}/#")
            up.broker.send_to_robot(f"/ctrl/{DID_B}/x", b"up")
            assert (await robot_up.recv()).payload == b"up"
            await down.nothing()
            # uploads from the extra robot's address reach its own handler
            req = SimpleNamespace(peer="127.0.0.1", method="GET", path="/")
            assert await app.uploads_router.handle(req) == (200, "ok", {"Allow": entry.uploads.ALLOW})
            assert app.uploads_router.handlers == [app.uploads_handler, up.uploads_handler]
            assert at_open == [2]  # the extra robot's handler was in before the port opened
            down.writer.close()
            robot_up.writer.close()
        finally:
            await entry.stop(app)
    run(go())


def test_one_robot_has_no_extras(tls_files, tmp_path):
    async def go():
        app = await entry.start(wcfg(tls_files), tmp_path, "127.0.0.1")
        try:
            assert app.extra == [] and len(app.broker._slots) == 1
            assert not (tmp_path / "robots").exists()
        finally:
            await entry.stop(app)
    run(go())


def test_hub_check_on_a_dreame_robot_uses_its_stun_address():
    stun = SimpleNamespace(robot_addr=None)
    app = SimpleNamespace(hub=SimpleNamespace(cfg=SimpleNamespace(xp2p_from_stun=True), stun=stun, broker=None))
    check = entry.HubCheck(app)
    assert check.xp2p_age is None  # not seen on STUN yet (#20)
    stun.robot_addr = ("192.0.2.5", 40000)
    assert check.xp2p_age == 0.0
    app.hub.cfg.xp2p_from_stun = False
    assert check.xp2p_age is None  # other robots: the reported xp2p info only
