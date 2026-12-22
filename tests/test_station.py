"""PHASE2 F2: station buttons, clear warning, consumable reset buttons, A8 sensors (mova_local/station.py).

Unit tests drive the real provider.Context over a fake robot; one test runs the provider through the seam end to
end (test_seams harness). Fixtures are built by code; values are arbitrary.
"""
import asyncio
import json
import logging
from types import SimpleNamespace

import pytest
from conftest import DID
from test_cloud_api import ctrl, reply, run
from test_seams import BASE, push, seam_ctx

from mova_local import commands, discovery, entities, station
from mova_local import tables as t
from mova_local.provider import Context
from mova_local.station import Station


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(discovery, "TICK", 0.05)
    monkeypatch.setattr(commands, "REFRESH_DELAY", 0.01)


class FakeRobot:
    """The two calls provider.Context uses, recorded. get_properties answers from `values` (absent: code -1)."""

    def __init__(self, cache=None, firmware=None, values=None):
        self.cache = {k: (v, 0) for k, v in (cache or {}).items()}
        self.values = values if values is not None else dict(cache or {})
        self.firmware = firmware
        self.sent = []  # (method, params) of every set/action
        self.reads = []  # key lists of every get_properties

    async def call(self, method, params, origin=None):
        self.sent.append((method, params))
        return {"code": 0, "out": []} if method == "action" else [{"code": 0}]

    async def get_properties(self, keys):
        self.reads.append(list(keys))
        out = []
        for s, p in keys:
            if (s, p) in self.values:
                self.cache[(s, p)] = (self.values[(s, p)], 0)
                out.append({"siid": s, "piid": p, "code": 0, "value": self.values[(s, p)]})
            else:
                out.append({"siid": s, "piid": p, "code": -1})
        return out


def make(cache=None, **kw):
    robot = FakeRobot(cache, **kw)
    provider = Station(robot)
    return robot, provider, Context(robot, [provider])


def configs(provider, ctx):
    return {suffix: (component, cfg) for component, suffix, cfg in provider.configs(ctx)}


async def press(provider, ctx, suffix):
    await provider.commands[f"button/{suffix}"](ctx, b"press")


def actions(robot):
    return [p for m, p in robot.sent if m == "action"]


def wash(value):
    return {"siid": 4, "aiid": 4, "in": [{"piid": 10, "value": value}]}


DOCKED = {(3, 2): 1, (3, 1): 50, (4, 1): 0, (4, 7): 0, (4, 25): 0, (2, 2): 0, (2, 1): 13, (15, 5): 0, (27, 3): 0}


# ---- consumable resets (A7, B4 X reset row) --------------------------------------------------------------------

def test_reset_table_matches_tables_py():
    for part, (_, left, time_left) in station.PARTS.items():
        siid = left[0]
        assert time_left[0] == siid and left in t.PROPERTIES.values()
        if part in station.RESETS:
            assert station.RESETS[part] == (siid, 1) == t.ACTIONS[f"reset_{part}"]
    assert "scale_inhibitor" not in station.RESETS  # 31/1 is already discovery.py's reset_antiscalant
    assert {s for s, _ in station.RESETS.values()} == {9, 10, 11, 16, 17, 18, 19, 20, 24, 25, 26, 29, 30, 32, 33,
                                                        35, 36, 37, 38}


def test_reset_button_exists_only_for_an_answered_part_and_is_disabled_config():
    _, provider, ctx = make({(9, 2): 40, (16, 1): 0})
    got = configs(provider, ctx)
    assert got["reset_main_brush"] == ("button", {"name": "Reset Main Brush", "icon": "mdi:restore",
                                                  "entity_category": "config", "enabled_by_default": False})
    assert "reset_sensor" in got  # 0 % is a value
    assert not {s for s in got if s.startswith("reset_")} - {"reset_main_brush", "reset_sensor"}
    assert "reset_scale_inhibitor" not in got and "reset_antiscalant" not in got


