#!/usr/bin/env python3
"""
android_agent.py - state-aware Android UI reader/actor for agentic loops.

Design goal: every call returns the *new* UI state as compact JSON, so a coding
agent can act, verify, and act again without ever reading a raw uiautomator
dump (which is a single 14-34 KB line and blows up the context window).

Usage examples:
  android-agent devices
  android-agent state
  android-agent --app com.example.app launch
  android-agent tap e3
  android-agent type e5 "hello world"
  android-agent swipe down
  android-agent wait "Welcome" 10
  android-agent shell "pm list packages | grep example"
  android-agent --bounds state
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET


USAGE = """
android-agent - state-aware Android UI reader/actor for coding agents

Usage:
  android-agent [flags] <command> [args]

Commands:
  state                   Print JSON state (focus, visible_texts, interactive_elements).
                          Screenshot saved alongside unless --no-screenshot.
  devices                 List the visible adb transports (usb / tcp / wireless-mdns).
  launch [PACKAGE]        Start app (default: --app / ANDROID_AGENT_APP_PACKAGE).
  tap <selector|x y>      Tap an element, or a raw pixel coordinate pair.
  long-press <selector>   Long-press an element (1s).
  type <selector> <text>  Click/edit an element, clear where possible, set text.
  key <keycode|alias>     Press a key. Aliases: back home recents enter delete power
                          volumeup volumedown. Raw KEYCODE_* also accepted.
  back, home, recents     Shorthands for the common navigation keys.
  swipe <dir> [selector]  Swipe up|down|left|right on screen or inside an element,
                          or swipe x1 y1 x2 y2 [duration_ms].
  edge-back [side]        Drag from the screen edge (default left) to commit the
                          system predictive back gesture.
  wait <text> [timeout]   Wait until exact text appears (default 10s).
  find <query>            List matching elements without tapping (substring match
                          on label, resource-id and class).
  screenshot [path]       Capture the screen only.
  dump [path]             Write the RAW uiautomator XML to a file. Large: grep it,
                          do not print it.
  logcat [lines] [regex]  Tail logcat on-device (default 200 lines, optional filter).
  shell <cmd...>          Raw `adb shell` passthrough (escape hatch).
  run <file|json|->       Execute a JSON list of steps in ONE connection.
  help                    Show this help.

Flags (before the command):
  --app PACKAGE           Target a specific app package.
  --allow PACKAGE         Also accept this package as "the app" (repeatable).
                          Android hands off between packages all the time:
                          Settings -> Settings Intelligence for search, share
                          sheets, permission prompts, in-app WebViews. Without
                          --allow those hand-offs read as 'target_app_not_focused'.
  --serial SERIAL         Pin a specific adb transport. Also settable with
                          ANDROID_AGENT_SERIAL or ANDROID_SERIAL.
  --bounds                Include raw bounds in output. Default strips them.
  --screenshot PATH       Screenshot output path.
  --no-screenshot         Skip the screenshot entirely (faster `state`).
  --compact               Single-line JSON (fewer tokens, no human formatting).
  --verbose               With `run`: include the full state after every step.

Selector (tap / long-press / type / swipe / find) resolves in this order:
  1. an ephemeral ref (e1..eN) from the latest 'state' output;
  2. a stable resource-id, e.g. a Compose testTag exposed via
     `Modifier.testTag("x").semantics { testTagsAsResourceId = true }`;
  3. an exact visible label (text or content-desc).
Prefer (2) over (1) when a testTag exists - ids survive layout changes,
refs do not.

Environment:
  ANDROID_AGENT_APP_PACKAGE   default app package
  ANDROID_AGENT_ALLOWED_PACKAGES  comma-separated extra packages accepted as
                              "the app" (same as repeated --allow)
  ANDROID_AGENT_SCREENSHOT    default screenshot path
  ANDROID_AGENT_STATE_DIR     where state/dump artifacts land
  ANDROID_AGENT_UNLOCK_PIN    PIN used to unlock a secured device
  ANDROID_AGENT_SETTLE_SECONDS  post-action settle time (default 0.4)
  ANDROID_AGENT_SERIAL        default adb serial to talk to
  ANDROID_AGENT_TESTID_REGEX  pattern used to recognise a testTag-ish label
  ADB                         path to the adb binary
  ANDROID_HOME / ANDROID_SDK_ROOT  used to locate adb when ADB is unset

Notes:
  Refs (e1..eN) come from the latest 'state' output and expire after any action.
  Every action prints the NEW state so the agent can verify the effect immediately.
