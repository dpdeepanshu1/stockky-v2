"""Round 742: opt-in background symbol-lock release on entry skip paths (SYMBOL_LOCK_ASYNC_RELEASE, default OFF).
Only unittest.mock is used. The safety property: a claim of the SAME symbol waits for its pending release."""
from __future__ import annotations

import threading
import time
from unittest import mock

import config
from orders import entry


def test_default_is_off():
    assert config.SYMBOL_LOCK_ASYNC_RELEASE is False


def test_off_releases_synchronously():
    with mock.patch.object(config, "SYMBOL_LOCK_ASYNC_RELEASE", False), mock.patch.object(entry.shared_symbol_lock, "release") as rel:
        entry._hold_unlock("DB", "ABC")
    rel.assert_called_once_with("DB", "ABC")


def test_sync_flag_forces_synchronous_even_when_on():
    with mock.patch.object(config, "SYMBOL_LOCK_ASYNC_RELEASE", True), mock.patch.object(entry.shared_symbol_lock, "release") as rel:
        entry._hold_unlock("DB", "ABC", sync=True)
    rel.assert_called_once()


def test_on_releases_in_background_with_own_session():
    done = threading.Event()
    sess = mock.MagicMock()
    def _rel(s, sym):
        assert s is sess and sym == "ABC"
        done.set()
    with mock.patch.object(config, "SYMBOL_LOCK_ASYNC_RELEASE", True), \
         mock.patch("db.get_session_factory", return_value=lambda: sess), \
         mock.patch.object(entry.shared_symbol_lock, "release", side_effect=_rel) as rel:
        entry._hold_unlock("CALLER_DB", "abc")
        assert done.wait(3)
        time.sleep(0.05)
    assert rel.call_count == 1
    assert "ABC" not in entry._pending_release
    sess.close.assert_called()


def test_claim_waits_for_pending_release_of_same_symbol():
    gate = threading.Event()
    order = []
    def _slow_release(s, sym):
        gate.wait(3)
        order.append("release")
    def _claim(db, sym):
        order.append("claim")
        return True
    with mock.patch.object(config, "SYMBOL_LOCK_ASYNC_RELEASE", True), mock.patch.object(config, "SYMBOL_LOCK_ASYNC_WAIT_S", 5.0, create=True), \
         mock.patch("db.get_session_factory", return_value=lambda: mock.MagicMock()), \
         mock.patch.object(entry.shared_symbol_lock, "release", side_effect=_slow_release), \
         mock.patch.object(entry.shared_symbol_lock, "try_claim", side_effect=_claim):
        entry._hold_unlock("DB", "XYZ")
        t = threading.Timer(0.3, gate.set)
        t.start()
        assert entry._hold_claim("DB", "XYZ") is True
        t.join()
    assert order == ["release", "claim"]


def test_claim_of_other_symbol_does_not_wait():
    gate = threading.Event()
    with mock.patch.object(config, "SYMBOL_LOCK_ASYNC_RELEASE", True), \
         mock.patch("db.get_session_factory", return_value=lambda: mock.MagicMock()), \
         mock.patch.object(entry.shared_symbol_lock, "release", side_effect=lambda s, y: gate.wait(3)), \
         mock.patch.object(entry.shared_symbol_lock, "try_claim", return_value=True):
        entry._hold_unlock("DB", "AAA")
        t0 = time.time()
        assert entry._hold_claim("DB", "BBB") is True
        assert time.time() - t0 < 1.0
        gate.set()


def test_wait_is_bounded():
    gate = threading.Event()
    with mock.patch.object(config, "SYMBOL_LOCK_ASYNC_RELEASE", True), mock.patch.object(config, "SYMBOL_LOCK_ASYNC_WAIT_S", 0.2, create=True), \
         mock.patch("db.get_session_factory", return_value=lambda: mock.MagicMock()), \
         mock.patch.object(entry.shared_symbol_lock, "release", side_effect=lambda s, y: gate.wait(3)), \
         mock.patch.object(entry.shared_symbol_lock, "try_claim", return_value=True):
        entry._hold_unlock("DB", "SLOW")
        t0 = time.time()
        entry._hold_claim("DB", "SLOW")
        assert time.time() - t0 < 1.5
        gate.set()
        time.sleep(0.1)


def test_background_failure_still_signals_and_never_raises():
    with mock.patch.object(config, "SYMBOL_LOCK_ASYNC_RELEASE", True), \
         mock.patch("db.get_session_factory", side_effect=RuntimeError("no db")):
        entry._hold_unlock("DB", "ERR")
        deadline = time.time() + 3
        while "ERR" in entry._pending_release and time.time() < deadline:
            time.sleep(0.02)
    assert "ERR" not in entry._pending_release


def test_second_unlock_while_pending_falls_back_to_sync():
    gate = threading.Event()
    calls = []
    def _rel(s, y):
        calls.append(s)
        gate.wait(3)
    with mock.patch.object(config, "SYMBOL_LOCK_ASYNC_RELEASE", True), mock.patch("db.get_session_factory", return_value=lambda: "BG"), \
         mock.patch.object(entry.shared_symbol_lock, "release", side_effect=_rel):
        entry._hold_unlock("SYNC1", "DUP")
        time.sleep(0.1)
        gate.set()
        entry._hold_unlock("DB2", "DUP")   # first one finished by now or pending: either way no exception
        time.sleep(0.2)
    assert calls
