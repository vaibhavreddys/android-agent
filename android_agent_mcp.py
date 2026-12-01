#!/usr/bin/env python3
"""
android_agent_mcp.py - expose android_agent as Model Context Protocol tools.

This is a thin adapter: every tool delegates to android_agent.dispatch(), so the
CLI and the MCP surface cannot drift. The only thing it adds is a *persistent*
device session - the CLI pays connect + dump on every process, while an MCP
client keeps one server process alive and reuses the connection.

Run it (stdio transport, the MCP default):

    pip install "android-agent[mcp]"
    android-agent-mcp

Register with a client, e.g. Claude Code:

    claude mcp add android -- android-agent-mcp

or in a JSON config:

    {
      "mcpServers": {
        "android": { "command": "android-agent-mcp", "args": [] }
      }
    }

Tools are deliberately small and closed-loop: every action returns the new UI
state so the model can verify the effect instead of assuming success.
"""

import json
import os
import sys
import time

try:
    # MCP SDK 1.x
    from mcp.server.fastmcp import FastMCP as _MCPServer
except ImportError:
    try:
        # MCP SDK 2.x renamed FastMCP -> MCPServer; the surface is the same.
        from mcp.server.mcpserver import MCPServer as _MCPServer
    except ImportError:
        sys.stderr.write(
            "android-agent-mcp needs the MCP SDK.\n"
            "  pip install \"android-agent[mcp]\"\n"
        )
        raise SystemExit(1)

import android_agent as aa


SERVER_NAME = "android-agent"
SERVER_INSTRUCTIONS = """
Drive a real Android device (emulator or USB/wireless adb) through uiautomator2.

Work loop:
  1. get_state()            - read focus, visible_texts and interactive_elements
  2. act by ref (e1..eN),   resource-id, or exact label
  3. the action returns the NEW state - verify before the next step

Refs expire after any action; re-read state instead of reusing stale refs.
Prefer a resource-id (a Compose testTag) over a ref when one is present.
Every tool returns a dict; {"error": ...} means the action did not happen.
Use run_flow() for multi-step sequences: it uses one connection instead of one
process per step, which is the difference between ~1 s and ~6 s per step.
""".strip()

mcp = _MCPServer(SERVER_NAME, instructions=SERVER_INSTRUCTIONS)

# Session is created lazily on first tool call and reused afterwards.
_session = {"d": None, "ctx": None, "checked_at": 0.0}
READY_TTL_SECONDS = 60.0


def _ensure():
    if _session["d"] is None:
        d, ctx = aa.open_session({
            "target_package": (os.getenv("ANDROID_AGENT_APP_PACKAGE") or "").strip() or None,
            "allowed_packages": [
                p.strip()
                for p in os.getenv("ANDROID_AGENT_ALLOWED_PACKAGES", "").split(",")
                if p.strip()
            ],
            "screenshot_path": "",          # state is screenshot-free by default here
            "serial": os.getenv("ANDROID_AGENT_SERIAL", ""),
        })
        _session["d"] = d
        _session["ctx"] = ctx
        _session["checked_at"] = 0.0

    # A long-lived session can outlive the screen, so re-check readiness, but
    # not on every single call (this costs a dumpsys round trip).
    if time.time() - _session["checked_at"] > READY_TTL_SECONDS:
        try:
            aa.ensure_device_ready(_session["d"])
            _session["checked_at"] = time.time()
        except aa.AgentError:
            raise  # locked device: surface it, the model must handle it

    return _session["d"], _session["ctx"]


def _reset():
    _session["d"] = None
    _session["ctx"] = None
    _session["checked_at"] = 0.0


def _call(cmd, args=None):
    try:
        d, ctx = _ensure()
        return aa.dispatch(d, ctx, cmd, args or [])
    except aa.AgentError as e:
        if e.payload.get("error") in ("device_connection_failed", "dump_hierarchy_failed"):
            _reset()
        return {"ok": False, **e.payload}
    except Exception as e:  # never kill the server because one call failed
        _reset()
        return {"ok": False, "error": "unexpected_error", "details": str(e)}


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------
@mcp.tool()
def get_state(include_bounds: bool = False, screenshot_path: str = "") -> dict:
    """Current UI state: focused app, visible_texts, interactive_elements.

    Each element carries a ref (e1..eN), optional resource-id, label, type and
    tap_center. Refs are valid only until the next action.
    Set include_bounds=True for raw pixel rects; screenshot_path to also save a
    PNG (e.g. /tmp/screen.png).
    """
    try:
        d, ctx = _ensure()
    except aa.AgentError as e:
        return {"ok": False, **e.payload}

    ctx["include_bounds"] = include_bounds
    ctx["screenshot_path"] = screenshot_path
    result = _call("state")
    ctx["screenshot_path"] = ""
    return result


@mcp.tool()
def find_elements(query: str) -> dict:
    """List elements whose label, resource-id or class contains `query`.

    Read-only: use it when you know the text but not the ref.
    """
    return _call("find", [query])


