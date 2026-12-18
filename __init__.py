"""It's in Your Head — registration + observer hook wiring.

Hook bodies live in core/collector.py (C7 Lane A); this module only wires
them. See ARCHITECTURE.md for locked decisions and doc pointers.
"""
import logging
import sys
import threading
import time

try:  # hermes namespaced import (gateway) vs top-level import (tests)
    from . import metrics
    from .core import collector
except ImportError:
    import metrics
    from core import collector

logger = logging.getLogger(__name__)


def _exc_brief() -> str:
    """A one-line exception brief for bounded log lines (never the trace)."""
    exc = sys.exc_info()[1]
    return f"{type(exc).__name__}: {exc}" if exc else "unknown"


def _import_engine():
    """Import the engine module (hermes namespace vs top-level), guarding the
    isolated-child case where it is unavailable (doctor / no agent half)."""
    try:
        from . import engine
    except ImportError:
        import engine
    return engine


def _live_encoder_provider(ctx, ttl: float = 5.0):
    """Return a live-settings callable the Engine re-reads on each encode.

    Encoder canon (2026-12-14, Lane B): the durable profile-DB
    ``plugin_settings`` document is the SOURCE OF TRUTH (the pane writes
    it via POST /settings); the ctx config value is a fallback only, and
    ``{}`` (engine startup name) is the last resort. Reads are TTL-cached
    (the provider is consulted on every encode; a DB open per encode is
    a WAL lock hazard). Never raises: any fault degrades to the fallback
    chain instead of crashing the encode path.
    """
    cache: list = [0.0, None]  # [expires_at_monotonic, resolved dict]
    last_good: list = [None]   # last successfully-resolved encoder name
    fault_logged: list = [0.0] # monotonic ts of last fault log (bounded)

    def _resolve():
        doc = None  # the durable plugin_settings document (None on a read fault)

        def _daemon_flags(src):
            # Option S + A-cutover keys the engine reads LIVE through this
            # provider. Sourced from the same document the pane persists
            # (``src``), else the ctx config mirror, else False (off).
            # Without exposing them here, the engine's live reload would
            # clobber ``use_daemon`` to False on every _get_backend() call
            # (a key the provider didn't return reads as None).
            out = {}
            for key in ("perception.onnx_shared_daemon",
                        "perception.onnx_owner_gate"):
                if src is not None and key in src:
                    out[key] = bool(src.get(key))
                else:
                    get = getattr(ctx, "get_config", None)
                    out[key] = (bool(get(key, False))
                                if callable(get) else False)
            return out

        # 1) DB canon.
        try:
            try:
                from .storage import database as _db
                from .storage import userstore as _us
            except ImportError:
                from storage import database as _db
                from storage import userstore as _us
            conn = _db.connect()
            try:
                doc = _us.load(conn)
            finally:
                conn.close()
            value = doc.get("perception.encoder")
            if value in ("tier-0", "tier-1-onnx"):
                if last_good[0] != value:
                    logger.warning(
                        "its-in-your-head: encoder canon %s -> %s "
                        "(db plugin_settings)", last_good[0], value)
                    last_good[0] = value
                return {"perception.encoder": value, **_daemon_flags(doc)}
            # Present-but-unset or invalid value: not a fault — fall
            # through to the ctx config fallback below (legacy mirror
            # semantics, pinned by test_encoder_canon).
        except Exception:
            # 2026-12-16 silent-flip fault class: a transient DB lock
            # during an encode burst made this raise; the old code
            # swallowed to {} and the engine STUCK on Tier-0 for the
            # rest of the process life (no log line, friction lane
            # dead). Sticky-healthy: an I/O fault retains the last
            # successfully-resolved canon — a lock must never
            # downgrade the encoder. Bounded log: first fault + at
            # most one per 60s thereafter.
            now = time.monotonic()
            if fault_logged[0] == 0.0 or now - fault_logged[0] >= 60.0:
                logger.warning(
                    "its-in-your-head: encoder DB read failed (%s); "
                    "retaining last-good %s",
                    _exc_brief(), last_good[0] or "(none yet)")
                fault_logged[0] = now
            if last_good[0]:
                return {"perception.encoder": last_good[0], **_daemon_flags(doc)}
            # Fault without a last-good value: fall through to the ctx
            # fallback below (legacy mirror), exactly as the pre-sticky
            # chain did — only a RETAINED last-good short-circuits it.
        # 2) ctx config fallback (legacy mirror).
        try:
            get = getattr(ctx, "get_config", None)
            if callable(get):
                value = get("perception.encoder", None)
                if value in ("tier-0", "tier-1-onnx"):
                    if last_good[0] != value:
                        logger.warning(
                            "its-in-your-head: encoder via ctx fallback "
                            "%s -> %s", last_good[0], value)
                        last_good[0] = value
                    return {"perception.encoder": value, **_daemon_flags(doc)}
        except Exception:
            pass
        return _daemon_flags(doc)

    def provider():
        try:
            import time as _time
            now = _time.monotonic()
            if cache[1] is None or now >= cache[0]:
                cache[1] = _resolve()
                cache[0] = now + ttl
            return dict(cache[1])
        except Exception:
            return {}
    return provider


