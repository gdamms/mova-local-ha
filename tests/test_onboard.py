"""PHASE2 §D1, §D2, §D4 (slice O3): setup.json, certificate upload, licence backup, generate, switch, rollback.

Fixtures are built by code. Robot calls go through the real guard (INTERNAL origin), as provider.Context does, so
"the guard accepts it" and "the pushed params equal the stored ones" are tested against the real R4a.
"""
import asyncio
import base64
import json
import logging
import os
import shutil
import stat
import subprocess
from types import SimpleNamespace

import pytest
from conftest import http_request
from test_cloud_api import app_ctx, ctrl, reply, run

from mova_local import guard as g
from mova_local import httpd, onboard, web
from mova_local.config import Config
from mova_local.guard import INTERNAL, Denied, Guard
from mova_local.provider import Context
from mova_local.store import Store

INGRESS = "172.30.32.2"
PIN = "48151623"  # placeholder
ALI = {"vendor": "ali", "licence": "backup-placeholder-value", "n": 1, "z": 1.0}  # field order kept as read
SECRET_TX = base64.b64encode(b"s" * 32).decode()
CURRENT_TX = {"vendor": "tx", "productKey": "PK0PLACEHO", "deviceName": "dn_placeholder", "deviceSecret": SECRET_TX}


def read_reply(licence, as_string=True):
    value = json.dumps(licence, separators=(",", ":")) if as_string else licence
    return {"siid": 10001, "aiid": 5, "code": 0, "out": [{"piid": 1151, "value": value}]}


class FakeCtx:
    """ctx.call through the real guard with the INTERNAL origin; records the canonical params that would go out."""

    def __init__(self, store, state=6, task=0, paused=0, read=None, push="reply", vendor="follow", cached=None, charge=1):
        self.guard = Guard(store)
        self.sent, self.raw = [], []
        self.state, self.task, self.paused, self.read, self.push = state, task, paused, read, push
        self.charge = charge
        self.vendor, self.cached, self.pushed = vendor, cached, None  # vendor: 10001.11, "follow" = the last push

    def value(self, siid, piid):
        return self.cached if (siid, piid) == onboard.VENDOR_READ else None

    async def call(self, method, params, key=None, period=1.0):
        raw = json.dumps(params, separators=(",", ":"))  # what the caller sent, before the guard's canonical copy
        out = self.guard.check(method, params, INTERNAL)
        self.sent.append((method, out))
        self.raw.append(raw)
        if method == "get_properties":
            vendor = json.dumps({"vendor": self.pushed or "ali", "initStatus": 1}) if self.vendor == "follow" \
                else self.vendor
            values = {(2, 1): self.state, (4, 7): self.task, (4, 17): self.paused, (3, 2): self.charge,
                      onboard.VENDOR_READ: vendor}
            return [{"siid": i["siid"], "piid": i["piid"], "code": 0, "value": values.get((i["siid"], i["piid"]), 0)}
                    for i in out]
        if method == "action":
            return self.read
        if self.push != "refused":
            self.pushed = out.get("vendor")
        if self.push == "hang":
            await asyncio.Event().wait()  # vendor_lic never answers (PROTOCOL §4.3)
        return {"code": -1} if self.push == "refused" else {"code": 0}

    def methods(self):
        return [m for m, _ in self.sent]


def setup(tmp_path, **options):
    store = Store(tmp_path / "data")
    ssl_root = tmp_path / "ssl"
    ssl_root.mkdir(exist_ok=True)
    ob = onboard.Onboard(store, Config(**options), ssl_root=str(ssl_root))
    return store, ob


async def hit(ob, ctx, method, path, body=None):
    handler, cls = ob.routes[(method, path)]
    assert cls == "ingress"  # every setup route: setup secrets, class X-like flows
    req = SimpleNamespace(method=method, target=path, query={}, peer=INGRESS, headers={})
    return await handler(ctx, req, body)


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def setup_json(store):
    return json.loads((store.root / "setup.json").read_bytes())


# ---- provider shape -------------------------------------------------------------------------------------------

def test_provider_shape_and_routes(tmp_path):
    store, ob = setup(tmp_path)
    assert ob.poll == () and ob.commands == {} and ob.send_commands == {}
    assert list(ob.configs(None)) == [] and ob.states(None) == {}
    assert set(ob.routes) == {("GET", "/api/setup/status"), ("POST", "/api/setup/settings"),
                              ("POST", "/api/setup/certificate"), ("POST", "/api/setup/licence/backup"),
                              ("POST", "/api/setup/licence/download"), ("POST", "/api/setup/licence/generate"),
                              ("POST", "/api/setup/licence/switch"), ("POST", "/api/setup/licence/rollback"),
                              ("POST", "/api/setup/camera/pin"), ("POST", "/api/setup/camera/pin_latch/clear"),
                              ("POST", "/api/setup/camera/pin_state"), ("POST", "/api/setup/camera/pin_remove"),
                              ("POST", "/api/setup/camera/pin_arm"), ("POST", "/api/setup/camera/pin_set")}
    assert {cls for _, cls in ob.routes.values()} == {"ingress"}
    web._provider_routes(SimpleNamespace(providers=[ob]))  # no clash with a built-in path


