#!/usr/bin/env python3
"""Soak / stress test against your real Chrome. Opens its own tabs and cleans up after itself.

    python3 scripts/soak_test.py                    # 60 s, 3 workers
    python3 scripts/soak_test.py --seconds 300 --workers 5 --no-disrupt

What it does
  * N workers, each with its own connection and its own tab, loop through realistic operations
    (snapshot -> click by ref -> type -> select -> key press -> screenshot -> evaluate) and VERIFY the
    page really changed (counter incremented, input holds the text, ...), not just that calls returned.
  * While they run it disrupts the system on purpose (unless --no-disrupt):
      - every ~12 s: `reset_state` — the extension forgets its memory and reloads it from storage,
        exactly as when Chrome restarts its worker. Refs taken before must still click afterwards.
      - every ~25 s: asks the relay to shut down. Under launchd/systemd it restarts; the extension
        reconnects by itself. Workers must recover within 30 s (reads are retried by the client,
        a write that hit the gap is retried by the worker after the extension is back).
  * Reports per-operation latency (p50/p95/max), disruptions survived, relay memory growth and tab leaks.
  * Exit code 1 if any verification failed, recovery failed, tabs leaked, or the relay grew a lot.
"""
from __future__ import annotations

import argparse
import os
import random
import statistics
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from relay.client import Bridge, BridgeError  # noqa: E402

PAGE = "data:text/html," + urllib.parse.quote(
    "<body style='margin:20px'><button id=b onclick=\"c.textContent=+c.textContent+1\">+1</button> <span id=c>0</span>"
    "<br><input id=t> <select id=s><option value=a>A<option value=b>B<option value=c>C</select>"
    "<div id=k></div><script>addEventListener('keydown',e=>{k.textContent=e.key})</script></body>")

STOP = threading.Event()
LAT: dict = defaultdict(list)
LOCK = threading.Lock()
STATS = {"ops": 0, "disrupted": 0, "recovered": 0}
FAILURES: list = []


def timed(name, fn):
    t0 = time.monotonic()
    try:
        return fn()
    finally:
        with LOCK:
            LAT[name].append((time.monotonic() - t0) * 1000)
            STATS["ops"] += 1


def disruption(e: Exception) -> bool:
    m = str(e)
    return any(x in m for x in ("closed", "not connected", "disconnected", "reconnected", "cannot reach", "did not respond"))


def survive(b: Bridge, label: str, fn):
    """Run fn; if it fails because the relay/extension was briefly away, wait for it and retry once."""
    try:
        return fn()
    except BridgeError as e:
        if not disruption(e):
            raise
        with LOCK:
            STATS["disrupted"] += 1
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not STOP.is_set():
            try:
                if b.wait_for_extension(2000):
                    break
            except BridgeError:
                time.sleep(0.5)
        else:
            raise BridgeError(f"{label}: did not recover within 30 s ({e})")
        with LOCK:
            STATS["recovered"] += 1
        return fn()


def worker(n: int, tab_holder: list) -> None:
    b = Bridge()
    try:
        tab = survive(b, "new_tab", lambda: b.new_tab(PAGE)["tabId"])
        tab_holder.append(tab)
        i = 0
        while not STOP.is_set():
            i += 1
            try:
                snap = survive(b, "snapshot", lambda: timed("snapshot", lambda: b.snapshot(tab, mode=random.choice(["elements", "elements", "tree"]))))
                nodes = snap.get("elements") or snap.get("nodes")
                ref_of = lambda role, name: next(e["ref"] for e in nodes if e.get("role") == role and name in (e.get("name") or ""))
                btn, box, sel = ref_of("button", "+1"), ref_of("textbox", ""), ref_of("combobox", "")
                before = int(b.evaluate("c.textContent", tab))
                # (the extension may be "restarted" between the snapshot and these clicks: refs must survive)
                survive(b, "click", lambda: timed("click(ref)", lambda: b.click("", tab, ref=btn)))
                after = int(survive(b, "evaluate", lambda: timed("evaluate", lambda: b.evaluate("c.textContent", tab))))
                if after < before + 1:   # a click that landed in a disruption gap may legitimately be retried; never lost twice
                    raise AssertionError(f"click did not increment the counter ({before} -> {after})")
                text = f"w{n}-{i}"
                survive(b, "type", lambda: timed("type", lambda: b.type("", text, tab, ref=box)))
                got = b.evaluate("t.value", tab)
                if got != text:
                    raise AssertionError(f"typed {text!r}, field holds {got!r}")
                choice = random.choice(["A", "B", "C"])
                survive(b, "select", lambda: timed("select_option", lambda: b.select_option(tab, ref=sel, label=choice)))
                if b.evaluate("s.options[s.selectedIndex].text", tab) != choice:
                    raise AssertionError("select_option did not take")
                key = random.choice(["ArrowDown", "Escape", "Tab", "Enter"])
                survive(b, "press_key", lambda: timed("press_key", lambda: b.press_key(key, tab)))
                if b.evaluate("k.textContent", tab) != key:
                    raise AssertionError(f"key {key} not seen by the page")
                shot = survive(b, "screenshot", lambda: timed("screenshot", lambda: b.screenshot_ex(tab, format="jpeg", max_width=400)))
                if shot["data"][:2] != b"\xff\xd8":
                    raise AssertionError("screenshot is not a JPEG")
            except (AssertionError, BridgeError, StopIteration) as e:
                with LOCK:
                    FAILURES.append(f"worker {n} iteration {i}: {type(e).__name__}: {e}")
                time.sleep(0.5)
    finally:
        b.close()


