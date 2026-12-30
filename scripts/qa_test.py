#!/usr/bin/env python3
"""Behavioral QA for hermes-chrome-bridge. Runs against a freshly started
relay and exercises the error paths the smoke test skips.

Assumes the relay is already running on 127.0.0.1:9333. If not, this
script starts one in the background and tears it down at exit.

Each test is independent: a failure in one doesn't skip the others.
Output is structured (✓ pass / ✗ fail / ⚠ warn); the exit code is 1 if
any test failed.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

# Isolate from the developer's real token: tests run an open relay unless
# they opt into a token explicitly.
os.environ["HERMES_BRIDGE_TOKEN_FILE"] = "/nonexistent/hermes-token"
os.environ.pop("HERMES_BRIDGE_TOKEN", None)

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from relay.client import Bridge, BridgeError  # noqa: E402

import websockets  # noqa: E402
from relay.server import _cmd_timeout  # noqa: E402
from relay import pdftext  # noqa: E402
sys.path.insert(0, str(HERE))
import pdf_fixtures  # noqa: E402

PORT = int(os.environ.get("BRIDGE_TEST_PORT", "9334"))  # off the dev port

PASS = "✓"
FAIL = "✗"
WARN = "⚠"


def start_relay(*extra: str, env_extra: dict | None = None) -> subprocess.Popen:
    """Start the relay in the background on PORT. Returns the process."""
    with contextlib.suppress(OSError):
        socket.create_connection(("127.0.0.1", PORT), timeout=0.2).close()
        raise RuntimeError(f"port {PORT} already in use (stale relay from an earlier run?)")
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    env.update(env_extra or {})
    p = subprocess.Popen(
        [sys.executable, str(HERE.parent / "relay" / "server.py"), "--port", str(PORT), "--quiet", *extra],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # Wait for socket
    for _ in range(100):
        if p.poll() is not None:
            raise RuntimeError(f"relay exited during startup (code {p.returncode}); port {PORT} busy?")
        with contextlib.suppress(OSError):
            with socket.create_connection(("127.0.0.1", PORT), timeout=0.2):
                return p
        time.sleep(0.1)
    stop_relay(p)  # never leave a half-started relay behind
    raise RuntimeError(f"relay did not bind to port {PORT} in 10s")


def stop_relay(p: subprocess.Popen) -> None:
    p.terminate()
    try:
        p.wait(timeout=3)
    except subprocess.TimeoutExpired:
        p.kill()


FAILURES: list[str] = []


def test(name: str, fn) -> None:
    try:
        fn()
        print(f"  {PASS} {name}")
    except AssertionError as e:
        print(f"  {FAIL} {name}: {e}")
        FAILURES.append(name)
    except Exception as e:
        print(f"  {FAIL} {name}: {type(e).__name__}: {e}")
        FAILURES.append(name)


def expect_raises(fn, exc_type, name: str) -> None:
    try:
        fn()
    except exc_type:
        print(f"  {PASS} {name}")
        return
    except Exception as e:
        print(f"  {FAIL} {name}: expected {exc_type.__name__}, got {type(e).__name__}: {e}")
        return
    print(f"  {FAIL} {name}: expected {exc_type.__name__}, nothing raised")


# ─── async tests via websockets directly ──────────────────────────

async def _hello_timeout_test() -> None:
    """The relay closes WS that don't send a hello within ~5s."""
    async with websockets.connect(f"ws://127.0.0.1:{PORT}") as ws:
        # Don't send anything. The server should close us with 1008.
        await asyncio.wait_for(ws.wait_closed(), timeout=8)
        assert ws.close_code == 1008, f"expected 1008, got {ws.close_code}"


def test_hello_timeout() -> None:
    asyncio.run(_hello_timeout_test())


async def _first_message_must_be_json_test() -> None:
    """The relay should close connections that send non-JSON first."""
    async with websockets.connect(f"ws://127.0.0.1:{PORT}") as ws:
        await ws.send(b"not json at all {{{")
        # The server's handler will close with code 1008.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(ws.recv(), timeout=3)
        # The close frame is exposed via the close_code attribute after wait_closed.
        await asyncio.wait_for(ws.wait_closed(), timeout=3)
        assert ws.close_code == 1008, f"expected close code 1008, got {ws.close_code}"


def test_first_message_must_be_json() -> None:
    asyncio.run(_first_message_must_be_json_test())


async def _first_message_must_have_cmd_test() -> None:
    """A non-extension JSON message without a 'cmd' field is rejected."""
    async with websockets.connect(f"ws://127.0.0.1:{PORT}") as ws:
        await ws.send(json.dumps({"id": 1, "args": {}}))  # no cmd
        with contextlib.suppress(Exception):
            await asyncio.wait_for(ws.recv(), timeout=3)
        await asyncio.wait_for(ws.wait_closed(), timeout=3)
        assert ws.close_code == 1008, f"expected 1008, got {ws.close_code}"


def test_first_message_must_have_cmd() -> None:
    asyncio.run(_first_message_must_have_cmd_test())


async def _unknown_command_test() -> None:
    """A command the server doesn't recognize is forwarded to the
    extension. With no extension connected, we get
    {ok:false, error: "extension not connected"}."""
    async with websockets.connect(f"ws://127.0.0.1:{PORT}") as ws:
        await ws.send(json.dumps({"id": 1, "cmd": "this_does_not_exist"}))
        raw = await asyncio.wait_for(ws.recv(), timeout=3)
        msg = json.loads(raw)
        assert msg["id"] == 1, f"id mismatch: {msg}"
        assert msg["ok"] is False, f"expected ok:false, got {msg}"
        assert "extension not connected" in msg.get("error", ""), f"expected ext-not-connected error, got: {msg}"


def test_unknown_command() -> None:
    asyncio.run(_unknown_command_test())


async def _bad_json_request_test() -> None:
    """A valid first message followed by invalid JSON returns ok:false, not a crash."""
    async with websockets.connect(f"ws://127.0.0.1:{PORT}") as ws:
        await ws.send(json.dumps({"id": 1, "cmd": "ping"}))
        # The first message is processed (ping), then we send garbage.
        await asyncio.wait_for(ws.recv(), timeout=3)
        await ws.send(b"{not json")
        raw = await asyncio.wait_for(ws.recv(), timeout=3)
        msg = json.loads(raw)
        assert msg["ok"] is False, f"expected ok:false, got {msg}"
        assert "invalid json" in msg.get("error", "").lower(), f"error: {msg}"


def test_bad_json_request() -> None:
    asyncio.run(_bad_json_request_test())


async def _request_without_id_test() -> None:
    """A request without an id gets one auto-assigned. We round-trip the
    request-id-less payload and check we get *some* id back (any int)."""
    async with websockets.connect(f"ws://127.0.0.1:{PORT}") as ws:
        await ws.send(json.dumps({"cmd": "ping"}))  # no id
        raw = await asyncio.wait_for(ws.recv(), timeout=3)
        msg = json.loads(raw)
        assert "id" in msg, f"response missing id: {msg}"
        assert msg["ok"] is True, f"expected ok:True, got {msg}"
        # The server should have assigned an id (sequential).
        assert isinstance(msg["id"], int), f"id should be int, got {type(msg['id'])}"


def test_request_without_id() -> None:
    asyncio.run(_request_without_id_test())


async def _concurrent_agents_test() -> None:
    """Two agents can talk to the relay simultaneously without
    stepping on each other's responses."""
    async def agent(agent_id: int, results: list) -> None:
        async with websockets.connect(f"ws://127.0.0.1:{PORT}") as ws:
            for n in range(3):
                await ws.send(json.dumps({"id": f"{agent_id}-{n}", "cmd": "ping"}))
                raw = await asyncio.wait_for(ws.recv(), timeout=3)
                msg = json.loads(raw)
                results.append(msg["id"])

    results: list = []
    await asyncio.gather(agent(1, results), agent(2, results))
    assert sorted(results) == ["1-0", "1-1", "1-2", "2-0", "2-1", "2-2"], f"ids got crossed: {results}"


def test_concurrent_agents() -> None:
    asyncio.run(_concurrent_agents_test())


def test_loopback_only() -> None:
    """The relay must NOT bind to 0.0.0.0 or any non-loopback interface."""
    # We can't easily test the *absence* of a non-loopback bind, but we
    # can confirm the listening socket is on 127.0.0.1, not 0.0.0.0.
    out = subprocess.check_output(["lsof", "-i", f":{PORT}", "-sTCP:LISTEN"]).decode()
    assert "127.0.0.1" in out or "localhost" in out, f"relay not on loopback: {out}"
    assert "0.0.0.0" not in out and "*" not in out, f"relay bound to all interfaces: {out}"


def test_ping_idempotent() -> None:
    """Server-side ping is idempotent and doesn't burn the extension slot."""
    with Bridge(f"ws://127.0.0.1:{PORT}") as b:
        for _ in range(10):
            r = b.ping()
            assert "pong" in r, r
            assert r["extension_connected"] is False, r


def test_list_commands_includes_both() -> None:
    with Bridge(f"ws://127.0.0.1:{PORT}") as b:
        r = b.list_commands()
        # Server-side commands
        assert "ping" in r["server_cmds"], r
        assert "wait_for_extension" in r["server_cmds"], r
        # Extension-side commands (the actual feature surface)
        ext = set(r["extension_cmds"])
        for needed in {"list_tabs", "evaluate", "click", "type", "screenshot"}:
            assert needed in ext, f"missing {needed}: {r}"


def test_wait_for_extension_times_out_cleanly() -> None:
    """wait_for_extension with no extension connected returns False after timeout."""
    with Bridge(f"ws://127.0.0.1:{PORT}") as b:
        t0 = time.time()
        result = b.wait_for_extension(timeout_ms=500)
        elapsed = time.time() - t0
        assert result is False, result
        # Should return promptly, not hang for the default 10s.
        assert elapsed < 3.0, f"wait_for_extension took {elapsed:.1f}s"


# ─── fake extension: exercises the forwarding path ────────────────

EXT_ORIGIN = {"Origin": "chrome-extension://fakefakefakefake"}


class FakeExtension:
    """Plays the Chrome extension on its own thread/loop. `handlers` maps a
    command name to `async fn(args) -> result` (raise to report an error)."""

    def __init__(self, handlers: dict, browser_id: str | None = None, label: str | None = None, extension_id: str | None = None) -> None:
        self.handlers = handlers
        self.hello = {"kind": "extension", **({"browserId": browser_id} if browser_id else {}), **({"label": label} if label else {}),
                      **({"extensionId": extension_id} if extension_id else {})}
        self.close_code: int | None = None
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._stop: asyncio.Event | None = None
        self._ws = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        assert self._ready.wait(5), "fake extension never connected"

    def _run(self) -> None:
        self._loop.run_until_complete(self._main())

    async def _main(self) -> None:
        self._stop = asyncio.Event()
        async with websockets.connect(f"ws://127.0.0.1:{PORT}", additional_headers=EXT_ORIGIN) as ws:
            self._ws = ws
            await ws.send(json.dumps(self.hello))
            # The relay attaches us asynchronously; confirm via a ping later.
            self._ready.set()
            tasks = set()
            async def serve() -> None:
                async for raw in ws:
                    msg = json.loads(raw)
                    t = asyncio.create_task(self._answer(ws, msg))
                    tasks.add(t)
                    t.add_done_callback(tasks.discard)
            srv = asyncio.create_task(serve())
            stop = asyncio.create_task(self._stop.wait())
            await asyncio.wait({srv, stop}, return_when=asyncio.FIRST_COMPLETED)
            for t in (srv, stop, *tasks):
                t.cancel()
            await asyncio.gather(srv, stop, *tasks, return_exceptions=True)
        self.close_code = ws.close_code

    async def _answer(self, ws, msg) -> None:
        fn = self.handlers.get(msg["cmd"])
        try:
            if fn is None:
                raise RuntimeError(f"unknown command: {msg['cmd']}")
            reply = {"id": msg["id"], "ok": True, "result": await fn(msg.get("args") or {})}
        except Exception as e:
            reply = {"id": msg["id"], "ok": False, "error": str(e)}
        with contextlib.suppress(Exception):
            await ws.send(json.dumps(reply))

    def drop(self) -> None:
        """Abruptly close the socket (simulates the MV3 worker dying)."""
        self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(3)

    def close(self) -> None:
        if self._thread.is_alive():
            self.drop()


