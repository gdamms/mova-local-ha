import base64
import json

import pytest

from mova_local.guard import DEBUG, INTERNAL, RELAY, Denied, Guard
from mova_local.store import Store

DID = "1000000001"  # placeholder
ORIGINS = [RELAY, DEBUG, INTERNAL]
PHOTO = "/data/record/ai_image/123_ab-c.jpg"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def guard(tmp_path, clock):
    store = Store(tmp_path)
    # a stored backup (not tx, so it never equals a test licence): the debug licence path needs one (audit #2)
    store.write_atomic("secrets/licence_backup.json", json.dumps({"vendor": "ali", "licence": "placeholder"}).encode())
    return Guard(store, clock=clock)


def upload(name, obj="x.jpg", pwd=""):
    value = json.dumps({"name": name, "object": obj, "pwd": pwd})
    return {"did": DID, "siid": 4, "aiid": 6, "in": [{"piid": 10, "value": value}]}


def raw_upload(value):
    return {"did": DID, "siid": 4, "aiid": 6, "in": [{"piid": 10, "value": value}]}


def tx_licence(**over):
    lic = {"vendor": "tx", "productKey": "PKPLACEHOLDER", "deviceName": "dn_placeholder",
           "deviceSecret": base64.b64encode(b"not-a-real-secret").decode()}
    lic.update(over)
    return lic


def ledger_text(tmp_path):
    p = tmp_path / "ai_image_requests.txt"
    return p.read_text() if p.exists() else ""


# allowed calls: a guard that denies everything must fail these


@pytest.mark.parametrize("origin", ORIGINS)
def test_allowed_basic_calls(guard, origin):
    guard.check("action", {"did": DID, "siid": 7, "aiid": 1, "in": []}, origin)
    guard.check("action", {"did": DID, "siid": 4, "aiid": 1, "in": [{"piid": 1, "value": 18}, {"piid": 10, "value": "2,1"}]}, origin)
    guard.check("get_properties", [{"did": DID, "siid": 3, "piid": 1}], origin)
    guard.check("set_properties", [{"did": DID, "siid": 4, "piid": 4, "value": 1}], origin)
    guard.check("wifi.info", {}, origin)


# R1


@pytest.mark.parametrize("origin", ORIGINS)
@pytest.mark.parametrize("method", ["miIO.restore", "miIO.reboot", "", "ACTION", "action "])
def test_r1_off_list_methods_denied(guard, origin, method):
    with pytest.raises(Denied):
        guard.check(method, {}, origin)


@pytest.mark.parametrize("method, origin", [(["action"], RELAY), (None, RELAY), ("action", ["relay"]), ("action", None)])
def test_non_string_method_or_origin_denied(guard, method, origin):
    with pytest.raises(Denied):
        guard.check(method, {"did": DID, "siid": 7, "aiid": 1, "in": []}, origin)


def test_unknown_origin_denied(guard):
    with pytest.raises(Denied):
        guard.check("action", {"did": DID, "siid": 7, "aiid": 1, "in": []}, "web")


# R2


def test_r2_ai_image_allowed_once(guard):
    guard.check("action", upload(PHOTO), RELAY)


@pytest.mark.parametrize("name", [
    "/data/config/region",
    "/data/config/x",
    "/tmp/x",
    "/data/log/ai_record/lv1.h264",          # not issued
    "/data/fileManage/1700000000.jpg",       # not issued
    "/data/record/ai_image/../config/region.jpg",
    "/data/record/ai_image/a/b.jpg",
    "/data/record/ai_image/1.jpg\n",
    "/data/record/ai_image/1.png",
    "data/record/ai_image/1.jpg",
    "",
])
def test_r2_names_denied(guard, name):
    with pytest.raises(Denied):
        guard.check("action", upload(name), RELAY)


@pytest.mark.parametrize("params", [
    raw_upload("{not json"),
    raw_upload("[]"),
    {"did": DID, "siid": 4, "aiid": 6, "in": [{"piid": 10, "value": {"name": PHOTO}}]},
    {"did": DID, "siid": 4, "aiid": 6, "in": []},
    {"did": DID, "siid": 4, "aiid": 6},
    {"did": DID, "siid": 4, "aiid": 6, "in": [{"piid": 10, "value": json.dumps({"name": PHOTO, "object": "o", "pwd": ""})},
                                             {"piid": 10, "value": json.dumps({"name": "/data/config/region", "object": "o", "pwd": ""})}]},
    {"did": DID, "siid": "4", "aiid": 6, "in": []},
    {"did": DID, "siid": 4.0, "aiid": 6, "in": []},
    {"did": DID, "siid": 4, "aiid": True, "in": []},
    [{"did": DID, "siid": 4, "aiid": 6, "in": []}],
    upload(PHOTO, pwd="x"),
    upload(PHOTO, obj=""),
    raw_upload(json.dumps({"name": PHOTO, "object": "x.jpg", "pwd": "", "extra": 1})),   # extra body key
    raw_upload(json.dumps({"name": PHOTO, "object": "x.jpg"})),                          # pwd missing
    {"did": DID, "siid": 4, "aiid": 6, "in": [{"piid": 11, "value": json.dumps({"name": PHOTO, "object": "x.jpg", "pwd": ""})}]},
])
def test_r2_malformed_upload_denied(guard, params):
    with pytest.raises(Denied):
        guard.check("action", params, RELAY)


def test_r2_duplicate_body_key_denied(guard, tmp_path):
    # Forbidden name first, allowed name last: Python's json keeps the last, a firmware parser may keep the first.
    value = '{"name": "/data/config/region", "name": "%s", "object": "x.jpg", "pwd": ""}' % PHOTO
    with pytest.raises(Denied):
        guard.check("action", raw_upload(value), RELAY)
    assert ledger_text(tmp_path) == ""


def test_r2_issued_clip_allowed_once(guard):
    guard.issue("/data/log/ai_record/lv1700000000000.h264")
    guard.check("action", upload("/data/log/ai_record/lv1700000000000.h264"), INTERNAL)
    with pytest.raises(Denied):
        guard.check("action", upload("/data/log/ai_record/lv1700000000000.h264"), INTERNAL)


def test_r22_album_path_is_never_issued_for_an_empty_pwd(guard, tmp_path):
    # 0.3.7 issued /data/fileManage/<ts>.jpg with pwd "": that upload deletes the album file (R22)
    with pytest.raises(ValueError):
        guard.issue("/data/fileManage/1700000000.jpg")
    guard.issue_album(["1700000000.jpg"])
    for origin in ORIGINS:
        with pytest.raises(Denied):
            guard.check("action", upload("/data/fileManage/1700000000.jpg", obj="album_" + "0" * 32 + ".jpg"), origin)
    assert ledger_text(tmp_path) == "" and not (tmp_path / "album_requests.jsonl").exists()


@pytest.mark.parametrize("path", ["/data/config/region", "/tmp/x.h264", "/data/log/ai_record/../x.h264",
                                  "/data/record/ai_image/1.jpg"])
def test_r2_issue_refuses_other_paths(guard, path):
    with pytest.raises(ValueError):
        guard.issue(path)


@pytest.mark.parametrize("origin", [RELAY, DEBUG])
def test_low_issued_name_only_from_internal(guard, tmp_path, origin):
    guard.issue("/data/log/ai_record/lv1.h264")
    with pytest.raises(Denied):
        guard.check("action", upload("/data/log/ai_record/lv1.h264"), origin)
    assert ledger_text(tmp_path) == ""
    guard.check("action", upload("/data/log/ai_record/lv1.h264"), INTERNAL)  # still issued


def test_low_issued_name_expires(guard, clock):
    guard.issue("/data/log/ai_record/lv2.h264")
    clock.now += 121
    with pytest.raises(Denied):
        guard.check("action", upload("/data/log/ai_record/lv2.h264"), INTERNAL)


def test_low_issued_name_valid_before_expiry(guard, clock):
    guard.issue("/data/log/ai_record/lv3.h264")
    clock.now += 119
    guard.check("action", upload("/data/log/ai_record/lv3.h264"), INTERNAL)


# H1: exact key sets, case variants denied


@pytest.mark.parametrize("method, params", [
    ("action", {"SIID": 4, "AIID": 6, "siid": 7, "aiid": 1, "in": []}),
    ("action", {"did": DID, "siid": 7, "aiid": 1, "in": [], "extra": 1}),
    ("action", {"did": DID, "Did": DID, "siid": 7, "aiid": 1, "in": []}),
    ("action", {"did": DID, "siid": 7, "aiid": 1, "in": [{"piid": 1, "value": 1, "x": 2}]}),
    ("action", {"did": DID, "siid": 7, "aiid": 1, "in": [{"PIID": 10, "piid": 1, "value": "v"}]}),
    ("action", {"did": DID, "siid": 7, "aiid": 1, "in": [{"piid": 1}]}),
    ("action", {"did": DID, "siid": 4, "aiid": 6, "in": [{"piid": 10, "Value": "x",
                                                         "value": json.dumps({"name": PHOTO, "object": "x.jpg", "pwd": ""})}]}),
    ("get_properties", [{"did": DID, "siid": 3, "piid": 1, "x": 1}]),
    ("get_properties", [{"did": DID, "SIID": 3, "siid": 3, "piid": 1}]),
    ("set_properties", [{"did": DID, "siid": 3, "piid": 1, "value": 1, "x": 1}]),
    ("set_properties", [{"did": DID, "siid": 3, "piid": 1}]),
    ("vendor_lic", tx_licence(extra="1")),
    ("vendor_lic", tx_licence(VENDOR="tx")),
    ("vendor_lic", tx_licence(productkey="PKPLACEHOLDER")),
    ("wifi.info", {"x": 1}),
])
def test_h1_unknown_or_case_variant_keys_denied(guard, method, params):
    with pytest.raises(Denied):
        guard.check(method, params, DEBUG)


def test_h1_upload_body_case_variant_denied(guard):
    value = json.dumps({"name": PHOTO, "NAME": "/data/config/region", "object": "x.jpg", "pwd": ""})
    with pytest.raises(Denied):
        guard.check("action", raw_upload(value), RELAY)


# H2: object and id shape


@pytest.mark.parametrize("obj", ["a/b.jpg", 'a"b.jpg', "a\x01b", "x" * 129, ".hidden", "..", "a b.jpg", "a\\b"])
def test_h2_object_name_denied(guard, obj):
    with pytest.raises(Denied):
        guard.check("action", upload(PHOTO, obj=obj), RELAY)


def test_h2_object_name_at_cap_allowed(guard):
    guard.check("action", upload(PHOTO, obj="o" * 128), RELAY)


@pytest.mark.parametrize("name", ["/data/record/ai_image/..jpg", "/data/record/ai_image/...jpg",
                                  "/data/record/ai_image/.x.jpg", "/data/record/ai_image/" + "1" * 129 + ".jpg"])
