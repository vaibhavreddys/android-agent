#!/usr/bin/env python3
"""
live_smoke.py - exercise every command against a REAL device.

Not a unit test: it needs adb, a phone (or emulator) and a target app that is
safe to poke at. It is deliberately named without a `test_` prefix so pytest and
CI never try to run it.

    /opt/miniconda3/bin/python3 tests/live_smoke.py
    python3 tests/live_smoke.py --package com.android.settings
    python3 tests/live_smoke.py --serial 192.168.1.7:45215

What it proves, in order: reads (state/find/dump/screenshot/logcat/shell), every
action (tap by ref, id, label and coordinate, long-press, type, all keys, all
swipes, edge-back, wait), the multi-step `run`, the pin/allow-handoff contract,
and the documented error paths.

The default target is Settings because it is on every device, has a search field
(so `type` is covered) and hands off to another package (so `--allow` is
covered). Every action is followed by a recovery (`back` / relaunch) so the
phone is left at the home screen.
"""

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import android_agent as aa  # noqa: E402

RESULTS = []


def check(name, fn):
    start = time.time()
    try:
        detail = fn()
        RESULTS.append((name, "PASS", detail or "", time.time() - start))
        print(f"  PASS  {name}")
        return True
    except Exception as e:  # noqa: BLE001 - a smoke test reports, never crashes
        message = str(e).replace("\n", " ")[:240]
        RESULTS.append((name, "FAIL", f"{type(e).__name__}: {message}", time.time() - start))
        print(f"  FAIL  {name}\n        {type(e).__name__}: {message}")
        return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--package", default="com.android.settings")
    parser.add_argument(
        "--anchor",
        default="Battery",
        help="A row label used to verify taps/navigation (default: Battery in Settings)",
    )
    parser.add_argument("--serial", default="")
    args = parser.parse_args()

    ctx_overrides = {
        "target_package": args.package,
        "serial": args.serial,
        "screenshot_path": "",
        "allowed_packages": [],
    }

    print("\nconnecting...")
    d, ctx = aa.open_session(ctx_overrides)
    aa.ensure_device_ready(d)
    state = aa.build_state(d, ctx)
    pkg = state.get("focus", {}).get("package")
    print(f"device ready | focus: {pkg} | serial: {ctx.get('serial')}\n")

    call = lambda cmd, *a: aa.dispatch(d, ctx, cmd, list(a))  # noqa: E731

    def launch():
        call("launch", args.package)
        st = aa.build_state(d, ctx)
        assert st["focus"]["package"] == args.package, st["focus"]
        return st["focus"]["activity"]

    def current_state(**kw):
        for k, v in kw.items():
            ctx[k] = v
        return aa.build_state(d, ctx)

    def ensure_home():
        """Launch, then scroll back to the top of the list.

        `launch` only brings the existing activity forward, so a leading
        swipe or long-press leaves the list scrolled and the anchor row
        off-screen. Without this, a tap-by-label test fails with
        "ref_not_found" on a device that is behaving perfectly.
        """
        launch()
        st = current_state()
        for _ in range(4):
            if any(e.get("label") == args.anchor for e in st["interactive_elements"]):
                return st
            call("swipe", "down")
            st = current_state()
        raise AssertionError(
            f"anchor {args.anchor!r} not found on {args.package} "
            f"(pass --anchor with a row label from this screen)"
        )

    # ------------------------------------------------------------------ reads
    print("reads")

    def t_devices():
        out = aa.cmd_devices(ctx)
        assert out["devices"], "no adb transports visible"
        return f"{len(out['devices'])} transport(s), auto={out['auto_selected']}"

    def t_state():
        st = current_state(target_package=None, allowed_packages=[])
        assert st["status"] == "ok", st["status"]
        assert st["visible_texts"], "no visible texts"
        return f"{len(st['interactive_elements'])} elements, {len(st['visible_texts'])} texts"

    def t_launch():
        return launch()

    def t_find():
        ensure_home()
        out = call("find", args.anchor)
        assert out["count"] > 0, out
        return f"{out['count']} match(es)"

    def t_bounds():
        st = current_state(include_bounds=True)
        assert all("bounds" in e for e in st["interactive_elements"]), "bounds missing"
        current_state(include_bounds=False)
        return "bounds present"

    def t_dump():
        out = call("dump", "/tmp/live_smoke_ui.xml")
        assert os.path.getsize(out["path"]) > 5000, out
        return f"{out['bytes']} bytes"

    def t_screenshot():
        out = call("screenshot", "/tmp/live_smoke.png")
        assert os.path.getsize(out["path"]) > 10000, out
        return f"{out['bytes']} bytes"

    def t_logcat():
        out = call("logcat", "40")
        assert "output" in out, out
        return f"{len(out['output'])} chars"

    def t_shell():
        out = call("shell", "getprop ro.product.model")
        assert out["output"].strip(), out
        return out["output"].strip()

    # ----------------------------------------------------------------- actions
    print("\nactions")

    def t_tap_ref():
        st = current_state()
        el = next(e for e in st["interactive_elements"] if e.get("clickable"))
        call("tap", el["ref"])
        return f"{el['ref']} {el.get('label')!r}"

    def t_tap_id():
        call("key", "back")
        st = current_state()
        el = next(
            (e for e in st["interactive_elements"]
             if e.get("id") and e["id"].startswith("com.android.settings:id/")
             and e.get("clickable")),
            None,
        )
        if el is None:
            return "SKIP (no clickable app resource-id on this screen)"
        call("tap", el["id"])
        return el["id"]

    def t_tap_label():
        ensure_home()
        call("tap", args.anchor)
        st = current_state()
        assert (
            args.anchor in " ".join(st["visible_texts"]) or st["status"] == "ok"
        ), st["status"]
        call("key", "back")
        return args.anchor

    def t_tap_coords():
        ensure_home()
        st = current_state()
        el = next(e for e in st["interactive_elements"] if e.get("label") == args.anchor)
        call("tap", str(el["tap_center"][0]), str(el["tap_center"][1]))
        call("key", "back")
        return f"{el['tap_center']}"

    def t_long_press():
        ensure_home()
        st = current_state()
        el = next(e for e in st["interactive_elements"] if e.get("label") == args.anchor)
        call("long-press", el["ref"])
        call("key", "back")
        return f"long-pressed {el['ref']}"

    def t_type():
        launch()
        call("tap", "Search settings")
        # Settings hands off to a different package here; without --allow the
        # harness must still SHOW the new screen while flagging the mismatch.
        foreign = current_state()
        assert foreign["status"] == "target_app_not_focused", foreign["status"]
        assert foreign["interactive_elements"], "foreign screen returned no elements"

        allowed = current_state(allowed_packages=["com.android.settings.intelligence"])
        assert allowed["status"] == "ok", allowed["status"]
        el = next(e for e in allowed["interactive_elements"] if e.get("editable"))
        call("type", el["ref"], "wifi")
        typed = current_state()
        edit = next(e for e in typed["interactive_elements"] if e.get("editable"))
        assert edit.get("value") == "wifi", edit
        call("key", "back")
        current_state(allowed_packages=[])
        return f"typed into {el.get('id')}"

    def t_keys():
        launch()
        for key in ("home", "recents", "back", "enter", "delete"):
            call("key", key)
        call("key", "KEYCODE_BACK")
        launch()
        return "home, recents, back, enter, delete, KEYCODE_BACK"

    def t_swipe_dirs():
        ensure_home()
        for direction in ("up", "down"):
            out = call("swipe", direction)
            assert out["status"] == "ok", (direction, out.get("status"))

        # A horizontal drag on a gesture-nav device is read as a back gesture
        # and leaves the app. The contract then is: the swipe reports the new
        # reality (target_app_not_focused) and STILL returns usable elements
        # from whatever is in the foreground - never a blind empty list.
        for direction in ("left", "right"):
            ensure_home()
            out = call("swipe", direction)
            assert out["status"] in ("ok", "target_app_not_focused"), out.get("status")
            assert out["interactive_elements"], "swipe left a blind agent"

        ensure_home()
        return "up, down, left, right"

    def t_swipe_coords():
        launch()
        out = call("swipe", "540", "1800", "540", "700", "300")
        assert out["status"] == "ok", out.get("status")
        return "540,1800 -> 540,700"

    def t_edge_back():
        ensure_home()
        # edge-back from the app's root legitimately exits to the launcher, so
        # navigate one level in first: predictive back must return to Settings,
        # not home.
        call("tap", args.anchor)
        out = call("edge-back", "left")
        assert out["status"] == "ok", out.get("status")
        launch()
        return "left edge from a sub-screen"

    def t_wait_found():
        ensure_home()
        out = call("wait", args.anchor, "5")
        assert out["found"] is True, out
        return f"found {args.anchor!r}"

    def t_wait_timeout():
        out = call("wait", "zzz-does-not-exist", "2")
        assert out["found"] is False, out
        return "timed out as expected"

    # -------------------------------------------------------------------- flow
    print("\nflow + contracts")

    def t_run_flow():
        ensure_home()
        flow = [
            {"cmd": "launch", "args": [args.package]},
            {"swipe": "down"},
            {"expect": args.anchor, "timeout": 10},
            {"find": args.anchor},
            {"cmd": "shell", "args": ["getprop ro.product.model"]},
        ]
        out = call("run", aa.json.dumps(flow))
        assert out["ok"] is True, out.get("stopped_at")
        assert len(out["steps"]) == 5, out
        return "5 steps, one connection"

    def t_pin_contract():
        launch()
        try:
            ctx["target_package"] = "com.android.does.not.exist"
            st = current_state()
            assert st["status"] == "target_app_not_focused", st["status"]
            assert st["interactive_elements"], "pinned mismatch returned no elements"
            return "mismatch is readable and flagged"
        finally:
            ctx["target_package"] = args.package

    def t_err_bad_selector():
        launch()
        try:
            call("tap", "no-such-element-xyz")
        except aa.AgentError as e:
            assert e.payload["error"] == "ref_not_found", e.payload
            return "ref_not_found"
        raise AssertionError("bad selector did not raise")

    def t_err_unknown_command():
        try:
            aa.dispatch(d, ctx, "not-a-command", [])
        except aa.AgentError as e:
            assert e.payload["error"] == "unknown_command", e.payload
            return "unknown_command"
        raise AssertionError("unknown command did not raise")

    def t_version():
        out = aa.dispatch(None, ctx, "version", [])
        assert out["version"], out
        return out["version"]

    checks = [
        ("devices", t_devices),
        ("state", t_state),
        ("launch", t_launch),
        ("find", t_find),
        ("state --bounds", t_bounds),
        ("dump", t_dump),
        ("screenshot", t_screenshot),
        ("logcat", t_logcat),
        ("shell", t_shell),
        ("tap <ref>", t_tap_ref),
        ("tap <resource-id>", t_tap_id),
        ("tap <label>", t_tap_label),
        ("tap <x> <y>", t_tap_coords),
        ("long-press", t_long_press),
        ("type (+ hand-off contract)", t_type),
        ("key (aliases + KEYCODE_)", t_keys),
        ("swipe <dir>", t_swipe_dirs),
        ("swipe <x1 y1 x2 y2>", t_swipe_coords),
        ("edge-back", t_edge_back),
        ("wait (found)", t_wait_found),
        ("wait (timeout)", t_wait_timeout),
        ("run <flow>", t_run_flow),
        ("pin/allow contract", t_pin_contract),
        ("error: bad selector", t_err_bad_selector),
        ("error: unknown command", t_err_unknown_command),
        ("version", t_version),
    ]

    for name, fn in checks:
        check(name, fn)

    # leave the phone on the home screen
    try:
        ctx["target_package"] = None
        call("key", "home")
    except Exception:
        pass

    passed = sum(1 for r in RESULTS if r[1] == "PASS")
    failed = [r for r in RESULTS if r[1] != "PASS"]
    skipped = [r for r in RESULTS if "SKIP" in r[2]]
    total_time = sum(r[3] for r in RESULTS)

    print("\n" + "-" * 62)
    print(f"{passed}/{len(RESULTS)} passed   "
          f"{len(failed)} failed   {len(skipped)} skipped   "
          f"{total_time:.1f}s total")
    for name, status, detail, _ in failed:
        print(f"  FAIL {name}: {detail}")
    print("-" * 62)

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
