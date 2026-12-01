#!/usr/bin/env python3
"""
token_cost.py - measure how much context android_agent saves vs a raw dump.

The whole premise of the harness is that a raw uiautomator hierarchy is too
large to put in a model's context, while the filtered state is not. This script
makes that claim reproducible on YOUR device instead of trusting a blog post.

Usage:
    python3 benchmarks/token_cost.py            # 3 samples, current screen
    python3 benchmarks/token_cost.py -n 5
    python3 benchmarks/token_cost.py --app com.example.app

Each sample is one adb round trip, so `--freeze` is honoured: don't touch the
phone while it runs, otherwise you are measuring a moving target.
"""

import argparse
import json
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import android_agent as aa  # noqa: E402

# Rough, provider-agnostic estimate. Good enough to reason about orders of
# magnitude; it is NOT a substitute for the real tokenizer.
CHARS_PER_TOKEN = 4


def approx_tokens(text: str) -> int:
    return max(1, len(text) // CHARS_PER_TOKEN)


def measure(d, ctx):
    raw_xml = aa.safe_dump_hierarchy(d)
    focus = aa.get_focused_app(d)
    package = ctx.get("target_package") or focus.get("package")

    if not package:
        raise SystemExit("No focused app. Launch a screen first (or pass --app).")

    ui = aa.simplify_ui_xml(raw_xml, package)
    state = {
        "focus": focus,
        "app_package": package,
        "status": "ok",
        "interactive_elements": ui["elements"],
        "visible_texts": ui["visible_texts"],
    }
    compact = json.dumps(state, separators=(",", ":"))
    pretty = json.dumps(state, indent=2)

    return {
        "raw_bytes": len(raw_xml.encode("utf-8")),
        "compact_bytes": len(compact.encode("utf-8")),
        "pretty_bytes": len(pretty.encode("utf-8")),
        "elements": len(ui["elements"]),
        "texts": len(ui["visible_texts"]),
        "raw_tokens": approx_tokens(raw_xml),
        "compact_tokens": approx_tokens(compact),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-n", "--samples", type=int, default=3)
    parser.add_argument("--app", default=None)
    parser.add_argument("--serial", default=None)
    args = parser.parse_args()

    d, ctx = aa.open_session({
        "target_package": args.app,
        "serial": args.serial or "",
        "screenshot_path": "",
    })
    aa.ensure_device_ready(d)

    rows = []
    for _ in range(max(1, args.samples)):
        rows.append(measure(d, ctx))

    raw = statistics.median(r["raw_bytes"] for r in rows)
    compact = statistics.median(r["compact_bytes"] for r in rows)
    pretty = statistics.median(r["pretty_bytes"] for r in rows)

    print(f"\nsamples: {len(rows)}   elements: {rows[0]['elements']}   "
          f"texts: {rows[0]['texts']}\n")
    print(f"{'form':<22}{'bytes':>10}{'~tokens':>10}")
    print("-" * 42)
    print(f"{'raw uiautomator XML':<22}{raw:>10.0f}{raw / CHARS_PER_TOKEN:>10.0f}")
    print(f"{'state (indent=2)':<22}{pretty:>10.0f}{pretty / CHARS_PER_TOKEN:>10.0f}")
    print(f"{'state (--compact)':<22}{compact:>10.0f}{compact / CHARS_PER_TOKEN:>10.0f}")
    print("-" * 42)
    print(f"shrink vs raw: {raw / compact:.1f}x   "
          f"({raw - compact:.0f} bytes saved per observation)\n")

    if raw / compact < 3:
        print("Note: under 3x on this screen. Dense text screens compress worse "
              "than typical form/list UIs.\n")

    return 0


if __name__ == "__main__":
    sys.exit(main())