def test_reset_press_logs_counters_then_sends_once_per_60_s(caplog, monkeypatch):
    async def go():
        robot, provider, ctx = make({(9, 2): 40, (9, 1): 120})
        robot.values = {(9, 2): 37, (9, 1): 111}
        with caplog.at_level(logging.INFO, logger="mova_local.station"):
            await press(provider, ctx, "reset_main_brush")
        assert actions(robot) == [{"siid": 9, "aiid": 1, "in": []}]
        assert robot.reads[0] == [(9, 2), (9, 1)]  # a fresh read before the press
        text = caplog.text
        assert "main_brush" in text and "37 %" in text and "111 h" in text and "before" in text
        assert "after" in text and len(robot.reads) >= 2

        await press(provider, ctx, "reset_main_brush")  # within 60 s: refused, nothing sent
        assert len(actions(robot)) == 1
        assert station.RESET_PERIOD == 60.0
        monkeypatch.setattr(station, "RESET_PERIOD", 0.05)
        await asyncio.sleep(0.06)
        await press(provider, ctx, "reset_main_brush")
        assert len(actions(robot)) == 2
        await ctx.commands.stop()
    run(go())


def test_reset_of_an_absent_part_sends_nothing():
    async def go():
        robot, provider, ctx = make({(9, 2): 40})
        await press(provider, ctx, "reset_tank_filter")
        assert robot.sent == [] and robot.reads == []
        robot2, provider2, ctx2 = make({(9, 2): 40}, values={})  # gone at the fresh read: nothing sent
        await press(provider2, ctx2, "reset_main_brush")
        assert robot2.sent == []
        await ctx.commands.stop()
        await ctx2.commands.stop()
    run(go())


def test_each_reset_button_sends_its_own_action():
    async def go():
        cache = {left: 50 for _, left, _ in station.PARTS.values()}
        cache.update({tl: 10 for _, _, tl in station.PARTS.values()})
        robot, provider, ctx = make(cache)
        for part in station.RESETS:
            await press(provider, ctx, f"reset_{part}")
        assert actions(robot) == [{"siid": s, "aiid": a, "in": []} for s, a in station.RESETS.values()]
        await ctx.commands.stop()
    run(go())


# ---- station buttons (A4 station table) ------------------------------------------------------------------------

def test_station_buttons_exist_by_their_property():
    _, provider, ctx = make({**DOCKED, (27, 18): 0, (4, 60): 0})
    got = configs(provider, ctx)
    assert {"manual_dust_bag_drying", "water_tank_draining", "base_station_cleaning", "clear_warning"} <= set(got)
    assert all(got[s][0] == "button" for s in ("manual_dust_bag_drying", "base_station_cleaning", "clear_warning"))
    _, provider, ctx = make({(2, 2): 0})
    got = configs(provider, ctx)
    assert "manual_dust_bag_drying" not in got and "water_tank_draining" not in got
    assert "base_station_cleaning" not in got


def test_dust_bag_drying_start_and_stop_values():
    async def go():
        robot, provider, ctx = make({**DOCKED, (27, 18): 0})
        assert provider.states(ctx)["manual_dust_bag_drying"][2] is True
        await press(provider, ctx, "manual_dust_bag_drying")
        assert actions(robot) == [wash("14,1")]
        robot.values[(27, 18)] = 1  # the cache still says idle: the press reads the robot first
        await press(provider, ctx, "manual_dust_bag_drying")
        assert actions(robot)[-1] == wash("14,0")
        await ctx.commands.stop()
    run(go())


def test_dust_bag_drying_stops_mop_drying_first():
    async def go():
        robot, provider, ctx = make({**DOCKED, (27, 18): 0, (4, 25): 2})
        await press(provider, ctx, "manual_dust_bag_drying")
        assert actions(robot) == [wash("3,0"), wash("14,1")]
        await ctx.commands.stop()
    run(go())


@pytest.mark.parametrize("change", [{(3, 2): 2}, {(4, 7): 27}, {(15, 5): 1}, {(4, 25): 1}, {(27, 3): 1},
                                    {(27, 19): 1}])
def test_dust_bag_drying_unavailable_sends_nothing(change):
    async def go():
        robot, provider, ctx = make({**DOCKED, (27, 18): 0, **change})
        assert provider.states(ctx)["manual_dust_bag_drying"][2] is False
        await press(provider, ctx, "manual_dust_bag_drying")
        assert robot.sent == []
    run(go())


