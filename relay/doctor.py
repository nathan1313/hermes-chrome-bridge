"""`python3 -m relay doctor` — diagnose a Hermes Chrome Bridge install.

Checks, in order: the relay answers; its version/auth/pin settings; that an
extension is connected, is the version in this checkout, and holds every
permission the manifest asks for; that the launchd copy of the relay isn't
stale; and that a real command round-trips. Prints ✓ / ⚠ / ✗ lines and exits
1 if anything is ✗.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Callable

from relay import client as _client
from relay.client import Bridge, BridgeError

REPO = Path(__file__).resolve().parent.parent
LAUNCHD_COPY = Path("~/Library/Application Support/hermes-chrome-bridge/relay/server.py").expanduser()
OK, WARN, FAIL = "✓", "⚠", "✗"


def _manifest() -> dict | None:
    try:
        return json.loads((REPO / "extension" / "manifest.json").read_text())
    except (OSError, ValueError):
        return None


def _relay_version_here() -> str | None:
    try:
        for line in (REPO / "relay" / "server.py").read_text().splitlines():
            if line.startswith("RELAY_VERSION"):
                return line.split("=", 1)[1].strip().strip('"\'')
    except OSError:
        pass
    return None


def run(url: str | None = None, emit: Callable[[str], None] = print) -> bool:
    """Run every check; returns True when nothing is ✗."""
    bad = [False]

    def line(mark: str, msg: str, hint: str = "") -> None:
        emit(f"{mark} {msg}" + (f"\n    → {hint}" if hint else ""))
        if mark == FAIL:
            bad[0] = True

    try:
        t0 = time.monotonic()
        b = Bridge(url or _client.DEFAULT_URL, auto_reconnect=False)
        info = b.ping()
        ms = (time.monotonic() - t0) * 1000
    except BridgeError as e:
        msg = str(e)
        if "unauthorized" in msg:
            line(FAIL, "relay is running but rejected our token", "set HERMES_BRIDGE_TOKEN or fix ~/.hermes/bridge-token to match the relay's")
        else:
            line(FAIL, f"cannot reach the relay: {msg}", "start it: python3 -m relay relay   (or scripts/install_launchd.sh to run at login)")
        return False

    # ── relay ──
    rv, here = info.get("version"), _relay_version_here()
    line(OK, f"relay answers ({ms:.0f} ms), version {rv or 'unknown (old relay)'}")
    if rv is None or (here and rv != here):
        line(WARN, f"relay is {rv or 'older than 0.5'} but this checkout is {here}",
             "restart it (launchd: re-run scripts/install_launchd.sh; by hand: stop it and start python3 -m relay relay)")
    line(OK, f"agent auth: {info.get('auth', 'unknown')}" + ("" if info.get("auth") == "token" else " (any local process can use the bridge; `hermes-bridge secure` to require a token and pin the extension)"))
    tok_file = Path("~/.hermes/bridge-token").expanduser()
    if info.get("auth") == "open" and tok_file.exists():
        line(WARN, f"{tok_file} exists but the relay is running without it", "restart the relay so it picks the token up")
    line(OK if info.get("extensionPinned") else WARN, "extension pinned to one ID" if info.get("extensionPinned") else "extension ID not pinned (other installed extensions could connect)",
         "" if info.get("extensionPinned") else "run `hermes-bridge secure` (or start the relay with --extension-id <id>)")
    if info.get("cookiesAllowed") is False:
        line(OK, "cookies_get is disabled (--no-cookies)")
    if LAUNCHD_COPY.exists():
        try:
            same = LAUNCHD_COPY.read_bytes() == (REPO / "relay" / "server.py").read_bytes()
        except OSError:
            same = True
        line(OK if same else WARN, "launchd copy of the relay matches this checkout" if same else "launchd copy of the relay is out of date",
             "" if same else "re-run scripts/install_launchd.sh")

    # ── browsers / extension ──
    browsers = b.list_browsers()
    if not browsers:
        line(FAIL, "no extension is connected", "open chrome://extensions → reload Hermes Chrome Bridge (or click its toolbar icon); check it isn't pinned to a different ID than the relay's")
        return not bad[0]
    for br in browsers:
        line(OK, f"browser {br['label']!r} connected (extension {br.get('version')}, id {br['id'][:8]})")
    manifest = _manifest()
    for br in browsers:
        if manifest and br.get("version") and br["version"] != manifest["version"]:
            line(WARN, f"{br['label']}: extension is {br['version']} but the checkout is {manifest['version']}",
                 "reload it: python3 -c \"from relay.client import Bridge; Bridge().reload_extension()\"")
    if len(browsers) > 1 and not any(x.get("default") for x in browsers):
        line(WARN, f"{len(browsers)} browsers connected and none selected", "Bridge(browser='Work'), HERMES_BRIDGE_BROWSER, or select_browser()")
        b = None  # commands below would be ambiguous
    if b is None:
        return not bad[0]

    # ── extension self-report ──
    try:
        d = b.diagnose()
        want = set((manifest or {}).get("permissions", []))
        missing = sorted(want - set(d.get("permissions", [])))
        if manifest is None:
            line(WARN, "can't verify extension version/permissions: no extension/manifest.json next to this install",
                 "run doctor from a checkout of the repo to compare against it")
        elif missing:
            line(FAIL, f"extension lacks permission(s): {', '.join(missing)}", "remove and re-add the extension (or approve the new permissions at chrome://extensions)")
        else:
            line(OK, f"extension holds all {len(want)} manifest permissions")
        if {"history", "bookmarks"} <= set(d.get("permissions", [])):
            line(OK, "history & bookmarks search: enabled")
        else:
            line(OK, "history & bookmarks search: off (optional; click the extension's toolbar icon and press \"Allow history & bookmarks search\")")
        line(OK, f"extension up {d['uptimeMs'] / 1000:.0f}s, {len(d['attachedTabs'])} attached tab(s), {d['openDialogs']} open dialog(s)")
        if d["openDialogs"]:
            line(WARN, "a JavaScript dialog is open; commands on that tab fail until handle_dialog", "")
    except BridgeError as e:
        line(WARN, f"extension did not answer `diagnose`: {e}", "it is probably an older version: reload it")

    # ── end to end ──
    try:
        t0 = time.monotonic()
        tabs = b.list_tabs()
        line(OK, f"round trip works: list_tabs → {len(tabs)} tab(s) in {(time.monotonic() - t0) * 1000:.0f} ms")
    except BridgeError as e:
        line(FAIL, f"list_tabs failed: {e}")
    b.close()
    return not bad[0]


def main(argv: list | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="hermes-bridge doctor", description=__doc__.split("\n\n")[0])
    ap.add_argument("--url", help="relay URL (default ws://127.0.0.1:9333 or $HERMES_BRIDGE_URL)")
    args = ap.parse_args(argv)
    ok = run(args.url)
    print("\nall good" if ok else "\nproblems found (see ✗ above)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