""".strip()

VERSION = "0.1.0"

SYSTEM_DIALOGS = {
    "android",
    "com.android.permissioncontroller",
    "com.google.android.permissioncontroller",
}

# A Compose testTag often looks like "tab_home" / "submit_button". These are
# heuristics, not rules - override with ANDROID_AGENT_TESTID_REGEX if your app
# uses a different convention.
TESTID_RE = re.compile(
    os.getenv("ANDROID_AGENT_TESTID_REGEX", r"^[a-z0-9]+(_[a-z0-9]+)+$")
)
TESTID_LABEL_PREFIXES = ("tab_",)
TESTID_LABEL_SUFFIXES = ("_button", "_input")

# Numeric-only texts like "4.5" are usually ratings/latency chips rather than
# labels an agent needs; they add noise to visible_texts. Kept as a named
# constant so the behaviour is obvious and easy to change.
DECIMAL_TEXT_RE = re.compile(r"^\d+\.\d$")

# Android editors are not all called EditText: AutoCompleteTextView backs most
# search fields, TextInputEditText backs Material text fields, and OEMs subclass
# freely. Missing them means an agent cannot tell which node accepts typing.
EDITABLE_CLASSES = {
    "EditText",
    "TextInputEditText",
    "AppCompatEditText",
    "AutoCompleteTextView",
    "MultiAutoCompleteTextView",
    "GuidedActionEditText",
    "RecipientEditTextView",
}


def _is_editable_class(cls):
    cls = cls or ""
    return cls in EDITABLE_CLASSES or cls.endswith("EditText")


KEY_ALIASES = {
    "back": "KEYCODE_BACK",
    "home": "KEYCODE_HOME",
    "recents": "KEYCODE_APP_SWITCH",
    "app_switch": "KEYCODE_APP_SWITCH",
    "enter": "KEYCODE_ENTER",
    "delete": "KEYCODE_DEL",
    "del": "KEYCODE_DEL",
    "menu": "KEYCODE_MENU",
    "power": "KEYCODE_POWER",
    "wake": "KEYCODE_WAKEUP",
    "sleep": "KEYCODE_SLEEP",
    "volumeup": "KEYCODE_VOLUME_UP",
    "volumedown": "KEYCODE_VOLUME_DOWN",
    "escape": "KEYCODE_ESCAPE",
    "tab": "KEYCODE_TAB",
    "space": "KEYCODE_SPACE",
}


class AgentError(Exception):
    def __init__(self, payload):
        if isinstance(payload, str):
            payload = {"error": payload}
        self.payload = payload
        super().__init__(json.dumps(payload))


def fail(payload):
    raise AgentError(payload)


def _u2():
    """Import uiautomator2 lazily so `help` / `devices` work without it."""
    try:
        import uiautomator2  # noqa: F401
        return uiautomator2
    except ImportError:
        fail({
            "error": "missing_dependency",
            "details": "uiautomator2 is not installed for this interpreter",
            "hint": "pip install uiautomator2   (or: pipx install android-agent)",
        })


# ---------------------------------------------------------------------------
# Paths & adb resolution
# ---------------------------------------------------------------------------
def default_state_dir():
    override = os.getenv("ANDROID_AGENT_STATE_DIR", "").strip()
    if override:
        return os.path.expanduser(override)
    xdg = os.getenv("XDG_CACHE_HOME", "").strip()
    base = os.path.expanduser(xdg) if xdg else os.path.expanduser("~/.cache")
    return os.path.join(base, "android-agent")


def default_screenshot_path():
    return os.getenv(
        "ANDROID_AGENT_SCREENSHOT",
        os.path.join(default_state_dir(), "current_state.png"),
    )


def resolve_adb():
    """Find adb without assuming a specific OS or Android Studio layout.

    Order: $ADB -> PATH -> $ANDROID_HOME -> $ANDROID_SDK_ROOT -> platform best
    guess. Returns None when nothing is found, so callers can fail with a hint
    instead of a stack trace.
    """
    explicit = os.getenv("ADB", "").strip()
    if explicit and os.path.exists(explicit):
        return explicit

    found = shutil.which("adb")
    if found:
        return found

    for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        root = os.getenv(var, "").strip()
        if not root:
            continue
        for rel in ("platform-tools/adb", "platform-tools/adb.exe"):
            candidate = os.path.join(root, rel)
            if os.path.exists(candidate):
                return candidate

    guesses = [
        os.path.expanduser("~/Library/Android/sdk/platform-tools/adb"),
        os.path.expanduser("~/Android/Sdk/platform-tools/adb"),
        "/usr/lib/android-sdk/platform-tools/adb",
        os.path.expanduser(r"~\AppData\Local\Android\Sdk\platform-tools\adb.exe"),
        "/opt/homebrew/bin/adb",
        "/usr/local/bin/adb",
    ]
    for candidate in guesses:
        if os.path.exists(candidate):
            return candidate
    return None


# ---------------------------------------------------------------------------
# CLI parsing
# ---------------------------------------------------------------------------
def parse_cli(argv):
    opts = {
        "target_package": (os.getenv("ANDROID_AGENT_APP_PACKAGE") or "").strip() or None,
        "allowed_packages": [
            p.strip()
            for p in os.getenv("ANDROID_AGENT_ALLOWED_PACKAGES", "").split(",")
            if p.strip()
        ],
        "include_bounds": False,
        "screenshot_path": default_screenshot_path(),
        "serial": os.getenv("ANDROID_AGENT_SERIAL", "") or os.getenv("ANDROID_SERIAL", ""),
        "compact": False,
        "cmd": "state",
        "args": [],
    }

    args = list(argv)
    i = 0

    while i < len(args):
        arg = args[i]

        if arg == "--app":
            if i + 1 >= len(args):
                fail({
                    "error": "missing_app_package",
                    "hint": "Usage: --app com.example.app",
                })
            opts["target_package"] = args[i + 1]
            i += 2
            continue

        if arg == "--serial":
            if i + 1 >= len(args):
                fail({
                    "error": "missing_serial",
                    "hint": "Usage: --serial <adb serial or ip:port>",
                })
            opts["serial"] = args[i + 1]
            i += 2
            continue

        if arg == "--allow":
            if i + 1 >= len(args):
                fail({
                    "error": "missing_package",
                    "hint": "Usage: --allow com.android.settings.intelligence",
                })
            opts["allowed_packages"].append(args[i + 1])
            i += 2
            continue

        if arg == "--bounds":
            opts["include_bounds"] = True
            i += 1
            continue

        if arg == "--no-screenshot":
            opts["screenshot_path"] = ""
            i += 1
            continue

        if arg == "--compact":
            opts["compact"] = True
            i += 1
            continue

        if arg == "--verbose":
            opts["verbose_steps"] = True
            i += 1
            continue

        if arg in ("--version", "-v"):
            opts["cmd"] = "version"
            opts["args"] = []
            return opts

        if arg == "--screenshot":
            if i + 1 >= len(args):
                fail({
                    "error": "missing_screenshot_path",
                    "hint": "Usage: --screenshot /tmp/current_state.png",
                })
            opts["screenshot_path"] = args[i + 1]
            i += 2
            continue

        if arg.startswith("--"):
            fail({
                "error": "unknown_flag",
                "flag": arg,
                "supported_flags": [
                    "--app", "--allow", "--bounds", "--screenshot", "--no-screenshot",
                    "--compact", "--verbose", "--serial", "--version",
                ],
            })

        opts["cmd"] = arg
        opts["args"] = args[i + 1:]
        return opts

    return opts


# ---------------------------------------------------------------------------
# Android helpers
# ---------------------------------------------------------------------------
def normalize_activity(package: str, activity: str):
    if not activity:
        return activity
    if activity.startswith("."):
        return package + activity
    return activity


def parse_component_from_line(line: str):
    match = re.search(
        r"([a-zA-Z0-9_\.]+)/(\.?[a-zA-Z0-9_\.]+)",
        line
    )
    if not match:
        return None

    package = match.group(1)
    activity = normalize_activity(package, match.group(2))
    return {"package": package, "activity": activity}


def get_focused_app(d):
    # Order matters. `uiautomator2.app_current()` is NOT reliable on every
    # device - on one Samsung build it reported a stale package (the browser)
    # while the target app was plainly resumed, which made `state` report
    # target_app_not_focused and return no elements. The activity manager is
    # authoritative, so it goes first; app_current is
    # demoted to a last resort (it is also slow on Samsung).
    for shell_cmd, source in (
        (
            "dumpsys activity activities | grep -E "
            "'topResumedActivity|ResumedActivity:'",
            "dumpsys.activity",
        ),
        (
            "dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'",
            "dumpsys.window",
        ),
    ):
        try:
            output = d.shell(shell_cmd).output
        except Exception:
            continue
        for line in output.splitlines():
            parsed = parse_component_from_line(line)
            if parsed:
                parsed["source"] = source
                return parsed

    try:
        current = d.app_current()
        package = current.get("package")
        activity = current.get("activity")
        if package:
            activity = normalize_activity(package, activity)
            return {
                "package": package,
                "activity": activity,
                "source": "uiautomator2.app_current",
            }
    except Exception:
        pass

    return {"package": None, "activity": None, "source": None}


def _parse_bounds(s):
    coords = re.findall(r"\d+", s or "")
    if len(coords) == 4:
        return [int(c) for c in coords]
    return None


def _is_inside(outer_bounds, inner_bounds):
    return (
            outer_bounds[0] <= inner_bounds[0]
            and outer_bounds[1] <= inner_bounds[1]
            and outer_bounds[2] >= inner_bounds[2]
            and outer_bounds[3] >= inner_bounds[3]
    )


def _looks_like_testid(s):
    return bool(TESTID_RE.match(s or ""))


def _is_foreign_focus(target_package, focus_package, ctx):
    """True when the foreground app is neither the pinned target nor an allowed
    hand-off.

    Android apps legitimately hand off to other packages all the time: Settings
    opens Settings Intelligence for search, a permission prompt is owned by the
    permission controller, a share sheet is owned by the chooser, a WebView is
    owned by the browser. Treating those as "the wrong app" is right; *blinding*
    the agent because of it is not, which is why build_state still reads the
    focused package and only flags the mismatch.
    """
    if not target_package or not focus_package:
        return False
    if focus_package == target_package:
        return False
    if focus_package in SYSTEM_DIALOGS:
        return False
    allowed = ctx.get("allowed_packages") or []
    return focus_package not in allowed


def _resolve_read_package(ctx, focus_package):
    """(package to read the UI from, is_foreign).

    Read the package that is actually in the foreground - unless it is a system
    dialog, where the app's own hierarchy is still behind it and worth keeping.
    """
    target = ctx.get("target_package")

    if focus_package and target and focus_package != target:
        if focus_package in SYSTEM_DIALOGS:
            return target, False
        return focus_package, _is_foreign_focus(target, focus_package, ctx)

    return (target or focus_package), False


def _display_size(d):
    try:
        info = d.info
        return int(info["displayWidth"]), int(info["displayHeight"])
    except Exception:
        return 1080, 2400


# ---------------------------------------------------------------------------
# UI simplification
# ---------------------------------------------------------------------------
def simplify_ui_xml(xml_data: str, app_package: str):
    if not app_package:
        return {"elements": [], "visible_texts": []}

    try:
        root = ET.fromstring(xml_data)
    except ET.ParseError as e:
        fail({
            "error": "invalid_ui_xml",
            "details": str(e),
        })

    nodes = []
    for el in root.iter("node"):
        a = el.attrib
        bounds = _parse_bounds(a.get("bounds"))
        if not bounds:
            continue

        nodes.append({
            "el": el,
            "pkg": a.get("package", ""),
            "id": a.get("resource-id", "").strip(),
            "cls": (a.get("class") or "").split(".")[-1],
            "text": (a.get("text") or "").strip(),
            "desc": (a.get("content-desc") or "").strip(),
            "clickable": a.get("clickable") == "true",
            "long_clickable": a.get("long-clickable") == "true",
            "scrollable": a.get("scrollable") == "true",
            "checkable": a.get("checkable") == "true",
            "checked": a.get("checked") == "true",
            "enabled": a.get("enabled") == "true",
            "focusable": a.get("focusable") == "true",
            "bounds": bounds,
        })

    kept = []
    for n in nodes:
        if n["pkg"] == app_package or n["pkg"] in SYSTEM_DIALOGS:
            kept.append(n)

    text_nodes = [
        n for n in kept
        if n["text"] and not DECIMAL_TEXT_RE.match(n["text"])
    ]

    visible_texts = [
        n["text"] for n in sorted(
            text_nodes,
            key=lambda n: (n["bounds"][1], n["bounds"][0])
        )
    ]

    def get_inner_texts(node):
        out = []
        stack = list(node["el"])

        while stack:
            el = stack.pop()
            b = _parse_bounds(el.attrib.get("bounds"))
            t = (el.attrib.get("text") or "").strip()

            if not t:
                desc = (el.attrib.get("content-desc") or "").strip()
                if desc and not _looks_like_testid(desc):
                    t = desc

            if t and b:
                out.append((b[1], b[0], t))

            stack.extend(list(el))

        out.sort()
        return [t for _, _, t in out]

    elements = []

    def add_element(node, label, **extra):
        b = node["bounds"]
        item = {
            "ref": None,
            "type": node["cls"],
            "label": label,
            "enabled": node["enabled"],
            "tap_center": [(b[0] + b[2]) // 2, (b[1] + b[3]) // 2],
            "bounds": b,
        }

        if node["id"] and (
                not node["id"].startswith("android:id/")
                or _is_editable_class(node["cls"])
        ):
            item["id"] = node["id"]

        if node["clickable"] or node["long_clickable"]:
            item["clickable"] = True

        if node["scrollable"]:
            item["scrollable"] = True

        if node["checkable"]:
            item["checked"] = node["checked"]

        item.update(extra)
        elements.append(item)

    for node in kept:
        is_edit = _is_editable_class(node["cls"])
        interactive = (
                node["clickable"]
                or node["long_clickable"]
                or node["scrollable"]
                or node["checkable"]
                or is_edit
                or node["focusable"]
        )

        if interactive:
            label = node["text"] or node["desc"] or ""

            if not label:
                inner = get_inner_texts(node)
                if 1 <= len(inner) <= 3:
                    label = " ".join(inner)

            if is_edit:
                hint_parts = [
                    t["text"] for t in text_nodes
                    if t is not node and _is_inside(node["bounds"], t["bounds"])
                ]
                hint = " ".join(hint_parts)

                add_element(
                    node,
                    node["desc"] or node["id"] or "input",
                    editable=True,
                    value=node["text"],
                    **({"hint": hint} if hint else {})
                )
            else:
                if (
                        not label
                        and not node["id"]
                        and not node["desc"]
                        and not node["scrollable"]
                        and not node["checkable"]
                ):
                    continue

                add_element(node, label or node["id"] or node["cls"])

        elif node["desc"]:
            add_element(node, node["desc"], clickable=False)

    def is_testid_label(label):
        label = label or ""
        return label.startswith(TESTID_LABEL_PREFIXES) or label.endswith(TESTID_LABEL_SUFFIXES)

    merged = []
    for e in elements:
        cur = next(
            (
                m for m in merged
                if abs(m["tap_center"][0] - e["tap_center"][0]) <= 30
                   and abs(m["tap_center"][1] - e["tap_center"][1]) <= 30
            ),
            None,
        )

        if cur is None:
            merged.append(e)
            continue

        if e.get("clickable") and not cur.get("clickable"):
            cur["clickable"] = True

        if e.get("editable") and not cur.get("editable"):
            cur["editable"] = True
            # The incoming node is the real input; a wrapper's id points at a
            # container that swallows writes. Keep the input's own handles.
            if e.get("id"):
                cur["id"] = e["id"]
            cur["value"] = e.get("value", "")

        if is_testid_label(cur["label"]) and not is_testid_label(e["label"]):
            if not cur.get("id"):
                cur["id"] = cur["label"]
            cur["label"] = e["label"]
        elif is_testid_label(e["label"]) and not cur.get("id"):
            cur["id"] = e["label"]

    elements = merged
    elements.sort(key=lambda e: (e["tap_center"][1], e["tap_center"][0]))

    for i, e in enumerate(elements, 1):
        e["ref"] = f"e{i}"

    return {"elements": elements, "visible_texts": visible_texts}


# ---------------------------------------------------------------------------
# State & action layer
# ---------------------------------------------------------------------------
def safe_dump_hierarchy(d, retries=3, delay=0.35):
    """Dump the hierarchy, retrying both errors and *empty* dumps.

    uiautomator2 does not raise when the accessibility service returns nothing:
    it hands back `<hierarchy/>` or a keyguard-only tree. Treating that as a
    successful read is how an agent ends up reporting "element not found" for
    an element that is plainly on screen, so an empty dump counts as a failure
    here and gets the same retries as an exception.
    """
    last_error = None

    for _ in range(retries):
        try:
            xml_data = d.dump_hierarchy()
            if xml_data and "<node" in xml_data:
                return xml_data
            last_error = "empty hierarchy (no <node> elements)"
        except Exception as e:
            last_error = e
        time.sleep(delay)

    fail({
        "error": "dump_hierarchy_failed",
        "details": str(last_error),
        "hint": (
            "Check adb/device health and app state, retry. If another tool holds "
            "the single UiAutomation slot (Maestro, `uiautomator dump`), stop it."
        ),
    })


def build_state(d, ctx):
    target_package = ctx.get("target_package")
    focus = get_focused_app(d)
    focus_package = focus.get("package")
    app_package = target_package or focus_package

    state = {
        "focus": focus,
        "target_package": target_package,
        "app_package": app_package,
        "status": "ok",
    }

    if not app_package:
        state["status"] = "no_focused_app"
        state["next_action"] = "Launch or focus the target app first, e.g. launch <package>."
        return state

    read_package, foreign = _resolve_read_package(ctx, focus_package)

    # Report the package the elements actually came from, not the pinned one:
    # "app_package: com.android.settings" next to Settings-Intelligence elements
    # is exactly the kind of quiet lie that wastes an agent's next ten calls.
    if read_package and read_package != app_package:
        state["elements_from"] = read_package
    state["app_package"] = read_package
    state["target_package"] = target_package

    if foreign:
        state["status"] = "target_app_not_focused"
        state["next_action"] = (
            f"{focus_package} is in the foreground, not {target_package}. "
            f"Elements below belong to {focus_package}. If this hand-off is "
            f"expected, pass --allow {focus_package} (or add it to "
            "ANDROID_AGENT_ALLOWED_PACKAGES) to also allow acting on it."
        )

    screenshot_path = ctx.get("screenshot_path")

    if screenshot_path:
        try:
            parent = os.path.dirname(screenshot_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            d.screenshot(screenshot_path)
            state["screenshot"] = screenshot_path
        except Exception as e:
            state["screenshot_error"] = str(e)

    xml_data = safe_dump_hierarchy(d)
    ui = simplify_ui_xml(xml_data, read_package)

    elements = ui["elements"]
    if not ctx.get("include_bounds", False):
        elements = [
            {k: v for k, v in e.items() if k != "bounds"}
            for e in elements
        ]

    state["interactive_elements"] = elements
    state["visible_texts"] = ui["visible_texts"]

    return state


def _prefer_interactive(matches):
    """When a selector matches several nodes, prefer the one a tap should hit.

    A Compose testTag on a container surfaces alongside its children, so an
    id/label lookup can return a non-interactive wrapper. Order: clickable,
    then editable, then scrollable, then whatever came first.
    """
    for key in ("clickable", "editable", "scrollable"):
        for e in matches:
            if e.get(key):
                return e
    return matches[0]


def find_ref(d, ctx, ref):
    target_package = ctx.get("target_package")
    focus = get_focused_app(d)
    focus_package = focus.get("package")

    if not (target_package or focus_package):
        fail({
            "error": "no_app_package",
            "hint": "Target app is unknown. Use --app PACKAGE or launch the app first.",
        })

    if _is_foreign_focus(target_package, focus_package, ctx):
        fail({
            "error": "target_app_not_focused",
            "focus": focus,
            "hint": (
                f"{focus_package} is in the foreground, not {target_package}. "
                f"Bring the target back ('launch'), or re-run with "
                f"--allow {focus_package} if the hand-off is expected."
            ),
        })

    app_package, _ = _resolve_read_package(ctx, focus_package)

    xml_data = safe_dump_hierarchy(d)
    ui = simplify_ui_xml(xml_data, app_package)

    if not ui["elements"]:
        # A readable dump with zero elements for the package is a different
        # problem from "that ref is gone": the app may be mid-transition, the
        # window may not belong to the packaged we pinned, or the screen may be
        # locked. Saying "ref_not_found" here sends the agent hunting for a
        # selector bug that does not exist.
        fail({
            "error": "empty_ui_dump",
            "ref": ref,
            "app_package": app_package,
            "focus": focus,
            "hint": (
                f"No elements could be read from {app_package}. Re-run 'state' "
                "once the screen settles. If it stays empty, check for a lock "
                "screen (ANDROID_AGENT_UNLOCK_PIN), a different package in the "
                "foreground, or another tool holding the UiAutomation slot."
            ),
        })

    # 1) ephemeral ref (e1..eN) - exact match
    for e in ui["elements"]:
        if e["ref"] == ref:
            return e

    # 2) stable resource-id (a Compose testTag exposed via
    #    `testTagsAsResourceId`). Agents are told to prefer these over refs
    #    because they survive layout changes - so they must resolve here.
    matches = [e for e in ui["elements"] if e.get("id") == ref]
    if matches:
        return _prefer_interactive(matches)

    # 3) exact visible label (text or content-desc), interactive nodes first
    matches = [
        e for e in ui["elements"]
        if (e.get("label") or "").strip() == ref
    ]
    if matches:
        return _prefer_interactive(matches)

    sample = [
        {
            "ref": e.get("ref"),
            "label": e.get("label"),
            "type": e.get("type"),
        }
        for e in ui["elements"][:10]
    ]

    fail({
        "error": "ref_not_found",
        "ref": ref,
        "hint": "Run 'state' to get fresh refs, or pass a resource-id / exact label.",
        "element_count": len(ui["elements"]),
        "sample_elements": sample,
    })


def settle(d, seconds=0.4):
    """Give the UI a moment to finish its post-action transition before the
    state dump captures it.

    Do not call d.wait_stable() here: in uiautomator2 3.x that is a Watcher
    method, not a Device method, so the fast path always raised and every
    settle became a blind sleep of the full timeout. On the reference device a
    hierarchy dump costs ~0.8 s, so polling the hierarchy for stability would
    be slower than any sleep. Instead: sleep briefly and let the dump itself
    absorb the rest of the transition.

    ANDROID_AGENT_SETTLE_SECONDS overrides the duration (raise it for a slow
    screen, lower it for snappy loops).
    """
    seconds = float(os.getenv("ANDROID_AGENT_SETTLE_SECONDS", seconds))
    time.sleep(seconds)


def click_element(d, el):
    # Prefer resource-id only when it uniquely identifies the element.
    # Lists reuse ids per row (e.g. one city_card per city), where the
    # selector would otherwise always resolve to the first match.
    if el.get("id"):
        try:
            sel = d(resourceId=el["id"])
            if sel.wait(timeout=2):
                try:
                    unique = sel.count == 1
                except Exception:
                    unique = False
                if unique:
                    sel.click()
                    return "resource-id"
        except Exception:
            pass

    # Fallback to coordinates
    d.click(*el["tap_center"])
    return "coordinates"


def clear_element_text(d, el=None, selector=None):
    # 1) Try selector.clear_text()
    if selector is not None:
        try:
            selector.clear_text()
            return True
        except Exception:
            pass

        try:
            selector.set_text("")
            return True
        except Exception:
            pass

    # 2) Try by resource-id
    if el and el.get("id"):
        try:
            sel = d(resourceId=el["id"])
            if sel.exists:
                try:
                    sel.clear_text()
                    return True
                except Exception:
                    pass

                try:
                    sel.set_text("")
                    return True
                except Exception:
                    pass
        except Exception:
            pass

    # 3) Try currently focused field
    try:
        focused = d(focused=True)
        if focused.exists:
            try:
                focused.clear_text()
                return True
            except Exception:
                pass

            try:
                focused.set_text("")
                return True
            except Exception:
                pass
    except Exception:
        pass

    return False


def _element_text(sel):
    """Best-effort read-back of a node's text, for verifying a write landed."""
    try:
        info = sel.info
        return info.get("text") or ""
    except Exception:
        return ""