def test_base_station_cleaning_value_and_gates():
    async def go():
        robot, provider, ctx = make(dict(DOCKED))
        await press(provider, ctx, "base_station_cleaning")
        assert actions(robot) == [wash("5,1")]
        for change in ({(4, 7): 27}, {(4, 60): 1}, {(4, 1): 15}, {(2, 1): 19}, {(4, 25): 2}, {(3, 2): 2}):
            robot, provider, ctx2 = make({**DOCKED, **change})
            await press(provider, ctx2, "base_station_cleaning")
            assert robot.sent == [], change
        await ctx.commands.stop()
    run(go())


def test_what_is_being_washed(monkeypatch):
    async def go():
        robot, provider, ctx = make(dict(DOCKED))

        def job(value):
            robot.cache[(4, 25)] = (value, 0)
            return provider.states(ctx)["washing_what"][0]
        assert (job(0), job(1), job(4), job(0)) == ("none", "mops", "mops", "none")
        await press(provider, ctx, "base_station_cleaning")
        assert (job(0), job(1), job(4), job(1)) == ("none", "station", "station", "station")
        monkeypatch.setattr(station, "BASE_STARTS", -1)
        assert (job(0), job(1)) == ("none", "mops")
        await ctx.commands.stop()
    run(go())


def test_water_tank_draining_needs_auto_refill():
    async def go():
        robot, provider, ctx = make({**DOCKED, (4, 60): 0})
        await press(provider, ctx, "water_tank_draining")
        assert robot.sent == []  # 4.51 unknown: Tasshack requires auto water refilling on
        robot, provider, ctx = make({**DOCKED, (4, 60): 0, (4, 51): 1})
        await press(provider, ctx, "water_tank_draining")
        assert actions(robot) == [wash("7,1")]
        await ctx.commands.stop()
    run(go())


# ---- clear warning ---------------------------------------------------------------------------------------------

def test_clear_warning_sends_the_current_code():
    async def go():
        robot, provider, ctx = make({**DOCKED, (2, 2): int(t.ErrorCode.DUST_BAG_FULL)})
        assert provider.states(ctx)["clear_warning"][2] is True
        await press(provider, ctx, "clear_warning")
        assert actions(robot) == [{"siid": 4, "aiid": 3, "in": [{"piid": 10, "value": "[121]"}]}]
        await ctx.commands.stop()
    run(go())


def test_clear_warning_drainage_and_low_water():
    async def go():
        robot, provider, ctx = make({**DOCKED, (4, 60): 2})
        await press(provider, ctx, "clear_warning")
        assert robot.sent == [("set_properties", [{"siid": 4, "piid": 60, "value": 0}])]
        robot, provider, ctx2 = make({**DOCKED, (4, 41): 2})
        await press(provider, ctx2, "clear_warning")
        assert robot.sent == [("set_properties", [{"siid": 4, "piid": 41, "value": 1}])]
        await ctx.commands.stop()
        await ctx2.commands.stop()
    run(go())


@pytest.mark.parametrize("cache, available", [
    ({}, False),  # nothing active
    ({(4, 41): 1}, False),  # low water already dismissed
    ({(2, 2): 9}, True),  # a warning, but not one the app can clear: shown, nothing sent (as upstream)
])
def test_clear_warning_without_a_clearable_warning_sends_nothing(cache, available):
    async def go():
        robot, provider, ctx = make({**DOCKED, **cache})
        assert provider.states(ctx)["clear_warning"][2] is available
        await press(provider, ctx, "clear_warning")
        assert robot.sent == []
    run(go())


def test_clearable_codes_are_warnings():
    assert station.CLEARABLE == {20, 68, 70, 75, 82, 84, 114, 117, 121, 123, 213, 214}


# ---- self-repair is class N ------------------------------------------------------------------------------------

