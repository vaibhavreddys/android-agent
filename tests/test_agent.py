"""Device-free tests.

Everything here runs without adb, a phone, or uiautomator2 (the dependency is
imported lazily), so CI stays fast and hermetic. The device itself is covered by
the manual smoke commands in the README.
"""

import pytest

import android_agent as aa


# ---------------------------------------------------------------------------
# CLI parsing
# ---------------------------------------------------------------------------
def test_parse_cli_defaults():
    opts = aa.parse_cli([])
    assert opts["cmd"] == "state"
    assert opts["args"] == []
    assert opts["include_bounds"] is False


def test_parse_cli_flags_come_before_command():
    opts = aa.parse_cli(["--app", "com.example", "--no-screenshot", "tap", "e3"])
    assert opts["cmd"] == "tap"
    assert opts["args"] == ["e3"]
    assert opts["target_package"] == "com.example"
    assert opts["screenshot_path"] == ""


def test_parse_cli_rejects_unknown_flag():
    with pytest.raises(aa.AgentError) as err:
        aa.parse_cli(["--not-a-flag"])
    assert err.value.payload["error"] == "unknown_flag"


def test_parse_cli_version_flag():
    assert aa.parse_cli(["--version"])["cmd"] == "version"


# ---------------------------------------------------------------------------
# Flow steps
# ---------------------------------------------------------------------------
def test_normalize_step_shorthand():
    step = aa._normalize_step({"tap": "e3"})
    assert step["cmd"] == "tap"
    assert step["args"] == ["e3"]
    assert step["continue_on_error"] is False


def test_normalize_step_full_form_with_expect():
    step = aa._normalize_step(
        {"cmd": "type", "args": ["e1", "hello world"], "expect": "Home", "timeout": 5}
    )
    assert step["cmd"] == "type"
    assert step["args"] == ["e1", "hello world"]
    assert step["expect"] == "Home"
    assert step["timeout"] == 5.0


def test_normalize_step_allows_extra_keys_next_to_shorthand():
    step = aa._normalize_step({"tap": "e3", "expect": "Home", "note": "nav"})
    assert step["cmd"] == "tap"
    assert step["args"] == ["e3"]
    assert step["expect"] == "Home"
    assert step["note"] == "nav"


def test_normalize_step_rejects_ambiguous_object():
    with pytest.raises(aa.AgentError):
        aa._normalize_step({"tap": "e3", "swipe": "up"})


# ---------------------------------------------------------------------------
# Device selection
# ---------------------------------------------------------------------------
def test_pick_device_prefers_usb_over_tcp_and_mdns():
    devices = [
        {"serial": "adb-123._adb-tls-connect._tcp", "state": "device", "kind": "wireless-mdns"},
        {"serial": "10.0.0.5:5555", "state": "device", "kind": "tcp"},
        {"serial": "R58M12345", "state": "device", "kind": "usb"},
    ]
    assert aa.pick_device(devices) == "R58M12345"


def test_pick_device_falls_back_to_emulator_last():
    devices = [
        {"serial": "emulator-5554", "state": "device", "kind": "emulator"},
    ]
    assert aa.pick_device(devices) == "emulator-5554"


def test_pick_device_ignores_offline_transports():
    devices = [
        {"serial": "R58M12345", "state": "offline", "kind": "usb"},
        {"serial": "10.0.0.5:5555", "state": "device", "kind": "tcp"},
    ]
    assert aa.pick_device(devices) == "10.0.0.5:5555"


def test_pick_device_returns_none_when_nothing_is_online():
    assert aa.pick_device([{"serial": "x", "state": "unauthorized", "kind": "usb"}]) is None