@mcp.tool()
def list_devices() -> dict:
    """List adb transports currently visible, with the one that would be picked."""
    return aa.cmd_devices(_session["ctx"] or {})


@mcp.tool()
def wait_for_text(text: str, timeout_seconds: float = 10.0) -> dict:
    """Block until `text` appears on screen. Returns {"found": bool}."""
    return _call("wait", [text, str(timeout_seconds)])


# ---------------------------------------------------------------------------
# Act
# ---------------------------------------------------------------------------
@mcp.tool()
def launch_app(package: str = "") -> dict:
    """Launch an app by package name and return the resulting state.

    Empty package reuses the target set by --app / ANDROID_AGENT_APP_PACKAGE.
    """
    return _call("launch", [package] if package else [])


@mcp.tool()
def tap(selector: str) -> dict:
    """Tap an element by ref (e3), resource-id, or exact visible label."""
    return _call("tap", [selector])


@mcp.tool()
def tap_at(x: int, y: int) -> dict:
    """Tap raw pixel coordinates (use only when no selector resolves)."""
    return _call("tap", [str(x), str(y)])


@mcp.tool()
def long_press(selector: str) -> dict:
    """Long-press (1s) an element by ref, resource-id, or exact label."""
    return _call("long-press", [selector])


@mcp.tool()
def type_text(selector: str, text: str) -> dict:
    """Focus an editable element, clear it, and type `text`.

    Verifies the write where possible and falls back to the focused field when
    the tagged node is a wrapper rather than the real input.
    """
    return _call("type", [selector, text])


@mcp.tool()
def press_key(key: str) -> dict:
    """Press a key: back, home, recents, enter, delete, power, volumeup,
    volumedown, or a raw KEYCODE_* value."""
    return _call("key", [key])


@mcp.tool()
def swipe(direction: str, selector: str = "") -> dict:
    """Swipe up/down/left/right - on the whole screen, or inside an element."""
    return _call("swipe", [direction, selector] if selector else [direction])


@mcp.tool()
def swipe_coords(x1: int, y1: int, x2: int, y2: int, duration_ms: int = 400) -> dict:
    """Swipe between two explicit points."""
    return _call("swipe", [str(x1), str(y1), str(x2), str(y2), str(duration_ms)])


@mcp.tool()
def edge_back(side: str = "left") -> dict:
    """Commit the system predictive-back gesture by dragging from the screen edge.

    Use this instead of press_key("back") when the app relies on
    OnBackInvokedCallback / gesture navigation.
    """
    return _call("edge-back", [side])


@mcp.tool()
def run_flow(steps: list) -> dict:
    """Run several steps in ONE device connection.

    Each step: {"cmd": "tap", "args": ["e3"]} or a shorthand {"tap": "e3"}.
    Optional per step: "expect" (text awaited after the step runs), "timeout",
    "note", "continue_on_error". Returns per-step ok flags plus the final state.

    Prefer this over many separate tool calls: it avoids a connect per step.
    """
    return _call("run", [json.dumps(steps)])


# ---------------------------------------------------------------------------
# Diagnostics / raw escape hatches
# ---------------------------------------------------------------------------
@mcp.tool()
def shell(command: str) -> dict:
    """Raw `adb shell` passthrough. Output is truncated to ~12 KB."""
    return _call("shell", [command])


@mcp.tool()
def logcat(lines: int = 200, filter_regex: str = "") -> dict:
    """Tail on-device logcat (last N lines, optional regex filter)."""
    args = [str(lines)]
    if filter_regex:
        args.append(filter_regex)
    return _call("logcat", args)


@mcp.tool()
def screenshot(path: str = "") -> dict:
    """Save a PNG of the screen; returns its path and size."""
    return _call("screenshot", [path] if path else [])


@mcp.tool()
def dump_ui(path: str = "") -> dict:
    """Write the RAW uiautomator XML to a file. Large: grep it, do not print it."""
    return _call("dump", [path] if path else [])


@mcp.tool()
def set_target_app(package: str, allowed_packages: list[str] | None = None) -> dict:
    """Pin subsequent state reads and actions to one app package.

    `allowed_packages` lists extra packages that count as part of that app -
    Android hands off between packages constantly (Settings -> Settings
    Intelligence for search, share sheets, permission prompts, WebViews).
    """
    try:
        _ensure()
    except aa.AgentError as e:
        return {"ok": False, **e.payload}
    _session["ctx"]["target_package"] = package
    _session["ctx"]["allowed_packages"] = list(allowed_packages or [])
    return {
        "target_package": package,
        "allowed_packages": _session["ctx"]["allowed_packages"],
    }


@mcp.tool()
def reconnect() -> dict:
    """Drop and re-establish the device session (use after a Wi-Fi/adb drop)."""
    _reset()
    try:
        d, ctx = _ensure()
        return {"ok": True, "serial": ctx.get("serial"), "state": aa.build_state(d, ctx)}
    except aa.AgentError as e:
        return {"ok": False, **e.payload}


def main():
    mcp.run()


if __name__ == "__main__":
    main()
