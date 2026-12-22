"""Add-on entry point: python -m mova_local [options.json] [data dir].

Slice W of PHASE2 (§E W): setup mode, the providers, the embedded hub and DNS, the C3 binds, the setup routes.

Setup mode (D1): with no TLS files (option or /data/setup.json) only the web port, the pre-flight checks and (dns: on)
the DNS responder run; nothing robot-facing listens. The Broker and Robot objects exist but do not listen.

Listeners (C3), host network. `host` given (tests) binds every listener there instead:
    robot MQTT 19974 all | uploads 19980 advertise_host | API 13267 advertise_host, only with integration_api
    web 8099 loopback + the Supervisor network address when this host has it [inferred, Q6]
    hub 8883 all, STUN advertise_host, hub HTTP 127.0.0.1:18080 (hub.start_embedded) | DNS 53/udp advertise_host
    bind_host, when set, replaces advertise_host as the bind address of uploads, API and DNS, and when it is one
    address (not 0.0.0.0) of STUN and the gateway too (hub_bind_ip)

Setup routes (peer class "ingress", provider SetupRoutes):
    GET  /api/setup/preflight   {"ok": true, "checks": [Result.as_dict(), ...]} of the last preflight.run_all, run again on request at most
                                every PREFLIGHT_PERIOD s. Port results of the listeners this process holds come from
                                the check made before they bound (a re-check would read "in_use").
    POST /api/setup/restart     {} -> 200 {"ok": true, "restarting": true}; the Supervisor restarts this add-on a moment
                                after the answer went out. In plain Docker (MOVA_LOCAL_STANDALONE=1) the process ends itself
                                and the restart policy starts it again. Otherwise 503 without SUPERVISOR_TOKEN.
    POST /api/map/request       {} -> 6/1 through ctx.call, docked too (the built-in request_map skips docked); the
                                reply's I-frame (extras._iframe) becomes forward.live and ctx.map. 502 without one.
"""
import asyncio
import dataclasses
import functools
import ipaddress
import json
import logging
import math
import os
import signal
import socket
import sys
import time
from types import SimpleNamespace

from . import cloud_api, config, dnsd, extras, hass_ws, httpd, hub, mapdata, mapvault, preflight, provider, say
from . import album, cruise, gallery, mapedit, onboard, photo_export, rooms, settings, shortcuts, station, tasks, teasepet
from . import mqtt_codec as m
from . import cloud_relay, takephoto, uploads, vacuum_card, voices, web
from .ui import map as map_page
from .ui import setup as setup_page
from .broker import Broker, tls_context
from .camera import Camera, FillLight
from .commands import MAP_EDIT, MAP_PERIOD, MAP_REQUEST, REQUEST_MAP, RateLimited
from .discovery import BASE, Discovery, slug
from .forward import Forward
from .guard import DEBUG, Guard
from .robot import CORE as ROBOT_CORE, Robot
from .store import Store

log = logging.getLogger(__name__)

SUPERVISOR = "http://supervisor"  # Supervisor REST API (hassio_api); tests point it at a fake
SUPERVISOR_TIMEOUT = 10.0
INGRESS_RETRY = 10.0  # seconds between two asks for the ingress port
RESTART_DELAY = 0.5  # s: the answer goes out before the Supervisor stops this process
PREFLIGHT_PERIOD = 10.0
EDIT_REFRESH_DELAY = 2.0  # [inferred]: s after a 6/2 reply, so the frame asked for shows the edit
_HUB_DEFAULTS = {f.name: f.default for f in dataclasses.fields(hub.HubConfig) if f.default is not dataclasses.MISSING}
HUB_PORTS = ((_HUB_DEFAULTS["mqtt_port"], "tcp"), (_HUB_DEFAULTS["stun_port"], "udp"), (_HUB_DEFAULTS["flv_port"], "tcp"))
HUB_RT_URL = f"http://127.0.0.1:{_HUB_DEFAULTS['flv_port']}/live.flv"  # H1: rt_url default with the built-in hub
# DNS names of the video stack (VIDEO §5.3)
STUN_NAMES = ("stun.iotcloud.tencentiotcloud.com", "stun.iotcloud.tencentdevices.com", "iot-stun.tencentiotcloud.com")
GATEWAY_NAME = "ap-singapore.gateway.iotvideo.tencentcs.com"


def binds(cfg, host):
    """Bind address per listener (C3). host given: everything binds there (tests)."""
    if host is not None:
        return dict.fromkeys(("broker", "api", "uploads", "web", "hub_mqtt", "dns"), host)
    local = cfg.bind_host or cfg.advertise_host or None
    supervised = _token() is not None  # plain Docker: 172.30.32.1 may be a Docker bridge, never bound there
    supervisor = [web.SUPERVISOR_GATEWAY] if supervised and preflight.is_local(web.SUPERVISOR_GATEWAY) else []
    return {"broker": None, "api": local, "uploads": local, "web": ["127.0.0.1", *supervisor], "hub_mqtt": None,
            "dns": local}


def dns_names(cfg):
    names = [f"{cfg.robot_shard}.mt.{cfg.region}.{cfg.api_domain}"]
    if cfg.integration_api:
        names += integration_names(cfg)
    if cfg.hub and cfg.tx_product_key:
        names += [f"{cfg.tx_product_key.lower()}.ap-bangkok.iothub.tencentdevices.com", *STUN_NAMES, GATEWAY_NAME]
    return names


def integration_names(cfg):
    """The API name, and the name Tasshack v2.0.4+ connects its MQTT client to (it keeps only the port of bindDomain)."""
    return [f"{cfg.region}.{cfg.api_domain}", f"app.mt.{cfg.region}.{cfg.api_domain}"]


