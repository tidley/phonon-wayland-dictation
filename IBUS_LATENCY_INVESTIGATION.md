# Keyboard latency and IBus CPU investigation — 2026-11-29

## Outcome

The observed system-wide keyboard delay was associated with **IBus 1.5.33
leaking D-Bus match rules**, not a busy Phonon key handler. The daemon had
258,632 rules and spent most of a logical CPU filtering messages against them.
Two narrowly backported upstream lifecycle fixes prevented both leaks in
same-version private-bus tests. The patched daemon is active for the current
login session; the declarative NixOS module is ready for normal system rebuild.

The user confirmed that typing became responsive and Right Ctrl dictation
continued working after the patched-daemon activation.

## Environment and preservation

ThinkPad P14s Gen 4 AMD / Ryzen 7 PRO 7840U; NixOS 26.05, GNOME Shell 50.6,
Wayland, IBus 1.5.33; uptime approximately 5 days 14 hours at baseline.
Existing unrelated Git changes in both checkouts were retained. No reboot,
global dependency update, kernel tracing-policy change, scheduled restart,
or Nostr VPN shutdown was used. Privileged tracing and both one-time daemon
restarts were approved by the user.

Diagnostics captured syscall counts, instruction-address samples, stack
function names without arguments/locals, and subscription metadata. No
keyboard values, clipboard contents, or transcription text were recorded.

## Baseline and one-variable isolation

| State | IBus PID | Instantaneous CPU | Ping median / p95 / maximum (ms) |
| --- | ---: | --- | --- |
| Original, Phonon active | 33579 | 98–100%, main thread | Not sampled in this state |
| Original, UK engine, dictation service running | 33579 | 98.9–99.9% | 85.685 / 344.143 / 447.162 |
| Original, UK engine, dictation service stopped | 33579 | 98.9–99.9% | 82.817 / 314.767 / 425.044 |
| Fresh original daemon, Phonon active | 4065006 | 0–1% | 0.175 / 0.250 / 1.782 |
| Backported daemon, Phonon active | 4135122 | 0–1.5% during typing checks | 0.175 / 0.248 / 0.923 |

Each Ping sample consists of 20 synchronous requests on one private IBus
connection using a fixed diagnostic string. These measure daemon round-trip
responsiveness, **not physical key-to-display latency**. CPU was sampled using
`top`, including per-thread sampling before intervention. No physical keys were
injected into applications. The user reported delays across applications,
specifically including the file manager, before the fix and responsive typing
in the applications checked afterward. There is no instrumented per-application
key-to-frame timing dataset.

Selecting `xkb:gb::eng` did not reduce the old daemon's CPU use; the selected
engine was checked before and after that isolation sample. Stopping the Phonon
service removed the evdev client/server processes but left the IBus-activated
Rust helper, which belongs to the IBus service. The helper was idle. Restarting
the dictation service also did not clear the daemon's accumulated rule state.
After the first daemon restart, GNOME returned to Phonon, so the fresh-daemon
row is explicitly a **Phonon-active** observation rather than a claimed
standard-engine-only sample.

The original daemon had accumulated about 23.5 CPU-hours. Its Rust helper and
dictation client were effectively idle during the baseline samples. Memory and
I/O pressure did not explain the main-thread-only saturation. Recent journals
contained no IBus error explaining the load; GNOME had some window/surface
warnings, but these were not shown to cause the rule leak.

## Hot path and accumulated state

A five-second main-thread `strace -c` recorded only 233 syscalls, totalling
about 0.000939 seconds of syscall time (107 `ppoll`, 80 `futex`, 36 `write`,
7 `read`, and three other calls). This is inconsistent with a syscall storm.

Five-second user-space `perf` sampling (535 samples, frame-pointer call chains;
no raw stack dumps) found:

* 75.28%: `bus_match_rule_match`
* 5.98%: `bus_dbus_impl_dispatch_message_by_rule_idle_cb`
* 3.65%: string comparison during match-rule add/remove
* 3.55%: `g_list_last` during rule insertion
* 3.18%: `bus_match_rule_is_equal`

A separate GDB stack snapshot confirmed:

