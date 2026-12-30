"""`hermes-bridge secure` — turn on the bridge's two optional protections in one step.

  1. an agent auth token (~/.hermes/bridge-token, mode 600): from then on the relay refuses agents that
     don't have it. Bridge() and the MCP server read the file themselves, so nothing else changes.
  2. extension pinning: the relay accepts only YOUR extension's chrome-extension:// ID, so no other
     installed extension can talk to it. The ID is read from the connected extension (or --extension-id)
     and saved to ~/.hermes/relay.json, which the relay reads at start-up.

Then it restarts the relay if it runs under launchd (otherwise it tells you to). Safe to re-run.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from relay import server
from relay.client import Bridge, BridgeError

LABEL = "com.hermes.chrome-bridge"


def _launchd_kickstart() -> bool:
    if sys.platform != "darwin":
        return False
    target = f"gui/{os.getuid()}/{LABEL}"
    if subprocess.run(["launchctl", "print", target], capture_output=True).returncode != 0:
        return False
    return subprocess.run(["launchctl", "kickstart", "-k", target], capture_output=True).returncode == 0


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(prog="hermes-bridge secure", description=__doc__.split("\n\n")[0])
    ap.add_argument("--extension-id", help="pin this extension ID instead of reading it from the connected extension")
    ap.add_argument("--no-cookies", action="store_true", help="also make the relay refuse cookies_get")
    ap.add_argument("--no-restart", action="store_true", help="write the settings but don't restart the relay")
    ap.add_argument("--url", help="relay URL (default ws://127.0.0.1:9333 or $HERMES_BRIDGE_URL)")
    args = ap.parse_args(argv)

    ext_id = args.extension_id
    if not ext_id:
        try:
            ids = {b.get("extensionId") for b in Bridge(args.url, auto_reconnect=False).list_browsers() if b.get("extensionId")} if args.url else \
                  {b.get("extensionId") for b in Bridge(auto_reconnect=False).list_browsers() if b.get("extensionId")}
        except BridgeError as e:
            print(f"✗ cannot reach the relay to read the extension ID: {e}\n  start it (or pass --extension-id <id>) and run this again", file=sys.stderr)
            return 1
        if len(ids) != 1:
            print("✗ " + ("no connected extension reports its ID (reload the extension; it must be v0.6+)" if not ids else f"several different extensions are connected ({', '.join(sorted(ids))})")
                  + "\n  pass --extension-id <id>", file=sys.stderr)
            return 1
        ext_id = ids.pop()
    if not ext_id.isalnum() or len(ext_id) < 8:
        print(f"✗ {ext_id!r} doesn't look like a Chrome extension ID (32 letters a-p)", file=sys.stderr)
        return 1

    token_path, created = server.init_token()
    print(f"✓ agent token {'created' if created else 'already present'}: {token_path}")

    cfg_path = server.config_file()
    cfg = server.load_config()
    cfg["extensionId"] = ext_id
    if args.no_cookies:
        cfg["noCookies"] = True
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(cfg, indent=1) + "\n")
    print(f"✓ extension pinned to {ext_id} (saved in {cfg_path})" + ("; cookies_get disabled" if cfg.get("noCookies") else ""))

    if args.no_restart:
        print("• not restarting (--no-restart): restart the relay for this to take effect")
        return 0
    if _launchd_kickstart():
        time.sleep(3)
        try:
            info = Bridge(args.url, auto_reconnect=False).ping()
            ok = info.get("auth") == "token" and info.get("extensionPinned")
            print(("✓" if ok else "⚠") + f" relay restarted under launchd: auth={info.get('auth')}, pinned={info.get('extensionPinned')}")
            return 0 if ok else 1
        except BridgeError as e:
            print(f"⚠ relay restarted but is not answering yet ({e}); run `hermes-bridge doctor` in a few seconds")
            return 1
    print("• restart the relay to apply it (stop the running one, then `hermes-bridge relay`); `hermes-bridge doctor` will confirm")
    return 0


if __name__ == "__main__":
    sys.exit(main())