def dns_overrides(cfg):
    """The integration's names answer `integration_host`: that option exists because Home Assistant cannot reach
    advertise_host."""
    if not (cfg.integration_api and cfg.integration_host):
        return {}
    return {name: cfg.integration_host for name in integration_names(cfg)}


def hub_bind_ip(cfg):
    """bind_host for STUN and the gateway when it names one address: they need one, as our client's agent."""
    return "" if cfg.bind_host in ("", "0.0.0.0") else cfg.bind_host


def port_list(cfg, setup_mode):
    """(port, proto, bind host) of the listeners this start will open (D5 ports check); port 0 = any, left out."""
    adv = cfg.advertise_host
    local = cfg.bind_host or adv
    out = [(cfg.web_port, "tcp", "127.0.0.1")]
    if not setup_mode:
        out += [(cfg.broker_port, "tcp", ""), (cfg.upload_http_port, "tcp", local)]
        if cfg.integration_api:
            out.append((cfg.api_port, "tcp", local))
        if cfg.hub:
            agent = hub_bind_ip(cfg) or adv
            out += [(HUB_PORTS[0][0], "tcp", ""), (HUB_PORTS[1][0], "udp", agent),
                    (HUB_PORTS[2][0], "tcp", "127.0.0.1")]
            if cfg.hub_gateway != "off":
                out.append((cfg.hub_gateway_port, "tcp", agent))
    if cfg.dns == "on":
        out.append((53, "udp", local))
    return [p for p in out if p[0]]


# ---------------------------------------------------------------- Supervisor

def _token():
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    return token if say.TOKEN.fullmatch(token) else None


async def supervisor_restart():
    """Ask the Supervisor to restart this add-on (setup page, camera self-heal). Never logs the token."""
    token = _token()
    if token is None:
        log.warning("restart through the Supervisor not asked: no Supervisor token")
        return
    try:
        status, _ = await asyncio.wait_for(say.fetch(
            "POST", SUPERVISOR + "/addons/self/restart", b"", {"Authorization": f"Bearer {token}"}),
            SUPERVISOR_TIMEOUT)
        (log.info if status == 200 else log.warning)("restart asked of the Supervisor: %d", status)
    except (*say.ERRORS, TimeoutError) as e:
        log.warning("restart through the Supervisor failed: %s", type(e).__name__)


async def supervisor_get(path):
    """data of a Supervisor GET, or None (no token, error, not 200). Never logs the token or the body."""
    token = _token()
    if token is None:
        return None
    try:
        status, body = await asyncio.wait_for(
            say.fetch("GET", SUPERVISOR + path, b"", {"Authorization": f"Bearer {token}"}), SUPERVISOR_TIMEOUT)
        data = json.loads(body).get("data") if status == 200 else None
    except (*say.ERRORS, TimeoutError, AttributeError) as e:
        log.warning("Supervisor %s failed: %s", path, type(e).__name__)
        return None
    return data if isinstance(data, dict) else None


async def open_ingress(app, hosts, web_port, serve):
    """Open the page on the port the Supervisor picked for ingress (`ingress_port: 0`). Asks until it is known: without
    it the add-on's page does not open. An older config.yaml may still say 8099; web_port then answers already."""
    while True:
        port = (await supervisor_get("/addons/self/info") or {}).get("ingress_port")
        if type(port) is int and 0 < port < 65536:
            if port == web_port:
                return
            try:
                app.ingress = await serve(hosts, port)
                log.info("ingress page on port %d", port)
                return
            except OSError as e:
                log.warning("ingress port %d not opened: %s", port, type(e).__name__)
        else:
            log.warning("the Supervisor gave no ingress port: the page cannot open yet, asking again")
        await asyncio.sleep(INGRESS_RETRY)


def _resolves(host):
    try:
        socket.getaddrinfo(host, None)
        return True
    except (OSError, UnicodeError):
        return False


def mqtt_from_supervisor(cfg, svc, resolves=_resolves):
    """Empty mqtt_host: HA's broker from the Supervisor's mqtt service (services: mqtt:want), else cfg unchanged.
    A name this host-network container cannot resolve becomes 127.0.0.1: the broker add-on publishes its port on
    the host [inferred: Mosquitto's default port mapping]. The setup page's MQTT check shows whether it connects."""
    if cfg.mqtt_host or not isinstance(svc, dict) or not isinstance(svc.get("host"), str) or not svc["host"]:
        return cfg
    if svc.get("ssl") is True:  # the discovery client speaks plain MQTT only
        log.warning("Home Assistant's broker needs TLS: set mqtt_host to a plain MQTT listener")
        return cfg
    port = svc.get("port") if type(svc.get("port")) is int else cfg.mqtt_port
    host = svc["host"] if resolves(svc["host"]) else "127.0.0.1"
    user, password = svc.get("username"), svc.get("password")
    log.info("mqtt_host not set: using Home Assistant's broker %s:%d from the Supervisor", host, port)
    return dataclasses.replace(cfg, mqtt_host=host, mqtt_port=port, mqtt_username=user if isinstance(user, str) else "",
                               mqtt_password=password if isinstance(password, str) else "")


def primary_ipv4(info):
    """The first IPv4 of the primary interface in a Supervisor /network/info answer [inferred shape], or None."""
    for iface in info.get("interfaces") or []:
        if isinstance(iface, dict) and iface.get("primary"):
            for addr in ((iface.get("ipv4") or {}).get("address") or []):
                try:
                    return str(ipaddress.IPv4Interface(str(addr)).ip)
                except ValueError:
                    continue
    return None