def test_h2_ai_image_id_denied(guard, name):
    with pytest.raises(Denied):
        guard.check("action", upload(name), RELAY)


def test_h2_ai_image_id_at_cap_allowed(guard):
    guard.check("action", upload("/data/record/ai_image/" + "1" * 128 + ".jpg"), RELAY)


# H3: canonical output, strict UTF-8 before the ledger


def test_h3_upload_returns_canonical_value(guard):
    messy = '{ "pwd" : "",\n "object": "x.jpg", "name": "%s" }' % PHOTO
    out = guard.check("action", raw_upload(messy), RELAY)
    assert out == {"did": DID, "siid": 4, "aiid": 6, "in": [{"piid": 10, "value":
                   '{"name":"%s","object":"x.jpg","pwd":""}' % PHOTO}]}


@pytest.mark.parametrize("method, params", [
    ("action", {"did": DID, "siid": 7, "aiid": 1, "in": []}),
    ("action", {"siid": 2, "aiid": 1}),
    ("action", {"did": DID, "siid": 4, "aiid": 1, "in": [{"piid": 1, "value": 18}]}),
    ("get_properties", [{"did": DID, "siid": 3, "piid": 1}, {"did": DID, "siid": 2, "piid": 1}]),
    ("set_properties", [{"did": DID, "siid": 4, "piid": 4, "value": "x"}]),
    ("wifi.info", {}),
])
def test_h3_returns_canonical_params(guard, method, params):
    out = guard.check(method, params, RELAY)
    assert out == params
    assert out is not params


def test_h3_licence_returns_canonical(guard):
    lic = tx_licence()
    out = guard.check("vendor_lic", dict(reversed(lic.items())), DEBUG)
    assert out == lic and list(out) == ["vendor", "productKey", "deviceName", "deviceSecret"]


@pytest.mark.parametrize("method, params", [
    ("action", {"did": DID, "siid": 7, "aiid": 1, "in": [{"piid": 1, "value": "a\ud800b"}]}),
    ("set_properties", [{"did": DID, "siid": 4, "piid": 4, "value": "\udfff"}]),
    ("action", {"did": DID, "siid": 4, "aiid": 6, "in": [{"piid": 10, "value":
                '{"name": "%s", "object": "x\ud800.jpg", "pwd": ""}' % PHOTO}]}),
])
def test_h3_lone_surrogate_denied_before_ledger(guard, tmp_path, method, params):
    with pytest.raises(Denied):
        guard.check(method, params, RELAY)
    assert ledger_text(tmp_path) == ""


@pytest.mark.parametrize("value", [None, [1], {"a": 1}, float("nan")])
def test_h3_non_scalar_values_denied(guard, value):
    with pytest.raises(Denied):
        guard.check("action", {"did": DID, "siid": 7, "aiid": 1, "in": [{"piid": 1, "value": value}]}, RELAY)


@pytest.mark.parametrize("did", [1000000001, "unknown", "", "10/1", "-", "--1", "1-2"])
def test_h3_did_must_be_decimal_string(guard, did):
    with pytest.raises(Denied):
        guard.check("action", {"did": did, "siid": 7, "aiid": 1, "in": []}, RELAY)


def test_h3_negative_did_allowed(guard):
    guard.check("action", {"did": "-1234567890", "siid": 7, "aiid": 1, "in": []}, RELAY)  # issue #1


# M4: id ranges


@pytest.mark.parametrize("method, params", [
    ("action", {"did": DID, "siid": 0, "aiid": 1, "in": []}),
    ("action", {"did": DID, "siid": 65536, "aiid": 1, "in": []}),
    ("action", {"did": DID, "siid": 7, "aiid": -1, "in": []}),
    ("action", {"did": DID, "siid": 7, "aiid": 1, "in": [{"piid": 0, "value": 1}]}),
    ("action", {"did": DID, "siid": 7, "aiid": 1, "in": [{"piid": True, "value": 1}]}),
    ("action", {"did": DID, "siid": 7, "aiid": 1, "in": [{"piid": "1", "value": 1}]}),
    ("get_properties", [{"did": DID, "siid": True, "piid": 1}]),
    ("get_properties", [{"did": DID, "siid": 3, "piid": "1"}]),
    ("set_properties", [{"did": DID, "siid": 3, "piid": 65536, "value": 1}]),
])
def test_m4_id_range_denied(guard, method, params):
    with pytest.raises(Denied):
        guard.check(method, params, RELAY)


def test_m4_id_upper_bound_allowed(guard):
    guard.check("action", {"did": DID, "siid": 65535, "aiid": 1, "in": [{"piid": 65535, "value": 1}]}, RELAY)


# R3


def test_r3_same_path_twice_denied(guard):
    guard.check("action", upload("/data/record/ai_image/9.jpg"), RELAY)
    with pytest.raises(Denied):
        guard.check("action", upload("/data/record/ai_image/9.jpg", obj="other.jpg"), DEBUG)


def test_r3_ledger_written_by_check(guard, tmp_path):
    guard.check("action", upload("/data/record/ai_image/10.jpg"), RELAY)
    assert Store(tmp_path).ledger_add("/data/record/ai_image/10.jpg") is False


def test_r3_denied_name_not_ledgered(guard, tmp_path):
    with pytest.raises(Denied):
        guard.check("action", upload("/data/config/region"), RELAY)
    assert "/data/config/region" not in ledger_text(tmp_path)


def test_r3_unreadable_ledger_denies(tmp_path):
    g = Guard(Store(tmp_path))
    (tmp_path / "ai_image_requests.txt").write_bytes(b"\xff\xfe\n")
    with pytest.raises(Denied):
        g.check("action", upload(PHOTO), RELAY)


# R4


def test_r4_valid_tx_from_debug_allowed(guard):
    guard.check("vendor_lic", tx_licence(), DEBUG)


@pytest.mark.parametrize("lic", [{"vendor": "ali"}, {"vendor": "ali", "licence": "placeholder"},
                                 tx_licence(vendor="ali")])
def test_m1_ali_denied(guard, lic):
    with pytest.raises(Denied):
        guard.check("vendor_lic", lic, DEBUG)


@pytest.mark.parametrize("over", [
    {"productKey": ""}, {"deviceName": ""}, {"deviceSecret": ""},
    {"productKey": "   "}, {"productKey": None}, {"deviceName": 5},
    {"deviceSecret": "not base64!"}, {"deviceSecret": "abc"},
    {"vendor": "xx"}, {"vendor": ""}, {"vendor": None},
])
def test_r4_bad_licence_denied(guard, over):
    with pytest.raises(Denied):
        guard.check("vendor_lic", tx_licence(**over), DEBUG)


B64_VALUE = base64.b64encode(b"not-a-real-secret").decode()


@pytest.mark.parametrize("over", [
    {"productKey": "PK PLACEHOLDER"}, {"productKey": " PKPLACEHOLDER"}, {"productKey": "PKPLACEHOLDER\n"},
    {"productKey": "P" * 65}, {"productKey": "pk!"}, {"deviceName": "dn.placeholder"}, {"deviceName": "d" * 65},
    {"deviceSecret": base64.b64encode(b"x" * 15).decode()},                  # decodes to under 16 bytes
    {"deviceSecret": " " + B64_VALUE}, {"deviceSecret": B64_VALUE + "\n"},
    {"deviceSecret": B64_VALUE[:8] + "!" + B64_VALUE[8:]},                         # valid only under lenient decoding
    {"deviceSecret": base64.urlsafe_b64encode(b"\xfb\xff" * 9).decode()},  # URL-safe alphabet
])
def test_m2_tx_field_shapes_denied(guard, over):
    lenient_ok = "deviceSecret" in over and "!" in over["deviceSecret"]
    if lenient_ok:
        assert len(base64.b64decode(over["deviceSecret"])) >= 16  # the fixture really is lenient-valid
    with pytest.raises(Denied):
        guard.check("vendor_lic", tx_licence(**over), DEBUG)


def test_m2_tx_field_caps_allowed(guard):
    guard.check("vendor_lic", tx_licence(productKey="P" * 64, deviceName="d-_" * 21,
                                         deviceSecret=base64.b64encode(b"x" * 16).decode()), DEBUG)


@pytest.mark.parametrize("field", ["productKey", "deviceName", "deviceSecret", "vendor"])
def test_r4_missing_field_denied(guard, field):
    lic = tx_licence()
    del lic[field]
    with pytest.raises(Denied):
        guard.check("vendor_lic", lic, DEBUG)


@pytest.mark.parametrize("origin", [RELAY, INTERNAL])
def test_r4_not_from_relay_or_internal(guard, origin):
    with pytest.raises(Denied):
        guard.check("vendor_lic", tx_licence(), origin)


def test_r4_params_not_dict_denied(guard):
    with pytest.raises(Denied):
        guard.check("vendor_lic", [tx_licence()], DEBUG)


def test_denied_names_rule(guard):
    with pytest.raises(Denied) as e:
        guard.check("miIO.restore", {}, RELAY)
    assert e.value.rule == "R1"


@pytest.mark.parametrize("origin", [RELAY, DEBUG, INTERNAL])
def test_r12_factory_self_test_write_denied(guard, origin):
    with pytest.raises(Denied) as e:
        guard.check("set_properties", [{"did": DID, "siid": 99, "piid": 8, "value": '{"bittest":[19,0]}'}], origin)
    assert e.value.rule == "R12"


def test_r12_reading_self_test_result_allowed(guard):
    assert guard.check("get_properties", [{"did": DID, "siid": 99, "piid": 8}], RELAY)


@pytest.mark.parametrize("piid", [1, 9, 11, 25, 28, 35, 51, 90])
def test_r12_whole_factory_service_is_read_only(guard, piid):
    with pytest.raises(Denied) as e:
        guard.check("set_properties", [{"did": DID, "siid": 99, "piid": piid, "value": 1}], RELAY)
    assert e.value.rule == "R12"
    assert guard.check("get_properties", [{"did": DID, "siid": 99, "piid": piid}], RELAY)


def test_r12_factory_service_actions_denied(guard):
    with pytest.raises(Denied) as e:
        guard.check("action", {"did": DID, "siid": 99, "aiid": 2, "in": []}, DEBUG)
    assert e.value.rule == "R12"
    assert guard.check("action", {"did": DID, "siid": 7, "aiid": 1, "in": []}, DEBUG)  # positive control


# ---- phase 2 (PHASE2 §B2): R13 map-edit allowlist, R14 tickets, R15 restore URL, R16, R4a ----

import asyncio  # noqa: E402

from mova_local import discovery as disc  # noqa: E402
from mova_local.guard import TICKET_TTL, digest  # noqa: E402

HOST, UPLOAD_PORT = "192.0.2.10", 19980  # RFC 5737 placeholder


