"""Add-on options (RULES §2, without upload_https_port / upload_scheme) as a frozen dataclass."""
import dataclasses
import ipaddress
import json
import os
import re
from dataclasses import dataclass, field

_REQUIRED = object()
_TOPIC_UNSAFE = re.compile(r"[/+#\x00]")
_DID = re.compile(r"-?[0-9]+")  # a DID can be negative (issue #1)
_HOST_PORT = re.compile(r"[A-Za-z0-9.-]+:([0-9]{1,5})")  # hub_passthrough: host:port (PHASE2 C4)
# The vendor cloud the robot and the integration were paired with (PROTOCOL §1): (API domain, robot shard, discovery
# manufacturer, broker port seen so far). API host <region>.<domain>, robot broker <shard>.mt.<region>.<domain>. The
# built-in DNS log (seen()) shows the name a robot really asks for. The port is only a preflight hint: broker_port
# decides (Dreame 19973: r2489k, r9538a, r9434j, r9419h, r2338a, r2449a, user reports in issues #2, #6, #10).
VENDORS = {"mova": ("iot.mova-tech.com", "20000", "MOVA", 19974),
           "dreame": ("iot.dreame.tech", "10000", "Dreame", 19973)}


class ConfigError(ValueError):
    pass


def _opt(kind, default=_REQUIRED, secret=False):
    # kind: "str" (non-empty), "str?" (may be empty), "port", "bool", or a tuple of choices.
    kw = {"metadata": {"kind": kind, "required": default is _REQUIRED}, "repr": not secret}
    return field(**kw) if default is _REQUIRED else field(default=default, **kw)


@dataclass(frozen=True)
class Config:
    # PHASE2 D1: optional; empty starts the add-on in setup mode (slice W)
    advertise_host: str = _opt("str?", "")
    bind_host: str = _opt("str?", "")  # "" = advertise_host; set when this host does not own advertise_host
    integration_host: str = _opt("str?", "")  # "" = advertise_host; the broker host the integration is given
    tls_cert_file: str = _opt("str?", "")
    tls_key_file: str = _opt("str?", "")
    api_tls_cert_file: str = _opt("str?", "")  # the API's own pair; both empty = the pair above
    api_tls_key_file: str = _opt("str?", "")
    # robot and integration identity
    device_id: str = _opt("str?", "")
    device_uid: str = _opt("str?", "")
    device_model: str = _opt("str", "mova.vacuum.r2582a")
    region: str = _opt("str", "eu")
    vendor: str = _opt(tuple(VENDORS), "mova")
    device_name: str = _opt("str", "MOVA V50 Ultra")
    mac: str = _opt("str?", "")
    device_ip: str = _opt("str?", "")
    # more robots on this add-on (docs/MULTI-ROBOT.md): a JSON list, one object per extra robot with device_name and
    # device_ip, and optionally device_model, device_id, device_uid and mac
    extra_robots: str = _opt("str?", "")
    # network
    broker_port: int = _opt("port", 19974)
    api_port: int = _opt("port", 13267)
    upload_http_port: int = _opt("port", 19980)
    web_port: int = _opt("port", 8099)
    integration_api: bool = _opt("bool", False)  # PHASE2 C3: the Tasshack API and its broker clients
    # HA MQTT discovery
    mqtt_host: str = _opt("str?", "")
    mqtt_port: int = _opt("port", 1883)
    mqtt_username: str = _opt("str?", "")
    mqtt_password: str = _opt("str?", "", secret=True)
    discovery_prefix: str = _opt("str", "homeassistant")
    discovery_set: str = _opt(("extras", "all"), "all")
    discovery_shadow: bool = _opt("bool", False)  # ENTITIES E12
    # E13 needs the Supervisor's token. Off (plain Docker, docs/DOCKER.md): ids published unchecked, so the user
    # makes sure sensor.<P>_state is free first or the entities get _2 ids.
    entity_id_check: bool = _opt("bool", True)
    ha_url: str = _opt("str?", "")  # without the Supervisor only (DOCKER.md, #11): Home Assistant on loopback
    ha_token: str = _opt("str?", "", secret=True)  # a long-lived access token, used only with ha_url
    # behaviour switches
    synthetic_iframe: bool = _opt("bool", False)  # off until the pixel transcode is checked on a real robot
    select_saved_map_before_room_clean: bool = _opt("bool", False)
    map_layout: str = _opt("str?", "")  # ENTITIES §6.3: A, B or C; empty = picked from the saved map's tail
    map_clean: bool = _opt("bool", False)  # mapclean.py: a second map camera without lidar reflections
    obstacle_photos: bool = _opt("bool", True)
    photo_export: bool = _opt("bool", False)  # photo_export.py: new photos to a folder and to HA entities
    photo_export_dir: str = _opt("str", "/media/mova/photos")
    album_export: bool = _opt("bool", False)  # album.py: the robot's album into photo_export_dir/album (R22)
    # R22: used until the robot reports its own version (it does so only now and then); the album proof is pinned to it
    robot_firmware: str = _opt("str?", "")
    album_iv: str = _opt("str?", "", secret=True)  # album.py: the firmware's album IV, hex; supplied by the user (R6)
    external_app: bool = _opt("bool", False)  # vacuum_card.py: maps, path and commands for a card or an app
    map_destructive: bool = _opt("bool", False)  # PHASE2 §B4: class X map edits; off until the restore test (Q1)
    # camera
    camera_pin: str = _opt("str?", "", secret=True)
    camera_pin_change: bool = _opt("bool", False)  # PLAN3 §2: the ingress PIN change route (slice D); off until T5
    camera_pin_remove: bool = _opt("bool", False)  # ingress PIN removal and first set; never run on a robot yet
    rt_url: str = _opt("str?", "")
    ledger_import_file: str = _opt("str?", "")
    # built-in Tencent hub
    tx_product_key: str = _opt("str?", "")
    tx_device_name: str = _opt("str?", "")
    tx_device_secret: str = _opt("str?", "", secret=True)
    hub: bool = _opt("bool", False)  # PHASE2 §C: the built-in hub
    hub_passthrough: str = _opt("str?", "")  # PHASE2 C4: host:port for non-robot peers on 8883
    hub_gateway: str = _opt(("off", "on", "reset"), "off")  # VIDEO §5.8: the local Tencent gateway
    hub_gateway_port: int = _opt("port", 80)  # where the gateway listens; the robot always calls port 80
    hub_stock_licence: bool = _opt("bool", False)  # #15: video with the robot's own short tx licence, no vendor_lic
    dns: str = _opt(("off", "on"), "off")  # PHASE2 D3: built-in DNS
    dns_check_resolver: str = _opt("str?", "")  # #17: the DNS server the pre-flight check asks; "" = default gateway
    # other
    log_level: str = _opt(("debug", "info", "warning", "error"), "info")

    @property
    def api_domain(self):
        return VENDORS[self.vendor][0]

    @property
    def robot_shard(self):
        return VENDORS[self.vendor][1]

    @property
    def manufacturer(self):
        return VENDORS[self.vendor][2]

    @property
    def vendor_broker_port(self):
        return VENDORS[self.vendor][3]


