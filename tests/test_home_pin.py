"""core/home_pin + storage routing: the 2026-12-16 split-brain fix.

Gateway host children lack HERMES_HOME (the owner profile is bound in
the gateway via scope contextvars, which do not cross process
boundaries). Ambient storage/model resolution in a child outside a
serving task therefore landed on the DEFAULT home: capsules and
fstate in the wrong DB, the ONNX interpreter scan missing the named
profile's provisioned env, the engine pinned to the Tier-0 floor
backend, and the friction lane dead — all without a log line.

The fix: register() pins the plugin data home deterministically from
ctx.profile_name (wire-delivered to children) via core's
resolve_profile_env; storage + ONNX resolution prefer the pin, with
the ambient chain fully intact when the ctx carries no profile_name
(default profile, doctor temp home, tests without a resolver).
"""
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _clean_pin(tmp_path):
    import core.home_pin as home_pin
    import storage.database as database
    home_pin.reset_for_tests()
    database.set_override(None)
    yield
    home_pin.reset_for_tests()
    database.set_override(None)


class _Ctx:
    def __init__(self, profile_name=None):
        self.profile_name = profile_name


def _pin(tmp_path, profile="plugin-studio"):
    import core.home_pin as home_pin

    home_pin.set_resolver_for_tests(
        lambda name: str(tmp_path / "profiles" / name))
    return home_pin.pin_from_ctx(_Ctx(profile))


def test_pin_named_profile(tmp_path):
    pinned = _pin(tmp_path)
    assert pinned == tmp_path / "profiles" / "plugin-studio"
    import core.home_pin as home_pin

    assert home_pin.pinned_home() == pinned
    assert home_pin.pin_source() == "ctx:plugin-studio"


def test_pin_default_profile_is_ambient(tmp_path):
    assert _pin(tmp_path, profile="default") is None
    import core.home_pin as home_pin

    assert home_pin.pinned_home() is None
    assert home_pin.pin_source() is None


def test_pin_missing_profile_name_is_ambient(tmp_path):
    assert _pin(tmp_path, profile=None) is None


def test_pin_idempotent(tmp_path):
    pinned = _pin(tmp_path, profile="first")
    # A second pin with a different name must NOT move the home.
    import core.home_pin as home_pin

    home_pin.set_resolver_for_tests(
        lambda name: str(tmp_path / "profiles" / "second"))
    assert home_pin.pin_from_ctx(_Ctx("second")) == pinned
    assert home_pin.pinned_home() == pinned


def test_resolver_failure_is_ambient(tmp_path):
    import core.home_pin as home_pin

    def _boom(name):
        raise RuntimeError("profile gone")

    home_pin.set_resolver_for_tests(_boom)
    assert home_pin.pin_from_ctx(_Ctx("plugin-studio")) is None
    assert home_pin.pinned_home() is None


def test_storage_routes_through_pin(tmp_path):
    _pin(tmp_path)
    import storage.database as database

    path = database.resolve_path()
    assert path == (tmp_path / "profiles" / "plugin-studio"
                    / "plugin-data" / "its-in-your-head" / "data.db")
    # No pin -> the ambient chain is untouched (plugin_data_dir or the
    # test override); a pinned resolve_path never consults it.
    database.set_override(tmp_path / "override.db")
    assert database.resolve_path() == tmp_path / "override.db"


def test_connect_opens_at_pinned_path(tmp_path):
    _pin(tmp_path)
    import storage.database as database

    conn = database.connect()
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS _pin_probe (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO _pin_probe (id) VALUES (1)")
        assert conn.execute(
            "SELECT COUNT(*) FROM _pin_probe").fetchone()[0] == 1
        wal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(wal_mode).lower() == "wal"
    finally:
        conn.close()
    db_file = (tmp_path / "profiles" / "plugin-studio"
               / "plugin-data" / "its-in-your-head" / "data.db")
    assert db_file.exists()


def test_worker_client_data_root_routes_through_pin(tmp_path, monkeypatch):
    """ONNX model dir + registry + interpreter scan follow the pin, so a
    child whose ambient home is the default still finds the named
    profile's provisioned ONNX env (the Tier-1 spawn)."""
    _pin(tmp_path)
    # The model must exist for resolve_model_dir's caller to proceed;
    # here we only pin-check the DATA-ROOT routing.
    import perception.worker_client as wc

    root = wc.resolve_data_root()
    assert root == (tmp_path / "profiles" / "plugin-studio"
                   / "plugin-data" / "its-in-your-head")
    model_dir = wc.resolve_model_dir(None)
    # Option B: the model dir is the CANONICAL shared copy, under the global
    # root's shared-models/, NOT the per-profile data root's models/ subdir.
    # Climb out of profiles/plugin-studio -> tmp_path -> shared-models.
    assert model_dir == (tmp_path / "shared-models"
                        / "onnx-community--paraphrase-multilingual-MiniLM-L12-v2-ONNX")
    # The interpreter scan candidate homes carry the pinned profile home
    # first, ahead of any ambient HERMES_HOME.
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "default-home"))
    homes = wc._pm_env_scan_homes()
    assert homes[0] == tmp_path / "profiles" / "plugin-studio"


def test_register_pins_before_ctx_wiring(monkeypatch, tmp_path):
    """register() pins the home from ctx BEFORE wiring the ctx — so the
    first possible storage resolution in the process already sees the
    pin. Call order is recorded against the real pin + stubs; the heavy
    register() side effects (metrics worker, commands, dashboard) are
    neutralized, so no background thread leaks into the test process."""
    import core.home_pin as home_pin
    import core.collector as collector
    import metrics

    home_pin.reset_for_tests()
    home_pin.set_resolver_for_tests(
        lambda n: str(tmp_path / "profiles" / n))
    calls: list = []
    real_pin = home_pin.pin_from_ctx
    monkeypatch.setattr(
        home_pin, "pin_from_ctx",
        lambda ctx: (calls.append("pin"), real_pin(ctx))[1])
    monkeypatch.setattr(
        collector, "set_ctx", lambda ctx: calls.append("set_ctx"))
    monkeypatch.setattr(
        metrics, "start_worker", lambda: calls.append("metrics"))

    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "iyyh_register_pin", str(ROOT / "__init__.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class _FullCtx(_Ctx):
        def register_hook(self, *a, **k):
            return None

        def get_config(self, key, default=None):
            return default

        def __getattr__(self, name):
            # Neutralize any other ctx API register() touches
            # (commands/dashboard wiring) — no real work, no threads.
            return lambda *a, **k: None

    mod.register(_FullCtx("plugin-studio"))
    assert calls[0] == "pin"
    assert calls.index("pin") < calls.index("set_ctx")
    assert home_pin.pinned_home() == tmp_path / "profiles" / "plugin-studio"