# Re-exported hook bodies (kept at module level for tests/inspection).
_on_pre_llm_call = collector._on_pre_llm_call
_on_post_api_request = collector._on_post_api_request
_on_api_request_error = collector._on_api_request_error
_on_pre_tool_call = collector._on_pre_tool_call
_on_post_tool_call = collector._on_post_tool_call
_on_stream_delta = collector._on_stream_delta
_on_stream_end = collector._on_stream_end
_on_session_start = collector._on_session_start
_on_session_end = collector._on_session_end





# A-cutover host-child perception poller (single instance per process;
# register() may run more than once, e.g. a re-register, so it is guarded).
_poller_holder: dict = {}


def _maybe_start_perception_poller() -> None:
    """Start the Tier-1 perception poller in an isolated host-child process.

    Role-gated to ``host-child`` (the stable ONNX owner); the shared gateway,
    doctor and direct-CLI paths return without starting anything. The poller
    thread is I/O-free at start (its first DB touch is deferred to the first
    tick, honoring the lazy-DB rule). It stays inert until the owner gate is
    on (see :mod:`perception.poller`), so starting it under the gate-OFF
    default is a harmless no-op thread.
    """
    try:
        from .perception import worker_client as _wc, poller as _poller
    except ImportError:
        from perception import worker_client as _wc, poller as _poller
    if _wc._process_role() != "host-child":
        return
    if _poller_holder.get("instance") is not None:
        return
    try:
        from .storage import database as _db
    except ImportError:
        from storage import database as _db
    engine_mod = _import_engine()
    inst = _poller.PerceptionPoller(engine_mod, _db.connect)
    _poller_holder["instance"] = inst
    inst.start()


# Connect-time ONNX daemon warm-up (fresh-start 2026-12-17): one detached
# thread per process; register() may re-run (re-register), so it is guarded.
_daemon_warm_holder: dict = {}


def _maybe_warm_onnx_daemon(ctx) -> None:
    """Out-of-the-box connect-time warm-up for the shared ONNX daemon.

    When this profile is on the MiniLM encoder + shared ONNX daemon (the new
    defaults), spawn a detached daemon thread that runs
    ``perception.daemon_spawn.ensure_daemon()`` (guarded WMI spawn + ONNX
    model load) so the first Tier-1 encode is fast instead of blocking on
    the spawn. ``register()`` itself stays I/O-free: every I/O (settings
    read, spawn, model load) happens on the detached thread — the same
    precedent as ``metrics.start_worker()``. Inert (no thread) when the
    profile is not on the MiniLM + shared-daemon scenario, so tier-0 /
    legacy-worker / gate-off paths are untouched. Idempotent across
    re-registers.
    """
    if _daemon_warm_holder.get("thread") is not None:
        return

    def _warm() -> None:
        # Resolve the effective encoder + shared-daemon the same way the
        # engine's live provider does (DB canon -> ctx mirror -> code
        # DEFAULTS) so the warm-up decision matches the backend the engine
        # will actually build. All I/O is on this detached thread.
        try:
            enc, shared = None, None
            try:
                try:
                    from .storage import database as _db
                    from .storage import userstore as _us
                except ImportError:
                    from storage import database as _db
                    from storage import userstore as _us
                # Lazy-DB rule: read the authoritative DB canon ONLY when the
                # profile DB file already exists. A fresh profile has none
                # yet, and connect() must NOT create it on the register()
                # path (doctor runs register() under a temp HERMES_HOME and
                # deletes it). Fall through to the ctx mirror + DEFAULTS when
                # the file is absent.
                doc = {}
                if _db.resolve_path().exists():
                    conn = _db.connect()
                    try:
                        doc = _us.load(conn) or {}
                    finally:
                        conn.close()
                if doc.get("perception.encoder") in ("tier-0", "tier-1-onnx"):
                    enc = doc["perception.encoder"]
                if "perception.onnx_shared_daemon" in doc:
                    shared = bool(doc["perception.onnx_shared_daemon"])
            except Exception:
                enc, shared = None, None
            # ctx mirror fallback, then code DEFAULTS.
            try:
                try:
                    from .core import settings as _settings
                except ImportError:
                    from core import settings as _settings
                get = getattr(ctx, "get_config", None)
                defaults = _settings.DEFAULTS
                if enc is None:
                    enc = (get("perception.encoder",
                              defaults["perception.encoder"])
                           if callable(get) else defaults["perception.encoder"])
                if shared is None:
                    shared = (bool(get("perception.onnx_shared_daemon",
                                       defaults["perception.onnx_shared_daemon"]))
                              if callable(get)
                              else bool(defaults["perception.onnx_shared_daemon"]))
            except Exception:
                from core import settings as _settings
                enc = enc or _settings.DEFAULTS["perception.encoder"]
                shared = bool(_settings.DEFAULTS["perception.onnx_shared_daemon"])
            if enc != "tier-1-onnx" or not shared:
                return  # not the MiniLM + shared-daemon scenario
            try:
                from .perception import daemon_spawn as _ds
            except ImportError:
                from perception import daemon_spawn as _ds
            _ds.ensure_daemon()
            # ensure_daemon proves PIPE + PING only; the ONNX session loads
            # lazily on the first embed. A real one-token embed is the actual
            # readiness proof (inference works, vectors non-degenerate) --
            # "connect warm-up ready" used to overstate this.
            try:
                from .perception import worker_client as _wc
            except ImportError:
                from perception import worker_client as _wc
            probe = _wc.get_shared_daemon_client().embed(["iwyh warmup"])
            if probe.ok:
                logger.info("its-in-your-head: ONNX warm-up verified "
                            "(inference ok, dim=%s)", getattr(probe, "dim", None))
            else:
                logger.warning("its-in-your-head: ONNX warm-up UNVERIFIED "
                               "(%s); encode() will fall back to Tier-0",
                               getattr(probe, "failure", None))
        except Exception as exc:
            logger.warning("its-in-your-head: ONNX connect warm-up failed: %s", exc)

    t = threading.Thread(target=_warm, name="iwyh-onnx-warm", daemon=True)
    _daemon_warm_holder["thread"] = t
    t.start()


