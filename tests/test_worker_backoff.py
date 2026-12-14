"""G6 (2026-12-14): spawn failures degrade with backoff instead of
retrying from scratch on every encode; model sha256 is cached."""
import pytest

from perception import worker_client as wc


def test_spawn_failure_backs_off(tmp_path):
    client = wc.OnnxWorkerClient(
        model_dir=tmp_path / "model",
        interpreter="/nonexistent-iyyh/python.exe", pm_module=None)
    calls = {"n": 0}
    orig = client._resolve_interpreter

    def counting():
        calls["n"] += 1
        return orig()

    client._resolve_interpreter = counting

    first = client.embed(["hello"])
    assert not first.ok
    assert client._degraded is True
    assert calls["n"] == 1

    second = client.embed(["hello again"])
    assert not second.ok
    assert calls["n"] == 1  # inside backoff: no fresh spawn attempt

    client._degraded_at -= wc.FAILURE_BACKOFF_S + 1
    third = client.embed(["hello once more"])
    assert not third.ok
    assert calls["n"] == 2  # backoff expired: exactly one retry


def test_sha256_cache_invalidates_on_change(tmp_path):
    p = tmp_path / "model.bin"
    p.write_bytes(b"model-v1")
    a = wc.sha256_file(p)
    assert wc.sha256_file(p) == a
    p.write_bytes(b"model-v2-longer")
    b = wc.sha256_file(p)
    assert b != a
    assert wc.sha256_file(p) == b