EXTRA_KEYS = ("device_name", "device_ip", "device_model", "device_id", "device_uid", "mac")


def _slug(name):
    """discovery.slug (EXTRAS §4.1), kept here so config.py imports nothing of the add-on; a test keeps them equal."""
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def _ip(text):
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return None
    return str(getattr(addr, "ipv4_mapped", None) or addr)  # ::ffff:a.b.c.d is a.b.c.d to the broker and router


def extra_entries(text):
    """The extra_robots option as a list of dicts. Raises ConfigError; never echoes a value (R6)."""
    if not text:
        return []
    try:
        items = json.loads(text)
    except ValueError:
        raise ConfigError("extra_robots: must be a JSON list of objects") from None
    if not isinstance(items, list):
        raise ConfigError("extra_robots: must be a JSON list of objects")
    errors = []
    for n, item in enumerate(items, 1):
        where = f"extra_robots[{n}]"
        if not isinstance(item, dict):
            errors.append(f"{where}: must be an object")
            continue
        if set(item) - set(EXTRA_KEYS):
            errors.append(f"{where}: keys must be among {', '.join(EXTRA_KEYS)}")
        if any(not isinstance(v, str) for v in item.values()):
            errors.append(f"{where}: every value must be a string")
            continue
        if not item.get("device_name", "").strip():
            errors.append(f"{where}: device_name is required")
        if not _ip(item.get("device_ip", "")):
            errors.append(f"{where}: device_ip is required and must be an IP address (it tells the robots apart)")
        if item.get("device_id") and not _DID.fullmatch(item["device_id"]):
            errors.append(f"{where}: device_id must be the decimal DID")
        for name in ("device_uid", "device_model"):
            if _TOPIC_UNSAFE.search(item.get(name, "")):
                errors.append(f"{where}: {name} must not contain / + # or NUL (used in MQTT topics)")
    if errors:
        raise ConfigError("; ".join(errors))
    return items


def _extras_apart(values, items):
    """Errors when two robots would share entity ids, an address or a DID."""
    errors = []
    if items and not values.get("device_ip"):  # else an extra robot's typo'd address lets it take the first slot
        errors.append("extra_robots: the first robot needs device_ip too")
    slugs = [_slug(values.get("device_name", ""))] + [_slug(i["device_name"]) for i in items]
    if len(set(slugs)) != len(slugs) or not all(slugs):
        errors.append("extra_robots: every robot needs its own device_name (entity ids come from it)")
    ips = [_ip(i["device_ip"]) for i in items] + ([_ip(values["device_ip"])] if values.get("device_ip") else [])
    if len(set(ips)) != len(ips):
        errors.append("extra_robots: every robot needs its own device_ip")
    dids = [d for d in [values.get("device_id")] + [i.get("device_id") for i in items] if d]
    if len(set(dids)) != len(dids):
        errors.append("extra_robots: every robot needs its own device_id")
    return errors