async def find_advertise_host():
    """D1: Supervisor network info first, else the default-route address. Shown on the page for confirmation."""
    info = await supervisor_get("/network/info")
    return (primary_ipv4(info) if info else None) or preflight.discover_advertise_host() or ""


# ---------------------------------------------------------------- map model (F5, F6, F7)

def map_model(old, frame):
    """ctx.map after one live frame: an I-frame replaces the model; another frame type updates only what it carries.
    shortcut: a P-frame tail is taken as "the keys that changed" [inferred]; replace if live shows full tails."""
    new = mapdata.from_frame(frame)
    if old is None or frame.frame_type == ord("I"):
        return new
    out = dict(old, map_id=new["map_id"])
    for key, value in new.items():
        if key == "raw":
            out[key] = {**(old.get("raw") or {}), **(value or {})}
        elif key == "rooms":
            out[key] = value or old[key]
        elif key == "sequence":
            out[key] = value if value.get("form") is not None else old[key]
        elif isinstance(value, dict) and isinstance(old.get(key), dict):
            out[key] = {**old[key], **{k: v for k, v in value.items() if v is not None}}
        elif value is not None:
            out[key] = value
    return out


class MapContext(provider.Context):
    """provider.Context plus the map refresh after a 6/2 edit reply (F6 overlay, F5 next edit): on_map_edit() is
    called (sync) after every 6/2 call that answered code 0."""
    on_map_edit = staticmethod(lambda: None)

    async def call(self, method, params, key=None, period=1.0):
        result = await super().call(method, params, key, period)
        if method == "action" and isinstance(params, dict) and (params.get("siid"), params.get("aiid")) == MAP_EDIT \
                and isinstance(result, dict) and result.get("code", 0) == 0:
            self.on_map_edit()
        return result


async def request_frame(app, key):
    """One 6/1 through ctx.call, docked too (the built-in request_map skips docked, ENTITIES §6.4); the reply's
    I-frame (extras._iframe: out piid 1, or the upload named by piid 3) becomes forward.live and ctx.map."""
    started = time.time()
    result = await app.ctx.call("action", {"siid": REQUEST_MAP[0], "aiid": REQUEST_MAP[1], "in": [
        {"piid": 2, "value": MAP_REQUEST}]}, key=key, period=MAP_PERIOD)
    frame = await app.extras._iframe(result, started)
    if frame is not None:
        app.take_frame(frame)
    return frame


def map_request(app):
    """The POST /api/map/request handler of one robot (app: the app, or an extra robot's namespace)."""
    async def handler(ctx, req, body):
        if body:
            return 400, {"ok": False, "error": "send {}"}, {}
        frame = await request_frame(app, ("map_request",))
        if frame is None:
            return 502, {"ok": False, "error": "the robot sent no map frame"}, {}
        return 200, {"ok": True, "map_id": frame.map_id, "frame_id": frame.frame_id}, {}
    return handler


# ---------------------------------------------------------------- preflight adapters (O1)

class BrokerStats:
    """preflight.BrokerStats over the S0 counters, filtered to the robot's peer: device_ip when pinned, else the peer
    of the first robot CONNECT, else every peer (only the robot dials 19974 while integration_api is off).
    With extra_robots: connected when every robot is; the counters are those of the robots still missing."""

    def __init__(self, app):
        self.app = app

    def _rows(self):
        counters = self.app.broker.peer_counters()
        ip = self.app.cfg.device_ip or self.app.robot_peer
        extra = getattr(self.app, "extra", ())
        if not extra:
            return [counters.get(ip, {})] if ip else list(counters.values())
        robots = [(ip, self.app.broker.robot_online)] + [(x.cfg.device_ip, x.broker.robot_online) for x in extra]
        waiting = [i for i, online in robots if not online] or [i for i, _ in robots]
        return [counters.get(i, {}) for i in waiting] if all(waiting) else list(counters.values())

    @property
    def tcp_accepted(self):
        return sum(r.get("tcp_accepted", 0) for r in self._rows())

    @property
    def tls_failed(self):
        return sum(r.get("tls_failed", 0) for r in self._rows())

    @property
    def robot_connected(self):
        return self.app.broker.robot_online and all(x.broker.robot_online for x in getattr(self.app, "extra", ()))


class HubCheck:
    """preflight.HubStatus over the embedded hub."""

    def __init__(self, app):
        self.app = app

    @property
    def psk_self_test(self):
        status = self.app.hub.status
        if "self-test" in status.line:
            return False
        return None if "invalid hub option" in status.line else True  # the parts bind only after the self-test

    @property
    def connect_age(self):
        # shortcut: 0 while an SDK session is open, the hub keeps no CONNECT time; add one to TxBroker if needed
        broker = self.app.hub.broker
        return 0.0 if broker is not None and any(s.client_id for s in broker._sessions) else None

    @property
    def xp2p_age(self):
        hub = self.app.hub
        if hub.cfg.xp2p_from_stun:  # Dreame: never reported; built from the robot's STUN address (#13, #20)
            return 0.0 if hub.stun is not None and hub.stun.robot_addr is not None else None
        return hub.broker.age() if hub.broker is not None else None

    async def pull_frame(self):
        return await self.app.camera.pull_frame()