def _wait_focused(d, timeout=0.6):
    """Wait until some field reports focus (field click + IME settle).

    Returns as soon as focus lands (usually <100 ms); falls back to True so a
    flaky focus report never blocks the write path.
    """
    try:
        if d(focused=True).wait(timeout=timeout):
            return True
    except Exception:
        pass
    return True


def set_text_on_element(d, el, text):
    # Prefer resource-id path
    if el.get("id"):
        try:
            sel = d(resourceId=el["id"])
            if sel.wait(timeout=2):
                try:
                    sel.click()
                    _wait_focused(d)
                except Exception:
                    pass

                clear_element_text(d, el, sel)
                sel.set_text(text)

                # A tagged wrapper is not always the editable node itself - an
                # OTP strip may tag the Box that hosts a transparent TextField,
                # and a write to the wrapper lands nowhere. Read the text back:
                # if it did not take, fall through to the focused field, which
                # is the real input.
                if _element_text(sel) == text:
                    return

                focused = d(focused=True)
                if focused.exists:
                    clear_element_text(d, el, focused)
                    focused.set_text(text)
                    return
                return
        except Exception:
            pass

    # Fallback: coordinate click + focused input
    d.click(*el["tap_center"])
    _wait_focused(d)

    try:
        focused = d(focused=True)
        if focused.exists:
            clear_element_text(d, el, focused)
            focused.set_text(text)
            return
    except Exception:
        pass

    # Last resort: clear best effort and send keys
    clear_element_text(d, el, None)

    try:
        d.send_keys(text)
    except Exception as e:
        fail({
            "error": "type_failed",
            "ref": el.get("ref"),
            "details": str(e),
        })