@pytest.fixture
def vault_guard(tmp_path, clock):
    return Guard(Store(tmp_path), clock=clock, advertise_host=HOST, upload_port=UPLOAD_PORT)


def compact(obj):
    return json.dumps(obj, separators=(",", ":"))


def edit(body):
    return {"did": DID, "siid": 6, "aiid": 2, "in": [{"piid": 4, "value": body if isinstance(body, str) else compact(body)}]}


def clean(status, extra=None):
    ins = [{"piid": 1, "value": status}] + ([{"piid": 10, "value": extra}] if extra is not None else [])
    return {"did": DID, "siid": 4, "aiid": 1, "in": ins}


def restore(map_id=3, url=f"http://{HOST}:{UPLOAD_PORT}/mapvault/m3-a1b2.tbz2", raw=None):
    value = raw if raw is not None else compact({"map_id": map_id, "map_url": url})
    return [{"did": DID, "siid": 6, "piid": 10, "value": value}]


def ticket(g, kind, method, params, name=None):
    g.issue_edit(kind, digest(method, params), name)


def denied(g, method, params, origin, rule=None):
    with pytest.raises(Denied) as e:
        g.check(method, params, origin)
    if rule:
        assert e.value.rule == rule, str(e.value)


# positive controls: every payload the repo sends today still passes, unchanged, from every origin

def _today():
    out = [("action", {"did": DID, "siid": s, "aiid": a, "in": ins}) for _, (s, a), ins in
           (v for v in disc.BUTTONS.values() if v[1] is not None)]  # find pet, cancel mop again, skip area, test sound
    out += [("action", edit({"sm": {}, "mapid": 3})),  # commands.py select saved map
            ("action", edit({"addclean": [[-500, 100, 200, 900], [0, 0, 1, 1]]})),  # extras add_zone
            ("action", edit({"obstacleignore": [1, 2, 3, 1]})),  # extras obstacle_ignore
            ("action", clean(18, compact({"selects": [[3, 1, 1, 2, 1]]}))),  # room clean
            ("action", clean(2, compact({"MopAgain": 1, "timestamp": 5, "CleanArea": [[0, 0, 1, 1]]}))),  # mop again
            ("set_properties", [{"did": DID, "siid": 28, "piid": 1, "value": 16}]),
            ("set_properties", [{"did": DID, "siid": 4, "piid": 50, "value": '{"k":"SmartHost","v":0}'}])]
    return out


@pytest.mark.parametrize("origin", ORIGINS)
@pytest.mark.parametrize("method, params", _today())
def test_p2_payloads_sent_today_still_pass(guard, origin, method, params):
    assert guard.check(method, params, origin) == params


FREE = ["nsr", "cleanOrder", "cleanareaorder", "customeClean", "nsm", "asa", "hide_sneak",
        "carpetcleanset", "delsr", "vw", "vws", "cpt", "curtain", "spoint", "tpoint", "obstacleignore", "wrp",
        "nrism", "smra", "sm", "RoomMopType", "addclean", "cr", "skipclean", "mapfurniture_v2", "obstacleconfirm",
        "wallInfoV3", "doorInfoV3"]


@pytest.mark.parametrize("key", FREE)
def test_r13_free_keys_pass_from_every_origin(guard, key):
    for origin in ORIGINS:
        assert guard.check("action", edit({key: {}, "mapid": 1}), origin) == edit({key: {}, "mapid": 1})


@pytest.mark.parametrize("value", [
    {"unknown": 1}, {"sm": {}, "cleanup": 1}, {"SM": {}}, {"mapid": 1}, {}, [1], '"sm"', "5", "null",
    {"mapfurniture": []}, {"mfet": []},  # v1 furniture form: not built (PLAN3 slice F)
    {"wallInfoV2": {}}, {"wallInfoV3": [], "wallInfoV2": {}},  # v2 wall form: not built (WallEditPage)
    '{"sm":{},"sm":{}}', '{"sm": {"a": 1, "a": 2}}', "not json", '{"sm":NaN}', '{"sm":Infinity}',
    "[" * 5000 + "]" * 5000, '{"sm":' + "[" * 5000 + "]" * 5000 + "}",
])
def test_r13_denied_map_edit_values(guard, value):
    params = edit(value if isinstance(value, str) else compact(value))
    for origin in ORIGINS:
        denied(guard, "action", params, origin, "R13")


@pytest.mark.parametrize("ins", [
    [], [{"piid": 4, "value": '{"sm":{}}'}, {"piid": 4, "value": '{"sm":{}}'}],
    [{"piid": 4, "value": '{"sm":{}}'}, {"piid": 1, "value": 1}], [{"piid": 2, "value": '{"sm":{}}'}],
    [{"piid": 4, "value": 5}],
])
def test_r13_map_edit_needs_exactly_one_piid4_string(guard, ins):
    denied(guard, "action", {"did": DID, "siid": 6, "aiid": 2, "in": ins}, INTERNAL, "R13")


def test_r13_map_edit_without_in_denied(guard):
    denied(guard, "action", {"did": DID, "siid": 6, "aiid": 2}, INTERNAL, "R13")


def test_r13_republishes_canonical_json(guard):
    out = guard.check("action", edit('{ "nrism" : {"3": {"name": "Zz"}},\n "mapid":3 }'), RELAY)
    assert out["in"] == [{"piid": 4, "value": '{"nrism":{"3":{"name":"Zz"}},"mapid":3}'}]


# R14 tickets

TICKETED = [("action", edit({"msr": [1, 2], "mapid": 3}), "map"),
            ("action", edit({"dsrid": [0, 0, 10, 10, 2], "mapid": 3}), "map"),
            ("action", edit({"cw": 5, "mapid": 3}), "map"),
            ("action", edit({"cm": {}, "mapid": 3}), "map"),
            ("action", edit({"sm": {}, "cm": {}, "mapid": 3}), "map"),
            ("action", clean(21), "mapping"),
            ("action", clean(2, "3"), "mapping")]


@pytest.mark.parametrize("method, params, kind", TICKETED)
def test_r14_ticket_key_without_ticket_denied(guard, method, params, kind):
    for origin in ORIGINS:
        denied(guard, method, params, origin, "R14")


@pytest.mark.parametrize("method, params, kind", TICKETED)
def test_r14_valid_ticket_from_relay_and_debug_denied(guard, method, params, kind):
    for origin in (RELAY, DEBUG):
        ticket(guard, kind, method, params)
        denied(guard, method, params, origin, "R14")


@pytest.mark.parametrize("method, params, kind", TICKETED)
def test_r14_ticket_is_one_use_from_internal(guard, method, params, kind):
    ticket(guard, kind, method, params)
    assert guard.check(method, params, INTERNAL) == params
    denied(guard, method, params, INTERNAL, "R14")  # consumed


@pytest.mark.parametrize("method, params, kind", TICKETED)
def test_r14_expired_ticket_denied(guard, clock, method, params, kind):
    ticket(guard, kind, method, params)
    clock.now += TICKET_TTL + 0.001
    denied(guard, method, params, INTERNAL, "R14")


def test_r14_ticket_valid_just_before_expiry(guard, clock):
    params = edit({"cw": 0, "mapid": 3})
    ticket(guard, "map", "action", params)
    clock.now += TICKET_TTL - 0.001
    assert guard.check("action", params, INTERNAL) == params


def test_r14_ticket_for_other_params_or_kind_denied(guard):
    ticket(guard, "map", "action", edit({"cm": {}, "mapid": 4}))
    denied(guard, "action", edit({"cm": {}, "mapid": 3}), INTERNAL, "R14")  # other map
    ticket(guard, "mapping", "action", edit({"cm": {}, "mapid": 3}))
    denied(guard, "action", edit({"cm": {}, "mapid": 3}), INTERNAL, "R14")  # other kind
    ticket(guard, "map", "action", edit({"cm": {}, "mapid": 3}))
    assert guard.check("action", edit({"cm": {}, "mapid": 3}), INTERNAL)  # positive control


@pytest.mark.parametrize("ins", [
    [{"piid": 1, "value": 18}, {"piid": 1, "value": 21}],
    [{"piid": 1, "value": 2}, {"piid": 10, "value": 3}], [{"piid": 1, "value": 2}, {"piid": 10, "value": " 3"}],
    [{"piid": 1, "value": 2}, {"piid": 10, "value": "3,1"}], [{"piid": 10, "value": "3"}, {"piid": 1, "value": 2}],
    [{"piid": 1, "value": 2}, {"piid": 10, "value": "x"}, {"piid": 10, "value": "3"}],
])
def test_r14_loose_mapping_values_need_a_ticket(guard, ins):
    denied(guard, "action", {"did": DID, "siid": 4, "aiid": 1, "in": ins}, INTERNAL, "R14")


def test_r14_issue_edit_validates(guard):
    good = digest("action", edit({"cm": {}}))
    for kind, dig, name in (("other", good, None), ("map", "x" * 64, None), ("map", good[:10], None),
                            ("restore", good, None), ("restore", good, "../x"), ("map", good, "x")):
        with pytest.raises(ValueError):
            guard.issue_edit(kind, dig, name)


def test_r14_digest_ignores_did_and_outer_key_order():
    params = edit({"cw": 5, "mapid": 3})
    assert digest("action", params) == digest("action", {"in": params["in"], "aiid": 2, "siid": 6})
    assert digest("action", params) != digest("action", edit({"cw": 1, "mapid": 3}))
    assert digest("action", params) != digest("set_properties", params)


def test_r14_ticket_through_robot_call(tls_files, tmp_path):
    """The guard sees the params with did added by robot.call; the ticket issued without did still matches."""
    from test_cloud_api import app_ctx, ctrl, reply

    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, bport):
            params = {"siid": 6, "aiid": 2, "in": [{"piid": 4, "value": '{"cw":5,"mapid":3}'}]}
            with pytest.raises(Denied):
                await app.robot.call("action", params)  # no ticket
            app.robot.guard.issue_edit("map", digest("action", params))
            task = asyncio.create_task(app.robot.call("action", params))
            cmd = await ctrl(c)
            assert cmd["params"] == {"did": "1000000001", **params}
            await reply(c, cmd["id"], {"code": 0})
            assert await task == {"code": 0}
    asyncio.run(asyncio.wait_for(go(), 10))


# R15 restore URL, 6.16

def test_r15_restore_with_ticket_passes_once(vault_guard):
    ticket(vault_guard, "restore", "set_properties", restore(), "m3-a1b2.tbz2")
    assert vault_guard.check("set_properties", restore(), INTERNAL) == restore()
    denied(vault_guard, "set_properties", restore(), INTERNAL, "R14")