def test_self_repair_has_no_entity_no_command_no_route():
    cache = {k: 1 for k in station.Station.poll}
    _, provider, ctx = make(cache, firmware="1.2.3_0001")
    names = set(configs(provider, ctx)) | set(provider.commands) | set(provider.send_commands) | \
        {p for _, p in provider.routes}
    assert names and not any("repair" in n or "self_test" in n for n in names)
    assert provider.routes == {} and provider.send_commands == {}
    assert all(s != 99 for s, _ in provider.poll)


def test_no_press_reaches_siid_99():
    async def go():
        cache = {k: 1 for k in station.Station.poll}
        cache.update({(4, 1): 0, (4, 7): 0, (4, 25): 0, (15, 5): 0, (27, 3): 0, (27, 18): 0, (2, 1): 13,
                      (4, 60): 2, (27, 19): 0})
        robot, provider, ctx = make(cache)
        for key in provider.commands:
            await provider.commands[key](ctx, b"press")
        assert robot.sent
        for _, params in robot.sent:
            for item in params if isinstance(params, list) else [params]:
                assert item["siid"] != 99
        await ctx.commands.stop()
    run(go())


# ---- A8 sensors ------------------------------------------------------------------------------------------------

def test_name_tables():
    assert station.DUST_BAG_DRYING_NAMES == {-1: "unknown", 0: "idle", 1: "drying", 2: "paused"}
    assert station.DUST_COLLECTION_NAMES == {-1: "unknown", 0: "not_available", 1: "available", 2: "over_use"}
    assert station.RELOCATION_NAMES == {-1: "unknown", 0: "located", 1: "locating", 10: "failed", 11: "success"}
    assert station.STREAM_NAMES == {-1: "unknown", 0: "idle", 1: "video", 2: "audio", 3: "recording"}
    assert station.TASK_TYPE_NAMES[0] == "idle" and station.TASK_TYPE_NAMES[41] == "steam_cleaning_paused"
    assert len(station.TASK_TYPE_NAMES) == len(t.TaskType)


def test_sensors_states_and_existence():
    cache = {(27, 18): 1, (27, 17): 600, (15, 3): 3, (4, 20): 11, (4, 1): 2, (4, 58): 77, (10001, 1): 0,
             (4, 2): 12, (4, 7): 5, (3, 2): 1, (3, 1): 50, (28, 4): 1, (9, 2): 4, (10, 2): 80}
    _, provider, ctx = make(cache, firmware="1.2.3_0001")
    got, states = configs(provider, ctx), provider.states(ctx)
    assert got["dust_bag_drying_status"][0] == "sensor" and got["charging_state"][0] == "binary_sensor"
    assert states["dust_bag_drying_status"] == ("drying", {"value": 1}, True)
    assert states["dust_bag_drying_left"] == ("10", None, True)
    assert states["dust_collection"] == ("unknown", {"value": 3}, True)  # NEVER has no name upstream
    assert states["relocation_status"] == ("success", {"value": 11}, True)
    assert states["status"] == (t.STATUS_NAMES[2], {"value": 2}, True)
    assert states["task_type"] == ("unknown", {"value": 77}, True)
    assert states["stream_status"] == ("idle", {"value": 0}, True)
    assert states["firmware_version"] == ("1.2.3_0001", None, True)
    assert states["mapping_time"] == ("12", None, True)  # 4.7 = fast mapping
    assert states["charging_state"] == ("ON", None, True)
    assert states["lds_status"] == ("ON", {"value": 1}, True)
    assert states["maintenance"] == ("ON", {"items": ["main_brush"]}, True)
    assert got["dust_bag_drying_left"][1]["unit_of_measurement"] == "min"
    assert got["firmware_version"][1]["entity_category"] == "diagnostic"
    assert got["charging_state"][1]["device_class"] == "battery_charging"

    _, provider, ctx = make({})
    got = configs(provider, ctx)
    assert got == {}  # nothing answered, nothing published