def _truncate(text, limit=12000):
    if text is None:
        return "", False
    if len(text) <= limit:
        return text, False
    return text[:limit] + f"\n... [{len(text) - limit} chars truncated]", True


# ---------------------------------------------------------------------------
# Commands. Each returns a JSON-serialisable dict; main() prints it.
# ---------------------------------------------------------------------------
def cmd_state(d, ctx, args):
    return build_state(d, ctx)


def cmd_launch(d, ctx, args):
    pkg = (args[0] if args else "") or ctx.get("target_package") or ""

    if not pkg:
        fail({
            "error": "missing_package",
            "hint": (
                "Pass a package, e.g. 'launch com.example.app', or set "
                "--app / ANDROID_AGENT_APP_PACKAGE."
            ),
        })

    try:
        d.app_start(pkg)
    except Exception as e:
        fail({
            "error": "launch_failed",
            "package": pkg,
            "details": str(e),
        })

    # If no explicit target was supplied, make the launched package the target.
    if not ctx.get("target_package"):
        ctx["target_package"] = pkg

    settle(d, 1.0)   # cold start: splash -> main takes longer than a tap transition
    return build_state(d, ctx)


def cmd_tap(d, ctx, args):
    if not args:
        fail({
            "error": "usage",
            "usage": "tap <ref|id|label>   or   tap <x> <y>",
        })

    # Coordinate form: two numeric args and nothing else.
    if len(args) == 2 and all(a.lstrip("-").isdigit() for a in args):
        try:
            d.click(int(args[0]), int(args[1]))
        except Exception as e:
            fail({"error": "tap_failed", "details": str(e)})
        settle(d)
        return build_state(d, ctx)

    el = find_ref(d, ctx, args[0])
    click_element(d, el)
    settle(d)
    return build_state(d, ctx)


