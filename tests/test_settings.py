"""PHASE2 §E F1: robot settings as HA entities (mova_local/settings.py). Fixtures are built by code."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from conftest import DID

from mova_local import settings as st
from mova_local.discovery import Discovery
from mova_local.guard import ENGINEERING_PIIDS, ENGINEERING_SIID, FACTORY_SIID
from mova_local.provider import Context
from mova_local.store import Store
from test_cloud_api import cfg


def a50(**kv):
    return json.dumps([{"k": k, "v": v} for k, v in kv.items()], separators=(",", ":"))


def task(i, en=False, st_="22:00", et="07:00", wk=127, ss=0):
    return {"id": i, "en": en, "st": st_, "et": et, "wk": wk, "ss": ss}


def dumps(obj):
    return json.dumps(obj, separators=(",", ":"))


def cache(props):
    return {k: (v, 0) for k, v in props.items()}


# a robot on which every row exists and is available (mop_pad_humidity gates: SmartHost off, 4.26 off, no task,
# mode sweeping_and_mopping); 4.23 = byte 2 0x03, byte 1 30, mode bits 0
GROUP = 0x00031E00
BASE = {(4, 50): a50(SmartHost=0, CleanRoute=1), (4, 26): 0, (4, 7): 0, (4, 23): GROUP}
FULL = {
    **{st.PROPERTIES[s]: 0 for s in st.PLAIN_SWITCHES}, (4, 34): 1,
    (4, 50): a50(SmartHost=0, BackWashType=1, ExtrFreq=7, SuperWash=0, MonitorPromptLevel=0, CleanType=1, SmartAutoMop=0, SmartAutoWash=0,
                 **{v[1]: v[3] for v in st.AUTO_SWITCHES.values()}),
    (4, 22): 2, (4, 26): 0, (4, 7): 0, (4, 23): GROUP,
    (5, 4): dumps([task(1)]), (3, 3): dumps({"enable": False, "startTime": "23:00", "endTime": "06:00"}),
    (4, 40): 2, (4, 36): 1, (28, 5): 2, (28, 8): 0, (28, 3): 0, (28, 51): 0, (28, 47): 100, (15, 1): 1,
    (7, 10): "EN", (7, 1): 50, (28, 1): 16, (4, 46): 1, (28, 22): 0,
    (28, 95): 11, (28, 45): 2, (28, 76): 2, (28, 38): 0, (7, 15): "EN,IT,HE", (4, 33): 1,
}


def write(siid, piid, value):
    return [{"siid": siid, "piid": piid, "value": value}]


def auto(k, v):
    return write(4, 50, dumps({"k": k, "v": v}))


# ---- exact writes -----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("suffix, props, payload, expected", [
    ("child_lock", {(4, 27): 0}, b"ON", [write(4, 27, 1)]),
    ("child_lock", {(4, 27): 1}, b"OFF", [write(4, 27, 0)]),
    ("self_clean_enabled", {(4, 34): 0}, b"ON", [write(4, 34, 1)]),
    ("dnd_reduce_volume", {(28, 16): 0}, b"ON", [write(28, 16, 1)]),
    ("fill_light", {(4, 50): a50(FillinLight=0)}, b"ON", [auto("FillinLight", 1)]),
    ("stain_avoidance", {(4, 50): a50(StainIdentify=1)}, b"ON", [auto("StainIdentify", 2)]),
    ("stain_avoidance", {(4, 50): a50(StainIdentify=2)}, b"OFF", [auto("StainIdentify", 1)]),
    ("ai_pet_detection", {(4, 22): 0b100000011}, b"ON", [write(4, 22, 0b100010011)]),  # other bits kept
    ("ai_obstacle_detection", {(4, 22): 0b100000011}, b"OFF", [write(4, 22, 0b100000001)]),
    ("large_particles_boost", {(4, 22): 0}, b"ON", [write(4, 22, 2048)]),
    ("carpet_cleaning", {(4, 36): 1}, b"cross", [write(4, 36, 7)]),
    ("drying_time", {(4, 40): 2}, b"3h", [write(4, 40, 3)]),
    ("drying_time", {(4, 40): 2, (28, 27): 1}, b"1h", [[{"siid": 4, "piid": 40, "value": 1},
                                                        {"siid": 28, "piid": 27, "value": 0}]]),  # silent drying off
    ("battery_charge_level", {(28, 47): 100}, b"90%", [write(28, 47, 90)]),
    ("auto_empty_mode", {(15, 1): 1}, b"intelligent", [write(15, 1, 2)]),
    ("auto_empty_mode", {(15, 1): 1}, b"high_frequency", [write(15, 1, 5)]),
    ("water_temperature", {(28, 8): 0}, b"hot", [write(28, 8, 3)]),
    ("cleangenius_mode", {(28, 5): 2}, b"mop_after_vacuum", [write(28, 5, 3)]),
    ("voice_assistant_language", {(7, 10): ""}, b"french", [write(7, 10, "FR")]),
    ("mop_extend_frequency", {(4, 50): a50(ExtrFreq=7)}, b"high", [auto("ExtrFreq", 2)]),
    ("mopping_type", {(4, 50): a50(CleanType=1)}, b"deep", [auto("CleanType", 2)]),
    ("volume", {(7, 1): 50}, b"35", [write(7, 1, 35)]),
    ("volume", {(7, 1): 50}, b"0.0", [write(7, 1, 0)]),
    # 4.23 byte 1 replaced, bytes 0 and 2 kept
    ("self_clean_area", {(4, 50): a50(BackWashType=1), (4, 23): GROUP | 3}, b"25", [write(4, 23, 0x00031903)]),
    ("self_clean_area", {(4, 23): GROUP}, b"10", [write(4, 23, 0x00030A00)]),  # no BackWashType: always available
    ("self_clean_time", {(4, 50): a50(BackWashType=2), (4, 23): GROUP}, b"45", [write(4, 23, 0x00032D00)]),
])
def test_exact_writes(suffix, props, payload, expected):
    assert st.plan(cache(props), suffix, payload) == expected


def test_dnd_task_form_changes_task_zero_only():
    other = task(2, True, "12:00", "13:00", 31, 1)
    c = cache({(5, 4): dumps([task(1), other])})
    assert st.plan(c, "dnd", b"ON") == [write(5, 4, dumps([task(1, en=True), other]))]
    assert st.plan(c, "dnd_start", b"21:30") == [write(5, 4, dumps([task(1, st_="21:30"), other]))]
    assert st.plan(c, "dnd_end", b"06:15") == [write(5, 4, dumps([task(1, et="06:15"), other]))]
    assert st.plan(c, "dnd_end", b"22:00") is None  # start == end refused


def test_dnd_empty_list_creates_one_task():
    c = cache({(5, 4): "[]"})
    assert st.state(c, "dnd")[0] == "OFF" and st.state(c, "dnd_start")[0] == "22:00"
    assert st.plan(c, "dnd", b"ON") == [write(5, 4, dumps([{"id": 1, "en": True, "st": "22:00", "et": "08:00",
                                                                "wk": 127, "ss": 0}]))]


@pytest.mark.parametrize("bad", [
    "not json", "{}", dumps([{"id": 1}]), dumps([{**task(1), "x": 1}]), dumps([task(1, st_="7:00")]),
    dumps([{**task(1), "en": 1}]), dumps([task(1, wk=128)]), dumps([{**task(1), "id": True}]),
])
def test_dnd_malformed_list_is_unavailable_and_never_written(bad):
    c = cache({(5, 4): bad})
    assert st.exists(c, "dnd") and not st.available(c, "dnd")
    assert st.plan(c, "dnd", b"ON") is None and st.plan(c, "dnd_start", b"21:00") is None


def test_off_peak():
    c = cache({(3, 3): dumps({"enable": False, "startTime": "23:00", "endTime": "06:00"})})
    assert st.state(c, "off_peak_charging")[0] == "OFF" and st.state(c, "off_peak_charging_end")[0] == "06:00"
    assert st.plan(c, "off_peak_charging", b"ON") == [
        write(3, 3, '{"enable":true,"startTime":"23:00","endTime":"06:00"}')]
    assert st.plan(c, "off_peak_charging_start", b"22:45") == [
        write(3, 3, '{"enable":false,"startTime":"22:45","endTime":"06:00"}')]
    assert st.plan(c, "off_peak_charging_start", b"06:00") is None
    assert st.plan(cache({(3, 3): '{"enable":"yes","startTime":"23:00","endTime":"06:00"}'}),
                   "off_peak_charging", b"ON") is None


@pytest.mark.parametrize("payload", [b"24:00", b"7:00", b"07:60", b"07:00 ", b"07-00", b"\xff", b"", b"0700"])
def test_hhmm_validation(payload):
    assert st.plan(cache({(5, 4): dumps([task(1)])}), "dnd_start", payload) is None


# ---- multi-writes -----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("option, previous, expected", [
    ("intelligent", {}, [auto("BackWashType", 4)]),
    ("by_room", {}, [auto("BackWashType", 3), write(4, 23, 0x00030000)]),
    ("by_time", {}, [auto("BackWashType", 2), write(4, 23, 0x00031900)]),  # default 25
    ("by_area", {}, [auto("BackWashType", 1), write(4, 23, 0x00031400)]),  # default 20
    ("by_time", {"by_time": 40}, [auto("BackWashType", 2), write(4, 23, 0x00032800)]),
])
def test_self_clean_frequency_branches(option, previous, expected):
    c = cache({(4, 50): a50(BackWashType=1), (4, 23): GROUP})
    assert st.plan(c, "self_clean_frequency", option.encode(), previous) == expected


@pytest.mark.parametrize("backwash, scv, expected", [
    (4, 0, "intelligent"), (1, 0, "by_room"), (2, 0, "by_room"), (0, 30, "by_room"), (-1, 30, "by_room"),
    (1, 30, "by_area"), (2, 30, "by_time"), (3, 30, "by_room"), (9, 30, None),
])
def test_self_clean_frequency_read(backwash, scv, expected):
    assert st.self_clean_frequency(cache({(4, 50): a50(BackWashType=backwash), (4, 23): scv << 8})) == expected


def test_previous_self_clean_value_is_remembered():
    prov = st.Settings()
    prov.states(SimpleNamespace(cache=cache({(4, 50): a50(BackWashType=2), (4, 23): 35 << 8})))
    assert prov.previous == {"by_time": 35}


@pytest.mark.parametrize("backwash, scv, n, expected", [
    (2, 30, 27, [write(4, 23, 0x00031400), write(28, 1, 27)]),  # by_time, above 20: lowered first
    (1, 30, 27, [write(28, 1, 27)]),  # by_area: untouched
    (2, 20, 27, [write(28, 1, 27)]),  # not above 20
    (2, 30, 26, [write(28, 1, 26)]),  # not above 26
    (None, 30, 32, [write(4, 23, 0x00031400), write(28, 1, 32)]),  # no BackWashType key
])
def test_wetness_level(backwash, scv, n, expected):
    keys = {"SmartHost": 0} if backwash is None else {"SmartHost": 0, "BackWashType": backwash}
    c = cache({**BASE, (4, 50): a50(**keys), (4, 23): 0x00030000 | scv << 8, (28, 1): 16})
    assert st.plan(c, "wetness_level", str(n).encode()) == expected


@pytest.mark.parametrize("props, option, expected", [
    ({(4, 50): a50(SuperWash=1), (4, 46): 1, (28, 22): 1}, "deep",
     [auto("SuperWash", 0), [{"siid": 4, "piid": 46, "value": 2}, {"siid": 28, "piid": 22, "value": 0}]]),
    ({(4, 50): a50(SuperWash=0), (4, 46): 1, (28, 22): 0}, "standard", []),  # nothing to change
    ({(4, 50): a50(SuperWash=0), (4, 46): 1, (28, 22): 1}, "standard", [write(28, 22, 0)]),
    ({(4, 50): a50(SuperWash=0), (4, 46): 1, (28, 22): 0, (4, 51): 1}, "ultra_washing", [auto("SuperWash", 1)]),
])
def test_washing_mode(props, option, expected):
    assert st.plan(cache(props), "washing_mode", option.encode()) == expected


def test_washing_mode_read_and_ultra_option():
    c = cache({(4, 50): a50(SuperWash=1), (4, 46): 2, (4, 51): 1})
    assert st.state(c, "washing_mode")[0] == "ultra_washing" and "ultra_washing" in st.options(c, "washing_mode")
    c = cache({(4, 50): a50(SuperWash=1), (4, 46): -1})  # no 4.51: no ultra; a negative level reads standard
    assert st.state(c, "washing_mode")[0] == "standard" and "ultra_washing" not in st.options(c, "washing_mode")
    assert st.plan(c, "washing_mode", b"ultra_washing") is None


# ---- refusals, existence, availability ---------------------------------------------------------------------------

@pytest.mark.parametrize("suffix, props, payload", [
    ("child_lock", {(4, 27): 0}, b"on"), ("child_lock", {(4, 27): 0}, b"1"), ("child_lock", {}, b"ON"),
    ("fill_light", {(4, 50): a50(LessColl=0)}, b"ON"),  # key not in the list
    ("ai_pet_detection", {(4, 22): '{"whether_have_pet":true}'}, b"ON"),  # string form not built
    ("carpet_cleaning", {(4, 36): 1}, b"ignore"), ("carpet_cleaning", {(4, 36): 1}, b"7"),
    ("volume", {(7, 1): 50}, b"101"), ("volume", {(7, 1): 50}, b"-1"), ("volume", {(7, 1): 50}, b"3.5"),
    ("volume", {(7, 1): 50}, b"nan"), ("volume", {(7, 1): 50}, b"1e400"),
    ("self_clean_time", {(4, 50): a50(BackWashType=2), (4, 23): GROUP}, b"12"),  # step 5
    ("self_clean_time", {(4, 50): a50(BackWashType=1), (4, 23): GROUP}, b"20"),  # by_area: unavailable
    ("self_clean_area", {(4, 50): a50(BackWashType=2), (4, 23): GROUP}, b"20"),  # by_time: unavailable
    ("self_clean_area", {(4, 23): GROUP}, b"36"),
    ("self_clean_area", {(4, 23): -1}, b"20"),  # 4.23 out of range
    ("wetness_level", {**BASE, (4, 50): a50(SmartHost=1), (28, 1): 16}, b"20"),  # CleanGenius on
    ("wetness_level", {**BASE, (4, 23): GROUP | 2, (28, 1): 16}, b"20"),  # mode sweeping
    ("wetness_level", {**BASE, (28, 1): 16}, b"33"),
    ("drying_time", {(4, 40): "2"}, b"3h"),  # value of the wrong type: unavailable
    ("mop_extend_frequency", {(4, 50): a50(ExtrFreq=7)}, b"medium"),
    ("nonexistent", {(4, 27): 0}, b"ON"),
])
def test_refused(suffix, props, payload):
    assert st.plan(cache(props), suffix, payload) is None


def test_existence_rule():
    prov = st.Settings()
    assert list(prov.configs(SimpleNamespace(cache={}))) == []
    # a property the robot answered `code -1` for never reaches the cache; a 4.50 key not in the list; 4.22 not int
    c = cache({(4, 27): 1, (4, 50): a50(FillinLight=1), (4, 22): "{}"})
    suffixes = {s for _, s, _ in prov.configs(SimpleNamespace(cache=c))}
    assert suffixes == {"child_lock", "fill_light"}
    assert set(prov.states(SimpleNamespace(cache=c))) == suffixes


def test_states():
    c = cache(FULL)
    out = st.Settings().states(SimpleNamespace(cache=c))
    assert set(out) == set(st.ENTITIES)
    assert out["child_lock"] == ("OFF", {"value": 0}, True)
    assert out["self_clean_enabled"][0] == "ON"
    assert out["stain_avoidance"][0] == "OFF"  # 1 is off for this key
    assert out["self_clean_area"] == ("30", {"value": 30}, True)
    assert out["self_clean_time"][2] is False  # by_area
    assert out["self_clean_frequency"][0] == "by_area"
    assert out["auto_empty_mode"][0] == "standard" and out["voice_assistant_language"][0] == "english"
    assert out["battery_charge_level"][0] == "100%" and out["drying_time"][0] == "2h"
    assert out["dnd"][0] == "OFF" and out["dnd_end"][0] == "07:00" and out["off_peak_charging_start"][0] == "23:00"
    assert out["washing_mode"][0] == "standard" and out["wetness_level"] == ("16", {"value": 16}, True)
    assert st.state(cache({(4, 23): 0}), "self_clean_area") == ("20", 0)  # by_room: default shown
    assert st.state(cache({(4, 23): 60 << 8}), "self_clean_time") == ("50", 60)  # clamped into the range
    neg = cache({(4, 50): a50(FillinLight=-1), (4, 40): 9})
    assert st.state(neg, "fill_light")[0] == "OFF"  # 4.50 values can be negative
    assert st.state(neg, "drying_time")[0] is None and not st.available(neg, "drying_time")


def test_every_row_has_a_write_and_a_valid_config():
    c = cache(FULL)
    for suffix, component in st.ENTITIES.items():
        conf = st.config(c, suffix)
        assert conf["name"] and conf["entity_category"] == "config"
        payload = {"switch": b"ON", "text": b"21:00", "number": None, "select": None}[component]
        if component == "select":
            payload = next(o for o in st.options(c, suffix) if o != st.state(c, suffix)[0]).encode()
        if component == "number":
            payload = str(conf["min"] if st.state(c, suffix)[1] != conf["min"] else conf["max"]).encode()
        if suffix in ("self_clean_time", "auto_empty_area"):
            continue  # unavailable under by_area / outside High Frequency (tested above and below)
        steps = st.plan(c, suffix, payload)
        assert steps, suffix


ALLOWED_KEYS = {v[1] for v in (*st.AUTO_SWITCHES.values(), *st.AUTO_SELECTS.values())} | {"BackWashType", "SuperWash"}
# every 4.50 key name the robot reported (names only, values code-built)
LIVE_KEYS = ("FluctuationConfirmResult", "FluctuationTestResult", "SmartHost", "SmartDrying", "MeticulousTwist",
             "SuctionMax", "MopFullyScalable", "UVLight", "HotWash", "SbrushExtrSwitch", "MonitorHumanFollow",
             "LessColl", "DetergentNote", "MonitorPromptLevel", "BackWashType", "MopScalableVersion", "SmartCharge",
             "PetPartClean", "MopScalable2", "SmartAutoMop", "CarpetOnlyClean", "CarpetFineClean", "FillinLight",
             "CleanType", "StainIdentify", "SuperWash", "MopExtrSwitch", "RobotCarpetPressEnable", "SmartAutoWash",
             "MaterialDirectionClean", "LacuneMopScalable", "AutoDry", "ExtrFreq", "CleanRoute")


def _all_writes(c):
    for suffix, component in st.ENTITIES.items():
        payloads = {"switch": [b"ON", b"OFF"], "text": [b"21:00", b"05:00"],
                    "number": [str(i).encode() for i in range(0, 101)]}.get(component)
        if payloads is None:
            payloads = [o.encode() for o in st.options(c, suffix)]
        for p in payloads:
            for params in st.plan(c, suffix, p, {"by_time": 30, "by_area": 30}) or ():
                yield from params


def test_only_table_keys_are_written_to_4_50():
    c = cache({**FULL, (4, 50): a50(**{k: (2 if k == "SuperWash" else 1) for k in LIVE_KEYS}), (4, 51): 1})
    built = {s for _, s, _ in st.Settings().configs(SimpleNamespace(cache=c))}
    assert "cleangenius" not in built and not any(s.startswith("fluctuation") for s in built)
    written = {json.loads(i["value"])["k"] for i in _all_writes(c) if (i["siid"], i["piid"]) == (4, 50)}
    assert written and written <= ALLOWED_KEYS
    assert not written & {"FluctuationConfirmResult", "FluctuationTestResult", "MopScalableVersion", "DetergentNote",
                          "MeticulousTwist", "SmartHost", "CleanRoute"}


def test_every_write_passes_the_real_guard(tmp_path):
    from mova_local.guard import INTERNAL, Guard
    guard = Guard(Store(tmp_path))
    c = cache({**FULL, (4, 51): 1, (28, 22): 1, (28, 27): 1, (5, 4): dumps([task(1), task(2, True)])})
    items = list(_all_writes(c))
    assert {(i["siid"], i["piid"]) for i in items} >= {(5, 4), (3, 3), (7, 10), (4, 50), (4, 22), (4, 23)}
    for i in items:
        guard.check("set_properties", [{"did": DID, **i}], INTERNAL)  # raises Denied on a refusal
    guard.check("set_properties", [{"did": DID, "siid": 4, "piid": 46, "value": 2},
                                   {"did": DID, "siid": 28, "piid": 22, "value": 0}], INTERNAL)  # a batch


def test_no_factory_or_engineering_property_is_read_or_written():
    pairs = set(st.Settings().poll) | {(i["siid"], i["piid"]) for i in _all_writes(cache(FULL))}
    assert (4, 27) in pairs  # positive control
    assert not any(s == FACTORY_SIID or (s == ENGINEERING_SIID and p in ENGINEERING_PIIDS) for s, p in pairs)
    assert not {(5, 1), (5, 2), (5, 3)} & pairs  # DND simple form not exposed


# ---- handlers -----------------------------------------------------------------------------------------------------

class FakeCtx:
    """ctx.call records; a get_properties answers from `robot` and updates the cache, as robot.get_properties does."""

    def __init__(self, props, robot=None):
        self.cache = cache(props)
        self.robot = dict(props) if robot is None else robot
        self.calls = []
        self.reply = None  # the answer to a set or an action, when a test needs another one

    def value(self, s, p):
        return self.cache.get((s, p), (None,))[0]

    async def call(self, method, params, key=None, period=1.0):
        self.calls.append((method, params, key))
        if method == "get_properties":
            for i in params:
                if (i["siid"], i["piid"]) in self.robot:
                    self.cache[(i["siid"], i["piid"])] = (self.robot[(i["siid"], i["piid"])], 1)
            return [{"code": 0}]
        if self.reply is not None:
            return self.reply
        return [{"code": 0}] if method == "set_properties" else {"code": 0}


def press(prov, ctx, key, payload):
    asyncio.run(prov.commands[key](ctx, payload))
    return ctx.calls


def test_bit_write_reads_fresh_first():
    ctx = FakeCtx({(4, 22): 0}, robot={(4, 22): 16})  # the cache is stale: the robot already has bit 16
    calls = press(st.Settings(), ctx, "switch/ai_obstacle_detection", b"ON")
    assert calls[0][0] == "get_properties" and calls[0][1][0] == {"siid": 4, "piid": 22}
    assert calls[1][:2] == ("set_properties", write(4, 22, 18))


def test_plain_write_sends_once_without_a_read():
    calls = press(st.Settings(), FakeCtx({(4, 27): 0}), "switch/child_lock", b"ON")
    assert [c[:2] for c in calls] == [("set_properties", write(4, 27, 1))]


def test_unavailable_or_missing_sends_nothing():
    prov = st.Settings()
    assert press(prov, FakeCtx({}), "switch/child_lock", b"ON") == []
    genius = {**BASE, (4, 50): a50(SmartHost=1), (28, 1): 16}
    calls = press(prov, FakeCtx(genius), "number/wetness_level", b"20")
    assert [c[0] for c in calls] == ["get_properties"]  # the fresh read only
    calls = press(prov, FakeCtx({(4, 50): a50(FillinLight=0)}), "switch/fill_light", b"maybe")
    assert calls == []


def test_multi_write_order_and_4_50_rate_keys():
    prov = st.Settings()
    ctx = FakeCtx({(4, 50): a50(SuperWash=1), (4, 46): 1, (28, 22): 1})
    calls = [c for c in press(prov, ctx, "select/washing_mode", b"deep") if c[0] == "set_properties"]
    assert [c[1] for c in calls] == [auto("SuperWash", 0), [{"siid": 4, "piid": 46, "value": 2},
                                                             {"siid": 28, "piid": 22, "value": 0}]]
    keys = [c[2] for c in calls]
    assert keys[0] == ("settings", "4.50", "SuperWash") and len(set(keys)) == 2
    a = press(prov, FakeCtx({(4, 50): a50(FillinLight=0, LessColl=0)}), "switch/fill_light", b"ON")[-1][2]
    b = press(prov, FakeCtx({(4, 50): a50(FillinLight=0, LessColl=0)}), "switch/collision_avoidance", b"ON")[-1][2]
    assert a != b  # two 4.50 switches do not share one rate-limit slot


# ---- through the real seam --------------------------------------------------------------------------------------

def test_every_suffix_survives_the_seam(tmp_path):
    robot = SimpleNamespace(cache=cache(FULL), firmware=None, on_event=lambda cb: None, polled=True)
    broker = SimpleNamespace(did=DID, robot_online=True)
    d = Discovery(cfg(("c", "k"), device_name="MOVA V50", discovery_set="all", discovery_shadow=True), broker, robot,
                  Store(tmp_path), None, ctx=Context(robot, [st.Settings()]))
    d._mode = "shadow"
    topics = d.configs(DID)
    for suffix, component in st.ENTITIES.items():
        conf = topics.get(f"homeassistant/{component}/mova_local_{DID}_shadow_{suffix}/config")
        assert conf is not None, suffix  # not skipped as a duplicate or a bad config
        assert conf["command_topic"] == f"mova_local/{DID}/{component}/{suffix}/set"
    states = d.states(DID)
    assert states[f"mova_local/{DID}/switch/child_lock/state"] == b"OFF"
    assert states[f"mova_local/{DID}/text/dnd_start/state"] == b"22:00"


# ---- phase 3 slice C (PLAN3 §1 "Settings fixes"; reports settings.md, camera.md 4.22 rows, tasks.md DND) --------

def sets(*items):
    """One set_properties call carrying several properties, in this order."""
    return [{"siid": s, "piid": p, "value": v} for s, p, v in items]


@pytest.mark.parametrize("suffix, props, payload, expected", [
    # 15.1 High Frequency: 4 then 28.95 = 15 as a separate set when the robot has 28.95 (Tasshack drops 5 then)
    ("auto_empty_mode", {(15, 1): 2, (28, 95): 10}, b"high_frequency", [write(15, 1, 4), write(28, 95, 15)]),
    ("auto_empty_mode", {(15, 1): 2, (28, 95): 10}, b"low_frequency", [write(15, 1, 3)]),
    ("auto_empty_area", {(15, 1): 4, (28, 95): 12}, b"8", [write(28, 95, 8)]),
    ("detergent_a", {(28, 44): 1}, b"OFF", [write(28, 44, 0)]),
    # 28.45 / 28.76: the other one is written to 0 first, as a separate set, only when it is non-zero
    ("detergent_b", {(28, 45): 0, (28, 76): 1}, b"high", [write(28, 76, 0), write(28, 45, 2)]),
    ("detergent_c", {(28, 45): 2, (28, 76): 0}, b"standard", [write(28, 45, 0), write(28, 76, 1)]),
    ("detergent_b", {(28, 45): 1, (28, 76): 0}, b"high", [write(28, 45, 2)]),
    ("detergent_b", {(28, 45): 1, (28, 76): 1}, b"off", [write(28, 45, 0)]),  # setting 0 never touches the other
    ("detergent_b", {(28, 45): 0}, b"standard", [write(28, 45, 1)]),  # 28.76 absent: nothing to exclude
    ("drying_time", {(4, 40): 3}, b"4h", [write(4, 40, 4)]),
    # 28.83, then 4.22 value 8 to the same value; needs 4.22 value 2
    ("intelligent_stain_cleaning", {(28, 83): 0, (4, 22): 0b11}, b"ON", [write(28, 83, 1), write(4, 22, 0b1011)]),
    ("intelligent_stain_cleaning", {(28, 83): 1, (4, 22): 0b1011}, b"OFF", [write(28, 83, 0), write(4, 22, 0b11)]),
    ("obstacle_crossing_mode", {(28, 38): 0}, b"synchronized_dual_leg", [write(28, 38, 1)]),
    ("obstacle_crossing_mode", {(28, 38): 1}, b"hurdle", [write(28, 38, 0)]),
    # 4.36 with 4.33 = 1 in one set when recognition is off; ignore writes 4.33 = 0, or 3 when 4.12 = 1
    ("carpet_cleaning", {(4, 36): 2, (4, 33): 1}, b"avoidance", [write(4, 36, 1)]),
    ("carpet_cleaning", {(4, 36): 2, (4, 33): 0}, b"avoidance", [sets((4, 33, 1), (4, 36, 1))]),
    ("carpet_cleaning", {(4, 36): 2, (4, 33): 3}, b"adaptation", [sets((4, 33, 1), (4, 36, 2))]),
    ("carpet_cleaning", {(4, 36): 2, (4, 33): 1, (4, 12): 0}, b"ignore", [write(4, 33, 0)]),
    ("carpet_cleaning", {(4, 36): 2, (4, 33): 1, (4, 12): 1}, b"ignore", [write(4, 33, 3)]),
    ("carpet_cleaning", {(4, 36): 2, (4, 33): 1}, b"ignore", [write(4, 33, 0)]),  # 4.12 absent
    # obstacle detection off while fluid (8) or 28.18 is on: one set clearing 2 and 8, 28.18 = 0, 28.83 = 0
    ("ai_obstacle_detection", {(4, 22): 0b1011, (28, 18): 0, (28, 83): 1}, b"OFF",
     [sets((4, 22, 0b0001), (28, 18, 0), (28, 83, 0))]),
    ("ai_obstacle_detection", {(4, 22): 0b0011, (28, 18): 1}, b"OFF", [sets((4, 22, 0b0001), (28, 18, 0))]),
    ("ai_obstacle_detection", {(4, 22): 0b0011, (28, 18): 0, (28, 83): 0}, b"OFF", [write(4, 22, 0b0001)]),
    ("ai_obstacle_detection", {(4, 22): 0b1001}, b"ON", [write(4, 22, 0b1011)]),
    # 28.18 on sets 4.22 |= 2 in the same set when it was off
    ("dynamic_obstacle_cleaning", {(28, 18): 0, (4, 22): 1}, b"ON", [sets((4, 22, 3), (28, 18, 1))]),
    ("dynamic_obstacle_cleaning", {(28, 18): 0, (4, 22): 2}, b"ON", [write(28, 18, 1)]),
    ("dynamic_obstacle_cleaning", {(28, 18): 1, (4, 22): 1}, b"OFF", [write(28, 18, 0)]),
    # pet care: one set of 4.22 value 16, 4.50 PetPartClean and (on) 15.1 = 2
    ("ai_pet_detection", {(4, 22): 1, (4, 50): a50(PetPartClean=0), (15, 1): 1}, b"ON",
     [sets((4, 22, 17), (4, 50, dumps({"k": "PetPartClean", "v": 1})), (15, 1, 2))]),
    ("ai_pet_detection", {(4, 22): 17, (4, 50): a50(PetPartClean=1), (15, 1): 2}, b"OFF",
     [sets((4, 22, 1), (4, 50, dumps({"k": "PetPartClean", "v": 0})))]),
    ("ai_pet_detection", {(4, 22): 1}, b"ON", [write(4, 22, 17)]),  # neither side property reported
    ("video_prompt_level", {(4, 50): a50(MonitorPromptLevel=1)}, b"quiet", [auto("MonitorPromptLevel", 2)]),
    ("video_prompt_level", {(4, 50): a50(MonitorPromptLevel=2)}, b"weak", [auto("MonitorPromptLevel", 0)]),
    # 7.10 from the robot's 7.15 list; 7.5 = 1 in the same set when the assistant is off
    ("voice_assistant_language", {(7, 10): "EN", (7, 15): "IT,EN,HE", (7, 5): 1}, b"hebrew",
     [write(7, 10, "HE")]),
    ("voice_assistant_language", {(7, 10): "EN", (7, 15): "EN,HE", (7, 5): 0}, b"hebrew",
     [sets((7, 5, 1), (7, 10, "HE"))]),
])
def test_phase3_exact_writes(suffix, props, payload, expected):
    assert st.plan(cache(props), suffix, payload) == expected


@pytest.mark.parametrize("suffix, props, payload", [
    ("auto_empty_mode", {(15, 1): 2, (28, 95): 10}, b"custom_frequency"),
    ("auto_empty_area", {(15, 1): 4, (28, 95): 12}, b"4"), ("auto_empty_area", {(15, 1): 4, (28, 95): 12}, b"16"),
    ("auto_empty_area", {(15, 1): 2, (28, 95): 12}, b"8"),  # live 06/12: ignored unless High Frequency (15.1 = 4)
    ("detergent_b", {(28, 45): 0}, b"2"),
    ("intelligent_stain_cleaning", {(28, 83): 0, (4, 22): 1}, b"ON"),  # 4.22 value 2 off: unavailable
    ("intelligent_stain_cleaning", {(28, 83): 0}, b"ON"),  # 4.22 unknown
    ("obstacle_crossing_mode", {(28, 38): 0}, b"ON"),
    ("carpet_cleaning", {(4, 36): 2}, b"ignore"),  # no 4.33: no ignore option
    ("video_prompt_level", {(4, 50): a50(MonitorPromptLevel=1)}, b"loud"),
    ("voice_assistant_language", {(7, 10): "EN", (7, 15): "EN,DE"}, b"french"),  # not in the robot's list
])
def test_phase3_refused(suffix, props, payload):
    assert st.plan(cache(props), suffix, payload) is None


def test_auto_empty_high_frequency_follows_28_95():
    with_area = cache({(15, 1): 4, (28, 95): 7})
    assert st.state(with_area, "auto_empty_mode")[0] == "high_frequency"
    assert st.state(cache({(15, 1): 5, (28, 95): 7}), "auto_empty_mode")[0] is None  # 5 is not this robot's
    assert st.state(cache({(15, 1): 5}), "auto_empty_mode")[0] == "high_frequency"  # no 28.95: Tasshack's 5
    assert st.options(with_area, "auto_empty_mode") == ["off", "standard", "intelligent", "low_frequency",
                                                         "high_frequency"]


def test_detergent_selects_show_both_set_without_writing():
    """The robot was seen with both non-zero at once. Reading them writes nothing and shows both."""
    ctx = FakeCtx({(28, 45): 2, (28, 76): 1})
    out = st.Settings().states(ctx)
    assert out["detergent_b"][0] == "high" and out["detergent_c"][0] == "standard"
    assert ctx.calls == []


def test_carpet_ignore_state_and_options():
    assert st.state(cache({(4, 36): 2, (4, 33): 0}), "carpet_cleaning")[0] == "ignore"
    assert st.state(cache({(4, 36): 2, (4, 33): 3}), "carpet_cleaning")[0] == "ignore"
    assert st.state(cache({(4, 36): 2, (4, 33): 1}), "carpet_cleaning")[0] == "adaptation"
    assert "ignore" in st.options(cache({(4, 36): 2, (4, 33): 1}), "carpet_cleaning")
    assert "ignore" not in st.options(cache({(4, 36): 2}), "carpet_cleaning")


def test_intelligent_stain_cleaning_needs_obstacle_bit():
    assert st.available(cache({(28, 83): 0, (4, 22): 2}), "intelligent_stain_cleaning")
    assert not st.available(cache({(28, 83): 0, (4, 22): 1}), "intelligent_stain_cleaning")


@pytest.mark.parametrize("listed, current, options, state", [
    ("IT,HE,DE", "KO", ["italian", "hebrew", "german", "korean"], "korean"),  # 7.10 not in the list stays shown
    ("EN,XY", "EN", ["english", "xy"], "english"),  # a code without a name shows lower case
    ("EN, de,,FR;", "EN", ["english"], "english"),  # odd items dropped
    ("EN,DE,FR", "DE", ["english", "german", "french"], "german"),  # the list drives options, 7.10 the state
    ("", "", list(st.LANGUAGES), "default"),  # nothing usable: today's fixed list
    (None, "FR", list(st.LANGUAGES), "french"),
])
def test_voice_language_options_from_7_15(listed, current, options, state):
    props = {(7, 10): current} if listed is None else {(7, 10): current, (7, 15): listed}
    c = cache(props)
    assert st.options(c, "voice_assistant_language") == options
    assert st.state(c, "voice_assistant_language")[0] == state


def test_mopping_type_only_without_a_cleaning_route():
    prov = st.Settings()
    c = cache({(4, 50): a50(CleanType=1)})  # r2257o: the integration showed accurate
    assert {s for _, s, _ in prov.configs(SimpleNamespace(cache=c))} == {"mopping_type"}
    assert st.ENTITIES["mopping_type"] == "select" and st.state(c, "mopping_type")[0] == "accurate"
    c = cache({(4, 50): a50(CleanType=1, CleanRoute=1)})
    assert "mopping_type" not in {s for _, s, _ in prov.configs(SimpleNamespace(cache=c))}


@pytest.mark.parametrize("props, available", [
    ({}, True),  # no task state known
    ({(4, 1): 6, (4, 7): 0}, True),  # charging
    ({(4, 1): 2, (4, 7): 1}, False),  # cleaning
    ({(4, 1): 1, (4, 7): 6, (4, 17): 1}, False),  # paused
    ({(4, 1): 18, (4, 7): 3}, False),  # room cleaning
    ({(4, 1): 21}, False),  # fast mapping
])
def test_mopping_type_not_while_a_task_runs(props, available):
    c = cache({(4, 50): a50(CleanType=1), **props})
    assert st.available(c, "mopping_type") is available
    calls = press(st.Settings(), FakeCtx({(4, 50): a50(CleanType=1), **props}), "select/mopping_type", b"deep")
    assert bool(calls) is available  # refused while unavailable: nothing is sent


def test_retired_suffixes_are_gone_and_their_successors_are_selects():
    prov = st.Settings()
    for old in ("streaming_voice_prompt", "obstacle_crossing"):
        assert old not in st.ENTITIES and not any(k.endswith(f"/{old}") for k in prov.commands)
    assert st.ENTITIES["video_prompt_level"] == "select" and st.ENTITIES["obstacle_crossing_mode"] == "select"
    c = cache({(4, 50): a50(MonitorPromptLevel=2), (28, 38): 1})
    built = {s for _, s, _ in prov.configs(SimpleNamespace(cache=c))}
    assert built == {"video_prompt_level", "obstacle_crossing_mode"}
    assert st.state(c, "video_prompt_level")[0] == "quiet"
    assert st.state(c, "obstacle_crossing_mode")[0] == "synchronized_dual_leg"


@pytest.mark.parametrize("suffix, prop", [
    ("auto_empty_area", (28, 95)), ("detergent_a", (28, 44)), ("detergent_b", (28, 45)), ("detergent_c", (28, 76)),
    ("intelligent_stain_cleaning", (28, 83)), ("obstacle_crossing_mode", (28, 38)),
])
def test_phase3_existence_rule(suffix, prop):
    assert not st.exists(cache({}), suffix)
    assert st.exists(cache({prop: 0}), suffix)
    assert prop in st.Settings().poll


def test_coupled_rows_read_fresh_first():
    ctx = FakeCtx({(28, 18): 0, (4, 22): 2}, robot={(28, 18): 0, (4, 22): 0})  # stale cache: 4.22 value 2 now off
    calls = press(st.Settings(), ctx, "switch/dynamic_obstacle_cleaning", b"ON")
    assert calls[0][0] == "get_properties" and {(i["siid"], i["piid"]) for i in calls[0][1]} >= {(4, 22), (28, 18)}
    assert calls[1][:2] == ("set_properties", sets((4, 22, 2), (28, 18, 1)))


# ---- DND periods (5.4), route GET/POST /api/settings/dnd ---------------------------------------------------------

DND_GET, DND_POST = ("GET", "/api/settings/dnd"), ("POST", "/api/settings/dnd")


def route(prov, ctx, key, body=None):
    return asyncio.run(prov.routes[key][0](ctx, None, body))


def dnd_ctx(tasks):
    return FakeCtx({(5, 4): dumps(tasks)})


def set_calls(ctx):
    return [c for c in ctx.calls if c[0] in ("set_properties", "action")]


def test_dnd_route_lists_periods_after_a_fresh_read():
    ctx = dnd_ctx([task(1), task(2, True)])
    status, body, _ = route(st.Settings(), ctx, DND_GET)
    assert status == 200 and body["periods"] == [task(1), task(2, True)] and body["max"] == 5
    assert ctx.calls[0] == ("get_properties", [{"siid": 5, "piid": 4}], None)


def test_dnd_add_writes_the_whole_list_with_a_new_id():
    ctx = dnd_ctx([task(1), task(4)])
    status, body, _ = route(st.Settings(), ctx, DND_POST, {"op": "add", "start": "03:00", "end": "03:01"})
    assert status == 200
    new = {"id": 5, "en": True, "st": "03:00", "et": "03:01", "wk": 127, "ss": 0}
    (method, params, key), = set_calls(ctx)
    assert (method, params) == ("set_properties", write(5, 4, dumps([task(1), task(4), new])))
    assert key == st.DND_KEY


def test_dnd_add_to_an_empty_list_gets_id_1():
    ctx = dnd_ctx([])
    route(st.Settings(), ctx, DND_POST, {"op": "add", "start": "03:00", "end": "03:01", "enabled": False})
    assert set_calls(ctx)[0][1] == write(5, 4, dumps([{"id": 1, "en": False, "st": "03:00", "et": "03:01",
                                                        "wk": 127, "ss": 0}]))


def test_dnd_edit_and_toggle_keep_the_other_keys():
    other = task(2, True, "12:00", "13:00", 31, 1)
    ctx = dnd_ctx([task(1), other])
    route(st.Settings(), ctx, DND_POST, {"op": "edit", "id": 2, "enabled": False})
    assert set_calls(ctx)[-1][1] == write(5, 4, dumps([task(1), {**other, "en": False}]))
    ctx = dnd_ctx([task(1), other])
    route(st.Settings(), ctx, DND_POST, {"op": "edit", "id": 2, "start": "11:00"})
    assert set_calls(ctx)[-1][1] == write(5, 4, dumps([task(1), {**other, "st": "11:00"}]))


def test_dnd_delete_is_action_5_1_with_the_id_string_then_a_read():
    ctx = dnd_ctx([task(1), task(3)])
    status, _, _ = route(st.Settings(), ctx, DND_POST, {"op": "delete", "id": 3})
    assert status == 200
    assert set_calls(ctx) == [("action", {"siid": 5, "aiid": 1, "in": [{"piid": 4, "value": "3"}]}, st.DND_KEY)]
    assert ctx.calls[-1][0] == "get_properties"


@pytest.mark.parametrize("tasks, body, status", [
    ([task(i) for i in range(1, 6)], {"op": "add", "start": "03:00", "end": "03:01"}, 409),  # max 5
    ([task(1)], {"op": "add", "start": "03:00", "end": "03:00"}, 400),  # start == end
    ([task(1), task(2)], {"op": "edit", "id": 2, "end": "22:00"}, 400),  # start == end after the edit
    ([task(1)], {"op": "edit", "id": 7, "enabled": True}, 404),
    ([task(1)], {"op": "delete", "id": 1}, 409),  # the first period is the dnd switch: not deleted here
    ([task(1), task(2)], {"op": "delete", "id": 9}, 404),
    ([task(1)], {"op": "add", "start": "3:00", "end": "03:01"}, 400),
    ([task(1)], {"op": "add", "start": "03:00", "end": "03:01", "enabled": 1}, 400),
    ([task(1), task(2)], {"op": "delete", "id": True}, 400),
    ([task(1), task(2)], {"op": "delete", "id": "2"}, 400),
    ([task(1)], {"op": "add", "start": "03:00", "end": "03:01", "wk": 1}, 400),  # unknown key
    ([task(1)], {"op": "rename"}, 400), ([task(1)], {"op": []}, 400), ([task(1)], {}, 400),
    ([task(1)], {"op": "edit", "id": 1}, 400),  # nothing to change
])
def test_dnd_refusals_send_nothing(tasks, body, status):
    ctx = dnd_ctx(tasks)
    assert route(st.Settings(), ctx, DND_POST, body)[0] == status
    assert set_calls(ctx) == []


def test_dnd_malformed_list_refuses_every_op():
    ctx = FakeCtx({(5, 4): "not json"})
    assert route(st.Settings(), ctx, DND_POST, {"op": "add", "start": "03:00", "end": "03:01"})[0] == 503
    assert route(st.Settings(), ctx, DND_GET)[0] == 503
    assert set_calls(ctx) == []


def test_dnd_robot_refusal_is_502():
    ctx = dnd_ctx([task(1), task(2)])
    ctx.reply = {"code": -1}
    assert route(st.Settings(), ctx, DND_POST, {"op": "delete", "id": 2})[0] == 502


def test_dnd_writes_share_one_key_and_a_2_s_period():
    ctx = dnd_ctx([task(1)])
    press(st.Settings(), ctx, "switch/dnd", b"ON")
    assert set_calls(ctx)[-1][2] == st.DND_KEY and st.DND_PERIOD == 2.0


# ---- time zone (miIO.config_tz, guard R20), route POST /api/settings/time_zone -----------------------------------

TZ = ("POST", "/api/settings/time_zone")


def fake_ha(monkeypatch, status=200, body=b'{"time_zone":"Europe/Paris","location_name":"x"}'):
    from mova_local import say
    seen = []

    async def fetch(method, url, body_=b"", headers=None):
        seen.append((method, url, headers))
        return status, body
    monkeypatch.setattr(say, "fetch", fetch)
    monkeypatch.setenv("SUPERVISOR_TOKEN", "tok")
    return seen


def test_time_zone_sends_has_own_zone(monkeypatch):
    seen = fake_ha(monkeypatch)
    ctx = FakeCtx({})
    status, body, _ = route(st.Settings(), ctx, TZ, {})
    assert status == 200 and body["tz"] == "Europe/Paris"
    assert seen == [("GET", "http://supervisor/core/api/config", {"Authorization": "Bearer tok"})]
    assert ctx.calls == [("miIO.config_tz", {"tz": "Europe/Paris"}, ("settings", "time_zone"))]


@pytest.mark.parametrize("status, body", [
    (200, b'{"time_zone":"Europe/Paris; rm"}'), (200, b'{"time_zone":3}'), (200, b"nope"), (401, b"{}"),
    (200, b'{"location_name":"x"}'),
])
def test_time_zone_refuses_an_odd_ha_answer(monkeypatch, status, body):
    fake_ha(monkeypatch, status, body)
    ctx = FakeCtx({})
    assert route(st.Settings(), ctx, TZ, {})[0] == 502
    assert ctx.calls == []


def test_time_zone_takes_no_zone_from_the_caller(monkeypatch):
    fake_ha(monkeypatch)
    ctx = FakeCtx({})
    assert route(st.Settings(), ctx, TZ, {"tz": "UTC"})[0] == 400
    monkeypatch.delenv("SUPERVISOR_TOKEN")
    assert route(st.Settings(), ctx, TZ, {})[0] == 503
    assert ctx.calls == []


def test_dnd_delete_and_time_zone_pass_the_real_guard(tmp_path):
    from mova_local.guard import INTERNAL, Guard
    guard = Guard(Store(tmp_path))
    guard.check("action", {"did": DID, "siid": 5, "aiid": 1, "in": [{"piid": 4, "value": "3"}]}, INTERNAL)
    guard.check("miIO.config_tz", {"tz": "Europe/Paris"}, INTERNAL)


def test_wetness_level_while_a_task_runs():
    from mova_local import entities as ent
    c = cache({**BASE, (28, 1): 16})
    running = {**c, **cache({(4, 7): 1})}
    assert ent.task_open(running) and not ent.select_available(running, "mop_pad_humidity")
    assert st.available(c, "wetness_level") and st.available(running, "wetness_level")
    assert st.plan(running, "wetness_level", b"20")
    assert not st.available({**running, **cache({(4, 23): GROUP | 2})}, "wetness_level")  # it only vacuums
    assert not st.available({**running, **cache({(4, 50): a50(SmartHost=1)})}, "wetness_level")
