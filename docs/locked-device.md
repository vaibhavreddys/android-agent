# A locked phone looks exactly like a broken app

This is the single most expensive bug in mobile UI automation, and it costs
everyone the same afternoon.

## The symptom

You run your agent loop, ask for `state`, and get back:

```json
{ "focus": { "package": "com.android.systemui", "activity": ".keyguard.KeyguardViewMediator" },
  "interactive_elements": [],
  "visible_texts": [] }
```

Empty. Or worse, a handful of nodes from `NotificationShade` and a screenshot
that is pure black.

The natural conclusion is "the app failed to render" or "my selector logic is
broken". Both are wrong. The device is locked.

## Why it happens

Three separate mechanisms conspire:

1. **The keyguard owns the window.** When a device is locked, the resumed
   activity is `com.android.systemui/.keyguard.KeyguardViewMediator`. The
   application's view hierarchy is not merely dimmed - it is not in the
   accessibility tree at all. `uiautomator` faithfully dumps what is there:
   nothing from your app.
2. **`screencap` cannot read past `FLAG_SECURE`.** A secured keyguard (PIN,
   pattern, password) marks the surface secure, so a screenshot comes back as a
   black rectangle. A *swipe-only* keyguard does not, which is why the symptom
   is intermittent across devices and OS versions.
3. **The screen may be off entirely.** On several OEM builds the hierarchy dump
   still returns stale/empty content while the display is dozing.

So: an empty element list, an empty text list, and a black screenshot are one
symptom with three causes, and a naive harness reports all three as
"element not found". The agent then starts guessing selectors that were never
on screen, burning tokens and time.

## The fix

Wake, then detect lock state explicitly, then unlock - before any dump.

```python
state = get_lock_state(d)          # {"screen_on": bool, "locked": bool}
if not state["screen_on"]:
    d.screen_on()                  # keyevent 224 (WAKEUP) never toggles off
if state["locked"]:
    ...                            # PIN from ANDROID_AGENT_UNLOCK_PIN
```

Detection is cheap and layered:

```bash
dumpsys window | grep -E 'mDreamingLockscreen|mShowingLockscreen'
```

If those flags are present, trust them: `=false` means unlocked, and no further
work is needed. Only when they are *entirely absent* fall back to the resumed
activity:

```bash
dumpsys activity activities | grep -E 'topResumedActivity|ResumedActivity:'
# systemui + "keyguard" in the output -> locked
```

### The performance trap in the obvious fallback

The tempting fallback is `d.app_current()`. Do not. On some Samsung builds it
costs ~10 s (it shells out to `dumpsys window windows` *and*
`dumpsys activity top`), which turns a 1 s `state` call into a 12 s one - on
every single command, because you check readiness on every command.

The resumed-activity grep above costs ~0.1 s. Same answer, 100x cheaper.

## Why it belongs in the harness, not the agent prompt

You *could* document "if the dump is empty, unlock the phone" in a system
prompt. Then you rely on a model to notice an empty list, correctly diagnose it
as a lock screen, and recover - on every run, forever.

The harness knows the physical facts. It should handle them.

## Residual limitation

Behind `FLAG_SECURE` the *screenshot* is still black even when unlocked - some
apps (banking, DRM) mark their whole window secure. The UI tree is still
readable in those cases, so the harness degrades to text-only rather than
failing. This is expected, not a bug.