def cmd_long_press(d, ctx, args):
    if not args:
        fail({
            "error": "usage",
            "usage": "long-press <ref|id|label>",
        })

    el = find_ref(d, ctx, args[0])
    try:
        d.long_click(*el["tap_center"], 1.0)
    except Exception as e:
        fail({
            "error": "long_press_failed",
            "ref": el.get("ref"),
            "details": str(e),
        })

    settle(d, 0.6)
    return build_state(d, ctx)


def cmd_type(d, ctx, args):
    if len(args) < 2:
        fail({
            "error": "usage",
            "usage": "type <ref|id|label> <text>",
        })

    ref = args[0]
    text = " ".join(args[1:])

    el = find_ref(d, ctx, ref)
    set_text_on_element(d, el, text)

    settle(d, 0.4)
    return build_state(d, ctx)


def cmd_key(d, ctx, args):
    if not args:
        fail({
            "error": "usage",
            "usage": "key <keycode|alias>",
            "aliases": sorted(KEY_ALIASES),
        })

    raw = args[0]
    code = KEY_ALIASES.get(raw.lower(), raw)
    if code.isdigit():
        code = str(int(code))
    elif not code.upper().startswith("KEYCODE_"):
        code = "KEYCODE_" + code.upper()

    try:
        d.shell(f"input keyevent {code}")
    except Exception as e:
        fail({
            "error": "key_failed",
            "key": code,
            "details": str(e),
        })

    settle(d)
    return build_state(d, ctx)


def cmd_back(d, ctx, args):
    return cmd_key(d, ctx, ["back"])


def cmd_home(d, ctx, args):
    return cmd_key(d, ctx, ["home"])


def cmd_recents(d, ctx, args):
    return cmd_key(d, ctx, ["recents"])