# ---------------------------------------------------------------------------
# UI simplification
# ---------------------------------------------------------------------------
UI_XML = """<?xml version="1.0" encoding="UTF-8"?>
<hierarchy rotation="0">
  <node class="android.widget.FrameLayout" package="com.example"
        bounds="[0,0][1080,2400]" clickable="false" enabled="true">
    <node class="android.widget.EditText" package="com.example"
          bounds="[0,100][1080,200]" text="" content-desc="phone_input"
          resource-id="com.example:id/phone" clickable="true" focusable="true"
          enabled="true"/>
    <node class="android.widget.TextView" package="com.example"
          bounds="[0,300][500,400]" text="Sign in" clickable="false" enabled="true"/>
    <node class="android.widget.TextView" package="com.example"
          bounds="[0,500][200,600]" text="4.5" clickable="false" enabled="true"/>
    <node class="android.widget.TextView" package="com.other.app"
          bounds="[0,700][500,800]" text="Notification noise" clickable="false" enabled="true"/>
  </node>
</hierarchy>
"""


def test_simplify_ui_xml_keeps_only_the_target_app():
    ui = aa.simplify_ui_xml(UI_XML, "com.example")
    assert "Notification noise" not in ui["visible_texts"]


def test_simplify_ui_xml_drops_decimal_only_chips():
    ui = aa.simplify_ui_xml(UI_XML, "com.example")
    assert "4.5" not in ui["visible_texts"]
    assert "Sign in" in ui["visible_texts"]


def test_simplify_ui_xml_marks_editable_and_computes_tap_center():
    ui = aa.simplify_ui_xml(UI_XML, "com.example")
    edit = next(e for e in ui["elements"] if e.get("editable"))
    assert edit["label"] == "phone_input"
    assert edit["value"] == ""
    assert edit["tap_center"] == [540, 150]
    assert edit["ref"] == "e1"


def test_simplify_ui_xml_assigns_stable_refs():
    ui = aa.simplify_ui_xml(UI_XML, "com.example")
    refs = [e["ref"] for e in ui["elements"]]
    assert refs == [f"e{i}" for i in range(1, len(refs) + 1)]


def test_simplify_ui_xml_returns_empty_without_a_package():
    assert aa.simplify_ui_xml(UI_XML, "") == {"elements": [], "visible_texts": []}


def test_simplify_ui_xml_rejects_malformed_xml():
    with pytest.raises(aa.AgentError) as err:
        aa.simplify_ui_xml("<hierarchy>", "com.example")
    assert err.value.payload["error"] == "invalid_ui_xml"


# ---------------------------------------------------------------------------
# Command surface
# ---------------------------------------------------------------------------
def test_every_command_is_registered():
    expected = {
        "state", "launch", "tap", "long-press", "type", "key", "back", "home",
        "recents", "swipe", "edge-back", "wait", "find", "screenshot", "dump",
        "logcat", "shell", "run", "help", "version",
    }
    assert expected <= set(aa.COMMANDS)


def test_unknown_command_is_reported_not_raised_as_crash():
    with pytest.raises(aa.AgentError) as err:
        aa.dispatch(None, {}, "nonsense", [])
    assert err.value.payload["error"] == "unknown_command"
    assert "state" in err.value.payload["supported_commands"]


def test_truncate_marks_and_shortens_long_output():
    out, truncated = aa._truncate("x" * 100, limit=10)
    assert truncated is True
    assert "truncated" in out


def test_truncate_leaves_short_output_alone():
    out, truncated = aa._truncate("short", limit=10)
    assert (out, truncated) == ("short", False)


# ---------------------------------------------------------------------------
# Package hand-offs (Settings -> Settings Intelligence, share sheets, WebViews)
# ---------------------------------------------------------------------------
def test_foreign_focus_is_flagged_when_not_allowed():
    ctx = {"allowed_packages": []}
    assert aa._is_foreign_focus("com.android.settings", "com.google.android.gms", ctx)


def test_foreign_focus_allowed_package_is_not_foreign():
    ctx = {"allowed_packages": ["com.android.settings.intelligence"]}
    assert not aa._is_foreign_focus(
        "com.android.settings", "com.android.settings.intelligence", ctx
    )