# ---- setup.json and the option rule ---------------------------------------------------------------------------

def test_settings_stored_0600_and_option_wins(tmp_path):
    async def go():
        store, ob = setup(tmp_path)
        status, body, _ = await hit(ob, None, "POST", "/api/setup/settings", {
            "advertise_host": "192.0.2.10", "device_ip": "192.0.2.20", "camera_pin": PIN, "dns": "on"})
        assert status == 200 and body["ok"] is True and PIN not in json.dumps(body)
        assert mode(store.root / "setup.json") == 0o600
        assert setup_json(store) == {"advertise_host": "192.0.2.10", "device_ip": "192.0.2.20", "camera_pin": PIN,
                                     "dns": "on"}
        eff = onboard.apply(Config(), store)
        assert (eff.advertise_host, eff.device_ip, eff.camera_pin, eff.dns) == ("192.0.2.10", "192.0.2.20", PIN, "on")
        eff = onboard.apply(Config(advertise_host="192.0.2.99", camera_pin="1234", dns="on"), store)
        assert (eff.advertise_host, eff.device_ip, eff.camera_pin) == ("192.0.2.99", "192.0.2.20", "1234")
        status, _, _ = await hit(ob, None, "POST", "/api/setup/settings", {"device_ip": "", "dns": "off"})
        assert status == 200 and setup_json(store)["device_ip"] == "" and setup_json(store)["dns"] == "off"
    run(go())


@pytest.mark.parametrize("body", [
    {"advertise_host": "not-an-ip"}, {"device_ip": "2001:db8::1"}, {"device_ip": 1}, {"camera_pin": "12a4"},
    {"camera_pin": "12"}, {"dns": "maybe"}, {"tx_device_secret": SECRET_TX}, {"unknown": 1}, {},
])
def test_settings_refused(tmp_path, body):
    async def go():
        store, ob = setup(tmp_path)
        status, out, _ = await hit(ob, None, "POST", "/api/setup/settings", body)
        assert status == 400 and out["ok"] is False and not (store.root / "setup.json").exists()
    run(go())


def test_apply_takes_the_licence_and_tls_pairs_as_a_whole(tmp_path):
    store = Store(tmp_path)
    store.write_atomic("setup.json", json.dumps({
        "tx_product_key": "PKSETUP001", "tx_device_name": "dnsetup", "tx_device_secret": SECRET_TX,
        "tls_cert_file": "/data/tls/cert.pem", "tls_key_file": "/data/tls/key.pem", "dns": 7}).encode())
    eff = onboard.apply(Config(), store)
    assert (eff.tx_product_key, eff.tx_device_name, eff.tx_device_secret) == ("PKSETUP001", "dnsetup", SECRET_TX)
    assert (eff.tls_cert_file, eff.tls_key_file, eff.dns) == ("/data/tls/cert.pem", "/data/tls/key.pem", "off")
    eff = onboard.apply(Config(tx_product_key="PKOPTION01", tls_key_file="/ssl/k.pem"), store)
    assert (eff.tx_product_key, eff.tx_device_name, eff.tx_device_secret) == ("PKOPTION01", "", "")  # never mixed
    assert (eff.tls_cert_file, eff.tls_key_file) == ("", "/ssl/k.pem")
    assert onboard.apply(Config(), Store(tmp_path / "empty")) == Config()


def test_an_unreadable_setup_json_is_never_overwritten(tmp_path):
    async def go():
        store, ob = setup(tmp_path)
        store.write_atomic("setup.json", b"{not json")
        status, _, _ = await hit(ob, None, "POST", "/api/setup/settings", {"dns": "on"})
        assert status == 409 and (store.root / "setup.json").read_bytes() == b"{not json"
        status, _, _ = await hit(ob, None, "POST", "/api/setup/licence/generate", {})
        assert status == 409 and (store.root / "setup.json").read_bytes() == b"{not json"
    run(go())