def cmd_edge_back(d, ctx, args):
    side = args[0] if args else "left"
    if side not in ("left", "right"):
        fail({
            "error": "invalid_edge_back_side",
            "side": side,
            "supported": ["left", "right"],
        })

    w, h = _display_size(d)

    # A committed predictive back starts inside the system's edge exclusion
    # zone (~24dp from the edge) and drags most of the way across. The generic
    # `swipe` command starts 20% in - outside that zone - so it scrolls content
    # instead of going back; only an edge-anchored drag dispatches the
    # OnBackInvokedCallback back path.
    edge = max(6, w // 200)
    cy = h // 2
    try:
        if side == "left":
            d.swipe(edge, cy, int(w * 0.8), cy, duration=0.5)
        else:
            d.swipe(w - edge, cy, int(w * 0.2), cy, duration=0.5)
    except Exception as e:
        fail({
            "error": "edge_back_failed",
            "side": side,
            "details": str(e),
        })

    settle(d)
    return build_state(d, ctx)


def cmd_swipe(d, ctx, args):
    if not args:
        fail({
            "error": "usage",
            "usage": "swipe <up|down|left|right> [ref]   or   swipe <x1> <y1> <x2> <y2> [ms]",
        })

    # Coordinate form: swipe x1 y1 x2 y2 [duration_ms]
    if len(args) >= 4 and all(a.lstrip("-").isdigit() for a in args[:4]):
        duration = 0.4
        if len(args) >= 5 and args[4].isdigit():
            duration = float(args[4]) / 1000.0
        try:
            d.swipe(int(args[0]), int(args[1]), int(args[2]), int(args[3]), duration=duration)
        except Exception as e:
            fail({"error": "swipe_failed", "details": str(e)})
        settle(d)
        return build_state(d, ctx)

    direction = args[0]
    ref = args[1] if len(args) > 1 else None

    if ref:
        el = find_ref(d, ctx, ref)
        x1, y1, x2, y2 = el["bounds"]
    else:
        w, h = _display_size(d)
        x1, y1, x2, y2 = 0, 0, w, h

    cx = (x1 + x2) // 2
    cy = (y1 + y2) // 2

    top = y1 + (y2 - y1) // 5
    bottom = y2 - (y2 - y1) // 5
    left = x1 + (x2 - x1) // 5
    right = x2 - (x2 - x1) // 5

    try:
        if direction == "up":
            d.swipe(cx, bottom, cx, top, duration=0.4)
        elif direction == "down":
            d.swipe(cx, top, cx, bottom, duration=0.4)
        elif direction == "left":
            d.swipe(right, cy, left, cy, duration=0.4)
        elif direction == "right":
            d.swipe(left, cy, right, cy, duration=0.4)
        else:
            fail({
                "error": "invalid_swipe_direction",
                "direction": direction,
                "supported": ["up", "down", "left", "right"],
            })
    except AgentError:
        raise
    except Exception as e:
        fail({
            "error": "swipe_failed",
            "direction": direction,
            "details": str(e),
        })

    settle(d)
    return build_state(d, ctx)


def cmd_wait(d, ctx, args):
    if not args:
        fail({
            "error": "usage",
            "usage": "wait <text> [timeout]",
        })

    timeout = 10.0

    if len(args) == 1:
        text = args[0]
    else:
        # If last argument is numeric, treat it as timeout.
        try:
            timeout = float(args[-1])
            text = " ".join(args[:-1])
        except ValueError:
            text = " ".join(args)

    try:
        found = bool(d(text=text).wait(timeout=timeout))
    except Exception as e:
        fail({
            "error": "wait_failed",
            "text": text,
            "details": str(e),
        })

    return {
        "waited_for": text,
        "found": found,
        "timeout": timeout,
    }


def cmd_find(d, ctx, args):
    if not args:
        fail({
            "error": "usage",
            "usage": "find <query>",
            "hint": "Substring match on label, resource-id and class.",
        })

    query = " ".join(args).lower()
    target_package = ctx.get("target_package")
    focus = get_focused_app(d)
    focus_package = focus.get("package")

    if not (target_package or focus_package):
        fail({
            "error": "no_app_package",
            "hint": "Target app is unknown. Use --app PACKAGE or launch the app first.",
        })

    app_package, _ = _resolve_read_package(ctx, focus_package)

    xml_data = safe_dump_hierarchy(d)
    ui = simplify_ui_xml(xml_data, app_package)

    matches = []
    for e in ui["elements"]:
        haystack = " ".join(
            str(e.get(k) or "") for k in ("label", "id", "type")
        ).lower()
        if query in haystack:
            item = dict(e)
            item.pop("bounds", None)
            matches.append(item)

    return {
        "query": query,
        "count": len(matches),
        "matches": matches[:25],
        "truncated": len(matches) > 25,
    }


def cmd_screenshot(d, ctx, args):
    path = args[0] if args else ctx.get("screenshot_path") or os.path.join(
        default_state_dir(), "screen.png"
    )
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    try:
        d.screenshot(path)
    except Exception as e:
        fail({"error": "screenshot_failed", "details": str(e)})

    size = os.path.getsize(path) if os.path.exists(path) else None
    return {"path": path, "bytes": size}


def cmd_dump(d, ctx, args):
    path = args[0] if args else os.path.join(default_state_dir(), "ui.xml")
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    xml_data = safe_dump_hierarchy(d)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(xml_data)

    return {
        "path": path,
        "bytes": len(xml_data.encode("utf-8")),
        "note": "Raw uiautomator XML - large. Grep it; do not paste it into context.",
    }


def cmd_logcat(d, ctx, args):
    lines = 200
    pattern = None

    if args:
        if args[0].isdigit():
            lines = max(1, min(int(args[0]), 5000))
            if len(args) > 1:
                pattern = args[1]
        else:
            pattern = args[0]

    try:
        out = d.shell(f"logcat -d -t {lines}").output or ""
    except Exception as e:
        fail({"error": "logcat_failed", "details": str(e)})

    if pattern:
        try:
            rx = re.compile(pattern, re.IGNORECASE)
            out = "\n".join(line for line in out.splitlines() if rx.search(line))
        except re.error as e:
            fail({"error": "invalid_regex", "pattern": pattern, "details": str(e)})

    output, truncated = _truncate(out)
    return {
        "lines_requested": lines,
        "filter": pattern,
        "truncated": truncated,
        "output": output,
    }


def cmd_shell(d, ctx, args):
    if not args:
        fail({
            "error": "usage",
            "usage": 'shell "<adb shell command>"',
            "example": 'shell "pm list packages | grep example"',
        })

    command = " ".join(args)

    try:
        out = d.shell(command).output
    except Exception as e:
        fail({"error": "shell_failed", "command": command, "details": str(e)})

    output, truncated = _truncate(out or "")
    return {
        "command": command,
        "truncated": truncated,
        "output": output,
    }


def _load_steps(source):
    if source == "-":
        raw = sys.stdin.read()
    elif os.path.exists(source):
        with open(source, "r", encoding="utf-8") as fh:
            raw = fh.read()
    else:
        raw = source

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as e:
        fail({
            "error": "invalid_flow_json",
            "details": str(e),
            "hint": "Pass a JSON array of steps, a path to one, or '-' for stdin.",
        })

    if isinstance(payload, dict):
        payload = payload.get("steps", [])
    if not isinstance(payload, list):
        fail({"error": "invalid_flow", "details": "steps must be a JSON array"})
    return payload


def _normalize_step(step):
    """Accept {"cmd": "tap", "args": ["e3"]} and {"tap": "e3"}.

    A step that carries only "expect" reads as "wait for this text", which is
    how the README and examples/login_flow.json use it.
    """
    if not isinstance(step, dict):
        fail({"error": "invalid_step", "details": "each step must be an object"})

    reserved = {"cmd", "args", "expect", "timeout", "note", "continue_on_error"}
    cmd = step.get("cmd")
    args = step.get("args")
    expect = step.get("expect")

    if cmd is None:
        shorthand = [k for k in step if k not in reserved]

        if len(shorthand) == 1:
            cmd = shorthand[0]
            value = step[cmd]
            args = value if isinstance(value, list) else [value]
        elif not shorthand and expect:
            cmd, args, expect = "wait", [str(expect)], None
        else:
            fail({
                "error": "invalid_step",
                "details": "use {\"cmd\": ..., \"args\": [...]}, a single "
                           "{\"tap\": \"e3\"}, or {\"expect\": \"text\"}",
                "step": step,
            })

    if args is None:
        args = []
    if not isinstance(args, list):
        args = [args]

    return {
        "cmd": cmd,
        "args": [str(a) for a in args],
        "expect": expect,
        "timeout": float(step.get("timeout", 10)),
        "note": step.get("note"),
        "continue_on_error": bool(step.get("continue_on_error", False)),
    }


def _flow_stop(results, index, d, ctx):
    final = None
    try:
        final = build_state(d, ctx)
    except Exception:
        pass
    return {
        "steps": results,
        "stopped_at": index,
        "ok": False,
        "final_state": final,
    }


def cmd_run(d, ctx, args):
    """Execute a list of steps against ONE device connection.

    This is the loop-cost fix: each standalone CLI call pays connect + dump, so
    an N-step flow as N processes costs ~N x 6 s. In one process it is one
    connect plus a dump per state-returning step.
    """
    if not args:
        fail({
            "error": "usage",
            "usage": "run <file.json|'[{\"tap\": \"e3\"}]'|->",
        })

    steps = _load_steps(" ".join(args))
    verbose = bool(ctx.get("verbose_steps"))

    results = []
    for i, raw_step in enumerate(steps):
        step = _normalize_step(raw_step)

        if step["cmd"] in ("run", "help", "version"):
            fail({
                "error": "invalid_step",
                "index": i,
                "details": f"'{step['cmd']}' cannot be nested inside a run",
            })

        record = {
            "i": i,
            "cmd": step["cmd"],
            "args": step["args"],
        }
        if step["note"]:
            record["note"] = step["note"]

        try:
            result = dispatch(d, ctx, step["cmd"], step["args"])
            record["ok"] = True

            if step["cmd"] == "wait":
                record["found"] = result.get("found")
                if not result.get("found"):
                    record["ok"] = False
            elif step["cmd"] == "find":
                record["count"] = result.get("count")
            elif step["cmd"] == "shell":
                record["output"] = result.get("output")

            if step["expect"]:
                found = False
                try:
                    found = bool(d(text=step["expect"]).wait(timeout=step["timeout"]))
                except Exception:
                    found = False
                record["expect"] = step["expect"]
                record["expect_found"] = found
                if not found:
                    record["ok"] = False

            if verbose:
                record["state"] = result if step["cmd"] not in ("shell", "find") else None
            else:
                state = result if "visible_texts" in result else None
                if state:
                    record["status"] = state.get("status")
                    record["visible_texts"] = state.get("visible_texts", [])[:40]

        except AgentError as e:
            record["ok"] = False
            record["error"] = e.payload
            results.append(record)
            if not step["continue_on_error"]:
                return _flow_stop(results, i, d, ctx)
            continue

        results.append(record)

        # A failed verification (wait timeout, expect miss) stops the flow by
        # default: continuing past an unmet precondition only hides the failure.
        if not record.get("ok") and not step["continue_on_error"]:
            return _flow_stop(results, i, d, ctx)

    try:
        final = build_state(d, ctx)
    except AgentError:
        final = None

    return {
        "steps": results,
        "ok": all(r.get("ok") for r in results),
        "final_state": final,
    }


def cmd_version(d, ctx, args):
    return {"version": VERSION}


def cmd_help(d, ctx, args):
    return {"usage": USAGE, "version": VERSION}


# ---------------------------------------------------------------------------
# Device readiness (screen on / unlocked)
# ---------------------------------------------------------------------------
def get_lock_state(d):
    screen_on = True
    try:
        screen_on = bool(d.info.get("screenOn", True))
    except Exception:
        pass

    locked = False
    saw_flag = False
    try:
        out = d.shell(
            "dumpsys window | grep -E 'mDreamingLockscreen|mShowingLockscreen'"
        ).output
        for line in out.splitlines():
            if "mDreamingLockscreen" in line or "mShowingLockscreen" in line:
                saw_flag = True
                if "=true" in line or "= true" in line:
                    locked = True
    except Exception:
        pass

    # Fallback heuristic: keyguard activity resumed while screen on. Only when
    # the flags above are missing entirely - when they read "=false" the phone
    # is simply unlocked. The fallback must stay CHEAP: d.app_current() can cost
    # ~10 s on some Samsung builds, which made every unlocked command take ~12 s.
    # The resumed-activity grep below costs ~0.1 s.
    if not saw_flag and screen_on:
        try:
            out = d.shell(
                "dumpsys activity activities | grep -E 'topResumedActivity|ResumedActivity:'"
            ).output
            if "com.android.systemui" in out and "keyguard" in out.lower():
                locked = True
        except Exception:
            pass

    return {"screen_on": screen_on, "locked": locked}


def ensure_device_ready(d):
    state = get_lock_state(d)

    # 1) Wake the screen if asleep (224 = WAKEUP; never toggles off)
    if not state["screen_on"]:
        try:
            d.screen_on()
        except Exception:
            d.shell("input keyevent 224")
        time.sleep(0.5)
        state = get_lock_state(d)

    if not state["locked"]:
        return

    w, h = _display_size(d)

    # 2) Locked: try no-security unlock first
    pin = os.getenv("ANDROID_AGENT_UNLOCK_PIN", "")
    if not pin:
        try:
            d.unlock()
        except Exception:
            d.swipe(w // 2, int(h * 0.42), w // 2, int(h * 0.12), duration=0.3)
        time.sleep(0.8)
        if not get_lock_state(d)["locked"]:
            return
        fail({
            "error": "device_locked",
            "hint": "Device is secured. Set ANDROID_AGENT_UNLOCK_PIN or unlock manually.",
        })

    # 3) PIN unlock. Coordinates are derived from the real display size so this
    # works on tablets and small phones, not just one reference device.
    try:
        d.swipe(w // 2, int(h * 0.75), w // 2, int(h * 0.30), duration=0.3)  # reveal pad
        time.sleep(0.5)
        d.shell(f"input text {pin}")
        time.sleep(0.3)
        d.shell("input keyevent 66")     # ENTER; harmless if auto-submit
        time.sleep(1.0)
    except Exception as e:
        fail({"error": "unlock_failed", "details": str(e)})

    if get_lock_state(d)["locked"]:
        fail({
            "error": "unlock_failed",
            "hint": "Keyguard still showing. Verify ANDROID_AGENT_UNLOCK_PIN.",
        })


COMMANDS = {
    "state": cmd_state,
    "launch": cmd_launch,
    "tap": cmd_tap,
    "long-press": cmd_long_press,
    "type": cmd_type,
    "key": cmd_key,
    "back": cmd_back,
    "home": cmd_home,
    "recents": cmd_recents,
    "swipe": cmd_swipe,
    "edge-back": cmd_edge_back,
    "wait": cmd_wait,
    "find": cmd_find,
    "screenshot": cmd_screenshot,
    "dump": cmd_dump,
    "logcat": cmd_logcat,
    "shell": cmd_shell,
    "run": cmd_run,
    "help": cmd_help,
    "version": cmd_version,
}


# ---------------------------------------------------------------------------
# Device selection
# ---------------------------------------------------------------------------
def list_devices():
    """Parse `adb devices` into a list of {serial, state, kind}.

    `adb devices` puts the state in the second column, but a serial that
    contains a space (duplicate mDNS instances look like
    "adb-xxx (2)._adb-tls-connect._tcp") spills into it, so strip the trailing
    state token instead of assuming two columns.
    """
    adb = resolve_adb()
    if not adb:
        return []

    try:
        raw = subprocess.run(
            [adb, "devices"], capture_output=True, text=True, timeout=15
        ).stdout
    except Exception:
        return []

    devices = []
    for line in raw.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        state = parts[-1]
        serial = " ".join(parts[:-1])
        if state not in ("device", "offline", "unauthorized", "bootloader"):
            serial, state = line, "unknown"
        if serial.startswith("emulator-"):
            kind = "emulator"
        elif ":" not in serial and not serial.startswith("adb-"):
            kind = "usb"
        elif serial.startswith("adb-"):
            kind = "wireless-mdns"
        else:
            kind = "tcp"
        devices.append({"serial": serial, "state": state, "kind": kind})
    return devices


def pick_device(devices):
    """Choose one transport when several are online.

    uiautomator2 refuses to guess ("more than one device/emulator"), and a dev
    setup commonly keeps USB, a legacy TCP port and the wireless mDNS transport
    alive at the same time. Prefer USB, then TCP, then the wireless mDNS name.

    A real device always wins; an emulator is only used as the LAST fallback
    when no phone transport is online, so a loop keeps running instead of
    healing the wrong target.
    """
    online = [d for d in devices if d["state"] == "device"]
    for kind in ("usb", "tcp", "wireless-mdns"):
        for d in online:
            if d["kind"] == kind and not d["serial"].startswith("emulator-"):
                return d["serial"]
    for d in online:
        if d["serial"].startswith("emulator-"):
            return d["serial"]
    return None


def cmd_devices(ctx):
    """List the adb transports that are visible right now."""
    devices = list_devices()
    selected = ctx.get("serial") or ""
    adb = resolve_adb()

    payload = {
        "devices": devices,
        "adb": adb,
        "selected_serial": selected or None,
        "auto_selected": None if selected else pick_device(devices),
        "hint": (
            "Pin the device with --serial <serial> or ANDROID_AGENT_SERIAL "
            "when more than one transport is online."
        ),
    }

    if not adb:
        payload["error"] = "adb_not_found"
        payload["hint"] = (
            "Set $ADB, or add platform-tools to PATH, or set "
            "$ANDROID_HOME / $ANDROID_SDK_ROOT."
        )
    elif not devices:
        payload["error"] = "no_devices"
        payload["hint"] = (
            "Start the adb server (adb start-server), plug in USB, or "
            "`adb connect <ip:port>` for wireless debug."
        )

    return payload


# ---------------------------------------------------------------------------
# Session + dispatch (programmatic API, also used by mcp_server.py)
# ---------------------------------------------------------------------------
def _device_lock_path():
    return os.path.join(default_state_dir(), "device.lock")


def _acquire_device_lock(timeout=90.0):
    """Serialise device *connection* across processes.

    A device has exactly ONE UiAutomation slot. Two agents calling this tool at
    the same time make atx-agent restart its server, and the loser gets
    "UiAutomationService ... already registered" instead of a usable session.
    A short advisory file lock around connect removes the race without holding
    the device for the whole session (which would block a CLI call for as long
    as an MCP server is alive).

    Set ANDROID_AGENT_NO_LOCK=1 to opt out.
    """
    if os.getenv("ANDROID_AGENT_NO_LOCK"):
        return None

    try:
        import fcntl
    except ImportError:  # non-POSIX: best effort, no lock
        return None

    path = _device_lock_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        handle = open(path, "w")
    except OSError:
        return None

    deadline = time.time() + timeout
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except OSError:
            if time.time() > deadline:
                handle.close()
                fail({
                    "error": "device_busy",
                    "hint": (
                        "Another android-agent process held the device for "
                        f"{timeout:.0f}s. Serialise your calls, or set "
                        "ANDROID_AGENT_NO_LOCK=1 if you know the other holder "
                        "is idle."
                    ),
                })
            time.sleep(0.2)


def _release_device_lock(handle):
    if handle is None:
        return
    try:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        handle.close()
    except Exception:
        pass


def open_session(options=None):
    """Connect to a device and return (device, context).

    Exposed for programmatic use and the MCP server so a long-lived process can
    pay the connection cost once instead of per call.
    """
    ctx = dict(options or {})
    ctx.setdefault("target_package", None)
    ctx.setdefault("allowed_packages", [])
    ctx.setdefault("include_bounds", False)
    ctx.setdefault("screenshot_path", default_screenshot_path())
    ctx.setdefault("serial", "")
    ctx.setdefault("compact", False)

    u2 = _u2()

    serial = ctx.get("serial") or ""
    if not serial:
        serial = pick_device(list_devices()) or ""
        if serial:
            ctx["serial"] = serial

    lock = _acquire_device_lock()
    try:
        try:
            d = u2.connect(serial) if serial else u2.connect()
        except Exception as e:
            details = str(e)
            if "already registered" in details:
                # Lost the race for the single UiAutomation slot; the winner is
                # starting the server. Back off once and retry.
                time.sleep(2.0)
                try:
                    d = u2.connect(serial) if serial else u2.connect()
                except Exception as retry_error:
                    fail({
                        "error": "uiautomation_slot_busy",
                        "details": str(retry_error),
                        "hint": (
                            "Another tool holds the device's single UiAutomation "
                            "slot (android-agent, Maestro, `uiautomator dump`). "
                            "Stop it, then retry: "
                            "adb shell am force-stop dev.mobile.maestro"
                        ),
                    })
            else:
                fail({
                    "error": "device_connection_failed",
                    "details": details,
                    "hint": (
                        "Make sure an adb device/emulator is online and uiautomator2 "
                        "is installed. Run 'devices' to see what is visible, or "
                        "'adb connect <ip:port>' for wireless debugging."
                    ),
                })
    finally:
        _release_device_lock(lock)

    return d, ctx


def dispatch(d, ctx, cmd, args=None):
    """Run one command against an open session and return its result dict."""
    args = list(args or [])

    if cmd == "devices":
        return cmd_devices(ctx)
    if cmd == "help":
        return cmd_help(d, ctx, args)
    if cmd == "version":
        return cmd_version(d, ctx, args)

    if cmd not in COMMANDS:
        fail({
            "error": "unknown_command",
            "command": cmd,
            "supported_commands": sorted(COMMANDS.keys()) + ["devices"],
            "usage": USAGE,
        })

    return COMMANDS[cmd](d, ctx, args)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv

    try:
        options = parse_cli(argv)
        cmd = options.get("cmd", "state")
        cmd_args = options.get("args", [])

        if cmd in ("help", "version", "devices"):
            result = dispatch(None, options, cmd, cmd_args)
        else:
            d, ctx = open_session(options)
            ensure_device_ready(d)
            result = dispatch(d, ctx, cmd, cmd_args)

        print(json.dumps(
            result,
            indent=None if options.get("compact") else 2,
            default=str,
        ))
        return 0

    except AgentError as e:
        print(json.dumps(e.payload, indent=2))
        return 1

    except KeyboardInterrupt:
        print(json.dumps({"error": "interrupted"}, indent=2))
        return 130

    except BrokenPipeError:
        return 0

    except Exception as e:
        print(json.dumps({
            "error": "unexpected_error",
            "details": str(e),
        }, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main())