def reconnect(timeout: float = 40.0) -> Bridge:
    """A fresh control connection, patient about the relay coming back (launchd waits a few seconds)."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return Bridge()
        except BridgeError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)


def relay_rss_mb() -> float | None:
    try:
        pid = subprocess.check_output(["lsof", "-tiTCP:9333", "-sTCP:LISTEN"], text=True).split()[0]
        return int(subprocess.check_output(["ps", "-o", "rss=", "-p", pid], text=True).strip()) / 1024
    except (subprocess.SubprocessError, IndexError, ValueError, FileNotFoundError):
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--seconds", type=int, default=60)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--no-disrupt", action="store_true", help="don't reset the extension state or restart the relay mid-run")
    ap.add_argument("--max-rss-growth-mb", type=float, default=60.0)
    args = ap.parse_args()

    ctl = Bridge()
    if not ctl.wait_for_extension(5000):
        print("extension not connected; run `hermes-bridge doctor`")
        return 1
    tabs_before = {t["id"] for t in ctl.list_tabs()}
    rss0 = relay_rss_mb()
    holders: list = [[] for _ in range(args.workers)]
    threads = [threading.Thread(target=worker, args=(i, holders[i]), daemon=True) for i in range(args.workers)]
    t_start = time.monotonic()
    [t.start() for t in threads]
    resets = restarts = 0
    next_reset, next_restart = t_start + 12, t_start + 25
    while time.monotonic() - t_start < args.seconds:
        time.sleep(0.25)
        now = time.monotonic()
        if not args.no_disrupt and now >= next_reset:
            next_reset = now + 12
            try:
                ctl.reset_state()
                resets += 1
            except BridgeError:
                pass
        if not args.no_disrupt and now >= next_restart and args.seconds - (now - t_start) > 20:
            next_restart = now + 25
            try:
                ctl.shutdown()
                restarts += 1
            except BridgeError:
                restarts += 1
            time.sleep(1)
            ctl = reconnect()   # a fresh connection to the restarted relay
    STOP.set()
    [t.join(45) for t in threads]

    # clean up and verify nothing leaked
    for _ in range(40):
        try:
            if ctl.wait_for_extension(2000):
                break
        except BridgeError:
            time.sleep(0.5)
    for h in holders:
        for tab in h:
            try:
                ctl.close_tab(tab)
            except BridgeError:
                pass
    time.sleep(0.5)
    leaked = {t["id"] for t in ctl.list_tabs()} - tabs_before
    rss1 = relay_rss_mb()

    secs = time.monotonic() - t_start
    print(f"\n{STATS['ops']} operations in {secs:.0f}s across {args.workers} workers ({STATS['ops'] / secs:.1f}/s); "
          f"{resets} state resets, {restarts} relay restarts; {STATS['disrupted']} calls hit a gap, {STATS['recovered']} recovered")
    print(f"{'operation':<16}{'n':>6}{'p50 ms':>9}{'p95 ms':>9}{'max ms':>9}")
    for name, xs in sorted(LAT.items()):
        xs.sort()
        print(f"{name:<16}{len(xs):>6}{statistics.median(xs):>9.0f}{xs[int(len(xs) * 0.95) - 1] if len(xs) > 1 else xs[0]:>9.0f}{xs[-1]:>9.0f}")
    bad = False
    if FAILURES:
        bad = True
        print(f"\n✗ {len(FAILURES)} failed iteration(s):")
        for f in FAILURES[:10]:
            print("   ", f)
    if leaked:
        bad = True
        print(f"✗ leaked tabs: {sorted(leaked)}")
    if rss0 is not None and rss1 is not None:
        grew = rss1 - rss0
        print(f"relay memory: {rss0:.0f} MB -> {rss1:.0f} MB ({grew:+.0f} MB)")
        if grew > args.max_rss_growth_mb:
            bad = True
            print(f"✗ relay grew by more than {args.max_rss_growth_mb:.0f} MB")
    print("\nsoak FAILED" if bad else "\nsoak passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