def test_sensor_edge_values():
    _, provider, ctx = make({(27, 18): 0, (27, 17): 30, (4, 2): 5, (4, 7): 0, (4, 1): 0, (2, 1): 13, (3, 2): 1,
                             (3, 1): 100, (9, 2): 60, (28, 4): 0, (15, 3): "x"})
    states = provider.states(ctx)
    assert states["dust_bag_drying_left"] == ("1", None, False)  # under a minute reads 1; not drying
    assert states["mapping_time"][2] is False
    assert states["charging_state"] == ("OFF", None, True)  # full battery: charging completed
    assert states["lds_status"] == ("OFF", {"value": 0}, True)
    assert states["maintenance"] == ("OFF", {"items": []}, True)
    assert "dust_collection" not in configs(provider, ctx)  # not an int: no entity (E7)


# ---- through the seam ------------------------------------------------------------------------------------------

def test_reset_button_through_the_seam(tls_files, tmp_path):
    async def go():
        async with seam_ctx(tls_files, tmp_path, [Station(SimpleNamespace(firmware=None))]) as s:
            config = f"homeassistant/button/mova_local_{DID}_shadow_reset_main_brush/config"
            await push(s.c, ((9, 2), 40))
            await s.ha.until(lambda: config in s.ha.retained)
            cfg = json.loads(s.ha.retained[config])
            assert cfg["enabled_by_default"] is False and cfg["entity_category"] == "config"
            assert not any("repair" in topic for topic in s.ha.retained)
            topic = f"{BASE}/button/reset_main_brush/press"
            assert cfg["command_topic"] == topic
            await s.ha.until(lambda: any(topic in [x for x, _ in p.topics] for p in s.ha.subs))
            s.ha.send(topic, b"press", retain=True)  # stale: ignored
            await s.c.nothing(0.3)
            s.ha.send(topic, b"press")
            cmd = await ctrl(s.c)
            assert cmd["method"] == "get_properties"
            await reply(s.c, cmd["id"], [{"siid": 9, "piid": 2, "code": 0, "value": 40},
                                         {"siid": 9, "piid": 1, "code": 0, "value": 100}])
            cmd = await ctrl(s.c)
            assert (cmd["method"], cmd["params"]) == ("action", {"did": DID, "siid": 9, "aiid": 1, "in": []})
    run(go())


# ---- 28.32 self-clean error acknowledge (PLAN3 C, settings.md StationCleanPage) --------------------------------

def test_self_clean_error_ack_exists_by_28_32_and_is_available_only_on_an_error():
    _, provider, ctx = make({(28, 32): 0})
    got = configs(provider, ctx)
    assert got["acknowledge_self_clean_error"][0] == "button"
    assert provider.states(ctx)["acknowledge_self_clean_error"][2] is False
    _, provider, ctx = make({(28, 32): 2})
    assert provider.states(ctx)["acknowledge_self_clean_error"][2] is True
    _, provider, ctx = make({(2, 2): 0})
    assert "acknowledge_self_clean_error" not in configs(provider, ctx)
    assert (28, 32) in Station.poll


def test_self_clean_error_ack_writes_zero_only_on_an_error():
    async def go():
        robot, provider, ctx = make({(28, 32): 0})
        await press(provider, ctx, "acknowledge_self_clean_error")
        assert robot.sent == []
        robot, provider, ctx = make({(28, 32): 3})
        await press(provider, ctx, "acknowledge_self_clean_error")
        assert robot.sent == [("set_properties", [{"siid": 28, "piid": 32, "value": 0}])]
        await ctx.commands.stop()
    run(go())


def test_maintenance_skips_a_part_this_model_never_counted(tmp_path):
    """Issue #3: a P10 Pro Ultra reports the wheel counters as 0 % and 0 h without tracking the wheel."""
    from mova_local.store import Store
    store = Store(tmp_path)
    base = {(9, 2): 80, (9, 1): 200}  # main brush fine
    robot = FakeRobot({**base, (30, 2): 0, (30, 1): 0})
    provider = Station(robot, store)
    ctx = Context(robot, [provider])
    assert provider.states(ctx)["maintenance"] == ("OFF", {"items": []}, True)  # only ever 0/0: not tracked

    robot = FakeRobot({**base, (30, 2): 0, (30, 1): 3})  # 0 % but hours left: a counted part, due
    provider = Station(robot, store)
    assert provider.states(Context(robot, [provider]))["maintenance"] == ("ON", {"items": ["wheel"]}, True)

    robot = FakeRobot({**base, (30, 2): 0, (30, 1): 0})  # after a restart, the wheel was once above 0: 0/0 is due
    provider = Station(robot, Store(tmp_path))
    assert provider.states(Context(robot, [provider]))["maintenance"] == ("ON", {"items": ["wheel"]}, True)


