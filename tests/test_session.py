"""GNOME unlock recovery must respect source choices and session state."""
from types import SimpleNamespace
from io import StringIO
import subprocess

import pytest

from phonon_dictation.session import UnlockRecovery


ACTIVATE = ("org.freedesktop.IBus.SetGlobalEngine", "phonon")


def recovery(monkeypatch, *, source="phonon", locked=False, engine="xkb:us::eng", per_window=False):
    watcher = UnlockRecovery()
    calls = []
    state = {"engine": engine}

    def command(*args, **kwargs):
        calls.append(args)
        if args[0] == "gsettings":
            if args[-1] == "per-window":
                return str(per_window).lower()
            return repr([("ibus", "phonon"), ("xkb", "gb")] if source == "phonon"
                        else [("xkb", "gb"), ("ibus", "phonon")])
        if args[0] == "gdbus":
            if args[-2:] == ACTIVATE:
                state["engine"] = "phonon"
                return "()"
            return "(true,)" if locked else "(false,)"
        if args == ("ibus", "address"):
            return "unix:path=/fake/ibus"
        return state["engine"]

    monkeypatch.setattr(watcher, "command", command)
    monkeypatch.setattr(watcher.stopping, "wait", lambda _: watcher.stopping.is_set())
    return watcher, calls, state


def test_unlock_restores_native_input_after_gnome_fallback(monkeypatch, capsys):
    watcher, calls, state = recovery(monkeypatch)
    watcher.process = SimpleNamespace(stdout=StringIO(
        "/org/gnome/ScreenSaver: org.gnome.ScreenSaver.ActiveChanged (true,)\n"
        "/org/gnome/ScreenSaver: org.gnome.ScreenSaver.ActiveChanged (false,)\n"
    ))
    watcher.watch()
    assert state["engine"] == "phonon"
    assert sum(args[-2:] == ACTIVATE for args in calls) == 1
    assert ("ibus", "engine", "phonon") not in calls
    assert "Restored Phonon" in capsys.readouterr().out


@pytest.mark.parametrize("options", [
    {"source": "keyboard"}, {"locked": True}, {"per_window": True},
    {"engine": "phonon"}, {"engine": "xkb:gb::eng"},
])
def test_unlock_does_not_override_other_sources_or_locked_session(monkeypatch, options):
    watcher, calls, _ = recovery(monkeypatch, **options)
    watcher.recover()
    assert not any(args[-2:] == ACTIVATE for args in calls)


def test_retry_rechecks_user_choice(monkeypatch):
    watcher, calls, _ = recovery(monkeypatch)
    original = watcher.command
    attempts = []

    def command(*args):
        if args[-2:] == ACTIVATE:
            attempts.append(args)
            raise subprocess.CalledProcessError(1, args)
        if attempts and args[-1] == "mru-sources":
            return "[('xkb', 'gb'), ('ibus', 'phonon')]"
        return original(*args)

    monkeypatch.setattr(watcher, "command", command)
    watcher.recover()
    assert len(attempts) == 1


def test_shutdown_cancels_pending_restoration(monkeypatch):
    watcher, calls, _ = recovery(monkeypatch)
    watcher.stopping.set()
    watcher.recover()
    assert calls == []


def test_failed_activation_has_bounded_retries(monkeypatch, capsys):
    watcher = UnlockRecovery()
    monkeypatch.setattr(watcher.stopping, "wait", lambda _: False)
    monkeypatch.setattr(watcher, "should_restore", lambda: True)
    attempts = []

    def fail(*args):
        attempts.append(args)
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(watcher, "command", fail)
    watcher.recover()
    assert len(attempts) == 3
    assert "Could not restore" in capsys.readouterr().out


def test_missed_unlock_is_repaired_when_dictation_starts(monkeypatch):
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "GNOME")
    watcher, calls, state = recovery(monkeypatch)
    assert watcher.restore_before_capture()
    assert state["engine"] == "phonon"
    assert sum(args[-2:] == ACTIVATE for args in calls) == 1


@pytest.mark.parametrize("options", [{"source": "keyboard"}, {"locked": True}, {"per_window": True}])
def test_capture_recovery_respects_source_and_lock_state(monkeypatch, options):
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "GNOME")
    watcher, calls, _ = recovery(monkeypatch, **options)
    assert not watcher.restore_before_capture()
    assert not any(args[-2:] == ACTIVATE for args in calls)


def test_capture_recovery_bounds_total_command_time(monkeypatch):
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "GNOME")
    watcher = UnlockRecovery()
    now = [0.0]
    monkeypatch.setattr("phonon_dictation.session.time.monotonic", lambda: now[0])
    timeouts = []

    def command(*args, timeout):
        timeouts.append(timeout)
        now[0] += 0.3
        if args[-1] == "per-window":
            return "false"
        return "[('ibus', 'phonon')]"

    monkeypatch.setattr(watcher, "command", command)
    with pytest.raises(OSError, match="Could not reactivate"):
        watcher.restore_before_capture()
    assert timeouts == pytest.approx([0.5, 0.2])
    assert not watcher.activation_lock.locked()


def test_capture_does_not_race_background_activation(monkeypatch):
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "GNOME")
    watcher, calls, _ = recovery(monkeypatch)
    watcher.activation_lock.acquire()
    try:
        assert watcher.restore_before_capture()
        assert calls == []
    finally:
        watcher.activation_lock.release()
