"""Hermes Chrome Bridge — Python client.

A small synchronous-style wrapper around the relay WebSocket. Use this
from the agent (or any tool) to drive the user's Chrome.

    from relay.client import Bridge
    b = Bridge()
    b.wait_for_extension()
    print(b.list_tabs())
    b.navigate(b.list_tabs()[0]["id"], "https://supabase.com/dashboard")
    print(b.get_text(tab_id=...))

Methods return the command's result (a dict, list, str, ...) and raise
`BridgeError` on any failure: extension error, relay error, timeout, or a
dropped connection.

The client is intentionally minimal — one connection per process,
one request → one response, no streaming, no async. If you need
async, use `websockets` directly; the protocol is documented in
`relay/server.py`.
"""
from __future__ import annotations

import base64
import contextlib
import html
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Optional

try:
    import websockets
    import websockets.sync.client  # type: ignore
    from websockets.exceptions import ConnectionClosed
    _HAS_SYNC = True
except ImportError:  # pragma: no cover
    websockets = None  # type: ignore
    ConnectionClosed = Exception  # type: ignore
    _HAS_SYNC = False

DEFAULT_URL = os.environ.get("HERMES_BRIDGE_URL", "ws://127.0.0.1:9333")

# Commands that only read state: safe to re-send after a dropped connection.
_IDEMPOTENT = {
    "ping", "list_commands", "list_tabs", "get_url", "get_title", "get_text", "query",
    "screenshot", "frame_tree", "cookies_get", "wait_for", "wait_for_extension",
    "search_tabs", "history_search", "bookmark_search",
}
# Relay errors that mean "extension was away", worth waiting out for reads.
_EXT_AWAY = ("extension not connected", "extension disconnected", "extension reconnected")
# Commands that change the page; these are what a recording captures.
_MUTATING = {"navigate", "new_tab", "click", "click_by_text", "click_at_xy", "type", "type_at_xy", "press_key", "select_option",
             "form_fill", "upload_file", "drag", "handle_dialog", "batch", "drop_files", "choose_file", "run_js"}


def _load_token() -> Optional[str]:
    env = os.environ.get("HERMES_BRIDGE_TOKEN")
    if env:
        return env.strip()
    path = Path(os.environ.get("HERMES_BRIDGE_TOKEN_FILE") or "~/.hermes/bridge-token").expanduser()
    try:
        return path.read_text().strip() or None
    except OSError:
        return None


class BridgeError(RuntimeError):
    """Raised when a command fails. The original message is preserved."""


class _RelayDropped(Exception):
    """Internal: the websocket to the relay closed under us."""