@contextlib.contextmanager
def fake_extension(handlers: dict):
    ext = FakeExtension(handlers)
    try:
        with Bridge(f"ws://127.0.0.1:{PORT}") as b:
            assert b.wait_for_extension(timeout_ms=3000), "relay never registered the fake extension"
        yield ext
    finally:
        ext.close()
        time.sleep(0.15)  # let the relay process the detach


def test_forwarding_roundtrip() -> None:
    async def tabs(_): return [{"id": 7, "url": "https://example.com"}]
    async def evaluate(a): return {"result": a["expression"].upper()}
    with fake_extension({"list_tabs": tabs, "evaluate": evaluate}):
        with Bridge(f"ws://127.0.0.1:{PORT}") as b:
            assert b.list_tabs()[0]["id"] == 7
            assert b.evaluate("abc", tab_id=7) == "ABC"
            assert b.ping()["extension_connected"] is True


def test_evaluate_undefined_result_is_none() -> None:
    async def evaluate(_): return {}  # page returned undefined; key missing
    with fake_extension({"evaluate": evaluate, "query": evaluate}):
        with Bridge(f"ws://127.0.0.1:{PORT}") as b:
            assert b.evaluate("void 0", tab_id=1) is None
            assert b.query("void 0", tab_id=1) is None


def test_extension_error_propagates_and_relay_survives() -> None:
    async def boom(_): raise RuntimeError("selector matched no element")
    async def ok(_): return {"clicked": True}
    with fake_extension({"click": boom, "click_at_xy": ok}):
        with Bridge(f"ws://127.0.0.1:{PORT}") as b:
            try:
                b.click("#nope", tab_id=1)
            except BridgeError as e:
                assert "selector matched no element" in str(e), e
                assert "RuntimeError" not in str(e), f"error should be passed through verbatim: {e}"
            else:
                raise AssertionError("expected BridgeError")
            assert b.click_at_xy(1, 2, tab_id=1)["clicked"] is True


def test_different_tabs_parallel_same_tab_serial() -> None:
    async def slow(_):
        await asyncio.sleep(0.5)
        return {"ok": 1}
    def run_pair(tabs) -> float:
        def call(tab):
            with Bridge(f"ws://127.0.0.1:{PORT}") as b:
                b._request("get_text", {"tabId": tab})
        ths = [threading.Thread(target=call, args=(t,)) for t in tabs]
        t0 = time.monotonic()
        [t.start() for t in ths]
        [t.join() for t in ths]
        return time.monotonic() - t0
    with fake_extension({"get_text": slow}):
        par = run_pair([1, 2])
        ser = run_pair([3, 3])
    assert par < 0.9, f"different tabs should overlap, took {par:.2f}s"
    assert ser >= 0.95, f"same tab must serialize, took {ser:.2f}s"


def test_slow_command_does_not_block_other_agents() -> None:
    """Regression: a global lock used to stall *every* agent behind one slow call."""
    async def slow(_):
        await asyncio.sleep(1.0)
        return {}
    async def fast(_): return {"x": 1}
    with fake_extension({"wait_for": slow, "list_tabs": fast}):
        t = threading.Thread(target=lambda: Bridge(f"ws://127.0.0.1:{PORT}")._request("wait_for", {"tabId": 1}))
        t.start()
        time.sleep(0.2)
        with Bridge(f"ws://127.0.0.1:{PORT}") as b:
            t0 = time.monotonic()
            b.list_tabs()
            assert time.monotonic() - t0 < 0.5, "list_tabs queued behind an unrelated slow command"
        t.join()


def test_extension_drop_fails_inflight_fast() -> None:
    """A state-changing command in flight when the extension dies must fail
    promptly (reads are retried by the client instead; see the gap test)."""
    async def hang(_): await asyncio.sleep(30)
    with fake_extension({"click": hang}) as ext:
        threading.Timer(0.3, ext.drop).start()
        with Bridge(f"ws://127.0.0.1:{PORT}") as b:
            t0 = time.monotonic()
            try:
                b.click("#x", tab_id=1)
            except BridgeError as e:
                assert "extension" in str(e), e
            else:
                raise AssertionError("expected BridgeError")
            assert time.monotonic() - t0 < 3, "in-flight request should fail when the extension drops"


def test_second_extension_evicts_first_with_4001() -> None:
    async def ok(_): return {}
    with fake_extension({"list_tabs": ok}) as first:
        second = FakeExtension({"list_tabs": ok})
        try:
            first._thread.join(3)
            assert first.close_code == 4001, f"evicted extension should see 4001, got {first.close_code}"
        finally:
            second.close()


def test_browser_origin_rejected() -> None:
    async def go() -> None:
        for origin in ("https://evil.example", "null"):
            try:
                async with websockets.connect(f"ws://127.0.0.1:{PORT}", additional_headers={"Origin": origin}) as ws:
                    await ws.send(json.dumps({"cmd": "ping"}))
                    await asyncio.wait_for(ws.recv(), timeout=2)
            except websockets.exceptions.InvalidStatus as e:
                assert e.response.status_code == 403, e.response.status_code
            else:
                raise AssertionError(f"origin {origin!r} was not rejected")
    asyncio.run(go())


def test_cmd_timeout_honours_command_timeout() -> None:
    assert _cmd_timeout({}) == 30
    assert _cmd_timeout({"timeoutMs": 60_000}) == 70  # wait_for 60s must not die at 30s
    assert _cmd_timeout({"timeoutMs": "garbage"}) == 30


def test_command_list_matches_extension() -> None:
    src = (HERE.parent / "extension" / "background.js").read_text()
    block = src[src.index("const COMMAND_DISPATCH"):]
    block = block[:block.index("};")]
    in_js = set(re.findall(r"^\s+(\w+):\s*cmd\w+,", block, re.M))
    with Bridge(f"ws://127.0.0.1:{PORT}") as b:
        in_relay = set(b.list_commands()["extension_cmds"])
    assert in_js == in_relay, f"drift: only in JS={in_js - in_relay}, only in relay={in_relay - in_js}"


def test_shutdown_kills_server() -> None:
    """`shutdown` stops a (separate) relay cleanly with exit code 0."""
    global PORT
    saved, PORT = PORT, PORT + 1
    try:
        p = start_relay()
        with Bridge(f"ws://127.0.0.1:{PORT}") as b:
            b.shutdown()
        assert p.wait(timeout=5) == 0, "relay should exit 0 after shutdown"
    finally:
        PORT = saved


# ─── token auth, --no-cookies, client auto-reconnect ──────────────

@contextlib.contextmanager
def alt_relay(*extra: str, env_extra: dict | None = None):
    """A throwaway relay on PORT+2 (PORT is rebound for the helpers)."""
    global PORT
    saved, PORT = PORT, PORT + 2
    p = start_relay(*extra, env_extra=env_extra)
    try:
        yield p
    finally:
        stop_relay(p)
        PORT = saved


def test_token_required_when_configured() -> None:
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        tok = Path(d) / "tok"
        init = subprocess.run([sys.executable, str(HERE.parent / "relay" / "server.py"), "--init-token"],
                              env={**os.environ, "HERMES_BRIDGE_TOKEN_FILE": str(tok)}, capture_output=True, text=True)
        assert init.returncode == 0 and tok.exists(), init.stderr
        assert oct(tok.stat().st_mode & 0o777) == "0o600", oct(tok.stat().st_mode)
        with alt_relay(env_extra={"HERMES_BRIDGE_TOKEN_FILE": str(tok)}):
            url = f"ws://127.0.0.1:{PORT}"
            async def no_token() -> dict:
                async with websockets.connect(url) as ws:
                    await ws.send(json.dumps({"id": 1, "cmd": "ping"}))
                    return json.loads(await asyncio.wait_for(ws.recv(), 3))
            r = asyncio.run(no_token())
            assert r["ok"] is False and "unauthorized" in r["error"], r
            os.environ["HERMES_BRIDGE_TOKEN_FILE"] = str(tok)  # client reads it like a real user would
            try:
                with Bridge(url) as b:
                    assert "pong" in b.ping()
            finally:
                os.environ["HERMES_BRIDGE_TOKEN_FILE"] = "/nonexistent/hermes-token"
            os.environ["HERMES_BRIDGE_TOKEN"] = "wrong"
            try:
                with Bridge(url) as b:
                    try:
                        b.ping()
                    except BridgeError as e:
                        assert "unauthorized" in str(e), e
                    else:
                        raise AssertionError("wrong token accepted")
            finally:
                os.environ.pop("HERMES_BRIDGE_TOKEN")


def test_no_cookies_flag() -> None:
    with alt_relay("--no-cookies"):
        with Bridge(f"ws://127.0.0.1:{PORT}") as b:
            try:
                b.cookies_get(1)
            except BridgeError as e:
                assert "disabled" in str(e), e
            else:
                raise AssertionError("cookies_get allowed with --no-cookies")


def test_client_reconnects_for_reads_not_writes() -> None:
    async def tabs(_): return [{"id": 1}]
    async def click(_): return {"ok": True}
    with alt_relay() as p1:
        b = Bridge(f"ws://127.0.0.1:{PORT}")
        assert "pong" in b.ping()
        stop_relay(p1)
        p2 = start_relay()
        try:
            # Read: transparently retried on a fresh connection.
            assert "pong" in b.ping(), "ping should survive a relay restart"
            # Write: after another drop, must NOT be silently re-sent.
            stop_relay(p2)
            p2 = start_relay()
            try:
                b.click("#x", tab_id=1)
            except BridgeError as e:
                assert "not re-sent" in str(e) or "closed" in str(e), e
            else:
                raise AssertionError("click after relay restart should raise, not silently retry")
            assert "pong" in b.ping(), "client should be usable again afterwards"
        finally:
            b.close()
            stop_relay(p2)


def test_read_waits_out_extension_gap() -> None:
    """list_tabs issued while the extension is away succeeds once it returns."""
    async def tabs(_): return [{"id": 9}]
    with alt_relay():
        b = Bridge(f"ws://127.0.0.1:{PORT}")
        box: dict = {}
        th = threading.Thread(target=lambda: box.setdefault("r", b.list_tabs()))
        th.start()
        time.sleep(0.8)
        ext = FakeExtension({"list_tabs": tabs})
        try:
            th.join(10)
            assert box.get("r") == [{"id": 9}], box
        finally:
            ext.close()
            b.close()


# ─── v0.3: pinning, dialog lock, client ↔ extension contract ─────

def test_extension_id_pinning() -> None:
    async def go() -> None:
        url = f"ws://127.0.0.1:{PORT}"
        # right extension: attaches fine
        async with websockets.connect(url, additional_headers={"Origin": "chrome-extension://abcdef"}) as ws:
            await ws.send(json.dumps({"kind": "extension"}))
            await asyncio.sleep(0.2)
        # a different installed extension: refused at the handshake
        try:
            async with websockets.connect(url, additional_headers={"Origin": "chrome-extension://someoneelse"}):
                raise AssertionError("other extension was accepted")
        except websockets.exceptions.InvalidStatus as e:
            assert e.response.status_code == 403
        # local agents (no Origin) are unaffected
        async with websockets.connect(url) as ws:
            await ws.send(json.dumps({"id": 1, "cmd": "ping"}))
            assert json.loads(await asyncio.wait_for(ws.recv(), 3))["ok"] is True
    with alt_relay("--extension-id", "abcdef"):
        asyncio.run(go())


def test_handle_dialog_bypasses_stuck_tab() -> None:
    """A command frozen behind a JS dialog holds the tab lock; handle_dialog
    must still get through or the dialog could never be dismissed."""
    release = {"ev": None}
    async def stuck(_):
        await asyncio.sleep(1.5)
        return {"result": "finally"}
    async def handle(a):
        return {"handled": True, "accepted": a.get("accept")}
    with fake_extension({"evaluate": stuck, "handle_dialog": handle}):
        box: dict = {}
        th = threading.Thread(target=lambda: box.setdefault("r", Bridge(f"ws://127.0.0.1:{PORT}").evaluate("1", tab_id=5)))
        th.start()
        time.sleep(0.3)
        with Bridge(f"ws://127.0.0.1:{PORT}") as b:
            t0 = time.monotonic()
            assert b.handle_dialog(5, accept=False)["handled"] is True
            assert time.monotonic() - t0 < 0.5, "handle_dialog queued behind the stuck command"
        th.join()
        assert box["r"] == "finally"