# ---- certificate (D2) -----------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def other_key(tmp_path_factory):
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl CLI not available to make a throwaway test key")
    key = tmp_path_factory.mktemp("other") / "other-key.pem"
    subprocess.run([openssl, "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                    "-out", str(key)], check=True, capture_output=True)
    return str(key)


def pems(tls_files):
    cert, key = (open(p).read() for p in tls_files)
    return cert, key


def test_certificate_upload_stored_0600_never_echoed(tmp_path, tls_files):
    async def go():
        store, ob = setup(tmp_path)
        cert, key = pems(tls_files)
        status, body, _ = await hit(ob, None, "POST", "/api/setup/certificate", {"cert_pem": cert, "key_pem": key})
        assert status == 200 and body["ok"] is True and body["certificate"]["outcome"] == "ok"
        text = json.dumps(body)
        assert "BEGIN" not in text and key.splitlines()[1] not in text
        tls = store.root / "tls"
        assert mode(tls) == 0o700 and mode(tls / "cert.pem") == 0o600 and mode(tls / "key.pem") == 0o600
        assert (tls / "key.pem").read_text() == key and sorted(p.name for p in tls.iterdir()) == ["cert.pem", "key.pem"]
        eff = onboard.apply(Config(), store)
        assert (eff.tls_cert_file, eff.tls_key_file) == (str(tls / "cert.pem"), str(tls / "key.pem"))
    run(go())


def test_certificate_upload_rejects_a_mismatched_key(tmp_path, tls_files, other_key):
    async def go():
        store, ob = setup(tmp_path)
        cert, key = pems(tls_files)
        assert (await hit(ob, None, "POST", "/api/setup/certificate", {"cert_pem": cert, "key_pem": key}))[0] == 200
        status, body, _ = await hit(ob, None, "POST", "/api/setup/certificate",
                                    {"cert_pem": cert, "key_pem": open(other_key).read()})
        assert status == 400 and body["outcome"] == "key_mismatch" and "BEGIN" not in json.dumps(body)
        tls = store.root / "tls"
        assert (tls / "key.pem").read_text() == key  # the working pair is untouched
        assert sorted(p.name for p in tls.iterdir()) == ["cert.pem", "key.pem"]  # no temp file left
        status, body, _ = await hit(ob, None, "POST", "/api/setup/certificate", {"cert_pem": "x", "key_pem": key})
        assert status == 400 and body["outcome"] == "cert_invalid"
    run(go())


def test_an_expired_certificate_is_stored_and_shown(tmp_path, tls_files, monkeypatch):
    async def expired(cert_file, key_file, now=None):
        return onboard.preflight.Result("certificate", False, "expired", "the certificate expired", {})
    monkeypatch.setattr(onboard.preflight, "check_certificate", expired)

    async def go():
        store, ob = setup(tmp_path)
        cert, key = pems(tls_files)
        status, body, _ = await hit(ob, None, "POST", "/api/setup/certificate", {"cert_pem": cert, "key_pem": key})
        assert status == 200 and body["certificate"]["outcome"] == "expired"
        assert (store.root / "tls" / "key.pem").exists()
    run(go())


def test_certificate_by_path_under_ssl_only(tmp_path, tls_files):
    async def go():
        store, ob = setup(tmp_path)
        ssl_root = tmp_path / "ssl"
        for name, src in zip(("c.pem", "k.pem"), tls_files):
            shutil.copy(src, ssl_root / name)
        status, body, _ = await hit(ob, None, "POST", "/api/setup/certificate",
                                    {"cert_path": str(ssl_root / "c.pem"), "key_path": str(ssl_root / "k.pem")})
        assert status == 200 and body["ok"] is True
        assert setup_json(store)["tls_key_file"] == os.path.realpath(ssl_root / "k.pem")
        for body in ({"cert_path": tls_files[0], "key_path": str(ssl_root / "k.pem")},
                     {"cert_path": str(ssl_root / ".." / "ssl" / ".." / "x.pem"), "key_path": str(ssl_root / "k.pem")},
                     {"cert_path": str(ssl_root / "c.pem"), "key_pem": "x"}, {"cert_pem": "x"}, {"extra": 1}):
            assert (await hit(ob, None, "POST", "/api/setup/certificate", body))[0] == 400
    run(go())


# ---- licence backup (D4 step 2) -------------------------------------------------------------------------------

def test_backup_reads_10001_5_and_stores_the_object_as_read(tmp_path):
    async def go():
        store, ob = setup(tmp_path)
        ctx = FakeCtx(store, read=read_reply(ALI))
        status, body, _ = await hit(ob, ctx, "POST", "/api/setup/licence/backup", {})
        assert status == 200 and body["fields"] == ["vendor", "licence", "n", "z"] and body["vendor"] == "ali"
        assert "backup-placeholder-value" not in json.dumps(body)
        method, params = ctx.sent[0]
        assert method == "action" and (params["siid"], params["aiid"]) == (10001, 5)
        assert [i["piid"] for i in params["in"]] == [1151]
        path = store.root / "secrets" / "licence_backup.json"
        assert mode(path) == 0o600 and mode(path.parent) == 0o700
        assert path.read_bytes() == json.dumps(ALI, separators=(",", ":")).encode()
    run(go())


def test_backup_also_takes_an_object_value_and_a_sound_tx_licence(tmp_path):
    async def go():
        store, ob = setup(tmp_path)
        ctx = FakeCtx(store, read=read_reply(CURRENT_TX, as_string=False))
        status, body, _ = await hit(ob, ctx, "POST", "/api/setup/licence/backup", {})
        assert status == 200 and body["vendor"] == "tx" and SECRET_TX not in json.dumps(body)
        assert store.read_json(g.LICENCE_BACKUP_FILE) == CURRENT_TX
    run(go())


def test_backup_is_never_overwritten(tmp_path):
    async def go():
        store, ob = setup(tmp_path)
        store.write_atomic(g.LICENCE_BACKUP_FILE, json.dumps(ALI).encode())
        ctx = FakeCtx(store, read=read_reply(CURRENT_TX))
        status, _, _ = await hit(ob, ctx, "POST", "/api/setup/licence/backup", {})
        assert status == 409 and ctx.sent == [] and store.read_json(g.LICENCE_BACKUP_FILE) == ALI
    run(go())


@pytest.mark.parametrize("reply_", [
    {"code": -1}, {"code": 0, "out": []}, {"code": 0, "out": [{"piid": 1152, "value": "{}"}]},
    read_reply({"licence": "no-vendor"}), read_reply({"vendor": ""}),
    {"code": 0, "out": [{"piid": 1151, "value": "x"}]},
    {"code": 0, "out": [{"piid": 1151, "value": '{"vendor":"ali","vendor":"tx"}'}]},
    read_reply({**CURRENT_TX, "deviceSecret": ""}), read_reply({**CURRENT_TX, "extra": "1"}), None, [],
])
def test_backup_refuses_an_unexpected_reply_and_shows_names_only(tmp_path, reply_):
    async def go():
        store, ob = setup(tmp_path)
        status, body, _ = await hit(ob, FakeCtx(store, read=reply_), "POST", "/api/setup/licence/backup", {})
        assert status == 502 and body["ok"] is False and not (store.root / "secrets").exists()
        text = json.dumps(body)
        assert "no-vendor" not in text and "placeholder" not in text and SECRET_TX not in text
    run(go())


@pytest.mark.parametrize("licence, why", [
    ({"licence": "no-vendor"}, "vendor is missing or empty"),
    ({**CURRENT_TX, "deviceName": "dn:placeholder"}, "R4: licence productKey/deviceName malformed"),
    ({**CURRENT_TX, "deviceSecret": SECRET_TX.rstrip("=")}, "R4: deviceSecret is not strict base64 of at least 16 bytes"),
    ({**CURRENT_TX, "extra": "1"}, "R4: licence must have exactly the tx fields"),
])
def test_backup_refusal_names_the_failed_check_and_no_value(tmp_path, licence, why):
    async def go():
        store, ob = setup(tmp_path)
        status, body, _ = await hit(ob, FakeCtx(store, read=read_reply(licence)), "POST", "/api/setup/licence/backup", {})
        assert status == 502 and body["reason"] == why and f"({why})" in body["error"]
        assert "placeholder" not in json.dumps(body) and SECRET_TX.rstrip("=") not in json.dumps(body)
    run(go())


def test_backup_download_once_with_its_token(tmp_path):
    async def go():
        store, ob = setup(tmp_path)
        _, body, _ = await hit(ob, FakeCtx(store, read=read_reply(ALI)), "POST", "/api/setup/licence/backup", {})
        token = body["download_token"]
        status, out, _ = await hit(ob, None, "POST", "/api/setup/licence/download", {"token": token + "x"})
        assert status == 403
        status, out, headers = await hit(ob, None, "POST", "/api/setup/licence/download", {"token": token})
        assert status == 200 and json.loads(out) == ALI and headers["Content-Type"] == "application/json"
        assert "attachment" in headers["Content-Disposition"]
        status, _, _ = await hit(ob, None, "POST", "/api/setup/licence/download", {"token": token})
        assert status == 403  # served once, never again
        for bad in ({}, {"token": 1}, {"token": token, "x": 1}, {"token": "\u00e9"}):
            assert (await hit(ob, None, "POST", "/api/setup/licence/download", bad))[0] in (400, 403)
    run(go())


def test_backup_download_token_expires(tmp_path, monkeypatch):
    async def go():
        now = [1000.0]
        store, ob = setup(tmp_path)
        ob._clock = lambda: now[0]
        _, body, _ = await hit(ob, FakeCtx(store, read=read_reply(ALI)), "POST", "/api/setup/licence/backup", {})
        now[0] += onboard.DOWNLOAD_TTL + 1
        status, _, _ = await hit(ob, None, "POST", "/api/setup/licence/download", {"token": body["download_token"]})
        assert status == 403
    run(go())


# ---- generate (D4 step 3) -------------------------------------------------------------------------------------

def test_generate_values_pass_r4(tmp_path):
    async def go():
        store, ob = setup(tmp_path)
        status, body, _ = await hit(ob, None, "POST", "/api/setup/licence/generate", {})
        assert status == 200
        s = setup_json(store)
        pk, dn, secret = s["tx_product_key"], s["tx_device_name"], s["tx_device_secret"]
        assert body["tx_product_key"] == pk and secret not in json.dumps(body) and dn not in json.dumps(body)
        assert len(pk) == 10 and all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" for c in pk)
        assert len(base64.b64decode(secret, validate=True)) == onboard.SECRET_BYTES == 16
        assert Guard._tx({"vendor": "tx", "productKey": pk, "deviceName": dn, "deviceSecret": secret})
        assert mode(store.root / "setup.json") == 0o600
        status, _, _ = await hit(ob, None, "POST", "/api/setup/licence/generate", {})
        assert status == 409 and setup_json(store)["tx_device_secret"] == secret  # never replaced silently
        status, _, _ = await hit(ob, None, "POST", "/api/setup/licence/generate", {"replace": True})
        assert status == 200 and setup_json(store)["tx_device_secret"] != secret
        for bad in ({"replace": 1}, {"x": 1}):
            assert (await hit(ob, None, "POST", "/api/setup/licence/generate", bad))[0] == 400
    run(go())


def test_generate_refused_while_options_hold_a_licence(tmp_path):
    async def go():
        store, ob = setup(tmp_path, tx_product_key="PKOPTION01")
        status, _, _ = await hit(ob, None, "POST", "/api/setup/licence/generate", {})
        assert status == 409 and not (store.root / "setup.json").exists()
    run(go())


# ---- switch and rollback (D4 steps 5, 6) ----------------------------------------------------------------------

async def generated(ob, store):
    await hit(ob, None, "POST", "/api/setup/licence/generate", {})
    s = setup_json(store)
    return {"vendor": "tx", "productKey": s["tx_product_key"], "deviceName": s["tx_device_name"],
            "deviceSecret": s["tx_device_secret"]}


def test_switch_pushes_the_stored_values_byte_for_byte(tmp_path):
    async def go():
        store, ob = setup(tmp_path)
        lic = await generated(ob, store)
        store.write_atomic(g.LICENCE_BACKUP_FILE, json.dumps(ALI).encode())
        ctx = FakeCtx(store)
        status, body, _ = await hit(ob, ctx, "POST", "/api/setup/licence/switch", {"confirm": "SWITCH"})
        assert status == 200 and body["sent"] is True and lic["deviceSecret"] not in json.dumps(body)
        assert ctx.methods() == ["get_properties", "vendor_lic", "get_properties"]
        assert ctx.sent[2][1] == [{"siid": 10001, "piid": 11}]  # read back what the robot runs
        assert body["robot_vendor"] == "tx" and body["taken"] is True
        assert {(i["siid"], i["piid"]) for i in ctx.sent[0][1]} == {(2, 1), (4, 7), (4, 17), (4, 1), (3, 2)}  # fresh read
        stored = json.dumps(lic, separators=(",", ":"))
        assert ctx.raw[1] == stored and json.dumps(ctx.sent[1][1], separators=(",", ":")) == stored
        assert setup_json(store)["licence_active"] == "generated"
    run(go())


def test_switch_with_no_reply_counts_as_sent(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(onboard, "PUSH_WAIT", 0.05)
        store, ob = setup(tmp_path)
        await generated(ob, store)
        store.write_atomic(g.LICENCE_BACKUP_FILE, json.dumps(ALI).encode())
        status, body, _ = await hit(ob, FakeCtx(store, push="hang"), "POST", "/api/setup/licence/switch",
                                    {"confirm": "SWITCH"})
        assert status == 200 and body["sent"] is True and body["reply"] is False
    run(go())


@pytest.mark.parametrize("case,status_", [
    ("no_confirm", 400), ("lower_confirm", 400), ("extra_key", 400), ("no_backup", 409), ("no_generated", 409),
    ("not_docked", 409), ("task_open", 409), ("paused", 409), ("option_differs", 409),
])
def test_switch_refused(tmp_path, case, status_):
    async def go():
        options = {"tx_product_key": "PKOPTION01", "tx_device_name": "dnopt", "tx_device_secret": SECRET_TX} \
            if case == "option_differs" else {}
        store, ob = setup(tmp_path)
        if case != "no_generated":
            await generated(ob, store)
        ob.cfg = Config(**options)
        if case != "no_backup":
            store.write_atomic(g.LICENCE_BACKUP_FILE, json.dumps(ALI).encode())
        body = {"no_confirm": {}, "lower_confirm": {"confirm": "switch"},
                "extra_key": {"confirm": "SWITCH", "force": True}}.get(case, {"confirm": "SWITCH"})
        ctx = FakeCtx(store, state=1 if case == "not_docked" else 6, task=3 if case == "task_open" else 0,
                      paused=1 if case == "paused" else 0)
        status, out, _ = await hit(ob, ctx, "POST", "/api/setup/licence/switch", body)
        assert status == status_ and out["ok"] is False and "vendor_lic" not in ctx.methods()
    run(go())


def test_a_switch_the_robot_does_not_take_is_named(tmp_path, monkeypatch, caplog):
    """#23: the P10 (and the US X50) accept vendor_lic and keep running their old licence."""
    async def go():
        monkeypatch.setattr(onboard, "SWITCH_WAIT", 0.2)
        monkeypatch.setattr(onboard, "SWITCH_POLL", 0.02)
        store, ob = setup(tmp_path)
        await generated(ob, store)
        store.write_atomic(g.LICENCE_BACKUP_FILE, json.dumps(ALI).encode())
        ctx = FakeCtx(store, vendor='{"vendor":"ali","initStatus":1}')
        with caplog.at_level(logging.INFO, logger=onboard.log.name):
            status, body, _ = await hit(ob, ctx, "POST", "/api/setup/licence/switch", {"confirm": "SWITCH"})
        assert status == 200 and body["sent"] is True and body["robot_vendor"] == "ali" and body["taken"] is False
        assert ctx.methods().count("get_properties") > 2  # polled until SWITCH_WAIT ran out
        assert "did not take the generated licence: it still runs vendor ali" in caplog.text
        assert setup_json(store)["licence_robot_vendor"] == "ali"
        _, st, _ = await hit(ob, None, "GET", "/api/setup/status")  # no ctx: the vendor read at the push
        assert st["licence"]["active"] == "generated" and st["licence"]["robot_vendor"] == "ali"
        assert st["licence"]["taken"] is False
    run(go())


@pytest.mark.parametrize("value,shown", [
    ('{"vendor":"tx","initStatus":1}', "tx"), ({"vendor": "ali", "initStatus": 1}, "ali"),
    ('{"vendor":"agora"}', "other"), ("", None), (0, None), ('{"initStatus":0}', None), ("not json", None),
    ('{"vendor":""}', None), (None, None),
])
def test_robot_vendor_reads_10001_11(value, shown):
    assert onboard.robot_vendor(value) == shown


def test_status_reads_the_vendor_from_the_cache(tmp_path):
    async def go():
        store, ob = setup(tmp_path)
        await generated(ob, store)
        store.write_atomic("setup.json", json.dumps({**setup_json(store), "licence_active": "generated",
                                                     "licence_robot_vendor": "tx"}).encode())
        ctx = FakeCtx(store, cached='{"vendor":"ali","initStatus":1}')
        _, st, _ = await hit(ob, ctx, "GET", "/api/setup/status")
        assert st["licence"]["robot_vendor"] == "ali" and st["licence"]["taken"] is False  # the robot's word wins
        _, st, _ = await hit(ob, FakeCtx(store, cached=""), "GET", "/api/setup/status")
        assert st["licence"]["robot_vendor"] == "tx" and st["licence"]["taken"] is True
        assert ctx.sent == []  # status reads no robot property itself
    run(go())


def test_a_switch_with_no_vendor_read_is_not_called_taken(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(onboard, "SWITCH_WAIT", 0.1)
        monkeypatch.setattr(onboard, "SWITCH_POLL", 0.02)
        store, ob = setup(tmp_path)
        await generated(ob, store)
        store.write_atomic(g.LICENCE_BACKUP_FILE, json.dumps(ALI).encode())
        status, body, _ = await hit(ob, FakeCtx(store, vendor=""), "POST", "/api/setup/licence/switch",
                                    {"confirm": "SWITCH"})
        assert status == 200 and body["robot_vendor"] is None and body["taken"] is None
        _, st, _ = await hit(ob, None, "GET", "/api/setup/status")
        assert st["licence"]["taken"] is None
    run(go())


def test_switch_answered_with_an_error_code(tmp_path):
    async def go():
        store, ob = setup(tmp_path)
        await generated(ob, store)
        store.write_atomic(g.LICENCE_BACKUP_FILE, json.dumps(ALI).encode())
        status, body, _ = await hit(ob, FakeCtx(store, push="refused"), "POST", "/api/setup/licence/switch",
                                    {"confirm": "SWITCH"})
        assert status == 502 and body["code"] == -1 and "licence_active" not in setup_json(store)
    run(go())


def test_onboard_takes_the_raw_options_not_the_applied_config(tmp_path):
    """W runs with apply()'s Config but hands Onboard the raw options: setup.json values are not options."""
    async def go():
        store, ob = setup(tmp_path)
        await generated(ob, store)
        await hit(ob, None, "POST", "/api/setup/settings", {"camera_pin": PIN})
        ob = onboard.Onboard(store, Config(), ssl_root=str(tmp_path / "ssl"))  # after a restart
        _, body, _ = await hit(ob, None, "GET", "/api/setup/status")
        assert body["licence"]["from_options"] is False and body["settings"]["source"]["camera_pin"] == "setup"
        assert (await hit(ob, None, "POST", "/api/setup/licence/generate", {"replace": True}))[0] == 200
    run(go())


def test_switch_allowed_when_the_options_equal_setup(tmp_path):
    async def go():
        store, ob = setup(tmp_path)
        lic = await generated(ob, store)
        ob.cfg = Config(tx_product_key=lic["productKey"], tx_device_name=lic["deviceName"],
                        tx_device_secret=lic["deviceSecret"])
        store.write_atomic(g.LICENCE_BACKUP_FILE, json.dumps(ALI).encode())
        status, _, _ = await hit(ob, FakeCtx(store), "POST", "/api/setup/licence/switch", {"confirm": "SWITCH"})
        assert status == 200
    run(go())


def test_rollback_pushes_the_backup_object_unchanged(tmp_path):
    async def go():
        store, ob = setup(tmp_path)
        store.write_atomic(g.LICENCE_BACKUP_FILE, json.dumps(ALI, separators=(",", ":")).encode())
        ctx = FakeCtx(store)
        status, body, _ = await hit(ob, ctx, "POST", "/api/setup/licence/rollback", {"confirm": "ROLLBACK"})
        assert status == 200 and body["sent"] is True
        assert body["robot_vendor"] == "ali" and body["taken"] is True
        at = ctx.methods().index("vendor_lic")
        pushed = ctx.sent[at]
        assert list(pushed[1]) == list(ALI)
        stored = (store.root / g.LICENCE_BACKUP_FILE).read_bytes()
        assert ctx.raw[at].encode() == stored and json.dumps(pushed[1], separators=(",", ":")).encode() == stored
        assert setup_json(store)["licence_active"] == "backup"
    run(go())


@pytest.mark.parametrize("case", ["no_confirm", "switch_word", "no_backup", "not_docked"])
def test_rollback_refused(tmp_path, case):
    async def go():
        store, ob = setup(tmp_path)
        if case != "no_backup":
            store.write_atomic(g.LICENCE_BACKUP_FILE, json.dumps(ALI).encode())
        body = {"no_confirm": {}, "switch_word": {"confirm": "SWITCH"}}.get(case, {"confirm": "ROLLBACK"})
        ctx = FakeCtx(store, state=5 if case == "not_docked" else 6)
        status, _, _ = await hit(ob, ctx, "POST", "/api/setup/licence/rollback", body)
        assert status in (400, 409) and "vendor_lic" not in ctx.methods()
    run(go())


def test_a_push_the_guard_refuses_raises_denied(tmp_path):
    """A backup file changed behind setup's back (a sound-looking tx object with an empty secret) is refused by R4a."""
    async def go():
        store, ob = setup(tmp_path)
        store.write_atomic(g.LICENCE_BACKUP_FILE, json.dumps({**CURRENT_TX, "deviceSecret": ""}).encode())
        with pytest.raises(Denied):
            await hit(ob, FakeCtx(store), "POST", "/api/setup/licence/rollback", {"confirm": "ROLLBACK"})
    run(go())


# ---- status, logs ---------------------------------------------------------------------------------------------

def test_status_and_logs_carry_no_secret(tmp_path, tls_files, caplog):
    async def go():
        caplog.set_level(logging.DEBUG)
        store, ob = setup(tmp_path)
        cert, key = pems(tls_files)
        await hit(ob, None, "POST", "/api/setup/settings", {"camera_pin": PIN, "advertise_host": "192.0.2.10"})
        await hit(ob, None, "POST", "/api/setup/certificate", {"cert_pem": cert, "key_pem": key})
        ctx = FakeCtx(store, read=read_reply(ALI))
        await hit(ob, ctx, "POST", "/api/setup/licence/backup", {})
        lic = await generated(ob, store)
        await hit(ob, ctx, "POST", "/api/setup/licence/switch", {"confirm": "SWITCH"})
        await hit(ob, ctx, "POST", "/api/setup/licence/rollback", {"confirm": "ROLLBACK"})
        status, body, _ = await hit(ob, None, "GET", "/api/setup/status")
        assert status == 200
        assert body["licence"] == {"backup": True, "backup_fields": ["vendor", "licence", "n", "z"],
                                   "backup_vendor": "ali", "generated": True, "tx_product_key": lic["productKey"],
                                   "from_options": False, "active": "backup", "robot_vendor": "ali", "taken": True,
                                   "download_pending": True}
        assert body["settings"]["camera_pin_set"] is True and body["settings"]["advertise_host"] == "192.0.2.10"
        assert body["certificate"]["set"] is True
        secrets = [PIN, lic["deviceSecret"], lic["deviceName"], "backup-placeholder-value", key.splitlines()[1]]
        for text in (json.dumps(body), caplog.text):
            assert not [s for s in secrets if s in text]
    run(go())


# ---- through the real web listener and robot link -------------------------------------------------------------

def test_routes_are_ingress_only_and_switch_reaches_the_robot(tls_files, tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(onboard, "PUSH_WAIT", 0.2)
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, bport):
            ob = onboard.Onboard(app.store, Config())
            ctx = Context(app.robot, [ob])
            server = await web.serve("127.0.0.1", 0, app.robot.state, ctx=ctx)
            port = server.sockets[0].getsockname()[1]

            async def post(path, body):
                status, _, data = await http_request(port, "POST", path, json.dumps(body).encode(),
                                                     {"Content-Type": "application/json"}, tls=False)
                return status, json.loads(data)
            try:
                status, _ = await post("/api/setup/licence/generate", {})
                assert status == 403 and not (app.store.root / "setup.json").exists()  # loopback is not ingress
                monkeypatch.setattr(web, "INGRESS_PEERS", {"127.0.0.1"})
                task = asyncio.create_task(post("/api/setup/licence/backup", {}))
                cmd = await ctrl(c)
                assert cmd["method"] == "action" and cmd["params"]["siid"] == 10001 and cmd["params"]["aiid"] == 5
                await reply(c, cmd["id"], read_reply(ALI))
                assert (await task)[0] == 200
                assert (await post("/api/setup/licence/generate", {}))[0] == 200
                task = asyncio.create_task(post("/api/setup/licence/switch", {"confirm": "SWITCH"}))
                cmd = await ctrl(c)
                assert cmd["method"] == "get_properties"
                await reply(c, cmd["id"], [{"siid": i["siid"], "piid": i["piid"], "code": 0,
                                            "value": 6 if i["siid"] == 2 else 0} for i in cmd["params"]])
                cmd = await ctrl(c)
                s = setup_json(app.store)
                assert cmd["method"] == "vendor_lic" and list(cmd["params"].items()) == [
                    ("vendor", "tx"), ("productKey", s["tx_product_key"]), ("deviceName", s["tx_device_name"]),
                    ("deviceSecret", s["tx_device_secret"])]
                cmd = await ctrl(c)  # after PUSH_WAIT: read back the licence the robot now runs
                assert cmd["method"] == "get_properties"
                assert [(i["siid"], i["piid"]) for i in cmd["params"]] == [(10001, 11)]
                await reply(c, cmd["id"], [{"siid": 10001, "piid": 11, "code": 0,
                                            "value": '{"vendor":"tx","initStatus":1}'}])
                status, body = await task  # no reply from the robot: sent, not answered
                assert status == 200 and body["reply"] is False and body["taken"] is True
                task = asyncio.create_task(post("/api/setup/licence/rollback", {"confirm": "ROLLBACK"}))
                cmd = await ctrl(c)  # not rate-limited by the switch just before
                await reply(c, cmd["id"], [{"siid": i["siid"], "piid": i["piid"], "code": 0,
                                            "value": 6 if i["siid"] == 2 else 0} for i in cmd["params"]])
                cmd = await ctrl(c)
                assert cmd["method"] == "vendor_lic" and list(cmd["params"].items()) == list(ALI.items())
                await reply(c, cmd["id"], {"code": 0})
                cmd = await ctrl(c)
                assert cmd["method"] == "get_properties"
                assert [(i["siid"], i["piid"]) for i in cmd["params"]] == [(10001, 11)]
                await reply(c, cmd["id"], [{"siid": 10001, "piid": 11, "code": 0,
                                            "value": '{"vendor":"ali","initStatus":1}'}])
                assert await task == (200, {"ok": True, "sent": True, "reply": True, "robot_vendor": "ali",
                                            "taken": True})
                status, _, data = await http_request(port, "GET", "/api/state", tls=False)
                assert s["tx_device_secret"] not in data.decode() and "backup-placeholder" not in data.decode()
            finally:
                await httpd.stop(server)
    run(go())


def test_no_new_licence_while_the_robot_uses_the_generated_one(tmp_path):
    async def go():
        store, ob = setup(tmp_path)
        await generated(ob, store)
        store.write_atomic("setup.json", json.dumps({**setup_json(store), "licence_active": "generated"}).encode())
        secret = setup_json(store)["tx_device_secret"]
        assert (await hit(ob, None, "POST", "/api/setup/licence/generate", {"replace": True}))[0] == 409
        assert setup_json(store)["tx_device_secret"] == secret
    run(go())


def test_waiting_for_task_counts_as_docked_only_on_the_dock(tmp_path):
    async def go():
        ob = setup(tmp_path)[1]
        for charge, task, ok in ((1, 0, True), (3, 0, True), (2, 0, False), (1, 1, False)):
            assert await ob._docked_idle(FakeCtx(ob.store, state=29, charge=charge, task=task)) is ok
        assert not await ob._docked_idle(FakeCtx(ob.store, state=2))
    run(go())
