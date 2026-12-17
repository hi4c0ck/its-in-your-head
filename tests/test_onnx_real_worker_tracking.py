"""Real-worker tracking: the registry / sweep / reaper manage the re-exec'd
model child (the process that actually holds the ~770 MB model), not just
the Popen'd ~3 MB launcher.

This is the structural fix for the untracked-dup stacking: a model child that
the launcher re-execs was invisible to the leak guards (registry key, sweep
protection, reaper kill all keyed on the launcher pid), so it could stack.
Tagging the model child on the SAME registry entry (a ``model_pid`` field)
makes all three guards cover it. All OS primitives are stubbed; the tests
are deterministic + fast (no real process table, no prerelease marker).
"""
from __future__ import annotations

import json
import time

import perception.worker_client as wc


# -- _detect_model_child ----------------------------------------------------

def test_detect_model_child_single_candidate(monkeypatch):
    # {launcher, model} -> the model child (the one that is not the launcher).
    monkeypatch.setattr(
        wc, "_live_worker_pids", lambda interpreter=None: {555, 666})
    assert wc._detect_model_child(555) == 666


def test_detect_model_child_no_reexec(monkeypatch):
    # Only the launcher is live (no re-exec) -> nothing to tag.
    monkeypatch.setattr(
        wc, "_live_worker_pids", lambda interpreter=None: {555})
    assert wc._detect_model_child(555) is None


def test_detect_model_child_ambiguous_returns_none(monkeypatch):
    # Multiple peers of this venv (a split-brain) -> do not guess.
    monkeypatch.setattr(
        wc, "_live_worker_pids", lambda interpreter=None: {555, 666, 777})
    assert wc._detect_model_child(555) is None


def test_detect_model_child_never_raises(monkeypatch):
    def boom(interpreter=None):
        raise RuntimeError("process table unavailable")
    monkeypatch.setattr(wc, "_live_worker_pids", boom)
    assert wc._detect_model_child(555) is None


def test_detect_model_child_excludes_self(monkeypatch):
    import os
    # A "peer" that is actually this process is never treated as the child.
    me = os.getpid()
    monkeypatch.setattr(
        wc, "_live_worker_pids", lambda interpreter=None: {555, me})
    assert wc._detect_model_child(555) is None


# -- _record_worker (model_pid tag) -----------------------------------------

def test_record_worker_tags_model_pid(tmp_path):
    model_dir = tmp_path / "model"
    wc._record_worker(model_dir, 400001, model_pid=400002)
    reg = wc._registry_dir(model_dir)
    assert reg is not None
    data = json.loads((reg / "worker-400001.json").read_text())
    assert data["worker_pid"] == 400001
    assert data["model_pid"] == 400002
    assert data["owner_pid"] == __import__("os").getpid()


def test_record_worker_no_model_pid_when_absent(tmp_path):
    model_dir = tmp_path / "model"
    wc._record_worker(model_dir, 400001)
    reg = wc._registry_dir(model_dir)
    assert reg is not None
    data = json.loads((reg / "worker-400001.json").read_text())
    assert "model_pid" not in data


def test_record_worker_same_pid_not_tagged(tmp_path):
    # A model_pid equal to the launcher pid is not a distinct child.
    model_dir = tmp_path / "model"
    wc._record_worker(model_dir, 400001, model_pid=400001)
    reg = wc._registry_dir(model_dir)
    assert reg is not None
    data = json.loads((reg / "worker-400001.json").read_text())
    assert "model_pid" not in data


# -- sweep protects the tagged model child ----------------------------------

def test_sweep_protects_model_child(tmp_path, monkeypatch):
    model_dir = tmp_path / "model"
    reg = wc._registry_dir(model_dir)
    owner, L, M, orphan = 123456, 400001, 400002, 400003
    # Entry keyed by launcher L, tagged with model child M, live owner.
    wc._record_worker(model_dir, L, model_pid=M)
    f = reg / "worker-{}.json".format(L)
    data = json.loads(f.read_text())
    data["owner_pid"] = owner
    f.write_text(json.dumps(data))

    monkeypatch.setattr(
        wc, "_pid_alive", lambda pid: pid in (owner, L, M, orphan))
    monkeypatch.setattr(
        wc, "_proc_is_our_worker", lambda pid: pid in (L, M, orphan))
    killed = []
    monkeypatch.setattr(
        wc, "_terminate_pid",
        lambda pid: (killed.append(pid), True)[1])
    monkeypatch.setattr(
        wc, "_live_worker_pids", lambda interpreter=None: {L, M, orphan})
    # Bypass the sweep throttle + grace so the orphan is judged this call.
    wc._sweep_last_run[0] = time.monotonic() - 10_000
    wc._sweep_seen[orphan] = time.monotonic() - 10_000
    killed = wc._sweep_unregistered_workers(model_dir, keep_pid=L,
                                             interpreter="x")
    assert orphan in killed, "untracked orphan must be swept"
    assert L not in killed, "registered launcher is protected"
    assert M not in killed, "tagged model child is protected"


# -- reaper terminates the tagged model child -------------------------------

def test_reaper_kills_model_child(tmp_path, monkeypatch):
    model_dir = tmp_path / "model"
    reg = wc._registry_dir(model_dir)
    dead_owner, L, M = 123456, 400001, 400002
    wc._record_worker(model_dir, L, model_pid=M)
    f = reg / "worker-{}.json".format(L)
    data = json.loads(f.read_text())
    data["owner_pid"] = dead_owner  # the owner is gone
    f.write_text(json.dumps(data))

    # Owner dead; both the launcher and the model child are still alive.
    monkeypatch.setattr(wc, "_pid_alive", lambda pid: pid in (L, M))
    monkeypatch.setattr(wc, "_proc_is_our_worker", lambda pid: pid in (L, M))
    killed = []
    monkeypatch.setattr(
        wc, "_terminate_pid", lambda pid: (killed.append(pid), True)[1])
    wc._reap_stale_workers(model_dir, current_pid=None)
    assert L in killed, "launcher reaped on dead owner"
    assert M in killed, "tagged model child reaped on dead owner"
    assert not f.exists(), "stale entry dropped"


def test_reaper_keeps_stable_owner_current_generation(tmp_path, monkeypatch):
    # A-cutover churn-tolerance: with the owner gate on, the ONNX worker is
    # owned by the STABLE host child, not the churned shared gateway. A
    # gateway restart therefore never appears in the registry, so a reaper
    # run by the live stable owner holding its current-generation worker
    # (launcher + tagged model child) must leave entry + processes intact.
    model_dir = tmp_path / "model"
    reg = wc._registry_dir(model_dir)
    owner, L, M = 123456, 400001, 400002
    wc._record_worker(model_dir, L, model_pid=M)
    f = reg / "worker-{}.json".format(L)
    data = json.loads(f.read_text())
    data["owner_pid"] = owner  # the live stable owner
    f.write_text(json.dumps(data))

    # Owner + both worker pids are alive.
    monkeypatch.setattr(wc, "_pid_alive", lambda pid: pid in (owner, L, M))
    monkeypatch.setattr(wc, "_proc_is_our_worker", lambda pid: pid in (L, M))
    killed = []
    monkeypatch.setattr(
        wc, "_terminate_pid", lambda pid: (killed.append(pid), True)[1])
    wc._reap_stale_workers(model_dir, current_pid=L)
    assert killed == [], (
        "a live stable owner's current-generation worker must not be killed")
    assert f.exists(), "the live owner's registry entry must survive"
