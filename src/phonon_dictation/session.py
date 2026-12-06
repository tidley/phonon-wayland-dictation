"""Recover GNOME's cancelled IBus activation after unlocking the session."""
from __future__ import annotations

import ast
import os
import subprocess
import threading
import time


class UnlockRecovery:
    """Watch only session transitions; never hold up keyboard monitoring."""

    def __init__(self):
        self.stopping = threading.Event()
        self.process = None
        self.thread = None
        self.activation_lock = threading.Lock()

    @staticmethod
    def supported(output):
        return output != "clipboard" and "GNOME" in os.getenv("XDG_CURRENT_DESKTOP", "").upper().split(":")

    def start(self, output):
        if not self.supported(output):
            return
        try:
            self.process = subprocess.Popen(
                ["gdbus", "monitor", "--session", "--dest", "org.gnome.ScreenSaver",
                 "--object-path", "/org/gnome/ScreenSaver"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True,
            )
        except OSError as exc:
            print(f"Unlock recovery unavailable: {exc}", flush=True)
            return
        self.thread = threading.Thread(target=self.watch, name="unlock-recovery", daemon=True)
        self.thread.start()

    def command(self, *args, timeout=2):
        return subprocess.run(args, check=True, capture_output=True, text=True, timeout=timeout).stdout.strip()

    def should_restore(self, command=None):
        command = command or self.command
        # MRU is the user's selection, unlike the temporary password/fallback
        # engine. Per-window selection cannot be inferred from this setting.
        schema = "org.gnome.desktop.input-sources"
        if command("gsettings", "get", schema, "per-window") != "false":
            return False
        sources = ast.literal_eval(
            command("gsettings", "get", schema, "mru-sources").removeprefix("@a(ss) ")
        )
        if not sources or sources[0] != ("ibus", "phonon"):
            return False
        active = command(
            "gdbus", "call", "--session", "--dest", "org.gnome.ScreenSaver",
            "--object-path", "/org/gnome/ScreenSaver", "--method", "org.gnome.ScreenSaver.GetActive",
        )
        if active != "(false,)":
            return False
        # This is GNOME's hard-coded fallback after SetGlobalEngine fails.
        # Do not replace other engines or reactivate an already-working Phonon.
        return command("ibus", "engine") == "xkb:us::eng"

    def activate(self, command=None):
        command = command or self.command
        # `ibus engine NAME` additionally invokes setxkbmap, which can fail on
        # Wayland after successfully changing the engine. GNOME owns the layout;
        # call IBus directly so recovery observes the engine operation's result.
        address = command("ibus", "address")
        command(
            "gdbus", "call", "--address", address, "--dest", "org.freedesktop.IBus",
            "--object-path", "/org/freedesktop/IBus", "--method",
            "org.freedesktop.IBus.SetGlobalEngine", "phonon",
        )

    def restore_before_capture(self):
        """Repair a missed/late fallback before reserving the recording target.

        Bound the entire check, not each subprocess, so a broken desktop bus
        cannot stall evdev monitoring for several command timeouts in a row.
        """
        if not self.supported("auto") or self.stopping.is_set():
            return False
        deadline = time.monotonic() + 0.5

        def command(*args):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Input recovery deadline exceeded")
            return self.command(*args, timeout=remaining)

        if not self.activation_lock.acquire(timeout=0.05):
            # Another recovery may already be enabling Phonon. Ask begin() to
            # retry its reservation rather than choosing clipboard mid-switch.
            return True
        try:
            if not self.should_restore(command) or self.stopping.is_set():
                return False
            self.activate(command)
            print("Reactivated Phonon input before dictation", flush=True)
            return True
        except (OSError, ValueError, SyntaxError, subprocess.SubprocessError) as exc:
            print(f"Input recovery before dictation failed: {exc}", flush=True)
            raise OSError("Could not reactivate Phonon input; try dictation again") from exc
        finally:
            self.activation_lock.release()

    def recover(self):
        # Let GNOME finish password-context teardown before reactivating. A
        # bounded retry handles another cancelled request without a polling loop.
        for _ in range(3):
            if self.stopping.wait(0.75):
                return
            try:
                with self.activation_lock:
                    if not self.should_restore():
                        return
                    if self.stopping.is_set():
                        return
                    self.activate()
                    if self.command("ibus", "engine") == "phonon":
                        print("Restored Phonon input after unlock", flush=True)
                        return
            except (OSError, ValueError, SyntaxError, subprocess.SubprocessError):
                continue
        print("Could not restore Phonon input after unlock; select it from the input-source menu", flush=True)

    def watch(self):
        for line in self.process.stdout:
            if self.stopping.is_set():
                break
            if "org.gnome.ScreenSaver.ActiveChanged (false,)" in line:
                self.recover()

    def close(self):
        self.stopping.set()
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.thread is not None:
            self.thread.join(timeout=10)
        if self.process is not None:
            self.process.stdout.close()
