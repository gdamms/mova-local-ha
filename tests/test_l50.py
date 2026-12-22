"""Dreame L50 Pro Ultra (r9445a, fw 4.3.9_1911): options as the vendor app shows them."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from mova_local import entities as ent
from mova_local import settings as st

L50 = "dreame.vacuum.r9445a"


@pytest.fixture
def l50():
    st.Settings(L50)
    yield
    st.Settings()


def cache(mode=2, auto_empty=2, **auto):
    """4.23 low bits: 2 = sweeping, 1 = mopping, 3 = mopping after sweeping on this robot's codes (see _mode)."""
    keys = {"SmartHost": 0, "CleanRoute": 1, "SmartAutoMop": -1, "SmartAutoWash": 0, **auto}
    return {(4, 50): (json.dumps([{"k": k, "v": v} for k, v in keys.items()]), 0), (4, 23): (mode, 0),
            (4, 7): (0, 0), (4, 26): (0, 0), (15, 1): (auto_empty, 0), st.PROPERTIES["drying_time"]: (3, 0)}


def by_mode():
    return {ent.mode(cache(m)): m for m in range(4)}


def test_auto_empty(l50):
    assert st.state(cache(), "auto_empty_mode")[0] == "high_frequency"
    assert "intelligent" not in st.options(cache(), "auto_empty_mode")
    assert st.table(cache(), "auto_empty_mode")["high_frequency"] == 2
    assert st.options(cache(), "drying_time") == ["2h", "3h", "4h"]


def test_other_models_unchanged():
    assert st.state(cache(), "auto_empty_mode")[0] == "intelligent"
    assert "1h" in st.options(cache(), "drying_time")
    assert ent.select_options("cleaning_route", "dreame.vacuum.r2449a") == ("quick", "standard")


def test_second_cleaning(l50):
    for suffix, key in (("auto_recleaning", "SmartAutoMop"), ("auto_rewashing", "SmartAutoWash")):
        assert st.state(cache(), suffix)[0] == "off"
        assert st.state(cache(**{key: -2}), suffix)[0] == "off"
        assert st.state(cache(**{key: 2}), suffix)[0] == "all_modes"


def test_routes():
    modes = by_mode()
    assert ent.select_options("cleaning_route", L50) == ent.FOUR_ROUTES
    for name in ("intensive", "deep"):
        assert ent.select_write(cache(modes["sweeping"]), "cleaning_route", name, L50) is None
        assert ent.select_write(cache(modes["mopping"]), "cleaning_route", name, L50) is not None
    assert ent.select(cache(modes["mopping"], CleanRoute=3), "cleaning_route", L50)[0] == "deep"
    assert ent.select(cache(modes["sweeping"], CleanRoute=3), "cleaning_route", L50)[0] == "standard"


def test_two_robots_keep_their_own_options():
    first, second = st.Settings("mova.vacuum.r2582a"), st.Settings(L50)
    sent = []

    async def call(method, params, **kw):
        sent.append(params)
    ctx = SimpleNamespace(cache=cache(), call=call)
    try:
        for provider, name in ((first, "intelligent"), (second, "high_frequency"), (first, "intelligent")):
            assert provider.states(ctx)["auto_empty_mode"][0] == name
            configs = {s: c for _, s, c in provider.configs(ctx)}
            assert name in configs["auto_empty_mode"]["options"]
        asyncio.run(second._command("auto_empty_mode", ctx, b"high_frequency"))
        assert len(sent) == 1
        asyncio.run(first._command("auto_empty_mode", ctx, b"low_frequency"))
        second.states(ctx)
        assert st.MODEL == L50
    finally:
        st.Settings()


def test_restart_in_plain_docker(monkeypatch):
    """Without a Supervisor the process ends itself, and the container's restart policy starts it again."""
    import asyncio
    import signal

    from mova_local import __main__ as main
    sent = []
    monkeypatch.setattr(main, "RESTART_DELAY", 0)
    monkeypatch.setattr(main, "_token", lambda: None)
    monkeypatch.setattr(main.os, "kill", lambda pid, sig: sent.append((pid, sig)))

    async def ask():
        status = (await main.SetupRoutes(None)._restart(None, None, {}))[0]
        await asyncio.sleep(0.01)
        return status
    monkeypatch.delenv("MOVA_LOCAL_STANDALONE", raising=False)
    assert (asyncio.run(ask()), sent) == (503, [])
    monkeypatch.setenv("MOVA_LOCAL_STANDALONE", "1")
    assert (asyncio.run(ask()), sent) == (200, [(main.os.getpid(), signal.SIGTERM)])