def test_client_sends_the_arguments_the_extension_reads() -> None:
    """Pin the wire format of every new client method (a typo here fails silently in Chrome)."""
    seen: dict = {}
    def rec(name, ret=None):
        async def h(a):
            seen[name] = a
            return ret if ret is not None else {}
        return h
    names = ["group_tab", "ungroup_tab", "close_group", "snapshot", "handle_dialog", "get_dialog", "configure", "wait_for_url", "wait_for_text", "wait_for_idle",
             "upload_file", "select_option", "drag", "console_log", "network_log", "click", "type", "scroll", "hover",
             "new_tab", "press_key"]
    handlers = {n: rec(n) for n in names}
    handlers["console_log"] = rec("console_log", {"entries": []})
    handlers["network_log"] = rec("network_log", {"requests": []})
    handlers["wait_for_text"] = rec("wait_for_text", {"found": True})
    handlers["wait_for_idle"] = rec("wait_for_idle", {"idle": True})
    with fake_extension(handlers):
        with Bridge(f"ws://127.0.0.1:{PORT}") as b:
            b.snapshot(3, frames=False, viewport_only=True, max_elements=50)
            assert seen["snapshot"] == {"tabId": 3, "frames": False, "viewportOnly": True, "max": 50, "query": None, "roles": None, "mode": "elements", "source": None}, seen["snapshot"]
            b.handle_dialog(3, accept=False, text="x")
            assert seen["handle_dialog"] == {"tabId": 3, "accept": False, "text": "x"}
            b.configure(dialog_policy="accept", idle_detach_ms=0)
            assert seen["configure"] == {"dialogPolicy": "accept", "idleDetachMs": 0, "tabGroup": None, "settleMs": None, "browserLabel": None, "indicator": None, "actionTimeoutMs": None}, seen["configure"]
            b.wait_for_url(3, pattern="^https://a", timeout_ms=900)
            assert seen["wait_for_url"] == {"tabId": 3, "url": None, "pattern": "^https://a", "timeoutMs": 900}
            assert b.wait_for_text("hi", 3, timeout_ms=500) and seen["wait_for_text"]["text"] == "hi"
            assert b.wait_for_idle(3, idle_ms=200, timeout_ms=900) and seen["wait_for_idle"] == {"tabId": 3, "idleMs": 200, "timeoutMs": 900}
            b.upload_file(3, "~/x.txt", ref="e4")
            up = seen["upload_file"]
            assert up["ref"] == "e4" and up["files"][0].endswith("/x.txt") and up["files"][0].startswith("/"), up
            b.select_option(3, ref="e2", label="Canada")
            assert seen["select_option"]["label"] == "Canada" and seen["select_option"]["ref"] == "e2"
            b.drag(3, from_ref="e1", to_xy=(5, 6), steps=3)
            d = seen["drag"]
            assert (d["fromRef"], d["toX"], d["toY"], d["steps"]) == ("e1", 5, 6, 3), d
            b.console_log(3, level="error", limit=5, clear=True)
            assert seen["console_log"] == {"tabId": 3, "level": "error", "limit": 5, "clear": True}
            b.network_log(3, filter="api", failed_only=True)
            assert seen["network_log"]["filter"] == "api" and seen["network_log"]["failedOnly"] is True
            b.click("", 3, ref="e9")
            assert seen["click"]["ref"] == "e9"
            b.type("", "x", 3, ref="e8")
            assert seen["type"]["ref"] == "e8"
            b.group_tab(3, "Mine"); assert seen["group_tab"] == {"tabId": 3, "title": "Mine"}, seen["group_tab"]
            b.group_tab(3); assert seen["group_tab"]["title"] is None
            b.ungroup_tab(3); assert seen["ungroup_tab"] == {"tabId": 3}
            b.close_group(); assert seen["close_group"] == {"title": None}
            b.new_tab("https://a.test/", group=False); assert seen["new_tab"]["group"] is False
            b.configure(tab_group=""); assert seen["configure"]["tabGroup"] == ""
            b.press_key("a", 3, modifiers=["Meta"], times=2)
            assert seen["press_key"] == {"tabId": 3, "key": "a", "modifiers": ["Meta"], "times": 2}


# ─── MCP server (stdio) ──────────────────────────────────────────

def test_mcp_server_stdio() -> None:
    snap = {"url": "https://x.test/", "title": "X", "viewport": {"w": 800, "h": 600}, "scroll": {"x": 0, "y": 0, "maxY": 1200},
            "headings": [{"level": 1, "text": "Welcome"}], "truncated": False, "frames": [{"n": 1, "frameId": "F", "url": "https://y.test/", "crossOrigin": True, "elements": 1}],
            "elements": [{"ref": "e1", "role": "button", "name": "Go", "tag": "button", "x": 10, "y": 20, "w": 5, "h": 5, "inView": True, "disabled": True},
                         {"ref": "e2", "role": "textbox", "name": "Email", "x": 1, "y": 2, "inView": False, "value": "a@b.c", "type": "email"},
                         {"ref": "f1e1", "role": "link", "name": "Deep", "x": 3, "y": 4, "inView": True, "frame": 1, "href": "https://y.test/z"}]}
    async def tabs(_): return [{"id": 4, "title": "X", "url": "https://x.test/", "active": True}]
    async def snapshot(_): return snap
    async def png(_): return {"data": "iVBORw0KGgo=", "mimeType": "image/png"}
    with fake_extension({"list_tabs": tabs, "snapshot": snapshot, "screenshot": png}):
        env = {**os.environ, "HERMES_BRIDGE_URL": f"ws://127.0.0.1:{PORT}"}
        p = subprocess.Popen([sys.executable, str(HERE.parent / "mcp" / "server.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, env=env)
        n = [0]
        def rpc(method, params=None):
            n[0] += 1
            p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n[0], "method": method, "params": params or {}}) + "\n")
            p.stdin.flush()
            msg = json.loads(p.stdout.readline())
            assert msg["id"] == n[0], msg
            return msg
        def call(name, **a):
            return rpc("tools/call", {"name": name, "arguments": a})["result"]
        try:
            init = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})["result"]
            assert init["protocolVersion"] == "2025-06-18" and "tools" in init["capabilities"], init
            p.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n'); p.stdin.flush()  # must not produce a reply
            names = {t["name"] for t in rpc("tools/list")["result"]["tools"]}
            assert {"snapshot", "click", "type", "new_tab", "wait", "handle_dialog", "screenshot"} <= names, names
            assert all(t["inputSchema"]["type"] == "object" for t in rpc("tools/list")["result"]["tools"])
            assert "x.test" in call("tabs")["content"][0]["text"]
            text = call("snapshot", tab_id=4)["content"][0]["text"]
            lines = text.splitlines()
            assert "# Welcome" in lines and "frame 1: https://y.test/ [cross-origin] (1 elements)" in lines, text
            assert '[e1] button "Go" (disabled) @(10,20)' in lines, text
            assert '[e2] textbox "Email" type=email value="a@b.c" (offscreen) @(1,2)' in lines, text
            assert '[f1e1] link "Deep" href=https://y.test/z @(3,4)' in lines, text
            img = call("screenshot", tab_id=4)["content"][0]
            assert img["type"] == "image" and img["mimeType"] == "image/png" and img["data"], img
            bad = call("nope")
            assert bad["isError"] and "unknown tool" in bad["content"][0]["text"], bad
            miss = call("click", tab_id=4)
            assert miss["isError"] and "needs ref" in miss["content"][0]["text"], miss
            err = rpc("no/such/method")
            assert err["error"]["code"] == -32601, err
        finally:
            p.stdin.close()
            p.wait(5)
        assert p.returncode == 0, p.stderr.read()


# ─── multi-browser, recorder, v0.4 wire formats ──────────────────

def test_multiple_browsers_route_by_selection() -> None:
    async def tabs_a(_): return [{"id": 1, "title": "from-work"}]
    async def tabs_b(_): return [{"id": 1, "title": "from-home"}]
    with alt_relay():
        url = f"ws://127.0.0.1:{PORT}"
        a = FakeExtension({"list_tabs": tabs_a}, browser_id="aaaa-1111", label="Work")
        b = FakeExtension({"list_tabs": tabs_b}, browser_id="bbbb-2222", label="Home")
        try:
            time.sleep(0.3)
            with Bridge(url) as c:
                assert c.ping()["browsers"] == 2
                labels = {x["label"] for x in c.list_browsers()}
                assert labels == {"Work", "Home"}, labels
                try:
                    c.list_tabs()
                except BridgeError as e:
                    assert "multiple browsers" in str(e) and "Work" in str(e), e
                else:
                    raise AssertionError("ambiguous request should be refused, not routed arbitrarily")
                r = c.select_browser("work")           # case-insensitive label
                assert r["selected"]["id"] == "aaaa-1111"
                assert c.list_tabs()[0]["title"] == "from-work"
                assert [x["default"] for x in c.list_browsers() if x["label"] == "Work"] == [True]
                c.select_browser("bbbb")               # id prefix
                assert c.list_tabs()[0]["title"] == "from-home"
                try:
                    c.select_browser("nope")
                except BridgeError as e:
                    assert "no connected browser" in str(e), e
                else:
                    raise AssertionError("unknown browser accepted")
            with Bridge(url, browser="Home") as c2:     # per-connection choice
                assert c2.list_tabs()[0]["title"] == "from-home"
        finally:
            a.close(); b.close()


def test_browser_drop_only_fails_its_own_requests() -> None:
    async def hang(_): await asyncio.sleep(30)
    async def ok(_): return [{"id": 2}]
    with alt_relay():
        a = FakeExtension({"get_text": hang}, browser_id="aaaa", label="A")
        b = FakeExtension({"list_tabs": ok}, browser_id="bbbb", label="B")
        try:
            time.sleep(0.3)
            threading.Timer(0.4, a.drop).start()
            t0 = time.monotonic()
            with Bridge(f"ws://127.0.0.1:{PORT}", browser="A") as ca:
                try:
                    ca._request("click", {"tabId": 1})
                except BridgeError:
                    pass
            with Bridge(f"ws://127.0.0.1:{PORT}", browser="B") as cb:
                assert cb.list_tabs() == [{"id": 2}], "browser B must be unaffected by A dropping"
        finally:
            a.close(); b.close()


def test_same_browser_reconnect_replaces_only_itself() -> None:
    async def ok(_): return []
    with alt_relay():
        first = FakeExtension({"list_tabs": ok}, browser_id="same", label="P")
        other = FakeExtension({"list_tabs": ok}, browser_id="other", label="Q")
        try:
            time.sleep(0.2)
            second = FakeExtension({"list_tabs": ok}, browser_id="same", label="P")
            first._thread.join(3)
            assert first.close_code == 4001, f"old connection of the same browser should be evicted, got {first.close_code}"
            assert other._thread.is_alive(), "a different browser must not be evicted"
            with Bridge(f"ws://127.0.0.1:{PORT}") as c:
                assert c.ping()["browsers"] == 2
            second.close()
        finally:
            other.close(); first.close()