def mqtt_probe(cfg):
    """preflight mqtt_probe for HA's broker, or None when none is configured."""
    if not cfg.mqtt_host:
        return None

    async def probe():
        r, w = await asyncio.wait_for(asyncio.open_connection(cfg.mqtt_host, cfg.mqtt_port), 5.0)
        try:
            w.write(m.build_connect(f"{BASE}_preflight", cfg.mqtt_username or None, cfg.mqtt_password or None, 10))
            buf, packets = b"", []
            while not packets:
                data = await asyncio.wait_for(r.read(4096), 5.0)
                if not data:
                    raise ConnectionResetError("closed before CONNACK")
                packets, buf = m.parse(buf + data)
            code = packets[0].return_code if isinstance(packets[0], m.Connack) else 255
            if code == 0:
                w.write(m.build_publish(f"{BASE}/preflight", b"ok") + m.build_disconnect())
                await w.drain()
            return code
        finally:
            w.close()
    return probe


def entity_owner(cfg, did):
    """preflight entity_owner (E13): None when sensor.<P>_state is free or ours, else the holding platform."""
    async def owner():
        token = say.ha_token()
        if token is None:
            raise LookupError("no Home Assistant token")
        msg = await hass_ws.call(say.HA_WS, token, {"type": "config/entity_registry/get",
                                                "entity_id": f"sensor.{slug(cfg.device_name)}_state"})
        entry, error = msg.get("result"), msg.get("error")
        if msg.get("success") is True and isinstance(entry, dict):
            ours = entry.get("platform") == "mqtt" and entry.get("unique_id") == f"{BASE}_{did}_state"
            return None if ours else str(entry.get("platform") or "unknown")
        if msg.get("success") is False and isinstance(error, dict) and error.get("code") == "not_found":
            return None
        raise LookupError("no usable answer")
    return owner


def entity_owners(app):
    """entity_owner for every robot: the first platform holding one of their sensor.<P>_state, else None."""
    owners = [entity_owner(app.cfg, app.broker.did)] + [entity_owner(x.cfg, x.broker.did)
                                                         for x in getattr(app, "extra", ())]
    if len(owners) == 1:
        return owners[0]

    async def owner():
        for one in owners:
            held = await one()
            if held is not None:
                return held
        return None
    return owner


async def run_preflight(app):
    """(preflight.Context, [Result.as_dict()]) for the page."""
    cfg = app.cfg
    ctx = preflight.Context(
        advertise_host=cfg.advertise_host, broker_port=cfg.broker_port, vendor_port=cfg.vendor_broker_port,
        entity_id_check=cfg.entity_id_check, ports=[p for p in app.ports if (p[0], p[1]) not in app.held],
        bind_host=cfg.bind_host, dns_names=dns_names(cfg), dns_overrides=dns_overrides(cfg), cert_file=cfg.tls_cert_file,
        key_file=cfg.tls_key_file, api_cert_file=cfg.api_tls_cert_file if cfg.integration_api else "",
        api_key_file=cfg.api_tls_key_file, resolver=cfg.dns_check_resolver or None, vendor=cfg.vendor,
        broker_stats=None if app.setup_mode else BrokerStats(app), mqtt_probe=mqtt_probe(cfg),
        entity_owner=entity_owners(app), hub=HubCheck(app) if app.hub is not None else None)
    busy = app.camera.viewers > 0
    results = await preflight.run_all(ctx)
    held = [r for r in app.port_results if (r.detail.get("port"), r.detail.get("proto")) in app.held]
    i = next((k for k, r in enumerate(results) if r.id == "advertise_host"), len(results))
    results[i:i] = held
    out = [r.as_dict() for r in results]
    if busy:  # Q15: no frame was pulled while someone watches; keep the last video result instead
        last = {r["id"]: r for r in app.setup_routes.results}
        out = [last.get("video", r) if r["id"] == "video" else r for r in out if r["id"] != "video" or "video" in last]
    return ctx, out


class SetupRoutes:
    name = "setup"
    poll = ()
    commands = {}
    send_commands = {}

    def __init__(self, app):
        self.app, self.results, self.at = app, [], -math.inf
        self._lock = asyncio.Lock()
        self._tasks = set()
        self.routes = {("GET", "/api/setup/preflight"): (self._preflight, "ingress"),
                       ("POST", "/api/setup/restart"): (self._restart, "ingress"),
                       ("POST", "/api/map/request"): (map_request(app), "ingress")}

    def configs(self, ctx):
        return ()

    def states(self, ctx):
        return {}

    async def _preflight(self, ctx, req, body):
        async with self._lock:
            loop = asyncio.get_running_loop()
            if loop.time() - self.at >= PREFLIGHT_PERIOD:
                _, self.results = await run_preflight(self.app)
                self.at = loop.time()
        return 200, {"ok": True, "checks": self.results, "dns_names": dns_names(self.app.cfg),
                     "dns_overrides": dns_overrides(self.app.cfg)}, {}

    async def _restart(self, ctx, req, body):
        if body:
            return 400, {"ok": False, "error": "send {}"}, {}
        token = _token()
        if token is None and os.environ.get("MOVA_LOCAL_STANDALONE") == "1":
            # plain Docker: the container's restart policy starts it again
            asyncio.get_running_loop().call_later(RESTART_DELAY, os.kill, os.getpid(), signal.SIGTERM)
            log.info("restart requested from the setup page")
            return 200, {"ok": True, "restarting": True}, {}
        if token is None:
            return 503, {"ok": False, "error": "no Supervisor token: restart the add-on from its page"}, {}

        async def later():
            await asyncio.sleep(RESTART_DELAY)
            await supervisor_restart()
        task = asyncio.get_running_loop().create_task(later())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        log.info("add-on restart requested from the setup page")
        return 200, {"ok": True, "restarting": True}, {}


# ---------------------------------------------------------------- hub and DNS