```
bus_match_rule_match
bus_match_rule_get_recipients
bus_dbus_impl_dispatch_message_by_rule_idle_cb
g_idle_dispatch
g_main_context_dispatch_unlocked
g_main_loop_run
```

A bounded structural inspection visited 188,110 rules before its four-second
limit: 37,521 had no recipients; nearly all referred to input-context signals
or property changes. A final exact list-length check before restart counted
**258,632 rules**. Thus the bounded inspection was a sample, not a full count.

The largest sampled recipient held **150,010 rule memberships**. IBus
connection metadata and Unix peer credentials identified it as `:1.30`,
PID 2353050, the **Nostr VPN 4.1.23 GTK application**. The other two inspected
connections were Nautilus and Terminator. Header-only monitoring confirmed
AddMatch/RemoveMatch traffic from that Nostr VPN connection. This identifies
the dominant observed context-churn contributor; it does not establish a
separate Nostr VPN bug. Normal GTK subscription removal should not leak.

After the patched daemon was activated, a full structural inspection found
**175 rules, zero without recipients**, with the same desktop workload still
running. Multi-day stability has not yet been measured.

## Root causes and upstream fixes

1. **Sender normalization mismatch.** `AddMatch` rewrites the well-known sender
   `org.freedesktop.IBus` to `:1.0`; `RemoveMatch` in 1.5.33 does not. Equivalent
   removal requests fail to match, so subscriptions accumulate even while
   clients remain connected. Upstream fix:
   [`a67d95beced69a4728c878d6ae6103029a53e700`, PR #2926](https://github.com/ibus/ibus/pull/2926).
2. **Empty rules survive disconnect.** The callback removing a disconnected
   connection's final recipient returns before checking whether its rule is
   empty. The empty rule remains in the daemon's globally scanned list.
   Upstream fix:
   [`6d3332d3e8edeff081e6e7e27059d114002eefd2`, issue #2948](https://github.com/ibus/ibus/issues/2948).

Both fixes were independently reproduced with the installed original version
and eliminated by a build of the same version with just these backports added
to the existing Nixpkgs patch set:

| Private-bus test | Original | Backported |
| --- | ---: | ---: |
| Initial rule count | 0 | 0 |
| After 200 unique AddMatch/RemoveMatch pairs | 200 | 0 |
| After 30 additional disconnect-only clients | 230 | 0 |

The pre-restart CPU profile, excessive table, deterministic reproducer,
isolation results, and restored desktop responsiveness support leaked rule
filtering as the root cause of this incident. Extended uptime magnifies the
leak; there is no evidence of a timed restart requirement. Phonon's native
engine adds an input-method hop, but disabling it did not resolve the observed
problem and re-enabling it on a fresh/fixed daemon did not reproduce the load.
The earlier source-switch/unlock problem is a distinct observation; these
measurements do not prove that its separate recovery logic is unnecessary.

## Implemented configuration and tests

In `~/nixos-config`:

* `configuration.nix` imports `modules/ibus-match-rules`.
* That module patches only the IBus daemon/plugin bundle, preserving configured
  engines and avoiding a global `pkgs.ibus` override/reverse-dependency rebuild.
* Local patches record the exact upstream commit IDs.
* The build runs the upstream two-client disconnect test, adapted to the
  1.5.33 test harness, plus the existing headless match-rule tests.
* `modules/ibus-match-rules/regression.py` contains the private-bus A/B test.
  It needs no root access or desktop input-source changes.

Validation passed: package build/headless C tests, both A/B test modes, the
Phonon Nix-packaged native-engine integration test (IPC, deduplication, focus
invalidation, Compose/dead keys/Unicode, ordered commits), and all 97 Python
tests. The integration harness emitted an existing GI object-floating warning
but completed its assertions successfully.

The user approved activating only the tested bundle for this login session,
since unrelated home/package edits were pending in the system checkout.
The runtime service override and temporary GC root are described in
`~/nixos-config/modules/ibus-match-rules/README.md`. A normal NixOS rebuild is
still required to make the declarative fix effective across future logins and
reboots; the current login's override does not provide that persistence.

Final manual checks: user confirmed responsive typing and functioning Right
Ctrl-only native dictation. Remaining verification is a multi-day soak and a
normal declarative system-generation activation, not another periodic restart.