def register(ctx):
    # Pin the plugin data home deterministically from ctx BEFORE any
    # storage/model resolution can happen. 2026-12-16 split-brain:
    # gateway host children lack HERMES_HOME (the owner profile is bound
    # in the gateway via scope contextvars — not process-bound), so
    # ambient resolution in a child outside a serving task landed on
    # the default home: capsules/fstate in the wrong DB, ONNX env scan
    # missing the named profile's interpreter, engine pinned Tier-0,
    # friction lane dead — all without a log line. The pin is a pure
    # computation (no I/O): safe under the doctor's temp-home register.
    try:
        try:
            from .core import home_pin
        except ImportError:
            from core import home_pin
        home_pin.pin_from_ctx(ctx)
    except Exception:
        logger.warning("its-in-your-head: home pin failed; ambient resolution")
    collector.set_ctx(ctx)
    ctx.register_hook("pre_llm_call", _on_pre_llm_call)
    ctx.register_hook("post_api_request", _on_post_api_request)
    ctx.register_hook("api_request_error", _on_api_request_error)
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
    ctx.register_hook("post_tool_call", _on_post_tool_call)
    ctx.register_hook("on_stream_delta", _on_stream_delta)
    ctx.register_hook("on_stream_end", _on_stream_end)
    ctx.register_hook("on_session_start", _on_session_start)
    ctx.register_hook("on_session_end", _on_session_end)
    # S5 seam (parent-applied contract flag): /mirror commands + dashboard
    # ctx wiring (GET/POST /settings read/write via ctx config API).
    try:
        from .commands import register_commands
    except ImportError:
        from commands import register_commands
    register_commands(ctx)
    try:
        from .dashboard import plugin_api as _api
    except ImportError:
        from dashboard import plugin_api as _api
    _api.set_ctx(ctx)
    # Live encoder-switch seam: re-read the PERSISTED perception.encoder on every
    # encode so a dashboard flip (POST /settings) re-resolves the backend with
    # no restart and no state wipe. Lazy — no Engine is built here (the lazy-DB
    # rule: register() runs under a temp HERMES_HOME and must stay I/O-free);
    # get_engine() applies the provider to the engine on first use.
    _engine_mod = _import_engine()
    _engine_mod.set_live_settings_provider(_live_encoder_provider(ctx))
    # Start the background worker. Lazy-DB rule: the DB connection opens on
    # the first event, NEVER at register() time — doctor runs register() under
    # a temp HERMES_HOME and deletes it (WinError 145 cleanup on Windows).
    metrics.start_worker()
    # A-cutover live engine: when the owner gate is on, THIS stable isolated
    # host child owns the ONNX worker and is the Tier-1 perception computer.
    # It polls the events table (persisted by the shared gateway) and feeds a
    # live engine. Role-gated (host-child only) + I/O-free (the poller defers
    # its first DB touch to the first tick, honoring the lazy-DB rule), so the
    # gateway / doctor / gate-OFF paths are untouched.
    _maybe_start_perception_poller()
    # Fresh-start out-of-the-box: warm the shared ONNX daemon so a MiniLM
    # default profile encodes immediately on connect (detached thread; I/O
    # stays off the register() path).
    _maybe_warm_onnx_daemon(ctx)
    logger.info("its-in-your-head: observer hooks + metrics worker registered")