class Bridge:
    """Synchronous client. One instance per process; create another if
    you need concurrency (the relay serializes per tab).

    With `auto_reconnect=True` (default) a dropped relay connection is
    re-established, and read-only commands are transparently retried; a
    state-changing command (click, type, navigate, ...) is never re-sent,
    since it may already have run, and raises BridgeError instead.
    The auth token, if any, comes from $HERMES_BRIDGE_TOKEN or
    ~/.hermes/bridge-token."""

    def __init__(self, url: str = DEFAULT_URL, timeout: float = 30.0, auto_reconnect: bool = True, browser: Optional[str] = None) -> None:
        if not _HAS_SYNC:
            raise RuntimeError("websockets not installed; pip install websockets")
        self._url = url
        self._timeout = timeout
        self._auto_reconnect = auto_reconnect
        self._token = _load_token()
        self._browser = browser or os.environ.get("HERMES_BRIDGE_BROWSER") or None
        self._recorder: Optional["Recorder"] = None
        self._req_id = 0
        self._ws = None
        self._connect()

    def _connect(self) -> None:
        try:
            self._ws = websockets.sync.client.connect(self._url, open_timeout=5, max_size=64 * 1024 * 1024)
        except OSError as e:
            raise BridgeError(f"cannot reach relay at {self._url} ({e}); is `python3 relay/server.py` running?") from e

    def _reconnect(self) -> bool:
        with contextlib.suppress(Exception):
            self._ws.close()
        for delay in (0.2, 0.5, 1.0, 2.0):
            try:
                self._connect()
                return True
            except BridgeError:
                time.sleep(delay)
        return False

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._ws.close()

    # ── core request/response ─────────────────────────────────────
    def _request(self, cmd: str, args: Optional[dict] = None, timeout: Optional[float] = None) -> Any:
        rec = self._recorder
        if rec is None or cmd not in _MUTATING or rec.busy:
            return self._request_retrying(cmd, args, timeout)
        token = rec.before(cmd, args or {})
        try:
            result = self._request_retrying(cmd, args, timeout)
        except BridgeError as e:
            rec.capture(cmd, args or {}, None, str(e), token)
            raise
        rec.capture(cmd, args or {}, result, None, token)
        return result

    def _request_retrying(self, cmd: str, args: Optional[dict], timeout: Optional[float]) -> Any:
        retries = 3 if (self._auto_reconnect and cmd in _IDEMPOTENT) else 0
        while True:
            try:
                return self._request_once(cmd, args, timeout)
            except _RelayDropped as e:
                # Connection died. Reads can simply be asked again on a new
                # connection; anything else might have already happened.
                reconnected = self._auto_reconnect and self._reconnect()
                if reconnected and retries > 0:
                    retries -= 1
                    continue
                why = "reconnected, but not re-sent since it may already have run" if reconnected else str(e)
                raise BridgeError(f"relay connection closed during {cmd!r} ({why})") from e
            except BridgeError as e:
                # The extension is briefly away (service worker restart,
                # relay restart). For reads, wait for it and ask again.
                if retries > 0 and any(m in str(e) for m in _EXT_AWAY):
                    retries -= 1
                    if cmd != "wait_for_extension":
                        with contextlib.suppress(BridgeError, _RelayDropped):
                            self._request_once("wait_for_extension", {"timeoutMs": 5000}, 10)
                    continue
                raise

    def _request_once(self, cmd: str, args: Optional[dict], timeout: Optional[float]) -> Any:
        self._req_id += 1
        req_id = self._req_id
        # A command that waits on its own `timeoutMs` must not be cut short
        # by the client's default timeout; the relay adds the same headroom.
        own = ((args or {}).get("timeoutMs") or 0) / 1000 + 10
        limit = timeout if timeout is not None else max(self._timeout, own)
        payload = {"id": req_id, "cmd": cmd, "args": args or {}}
        if self._token:
            payload["token"] = self._token
        if self._browser:
            payload["browser"] = self._browser
        try:
            self._ws.send(json.dumps(payload))
            deadline = time.monotonic() + limit
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BridgeError(f"timeout waiting for {cmd!r}")
                try:
                    raw = self._ws.recv(timeout=remaining)
                except TimeoutError:
                    raise BridgeError(f"timeout waiting for {cmd!r}") from None
                msg = json.loads(raw)
                # Skip stale replies to earlier requests that timed out.
                if msg.get("id") == req_id:
                    break
        except ConnectionClosed as e:
            raise _RelayDropped(str(e)) from e
        if not msg.get("ok"):
            raise BridgeError(msg.get("error") or "unknown error")
        return msg.get("result")

    # ── server-side commands ─────────────────────────────────────
    def ping(self) -> dict:
        return self._request("ping")

    def wait_for_extension(self, timeout_ms: int = 10_000) -> bool:
        r = self._request("wait_for_extension", {"timeoutMs": timeout_ms})
        return bool(r.get("connected"))

    def list_commands(self) -> dict:
        return self._request("list_commands")

    def list_browsers(self) -> list[dict]:
        """Connected Chrome profiles: [{id, label, version, userAgent, default}]."""
        return self._request("list_browsers")["browsers"]

    def select_browser(self, browser: Optional[str]) -> dict:
        """Make `browser` (id, label, or unique prefix) this connection's default; None clears it.
        Needed when more than one profile is connected, or pass Bridge(browser=...)."""
        r = self._request("select_browser", {"browser": browser})
        self._browser = None  # the relay now remembers it for this connection
        return r

    def shutdown(self) -> None:
        try:
            self._request("shutdown")
        finally:
            self.close()

    # ── extension commands (proxied) ─────────────────────────────
    def list_tabs(self) -> list[dict]:
        return self._request("list_tabs")

    def attach(self, tab_id: int) -> dict:
        return self._request("attach", {"tabId": tab_id})

    def detach(self, tab_id: int) -> dict:
        return self._request("detach", {"tabId": tab_id})

    def get_url(self, tab_id: int) -> dict:
        return self._request("get_url", {"tabId": tab_id})

    def get_title(self, tab_id: int) -> str:
        return self._request("get_title", {"tabId": tab_id})["title"]

    def get_text(self, tab_id: int, frame_id: str = "", mode: str = "") -> str:
        """Visible text. mode="article" returns just the main content (no nav/footer/sidebars)."""
        r = self._request("get_text", {"tabId": tab_id, "frameId": frame_id, "mode": mode or None})
        if r.get("pdf"):  # Chrome's PDF viewer has no DOM text: read the file itself
            return self.read_pdf(r["pdf"]["url"])
        return r["text"]

    def evaluate(self, expression: str, tab_id: int, timeout_ms: int = 10_000, frame_id: str = "") -> Any:
        return self._request("evaluate", {"tabId": tab_id, "expression": expression, "timeoutMs": timeout_ms, "frameId": frame_id}).get("result")

    def navigate(self, tab_id: int, url: str, wait: bool = True, timeout_ms: int = 15_000, settle: Optional[bool] = None) -> dict:
        """Navigate and (by default) wait for the load to finish and the page to settle.
        `result["loaded"]` is False if the page was still loading at timeout."""
        return self._request("navigate", _with_settle({"tabId": tab_id, "url": url, "wait": wait, "timeoutMs": timeout_ms}, settle))

    def click(self, selector: str, tab_id: int, frame_id: str = "", ref: str = "", settle: Optional[bool] = None,
              button: str = "left", count: int = 1, force: bool = False) -> dict:
        """Click by CSS `selector` or by `ref` from snapshot() (pass selector="" with a ref).
        `frame_id` (from frame_tree) targets an iframe, cross-origin included.
        By default it returns once the page has settled (DOM quiet, navigation done);
        `settle=False` returns immediately. `result["settled"]` says whether it calmed down in time.
        `button` is left/right/middle (right opens context menus); `count` 2 = double-click, 3 = triple-click.
        If the click opened tabs or popups they are listed in `result["openedTabs"]`.
        Before clicking it waits (up to `configure(action_timeout_ms=...)`, default 1.5s) until the target is visible,
        enabled, standing still and not covered by something else, and raises a BridgeError saying what is in the way
        ("covered by <div#cookie-banner>") instead of clicking the wrong thing. `force=True` skips those checks."""
        return self._request("click", _with_force(_with_settle(_with_button({"tabId": tab_id, "selector": selector, "frameId": frame_id, "ref": ref}, button, count), settle), force))

    def double_click(self, selector: str, tab_id: int, **kw) -> dict:
        return self.click(selector, tab_id, count=2, **kw)

    def triple_click(self, selector: str, tab_id: int, **kw) -> dict:
        """Selects a whole paragraph/line in most pages."""
        return self.click(selector, tab_id, count=3, **kw)

    def right_click(self, selector: str, tab_id: int, **kw) -> dict:
        return self.click(selector, tab_id, button="right", **kw)

    def type(self, selector: str, text: str, tab_id: int, clear: bool = True, insert: bool = False, frame_id: str = "", ref: str = "") -> dict:
        """Type into a field. `insert=True` pastes the whole string in one
        call (fast); the default sends per-key events. "\\n" presses Enter."""
        return self._request("type", {"tabId": tab_id, "selector": selector, "text": text, "clear": clear, "insert": insert, "frameId": frame_id, "ref": ref})

    def click_by_text(self, text: str, tab_id: int, exact: bool = False, tag: str = "", frame_id: str = "", settle: Optional[bool] = None,
                      button: str = "left", count: int = 1, force: bool = False) -> dict:
        return self._request("click_by_text", _with_force(_with_settle(_with_button({"tabId": tab_id, "text": text, "exact": exact, "tag": tag, "frameId": frame_id}, button, count), settle), force))

    def frame_tree(self, tab_id: int) -> dict:
        return self._request("frame_tree", {"tabId": tab_id})

    def click_at_xy(self, x: float, y: float, tab_id: int, frame_id: str = "", middle: bool = False, settle: Optional[bool] = None,
                    button: str = "", count: int = 1) -> dict:
        return self._request("click_at_xy", _with_settle(_with_button({"tabId": tab_id, "x": x, "y": y, "frameId": frame_id, "middle": middle}, button, count), settle))

    def type_at_xy(self, x: float, y: float, text: str, tab_id: int, frame_id: str = "", insert: bool = False) -> dict:
        return self._request("type_at_xy", {"tabId": tab_id, "x": x, "y": y, "text": text, "frameId": frame_id, "insert": insert})

    def query(self, expression: str, tab_id: int, frame_id: str = "") -> Any:
        return self._request("query", {"tabId": tab_id, "expression": expression, "frameId": frame_id}).get("result")

    def screenshot_ex(self, tab_id: int, full_page: bool = False, format: str = "png", quality: int = 70,
                      max_width: Optional[int] = None, zoom: Optional[float] = None, region: Optional[dict] = None,
                      ref: str = "", selector: str = "", frame_id: str = "", annotate: bool = False, annotate_max: Optional[int] = None) -> dict:
        """Screenshot with control over cost and framing. Returns {"data": bytes, "mimeType", "width", "height",
        "cssWidth", "cssHeight", "pxPerCss", "region": {"x","y"}} where pxPerCss and region map image pixels back to
        viewport CSS pixels: css_x = region.x + px / pxPerCss.
        format "jpeg" (+quality) and max_width shrink it; zoom>1 magnifies; `region` = {x,y,width,height} in
        viewport CSS px; ref/selector captures one element. annotate=True draws each on-screen element's ref on it (a fresh
        viewport snapshot is taken, so those refs work with click/type/... afterwards) and lists them in result["annotated"]:
        a vision model can then say "click e14" instead of estimating coordinates."""
        r = self._request("screenshot", {"tabId": tab_id, "fullPage": full_page, "format": format, "quality": quality, "maxWidth": max_width,
                                         "zoom": zoom, "region": region, "ref": ref, "selector": selector, "frameId": frame_id,
                                         "annotate": annotate or None, "annotateMax": annotate_max})
        r["data"] = base64.b64decode(r["data"])
        return r

    def screenshot(self, tab_id: int, full_page: bool = False, **kw) -> bytes:
        """PNG (or `format="jpeg"`) bytes; see screenshot_ex for the options."""
        return self.screenshot_ex(tab_id, full_page=full_page, **kw)["data"]

    def wait_for(self, selector: str, tab_id: int, timeout_ms: int = 5000, frame_id: str = "") -> bool:
        r = self._request("wait_for", {"tabId": tab_id, "selector": selector, "timeoutMs": timeout_ms, "frameId": frame_id})
        return bool(r.get("found"))

    def cookies_get(self, tab_id: int) -> list[dict]:
        return self._request("cookies_get", {"tabId": tab_id})["cookies"]

    # ── tabs, keys, scrolling ─────────────────────────────────────
    def new_tab(self, url: str = "about:blank", active: bool = True, wait: bool = True, timeout_ms: int = 15_000, group=None) -> dict:
        """Open a tab and put it in the agent's tab group. Returns {"tabId", "url", "loaded", "groupId"}.
        `group`: a name for another group, or False to leave the tab ungrouped."""
        return self._request("new_tab", {"url": url, "active": active, "wait": wait, "timeoutMs": timeout_ms, "group": group})

    def group_tab(self, tab_id: int, title: str = "") -> dict:
        """Move a tab into the named Chrome tab group (default: the configured
        agent group, "Hermes"). new_tab already does this for tabs it opens."""
        return self._request("group_tab", {"tabId": tab_id, "title": title or None})

    def ungroup_tab(self, tab_id: int) -> dict:
        return self._request("ungroup_tab", {"tabId": tab_id})

    def close_group(self, title: str = "") -> dict:
        """Close every tab in the group (default "Hermes"): one-call cleanup."""
        return self._request("close_group", {"title": title or None})

    def close_tab(self, tab_id: int) -> dict:
        return self._request("close_tab", {"tabId": tab_id})

    def activate_tab(self, tab_id: int) -> dict:
        return self._request("activate_tab", {"tabId": tab_id})

    def press_key(self, key: str, tab_id: int, modifiers: Optional[list] = None, times: int = 1, settle: Optional[bool] = None) -> dict:
        """Press a key: Enter, Tab, Escape, Backspace, Delete, Space, Arrow*,
        Home/End, PageUp/PageDown, or one character. `modifiers` from
        Alt/Control/Meta/Shift, e.g. press_key("a", tab, ["Meta"])."""
        return self._request("press_key", _with_settle({"tabId": tab_id, "key": key, "modifiers": modifiers or [], "times": times}, settle))

    def scroll(self, tab_id: int, dy: float = 0, dx: float = 0, selector: str = "", to: str = "", frame_id: str = "", ref: str = "",
               within: str = "", within_ref: str = "", at: Optional[tuple] = None) -> dict:
        """Scroll the page by (dx, dy), to "top"/"bottom", or bring a selector/ref into view.
        To scroll inside a scrollable pane (chat list, modal, table body): `within=`/`within_ref=` scrolls that
        element's own content (returns scrollTop/atBottom), or `at=(x, y)` turns the wheel at a viewport point."""
        a = {"tabId": tab_id, "dx": dx, "dy": dy, "selector": selector or None, "to": to or None, "frameId": frame_id, "ref": ref,
             "within": within or None, "withinRef": within_ref or None}
        if at:
            a.update(x=at[0], y=at[1])
        return self._request("scroll", a)

    def hover(self, tab_id: int, selector: str = "", x: Optional[float] = None, y: Optional[float] = None, frame_id: str = "", ref: str = "") -> dict:
        return self._request("hover", {"tabId": tab_id, "selector": selector, "x": x, "y": y, "frameId": frame_id, "ref": ref})

    # ── snapshot, dialogs, waiting, forms, diagnostics ────────────
    def snapshot(self, tab_id: int, frames: bool = True, viewport_only: bool = False, max_elements: int = 300,
                 query: str = "", roles: Optional[list] = None, mode: str = "elements", source: str = "dom") -> dict:
        """Interactive elements with role, accessible name, state and viewport
        coordinates. Each has a `ref` ("e12", "f2e5" inside frame 2) that
        click/type/hover/scroll/select_option/upload_file accept via `ref=`.
        Refs are invalidated by navigation; snapshot again after it.
        `query` (substring of role/name/value/href) and `roles` filter the listing; refs keep their numbers.
        mode="tree" returns the whole page outline instead (result["nodes"], each with a `depth`): landmarks,
        headings, text blocks and controls in document order. Text blocks and headings get refs too, so they can be
        clicked, hovered, scrolled to or screenshotted.
        source="ax" builds the list from Chrome's accessibility tree instead of the DOM: exact computed roles and names
        (ARIA, label associations, hidden elements), at the cost of a few more calls per element; elements with no
        accessible role are absent and cross-origin iframes are not covered. mode="elements" only."""
        return self._request("snapshot", {"tabId": tab_id, "frames": frames, "viewportOnly": viewport_only, "max": max_elements,
                                          "query": query or None, "roles": roles, "mode": mode, "source": source if source != "dom" else None})

    def handle_dialog(self, tab_id: int, accept: bool = True, text: Optional[str] = None) -> dict:
        """Accept/dismiss an open alert/confirm/prompt (optionally typing `text` into a prompt)."""
        return self._request("handle_dialog", {"tabId": tab_id, "accept": accept, "text": text})

    def get_dialog(self, tab_id: int) -> dict:
        """{"dialog": {...} | None, "autoHandled": [...]}"""
        return self._request("get_dialog", {"tabId": tab_id})

    def configure(self, dialog_policy: Optional[str] = None, idle_detach_ms: Optional[int] = None, tab_group: Optional[str] = None,
                  settle_ms: Optional[int] = None, browser_label: Optional[str] = None, indicator: Optional[bool] = None,
                  action_timeout_ms: Optional[int] = None) -> dict:
        """dialog_policy: "manual" (default; commands fail fast while a dialog is open),
        "accept" or "dismiss" (auto-handle). idle_detach_ms: release the debugger from
        tabs unused this long (default 300000; 0 = never). tab_group: name of the Chrome tab group
        new_tab uses ("" = don't group; default "Hermes"). settle_ms: how long the DOM must be quiet
        before click/press_key/select_option/form_fill/navigate reply (default 200; 0 = don't wait).
        browser_label: how this Chrome profile shows up in list_browsers.
        indicator: show a small "Hermes is controlling this tab" badge on the page and toolbar icon (default on).
        action_timeout_ms: how long click/click_by_text wait for the target to be visible, enabled, still and uncovered
        (default 1500; 0 skips the checks)."""
        return self._request("configure", {"dialogPolicy": dialog_policy, "idleDetachMs": idle_detach_ms, "tabGroup": tab_group,
                                           "settleMs": settle_ms, "browserLabel": browser_label, "indicator": indicator,
                                           "actionTimeoutMs": action_timeout_ms})

    def wait_for_url(self, tab_id: int, url: str = "", pattern: str = "", timeout_ms: int = 10_000) -> dict:
        """Wait until the tab URL contains `url` or matches regex `pattern`."""
        return self._request("wait_for_url", {"tabId": tab_id, "url": url or None, "pattern": pattern or None, "timeoutMs": timeout_ms})

    def wait_for_text(self, text: str, tab_id: int, timeout_ms: int = 10_000, frame_id: str = "", ignore_case: bool = True) -> bool:
        return bool(self._request("wait_for_text", {"tabId": tab_id, "text": text, "timeoutMs": timeout_ms, "frameId": frame_id, "ignoreCase": ignore_case}).get("found"))

    def wait_for_idle(self, tab_id: int, idle_ms: int = 500, timeout_ms: int = 15_000) -> bool:
        """Wait until the tab has had no network requests in flight for `idle_ms`."""
        return bool(self._request("wait_for_idle", {"tabId": tab_id, "idleMs": idle_ms, "timeoutMs": timeout_ms}).get("idle"))

    def upload_file(self, tab_id: int, files, selector: str = "", ref: str = "", frame_id: str = "") -> dict:
        """Set files (local paths) on an <input type=file>."""
        paths = [str(Path(f).expanduser().resolve()) for f in ([files] if isinstance(files, (str, Path)) else files)]
        return self._request("upload_file", {"tabId": tab_id, "files": paths, "selector": selector, "ref": ref, "frameId": frame_id})

    def select_option(self, tab_id: int, selector: str = "", ref: str = "", value: Optional[str] = None,
                      label: Optional[str] = None, index: Optional[int] = None, frame_id: str = "", settle: Optional[bool] = None) -> dict:
        return self._request("select_option", _with_settle({"tabId": tab_id, "selector": selector, "ref": ref, "value": value, "label": label, "index": index, "frameId": frame_id}, settle))

    def drag(self, tab_id: int, from_selector: str = "", to_selector: str = "", from_ref: str = "", to_ref: str = "",
             from_xy: Optional[tuple] = None, to_xy: Optional[tuple] = None, steps: int = 10, html5: Optional[bool] = None) -> dict:
        """Drag between two elements or points. If the source is draggable (draggable=true, an image, a link) this does a real
        native HTML5 drag-and-drop (dragstart/dragover/drop fire, dataTransfer works), falling back to a mouse drag when no
        native drag starts; otherwise it is press / stepped move / release (sliders, mouse-driven sortable lists).
        `html5=True/False` forces one or the other. `result["mode"]` says which happened."""
        a = {"fromSelector": from_selector, "toSelector": to_selector, "fromRef": from_ref, "toRef": to_ref, "steps": steps}
        if html5 is not None:
            a["html5"] = html5
        if from_xy: a.update(fromX=from_xy[0], fromY=from_xy[1])
        if to_xy: a.update(toX=to_xy[0], toY=to_xy[1])
        return self._request("drag", {"tabId": tab_id, **a})

    def console_log(self, tab_id: int, level: str = "", limit: int = 100, clear: bool = False) -> list[dict]:
        """Console messages and uncaught exceptions. Capture starts at the first call."""
        return self._request("console_log", {"tabId": tab_id, "level": level or None, "limit": limit, "clear": clear})["entries"]

    def network_log(self, tab_id: int, filter: str = "", failed_only: bool = False, limit: int = 100, clear: bool = False,
                    headers: bool = False) -> list[dict]:
        """Recent requests {id, url, method, type, status, ms, failed, mime, size}; headers=True adds reqHeaders/respHeaders.
        Capture starts at the first call."""
        return self._request("network_log", {"tabId": tab_id, "filter": filter or None, "failedOnly": failed_only, "limit": limit, "clear": clear,
                                              "headers": headers or None})["requests"]

    def network_body(self, tab_id: int, request_id: str, max_chars: int = 100_000) -> dict:
        """Body of a captured response, by the `id` from network_log: {"body", "base64Encoded", "truncated", "size"}."""
        return self._request("network_body", {"tabId": tab_id, "id": request_id, "maxChars": max_chars})

    def export_har(self, tab_id: int, path: Optional[str] = None) -> dict:
        """The captured traffic as a HAR 1.2 document ({"har": ..., "entries": n}). With `path`, also writes the JSON there."""
        r = self._request("export_har", {"tabId": tab_id})
        if path:
            out = Path(path).expanduser()
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(r["har"], indent=1))
            r["path"] = str(out)
        return r

    def mock_response(self, tab_id: int, url_pattern: str, body: str = "", status: int = 200, json: Any = None, content_type: str = "",
                      headers: Optional[dict] = None, method: str = "", times: int = 0) -> dict:
        """Answer matching requests from the page with a canned response (substring, or a glob with *): for testing error
        states, offline data, or blocking a tracker with an empty script. `json=` sends JSON; `times=N` expires the rule
        after N hits. Needs the tab to stay attached (the extension won't idle-detach it). Undo with clear_network_rules."""
        a = {"tabId": tab_id, "urlPattern": url_pattern, "body": body, "status": status, "contentType": content_type or None,
             "headers": headers, "method": method or None, "times": times or None}
        if json is not None:
            a["json"] = json
        return self._request("mock_response", a)

    def block_requests(self, tab_id: int, urls) -> dict:
        """Block requests whose URL matches (substring/glob, e.g. "*analytics*", "*.png"); they show up as failed."""
        return self._request("block_requests", {"tabId": tab_id, "urls": [urls] if isinstance(urls, str) else list(urls)})

    def network_rules(self, tab_id: int) -> dict:
        return self._request("network_rules", {"tabId": tab_id})

    def clear_network_rules(self, tab_id: int) -> dict:
        return self._request("clear_network_rules", {"tabId": tab_id})

    # ── emulation ─────────────────────────────────────────────────
    def emulate(self, tab_id: int, device: str = "", width: Optional[int] = None, height: Optional[int] = None,
                device_scale_factor: Optional[float] = None, mobile: Optional[bool] = None, user_agent: str = "", touch: Optional[bool] = None,
                geolocation: Optional[dict] = None, timezone: str = "", locale: str = "", color_scheme: str = "", reduced_motion: Optional[bool] = None,
                cpu_throttle: Optional[float] = None, offline: Optional[bool] = None, latency_ms: Optional[int] = None,
                download_kbps: Optional[int] = None, upload_kbps: Optional[int] = None) -> dict:
        """Make this tab behave like another device/place/connection. device presets: iphone-14, pixel-7, ipad, desktop-1080p,
        laptop. geolocation={"latitude":..,"longitude":..}; timezone "Europe/London"; locale "en-GB"; color_scheme "dark";
        cpu_throttle 4 = 4x slower; offline / latency_ms / download_kbps / upload_kbps for network conditions.
        Lasts while the debugger stays attached (such tabs aren't idle-detached); clear_emulation undoes it."""
        a = {"tabId": tab_id, "device": device or None, "width": width, "height": height, "deviceScaleFactor": device_scale_factor, "mobile": mobile,
             "userAgent": user_agent or None, "touch": touch, "geolocation": geolocation, "timezone": timezone or None, "locale": locale or None,
             "colorScheme": color_scheme or None, "reducedMotion": reduced_motion, "cpuThrottle": cpu_throttle, "offline": offline,
             "latencyMs": latency_ms, "downloadKbps": download_kbps, "uploadKbps": upload_kbps}
        return self._request("emulate", {k: v for k, v in a.items() if v is not None})

    def clear_emulation(self, tab_id: int) -> dict:
        return self._request("clear_emulation", {"tabId": tab_id})

    # ── files, recovery ───────────────────────────────────────────
    def drop_files(self, tab_id: int, files, selector: str = "", ref: str = "", at: Optional[tuple] = None, frame_id: str = "",
                   settle: Optional[bool] = None) -> dict:
        """Drop local files onto a dropzone (an element listening for `drop`, with no <input type=file> to use upload_file on)."""
        paths = [str(Path(f).expanduser().resolve()) for f in ([files] if isinstance(files, (str, Path)) else files)]
        a = {"tabId": tab_id, "files": paths, "selector": selector, "ref": ref, "frameId": frame_id}
        if at:
            a.update(x=at[0], y=at[1])
        return self._request("drop_files", _with_settle(a, settle))

    def choose_file(self, tab_id: int, files, selector: str = "", ref: str = "", timeout_ms: int = 5000, force: bool = False, frame_id: str = "") -> dict:
        """For sites that create a file input only when you click (so there is nothing to upload_file to): clicks the
        element, intercepts the file chooser it opens, and answers it with `files`."""
        paths = [str(Path(f).expanduser().resolve()) for f in ([files] if isinstance(files, (str, Path)) else files)]
        return self._request("choose_file", _with_force({"tabId": tab_id, "files": paths, "selector": selector, "ref": ref, "timeoutMs": timeout_ms, "frameId": frame_id}, force))

    def reset_state(self) -> dict:
        """Make the extension forget its in-memory state and reload it from storage, as after Chrome restarts its worker."""
        return self._request("reset_state")

    def list_targets(self) -> list[dict]:
        """Raw debugger targets (diagnostics; includes cross-origin iframes)."""
        return self._request("list_targets")["targets"]

    def batch(self, steps: list, tab_id: Optional[int] = None, stop_on_error: bool = True, timeout_ms: int = 120_000) -> dict:
        """Run several commands in one round trip. steps = [{"cmd": "click", "args": {"ref": "e3"}}, ...]; a step without
        tabId uses `tab_id` ("$tab" = the tab id from the latest step that returned one, e.g. new_tab).
        Returns {"results": [{"cmd", "ok", "result"|"error"}], "completed", "failed"}; per-step errors are in the
        results, not raised."""
        return self._request("batch", {"tabId": tab_id, "steps": steps, "stopOnError": stop_on_error, "timeoutMs": timeout_ms})

    def form_fill(self, tab_id: int, fields, continue_on_error: bool = False, settle: Optional[bool] = None) -> dict:
        """Fill many controls at once: fields = {"e3": "Ada", "e4": True, "#country": "Canada"} or
        [{"ref"|"selector", "value", "frameId"?}]. Handles text/textarea/number/date/range, select (by value or label),
        checkbox/radio (True/False) and contenteditable."""
        return self._request("form_fill", _with_settle({"tabId": tab_id, "fields": fields, "continueOnError": continue_on_error}, settle))

    def resize_window(self, tab_id: int, width: Optional[int] = None, height: Optional[int] = None, left: Optional[int] = None,
                      top: Optional[int] = None, state: str = "") -> dict:
        """Resize/move the tab's window, or set state to normal/minimized/maximized/fullscreen."""
        return self._request("resize_window", {"tabId": tab_id, "width": width, "height": height, "left": left, "top": top, "state": state or None})

    def list_downloads(self, limit: int = 20, state: str = "") -> list[dict]:
        return self._request("list_downloads", {"limit": limit, "state": state or None})["downloads"]

    def wait_for_download(self, timeout_ms: int = 30_000, url_contains: str = "", since_ms: int = 10_000) -> dict:
        """Wait for a download that started within the last `since_ms` and finished.
        Returns {"completed", "path", "download"}; `path` is the file on disk."""
        return self._request("wait_for_download", {"timeoutMs": timeout_ms, "urlContains": url_contains or None, "sinceMs": since_ms})

    def remove_download(self, download_id: int, delete_file: bool = False) -> dict:
        return self._request("remove_download", {"id": download_id, "deleteFile": delete_file})

    # ── history, events, PDFs ─────────────────────────────────────
    def go_back(self, tab_id: int, wait: bool = True, timeout_ms: int = 15_000) -> dict:
        """Browser Back. Raises BridgeError("no page to go back to") when there is no history."""
        return self._request("go_back", {"tabId": tab_id, "wait": wait, "timeoutMs": timeout_ms})

    def go_forward(self, tab_id: int, wait: bool = True, timeout_ms: int = 15_000) -> dict:
        return self._request("go_forward", {"tabId": tab_id, "wait": wait, "timeoutMs": timeout_ms})

    def reload(self, tab_id: int, hard: bool = False, wait: bool = True, timeout_ms: int = 15_000) -> dict:
        return self._request("reload", {"tabId": tab_id, "hard": hard, "wait": wait, "timeoutMs": timeout_ms})

    def get_events(self, since: int = 0, tab_id: Optional[int] = None, types: Optional[list] = None) -> dict:
        """Things that happened between commands: {"events": [{seq, type, ...}], "lastSeq"}. Types: tab_opened,
        dialog, download_started/complete/interrupted, navigated. Pass the previous lastSeq as `since`."""
        return self._request("get_events", {"since": since, "tabId": tab_id, "types": types})

    def print_to_pdf(self, tab_id: int, landscape: bool = False, scale: Optional[float] = None) -> bytes:
        """Render the page to a PDF (Chrome's print engine) and return the bytes."""
        return base64.b64decode(self._request("print_to_pdf", {"tabId": tab_id, "landscape": landscape, "scale": scale})["data"])

    def fetch_bytes(self, url: str, max_bytes: int = 30_000_000) -> dict:
        """Download a URL using the browser's cookies. Returns {"data": bytes, "contentType", "size"}."""
        r = self._request("fetch_bytes", {"url": url, "maxBytes": max_bytes, "timeoutMs": 60_000})
        r["data"] = base64.b64decode(r["data"])
        return r

    def read_pdf(self, source, pages: bool = False):
        """Text of a PDF. `source` is a URL, or a tab id showing one. Downloaded with the browser's cookies (so
        signed-in PDFs work) and read with pdftotext or pypdf if installed, else the built-in extractor
        (relay/pdftext.py). pages=True returns {"pages": [...], "method": ...}."""
        from relay import pdftext
        url = self.get_url(source)["url"] if isinstance(source, int) else str(source)
        try:
            data = self.fetch_bytes(url)["data"]
            return pdftext.read_text(data, pages=pages)
        except pdftext.PdfError as e:
            raise BridgeError(f"cannot read PDF {url[:80]}: {e}") from e

    def diagnose(self) -> dict:
        """The extension's view of itself: version, granted permissions, config, attached tabs."""
        return self._request("diagnose")

    # ── saved workflows ───────────────────────────────────────────
    def save_workflow(self, name: str, steps: list, description: str = "", params: Optional[dict] = None) -> str:
        """Save a named batch to ~/.hermes/workflows/<name>.json. Strings in `steps` may contain {{param}} placeholders;
        `params` maps each param to its default (None = required). Returns the file path."""
        return str(_workflow_store().save(name, steps, description, params or {}))

    def run_workflow(self, name: str, tab_id: Optional[int] = None, params: Optional[dict] = None, stop_on_error: bool = True) -> dict:
        """Run a saved workflow as one batch, filling {{placeholders}} from `params` (+ defaults)."""
        wf = _workflow_store().load(name)
        steps = _fill_params(wf["steps"], wf.get("params", {}), params or {})
        return self.batch(steps, tab_id=tab_id, stop_on_error=stop_on_error)

    def list_workflows(self) -> list[dict]:
        return _workflow_store().list()

    def delete_workflow(self, name: str) -> bool:
        return _workflow_store().delete(name)

    # ── scripts with memory, adapters, search ─────────────────────
    def run_js(self, code: str, tab_id: int, args: Optional[dict] = None, frame_id: str = "", timeout_ms: int = 30_000, reset: bool = False) -> dict:
        """Run the body of an async function in the page and return {"result", "logs"}. `return` a value.
        In scope: `args`, `state` (a dict-like object that persists between calls, even across navigations),
        `$`, `$$`, `text(sel)`, `sleep(ms)`, `waitFor(selectorOrFn, ms)`, `fetchJson(url)`, `fetchText(url)`, `log(...)`
        (console.log is captured too). `reset=True` clears `state` first. A throw becomes a BridgeError with the stack."""
        return self._request("run_js", {"tabId": tab_id, "code": code, "args": args or {}, "frameId": frame_id, "timeoutMs": timeout_ms, "reset": reset},
                             timeout=timeout_ms / 1000 + 15)

    def search_tabs(self, query: str, content: bool = False, limit: int = 20) -> dict:
        """Find open tabs by title/URL words; content=True also searches page text (no debugger banner, tabs untouched)."""
        return self._request("search_tabs", {"query": query, "content": content, "limit": limit})

    def history_search(self, query: str = "", days: int = 30, limit: int = 25) -> dict:
        """Browser history (needs the one-time "Allow history & bookmarks search" click in the extension popup)."""
        return self._request("history_search", {"query": query, "days": days, "limit": limit})

    def bookmark_search(self, query: str = "", limit: int = 25) -> dict:
        """Bookmarks matching `query` (empty = most recent). Needs the same one-time popup click as history."""
        return self._request("bookmark_search", {"query": query, "limit": limit})

    def list_sites(self) -> list:
        """Site adapters you can run: bundled ones plus yours in ~/.hermes/sites."""
        from relay import sites
        return sites.list_sites()

    def run_site(self, name: str, args: Optional[dict] = None, tab_id: Optional[int] = None, keep_tab: bool = False, timeout_ms: int = 30_000) -> dict:
        """Run an adapter like "hackernews/top" with `args`; returns {"result", "logs", "tabId"}. Opens (and closes) a
        background tab of the site unless one is open or `tab_id` is given."""
        from relay import sites
        try:
            return sites.run(self, name, args, tab_id=tab_id, keep_tab=keep_tab, timeout_ms=timeout_ms)
        except sites.SiteError as e:
            raise BridgeError(str(e)) from e

    def save_site(self, name: str, code: str, description: str = "", open_url: Optional[str] = None, args: Optional[dict] = None) -> str:
        """Save your own adapter (function body, see run_js) as ~/.hermes/sites/<site>/<command>.js. Returns the path."""
        from relay import sites
        try:
            return sites.save(name, code, description, open_url, args)
        except sites.SiteError as e:
            raise BridgeError(str(e)) from e

    def delete_site(self, name: str) -> bool:
        from relay import sites
        try:
            return sites.delete(name)
        except sites.SiteError as e:
            raise BridgeError(str(e)) from e

    # ── recording ─────────────────────────────────────────────────
    def start_recording(self, directory: Optional[str] = None, tab_id: Optional[int] = None, max_width: int = 900, include_text: bool = False) -> str:
        """Capture a downscaled screenshot after every page-changing command into `directory`
        (default ~/.hermes/recordings/<timestamp>). Typed text is recorded as a character count unless
        include_text=True. Returns the directory; call stop_recording() to write the trail."""
        if self._recorder is not None:
            raise BridgeError("already recording; call stop_recording() first")
        self._recorder = Recorder(self, directory, tab_id, max_width, include_text)
        return str(self._recorder.dir)

    def stop_recording(self, gif: bool = False) -> dict:
        """Write trail.html + trail.json (+ trail.gif if gif=True and Pillow is installed). Returns the paths."""
        rec, self._recorder = self._recorder, None
        if rec is None:
            raise BridgeError("not recording")
        return rec.finish(gif)

    @contextlib.contextmanager
    def recording(self, directory: Optional[str] = None, **kw):
        path = self.start_recording(directory, **kw)
        try:
            yield path
        finally:
            if self._recorder is not None:
                self.stop_recording()

    def reload_extension(self) -> dict:
        """Restart the extension (picks up edited files). It reconnects by itself."""
        return self._request("reload_extension")

    # ── context manager ───────────────────────────────────────────
    def __enter__(self) -> "Bridge":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _with_settle(args: dict, settle: Optional[bool]) -> dict:
    if settle is not None:
        args["settle"] = settle
    return args