@pytest.mark.parametrize("params", [
    restore(url=f"http://198.51.100.9:{UPLOAD_PORT}/mapvault/m3-a1b2.tbz2"),  # foreign host
    restore(url=f"https://{HOST}:{UPLOAD_PORT}/mapvault/m3-a1b2.tbz2"),
    restore(url=f"http://{HOST}:8443/mapvault/m3-a1b2.tbz2"),
    restore(url=f"http://{HOST}:{UPLOAD_PORT}/uploads/m3-a1b2.tbz2"),  # outside /mapvault/
    restore(url=f"http://{HOST}:{UPLOAD_PORT}/mapvault/../m3-a1b2.tbz2"),
    restore(url=f"http://{HOST}:{UPLOAD_PORT}/mapvault/other.tbz2"),  # not the name in the ticket
    restore(url=f"http://{HOST}:{UPLOAD_PORT}/mapvault/m3-a1b2.tbz2?x=1"),
    restore(map_id="3"), restore(map_id=True), restore(map_id=-1),
    restore(raw=compact({"map_id": 3, "map_url": f"http://{HOST}:{UPLOAD_PORT}/mapvault/m3-a1b2.tbz2", "x": 1})),
    restore(raw=compact({"map_id": 3})), restore(raw="not json"), restore(raw='{"map_id":3,"map_id":4}'),
    restore(raw=5),
])
def test_r15_bad_restore_denied_even_with_a_ticket(vault_guard, params):
    ticket(vault_guard, "restore", "set_properties", params, "m3-a1b2.tbz2")
    denied(vault_guard, "set_properties", params, INTERNAL)


def test_r15_restore_must_be_alone(vault_guard):
    params = restore() + [{"did": DID, "siid": 4, "piid": 4, "value": 1}]
    ticket(vault_guard, "restore", "set_properties", params, "m3-a1b2.tbz2")
    denied(vault_guard, "set_properties", params, INTERNAL, "R15")


def test_r15_restore_from_relay_or_debug_denied(vault_guard):
    for origin in (RELAY, DEBUG):
        ticket(vault_guard, "restore", "set_properties", restore(), "m3-a1b2.tbz2")
        denied(vault_guard, "set_properties", restore(), origin)


def test_r15_restore_denied_without_a_configured_host(guard):
    ticket(guard, "restore", "set_properties", restore(), "m3-a1b2.tbz2")
    denied(guard, "set_properties", restore(), INTERNAL, "R15")


@pytest.mark.parametrize("origin", ORIGINS)
def test_r15_restore_map_from_data_denied(vault_guard, origin):
    params = [{"did": DID, "siid": 6, "piid": 16, "value": "x"}]
    ticket(vault_guard, "restore", "set_properties", params, "m3-a1b2.tbz2")
    denied(vault_guard, "set_properties", params, origin, "R15")


# R16 engineering switches

@pytest.mark.parametrize("piid", [23, 26, 31, 33, 34, 41, 79, 85, 93, 94, 103, 108])
def test_r16_engineering_switches_denied(guard, piid):
    for origin in ORIGINS:
        denied(guard, "set_properties", [{"did": DID, "siid": 28, "piid": piid, "value": 0}], origin, "R16")
        denied(guard, "set_properties", [{"did": DID, "siid": 28, "piid": 1, "value": 16},
                                         {"did": DID, "siid": 28, "piid": piid, "value": 0}], origin, "R16")
    assert guard.check("get_properties", [{"did": DID, "siid": 28, "piid": piid}], RELAY)  # reads stay allowed


# R4a setup licence

GENERATED = {"tx_product_key": "PK0PLACEHO", "tx_device_name": "dn_placeholder",
             "tx_device_secret": base64.b64encode(b"g" * 32).decode()}
BACKUP = {"vendor": "ali", "licence": "backup-placeholder", "n": 1}


def generated_licence(**over):
    lic = {"vendor": "tx", "productKey": GENERATED["tx_product_key"], "deviceName": GENERATED["tx_device_name"],
           "deviceSecret": GENERATED["tx_device_secret"]}
    lic.update(over)
    return lic


@pytest.fixture
def setup_files(tmp_path):
    store = Store(tmp_path)
    store.write_atomic("setup.json", json.dumps(GENERATED).encode())
    store.write_atomic("secrets/licence_backup.json", json.dumps(BACKUP).encode())
    return tmp_path


def test_r4a_generated_licence_from_internal(guard, setup_files):
    assert guard.check("vendor_lic", generated_licence(), INTERNAL) == generated_licence()


def test_r4a_generated_licence_compared_in_canonical_order(guard, setup_files):
    out = guard.check("vendor_lic", dict(reversed(list(generated_licence().items()))), INTERNAL)
    assert list(out) == ["vendor", "productKey", "deviceName", "deviceSecret"] and out == generated_licence()


def test_r4a_backup_object_from_internal(guard, setup_files):
    out = guard.check("vendor_lic", dict(BACKUP), INTERNAL)
    assert out == BACKUP and json.dumps(out) == json.dumps(BACKUP)


@pytest.mark.parametrize("params", [
    generated_licence(productKey="PK0PLACEHP"), generated_licence(deviceSecret=base64.b64encode(b"g" * 31 + b"h").decode()),
    {**BACKUP, "n": 2}, {**BACKUP, "n": True}, {**BACKUP, "n": 1.0}, {**BACKUP, "extra": 1},
    {"licence": "backup-placeholder", "vendor": "ali", "n": 1},
])
def test_r4a_one_byte_changed_denied(guard, setup_files, params):
    denied(guard, "vendor_lic", params, INTERNAL, "R4")


def test_r4a_needs_the_backup_file(guard, setup_files):
    (setup_files / "secrets" / "licence_backup.json").unlink()
    denied(guard, "vendor_lic", generated_licence(), INTERNAL, "R4")
    denied(guard, "vendor_lic", dict(BACKUP), INTERNAL, "R4")


def test_r4a_backup_file_must_hold_an_object(guard, setup_files):
    (setup_files / "secrets" / "licence_backup.json").write_text("[1]")
    denied(guard, "vendor_lic", generated_licence(), INTERNAL, "R4")


def test_r4a_r4_checks_still_apply_to_the_generated_licence(guard, setup_files):
    (setup_files / "setup.json").write_text(json.dumps({**GENERATED, "tx_device_secret": "abc"}))
    denied(guard, "vendor_lic", generated_licence(deviceSecret="abc"), INTERNAL, "R4")


def test_r4a_relay_still_denied_and_debug_unchanged(guard, setup_files):
    denied(guard, "vendor_lic", generated_licence(), RELAY, "R4")
    denied(guard, "vendor_lic", dict(BACKUP), DEBUG, "R4")  # the debug path stays tx-only
    assert guard.check("vendor_lic", tx_licence(), DEBUG) == tx_licence()


@pytest.mark.parametrize("backup", [{}, {"vendor": "tx", "productKey": "PK0PLACEHO", "deviceName": "dn",
                                         "deviceSecret": ""}])
def test_r4a_backup_must_be_a_sound_licence(guard, setup_files, backup):
    (setup_files / "secrets" / "licence_backup.json").write_text(json.dumps(backup))
    denied(guard, "vendor_lic", dict(backup), INTERNAL, "R4")


# audit 05/12: licence read, camera PIN change, shortcut delete, debug licence push without backup

LICENCE_READ = {"did": DID, "siid": 10001, "aiid": 5, "in": [{"piid": 1151, "value": '{"session":"00"}'}]}
PIN_VERIFY = {"did": DID, "siid": 10001, "aiid": 4,
              "in": [{"piid": 1102, "value": '{"oldcode":"ab","lazymode":0,"session":"00"}'}]}
PIN_CHANGE = {"did": DID, "siid": 10001, "aiid": 4,
              "in": [{"piid": 1102, "value": '{"oldcode":"ab","newcode":"cd","session":"00"}'}]}
SHORTCUT_DELETE = {"did": DID, "siid": 4, "aiid": 8,
                   "in": [{"piid": 10, "value": '{"cmd":"EDIT_COMMAND","params":{"id":33,"type":4}}'}]}


@pytest.mark.parametrize("origin", [RELAY, DEBUG])
def test_licence_read_internal_only(guard, origin):
    with pytest.raises(Denied):
        guard.check("action", LICENCE_READ, origin)
    guard.check("action", LICENCE_READ, INTERNAL)


@pytest.mark.parametrize("origin", ORIGINS)
def test_camera_pin_change_never_sent(guard, origin):
    with pytest.raises(Denied):
        guard.check("action", PIN_CHANGE, origin)


@pytest.mark.parametrize("value", ['{"oldcode":"ab","lazymode":0,"session":"00","x":1}', "not json", '["oldcode"]'])
def test_camera_pin_action_other_forms_denied(guard, value):
    params = {**PIN_VERIFY, "in": [{"piid": 1102, "value": value}]}
    with pytest.raises(Denied):
        guard.check("action", params, INTERNAL)


@pytest.mark.parametrize("origin", [RELAY, DEBUG])
def test_camera_pin_verify_internal_only(guard, origin):
    with pytest.raises(Denied):
        guard.check("action", PIN_VERIFY, origin)
    guard.check("action", PIN_VERIFY, INTERNAL)


@pytest.mark.parametrize("origin", [RELAY, DEBUG])
def test_shortcut_delete_not_from_lan(guard, origin):
    ticket(guard, "shortcut", "action", SHORTCUT_DELETE)
    with pytest.raises(Denied):
        guard.check("action", SHORTCUT_DELETE, origin)
    guard.check("action", SHORTCUT_DELETE, INTERNAL)  # the ticket survived the denied relay try


def test_debug_licence_push_needs_backup(tmp_path, clock):
    with pytest.raises(Denied):
        Guard(Store(tmp_path / "fresh"), clock=clock).check("vendor_lic", tx_licence(), DEBUG)


# ---- phase 3 (PLAN3 §2): B3, R13, R16-R20 ----------------------------------------------------------------------

def pin_action(piid, body):
    value = body if isinstance(body, str) else compact(body)
    return {"did": DID, "siid": 10001, "aiid": 4, "in": [{"piid": piid, "value": value}]}


PIN_SET = pin_action(1101, {"oldcode": "ab", "newcode": "cd", "session": "00"})


HASH = "ab" * 32  # a sha256-shaped placeholder
# PIN removal and first set (option camera_pin_remove): the only forms sent, each with its ticket kind
PIN_STATE = pin_action(1100, {"session": "00"})
PIN_REMOVE = pin_action(1103, {"session": "00"})
PIN_FIRST = pin_action(1101, {"newcode": HASH, "session": "00"})
PIN_ARM = pin_action(1104, {"value": 1, "session": "00"})
PIN_DISARM = pin_action(1104, {"value": 0, "session": "00"})
PIN_TICKETED = [(PIN_REMOVE, "pin_remove"), (PIN_FIRST, "pin_set"), (PIN_ARM, "pin_arm"), (PIN_DISARM, "pin_arm")]
PIN_KINDS = ("pin", "pin_remove", "pin_set", "pin_arm", "map")