async def start_hub(cfg, bind, state=""):
    """hub.start_embedded with the add-on options; never raises (a bad option shows as a failed status)."""
    try:
        secret = hub.decode_secret(cfg.tx_device_secret, cfg.hub_stock_licence)
    except hub.HubConfigError:
        secret = b""  # start_embedded then fails by name ("secret"), never by value
    hcfg = hub.HubConfig(product_key=cfg.tx_product_key, device_name=cfg.tx_device_name, device_secret_file="",
                         stun_ips=[cfg.advertise_host], device_ip=cfg.device_ip, passthrough=cfg.hub_passthrough,
                         log_level=cfg.log_level, xp2p_from_stun=cfg.vendor == "dreame",
                         gateway=cfg.hub_gateway, gateway_port=cfg.hub_gateway_port, gateway_state=state,
                         bind_ip=hub_bind_ip(cfg), stock_licence=cfg.hub_stock_licence)
    return await hub.start_embedded(hcfg, secret, mqtt_host=bind)


async def _restart_hub(app, ip, bind):
    """H1: the hub reads device_ip once; the first robot CONNECT gives it, so the hub starts again with it."""
    await app.hub.stop()
    app.hub = await start_hub(dataclasses.replace(app.cfg, device_ip=ip), bind, app.hub_state)


async def start_dns(cfg, names, bind):
    try:
        return await dnsd.start(names, cfg.advertise_host, bind, overrides=dns_overrides(cfg)), None
    except (OSError, ValueError) as e:  # port 53 taken, or no IPv4 advertise_host: the add-on stays up
        log.error("built-in DNS not started: %s", type(e).__name__)
        return None, type(e).__name__


# ---------------------------------------------------------------- one robot's live map, more robots

def _live_map(owner, forward, broker, tasks):
    """owner.take_frame, the map refresh after a 6/2 edit and the live-frame hook of one robot (F5, F6, F7): a new live
    frame becomes forward.live and owner.ctx.map. owner is the app (first robot) or an extra robot's namespace."""
    last = [None]

    def take_frame(frame):
        """A new live frame: forward.live and ctx.map (F5, F6, F7 read them)."""
        forward.live = last[0] = frame
        try:
            owner.ctx.map = map_model(owner.ctx.map, frame)
        except Exception as e:  # robot data: a frame the model cannot read must not stop the broker
            log.warning("map model not updated: %s", type(e).__name__)
    owner.take_frame = take_frame

    async def refresh_after_edit():
        await asyncio.sleep(EDIT_REFRESH_DELAY)
        try:
            await request_frame(owner, ("map_refresh",))  # own rate key: the page's button is not answered 429
        except (RateLimited, *web.ROBOT_ERRORS) as e:
            log.info("map refresh after an edit: %s", type(e).__name__)

    def on_map_edit():
        task = asyncio.get_running_loop().create_task(refresh_after_edit())
        tasks.add(task)
        task.add_done_callback(tasks.discard)
    owner.ctx.on_map_edit = on_map_edit

    def on_publish(topic, payload):  # registered after Forward's: forward.live is this push's frame
        if forward.live is not None and forward.live is not last[0]:
            take_frame(forward.live)
    broker.on_robot_publish(on_publish)
    return take_frame


def robot_store(root, cfg):
    """An extra robot's own /data folder (DID, events, uploads, map vault): /data/robots/<device_name as in its
    entity ids>. Renaming the robot starts a new folder."""
    return Store(os.path.join(root, "robots", config._slug(cfg.device_name)))


def _extra_robot(app, cfg, store, setup_mode):
    """One extra robot's parts on its own BrokerView of the shared broker: robot, map, uploads, every provider that
    gives Home Assistant entities, the map page's routes, photo export. The setup page, the hub, the album export, TTS and the integration
    API stay with the first robot (config.robot_configs)."""
    did = cfg.device_id or store.did()  # R7: configured, else persisted on first sight
    broker = app.broker.add_robot(did, cfg.device_ip, learn_did=None if cfg.device_id else store.set_did)
    store.album_enabled = False  # R22: the album export is the first robot's only
    guard = Guard(store, advertise_host=cfg.advertise_host, upload_port=cfg.upload_http_port)
    robot = Robot(broker, guard, cfg)
    robot.firmware, robot.remember_firmware = store.last_firmware() or None, store.remember_firmware
    store.firmware = lambda: robot.firmware  # R22: pwd_proven holds for this firmware only
    camera = Camera(robot, store, cfg.camera_pin, cfg.rt_url)
    forward = Forward(broker, store, cfg.device_uid, cfg.device_model, cfg.region, robot.cache)
    robot.on_properties(forward.push_properties)
    robot.on_event(store.append_event)
    robot.on_event(forward.on_event)
    vault = mapvault.Vault(store)
    sel = functools.partial(rooms.selected_map_id, forward.saved_map_file)
    model = functools.partial(rooms.selected_model, forward.saved_map_file)
    edit = mapedit.MapEdit(guard, store, vault, forward.saved_map_file, lambda: forward.live, cfg.advertise_host,
                           cfg.upload_http_port, destructive_enabled=cfg.map_destructive)
    # start()'s providers in the same order (on a shared suffix the first provider wins), without the setup ones
    providers = [
        tasks.Tasks(),
        station.Station(robot, store),
        settings.Settings(cfg.device_model),
        robot_gallery := gallery.Gallery(store, forward.saved_map_file, cfg.obstacle_photos),
        rooms.Rooms(store, sel, model, cfg.device_name),
        edit,
        page := map_page.MapPage(forward.saved_map_file, lambda: forward.live, lambda: edit.destructive_enabled,
                                 forward, robot_gallery, cfg.device_name),  # served as ?robot=<device_name> (#55)
        shortcuts.Shortcuts(guard, store, sel, model),
        cruise.Cruise(sel),
        extras.Schedules(sel),
        FillLight(camera),
        teasepet.TeasePet(),
        takephoto.TakePhoto(camera, lambda: robot.connected_at, None),
    ]
    robot.providers = tuple(providers)
    x = SimpleNamespace(cfg=cfg, store=store, broker=broker, guard=guard, robot=robot, camera=camera, forward=forward,
                        ctx=MapContext(robot, providers), discovery=None, photo_export=None)
    page.routes["POST", "/api/map/request"] = map_request(x), "ingress"
    take_frame = _live_map(x, forward, broker, app.tasks)
    x.uploads_handler = uploads.Uploads(store, cfg.device_ip, vault=vault, on_frame=take_frame)
    x.extras = extras.Extras(robot, store, map_id=sel)
    x.extras.live = lambda: forward.live
    if cfg.photo_export and not setup_mode:
        x.photo_export = photo_export.PhotoExport(
            store, robot_gallery, cfg.photo_export_dir, online=lambda: broker.robot_online, saved=forward.saved_map,
            connected_at=lambda: robot.connected_at, request_map=functools.partial(request_frame, x, ("photo_export",)))
        task = asyncio.get_running_loop().create_task(x.photo_export.run(x.ctx))
        app.tasks.add(task)
        task.add_done_callback(app.tasks.discard)
    log.info("extra robot added: %s", cfg.device_name)
    return x