def _with_force(args: dict, force: bool) -> dict:
    if force:
        args["force"] = True
    return args


def _with_button(args: dict, button: str, count: int) -> dict:
    if button and button != "left":
        args["button"] = button
    if count and count != 1:
        args["clickCount"] = count
    return args


# ── saved workflows ───────────────────────────────────────────────

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


class _WorkflowStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def _path(self, name: str) -> Path:
        if not _NAME_RE.match(name or ""):
            raise BridgeError(f"bad workflow name {name!r}: use letters, digits, '_', '-', '.' (max 64)")
        return self.root / f"{name}.json"

    def save(self, name: str, steps: list, description: str, params: dict) -> Path:
        path = self._path(name)  # validate the name first so a bad name is reported as such
        if not isinstance(steps, list) or not steps:
            raise BridgeError("a workflow needs a non-empty list of steps")
        used = set()
        _fill_params(steps, {}, {}, collect=used)
        unknown = used - set(params)
        if unknown:
            raise BridgeError(f"steps use {{{{{', '.join(sorted(unknown))}}}}} but params doesn't declare them (give each a default, or None if required)")
        self.root.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"name": name, "description": description, "params": params, "steps": steps}, indent=1))
        return path

    def load(self, name: str) -> dict:
        path = self._path(name)
        if not path.exists():
            raise BridgeError(f"no workflow named {name!r}; saved: {', '.join(w['name'] for w in self.list()) or 'none'}")
        return json.loads(path.read_text())

    def list(self) -> list:
        out = []
        for p in sorted(self.root.glob("*.json")) if self.root.exists() else []:
            try:
                w = json.loads(p.read_text())
                out.append({"name": w.get("name", p.stem), "description": w.get("description", ""), "params": w.get("params", {}), "steps": len(w.get("steps", []))})
            except (OSError, ValueError):
                continue
        return out

    def delete(self, name: str) -> bool:
        path = self._path(name)
        if path.exists():
            path.unlink()
            return True
        return False