# Deliberately changed with the PIN removal: 1100, 1103, 1104 and 1101 without oldcode were denied from every origin
# in every form. Now one exact form of each is sent from INTERNAL (tests below); every other form stays denied
# everywhere, whatever ticket exists.
@pytest.mark.parametrize("piid, body", [
    (1103, {}), (1103, {"session": "00", "value": 1}), (1103, {"session": ""}), (1103, {"session": 5}),
    (1103, {"oldcode": "ab", "session": "00"}), (1103, "not json"), (1103, '{"session":"00","session":"01"}'),
    (1104, {"value": 1}), (1104, {"value": 0}), (1104, {"value": 2, "session": "00"}),
    (1104, {"value": True, "session": "00"}), (1104, {"value": "1", "session": "00"}),
    (1104, {"value": 1.0, "session": "00"}), (1104, {"value": -1, "session": "00"}), (1104, {"session": "00"}),
    (1104, {"value": 1, "session": "00", "x": 1}),
    (1101, {"oldcode": "ab", "session": "00"}), (1101, {"newcode": "cd", "session": "00"}), (1101, {"newcode": HASH}),
    (1101, {"newcode": HASH.upper(), "session": "00"}), (1101, {"newcode": HASH, "session": "00", "lazymode": 0}),
    (1101, {"newcode": HASH, "session": "a b"}), (1101, {"session": "00"}),
    (1100, {}), (1100, {"session": "00", "x": 1}), (1100, {"session": "s" * 65}), (1100, {"session": None}),
    (1100, {"value": 1, "session": "00"}),
    (1105, {"oldcode": "ab"}), (1105, {"session": "00"}), (1099, {"session": "00"}),
    (1102, {"oldcode": "ab", "newcode": "cd", "session": "00"}),
])
def test_b3_pin_forms_denied_everywhere_whatever_the_ticket(guard, piid, body):
    params = pin_action(piid, body)
    for origin in ORIGINS:
        denied(guard, "action", params, origin, "R17")
    for kind in PIN_KINDS:
        ticket(guard, kind, "action", params)
    for origin in ORIGINS:
        denied(guard, "action", params, origin, "R17")


def test_pin_state_read_is_internal_only_and_needs_no_ticket(guard):
    assert guard.check("action", PIN_STATE, INTERNAL) == PIN_STATE
    for origin in (RELAY, DEBUG):
        denied(guard, "action", PIN_STATE, origin, "R17")


@pytest.mark.parametrize("params, kind", PIN_TICKETED)
def test_pin_removal_forms_need_their_own_ticket(guard, params, kind):
    denied(guard, "action", params, INTERNAL, "R14")
    for other in PIN_KINDS:
        if other != kind:
            ticket(guard, other, "action", params)
            denied(guard, "action", params, INTERNAL, "R14")  # another kind opens nothing
    ticket(guard, kind, "action", params)
    assert guard.check("action", params, INTERNAL) == params  # control
    denied(guard, "action", params, INTERNAL, "R14")  # one ticket, one call


@pytest.mark.parametrize("params, kind", PIN_TICKETED)
@pytest.mark.parametrize("origin", [RELAY, DEBUG])
def test_pin_removal_forms_closed_to_the_relay_and_the_debug_endpoint(guard, params, kind, origin):
    ticket(guard, kind, "action", params)
    denied(guard, "action", params, origin, "R17")
    assert guard.check("action", params, INTERNAL) == params  # the ticket survived the denied try


def test_pin_ticket_covers_the_exact_params_only(guard):
    ticket(guard, "pin_arm", "action", PIN_DISARM)
    denied(guard, "action", PIN_ARM, INTERNAL, "R14")  # a disarm ticket does not arm
    ticket(guard, "pin_remove", "action", PIN_REMOVE)
    denied(guard, "action", pin_action(1103, {"session": "01"}), INTERNAL, "R14")  # another session
    ticket(guard, "pin_set", "action", PIN_FIRST)
    denied(guard, "action", pin_action(1101, {"newcode": "cd" * 32, "session": "00"}), INTERNAL, "R14")
    denied(guard, "action", PIN_SET, INTERNAL, "R14")  # the first-set ticket does not open a PIN change
    ticket(guard, "pin", "action", PIN_SET)
    assert guard.check("action", PIN_SET, INTERNAL) == PIN_SET  # control: the change keeps its own kind


def test_pin_tickets_expire(guard, clock):
    ticket(guard, "pin_remove", "action", PIN_REMOVE)
    clock.now += 121
    denied(guard, "action", PIN_REMOVE, INTERNAL, "R14")


def test_pin_canonical_text_is_what_was_read(guard):
    spaced = pin_action(1104, '{ "value": 1, "session": "00" }')
    ticket(guard, "pin_arm", "action", PIN_ARM)  # the ticket is over the canonical text
    assert guard.check("action", spaced, INTERNAL) == PIN_ARM


@pytest.mark.parametrize("body", [{"oldcode": "ab", "lazymode": 0, "session": "00"}, {"oldcode": "ab", "session": "00"},
                                  {"oldcode": "ab"}])
def test_b3_verify_is_piid_1102_only(guard, body):
    assert guard.check("action", pin_action(1102, body), INTERNAL) == pin_action(1102, body)  # control
    denied(guard, "action", pin_action(1101, body), INTERNAL, "R17")
    denied(guard, "action", pin_action(1103, body), INTERNAL, "R17")


def test_b3_pin_change_needs_a_pin_ticket(guard):
    denied(guard, "action", PIN_SET, INTERNAL, "R14")
    ticket(guard, "map", "action", PIN_SET)
    denied(guard, "action", PIN_SET, INTERNAL, "R14")  # other kind
    ticket(guard, "pin", "action", PIN_SET)
    assert guard.check("action", PIN_SET, INTERNAL) == PIN_SET  # control
    denied(guard, "action", PIN_SET, INTERNAL, "R14")  # one use


@pytest.mark.parametrize("origin", [RELAY, DEBUG])
def test_b3_pin_change_never_from_lan(guard, origin):
    ticket(guard, "pin", "action", PIN_SET)
    with pytest.raises(Denied):
        guard.check("action", PIN_SET, origin)


@pytest.mark.parametrize("body", [
    {"oldcode": "ab", "newcode": "cd"}, {"newcode": "cd", "session": "00"},
    {"oldcode": "ab", "newcode": "cd", "session": "00", "lazymode": 0}, {"oldcode": 1, "newcode": "cd", "session": "00"},
    '{"oldcode":"ab","newcode":"cd","session":"00","session":"01"}',
])
def test_b3_pin_change_keys_exact(guard, body):
    params = pin_action(1101, body)
    ticket(guard, "pin", "action", params)
    denied(guard, "action", params, INTERNAL, "R17")


def test_b3_pin_action_needs_one_item(guard):
    two = {**PIN_SET, "in": PIN_SET["in"] * 2}
    ticket(guard, "pin", "action", two)
    denied(guard, "action", two, INTERNAL, "R17")


# R17 4/8 shortcuts

def shortcut(cmd, params=None, raw=None):
    body = {"cmd": cmd} if params is None else {"cmd": cmd, "params": params}
    return {"did": DID, "siid": 4, "aiid": 8, "in": [{"piid": 10, "value": raw if raw is not None else compact(body)}]}


@pytest.mark.parametrize("params", [
    shortcut("GET_COMMANDS", {}), shortcut("GET_COMMANDS"), shortcut("GET_COMMAND_BY_ID", {"id": 33}),
    shortcut("GET_COMMAND_AREA_IDS", {"id": 33}),
    shortcut("EDIT_COMMAND", {"id": 33, "name": "eg==", "tasks": [[[1, 0, 16, 1, 0, 1, 0]]], "type": 1, "mapId": 3}),
    shortcut("EDIT_COMMAND", {"id": 33, "tasks": [], "type": 2, "mapId": -1}),
    shortcut("EDIT_COMMAND", {"id": 33, "name": "eg==", "type": 3}),
])
def test_r17_shortcut_commands_internal(guard, params):
    assert guard.check("action", params, INTERNAL) == params
    for origin in (RELAY, DEBUG):
        denied(guard, "action", params, origin, "R17")


@pytest.mark.parametrize("params", [
    shortcut("RUN_COMMAND", {"id": 33}), shortcut("edit_command", {"id": 33, "type": 1}), shortcut("", {}),
    shortcut("EDIT_COMMAND", {"id": 33}), shortcut("EDIT_COMMAND", {"id": 33, "type": "4"}),
    shortcut("EDIT_COMMAND", {"id": 33, "type": 4.0}), shortcut("EDIT_COMMAND", {"id": 33, "type": True}),
    shortcut("EDIT_COMMAND", {"id": 33, "type": 5}), shortcut("EDIT_COMMAND", {"id": 33, "type": 0}),
    shortcut("EDIT_COMMAND"), shortcut("GET_COMMANDS", []), shortcut("GET_COMMANDS", "x"),
    shortcut(None, raw='{"cmd":"GET_COMMANDS","params":{},"x":1}'), shortcut(None, raw='{"params":{}}'),
    shortcut(None, raw='{"cmd":"GET_COMMANDS","cmd":"EDIT_COMMAND"}'), shortcut(None, raw="not json"),
    {"did": DID, "siid": 4, "aiid": 8, "in": [{"piid": 1, "value": 1}]},
    {"did": DID, "siid": 4, "aiid": 8, "in": []}, {"did": DID, "siid": 4, "aiid": 8},
    {"did": DID, "siid": 4, "aiid": 8, "in": shortcut("GET_COMMANDS", {})["in"] * 2},
])
def test_r17_shortcut_other_forms_denied(guard, params):
    denied(guard, "action", params, INTERNAL, "R17")


def test_r17_shortcut_delete_needs_a_shortcut_ticket(guard):
    params = shortcut("EDIT_COMMAND", {"id": 33, "type": 4})
    denied(guard, "action", params, INTERNAL, "R14")
    ticket(guard, "map", "action", params)
    denied(guard, "action", params, INTERNAL, "R14")
    ticket(guard, "shortcut", "action", params)
    assert guard.check("action", params, INTERNAL) == params
    denied(guard, "action", params, INTERNAL, "R14")


def test_r17_shortcut_republishes_canonical_json(guard):
    out = guard.check("action", shortcut(None, raw='{ "cmd" : "GET_COMMANDS", "params" : {} }'), INTERNAL)
    assert out["in"] == [{"piid": 10, "value": '{"cmd":"GET_COMMANDS","params":{}}'}]


# R13 phase 3

@pytest.mark.parametrize("key", ["carpetmaterial", "carpettassel"])
def test_r13_retired_carpet_keys_denied(guard, key):
    for origin in ORIGINS:
        denied(guard, "action", edit({key: {}, "mapid": 1}), origin, "R13")


