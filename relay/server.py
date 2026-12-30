#!/usr/bin/env python3
"""Hermes Chrome Bridge — local relay.

Listens for the Chrome extension's WebSocket on ws://localhost:9333.
The agent (or any tool) calls this server over the same WebSocket using
the same JSON protocol. We don't add an HTTP layer on top — the
WebSocket IS the API, and the protocol mirrors the extension's
COMMAND_DISPATCH exactly.

Run:
    python3 relay/server.py            # foreground
    python3 relay/server.py --port 9334 # custom port (extension must match)

Stop with Ctrl-C. The server is local-only (binds 127.0.0.1) and
prints every request to stdout for audit.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import hmac
import itertools
import json
import logging
import os
import secrets
import signal
import sys
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any

import websockets
from websockets.exceptions import ConnectionClosed

LOG = logging.getLogger("hermes-bridge")

RELAY_VERSION = "0.7.0"
DEFAULT_PORT = 9333
DEFAULT_HOST = "127.0.0.1"
MAX_MESSAGE = 64 * 1024 * 1024  # full-page screenshots are big base64 blobs
DEFAULT_CMD_TIMEOUT = 30.0
CLOSE_REPLACED = 4001  # extension was superseded by a newer one; don't fight back
DEFAULT_TOKEN_FILE = Path("~/.hermes/bridge-token").expanduser()


def token_file() -> Path:
    return Path(os.environ.get("HERMES_BRIDGE_TOKEN_FILE") or DEFAULT_TOKEN_FILE).expanduser()


def config_file() -> Path:
    return Path(os.environ.get("HERMES_BRIDGE_CONFIG") or "~/.hermes/relay.json").expanduser()


def load_config() -> dict:
    """Relay defaults from ~/.hermes/relay.json ({"extensionId": "...", "noCookies": true}); command-line flags override.
    Written by `hermes-bridge secure`."""
    try:
        cfg = json.loads(config_file().read_text())
        return cfg if isinstance(cfg, dict) else {}
    except (OSError, ValueError):
        return {}


def init_token() -> tuple[Path, bool]:
    """Create the agent auth token file (mode 600) unless it already has content. Returns (path, created)."""
    path = token_file()
    if path.exists() and path.read_text().strip():
        return path, False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(secrets.token_urlsafe(32) + "\n")
    return path, True


def load_token() -> str | None:
    """Optional shared secret for agents. Enabled by creating the token file
    (`server.py --init-token`) or setting HERMES_BRIDGE_TOKEN; with neither,
    the relay is open to local processes exactly as before. The extension
    never needs it: web pages are already kept out by the Origin check."""
    env = os.environ.get("HERMES_BRIDGE_TOKEN")
    if env:
        return env.strip()
    try:
        return token_file().read_text().strip() or None
    except OSError:
        return None


# ── Per-connection state ───────────────────────────────────────────
# Each accepted WebSocket is one of two kinds:
#   - "extension" : the Chrome extension. Exactly one at a time.
#                    We hold the only reference and route requests to it.
#   - "agent"     : a tool/program calling in. Many allowed; they all
#                    share the same extension, queued fairly.
#
# The server doesn't speak a different protocol to each side. It
# forwards `{id, cmd, args}` from any agent to the extension and
# returns `{id, ok, result | error}`. If no extension is connected,
# agents get `{ok: false, error: "extension not connected"}`.

class ExtensionGone(Exception):
    """Raised when a request is in flight and the extension drops."""


class ExtensionError(Exception):
    """The extension executed the command and reported a failure."""


def _cmd_timeout(args: dict) -> float:
    """Relay-side deadline for one forwarded command. Commands that carry
    their own `timeoutMs` (evaluate, wait_for, navigate) get that plus
    headroom so the relay never gives up before the extension does."""
    try:
        own = float(args.get("timeoutMs") or 0) / 1000
    except (TypeError, ValueError):
        own = 0.0
    return max(DEFAULT_CMD_TIMEOUT, own + 10.0)


class Browser:
    """One connected extension = one Chrome profile."""

    def __init__(self, bid: str, ws, hello: dict) -> None:
        self.id = bid
        self.ws = ws
        self.label = str(hello.get("label") or bid[:8])
        self.version = hello.get("version")
        self.user_agent = hello.get("userAgent")
        self.extension_id = hello.get("extensionId")
        self.connected_at = time.time()

    def info(self, default: bool = False) -> dict:
        return {"id": self.id, "label": self.label, "version": self.version, "userAgent": self.user_agent,
                "extensionId": self.extension_id, "connectedAt": self.connected_at, "default": default}


class Relay:
    def __init__(self, token: str | None = None, allow_cookies: bool = True, extension_id: str | None = None) -> None:
        self._token = token
        self._allow_cookies = allow_cookies
        self._extension_id = extension_id
        # Several Chrome profiles can be connected at once, each identified by
        # a stable browserId. A profile reconnecting replaces only itself.
        self._browsers: dict[str, Browser] = {}
        self._agent_count = 0
        self._req_ids = itertools.count(1)
        self._pending: dict[int, tuple[asyncio.Future, str]] = {}  # req id -> (future, browser id)
        # One in-flight command per (browser, tab) (keystrokes/clicks on the
        # same page must not interleave); other tabs, other browsers and
        # tab-less commands run concurrently.
        self._tab_locks: dict[Any, asyncio.Lock] = {}
        self.stop = asyncio.Event()

    # ── Extension-side ─────────────────────────────────────────────
    def _fail_pending(self, browser_id: str, reason: str) -> None:
        for rid, (fut, bid) in list(self._pending.items()):
            if bid == browser_id:
                if not fut.done():
                    fut.set_exception(ExtensionGone(reason))
                self._pending.pop(rid, None)

    async def attach_extension(self, ws, hello: dict | None = None) -> Browser:
        hello = hello or {}
        bid = str(hello.get("browserId") or "default")
        old = self._browsers.get(bid)
        browser = Browser(bid, ws, hello)
        self._browsers[bid] = browser
        if old is not None:
            LOG.info("browser %s (%s) reconnected; replacing its previous connection", browser.label, bid[:8])
            self._fail_pending(bid, "extension reconnected")
            with contextlib.suppress(Exception):
                await old.ws.close(code=CLOSE_REPLACED, reason="replaced")
        LOG.info("extension attached: %s (%s), %d browser(s) connected", browser.label, bid[:8], len(self._browsers))
        return browser

    async def detach_extension(self, ws, browser: Browser | None = None) -> None:
        LOG.info("extension ws closed (code=%s, reason=%s)", ws.close_code, ws.close_reason)
        if browser is not None and self._browsers.get(browser.id) is browser and browser.ws is ws:
            del self._browsers[browser.id]
            LOG.info("extension detached: %s, %d browser(s) left", browser.label, len(self._browsers))
            self._fail_pending(browser.id, "extension disconnected")

    def _handle_extension_msg(self, raw) -> None:
        """Process a message from the extension: `{kind: ping|pong}`
        keepalives are ignored; `{id, ok, result|error}` resolves the
        pending future for that id."""
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return
        if not isinstance(msg, dict) or msg.get("kind") in ("ping", "pong"):
            return
        entry = self._pending.pop(msg.get("id"), None)
        if entry is None or entry[0].done():
            LOG.warning("extension sent response for unknown/expired id=%s", msg.get("id"))
            return
        fut = entry[0]
        if msg.get("ok"):
            fut.set_result(msg.get("result"))
        else:
            fut.set_exception(ExtensionError(msg.get("error") or "extension error"))

    # ── Browser selection ──────────────────────────────────────────
    def _describe(self) -> str:
        return ", ".join(f"{b.label!r} ({b.id[:8]})" for b in self._browsers.values()) or "none"

    def _find(self, sel: str) -> Browser:
        """Resolve an id, label, or unique prefix/substring to a browser."""
        sel_l = sel.lower()
        for test in (lambda b: b.id == sel, lambda b: b.label.lower() == sel_l,
                     lambda b: b.id.startswith(sel), lambda b: sel_l in b.label.lower()):
            hits = [b for b in self._browsers.values() if test(b)]
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                raise ExtensionError(f"browser {sel!r} is ambiguous; connected: {self._describe()}")
        raise ExtensionGone(f"no connected browser matches {sel!r}; connected: {self._describe()}")

    def _pick(self, sel: str | None) -> Browser:
        if sel:
            return self._find(str(sel))
        if not self._browsers:
            raise ExtensionGone("extension not connected")
        if len(self._browsers) > 1:
            raise ExtensionError(f"multiple browsers connected ({self._describe()}); pass browser=… or call select_browser")
        return next(iter(self._browsers.values()))

    # ── Agent-side ─────────────────────────────────────────────────
    async def serve_agent(self, ws, first: str) -> None:
        self._agent_count += 1
        agent_id = self._agent_count
        state: dict = {"browser": None}  # this connection's default browser (select_browser)
        LOG.info("agent #%d connected", agent_id)
        try:
            await self._handle_agent_msg(ws, first, agent_id, state)
            async for raw in ws:
                await self._handle_agent_msg(ws, raw, agent_id, state)
        except ConnectionClosed:
            pass
        finally:
            LOG.info("agent #%d disconnected", agent_id)

    async def _handle_agent_msg(self, ws, raw, agent_id: int, state: dict) -> None:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError as e:
            await ws.send(json.dumps({"ok": False, "error": f"invalid json: {e}"}))
            return
        if not isinstance(msg, dict) or "cmd" not in msg:
            await ws.send(json.dumps({"ok": False, "error": "expected {cmd, args?}"}))
            return

        req_id = msg.get("id")
        if req_id is None:
            req_id = next(self._req_ids)
        if self._token and not hmac.compare_digest(str(msg.get("token", "")).encode(), self._token.encode()):
            LOG.warning("agent #%d rejected: missing/wrong token", agent_id)
            await ws.send(json.dumps({"id": req_id, "ok": False, "error": "unauthorized: bad or missing token (see ~/.hermes/bridge-token)"}))
            await ws.close(code=1008, reason="unauthorized")
            return
        args = msg.get("args") or {}
        if not isinstance(args, dict):
            await ws.send(json.dumps({"id": req_id, "ok": False, "error": "args must be an object"}))
            return

        t0 = time.monotonic()
        try:
            result = await self._dispatch(msg["cmd"], args, msg.get("browser") or state.get("browser"), state)
            reply = {"id": req_id, "ok": True, "result": result}
        except (ExtensionGone, ExtensionError) as e:
            reply = {"id": req_id, "ok": False, "error": str(e)}
        except Exception as e:  # never let one bad call crash the agent
            LOG.exception("dispatch error")
            reply = {"id": req_id, "ok": False, "error": f"{type(e).__name__}: {e}"}
        LOG.info("agent #%d %r -> %s (%.0fms)", agent_id, msg.get("cmd"),
                 "ok" if reply["ok"] else f"error: {reply['error']}",
                 (time.monotonic() - t0) * 1000)
        await ws.send(json.dumps(reply))

    async def _dispatch(self, cmd: str, args: dict, browser_sel: str | None, state: dict) -> Any:
        # Server-side conveniences. The extension handles everything else.
        if cmd == "ping":
            return {"pong": time.time(), "extension_connected": bool(self._browsers), "browsers": len(self._browsers),
                    "version": RELAY_VERSION, "auth": "token" if self._token else "open", "extensionPinned": bool(self._extension_id),
                    "cookiesAllowed": self._allow_cookies}
        if cmd == "wait_for_extension":
            timeout = float(args.get("timeoutMs", 10_000))
            deadline = time.monotonic() + timeout / 1000

            def present() -> bool:
                if not browser_sel:
                    return bool(self._browsers)
                try:
                    self._find(str(browser_sel))
                except ExtensionGone:
                    return False
                except ExtensionError:  # ambiguous: several match, so one is there
                    return True
                return True

            while not present() and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            return {"connected": present()}
        if cmd == "list_browsers":
            default = state.get("browser")
            chosen = None
            with contextlib.suppress(ExtensionGone, ExtensionError):
                chosen = self._find(str(default)).id if default else (next(iter(self._browsers)) if len(self._browsers) == 1 else None)
            return {"browsers": [b.info(default=b.id == chosen) for b in self._browsers.values()]}
        if cmd == "select_browser":
            want = args.get("browser")
            if not want:
                state["browser"] = None
                return {"selected": None}
            b = self._find(str(want))
            state["browser"] = b.id
            return {"selected": b.info(default=True)}
        if cmd == "list_commands":
            return {"extension_cmds": _EXTENSION_CMDS,
                    "server_cmds": ["ping", "wait_for_extension", "list_commands", "list_browsers", "select_browser", "shutdown"]}
        if cmd == "shutdown":
            asyncio.get_running_loop().call_later(0.1, self.stop.set)
            return {"shutting_down": True}

        if cmd == "cookies_get" and not self._allow_cookies:
            raise ExtensionError("cookies_get is disabled (relay started with --no-cookies)")
        browser = self._pick(browser_sel)
        tab = args.get("tabId")
        if tab is None or cmd in _NO_TAB_LOCK:
            return await self._forward_to_extension(browser, cmd, args)
        lock = self._tab_locks.setdefault((browser.id, tab), asyncio.Lock())
        async with lock:
            return await self._forward_to_extension(browser, cmd, args)

    async def _forward_to_extension(self, browser: Browser, cmd: str, args: dict) -> Any:
        if self._browsers.get(browser.id) is not browser:
            raise ExtensionGone("extension disconnected mid-request")
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        req_id = next(self._req_ids)
        self._pending[req_id] = (fut, browser.id)
        try:
            await browser.ws.send(json.dumps({"id": req_id, "cmd": cmd, "args": args}))
            return await asyncio.wait_for(fut, timeout=_cmd_timeout(args))
        except asyncio.TimeoutError:
            raise ExtensionGone(f"extension did not respond within {_cmd_timeout(args):.0f}s for {cmd!r}") from None
        except ConnectionClosed:
            raise ExtensionGone("extension disconnected mid-request") from None
        finally:
            self._pending.pop(req_id, None)


# Commands the extension knows how to execute. Mirrors COMMAND_DISPATCH
# in extension/background.js. Kept here so the server can validate /
# document / list them without round-tripping to the extension.
_EXTENSION_CMDS = [
    "list_tabs",
    "attach",
    "detach",
    "get_url",
    "get_text",
    "get_title",
    "evaluate",
    "navigate",
    "click",
    "type",
    "click_by_text",
    "frame_tree",
    "click_at_xy",
    "type_at_xy",
    "query",
    "screenshot",
    "wait_for",
    "cookies_get",
    "new_tab",
    "close_tab",
    "activate_tab",
    "press_key",
    "scroll",
    "hover",
    "reload_extension",
    "list_targets",
    "snapshot",
    "handle_dialog",
    "get_dialog",
    "configure",
    "wait_for_url",
    "wait_for_text",
    "wait_for_idle",
    "network_log",
    "console_log",
    "upload_file",
    "select_option",
    "drag",
    "group_tab",
    "ungroup_tab",
    "close_group",
    "batch",
    "form_fill",
    "resize_window",
    "list_downloads",
    "wait_for_download",
    "remove_download",
    "go_back",
    "go_forward",
    "reload",
    "get_events",
    "print_to_pdf",
    "fetch_bytes",
    "diagnose",
    "reset_state",
    "drop_files",
    "choose_file",
    "network_body",
    "export_har",
    "mock_response",
    "block_requests",
    "network_rules",
    "clear_network_rules",
    "emulate",
    "clear_emulation",
    "run_js",
    "search_tabs",
    "history_search",
    "bookmark_search",
]

# These must run even while another command on the same tab is stuck behind
# a JavaScript dialog, otherwise the dialog could never be dismissed.
_NO_TAB_LOCK = {"handle_dialog", "get_dialog"}  # kept in sync with COMMAND_DISPATCH by scripts/qa_test.py


# ── Server entry point ─────────────────────────────────────────────

def make_origin_check(extension_id: str | None):
    """Any web page can open a WebSocket to localhost (WebSockets are not
    subject to CORS), which would let a hostile site drive the user's
    logged-in browser. Browsers always attach an Origin header; the real
    extension sends `chrome-extension://<id>` and local agents send none.
    Anything else is refused during the handshake. With `extension_id`
    pinned, other installed extensions are refused too."""
    allowed = f"chrome-extension://{extension_id}" if extension_id else None

    def check(connection, request):
        origin = request.headers.get("Origin")
        if origin is None:
            return None
        ok = origin == allowed if allowed else origin.startswith("chrome-extension://")
        if not ok:
            LOG.warning("rejected connection from origin %r", origin)
            return connection.respond(HTTPStatus.FORBIDDEN, "forbidden origin\n")
        return None
    return check


def make_handler(relay: Relay):
    async def handler(ws) -> None:
        """First message from a new socket decides which side it is."""
        try:
            first = await asyncio.wait_for(ws.recv(), timeout=5)
        except (asyncio.TimeoutError, ConnectionClosed):
            with contextlib.suppress(Exception):
                await ws.close(code=1008, reason="hello timeout")
            return
        try:
            hello = json.loads(first)
        except json.JSONDecodeError:
            await ws.close(code=1008, reason="first message not JSON")
            return
        if not isinstance(hello, dict):
            await ws.close(code=1008, reason="first message must be an object")
            return

        if hello.get("kind") == "extension":
            LOG.info("extension origin: %s", ws.request.headers.get("Origin") if getattr(ws, "request", None) else "?")
            browser = await relay.attach_extension(ws, hello)
            try:
                async for raw in ws:
                    relay._handle_extension_msg(raw)
            except ConnectionClosed:
                pass
            finally:
                await relay.detach_extension(ws, browser)
            return

        if "cmd" not in hello:
            await ws.close(code=1008, reason="first message must be {cmd, args?}")
            return
        await relay.serve_agent(ws, first)
    return handler


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--quiet", action="store_true", help="less log noise")
    parser.add_argument("--log-file", help="append logs here instead of stderr")
    cfg = load_config()
    parser.add_argument("--no-cookies", action="store_true", default=bool(cfg.get("noCookies")), help="refuse the cookies_get command")
    parser.add_argument("--extension-id", default=os.environ.get("HERMES_BRIDGE_EXTENSION_ID") or cfg.get("extensionId"),
                        help="only accept this chrome-extension:// ID (see the 'extension origin' log line; `hermes-bridge secure` saves it)")
    parser.add_argument("--init-token", action="store_true",
                        help="create the agent auth token file (mode 600) and exit; the relay then requires it")
    args = parser.parse_args()

    if args.init_token:
        path, created = init_token()
        print(f"created {path} — restart the relay; Bridge() picks the token up automatically" if created else f"token already exists: {path}")
        return

    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(asctime)s [%(name)s] %(message)s",
        datefmt="%H:%M:%S",
        **({"filename": args.log_file} if args.log_file else {}),
    )
    token = load_token()
    LOG.info("agent auth: %s", "token required" if token else "open (no token configured)")
    if cfg:
        LOG.info("config loaded from %s", config_file())
    relay = Relay(token=token, allow_cookies=not args.no_cookies, extension_id=args.extension_id)
    h = make_handler(relay)

    LOG.info("listening on ws://%s:%d", args.host, args.port)
    # The extension sends its own application-level keepalive ping every
    # 20s (KEEPALIVE_MS in background.js). We deliberately do NOT
    # set ping_interval here — the websockets library's WS-protocol
    # pings fire at ping_interval and kill the connection after
    # ping_timeout if the SW doesn't pong in time. Chrome's MV3 service
    # worker is sluggish to pong under load, which produced a tight
    # attach/detach loop. Trust the app-level keepalive instead.
    async with websockets.serve(
        h,
        args.host,
        args.port,
        ping_interval=None,
        max_size=MAX_MESSAGE,
        process_request=make_origin_check(args.extension_id),
    ):
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, relay.stop.set)
        await relay.stop.wait()
    LOG.info("bye")


def cli() -> None:
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except OSError as e:
        if e.errno in (48, 98):  # EADDRINUSE on macOS / Linux
            sys.exit(f"port already in use: another relay is probably running. Stop it with\n"
                     f"  python3 -c \"from relay.client import Bridge; Bridge().shutdown()\"\n"
                     f"or pick another port with --port (the extension must match).")
        raise


if __name__ == "__main__":
    cli()