# ---------------------------------------------------------------- start and stop

async def start(cfg, root, host=None):
    """Build and start every listener. Returns a namespace of the parts. host: bind everything there (tests)."""
    store = Store(root)
    options = cfg  # raw add-on options: onboard tells an option apart from a setup.json value
    cfg = onboard.apply(options, store)
    if host is None and _token() is None:  # no Supervisor; before anything listens (tests pass host)
        standalone = os.environ.get("MOVA_LOCAL_STANDALONE") == "1"  # set by the root Dockerfile only
        web.without_supervisor(standalone)
        log.warning("no Supervisor token: 172.30.32.x not trusted; %s (docs/DOCKER.md)",
                    "the page accepts loopback with a loopback Host only" if standalone
                    else "setup page routes refused (MOVA_LOCAL_STANDALONE not set)")
    if cfg.ha_url or cfg.ha_token:
        if _token() is not None:
            log.warning("ha_url and ha_token ignored: the Supervisor's Home Assistant API is used")
        elif error := say.use_home_assistant(cfg.ha_url, cfg.ha_token):
            log.error("ha_url and ha_token ignored: %s", error)
        else:
            log.info("Home Assistant API at %s (ha_url, no Supervisor)", cfg.ha_url)
    if not cfg.entity_id_check:
        log.warning("entity_id_check is off: entity ids are published without asking Home Assistant (E13)")
    setup_mode = not (cfg.tls_cert_file and cfg.tls_key_file)
    tls = None if setup_mode else tls_context(cfg.tls_cert_file, cfg.tls_key_file)  # raises before anything listens
    api_tls = tls
    if not setup_mode and cfg.integration_api and cfg.api_tls_cert_file:
        try:
            api_tls = tls_context(cfg.api_tls_cert_file, cfg.api_tls_key_file)
        except OSError as e:  # ssl.SSLError is one too; its own text names no option
            raise config.ConfigError(f"api_tls_cert_file, api_tls_key_file: cannot be loaded ({type(e).__name__})") from None
    if not cfg.advertise_host:
        cfg = dataclasses.replace(cfg, advertise_host=await find_advertise_host())
        log.info("advertise_host not set: using %s (confirm it on the setup page)", cfg.advertise_host or "none")
    if host is None:  # also in the log: a failed bind below ends the start before the setup page is up
        check = await preflight.check_advertise_host(cfg.advertise_host, cfg.bind_host, cfg.hub)
        if not check.ok:
            log.error("%s", check.message)
    if cfg.hub and cfg.hub_gateway != "off" and cfg.hub_gateway_port != 80:
        log.warning("hub_gateway_port is %d, but the robot always calls port 80: the router must forward port 80 to it",
                    cfg.hub_gateway_port)
    if not cfg.mqtt_host:
        cfg = await asyncio.to_thread(mqtt_from_supervisor, cfg, await supervisor_get("/services/mqtt"))
    if cfg.hub and not cfg.rt_url:
        cfg = dataclasses.replace(cfg, rt_url=HUB_RT_URL)
    if cfg.ledger_import_file:  # before anything listens, so no 4/6 can precede it (R3)
        added = store.ledger_import(cfg.ledger_import_file)
        log.info("ledger import: %d new paths", added)
    where = binds(cfg, host)
    app = SimpleNamespace(cfg=cfg, store=store, setup_mode=setup_mode, hub=None, dns=None, dns_error=None,
                          api_server=None, uploads=None, uploads_handler=None, discovery=None, robot_peer=None,
                          held=set(), tasks=set(), ingress=None, photo_export=None, album=None, take_photo=None)
    app.ports = port_list(cfg, setup_mode)
    app.port_results = await preflight.check_ports(app.ports)  # O1: before our own listeners hold them

    did = cfg.device_id or store.did()  # R7: configured, else persisted on first sight
    app.broker = broker = Broker(did, cfg.device_ip, learn_did=None if cfg.device_id else store.set_did,
                                 integration_api=cfg.integration_api)
    # R22: the guard and the photo canary read it; the album export runs only with photo_export, outside setup mode
    store.album_enabled = bool(cfg.album_export and cfg.album_iv and cfg.photo_export and not setup_mode)
    app.guard = guard = Guard(store, advertise_host=cfg.advertise_host, upload_port=cfg.upload_http_port)
    app.robot = robot = Robot(broker, guard, cfg)
    robot.firmware, robot.remember_firmware = store.last_firmware() or cfg.robot_firmware or None, store.remember_firmware
    store.firmware = lambda: robot.firmware  # R22: pwd_proven holds for this firmware only
    app.camera = camera = Camera(robot, store, cfg.camera_pin, cfg.rt_url)  # checks rt_url before anything listens
    camera.heal = supervisor_restart if _token() else None  # Docker: no Supervisor, no self-heal
    if cfg.vendor == "dreame" and cfg.tx_product_key and cfg.tx_device_name:
        camera.tx_channel = f"{cfg.tx_product_key}/{cfg.tx_device_name}"
    app.forward = forward = Forward(broker, store, cfg.device_uid, cfg.device_model, cfg.region, robot.cache)
    robot.on_properties(forward.push_properties)
    robot.on_event(store.append_event)  # the one place events are persisted (HA-INTEGRATION §6)
    robot.on_event(forward.on_event)
    vault = mapvault.Vault(store)
    app.setup_routes = SetupRoutes(app)
    sel = functools.partial(rooms.selected_map_id, forward.saved_map_file)  # selected map id (PLAN3 slice B)
    edit = mapedit.MapEdit(guard, store, vault, forward.saved_map_file, lambda: forward.live, cfg.advertise_host,
                           cfg.upload_http_port, destructive_enabled=cfg.map_destructive)
    providers = [
        tasks.Tasks(),
        station.Station(robot, store),  # before settings: on a shared suffix the first provider wins (provider.py)
        settings.Settings(cfg.device_model),
        app_gallery := gallery.Gallery(store, forward.saved_map_file, cfg.obstacle_photos),
        rooms.Rooms(store, sel, functools.partial(rooms.selected_model, forward.saved_map_file),  # nsm: map id, /9
                    cfg.device_name),
        edit,
        onboard.Onboard(store, options, camera=camera),  # the camera PIN routes (PLAN3 slice D)
        app.setup_routes,
        setup_page.SetupPage(),  # O4: "/", "/setup", "/setup.css", "/setup.js" (ingress)
        map_page.MapPage(forward.saved_map_file, lambda: forward.live, lambda: edit.destructive_enabled, forward,
                         app_gallery, cfg.device_name),  # F8
        shortcuts.Shortcuts(guard, store, sel, functools.partial(rooms.selected_model, forward.saved_map_file)),  # PLAN3: shortcut edits (4/8), cruise schedules (8.5)
        cruise.Cruise(sel),
        extras.Schedules(sel),  # GET /api/schedules for the map page (8.2)
        FillLight(camera),  # PLAN3: fill light (10001/3), tease-pet sounds (7/2)
        teasepet.TeasePet(),
        relay := cloud_relay.CloudRelay(broker, robot, store, f"{cfg.robot_shard}.mt.{cfg.region}.{cfg.api_domain}",
                                        cfg.vendor_broker_port, ROBOT_CORE, cfg.device_uid),
    ]
    card = None
    if cfg.external_app:
        card = vacuum_card.VacuumCard(robot, store, forward, edit, lambda: request_frame(app, ("card",)), cfg.device_model)
        providers.append(card)
    if cfg.album_export:  # a provider for its debug route; its loop starts below, with photo_export (R22)
        app.album = album.AlbumExport(robot, guard, store, cfg.photo_export_dir, cfg.album_iv,
                                      online=lambda: broker.robot_online,
                                      connected_at=lambda: robot.connected_at)
        providers.append(app.album)
    app.take_photo = takephoto.TakePhoto(camera, lambda: robot.connected_at, app.album)  # VIDEO.md §6
    providers.append(app.take_photo)
    robot.providers = tuple(providers)
    app.ctx = ctx = MapContext(robot, providers)
    app.api = cloud_api.CloudApi(cfg, broker, robot, forward, store)

    take_frame = _live_map(app, forward, broker, app.tasks)
    if card is not None:
        broker.on_robot_publish(card.on_publish)

    def on_robot_peer(ip):
        app.robot_peer = ip
        if app.hub is not None and not cfg.device_ip:
            task = asyncio.get_running_loop().create_task(_restart_hub(app, ip, where["hub_mqtt"]))
            app.tasks.add(task)
            task.add_done_callback(app.tasks.discard)
    broker.on_robot_peer(on_robot_peer)
    # extra robots' slots exist before the listener opens, so no robot is refused while start() runs
    app.extra = [_extra_robot(app, xcfg, robot_store(root, xcfg), setup_mode)
                 for xcfg in config.robot_configs(cfg)[1:]]

    if not setup_mode:
        await broker.start(where["broker"], cfg.broker_port, tls)  # R11: listen on the robot's port directly
        app.held.add((cfg.broker_port, "tcp"))
        if cfg.integration_api:  # C3: no 13267 while it is off
            app.api_server = await cloud_api.serve(where["api"], cfg.api_port, app.api, api_tls)
            app.held.add((cfg.api_port, "tcp"))
        app.uploads_handler = uploads.Uploads(store, cfg.device_ip, vault=vault, on_frame=take_frame)
        app.uploads_handler.on_stored = relay.on_stored
        app.uploads_router = uploads.Router(app.uploads_handler)
        for x in app.extra:  # before the port opens, so no extra robot's upload reaches the first robot's handler
            app.uploads_router.add(x.uploads_handler)
        app.uploads = await uploads.serve(where["uploads"], cfg.upload_http_port, app.uploads_router)  # plain HTTP
        app.held.add((cfg.upload_http_port, "tcp"))
        if cfg.hub:
            app.hub_state = os.path.join(root, "hub_gateway_on")  # VIDEO §5.8: the robot holds our gateway setting
            app.hub = await start_hub(cfg, where["hub_mqtt"], app.hub_state)
            if app.hub.status.state == "running":
                app.held |= set(HUB_PORTS) | ({(cfg.hub_gateway_port, "tcp")} if app.hub.gw is not None else set())
    if cfg.dns == "on":
        app.dns, app.dns_error = await start_dns(cfg, [] if setup_mode else dns_names(cfg), where["dns"])
        if app.dns is not None:
            app.held.add((53, "udp"))
    app.extras = extras.Extras(robot, store, map_id=sel)  # without map_id room schedules answer 409
    app.extras.live = lambda: getattr(getattr(app, "forward", None), "live", None)  # mop again, robot docked
    if card is not None:
        card.extras = app.extras
    app.relay = relay
    app.say = say.Say(camera)

    if cfg.photo_export and not setup_mode:
        app.photo_export = photo_export.PhotoExport(
            store, app_gallery, cfg.photo_export_dir, online=lambda: broker.robot_online, saved=forward.saved_map,
            connected_at=lambda: robot.connected_at,
            request_map=functools.partial(request_frame, app, ("photo_export",)))
        task = asyncio.get_running_loop().create_task(app.photo_export.run(ctx))
        app.tasks.add(task)
        task.add_done_callback(app.tasks.discard)
    if app.album is not None and app.photo_export is not None:
        app.album.sink = app.photo_export  # shared "Last photo" image and "Photo" event
        task = asyncio.get_running_loop().create_task(app.album.run(ctx))
        app.tasks.add(task)
        task.add_done_callback(app.tasks.discard)
    elif app.album is not None:
        log.warning("album_export needs photo_export on (and a TLS pair): album export is not running")

    robots = {cfg.device_name: None, **{x.cfg.device_name: (x.ctx, x.extras) for x in app.extra}}

    def state():
        return {**robot.state(), "robot": cfg.device_name, "robots": list(robots), "setup_mode": setup_mode,
                "photo_export": app.photo_export.status() if app.photo_export is not None else None,
                "album_export": app.album.status() if app.album is not None and app.album.sink is not None else None,
                "take_photo": app.take_photo.status() if app.take_photo is not None else None,
                "hub": app.hub.status.as_dict() if app.hub is not None else None,
                "dns": None if cfg.dns != "on" else {"running": app.dns is not None, "error": app.dns_error,
                                                     "seen": app.dns.seen() if app.dns is not None else []}}
    # the debug endpoint gets robot.call with the DEBUG origin fixed here, never the broker (RULES §4).
    # inferred: a debug get is one raw call (no blocks of 12, no cache update, no push to the integration)
    def serve_page(hosts, port):
        return web.serve(hosts, port, state,
                         lambda method, params: robot.call(method, params, web.COMMAND_TIMEOUT, DEBUG),
                         camera, app.extras, app.say, forward.saved_map_file, ctx=ctx, device_ip=cfg.device_ip,
                         robots=robots)
    app.web = await serve_page(where["web"], cfg.web_port)
    app.held.add((cfg.web_port, "tcp"))
    if host is None and web.SUPERVISOR_GATEWAY in where["web"]:
        task = asyncio.get_running_loop().create_task(
            open_ingress(app, [web.SUPERVISOR_GATEWAY], cfg.web_port, serve_page))
        app.tasks.add(task)
        task.add_done_callback(app.tasks.discard)
    if cfg.mqtt_host and not setup_mode:  # RULES §2: empty = no discovery entities
        app.discovery = Discovery(cfg, broker, robot, store, app.extras, voices.Voices(robot, cfg), forward, ctx=ctx,
                                  photos=app.photo_export)
        app.extras.rooms = app.discovery._room_ids  # F9: room schedules need the map's room ids
        app.discovery.start()
    for x in app.extra:
        if cfg.mqtt_host and not setup_mode:
            x.discovery = Discovery(x.cfg, x.broker, x.robot, x.store, x.extras, voices.Voices(x.robot, x.cfg),
                                    x.forward, ctx=x.ctx, photos=x.photo_export)
            x.extras.rooms = x.discovery._room_ids
            x.discovery.start()
    return app


async def stop(app):
    await app.say.stop()  # its shielded intercom end and viewer close run before the camera stops
    await app.camera.stop()  # before the broker: its final interupt must still reach the robot (R8)
    for x in getattr(app, "extra", ()):
        await x.camera.stop()
        if x.discovery is not None:
            await x.discovery.stop()
        else:
            await x.ctx.commands.stop()
    if app.discovery is not None:
        await app.discovery.stop()
    else:
        await app.ctx.commands.stop()
    await app.relay.stop()
    for task in list(app.tasks):
        task.cancel()
    await asyncio.gather(*app.tasks, return_exceptions=True)
    for server in (app.web, app.ingress, app.uploads, app.api_server):
        if server is not None:
            await httpd.stop(server)
    if app.hub is not None:
        await app.hub.stop()
    if app.dns is not None:
        app.dns.stop()
    await app.broker.stop()


async def main(options="/data/options.json", root="/data"):
    cfg = config.load(options)
    logging.basicConfig(level=cfg.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = await start(cfg, root)
    done = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):  # Supervisor stops add-ons with SIGTERM
        loop.add_signal_handler(sig, done.set)
    await done.wait()
    await stop(app)


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:3]))