@pytest.mark.parametrize("mapid", [-1, "-1", -1.0, " -1", -5, "3", 3.0, None, [3]])
def test_r13_cm_needs_a_plain_mapid_even_with_a_ticket(guard, mapid):
    params = edit({"cm": {}, "mapid": mapid})
    for origin in ORIGINS:
        ticket(guard, "map", "action", params)
        denied(guard, "action", params, origin, "R13")


@pytest.mark.parametrize("body", [{"cm": {}, "mapid": 0}, {"cm": {}, "mapid": 3}, {"cm": {}, "mapid": 2 ** 31 - 1}])
def test_r13_cm_with_plain_mapid_passes_with_a_ticket(guard, body):
    ticket(guard, "map", "action", edit(body))
    assert guard.check("action", edit(body), INTERNAL) == edit(body)


def test_r13_negative_mapid_other_keys_unchanged(guard):
    assert guard.check("action", edit({"sm": {}, "mapid": -1}), RELAY)  # the app's temporary-map select stays


# R16 phase 3

@pytest.mark.parametrize("piid", [13, 35])
def test_r16_debug_writes_denied(guard, piid):
    for origin in ORIGINS:
        denied(guard, "set_properties", [{"did": DID, "siid": 28, "piid": piid, "value": 1}], origin, "R16")
        assert guard.check("get_properties", [{"did": DID, "siid": 28, "piid": piid}], origin)  # reads stay


# R18 6.7 multi-floor

def multi_floor(value, *more):
    return [{"did": DID, "siid": 6, "piid": 7, "value": value}, *more]


@pytest.mark.parametrize("value", [0, 1])
def test_r18_multi_floor_write_with_ticket_internal(guard, value):
    params = multi_floor(value)
    for origin in ORIGINS:
        denied(guard, "set_properties", params, origin, "R14")
    ticket(guard, "multi_floor", "set_properties", params)
    for origin in (RELAY, DEBUG):
        denied(guard, "set_properties", params, origin, "R14")
    assert guard.check("set_properties", params, INTERNAL) == params
    denied(guard, "set_properties", params, INTERNAL, "R14")  # one use


@pytest.mark.parametrize("params", [
    multi_floor(1, {"did": DID, "siid": 4, "piid": 49, "value": 1}), multi_floor(1, *multi_floor(1)),
    multi_floor(2), multi_floor("1"), multi_floor(True), multi_floor(-1),
])
def test_r18_multi_floor_alone_and_0_or_1(guard, params):
    ticket(guard, "multi_floor", "set_properties", params)
    denied(guard, "set_properties", params, INTERNAL, "R18")


def test_r18_multi_floor_read_free(guard):
    for origin in ORIGINS:
        assert guard.check("get_properties", [{"did": DID, "siid": 6, "piid": 7}], origin)


# R19 automation status 28

@pytest.mark.parametrize("ins", [
    [{"piid": 1, "value": 28}], [{"piid": 1, "value": "28"}], [{"piid": 1, "value": 28.0}],
    [{"piid": 1, "value": 28}, {"piid": 10, "value": '[{"a":1}]'}], [{"piid": 1, "value": 18}, {"piid": 1, "value": 28}],
])
def test_r19_automation_denied_everywhere(guard, ins):
    params = {"did": DID, "siid": 4, "aiid": 1, "in": ins}
    for origin in ORIGINS:
        ticket(guard, "mapping", "action", params)
        denied(guard, "action", params, origin, "R19")


def test_r19_other_statuses_pass(guard):
    assert guard.check("action", clean(18, compact({"selects": [[3, 1, 1, 2, 1]]})), RELAY)


# R20 fill light, tease sounds, time zone

def fill(value, piid=9, **extra):
    body = {"value": value, **extra}
    return {"did": DID, "siid": 10001, "aiid": 3, "in": [{"piid": piid, "value": compact(body)}]}


@pytest.mark.parametrize("params", [fill("40"), fill("100"), fill("101"), fill("75", session="ab12")])
def test_r20_fill_light_values_pass(guard, params):
    for origin in ORIGINS:
        assert guard.check("action", params, origin) == params


@pytest.mark.parametrize("params", [
    fill("39"), fill("102"), fill(101), fill("040"), fill("4O"), fill(" 50"), fill("50", piid=10), fill("50", x=1),
    fill("50", session=5), {"did": DID, "siid": 10001, "aiid": 3, "in": [{"piid": 9, "value": "101"}]},
    {"did": DID, "siid": 10001, "aiid": 3, "in": []}, {"did": DID, "siid": 10001, "aiid": 3},
    {"did": DID, "siid": 10001, "aiid": 3, "in": fill("50")["in"] * 2},
])
def test_r20_fill_light_other_forms_denied(guard, params):
    for origin in ORIGINS:
        denied(guard, "action", params, origin, "R20")


def tease(*ins):
    return {"did": DID, "siid": 7, "aiid": 2, "in": list(ins)}


@pytest.mark.parametrize("value", [684, 686, 688])
def test_r20_tease_sounds_pass(guard, value):
    for origin in ORIGINS:
        assert guard.check("action", tease({"piid": 4, "value": value}), origin) == tease({"piid": 4, "value": value})


@pytest.mark.parametrize("params", [
    tease({"piid": 4, "value": 683}), tease({"piid": 4, "value": 689}), tease({"piid": 4, "value": "684"}),
    tease({"piid": 4, "value": 684.0}), tease({"piid": 1, "value": 684}),
    tease({"piid": 4, "value": 684}, {"piid": 4, "value": 685}),
])
def test_r20_tease_other_forms_denied(guard, params):
    for origin in ORIGINS:
        denied(guard, "action", params, origin, "R20")


def test_r20_test_sound_without_input_passes(guard):
    for params in ({"did": DID, "siid": 7, "aiid": 2}, tease()):
        assert guard.check("action", params, RELAY) == params


@pytest.mark.parametrize("tz", ["Europe/Brussels", "UTC", "America/Argentina/Buenos_Aires", "Etc/GMT+1",
                                "America/Port-au-Prince"])
def test_r20_config_tz_internal(guard, tz):
    assert guard.check("miIO.config_tz", {"tz": tz}, INTERNAL) == {"tz": tz}
    for origin in (RELAY, DEBUG):
        denied(guard, "miIO.config_tz", {"tz": tz}, origin, "R20")


@pytest.mark.parametrize("params", [
    {"tz": ""}, {"tz": "europe/brussels"}, {"tz": "Europe/Brussels; x"}, {"tz": "../etc"}, {"tz": "A" * 80},
    {"tz": 1}, {"tz": "Europe/Brussels", "x": 1}, {}, [], ["Europe/Brussels"], {"TZ": "UTC"},
])
def test_r20_config_tz_other_forms_denied(guard, params):
    denied(guard, "miIO.config_tz", params, INTERNAL, "R20")


def test_ticket_kinds_phase3():
    from mova_local.guard import TICKET_KINDS
    assert {"pin", "shortcut", "multi_floor"} <= set(TICKET_KINDS)


# audit 06/12 (fable-architect): holes next to the S0 rules

@pytest.mark.parametrize("value", ["21", " 21", 21.0, 21.5, "21abc", "+21", "2", 2.0, "0x1c", "034", "2.8e1",
                                   4294967324, "4294967324", -4294967268, 4294967317, "0x15", -1, 65536, True])
def test_r19_clean_status_is_a_plain_small_int(guard, value):
    for origin in (INTERNAL, RELAY, DEBUG):
        denied(guard, "action", {"did": DID, "siid": 4, "aiid": 1, "in": [{"piid": 1, "value": value}]}, origin, "R19")
    assert guard.check("action", {"did": DID, "siid": 4, "aiid": 1, "in": [{"piid": 1, "value": 18}]}, RELAY)


@pytest.mark.parametrize("aiid", [6, 7, 8, 99])
def test_r17_camera_actions_by_closed_list(guard, aiid):
    for origin in (INTERNAL, RELAY, DEBUG):
        denied(guard, "action", {"did": DID, "siid": 10001, "aiid": aiid, "in": []}, origin, "R17")


@pytest.mark.parametrize("piid", [1101, 1103, 1104, 11, 9])
def test_r17_camera_properties_are_never_written(guard, piid):
    for origin in (INTERNAL, RELAY, DEBUG):
        denied(guard, "set_properties", [{"did": DID, "siid": 10001, "piid": piid, "value": 1}], origin, "R17")
    assert guard.check("get_properties", [{"did": DID, "siid": 10001, "piid": piid}], RELAY)  # reads stay


@pytest.mark.parametrize("body", [{"cm": {}}, {"cm": {"mapid": -1}, "mapid": 3}, {"cm": {}, "mapid": 2 ** 31},
                                  {"cm": {}, "mapid": 4294967295}, {"sm": {}, "cm": {}}])
def test_r13_cm_needs_an_empty_object_and_a_bounded_map_id(guard, body):
    denied(guard, "action", edit(body), INTERNAL, "R13")


# R21 album probe: the storage figure and the list request only; no file is ever requested

def test_r21_album_storage_and_list_only(guard):
    from mova_local import guard as guard_mod
    for origin in (INTERNAL, DEBUG):
        assert guard.check("get_file_memory", {}, origin) == {}
        got = guard.check("get_file_data", {"type": "list"}, origin)
        assert got == guard_mod.ALBUM_LIST and json.loads(got["fileinfo"]) == {"filename": "", "type": "list"}
    denied(guard, "get_file_memory", {}, RELAY, "R21")
    denied(guard, "get_file_memory", {"x": 1}, DEBUG, "R21")
    denied(guard, "get_file_data", {"type": "list"}, RELAY, "R21")
    for params in ({"type": "pet"}, {"type": "cruise", "filename": "a"}, {"type": "list", "filename": "x"}, {},
                   {"fileinfo": '{"filename":"a","type":"pet"}'}, [], "list"):
        denied(guard, "get_file_data", params, DEBUG, "R21")
    denied(guard, "delete_file_data", {"fileinfo": "[]"}, INTERNAL, "R1")  # delete stays closed
    assert guard_mod.TOP_LEVEL == {"get_file_data"}


# R22 album export: keep-original copies of conf.json and listed files only, never an empty pwd there

ALBUM_PWD = "Ab3" * 6  # 18 letters and digits
INDEX = "/data/fileManage/conf.json"
SHOT = "/data/fileManage/20261207101500123.jpg"
_objects = iter(range(10 ** 6))


def aobj(ext="jpg"):
    return f"album_{next(_objects):032x}.{ext}"


@pytest.fixture
def aguard(tmp_path, clock):
    store = Store(tmp_path)
    store.album_enabled, store.firmware = True, lambda: "4.3.9_test"
    store.prove_pwd()  # the canary passed (photos.py)
    return Guard(store, clock=clock, wall=clock)