def _workflow_store() -> _WorkflowStore:
    return _WorkflowStore(Path(os.environ.get("HERMES_BRIDGE_WORKFLOWS") or "~/.hermes/workflows").expanduser())


def _fill_params(node: Any, declared: dict, given: dict, collect: Optional[set] = None) -> Any:
    """Substitute {{name}} placeholders in every string of `node`. A string that is exactly one placeholder takes
    the parameter's own type (so a number stays a number); otherwise it is spliced in as text."""
    if collect is None:
        extra = set(given) - set(declared)
        if extra:
            raise BridgeError(f"unknown workflow parameter(s): {', '.join(sorted(extra))}; declared: {', '.join(declared) or 'none'}")
        missing = [k for k, dflt in declared.items() if dflt is None and k not in given]
        if missing:
            raise BridgeError(f"missing required workflow parameter(s): {', '.join(missing)}")

    def val(k: str) -> Any:
        return given[k] if k in given else declared.get(k)

    def walk(x: Any) -> Any:
        if isinstance(x, str):
            names = _PLACEHOLDER.findall(x)
            if collect is not None:
                collect.update(names)
                return x
            whole = _PLACEHOLDER.fullmatch(x.strip())
            if whole:
                return val(whole.group(1))
            return _PLACEHOLDER.sub(lambda m: str(val(m.group(1))), x)
        if isinstance(x, list):
            return [walk(i) for i in x]
        if isinstance(x, dict):
            return {k: walk(v) for k, v in x.items()}
        return x
    return walk(node)