def test_maintenance_without_a_store_remembers_in_memory():
    robot = FakeRobot({(30, 2): 40, (30, 1): 50})
    provider = Station(robot)
    ctx = Context(robot, [provider])
    assert provider.states(ctx)["maintenance"] == ("OFF", {"items": []}, True)
    robot.cache.update({(30, 2): (0, 0), (30, 1): (0, 0)})
    assert provider.states(ctx)["maintenance"] == ("ON", {"items": ["wheel"]}, True)


def test_a_failed_save_of_tracked_parts_is_retried(tmp_path, caplog):
    from mova_local.store import Store
    store, calls = Store(tmp_path), []
    real = store.remember_tracked_parts

    def flaky(parts):
        calls.append(set(parts))
        if len(calls) == 1:
            raise OSError("disk full")
        real(parts)
    store.remember_tracked_parts = flaky
    robot = FakeRobot({(30, 2): 40, (30, 1): 50})
    provider = Station(robot, store)
    ctx = Context(robot, [provider])
    assert provider.states(ctx)["maintenance"] == ("OFF", {"items": []}, True)  # the write failed, states still come
    assert "tracked parts not saved" in caplog.text
    provider.states(ctx)  # tried again
    assert Store(tmp_path).tracked_parts() == {"wheel"} and len(calls) == 2
    provider.states(ctx)  # nothing new: no write
    assert len(calls) == 2


# ---- #12: percent and hours sensors for the parts entities.py does not cover ---------------------------------------

ROLLER = {(32, 1): 33, (32, 2): 96, (33, 1): 99, (33, 2): 290, (26, 1): 160, (26, 2): 99, (36, 1): 0, (36, 2): 0}


def test_part_sensors_for_counted_parts_only():
    _, provider, ctx = make(ROLLER)
    got = configs(provider, ctx)
    assert got["fluffing_roller_dirty_left"] == ("sensor", {"name": "Fluffing Roller", "unit_of_measurement": "%",
                                                      "icon": "mdi:wrench-clock"})
    assert got["fluffing_roller_dirty_time_left"] == ("sensor", {"name": "Fluffing Roller Time Left",
                                                           "unit_of_measurement": "h", "device_class": "duration"})
    every = {n for p in station.SENSOR_PARTS for n in station.SENSOR_NAMES[p]}
    parts = set(got) & every
    assert parts == {"fluffing_roller_dirty_left", "fluffing_roller_dirty_time_left", "roller_mop_filter_dirty_left",
                     "roller_mop_filter_dirty_time_left", "onboard_dirty_water_tank_left",
                     "onboard_dirty_water_tank_time_left"}  # track cleaning reads 0/0: a counter this model never kept
    states = provider.states(ctx)
    assert states["fluffing_roller_dirty_left"] == ("33", None, True)
    assert states["roller_mop_filter_dirty_left"] == ("99", None, True)
    assert states["onboard_dirty_water_tank_left"] == ("99", None, True)  # 26.2 is the percent, 26.1 the hours
    assert states["onboard_dirty_water_tank_time_left"] == ("160", None, True)


def test_part_sensors_never_repeat_an_existing_entity():
    from mova_local import discovery
    taken = set(entities.INTS) | {"antiscalant"} | set(discovery.SENSORS)
    assert not {n for p in station.SENSOR_PARTS for n in station.SENSOR_NAMES[p]} & taken
    assert "scale_inhibitor" not in station.SENSOR_PARTS and "main_brush" not in station.SENSOR_PARTS
    _, provider, ctx = make({(9, 2): 40, (9, 1): 100, (31, 1): 50, (31, 2): 50})
    assert not set(configs(provider, ctx)) & {n for p in station.SENSOR_PARTS for n in station.SENSOR_NAMES[p]}