def album_log(tmp_path):
    p = tmp_path / "album_requests.jsonl"
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


def test_r22_index_allowed_internal_and_logged_without_pwd(aguard, tmp_path):
    obj = aobj("json")
    out = aguard.check("action", upload(INDEX, obj, ALBUM_PWD), INTERNAL)
    assert json.loads(out["in"][0]["value"]) == {"name": INDEX, "object": obj, "pwd": ALBUM_PWD}
    assert album_log(tmp_path) == [{"t": 1000.0, "name": INDEX, "object": obj}]
    assert ALBUM_PWD not in (tmp_path / "album_requests.jsonl").read_text()
    assert ledger_text(tmp_path) == ""  # the robot keeps the file: no R3 line


def test_r22_index_once_per_ten_minutes(aguard, clock):
    aguard.check("action", upload(INDEX, aobj("json"), ALBUM_PWD), INTERNAL)
    clock.now += 599
    from mova_local.guard import Throttled
    with pytest.raises(Throttled):
        aguard.check("action", upload(INDEX, aobj("json"), ALBUM_PWD), INTERNAL)
    clock.now += 2
    aguard.check("action", upload(INDEX, aobj("json"), ALBUM_PWD), INTERNAL)


def test_r22_file_needs_the_last_index_and_three_tries_a_day(aguard, clock, tmp_path):
    from mova_local.guard import Throttled
    denied(aguard, "action", upload(SHOT, aobj(), ALBUM_PWD), INTERNAL, "R22")  # not listed yet
    assert aguard.issue_album(["20261207101500123.jpg", "../x.jpg", "a.png", "a" * 65 + ".jpg", 7, "p_1.gif"]) == {
        SHOT, "/data/fileManage/p_1.gif"}
    for _ in range(3):
        aguard.check("action", upload(SHOT, aobj(), ALBUM_PWD), INTERNAL)
    with pytest.raises(Throttled):
        aguard.check("action", upload(SHOT, aobj(), ALBUM_PWD), INTERNAL)
    aguard.check("action", upload("/data/fileManage/p_1.gif", aobj("gif"), ALBUM_PWD), INTERNAL)  # per file
    clock.now += 86401
    aguard.check("action", upload(SHOT, aobj(), ALBUM_PWD), INTERNAL)
    aguard.issue_album(["p_1.gif"])  # a newer index without it
    denied(aguard, "action", upload(SHOT, aobj(), ALBUM_PWD), INTERNAL, "R22")
    assert len(album_log(tmp_path)) == 5


def test_r22_clock_set_back_counts_as_recent(aguard, clock):
    from mova_local.guard import Throttled
    aguard.check("action", upload(INDEX, aobj("json"), ALBUM_PWD), INTERNAL)
    clock.now -= 5000
    with pytest.raises(Throttled):
        aguard.check("action", upload(INDEX, aobj("json"), ALBUM_PWD), INTERNAL)


@pytest.mark.parametrize("origin", ORIGINS)
@pytest.mark.parametrize("name", [INDEX, SHOT, "/data//fileManage/conf.json", "/data/fileManage/../config/region",
                                  "data/fileManage/conf.json", SHOT + "\n", "/data/fileManage/", "/tmp/fileManage/x",
                                  "/data/fileManage/sub/1.jpg"])
def test_r22_empty_pwd_on_any_album_name_is_denied(aguard, tmp_path, origin, name):
    aguard.issue_album(["20261207101500123.jpg"])
    with pytest.raises(Denied):
        aguard.check("action", upload(name, aobj(), ""), origin)
    with pytest.raises(Denied):
        aguard.check("action", upload(name, "x.jpg", ""), origin)
    assert ledger_text(tmp_path) == "" and album_log(tmp_path) == []


@pytest.mark.parametrize("pwd", ["A" * 15, "A" * 33, "abcdefgh ijklmnop", "abcdefgh'ijklmnop", "$(reboot)abcdefgh",
                                 "abcdefghijklmnop\n", "abcdéfghijklmnop", 1234567890123456, None])
def test_r22_pwd_shape(aguard, tmp_path, pwd):
    with pytest.raises(Denied):
        aguard.check("action", upload(INDEX, aobj("json"), pwd), INTERNAL)
    assert album_log(tmp_path) == []


@pytest.mark.parametrize("origin", [RELAY, DEBUG])
def test_r22_album_requests_are_internal_only(aguard, tmp_path, origin):
    aguard.issue_album(["20261207101500123.jpg"])
    for name, ext in ((INDEX, "json"), (SHOT, "jpg")):
        denied(aguard, "action", upload(name, aobj(ext), ALBUM_PWD), origin, "R22")
    assert album_log(tmp_path) == []


def test_r22_object_must_be_fresh_and_match(aguard, tmp_path):
    aguard.issue_album(["20261207101500123.jpg"])
    obj = aobj()
    aguard.check("action", upload(SHOT, obj, ALBUM_PWD), INTERNAL)
    with pytest.raises(Denied) as e:
        aguard.check("action", upload(SHOT, obj, ALBUM_PWD), INTERNAL)  # the robot ignores a repeat for 86000 s
    assert type(e.value) is Denied
    for bad in ("x.jpg", "album_XYZ.jpg", aobj("gif"), aobj("json"), "album_" + "0" * 31 + ".jpg"):
        denied(aguard, "action", upload(SHOT, bad, ALBUM_PWD), INTERNAL, "R22")
    denied(aguard, "action", upload(INDEX, aobj("jpg"), ALBUM_PWD), INTERNAL, "R22")
    assert len(album_log(tmp_path)) == 1


def test_r22_log_unavailable_fails_closed(aguard, tmp_path):
    (tmp_path / "album_requests.jsonl").mkdir()
    denied(aguard, "action", upload(INDEX, aobj("json"), ALBUM_PWD), INTERNAL, "R22")


def test_r22_a_torn_last_log_line_is_cut_off(aguard, tmp_path, clock):
    good = '{"t": 1.0, "name": "/data/fileManage/x.jpg", "object": "o1"}\n'
    (tmp_path / "album_requests.jsonl").write_text(good + '{"t": 1000.0, "name": "/data/fileManage/conf.json", "obj')
    aguard.check("action", upload(INDEX, aobj("json"), ALBUM_PWD), INTERNAL)
    lines = (tmp_path / "album_requests.jsonl").read_text().splitlines()
    assert lines[0] == good.strip() and len(lines) == 2 and json.loads(lines[1])["name"] == INDEX
    clock.now += 601
    aguard.check("action", upload(INDEX, aobj("json"), ALBUM_PWD), INTERNAL)  # still well formed after the cut
    assert len(album_log(tmp_path)) == 3


@pytest.mark.parametrize("garbled", ['{"t": 1.0, "name": "/data/fileManage/x.jpg", "obj\n',  # torn, then more
                                     'not json\n', '[]\n', '{"t": "1", "name": "a", "object": "b"}\n', '\n',
                                     '\xff\n'])
def test_r22_a_garbled_log_line_denies_every_album_request(aguard, tmp_path, garbled):
    after = '{"t": 2.0, "name": "/data/fileManage/y.jpg", "object": "o2"}\n'
    raw = b"\xff\n" if garbled == "\xff\n" else garbled.encode()
    (tmp_path / "album_requests.jsonl").write_bytes(raw + after.encode())
    before = (tmp_path / "album_requests.jsonl").read_bytes()
    denied(aguard, "action", upload(INDEX, aobj("json"), ALBUM_PWD), INTERNAL, "R22")
    assert (tmp_path / "album_requests.jsonl").read_bytes() == before  # nothing cut, nothing added


def test_r22_other_paths_keep_the_empty_pwd_rule(aguard, tmp_path):
    aguard.issue("/data/log/ai_record/clip_1.h264")
    denied(aguard, "action", upload("/data/log/ai_record/clip_1.h264", aobj(), ALBUM_PWD), INTERNAL, "R2")
    for origin in (RELAY, DEBUG):  # a pwd on a photo is internal only
        denied(aguard, "action", upload(PHOTO, aobj(), ALBUM_PWD), origin, "R2")
    aguard.check("action", upload(PHOTO), RELAY)
    assert ledger_text(tmp_path).strip() == PHOTO and album_log(tmp_path) == []


@pytest.mark.parametrize("pwd", ["A" * 15, "A" * 33, "abcdefgh ijklmnop", "abcdefgh'ijklmnop", "$(reboot)abcdefgh"])
def test_r22_photo_pwd_shape(aguard, tmp_path, pwd):
    denied(aguard, "action", upload(PHOTO, "aiimg_1.jpg", pwd), INTERNAL, "R2")
    assert ledger_text(tmp_path) == ""


def test_r22_a_photo_may_carry_a_pwd_once_ever(aguard, tmp_path):
    out = aguard.check("action", upload(PHOTO, "aiimg_1.jpg", ALBUM_PWD), INTERNAL)
    assert json.loads(out["in"][0]["value"])["pwd"] == ALBUM_PWD
    assert ledger_text(tmp_path).strip() == PHOTO and ALBUM_PWD not in ledger_text(tmp_path)  # R3 still holds
    denied(aguard, "action", upload(PHOTO, "aiimg_1.jpg", ALBUM_PWD), INTERNAL, "R3")
    denied(aguard, "action", upload(PHOTO, "aiimg_1.jpg"), INTERNAL, "R3")


def test_r22_nothing_album_related_passes_before_the_canary_or_while_halted(tmp_path, clock):
    store = Store(tmp_path)
    store.firmware = lambda: "4.3.9_test"
    g = Guard(store, clock=clock, wall=clock)
    g.issue_album(["20261207101500123.jpg"])
    requests = (upload(INDEX, aobj("json"), ALBUM_PWD), upload(SHOT, aobj(), ALBUM_PWD), key_exchange())
    store.prove_pwd()
    for params in requests:  # album_export off or album_iv empty
        denied(g, "action", params, INTERNAL, "R22")
    store.album_enabled = True
    (tmp_path / "pwd_proven").unlink()
    for params in requests:
        denied(g, "action", params, INTERNAL, "R22")
    g.check("action", upload(PHOTO, "aiimg_1.jpg", ALBUM_PWD), INTERNAL)  # the canary itself goes
    store.prove_pwd()
    store.firmware = lambda: "4.4.0"  # proven on another firmware: not proven
    for params in requests:
        denied(g, "action", params, INTERNAL, "R22")
    store.firmware = lambda: "4.3.9_test"
    store.halt_album("test")
    for params in requests:
        denied(g, "action", params, INTERNAL, "R22")
    (tmp_path / "album_halted").unlink()
    (tmp_path / "album_export.json").write_text("{")  # a state that does not parse counts as halted
    for params in requests:
        denied(g, "action", params, INTERNAL, "R22")
    (tmp_path / "album_export.json").write_text("{}")
    g.check("action", requests[0], INTERNAL)
    assert album_log(tmp_path)[0]["name"] == INDEX and not (tmp_path / "album_key_requests.jsonl").exists()