class Recorder:
    """Screenshot-per-action trail of what an agent did. See Bridge.start_recording.

    For each page-changing command it keeps the screenshot taken just BEFORE it (so you see what was about to be
    clicked) with a marker where the click/drag landed, plus a final frame at the end. Markers are SVG overlays in
    trail.html (no extra libraries) and are drawn into the frames of trail.gif when Pillow is installed."""

    SECRET_ARGS = {"text", "value", "fields"}
    POINT_CMDS = {"click", "click_by_text", "click_at_xy", "hover"}

    def __init__(self, bridge: Bridge, directory: Optional[str], tab_id: Optional[int], max_width: int, include_text: bool) -> None:
        self.bridge = bridge
        self.tab_id = tab_id
        self.max_width = max_width
        self.include_text = include_text
        self.dir = Path(directory).expanduser() if directory else Path("~/.hermes/recordings").expanduser() / time.strftime("%Y%m%d-%H%M%S")
        self.dir.mkdir(parents=True, exist_ok=True)
        self.steps: list[dict] = []
        self.busy = False  # our own screenshots must not be recorded in turn
        self.last_tab: Optional[int] = tab_id
        self._t0 = time.time()

    def _summary(self, args: dict) -> dict:
        out = {}
        for k, v in args.items():
            if v in (None, "", [], {}) or k in ("tabId", "timeoutMs", "frameId"):
                continue
            if k in self.SECRET_ARGS and not self.include_text:
                out[k] = f"<{len(v)} chars>" if isinstance(v, str) else "<redacted>"
            else:
                out[k] = v
        return out

    def _shoot(self, tab: int) -> Optional[dict]:
        self.busy = True
        try:
            r = self.bridge._request_retrying("screenshot", {"tabId": tab, "format": "jpeg", "quality": 60, "maxWidth": self.max_width}, None)
            r["data"] = base64.b64decode(r["data"])
            return r
        except (BridgeError, OSError, ValueError):
            return None  # e.g. the tab was just closed
        finally:
            self.busy = False

    def before(self, cmd: str, args: dict) -> Optional[dict]:
        tab = args.get("tabId") or self.tab_id
        if tab is None or cmd == "new_tab":
            return None
        self.last_tab = tab
        return self._shoot(tab)

    @staticmethod
    def _marker(cmd: str, result: Any, shot: dict) -> Optional[dict]:
        ppc, rg = shot.get("pxPerCss"), shot.get("region") or {}
        if not ppc or not isinstance(result, dict):
            return None
        def px(pt):
            return {"x": round((pt["x"] - rg.get("x", 0)) * ppc, 1), "y": round((pt["y"] - rg.get("y", 0)) * ppc, 1)}
        try:
            if cmd in Recorder.POINT_CMDS and "x" in result and "y" in result:
                return {"kind": "click", **px(result)}
            if cmd == "drag" and "from" in result and "to" in result:
                a, b = px(result["from"]), px(result["to"])
                return {"kind": "drag", "x1": a["x"], "y1": a["y"], "x2": b["x"], "y2": b["y"]}
        except (KeyError, TypeError):
            pass
        return None

    def capture(self, cmd: str, args: dict, result: Any, error: Optional[str], token: Optional[dict] = None) -> None:
        n = len(self.steps) + 1
        shot = token
        tab = args.get("tabId") or (result.get("tabId") if isinstance(result, dict) else None) or self.tab_id
        if tab is not None:
            self.last_tab = tab
        if shot is None and tab is not None:  # no before-shot (e.g. new_tab): use one taken after
            shot = self._shoot(tab)
        image, marker, size = None, None, None
        if shot is not None:
            image = f"{n:03d}-{cmd}.jpg"
            try:
                (self.dir / image).write_bytes(shot["data"])
                size = [shot.get("width"), shot.get("height")]
                marker = self._marker(cmd, result, shot)
            except OSError:
                image = None
        self.steps.append({"n": n, "t": round(time.time() - self._t0, 2), "cmd": cmd, "args": self._summary(args),
                           "ok": error is None, "error": error, "image": image, "size": size, "marker": marker})

    @staticmethod
    def _svg(step: dict) -> str:
        m, size = step.get("marker"), step.get("size")
        if not m or not size or not size[0]:
            return ""
        w, h = size
        r = max(12, w * 0.022)
        sw = max(2, w * 0.004)
        if m["kind"] == "click":
            body = f'<circle cx="{m["x"]}" cy="{m["y"]}" r="{r}" fill="rgba(255,0,60,.18)" stroke="#ff003c" stroke-width="{sw}"/><circle cx="{m["x"]}" cy="{m["y"]}" r="{sw}" fill="#ff003c"/>'
        else:
            body = (f'<line x1="{m["x1"]}" y1="{m["y1"]}" x2="{m["x2"]}" y2="{m["y2"]}" stroke="#ff003c" stroke-width="{sw}" stroke-dasharray="{sw * 3} {sw * 2}"/>'
                    f'<circle cx="{m["x1"]}" cy="{m["y1"]}" r="{r * .6}" fill="none" stroke="#ff003c" stroke-width="{sw}"/>'
                    f'<circle cx="{m["x2"]}" cy="{m["y2"]}" r="{r}" fill="rgba(255,0,60,.18)" stroke="#ff003c" stroke-width="{sw}"/>')
        return f'<svg viewBox="0 0 {w} {h}" preserveAspectRatio="none" style="position:absolute;inset:0;width:100%;height:100%">{body}</svg>'

    def finish(self, gif: bool) -> dict:
        final = None
        if self.last_tab is not None:
            shot = self._shoot(self.last_tab)
            if shot is not None:
                final = "final.jpg"
                try:
                    (self.dir / final).write_bytes(shot["data"])
                except OSError:
                    final = None
        (self.dir / "trail.json").write_text(json.dumps(self.steps, indent=1, default=str))
        rows = []
        for s in self.steps:
            img = (f'<div class="frame"><img src="{html.escape(s["image"])}" loading="lazy">{self._svg(s)}</div>' if s["image"] else "<em>(no screenshot)</em>")
            err = f'<p class="err">{html.escape(s["error"])}</p>' if s["error"] else ""
            rows.append(f'<section><h3>{s["n"]}. {html.escape(s["cmd"])} <small>+{s["t"]}s</small></h3>'
                        f'<code>{html.escape(json.dumps(s["args"], default=str))}</code>{err}{img}</section>')
        if final:
            rows.append(f'<section><h3>final state</h3><div class="frame"><img src="{final}" loading="lazy"></div></section>')
        page = ('<!doctype html><meta charset=utf-8><title>Hermes trail</title><style>body{font:14px system-ui;max-width:960px;margin:2em auto;padding:0 1em}'
                'section{margin:1.5em 0;padding-bottom:1em;border-bottom:1px solid #ddd}.frame{position:relative;margin-top:.5em;line-height:0}img{width:100%;border:1px solid #ccc}'
                '.err{color:#b00}code{display:block;white-space:pre-wrap;word-break:break-all;color:#555}small{color:#888;font-weight:normal}</style>'
                f'<h1>{len(self.steps)} steps</h1>' + "".join(rows))
        (self.dir / "trail.html").write_text(page)
        out = {"dir": str(self.dir), "steps": len(self.steps), "html": str(self.dir / "trail.html"), "json": str(self.dir / "trail.json"),
               "final": str(self.dir / final) if final else None, "gif": None}
        if gif:
            try:
                from PIL import Image, ImageDraw  # type: ignore
                frames = []
                for s in self.steps:
                    if not s["image"]:
                        continue
                    im = Image.open(self.dir / s["image"]).convert("RGB")
                    d = ImageDraw.Draw(im)
                    m = s.get("marker")
                    r = max(12, im.width * 0.022)
                    if m and m["kind"] == "click":
                        d.ellipse([m["x"] - r, m["y"] - r, m["x"] + r, m["y"] + r], outline=(255, 0, 60), width=max(2, im.width // 250))
                    elif m:
                        d.line([m["x1"], m["y1"], m["x2"], m["y2"]], fill=(255, 0, 60), width=max(2, im.width // 250))
                        d.ellipse([m["x2"] - r, m["y2"] - r, m["x2"] + r, m["y2"] + r], outline=(255, 0, 60), width=max(2, im.width // 250))
                    d.rectangle([0, 0, 6 + 7 * len(f'{s["n"]}. {s["cmd"]}'), 16], fill=(0, 0, 0))
                    d.text((4, 2), f'{s["n"]}. {s["cmd"]}', fill=(255, 255, 255))
                    frames.append(im.convert("P", palette=Image.ADAPTIVE))
                if final:
                    frames.append(Image.open(self.dir / final).convert("RGB").convert("P", palette=Image.ADAPTIVE))
                if frames:
                    frames[0].save(self.dir / "trail.gif", save_all=True, append_images=frames[1:], duration=1200, loop=0)
                    out["gif"] = str(self.dir / "trail.gif")
            except ImportError:
                out["gif_note"] = "Pillow not installed (pip install pillow) — trail.html has the same frames and markers"
            except Exception as e:  # a corrupt frame must not lose the rest of the trail
                out["gif_note"] = f"could not build the GIF ({type(e).__name__}: {e}) — trail.html has the frames"
        return out