def robot_configs(cfg):
    """[cfg, then one Config per extra robot]. An extra robot runs with cfg's options and its own identity; what this
    add-on runs once stays with the first robot: the hub and its rt_url, the album export, the camera PIN and a ledger
    import. Each extra robot's photos go to a folder of their own under photo_export_dir."""
    out = [cfg]
    for item in extra_entries(cfg.extra_robots):
        out.append(dataclasses.replace(
            cfg, extra_robots="", device_name=item["device_name"].strip(), device_ip=item["device_ip"],
            device_model=item.get("device_model") or cfg.device_model, device_id=item.get("device_id", ""),
            device_uid=item.get("device_uid", ""), mac=item.get("mac", ""),
            photo_export_dir=f"{cfg.photo_export_dir.rstrip('/')}/{_slug(item['device_name'])}",
            robot_firmware="", album_export=False, album_iv="", camera_pin="", camera_pin_change=False,
            camera_pin_remove=False, rt_url="", hub=False, hub_passthrough="", hub_stock_licence=False,
            tx_product_key="", tx_device_name="", tx_device_secret="", ledger_import_file=""))
    return out


def _valid(kind, value):
    if kind == "port":
        return type(value) is int and 1 <= value <= 65535
    if kind == "bool":
        return type(value) is bool
    if isinstance(kind, tuple):
        return value in kind
    return isinstance(value, str) and (kind == "str?" or value != "")


def _ipv4(value, unspecified):
    try:
        ip = ipaddress.IPv4Address(value)
    except ValueError:
        return False
    return unspecified or not ip.is_unspecified


def _unicast(value):
    """Not loopback, broadcast, multicast or link-local: the robot could not ask such a server."""
    ip = ipaddress.IPv4Address(value)
    return not (ip.is_loopback or ip.is_multicast or ip.is_link_local or ip == ipaddress.IPv4Address("255.255.255.255"))


def load(path="/data/options.json") -> Config:
    with open(path) as f:
        raw = json.load(f)
    if not isinstance(raw, dict):
        raise ConfigError("options file is not a JSON object")
    values, errors = {}, []
    for f in dataclasses.fields(Config):
        kind, value = f.metadata["kind"], raw.get(f.name)
        if value is None:
            if f.metadata["required"]:
                errors.append(f"{f.name}: required")
                continue
            if kind != "str?" and f.name in raw:
                errors.append(f"{f.name}: must not be null")
                continue
            value = f.default  # R11: an unset optional string reads as ""
        if not _valid(kind, value):
            errors.append(f"{f.name}: invalid value")  # never echo the value (R6)
            continue
        values[f.name] = value
    if values.get("device_id") and not _DID.fullmatch(values["device_id"]):
        errors.append("device_id: must be the decimal DID")  # R7: never a placeholder
    for name in ("device_uid", "device_model", "region"):
        if name in values and _TOPIC_UNSAFE.search(values[name]):
            errors.append(f"{name}: must not contain / + # or NUL (used in MQTT topics)")
    for name in ("bind_host", "integration_host", "dns_check_resolver"):  # bind, bindDomain, a DNS server address
        if values.get(name) and not _ipv4(values[name], unspecified=name == "bind_host"):
            errors.append(f"{name}: must be empty or an IPv4 address")
        elif name == "dns_check_resolver" and values.get(name) and not _unicast(values[name]):
            errors.append(f"{name}: must be the address of a DNS server on the LAN")  # the robot asks it
    if bool((values.get("api_tls_cert_file") or "").strip()) != bool((values.get("api_tls_key_file") or "").strip()):
        errors.append("api_tls_cert_file, api_tls_key_file: set both or neither")
    passthrough = values.get("hub_passthrough")
    if passthrough and not ((m := _HOST_PORT.fullmatch(passthrough)) and 1 <= int(m.group(1)) <= 65535):
        errors.append("hub_passthrough: must be empty or host:port")
    if values.get("map_layout") not in (None, "", "A", "B", "C"):
        errors.append("map_layout: must be empty, A, B or C")
    export_dir = values.get("photo_export_dir")
    if export_dir is not None and (".." in export_dir.split("/") or not (
            os.path.normpath(export_dir) == "/media" or os.path.normpath(export_dir).startswith("/media/"))):
        errors.append("photo_export_dir: must be /media or a folder under it, without ..")
    if values.get("robot_firmware") and not re.fullmatch(r"[0-9A-Za-z._-]{1,64}", values["robot_firmware"]):
        errors.append("robot_firmware: must be empty or a version like 4.3.9_4676")
    if values.get("album_iv") and not re.fullmatch(r"[0-9a-fA-F]{32}", values["album_iv"]):
        errors.append("album_iv: must be empty or 32 hex characters")  # never echo the value (R6)
    if values.get("extra_robots"):
        try:
            errors += _extras_apart(values, extra_entries(values["extra_robots"]))
        except ConfigError as e:
            errors.append(str(e))
    if errors:
        raise ConfigError("; ".join(errors))
    return Config(**values)
