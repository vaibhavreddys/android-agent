# Case study: when wireless ADB switches itself off

If you drive real devices over Wi-Fi, this will happen to you. This is the
diagnosis and the fixes, measured on a real phone rather than guessed.

## Short version

**mDNS is not the problem.** The phone runs `mdnsd` and advertises
`_adb-tls-connect._tcp` correctly. The problem is that **AOSP turns wireless
debugging off the moment the Wi-Fi network drops**, and many phones drop the
network constantly because they band-steer between the 5 GHz and 2.4 GHz radios
of the same SSID.

## Root cause

The phone roams between two radios of the *same* SSID:

```
ASSOCIATED  bssid ..:5a  freq 5180 MHz   (5 GHz)
ASSOCIATED  bssid ..:58  freq 2447 MHz   (2.4 GHz)   <- band flip
ASSOCIATING bssid ..:5a  freq 5180 MHz               <- flipping back
DISCONNECTED                                         <- network lost
```

When the network is lost, `AdbService` shuts wireless debugging down entirely:

```
adbd:       persist.adb.tls_server.enable changed to 0
adbd:       ADB wifi device disconnected
AdbService: Released multicast lock      <- mDNS record withdrawn
AdbService: Broadcasting enable = false  <- Developer-options toggle flips OFF
```

Confirmed afterwards on-device:

```
settings get global adb_wifi_enabled   ->  0      (was 1 before the roam)
adb mdns services                      ->  (empty)
```

So: **roam → network lost → wireless debugging switched off → mDNS record
withdrawn → host cannot find the device.** The "Wireless debugging" toggle in
Developer options really does flip itself off.

Secondary effect: the host adb server caches the resolved mDNS endpoint, so even
after the record comes back on a *new* port, `adb devices` keeps showing the old,
dead transport and every command fails with `device not found`.

## Fixes, ranked

### A. Legacy ADB-over-TCP on a fixed port (most reliable)

The plain TCP listener on port 5555 is **not** touched by the `AdbService` logic
above - only the TLS server is. It survives the roam and does not depend on mDNS
at all.

```bash
adb tcpip 5555
adb connect <phone-ip>:5555
```

Caveat: the framework clears `service.adb.tcp.port` on reboot, and
`persist.adb.tcp.port` cannot be written without root (SELinux blocks the shell
uid). Re-arm after each reboot while USB is plugged in.

### B. Self-healing wireless debugging

The Developer-options toggle is mirrored into `settings global
adb_wifi_enabled`, and **`AdbService` observes that setting**. Writing it from
the shell makes the framework bring the TLS server back and re-register the
mDNS record:

```bash
adb shell settings put global adb_wifi_enabled 1
```

A *surviving* channel (USB, or the 5555 TCP port) can therefore switch wireless
debugging back on, and the host re-discovers the phone over mDNS on a new port.
Measured recovery: **3.6 s** from "wireless debugging dead" to "connected".

### C. Watchdog daemon

Every 15 s: check the wireless channel, try a cheap reconnect first (mDNS
endpoints / legacy TCP - no phone-side writes), and only fall back to a heal when
a real phone channel is actually up.

### D. Stop the roam at the source

Split the bands into different SSIDs, enable multicast enhancement on the mesh,
add a DHCP reservation so the IP never moves, and enable 802.11r/k/v fast roaming
if supported. Fixing the trigger beats every workaround above.

### E. Just use USB

Boring, instant, always works. Keep the cable in for UI work; the wireless
channel is for when you need to unplug.

## The churn bugs that make this flaky

If you build a watchdog, these are the ways it will fight you:

1. **`adb tcpip` bounces wireless debugging.** Every restart of adbd stops the
   TLS wireless server and *rotates its port*. A watchdog that re-arms TCP on
   every cycle bounces adbd every cycle. Probe port 5555 first; only arm when
   the listener is genuinely dead.
2. **Healing through an emulator.** If your "is USB up?" check counts
   `emulator-*`, the watchdog writes settings to the emulator instead of the
   phone. Exclude emulators from every channel/heal decision; use them only as
   the last-resort device pick.
3. **Cleanup dropping the LIVE transport.** Disconnecting every name-based mDNS
   transport each cycle - including the healthy one - guarantees a heal loop.
   Drop only offline transports and true duplicates.
4. **Unfiltered mDNS endpoints.** `adb mdns services` lists every adb device on
   the LAN. Filter to your service name or you will reconnect to the wrong
   device.
5. **PID-file races** leaving two daemons running. Fall back to `pgrep` when the
   file is lost.

## What this means for the harness

`android_agent.py` deliberately does **not** implement the healing watcher. It
handles the *other* half of the problem:

- **Deterministic transport selection.** USB → TCP → wireless mDNS, instead of
  uiautomator2's "more than one device/emulator" failure.
- **Correct `adb devices` parsing.** A duplicate mDNS instance serialises as
  `adb-xxx (2)._adb-tls-connect._tcp` - it contains a space, which breaks naive
  two-column parsing. The state token has to be stripped from the end.
- **Never hard-coding a serial.** The mDNS name is a hostname and the port behind
  it rotates on every heal. Pin `ip:port` when it matters.

The lesson generalises: put device *reachability* in an operational script (or
the OS), and put device *comprehension* in the harness. Mixing them produces a
tool that is both flaky and hard to reason about.