def test_v04_wire_formats() -> None:
    seen: dict = {}
    def rec(name, ret=None):
        async def h(a):
            seen[name] = a
            return ret if ret is not None else {}
        return h
    png = "iVBORw0KGgo="
    handlers = {n: rec(n) for n in ["batch", "form_fill", "resize_window", "wait_for_download", "remove_download", "click", "press_key", "navigate", "get_text"]}
    handlers["screenshot"] = rec("screenshot", {"data": png, "mimeType": "image/jpeg", "width": 10, "height": 5, "pxPerCss": 0.5, "region": {"x": 0, "y": 0}})
    handlers["list_downloads"] = rec("list_downloads", {"downloads": [{"id": 1}]})
    handlers["get_text"] = rec("get_text", {"text": "t"})
    with fake_extension(handlers):
        with Bridge(f"ws://127.0.0.1:{PORT}") as b:
            r = b.batch([{"cmd": "click", "args": {"ref": "e1"}}], tab_id=4, stop_on_error=False, timeout_ms=5000)
            assert seen["batch"] == {"tabId": 4, "steps": [{"cmd": "click", "args": {"ref": "e1"}}], "stopOnError": False, "timeoutMs": 5000}, seen["batch"]
            b.form_fill(4, {"e1": "x"}, continue_on_error=True, settle=False)
            assert seen["form_fill"] == {"tabId": 4, "fields": {"e1": "x"}, "continueOnError": True, "settle": False}, seen["form_fill"]
            b.resize_window(4, width=800, height=600)
            assert (seen["resize_window"]["width"], seen["resize_window"]["height"], seen["resize_window"]["state"]) == (800, 600, None)
            b.wait_for_download(timeout_ms=900, url_contains=".csv", since_ms=50)
            assert seen["wait_for_download"] == {"timeoutMs": 900, "urlContains": ".csv", "sinceMs": 50}
            assert b.list_downloads(limit=3, state="complete") == [{"id": 1}] and seen["list_downloads"] == {"limit": 3, "state": "complete"}
            b.remove_download(7, delete_file=True)
            assert seen["remove_download"] == {"id": 7, "deleteFile": True}
            b.click("#x", 4, settle=False); assert seen["click"]["settle"] is False
            b.click("#x", 4); assert "settle" not in seen["click"], "settle must be omitted unless set, so the extension default applies"
            b.press_key("a", 4, settle=True); assert seen["press_key"]["settle"] is True
            b.navigate(4, "https://x.test/", settle=False); assert seen["navigate"]["settle"] is False
            assert b.get_text(4, mode="article") == "t" and seen["get_text"]["mode"] == "article"
            shot = b.screenshot_ex(4, format="jpeg", quality=40, max_width=500, zoom=2, region={"x": 1, "y": 2, "width": 3, "height": 4}, ref="e5")
            assert seen["screenshot"] == {"tabId": 4, "fullPage": False, "format": "jpeg", "quality": 40, "maxWidth": 500, "zoom": 2,
                                          "region": {"x": 1, "y": 2, "width": 3, "height": 4}, "ref": "e5", "selector": "", "frameId": "", "annotate": None, "annotateMax": None}, seen["screenshot"]
            assert shot["data"] == __import__("base64").b64decode(png) and shot["pxPerCss"] == 0.5
            assert b.screenshot(4) == shot["data"]


def test_recorder_trail_redacts_typed_text() -> None:
    import tempfile
    async def ok(_): return {"ok": True}
    async def shot(_): return {"data": "/9j/4AAQSkZJRg==", "mimeType": "image/jpeg"}
    async def newtab(_): return {"tabId": 4, "url": "https://x.test/"}
    with fake_extension({"click": ok, "type": ok, "screenshot": shot, "new_tab": newtab, "get_text": ok}):
        with tempfile.TemporaryDirectory() as d:
            with Bridge(f"ws://127.0.0.1:{PORT}") as b:
                out_dir = b.start_recording(str(Path(d) / "rec"))
                b.new_tab("https://x.test/")
                b.click("#go", 4)
                b.type("#pw", "hunter2-super-secret", 4)
                b._request("get_text", {"tabId": 4})       # read-only: not recorded
                try:
                    b.start_recording(); raise AssertionError("double start accepted")
                except BridgeError:
                    pass
                res = b.stop_recording(gif=True)
            trail = json.loads(Path(res["json"]).read_text())
            assert [s["cmd"] for s in trail] == ["new_tab", "click", "type"], trail
            assert all(s["image"] and (Path(out_dir) / s["image"]).exists() for s in trail), trail
            blob = Path(res["json"]).read_text() + Path(res["html"]).read_text()
            assert "hunter2" not in blob, "typed text leaked into the recording"
            assert trail[2]["args"]["text"] == "<20 chars>", trail[2]
            assert "trail" in Path(res["html"]).read_text().lower() or "steps" in Path(res["html"]).read_text()
            with Bridge(f"ws://127.0.0.1:{PORT}") as b2:
                b2.start_recording(str(Path(d) / "rec2"), include_text=True)
                b2.type("#q", "visible-text", 4)
                r2 = b2.stop_recording()
            assert "visible-text" in Path(r2["json"]).read_text()


_MCP_ENV: dict = {}


@contextlib.contextmanager
def _mcp_env(extra: dict):
    """Extra environment for MCP subprocesses started inside the block."""
    _MCP_ENV.update(extra)
    try:
        yield
    finally:
        for k in extra:
            _MCP_ENV.pop(k, None)


def _mcp(handlers: dict):
    """Context manager yielding call(name, **args) against a real mcp/server.py subprocess."""
    @contextlib.contextmanager
    def cm():
        with fake_extension(handlers):
            env = {**os.environ, "HERMES_BRIDGE_URL": f"ws://127.0.0.1:{PORT}", **_MCP_ENV}
            p = subprocess.Popen([sys.executable, str(HERE.parent / "mcp" / "server.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, env=env)
            n = [0]
            def rpc(method, params=None):
                n[0] += 1
                p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n[0], "method": method, "params": params or {}}) + "\n")
                p.stdin.flush()
                return json.loads(p.stdout.readline())["result"]
            rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
            try:
                def call(_tool, **a):   # (not `name`: workflow tools take a `name` argument)
                    return rpc("tools/call", {"name": _tool, "arguments": a})
                call.tools = rpc("tools/list")["tools"]
                yield call
            finally:
                p.stdin.close()
                p.wait(5)
    return cm()


def test_mcp_v04_tools() -> None:
    seen: dict = {}
    async def batch(a):
        seen["batch"] = a
        return {"results": [{"cmd": "click", "ok": True, "result": {"ok": True, "settled": True}},
                            {"cmd": "type", "ok": False, "error": "no element matched"}], "completed": 1, "failed": 1, "stoppedAt": 1}
    async def shot(a):
        seen["screenshot"] = a
        return {"data": "/9j/4AAQSkZJRg==", "mimeType": "image/jpeg", "width": 640, "height": 400, "cssWidth": 1280, "cssHeight": 800,
                "pxPerCss": 0.5, "region": {"x": 10, "y": 20}}
    async def fill(a):
        seen["form_fill"] = a
        return {"fields": [{"target": "e1", "ok": True, "value": "Ada"}, {"target": "e2", "ok": True, "checked": True},
                           {"target": "e3", "ok": False, "error": "no such option", "options": ["A", "B"]}], "filled": 2, "failed": 1}
    async def snap(a):
        seen["snapshot"] = a
        return {"url": "u", "title": "t", "viewport": {"w": 1, "h": 1}, "scroll": {}, "headings": [], "frames": [], "truncated": False,
                "elements": [{"ref": "e2", "role": "link", "name": "Pricing", "x": 1, "y": 2}], "matched": 1, "total": 40}
    async def txt(a):
        seen["get_text"] = a
        return {"text": "body"}
    async def dls(a): return {"downloads": [{"id": 1, "filename": "/dl/a.csv", "state": "complete"}]}
    async def waitdl(a):
        seen["wait_for_download"] = a
        return {"completed": True, "path": "/dl/a.csv", "download": {"id": 1}}
    with _mcp({"batch": batch, "screenshot": shot, "form_fill": fill, "snapshot": snap, "get_text": txt, "list_downloads": dls, "wait_for_download": waitdl}) as call:
        r = call("batch", tab_id=4, steps=[{"action": "click", "ref": "e1", "frame_id": "F"}, {"action": "type", "ref": "e2", "text": "hi"}])
        text = r["content"][0]["text"]
        assert seen["batch"]["steps"] == [{"cmd": "click", "args": {"ref": "e1", "frameId": "F"}}, {"cmd": "type", "args": {"ref": "e2", "text": "hi"}}], seen["batch"]
        assert seen["batch"]["tabId"] == 4 and seen["batch"]["stopOnError"] is True
        assert "1. click: ok" in text and "2. type: ERROR no element matched" in text and "1 of 2 steps completed, 1 failed, stopped at step 2" in text, text
        bad = call("batch", steps=[{"action": "reload_extension"}])
        assert bad["isError"] and "unknown batch action" in bad["content"][0]["text"], bad
        s1 = call("screenshot", tab_id=4)
        assert [c["type"] for c in s1["content"]] == ["image", "text"], s1
        assert s1["content"][0]["mimeType"] == "image/jpeg"
        assert seen["screenshot"]["format"] == "jpeg" and seen["screenshot"]["maxWidth"] == 1280, seen["screenshot"]
        note = s1["content"][1]["text"]
        assert "640x400px covers 1280x800 CSS px" in note and "x = 10 + px/0.500" in note, note
        call("screenshot", tab_id=4, format="png", max_width=600, zoom=2, region={"x": 1, "y": 2, "width": 3, "height": 4}, ref="e9")
        sc = seen["screenshot"]
        assert (sc["format"], sc["maxWidth"], sc["zoom"], sc["ref"], sc["region"]["width"]) == ("png", 600, 2, "e9", 3), sc
        f = call("form_fill", tab_id=4, fields={"e1": "Ada", "e2": True, "e3": "C"})["content"][0]["text"]
        assert "e1: ok → Ada" in f and "e2: ok (checked=True)" in f and "e3: ERROR no such option (options: A, B)" in f and "2 filled, 1 failed" in f, f
        q = call("snapshot", tab_id=4, query="pric", roles=["link"])["content"][0]["text"]
        assert seen["snapshot"]["query"] == "pric" and seen["snapshot"]["roles"] == ["link"]
        assert "(1 of 40 elements match the filter; refs keep their numbers)" in q and '[e2] link "Pricing"' in q, q
        call("get_text", tab_id=4, mode="article")
        assert seen["get_text"]["mode"] == "article"
        assert "/dl/a.csv" in call("list_downloads")["content"][0]["text"]
        call("wait_for_download", url_contains=".csv")
        assert seen["wait_for_download"]["urlContains"] == ".csv"


# ─── v0.5: PDFs, workflows, recorder markers, wire formats, doctor ──

def test_pdftext_formats() -> None:
    simple = pdftext.extract_pages(pdf_fixtures.simple_pdf())
    assert simple[0].splitlines() == ["Hello, PDF world!", "Second line with (parens) and \\ backslash", "Third via T-star", "Kerned words"], simple
    assert simple[1] == "Page two café “quoted”", simple          # WinAnsi octal escapes
    assert pdftext.extract_pages(pdf_fixtures.type0_pdf()) == ["Hi\nABC\nWo Hi"]   # Type0 + ToUnicode (bfchar, bfrange, array range), same-line runs spaced
    assert pdftext.extract_pages(pdf_fixtures.objstm_pdf()) == ["Compressed object stream works"]
    # position-aware word breaks (the Chrome/Skia failure: "T uesday ." from runs split at kerning pairs)
    assert pdftext.extract_pages(pdf_fixtures.kerned_pdf())[0].splitlines() == ["Tuesday.", "Hello world", "Col1 Col2", "again", "Word spaced"]
    assert pdftext.extract_pages(pdf_fixtures.type0_widths_pdf()) == ["HiA B"]      # /W + /DW widths, flipped Tm
    for fn, needle in [(pdf_fixtures.encrypted_pdf, "encrypted"), (pdf_fixtures.image_only_pdf, "no extractable text")]:
        try:
            pdftext.extract_pages(fn())
        except pdftext.PdfError as e:
            assert needle in str(e), e
        else:
            raise AssertionError(f"{fn.__name__} should raise PdfError")
    for junk in (b"", b"not a pdf at all", b"%PDF-1.4\\n garbage \\x00\\x01 no objects"):
        try:
            pdftext.extract_pages(junk)
        except pdftext.PdfError:
            pass
        else:
            raise AssertionError("junk accepted")
    r = pdftext.read_text(pdf_fixtures.simple_pdf(), pages=True)
    assert r["method"] in ("builtin", "pdftotext", "pypdf") and len(r["pages"]) == 2, r
    assert "Hello, PDF world!" in pdftext.read_text(pdf_fixtures.simple_pdf())