def test_system_dialog_is_never_treated_as_foreign():
    ctx = {"allowed_packages": []}
    for dialog in aa.SYSTEM_DIALOGS:
        assert not aa._is_foreign_focus("com.example", dialog, ctx)


def test_resolve_read_package_follows_the_foreground_app():
    ctx = {"target_package": "com.android.settings", "allowed_packages": []}
    pkg, foreign = aa._resolve_read_package(ctx, "com.android.settings.intelligence")
    assert pkg == "com.android.settings.intelligence"
    assert foreign is True


def test_resolve_read_package_reads_the_allowed_handoff_without_flagging_it():
    ctx = {
        "target_package": "com.android.settings",
        "allowed_packages": ["com.android.settings.intelligence"],
    }
    pkg, foreign = aa._resolve_read_package(ctx, "com.android.settings.intelligence")
    assert pkg == "com.android.settings.intelligence"
    assert foreign is False


def test_resolve_read_package_keeps_the_app_under_a_system_dialog():
    ctx = {"target_package": "com.example", "allowed_packages": []}
    pkg, foreign = aa._resolve_read_package(ctx, "android")
    assert pkg == "com.example"
    assert foreign is False


# ---------------------------------------------------------------------------
# Editable detection: SearchView / TextInputLayout are not Editable subclasses
# ---------------------------------------------------------------------------
def test_editable_classes_cover_android_search_and_material_fields():
    for cls in ("AutoCompleteTextView", "TextInputEditText", "AppCompatEditText"):
        assert aa._is_editable_class(cls)


def test_editable_class_matches_oem_edittext_subclasses():
    assert aa._is_editable_class("SomethingEditText")


def test_editable_class_rejects_plain_text_views():
    assert not aa._is_editable_class("TextView")
    assert not aa._is_editable_class("SearchView")


# ---------------------------------------------------------------------------
# Empty dumps must not read as "the screen is empty"
# ---------------------------------------------------------------------------
class _FakeDevice:
    def __init__(self, dumps):
        self.dumps = list(dumps)
        self.calls = 0

    def dump_hierarchy(self):
        self.calls += 1
        value = self.dumps.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


def test_safe_dump_hierarchy_retries_an_empty_hierarchy():
    empty = '<?xml version="1.0" encoding="UTF-8"?><hierarchy rotation="0" />'
    good = '<hierarchy rotation="0"><node class="android.widget.TextView" /></hierarchy>'
    device = _FakeDevice([empty, good])
    assert aa.safe_dump_hierarchy(device, retries=3, delay=0) == good
    assert device.calls == 2


def test_safe_dump_hierarchy_raises_after_persistent_empty_dumps():
    empty = '<?xml version="1.0" encoding="UTF-8"?><hierarchy rotation="0" />'
    device = _FakeDevice([empty, empty, empty])
    with pytest.raises(aa.AgentError) as err:
        aa.safe_dump_hierarchy(device, retries=3, delay=0)
    assert err.value.payload["error"] == "dump_hierarchy_failed"


def test_safe_dump_hierarchy_recovers_from_an_exception():
    good = '<hierarchy rotation="0"><node class="android.widget.TextView" /></hierarchy>'
    device = _FakeDevice([RuntimeError("UiAutomationService already registered"), good])
    assert aa.safe_dump_hierarchy(device, retries=3, delay=0) == good


# ---------------------------------------------------------------------------
# Flow steps: {"expect": "text"} is a wait step (documented in the README)
# ---------------------------------------------------------------------------
def test_normalize_step_expect_only_becomes_a_wait():
    step = aa._normalize_step({"expect": "Battery", "timeout": 5})
    assert step["cmd"] == "wait"
    assert step["args"] == ["Battery"]
    assert step["expect"] is None
    assert step["timeout"] == 5.0


def test_normalize_step_empty_object_is_rejected():
    with pytest.raises(aa.AgentError):
        aa._normalize_step({"note": "nothing useful here"})