PUB = base64.b64encode(b"\x30" + bytes(300)).decode()


def key_exchange(value=PUB, piid=5, extra=()):
    return {"did": DID, "siid": 14, "aiid": 1, "in": [{"piid": piid, "value": value}, *extra]}


def test_r22_key_exchange_once_a_day_three_times_in_all(aguard, clock, tmp_path):
    aguard.check("action", key_exchange(), INTERNAL)
    for dt in (1, 86398, -5000):  # within a day, and a clock set back
        clock.now += dt
        denied(aguard, "action", key_exchange(), INTERNAL, "R22")
        clock.now -= dt
    for _ in range(2):
        clock.now += 86401
        aguard.check("action", key_exchange(), INTERNAL)
    clock.now += 10 * 86400
    denied(aguard, "action", key_exchange(), INTERNAL, "R22")  # 3 in all
    assert len((tmp_path / "album_key_requests.jsonl").read_text().splitlines()) == 3
    (tmp_path / "album_key_requests.jsonl").unlink()  # by hand
    aguard.check("action", key_exchange(), INTERNAL)
    (tmp_path / "album_key_requests.jsonl").write_text("garbage\n")
    clock.now += 10 * 86400
    denied(aguard, "action", key_exchange(), INTERNAL, "R22")  # fails closed


def test_r22_key_exchange_internal_only_exact_shape(aguard):
    assert aguard.check("action", key_exchange(), INTERNAL)["in"] == [{"piid": 5, "value": PUB}]
    for origin in (RELAY, DEBUG):
        denied(aguard, "action", key_exchange(), origin, "R22")
    pem = "-----BEGIN PUBLIC KEY-----\n" + PUB + "\n-----END PUBLIC KEY-----\n"
    for params in (key_exchange(piid=4), key_exchange(extra=[{"piid": 5, "value": PUB}]), key_exchange(value=pem),
                   key_exchange(value=PUB[:100]), key_exchange(value=base64.b64encode(b"\x31" + bytes(300)).decode()),
                   key_exchange(value=PUB[:-4] + "!!!!"), key_exchange(value=1),
                   {"did": DID, "siid": 14, "aiid": 1, "in": []}, {"did": DID, "siid": 14, "aiid": 1}):
        denied(aguard, "action", params, INTERNAL, "R22")


# R22 photo canary: before pwd_proven, only the album file a Take photo made, once ever, one canary in flight

TAKEN = "/data/image/upload/20261208071009207.jpg"  # the live reply path (08/12 07:10)
CANARY = "/data/fileManage/20261208071009207.jpg"


@pytest.fixture
def cguard(tmp_path, clock):
    store = Store(tmp_path)
    store.album_enabled, store.firmware = True, lambda: "4.3.9_test"  # not proven
    return Guard(store, clock=clock, wall=clock)


def test_r22_photo_canary_issued_only_from_an_exact_take_photo_path(cguard, tmp_path):
    for bad in ("/data/image/upload/1765101234567.jpg", TAKEN + "x", "x" + TAKEN, "/data/fileManage/conf.json",
                CANARY, "/data/image/upload/2026120807100920a.jpg", "/data/image/upload/../20261208071009207.jpg",
                None, 7):
        with pytest.raises(ValueError):
            cguard.issue_photo_canary(bad)
    assert not (tmp_path / "photo_canary.json").exists()
    assert cguard.issue_photo_canary(TAKEN) == CANARY
    rec = json.loads((tmp_path / "photo_canary.json").read_text())
    assert rec == {"name": CANARY, "fw": "4.3.9_test", "t": 1000.0, "sent": None, "result": None}


def test_r22_photo_canary_is_the_only_album_request_before_the_proof(cguard, tmp_path):
    cguard.issue_photo_canary(TAKEN)
    cguard.issue_album(["20261207101500123.jpg"])
    for params in (upload(INDEX, aobj("json"), ALBUM_PWD), upload(SHOT, aobj(), ALBUM_PWD), key_exchange(),
                   upload("/data/fileManage/20261208071009208.jpg", aobj(), ALBUM_PWD)):  # not issued
        denied(cguard, "action", params, INTERNAL, "R22")
    for origin in (RELAY, DEBUG):
        denied(cguard, "action", upload(CANARY, aobj(), ALBUM_PWD), origin, "R22")
    for pwd in ("", "A" * 15, "A" * 33, "abcdefgh ijklmnop"):
        denied(cguard, "action", upload(CANARY, aobj(), pwd), INTERNAL, "R22")
    denied(cguard, "action", upload(CANARY, aobj("gif"), ALBUM_PWD), INTERNAL, "R22")  # object must match
    assert album_log(tmp_path) == [] and ledger_text(tmp_path) == ""
    obj = aobj()
    out = cguard.check("action", upload(CANARY, obj, ALBUM_PWD), INTERNAL)
    assert out == {"did": DID, "siid": 4, "aiid": 6, "in": [{"piid": 10, "value": json.dumps(
        {"name": CANARY, "object": obj, "pwd": ALBUM_PWD}, separators=(",", ":"))}]}
    assert album_log(tmp_path) == [{"t": 1000.0, "name": CANARY, "object": obj}]
    for params in (upload(INDEX, aobj("json"), ALBUM_PWD), key_exchange()):  # still denied after it was sent
        denied(cguard, "action", params, INTERNAL, "R22")


def test_r22_photo_canary_name_is_requested_once_ever(cguard, tmp_path, clock):
    cguard.issue_photo_canary(TAKEN)
    cguard.check("action", upload(CANARY, aobj(), ALBUM_PWD), INTERNAL)
    clock.now += 10 * 86400
    with pytest.raises(Denied) as e:
        cguard.check("action", upload(CANARY, aobj(), ALBUM_PWD), INTERNAL)
    assert type(e.value) is Denied and "once ever" in str(e.value)
    store = Store(tmp_path)  # a restart: the album request log still says no
    store.album_enabled, store.firmware = True, lambda: "4.3.9_test"
    g = Guard(store, clock=clock, wall=clock)
    assert g.issue_photo_canary(TAKEN) == CANARY  # nothing outstanding (no pwd recorded here)
    denied(g, "action", upload(CANARY, aobj(), ALBUM_PWD), INTERNAL, "R22")
    assert len(album_log(tmp_path)) == 1


def test_r22_photo_canary_refused_while_another_canary_is_in_flight(cguard, tmp_path):
    cguard.issue_photo_canary(TAKEN)
    cguard.store.upload_pwd_set("aiimg_1.jpg", ALBUM_PWD, "/" + PHOTO[1:])  # an obstacle canary in flight
    denied(cguard, "action", upload(CANARY, aobj(), ALBUM_PWD), INTERNAL, "R22")
    cguard.store.upload_pwd_drop("aiimg_1.jpg")
    earlier = aobj()
    cguard.store.upload_pwd_set(earlier, ALBUM_PWD, CANARY)  # an earlier request of the canary still in flight
    denied(cguard, "action", upload(CANARY, aobj(), ALBUM_PWD), INTERNAL, "R22")
    cguard.store.upload_pwd_drop(earlier)
    obj = aobj()
    cguard.store.upload_pwd_set(obj, ALBUM_PWD, CANARY)  # this request's own pwd (recorded before the send)
    cguard.check("action", upload(CANARY, obj, ALBUM_PWD), INTERNAL)
    assert album_log(tmp_path)[0]["object"] == obj


def test_r22_photo_canary_refused_when_failed_halted_off_or_on_another_firmware(cguard, tmp_path):
    store = cguard.store
    cguard.issue_photo_canary(TAKEN)
    store.firmware = lambda: "4.4.0"
    denied(cguard, "action", upload(CANARY, aobj(), ALBUM_PWD), INTERNAL, "R22")
    store.firmware = lambda: "4.3.9_test"
    store.album_enabled = False
    denied(cguard, "action", upload(CANARY, aobj(), ALBUM_PWD), INTERNAL, "R22")
    store.album_enabled = True
    (tmp_path / "pwd_canary_failed").write_text("x")
    denied(cguard, "action", upload(CANARY, aobj(), ALBUM_PWD), INTERNAL, "R22")
    (tmp_path / "pwd_canary_failed").unlink()
    store.halt_album("test")
    denied(cguard, "action", upload(CANARY, aobj(), ALBUM_PWD), INTERNAL, "R22")
    (tmp_path / "album_halted").unlink()
    (tmp_path / "photo_canary.json").write_text(json.dumps({"name": "/data/fileManage/conf.json", "fw": "4.3.9_test"}))
    denied(cguard, "action", upload(INDEX, aobj("json"), ALBUM_PWD), INTERNAL, "R22")  # a forged record: ignored
    assert album_log(tmp_path) == []


def test_r22_one_photo_canary_outstanding_at_most(cguard, tmp_path, clock):
    assert cguard.issue_photo_canary(TAKEN) == CANARY
    cguard.store.photo_canary_update(sent=1000.0)
    assert cguard.issue_photo_canary("/data/image/upload/20261208071509000.jpg") is None  # sent, no result yet
    cguard.store.photo_canary_update(result="not proven: no upload arrived")
    assert cguard.issue_photo_canary("/data/image/upload/20261208071509000.jpg") == \
        "/data/fileManage/20261208071509000.jpg"
    cguard.store.photo_canary_update(sent=1000.0)
    clock.now += 86401  # a crash mid-wait frees it a day later
    assert cguard.issue_photo_canary(TAKEN) == CANARY


def test_r22_after_the_proof_the_canary_name_needs_the_index_like_any_file(cguard, tmp_path):
    cguard.issue_photo_canary(TAKEN)
    cguard.store.prove_pwd()
    denied(cguard, "action", upload(CANARY, aobj(), ALBUM_PWD), INTERNAL, "R22")  # not listed in a conf.json
    cguard.check("action", upload(INDEX, aobj("json"), ALBUM_PWD), INTERNAL)


def test_r3_a_keyed_photo_with_a_pwd_is_once_per_photo(guard, tmp_path):
    name = "/data/record/ai_image/4.jpg"
    guard.check("action", upload(name, "aiimg_4-11.jpg", ALBUM_PWD), INTERNAL)
    guard.check("action", upload(name, "aiimg_4-12.jpg", ALBUM_PWD), INTERNAL)
    for again in (upload(name, "aiimg_4-11.jpg", ALBUM_PWD), upload(name, "aiimg_4-13.jpg", "x")):
        with pytest.raises(Denied):
            guard.check("action", again, INTERNAL)
    guard.check("action", upload(name, "aiimg_4-13.jpg"), INTERNAL)  # no pwd: the plain name, once ever
    with pytest.raises(Denied):
        guard.check("action", upload(name, "aiimg_4-14.jpg"), INTERNAL)