def test_read_pdf_and_get_text_on_pdf_tab() -> None:
    import base64 as b64
    pdf = pdf_fixtures.simple_pdf()
    seen: dict = {}
    async def get_text(a): return {"text": "", "pdf": {"url": "https://x.test/r.pdf"}}
    async def fetch(a):
        seen["fetch"] = a
        return {"data": b64.b64encode(pdf).decode(), "contentType": "application/pdf", "size": len(pdf)}
    async def get_url(a): return {"url": "https://x.test/r.pdf", "title": "r"}
    async def bad(a): return {"data": b64.b64encode(pdf_fixtures.image_only_pdf()).decode(), "contentType": "application/pdf", "size": 1}
    with fake_extension({"get_text": get_text, "fetch_bytes": fetch, "get_url": get_url}):
        with Bridge(f"ws://127.0.0.1:{PORT}") as b:
            assert "Hello, PDF world!" in b.get_text(7), "get_text on a PDF tab should transparently read the file"
            assert seen["fetch"]["url"] == "https://x.test/r.pdf" and seen["fetch"]["maxBytes"]
            assert "Page two café" in b.read_pdf("https://x.test/r.pdf")
            assert "Page two café" in b.read_pdf(7)               # tab id → URL → file
            assert len(b.read_pdf(7, pages=True)["pages"]) == 2
    with fake_extension({"fetch_bytes": bad}):
        with Bridge(f"ws://127.0.0.1:{PORT}") as b:
            try:
                b.read_pdf("https://x.test/scan.pdf")
            except BridgeError as e:
                assert "cannot read PDF" in str(e) and "no extractable text" in str(e), e
            else:
                raise AssertionError("scanned PDF should be a clear BridgeError")


def test_workflows_save_run_params() -> None:
    import tempfile
    seen: dict = {}
    async def batch(a):
        seen["batch"] = a
        return {"results": [{"cmd": "x", "ok": True, "result": {}}] * len(a["steps"]), "completed": len(a["steps"]), "failed": 0}
    with tempfile.TemporaryDirectory() as d:
        old = os.environ.get("HERMES_BRIDGE_WORKFLOWS")
        os.environ["HERMES_BRIDGE_WORKFLOWS"] = d
        try:
            with fake_extension({"batch": batch}):
                with Bridge(f"ws://127.0.0.1:{PORT}") as b:
                    steps = [{"cmd": "navigate", "args": {"url": "https://shop.test/{{sku}}"}},
                             {"cmd": "type", "args": {"selector": "#qty", "text": "{{qty}}"}},
                             {"cmd": "scroll", "args": {"dy": "{{dy}}", "nested": {"deep": ["{{sku}}-a", 5]}}}]
                    path = b.save_workflow("buy", steps, "buy a thing", {"sku": None, "qty": "1", "dy": 300})
                    assert Path(path).exists() and Path(path).parent == Path(d)
                    assert b.list_workflows() == [{"name": "buy", "description": "buy a thing", "params": {"sku": None, "qty": "1", "dy": 300}, "steps": 3}]
                    b.run_workflow("buy", tab_id=5, params={"sku": "abc", "dy": 120})
                    got = seen["batch"]["steps"]
                    assert got[0]["args"]["url"] == "https://shop.test/abc", got
                    assert got[1]["args"]["text"] == "1", "default used when not supplied"
                    assert got[2]["args"]["dy"] == 120 and isinstance(got[2]["args"]["dy"], int), "a whole-string placeholder keeps the value's type"
                    assert got[2]["args"]["nested"] == {"deep": ["abc-a", 5]}, got[2]
                    assert seen["batch"]["tabId"] == 5 and seen["batch"]["stopOnError"] is True
                    for call, needle in [(lambda: b.run_workflow("buy"), "missing required"),
                                         (lambda: b.run_workflow("buy", params={"sku": "x", "bogus": 1}), "unknown workflow parameter"),
                                         (lambda: b.run_workflow("nope"), "no workflow named"),
                                         (lambda: b.save_workflow("../evil", steps, params={"sku": None}), "bad workflow name"),
                                         (lambda: b.save_workflow("ok", [{"cmd": "type", "args": {"text": "{{undeclared}}"}}]), "doesn't declare"),
                                         (lambda: b.save_workflow("empty", []), "non-empty")]:
                        try:
                            call()
                        except BridgeError as e:
                            assert needle in str(e), (needle, e)
                        else:
                            raise AssertionError(f"expected {needle!r}")
                    assert b.delete_workflow("buy") is True and b.delete_workflow("buy") is False and b.list_workflows() == []
        finally:
            if old is None:
                os.environ.pop("HERMES_BRIDGE_WORKFLOWS", None)
            else:
                os.environ["HERMES_BRIDGE_WORKFLOWS"] = old


def test_recorder_markers_final_frame_and_gif() -> None:
    import io, tempfile
    try:
        from PIL import Image
        buf = io.BytesIO(); Image.new("RGB", (450, 300), (240, 240, 240)).save(buf, "JPEG")
        jpg = buf.getvalue()
    except ImportError:
        Image, jpg = None, b"\xff\xd8\xff\xe0 fake"
    import base64 as b64
    shots = []
    async def shot(a):
        shots.append(a)
        return {"data": b64.b64encode(jpg).decode(), "mimeType": "image/jpeg", "width": 450, "height": 300, "pxPerCss": 0.5, "region": {"x": 100, "y": 50}}
    async def click(a): return {"ok": True, "x": 300, "y": 150}          # viewport CSS px
    async def drag(a): return {"dragged": True, "from": {"x": 120, "y": 70}, "to": {"x": 500, "y": 350}}
    async def newtab(a): return {"tabId": 4, "url": "https://x.test/"}
    async def fail(a): raise RuntimeError("no element matched")
    with fake_extension({"screenshot": shot, "click": click, "drag": drag, "new_tab": newtab, "type": click, "go_back": click}):
        with tempfile.TemporaryDirectory() as d:
            with Bridge(f"ws://127.0.0.1:{PORT}") as b:
                b.start_recording(d)
                b.new_tab("https://x.test/")
                n_after_newtab = len(shots)
                b.click("#go", 4)
                b.drag(4, from_selector="#a", to_selector="#b")
                b.type("#q", "secret", 4)
                res = b.stop_recording(gif=True)
            trail = json.loads(Path(res["json"]).read_text())
            assert [t["cmd"] for t in trail] == ["new_tab", "click", "drag", "type"], trail
            # new_tab has no tab yet → one shot afterwards; each later action → one shot BEFORE it; plus the final frame
            assert n_after_newtab == 1 and len(shots) == 1 + 3 + 1, len(shots)
            click_step, drag_step = trail[1], trail[2]
            assert click_step["marker"] == {"kind": "click", "x": (300 - 100) * 0.5, "y": (150 - 50) * 0.5}, click_step["marker"]
            assert drag_step["marker"] == {"kind": "drag", "x1": 10.0, "y1": 10.0, "x2": 200.0, "y2": 150.0}, drag_step["marker"]
            assert trail[0]["marker"] is None and trail[3]["marker"] is None
            assert click_step["size"] == [450, 300]
            html_ = Path(res["html"]).read_text()
            assert "<svg" in html_ and "<circle" in html_ and "<line" in html_ and "final state" in html_, "markers + final frame in the page"
            assert res["final"] and Path(res["final"]).exists()
            if Image is not None:
                assert res["gif"] and Path(res["gif"]).stat().st_size > 100, res
                with Image.open(res["gif"]) as g:
                    assert g.n_frames == 5, g.n_frames       # 4 steps + final
            else:
                assert res["gif"] is None and "Pillow" in res.get("gif_note", "")


def test_v05_client_wire_formats() -> None:
    import base64 as b64
    seen: dict = {}
    def rec(name, ret=None):
        async def h(a):
            seen[name] = a
            return ret if ret is not None else {}
        return h
    names = ["click", "click_by_text", "click_at_xy", "scroll", "snapshot", "go_back", "go_forward", "reload", "get_events", "configure"]
    handlers = {n: rec(n) for n in names}
    handlers["print_to_pdf"] = rec("print_to_pdf", {"data": b64.b64encode(b"%PDF-x").decode()})
    handlers["fetch_bytes"] = rec("fetch_bytes", {"data": b64.b64encode(b"bytes!").decode(), "contentType": "x", "size": 6})
    handlers["diagnose"] = rec("diagnose", {"version": "0.5.0"})
    with fake_extension(handlers):
        with Bridge(f"ws://127.0.0.1:{PORT}") as b:
            b.click("#a", 4); assert "button" not in seen["click"] and "clickCount" not in seen["click"], "defaults must not be sent"
            b.double_click("#a", 4); assert seen["click"]["clickCount"] == 2 and "button" not in seen["click"]
            b.triple_click("#a", 4); assert seen["click"]["clickCount"] == 3
            b.right_click("#a", 4); assert seen["click"]["button"] == "right" and "clickCount" not in seen["click"]
            b.click_by_text("Go", 4, button="right", count=2); assert (seen["click_by_text"]["button"], seen["click_by_text"]["clickCount"]) == ("right", 2)
            b.click_at_xy(1, 2, 4, count=3); assert seen["click_at_xy"]["clickCount"] == 3
            b.scroll(4, dy=50, within_ref="e7"); assert (seen["scroll"]["withinRef"], seen["scroll"]["within"], seen["scroll"]["dy"]) == ("e7", None, 50)
            b.scroll(4, dy=50, at=(10, 20)); assert (seen["scroll"]["x"], seen["scroll"]["y"]) == (10, 20)
            b.scroll(4, dy=50); assert "x" not in seen["scroll"]
            b.snapshot(4, mode="tree"); assert seen["snapshot"]["mode"] == "tree"
            b.go_back(4, wait=False); assert seen["go_back"] == {"tabId": 4, "wait": False, "timeoutMs": 15000}
            b.go_forward(4); assert seen["go_forward"]["tabId"] == 4
            b.reload(4, hard=True); assert seen["reload"]["hard"] is True
            b.get_events(since=9, tab_id=4, types=["dialog"]); assert seen["get_events"] == {"since": 9, "tabId": 4, "types": ["dialog"]}
            assert b.print_to_pdf(4, landscape=True) == b"%PDF-x" and seen["print_to_pdf"]["landscape"] is True
            r = b.fetch_bytes("https://x.test/f"); assert r["data"] == b"bytes!" and seen["fetch_bytes"]["url"] == "https://x.test/f"
            assert b.diagnose()["version"] == "0.5.0"
            b.configure(indicator=False); assert seen["configure"]["indicator"] is False


def test_doctor_reports_problems_and_health() -> None:
    from relay import doctor
    manifest = json.loads((HERE.parent / "extension" / "manifest.json").read_text())
    lines: list = []
    # 1. no relay at all
    saved, _ = PORT, None
    ok = doctor.run(f"ws://127.0.0.1:{PORT + 7}", emit=lines.append)
    assert ok is False and any("cannot reach the relay" in l for l in lines), lines
    # 2. relay but no extension
    lines.clear()
    ok = doctor.run(f"ws://127.0.0.1:{PORT}", emit=lines.append)
    assert ok is False and any("no extension is connected" in l for l in lines), lines
    assert any(l.startswith("✓ relay answers") for l in lines)
    # 3. healthy-ish: right version, all permissions; then a stale extension missing a permission
    async def tabs(a): return [{"id": 1}]
    async def diag_ok(a): return {"version": manifest["version"], "permissions": manifest["permissions"], "attachedTabs": [], "openDialogs": 0, "uptimeMs": 5000}
    with fake_extension({"list_tabs": tabs, "diagnose": diag_ok}):
        lines.clear()
        ok = doctor.run(f"ws://127.0.0.1:{PORT}", emit=lambda l: lines.append(l))
        text = "\n".join(lines)
        assert "round trip works: list_tabs" in text and "holds all" in text, text
        assert ok is True or "✗" not in text
    async def diag_bad(a): return {"version": "0.1.0", "permissions": ["tabs"], "attachedTabs": [], "openDialogs": 1, "uptimeMs": 1}
    with fake_extension({"list_tabs": tabs, "diagnose": diag_bad}):
        lines.clear()
        ok = doctor.run(f"ws://127.0.0.1:{PORT}", emit=lines.append)
        text = "\n".join(lines)
        assert ok is False and "lacks permission(s)" in text and "debugger" in text, text
        assert "a JavaScript dialog is open" in text
    # 4. CLI exit codes
    r = subprocess.run([sys.executable, "-m", "relay", "doctor", "--url", f"ws://127.0.0.1:{PORT + 7}"], cwd=str(HERE.parent), capture_output=True, text=True,
                       env={**os.environ, "HERMES_BRIDGE_TOKEN_FILE": "/nonexistent"})
    assert r.returncode == 1 and "cannot reach the relay" in r.stdout and "problems found" in r.stdout, (r.returncode, r.stdout, r.stderr)


def test_cli_and_entry_points() -> None:
    env = {**os.environ}
    r = subprocess.run([sys.executable, "-m", "relay", "--help"], cwd=str(HERE.parent), capture_output=True, text=True, env=env)
    assert r.returncode == 0 and all(w in r.stdout for w in ("relay", "mcp", "doctor")), r.stdout
    bad = subprocess.run([sys.executable, "-m", "relay", "frobnicate"], cwd=str(HERE.parent), capture_output=True, text=True, env=env)
    assert bad.returncode == 2 and "unknown command" in bad.stderr
    r = subprocess.run([sys.executable, "-m", "relay", "relay", "--help"], cwd=str(HERE.parent), capture_output=True, text=True, env=env)
    assert r.returncode == 0 and "--extension-id" in r.stdout and "--init-token" in r.stdout, r.stdout
    # the old path still launches the MCP server and answers initialize
    p = subprocess.Popen([sys.executable, str(HERE.parent / "mcp" / "server.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}) + "\n"); p.stdin.flush()
    assert json.loads(p.stdout.readline())["result"]["serverInfo"]["version"] == "0.7.0"
    p.stdin.close(); p.wait(5)
    assert p.returncode == 0
    # pyproject declares the console scripts that map onto real callables
    import re as _re
    py = (HERE.parent / "pyproject.toml").read_text()
    for target in _re.findall(r'^hermes-bridge[\w-]* = "([\w.]+):(\w+)"', py, _re.M):
        mod = __import__(target[0], fromlist=[target[1]])
        assert callable(getattr(mod, target[1])), target


def test_mcp_v05_tools() -> None:
    from relay import mcp_server
    tree = {"url": "https://x.test/", "title": "T", "viewport": {"w": 800, "h": 600}, "scroll": {"y": 0, "maxY": 100}, "truncated": True,
            "frames": [{"n": 1, "frameId": "F", "url": "https://y/", "crossOrigin": True, "elements": 2}],
            "nodes": [{"kind": "landmark", "depth": 0, "role": "main", "name": "", "ref": "e1"},
                      {"kind": "heading", "depth": 1, "level": 2, "text": "Pricing", "ref": "e2"},
                      {"kind": "text", "depth": 1, "text": "Plans start at $5", "chars": 40, "ref": "e3"},
                      {"kind": "text", "depth": 1, "text": "no ref here", "chars": 11},
                      {"kind": "control", "depth": 1, "role": "button", "name": "Buy", "ref": "e4", "disabled": True, "inView": False},
                      {"kind": "landmark", "depth": 0, "role": "navigation", "name": "Footer", "ref": "e5"}]}
    out = mcp_server.format_tree(tree).splitlines()
    assert out[2].startswith("frame 1:") and "[cross-origin] (2 nodes)" in out[2], out
    assert "Outline (6 nodes, truncated)" in out[3], out
    assert out[4:] == ["[e1] <main>", "  [e2] ## Pricing", '  [e3] "Plans start at $5"…', '  "no ref here"',
                       '  [e4] button "Buy" (disabled, offscreen)', '[e5] <navigation "Footer">'], out
    seen: dict = {}
    def rec(name, ret=None):
        async def h(a):
            seen[name] = a
            return ret if ret is not None else {}
        return h
    h = {n: rec(n) for n in ["click", "click_at_xy", "scroll", "go_back", "go_forward", "reload"]}
    h["snapshot"] = rec("snapshot", tree)
    h["get_events"] = rec("get_events", {"events": [{"seq": 7, "type": "tab_opened", "tabId": 9, "openerTabId": 4, "at": 1, "url": "https://p/"}], "lastSeq": 7})
    h["print_to_pdf"] = rec("print_to_pdf", {"data": "JVBERi0x"})
    h["fetch_bytes"] = rec("fetch_bytes", {"data": __import__("base64").b64encode(pdf_fixtures.simple_pdf()).decode(), "size": 1})
    import tempfile
    with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as wf:
        with _mcp_env({"HERMES_BRIDGE_PDF_DIR": home, "HERMES_BRIDGE_WORKFLOWS": wf}):
            with _mcp(h) as call:
                names = {t["name"] for t in call.tools}
                assert {"go_back", "go_forward", "reload", "events", "read_pdf", "print_to_pdf", "workflow_save", "workflow_run", "workflow_list", "workflow_delete", "doctor"} <= names, names
                assert len(names) == 62, len(names)
                txt = call("snapshot", tab_id=4, mode="tree")["content"][0]["text"]
                assert seen["snapshot"]["mode"] == "tree" and seen["snapshot"]["max"] == 800 and "[e3]" in txt
                call("click", tab_id=4, ref="e1", button="right", click_count=2)
                assert (seen["click"]["button"], seen["click"]["clickCount"]) == ("right", 2)
                call("click", tab_id=4, x=1, y=2, click_count=3); assert seen["click_at_xy"]["clickCount"] == 3
                call("scroll", tab_id=4, dy=10, within_ref="e8"); assert seen["scroll"]["withinRef"] == "e8"
                call("scroll", tab_id=4, dy=10, at_x=5, at_y=6); assert (seen["scroll"]["x"], seen["scroll"]["y"]) == (5, 6)
                call("go_back", tab_id=4); call("go_forward", tab_id=4); call("reload", tab_id=4, hard=True)
                assert seen["go_back"]["tabId"] == 4 and seen["reload"]["hard"] is True
                ev = call("events", since=3)["content"][0]["text"]
                assert "#7 tab_opened" in ev and 'tabId=9' in ev and 'url="https://p/"' in ev and "last_seq=7" in ev and "at=" not in ev, ev
                assert "Hello, PDF world!" in call("read_pdf", url="https://x.test/r.pdf")["content"][0]["text"]
                miss = call("read_pdf"); assert miss["isError"] and "needs url or tab_id" in miss["content"][0]["text"]
                pdf = json.loads(call("print_to_pdf", tab_id=4, landscape=True)["content"][0]["text"])
                assert Path(pdf["path"]).exists() and Path(pdf["path"]).read_bytes() == b"%PDF-1" and pdf["path"].startswith(home), pdf
                # workflows through MCP: save (batch vocabulary, snake_case) → list → run (needs a batch handler) → delete
                sv = call("workflow_save", name="login", steps=[{"action": "type", "ref": "e1", "text": "{{user}}"}, {"action": "click", "text": "Sign in"}], params={"user": None})
                assert "login.json" in sv["content"][0]["text"]
                saved = json.loads((Path(wf) / "login.json").read_text())
                assert saved["steps"][0] == {"cmd": "type", "args": {"ref": "e1", "text": "{{user}}"}}, saved
                assert "login (2 steps)" in call("workflow_list")["content"][0]["text"]
                bad = call("workflow_save", name="x", steps=[{"action": "reload_extension"}])
                assert bad["isError"] and "unknown batch action" in bad["content"][0]["text"]
                assert json.loads(call("workflow_delete", name="login")["content"][0]["text"]) == {"deleted": True}
                assert "(none saved)" in call("workflow_list")["content"][0]["text"]


def test_mcp_workflow_run_and_doctor_tool() -> None:
    import tempfile
    async def batch(a):
        return {"results": [{"cmd": s["cmd"], "ok": True, "result": {"ok": True}} for s in a["steps"]], "completed": len(a["steps"]), "failed": 0}
    async def tabs(a): return []
    async def diag(a): return {"version": "0.0.1", "permissions": [], "attachedTabs": [], "openDialogs": 0, "uptimeMs": 1}
    with tempfile.TemporaryDirectory() as wf:
        with _mcp_env({"HERMES_BRIDGE_WORKFLOWS": wf}):
            with _mcp({"batch": batch, "list_tabs": tabs, "diagnose": diag}) as call:
                call("workflow_save", name="go", steps=[{"action": "click", "ref": "e1"}, {"action": "press_key", "key": "{{key}}"}], params={"key": "Enter"})
                out = call("workflow_run", name="go", tab_id=3, params={"key": "Tab"})["content"][0]["text"]
                assert "1. click: ok" in out and "2. press_key: ok" in out and "2 of 2 steps completed, 0 failed" in out, out
                err = call("workflow_run", name="go", params={"nope": 1})
                assert err["isError"] and "unknown workflow parameter" in err["content"][0]["text"], err
                d = call("doctor")["content"][0]["text"]
                assert "relay answers" in d and "lacks permission(s)" in d and "problems found" in d, d


# ─── v0.6: failure-mode fixes, drag/drop/files, AX + annotate, network tools, emulation, secure ──

def test_v06_client_wire_formats() -> None:
    import base64 as b64, tempfile
    seen: dict = {}
    def rec(name, ret=None):
        async def h(a):
            seen[name] = a
            return ret if ret is not None else {}
        return h
    names = ["click", "click_by_text", "drag", "drop_files", "choose_file", "snapshot", "screenshot", "network_body", "block_requests", "network_rules",
             "clear_network_rules", "mock_response", "emulate", "clear_emulation", "reset_state", "configure"]
    handlers = {n: rec(n) for n in names}
    handlers["network_log"] = rec("network_log", {"requests": [{"id": "r1"}]})
    handlers["export_har"] = rec("export_har", {"har": {"log": {"version": "1.2", "entries": []}}, "entries": 0})
    handlers["screenshot"] = rec("screenshot", {"data": b64.b64encode(b"img").decode(), "mimeType": "image/jpeg", "annotated": ["e1", "e2"]})
    with fake_extension(handlers):
        with Bridge(f"ws://127.0.0.1:{PORT}") as b:
            b.click("#a", 4); assert "force" not in seen["click"], "force must only be sent when asked for"
            b.click("#a", 4, force=True); assert seen["click"]["force"] is True
            b.click_by_text("Go", 4, force=True); assert seen["click_by_text"]["force"] is True
            b.drag(4, from_ref="e1", to_ref="e2"); assert "html5" not in seen["drag"], "auto-detect is the default"
            b.drag(4, from_ref="e1", to_ref="e2", html5=True); assert seen["drag"]["html5"] is True
            b.drag(4, from_ref="e1", to_ref="e2", html5=False); assert seen["drag"]["html5"] is False
            b.drop_files(4, "~/x.png", selector="#zone"); df = seen["drop_files"]
            assert df["files"][0].startswith("/") and df["files"][0].endswith("/x.png") and df["selector"] == "#zone" and "x" not in df, df
            b.drop_files(4, ["/a", "/b"], at=(5, 6)); assert (seen["drop_files"]["x"], seen["drop_files"]["y"], seen["drop_files"]["files"]) == (5, 6, ["/a", "/b"])
            b.choose_file(4, "/tmp/f.txt", ref="e7", timeout_ms=900, force=True)
            cf = seen["choose_file"]; assert (cf["ref"], cf["timeoutMs"], cf["force"], cf["files"]) == ("e7", 900, True, [str(Path("/tmp/f.txt").resolve())]), cf
            b.snapshot(4, source="ax"); assert seen["snapshot"]["source"] == "ax"
            b.snapshot(4); assert seen["snapshot"]["source"] is None
            b.screenshot_ex(4, annotate=True, annotate_max=30); assert (seen["screenshot"]["annotate"], seen["screenshot"]["annotateMax"]) == (True, 30)
            assert b.screenshot_ex(4, annotate=True)["annotated"] == ["e1", "e2"]
            assert b.network_log(4, headers=True) == [{"id": "r1"}] and seen["network_log"]["headers"] is True
            b.network_body(4, "r9", max_chars=50); assert seen["network_body"] == {"tabId": 4, "id": "r9", "maxChars": 50}
            with tempfile.TemporaryDirectory() as d:
                r = b.export_har(4, path=str(Path(d) / "sub" / "cap.har"))
                assert json.loads(Path(r["path"]).read_text())["log"]["version"] == "1.2" and r["entries"] == 0
                assert "path" not in b.export_har(4)
            b.mock_response(4, "*/api/*", json={"ok": 1}, status=503, headers={"x": "y"}, method="get", times=2)
            m = seen["mock_response"]; assert (m["urlPattern"], m["json"], m["status"], m["method"], m["times"], m["headers"]) == ("*/api/*", {"ok": 1}, 503, "get", 2, {"x": "y"}), m
            b.mock_response(4, "t.js", body="//", content_type="text/javascript"); assert "json" not in seen["mock_response"] and seen["mock_response"]["contentType"] == "text/javascript"
            b.block_requests(4, "*ads*"); assert seen["block_requests"]["urls"] == ["*ads*"]
            b.block_requests(4, ["a", "b"]); assert seen["block_requests"]["urls"] == ["a", "b"]
            b.network_rules(4); b.clear_network_rules(4); assert seen["clear_network_rules"] == {"tabId": 4}
            b.emulate(4, device="iphone-14", geolocation={"latitude": 1, "longitude": 2}, timezone="Europe/London", cpu_throttle=4, offline=False)
            em = seen["emulate"]
            assert em == {"tabId": 4, "device": "iphone-14", "geolocation": {"latitude": 1, "longitude": 2}, "timezone": "Europe/London", "cpuThrottle": 4, "offline": False}, em
            b.clear_emulation(4); assert seen["clear_emulation"] == {"tabId": 4}
            b.reset_state(); b.configure(action_timeout_ms=0); assert seen["configure"]["actionTimeoutMs"] == 0


def test_mcp_v06_tools() -> None:
    import tempfile
    seen: dict = {}
    def rec(name, ret=None):
        async def h(a):
            seen[name] = a
            return ret if ret is not None else {}
        return h
    h = {n: rec(n) for n in ["click", "drag", "drop_files", "choose_file", "block_requests", "network_rules", "clear_network_rules", "mock_response", "emulate", "clear_emulation", "snapshot", "network_log"]}
    h["network_body"] = rec("network_body", {"body": "hello", "base64Encoded": False, "truncated": True, "size": 20})
    h["export_har"] = rec("export_har", {"har": {"log": {"entries": [1, 2]}}, "entries": 2})
    h["screenshot"] = rec("screenshot", {"data": __import__("base64").b64encode(b"x").decode(), "mimeType": "image/jpeg", "width": 100, "height": 50, "cssWidth": 200, "cssHeight": 100,
                                         "pxPerCss": 0.5, "region": {"x": 0, "y": 0}, "annotated": ["e1", "e4"]})
    with tempfile.TemporaryDirectory() as hd:
        with _mcp_env({"HERMES_BRIDGE_HAR_DIR": hd}):
            with _mcp(h) as call:
                names = {t["name"] for t in call.tools}
                assert {"drop_files", "choose_file", "network_body", "export_har", "mock_response", "block_requests", "network_rules", "clear_network_rules", "emulate", "clear_emulation"} <= names
                assert all(t["inputSchema"]["type"] == "object" for t in call.tools)
                call("click", tab_id=4, ref="e1", force=True); assert seen["click"]["force"] is True
                call("drag", tab_id=4, from_ref="e1", to_ref="e2", html5=True); assert seen["drag"]["html5"] is True
                call("snapshot", tab_id=4, source="ax"); assert seen["snapshot"]["source"] == "ax"
                s1 = call("screenshot", tab_id=4, annotate=True)["content"]
                assert seen["screenshot"]["annotate"] is True and [c["type"] for c in s1] == ["image", "text"]
                assert "Labelled elements (use these refs): e1, e4." in s1[1]["text"], s1[1]["text"]
                call("drop_files", tab_id=4, files=["/a/b.png"], at_x=3, at_y=4); assert (seen["drop_files"]["x"], seen["drop_files"]["y"], seen["drop_files"]["files"]) == (3, 4, ["/a/b.png"])
                call("choose_file", tab_id=4, files=["/f"], ref="e2", timeout_ms=700); assert (seen["choose_file"]["ref"], seen["choose_file"]["timeoutMs"]) == ("e2", 700)
                body = call("network_body", tab_id=4, id="r5", max_chars=5)["content"][0]["text"]
                assert body.startswith("hello") and "truncated, 15 more characters" in body and seen["network_body"]["maxChars"] == 5, body
                har = json.loads(call("export_har", tab_id=4)["content"][0]["text"])
                assert har["entries"] == 2 and har["path"].startswith(hd) and har["path"].endswith(".har") and Path(har["path"]).exists(), har
                call("mock_response", tab_id=4, url_pattern="*/x*", json={"a": 1}, status=500, times=1)
                assert (seen["mock_response"]["urlPattern"], seen["mock_response"]["json"], seen["mock_response"]["status"], seen["mock_response"]["times"]) == ("*/x*", {"a": 1}, 500, 1)
                call("block_requests", tab_id=4, urls=["*ads*"]); assert seen["block_requests"]["urls"] == ["*ads*"]
                call("network_rules", tab_id=4); call("clear_network_rules", tab_id=4)
                call("emulate", tab_id=4, device="pixel-7", color_scheme="dark", latency_ms=200, bogus="ignored")
                assert seen["emulate"] == {"tabId": 4, "device": "pixel-7", "colorScheme": "dark", "latencyMs": 200}, seen["emulate"]
                call("clear_emulation", tab_id=4); assert seen["clear_emulation"]["tabId"] == 4
                call("network", tab_id=4, headers=True); assert seen["network_log"]["headers"] is True
                # batch knows the new actions (and still refuses others)
                bad = call("batch", steps=[{"action": "reload_extension"}]); assert bad["isError"]
                ok = call("batch", tab_id=4, steps=[{"action": "emulate", "device": "ipad"}]); assert "unknown batch action" not in ok["content"][0]["text"], ok


def test_relay_config_and_secure() -> None:
    import tempfile, stat
    ext_id = "abcdefghijklmnopabcdefghijklmnop"
    async def tabs(a): return []
    with tempfile.TemporaryDirectory() as d:
        env = {**os.environ, "HERMES_BRIDGE_TOKEN_FILE": str(Path(d) / "tok"), "HERMES_BRIDGE_CONFIG": str(Path(d) / "relay.json")}
        def secure(*extra):
            return subprocess.run([sys.executable, "-m", "relay", "secure", "--no-restart", "--url", f"ws://127.0.0.1:{PORT}", *extra],
                                  cwd=str(HERE.parent), capture_output=True, text=True, env=env)
        # no extension connected → refuses, writes nothing
        with alt_relay():
            r = secure()
            assert r.returncode == 1 and "no connected extension reports its ID" in r.stderr, (r.stdout, r.stderr)
            assert not (Path(d) / "tok").exists() and not (Path(d) / "relay.json").exists(), "must not half-apply"
            # bad / ambiguous
            assert secure("--extension-id", "x!").returncode == 1
            a = FakeExtension({"list_tabs": tabs}, browser_id="b1", extension_id=ext_id)
            b = FakeExtension({"list_tabs": tabs}, browser_id="b2", extension_id="zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz")
            try:
                time.sleep(0.3)
                amb = secure()
                assert amb.returncode == 1 and "several different extensions" in amb.stderr, amb.stderr
                good = secure("--extension-id", ext_id, "--no-cookies")        # explicit id resolves the ambiguity
                assert good.returncode == 0 and "✓ agent token created" in good.stdout and f"extension pinned to {ext_id}" in good.stdout and "cookies_get disabled" in good.stdout, good.stdout
            finally:
                a.close(); b.close()
            assert stat.S_IMODE((Path(d) / "tok").stat().st_mode) == 0o600
            cfg = json.loads((Path(d) / "relay.json").read_text())
            assert cfg == {"extensionId": ext_id, "noCookies": True}, cfg
            again = secure("--extension-id", ext_id)
            assert "already present" in again.stdout and json.loads((Path(d) / "relay.json").read_text())["noCookies"] is True, "re-running keeps earlier choices"
        # a single connected extension is discovered automatically
        Path(d, "relay.json").unlink(); Path(d, "tok").unlink()
        with alt_relay():
            only = FakeExtension({"list_tabs": tabs}, browser_id="b1", extension_id=ext_id)
            try:
                time.sleep(0.3)
                auto = secure()
                assert auto.returncode == 0 and ext_id in auto.stdout, (auto.stdout, auto.stderr)
            finally:
                only.close()
        # a relay started with that config is pinned, requires the token, and refuses cookies
        with alt_relay(env_extra={k: env[k] for k in ("HERMES_BRIDGE_TOKEN_FILE", "HERMES_BRIDGE_CONFIG")}):
            token = Path(d, "tok").read_text().strip()
            os.environ["HERMES_BRIDGE_TOKEN"] = token
            try:
                with Bridge(f"ws://127.0.0.1:{PORT}") as c:
                    info = c.ping()
                    assert (info["auth"], info["extensionPinned"], info["cookiesAllowed"]) == ("token", True, True), info   # noCookies was not set in this run
            finally:
                os.environ.pop("HERMES_BRIDGE_TOKEN", None)
            async def probe(origin):
                try:
                    async with websockets.connect(f"ws://127.0.0.1:{PORT}", additional_headers={"Origin": origin}) as ws:
                        await ws.send(json.dumps({"kind": "extension"})); await asyncio.sleep(0.15); return "accepted"
                except websockets.exceptions.InvalidStatus as e:
                    return e.response.status_code
            assert asyncio.run(probe(f"chrome-extension://{ext_id}")) == "accepted"
            assert asyncio.run(probe("chrome-extension://someoneelse00000000000000000000")) == 403
        # flags beat the file: --no-cookies in the file + a relay started normally refuses cookies_get
        Path(d, "relay.json").write_text(json.dumps({"extensionId": ext_id, "noCookies": True}))
        with alt_relay(env_extra={k: env[k] for k in ("HERMES_BRIDGE_TOKEN_FILE", "HERMES_BRIDGE_CONFIG")}):
            os.environ["HERMES_BRIDGE_TOKEN"] = Path(d, "tok").read_text().strip()
            try:
                with Bridge(f"ws://127.0.0.1:{PORT}") as c:
                    assert c.ping()["cookiesAllowed"] is False
            finally:
                os.environ.pop("HERMES_BRIDGE_TOKEN", None)


def test_service_scripts_and_soak_syntax() -> None:
    root = HERE.parent
    for sh in ("install_launchd.sh", "install_systemd.sh"):
        r = subprocess.run(["bash", "-n", str(root / "scripts" / sh)], capture_output=True, text=True)
        assert r.returncode == 0, (sh, r.stderr)
    sd = (root / "scripts" / "install_systemd.sh").read_text()
    assert all(w in sd for w in ("Restart=always", "systemctl --user enable --now", "WantedBy=default.target", "uninstall")), "systemd unit shape"
    ps = (root / "scripts" / "install_windows.ps1").read_text()
    assert all(w in ps for w in ("Register-ScheduledTask", "New-ScheduledTaskTrigger -AtLogOn", "-RestartCount", "-Uninstall")), "windows task shape"
    import ast
    ast.parse((root / "scripts" / "soak_test.py").read_text())


# ─── main ─────────────────────────────────────────────────────────

def main() -> int:
    print(f"── starting relay on :{PORT} ──")
    relay = start_relay()
    try:
        print("── behavioral tests ──")
        def t1():
            r = Bridge(f"ws://127.0.0.1:{PORT}").ping()
            assert r.get("pong"), r
        def t2():
            r = Bridge(f"ws://127.0.0.1:{PORT}").list_commands()
            assert "extension_cmds" in r and "server_cmds" in r
        test("ping returns pong with timestamp", t1)
        test("list_commands returns both server+extension cmds", t2)

        test("hello timeout closes WS that send no hello", test_hello_timeout)
        test("non-JSON first message → 1008 close", test_first_message_must_be_json)
        test("JSON without 'cmd' → 1008 close", test_first_message_must_have_cmd)
        test("unknown command → ok:false with name in error", test_unknown_command)
        test("bad JSON on subsequent message → ok:false, no crash", test_bad_json_request)
        test("request without id gets auto-assigned id", test_request_without_id)
        test("two concurrent agents don't cross responses", test_concurrent_agents)
        test("relay binds to 127.0.0.1 only", test_loopback_only)
        test("ping is idempotent (10x in a row)", test_ping_idempotent)
        test("list_commands includes expected surface", test_list_commands_includes_both)
        test("wait_for_extension times out cleanly without extension", test_wait_for_extension_times_out_cleanly)

        print("── forwarding path (fake extension) ──")
        test("commands round-trip through the extension", test_forwarding_roundtrip)
        test("evaluate/query return None when page result is undefined", test_evaluate_undefined_result_is_none)
        test("extension errors pass through verbatim; relay survives", test_extension_error_propagates_and_relay_survives)
        test("different tabs run in parallel, same tab serializes", test_different_tabs_parallel_same_tab_serial)
        test("slow command doesn't block unrelated agents", test_slow_command_does_not_block_other_agents)
        test("extension drop fails in-flight request fast", test_extension_drop_fails_inflight_fast)
        test("second extension evicts first with close code 4001", test_second_extension_evicts_first_with_4001)
        test("browser Origin headers are rejected (403)", test_browser_origin_rejected)
        test("relay timeout honours a command's own timeoutMs", test_cmd_timeout_honours_command_timeout)
        test("relay command list matches background.js", test_command_list_matches_extension)
        test("shutdown stops the relay with exit 0", test_shutdown_kills_server)

        print("── auth, flags, reconnect ──")
        test("token required once configured; file is mode 600", test_token_required_when_configured)
        test("--no-cookies refuses cookies_get", test_no_cookies_flag)
        test("client re-sends reads after relay restart, never writes", test_client_reconnects_for_reads_not_writes)
        test("read issued during an extension gap succeeds on return", test_read_waits_out_extension_gap)

        print("── v0.3 ──")
        test("--extension-id pins the extension origin", test_extension_id_pinning)
        test("handle_dialog bypasses a command stuck behind a dialog", test_handle_dialog_bypasses_stuck_tab)
        test("client methods send the args the extension reads", test_client_sends_the_arguments_the_extension_reads)
        test("MCP server: handshake, tools, snapshot text, images, errors", test_mcp_server_stdio)

        print("── v0.4 ──")
        test("multiple browsers: refuse ambiguity, route by label/id/connection", test_multiple_browsers_route_by_selection)
        test("a browser dropping fails only its own requests", test_browser_drop_only_fails_its_own_requests)
        test("same browser reconnecting evicts only itself (4001)", test_same_browser_reconnect_replaces_only_itself)
        test("batch/form_fill/resize/downloads/screenshot/settle wire formats", test_v04_wire_formats)
        test("recorder writes a trail, redacts typed text", test_recorder_trail_redacts_typed_text)
        test("MCP v0.4 tools: batch, screenshot note, form_fill, snapshot filter, downloads", test_mcp_v04_tools)

        print("── v0.5 ──")
        test("built-in PDF extractor: simple fonts, Type0+ToUnicode, object streams, encrypted, scanned, junk", test_pdftext_formats)
        test("read_pdf + get_text on a PDF tab read the file via fetch_bytes", test_read_pdf_and_get_text_on_pdf_tab)
        test("workflows: save/list/run with typed params, defaults and errors", test_workflows_save_run_params)
        test("recorder: before-shots, click/drag markers, SVG overlay, final frame, GIF", test_recorder_markers_final_frame_and_gif)
        test("v0.5 client methods send the args the extension reads", test_v05_client_wire_formats)
        test("doctor: unreachable relay, no extension, stale extension, healthy", test_doctor_reports_problems_and_health)
        test("python -m relay CLI + MCP shim + console-script targets", test_cli_and_entry_points)
        test("MCP v0.5 tools: tree format, click/scroll args, events, PDFs, workflows", test_mcp_v05_tools)
        test("MCP workflow_run + doctor tool", test_mcp_workflow_run_and_doctor_tool)

        print("── v0.6 ──")
        test("v0.6 client methods send the args the extension reads", test_v06_client_wire_formats)
        test("MCP v0.6 tools: force/html5/ax/annotate, drop/choose files, network body+HAR+mocks, emulation", test_mcp_v06_tools)
        test("relay config file + `secure` (token, pin, refuses half-applying, idempotent)", test_relay_config_and_secure)
        test("service installers (launchd/systemd/windows) have the right shape; soak script parses", test_service_scripts_and_soak_syntax)
        print("── v0.7 ──")
        test("v0.7 client methods send the args the extension reads", test_v07_client_wire_formats)
        test("site adapters: bundled set parses, args, save/override/delete, run reuses or opens+closes a tab", test_site_adapters)
        test("MCP v0.7 tools: run_js, search_tabs, history/bookmarks, site_*", test_mcp_v07_tools)
    finally:
        stop_relay(relay)
    print(f"\n{len(FAILURES)} failed" if FAILURES else "\nall passed")
    return 1 if FAILURES else 0


# ─── v0.7: run_js, site adapters, tab/history/bookmark search ──

def test_v07_client_wire_formats() -> None:
    seen: dict = {}
    def rec(name, ret):
        async def h(a):
            seen[name] = a
            return ret
        return h
    handlers = {"run_js": rec("run_js", {"result": [1], "logs": ["hi"]}), "search_tabs": rec("search_tabs", {"tabs": [], "total": 0}),
                "history_search": rec("history_search", {"items": []}), "bookmark_search": rec("bookmark_search", {"items": []})}
    with fake_extension(handlers):
        with Bridge(f"ws://127.0.0.1:{PORT}") as b:
            r = b.run_js("return 1", 4, args={"n": 2}, reset=True)
            assert r == {"result": [1], "logs": ["hi"]}
            assert seen["run_js"] == {"tabId": 4, "code": "return 1", "args": {"n": 2}, "frameId": "", "timeoutMs": 30000, "reset": True}, seen["run_js"]
            b.search_tabs("foo bar", content=True, limit=5); assert seen["search_tabs"] == {"query": "foo bar", "content": True, "limit": 5}
            b.history_search("x", days=7, limit=3); assert seen["history_search"] == {"query": "x", "days": 7, "limit": 3}
            b.bookmark_search("y"); assert seen["bookmark_search"] == {"query": "y", "limit": 25}


def test_site_adapters() -> None:
    import tempfile
    from relay import sites
    # every bundled adapter parses, has a description, and declares well-formed args
    listed = sites.list_sites()
    names = {s["name"] for s in listed}
    assert {"hackernews/top", "github/repo", "github/issues", "wikipedia/summary", "npm/package", "pypi/package", "web/links", "web/tables", "web/meta"} <= names, names
    for s in listed:
        assert s["description"] and not s["description"].startswith("(broken"), s
        for k, v in s["args"].items():
            assert isinstance(v, dict) and ("default" in v or v.get("required")), (s["name"], k)
        if s["open"]:
            assert s["open"].startswith("https://"), s
    # header parsing
    meta, code = sites.parse('/* @hermes {"description": "d", "args": {"n": {"default": 3}}} */\nreturn args.n;\n')
    assert meta["description"] == "d" and code.strip() == "return args.n;"
    for bad in ("return 1", '/* @hermes {nope} */\nreturn 1', '/* @hermes {"a": 1} \nreturn 1'):
        try:
            sites.parse(bad); raise AssertionError(f"accepted {bad!r}")
        except sites.SiteError:
            pass
    # argument handling: defaults, coercion from CLI strings, required, unknown
    m = {"args": {"q": {"required": True}, "n": {"default": 10}, "flag": {"default": False}, "s": {"default": "x"}}}
    assert sites.resolve_args(m, {"q": "a", "n": "5", "flag": "yes"}) == {"q": "a", "n": 5, "flag": True, "s": "x"}
    for given, frag in (({}, "missing required argument 'q'"), ({"q": 1, "zzz": 2}, "unknown argument"), ({"q": 1, "n": "abc"}, "expected a number")):
        try:
            sites.resolve_args(m, given); raise AssertionError("accepted " + repr(given))
        except sites.SiteError as e:
            assert frag in str(e), (frag, str(e))
    # save / load / override / delete in a throwaway user dir
    with tempfile.TemporaryDirectory() as d:
        old = os.environ.get("HERMES_BRIDGE_SITES"); os.environ["HERMES_BRIDGE_SITES"] = d
        try:
            path = sites.save("acme/items", "return [args.q];", "items", "https://acme.test/", {"q": {"required": True}})
            assert Path(path).parent.name == "acme" and sites.load("acme/items")["meta"]["open"] == "https://acme.test/"
            sites.save("hackernews/top", "return 'mine';", "override")
            assert sites.load("hackernews/top")["origin"] == "yours"
            assert sites.delete("hackernews/top") and sites.load("hackernews/top")["origin"] == "bundled"
            assert not sites.delete("hackernews/top")
            for bad in ("nosite", "A B/c", "../x/y", "a/b/c"):
                try:
                    sites.save(bad, "return 1"); raise AssertionError("accepted " + bad)
                except sites.SiteError:
                    pass
            try:
                sites.save("a/b", "return 1", open_url="javascript:1"); raise AssertionError("bad open accepted")
            except sites.SiteError:
                pass
            # run(): reuses a tab of the site, else opens one in the background and closes it again
            calls: list = []
            async def tabs(_a):
                calls.append("list_tabs"); return [{"id": 7, "url": "https://other.test/x", "title": ""}]
            async def new_tab(a):
                calls.append(("new_tab", a["url"], a["active"])); return {"tabId": 9, "url": a["url"], "loaded": True}
            async def run_js(a):
                calls.append(("run_js", a["tabId"], a["args"])); return {"result": {"echo": a["args"]}, "logs": []}
            async def close_tab(a):
                calls.append(("close_tab", a["tabId"])); return {"closed": True}
            with fake_extension({"list_tabs": tabs, "new_tab": new_tab, "run_js": run_js, "close_tab": close_tab}):
                with Bridge(f"ws://127.0.0.1:{PORT}") as b:
                    r = b.run_site("acme/items", {"q": "z"})
                    assert r["result"] == {"echo": {"q": "z"}} and r["tabId"] == 9
                    assert ("new_tab", "https://acme.test/", False) in calls and ("close_tab", 9) in calls, calls
                    calls.clear()
                    b.run_site("acme/items", {"q": "z"}, tab_id=3)
                    assert ("run_js", 3, {"q": "z"}) in calls and not any(c[0] == "new_tab" for c in calls if isinstance(c, tuple)), calls
                    try:
                        b.run_site("web/links"); raise AssertionError("web/links without a tab accepted")
                    except BridgeError as e:
                        assert "pass tab_id" in str(e), e
                    try:
                        b.run_site("nope/none"); raise AssertionError
                    except BridgeError as e:
                        assert "no adapter named" in str(e)
        finally:
            if old is None:
                os.environ.pop("HERMES_BRIDGE_SITES", None)
            else:
                os.environ["HERMES_BRIDGE_SITES"] = old


def test_mcp_v07_tools() -> None:
    import tempfile
    seen: dict = {}
    async def run_js(a):
        seen["run_js"] = a; return {"result": {"n": 1}, "logs": ["a"]}
    async def search_tabs(a):
        seen["search_tabs"] = a
        return {"tabs": [{"id": 5, "active": True, "matched": "page text", "title": "Doc", "url": "https://x.test/", "snippet": "the needle here"}], "total": 1, "searchedContent": 3, "skipped": 1}
    async def history(a):
        return {"items": [{"title": "T", "url": "https://h.test/", "lastVisit": "2026-10-22T10:00:00.000Z", "visits": 2}]}
    async def bookmarks(a):
        return {"items": [{"title": "B", "url": "https://b.test/", "folder": "Bar", "added": None}]}
    with tempfile.TemporaryDirectory() as d:
        with _mcp_env({"HERMES_BRIDGE_SITES": d}):
            with _mcp({"run_js": run_js, "search_tabs": search_tabs, "history_search": history, "bookmark_search": bookmarks}) as call:
                names = {t["name"] for t in call.tools}
                assert {"run_js", "search_tabs", "history_search", "bookmark_search", "site_list", "site_run", "site_save", "site_delete"} <= names
                r = call("run_js", tab_id=4, code="return 1", args={"a": 1})["content"][0]["text"]
                assert '"n": 1' in r and seen["run_js"]["args"] == {"a": 1}, r
                t = call("search_tabs", query="needle", content=True)["content"][0]["text"]
                assert "5* [page text] Doc" in t and "the needle here" in t and "searched page text of 3 tab(s), skipped 1" in t, t
                assert "h.test" in call("history_search", query="h")["content"][0]["text"]
                assert "[Bar]" in call("bookmark_search", query="b")["content"][0]["text"]
                lst = call("site_list")["content"][0]["text"]
                assert "hackernews/top(n)" in lst and "github/repo(repo*)" in lst and "[runs on the tab you pass]" in lst, lst
                saved = call("site_save", name="my/thing", code="return 2", description="d")["content"][0]["text"]
                assert "my/thing" in call("site_list")["content"][0]["text"] and "thing.js" in saved
                assert "true" in call("site_delete", name="my/thing")["content"][0]["text"].lower()
                bad = call("site_run", name="web/links")
                assert bad.get("isError") and "pass tab_id" in bad["content"][0]["text"], bad


def assert_(cond, msg=""):
    if not cond:
        raise AssertionError(msg or "assertion failed")


if __name__ == "__main__":
    sys.exit(main())
