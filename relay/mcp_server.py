#!/usr/bin/env python3
"""Hermes Chrome Bridge — MCP server (stdio).

Exposes the bridge to any MCP client (Claude Code, Claude Desktop, ...) so
the model can drive your own, logged-in Chrome. Standard library only (the
official `mcp` package needs Python 3.10+); it speaks newline-delimited
JSON-RPC 2.0 on stdin/stdout and logs to stderr.

Register it with Claude Code:

    claude mcp add hermes-chrome -- python3 /path/to/hermes-chrome-bridge/mcp/server.py
    # or, if installed with pip:  claude mcp add hermes-chrome -- hermes-bridge mcp

The relay (relay/server.py) must be running and the extension connected.
Workflow for the model: `snapshot` a tab, then act on elements by `ref`.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any, Callable, Optional

from relay.client import Bridge, BridgeError

SERVER_INFO = {"name": "hermes-chrome-bridge", "version": "0.7.0"}
SUPPORTED_PROTOCOLS = ["2025-06-18", "2025-03-26", "2024-11-05"]
MAX_TEXT = 20_000

_bridge: Optional[Bridge] = None


def bridge() -> Bridge:
    global _bridge
    if _bridge is None:
        _bridge = Bridge()
    return _bridge


# ── snapshot → compact text ───────────────────────────────────────

def format_snapshot(s: dict) -> str:
    out = [f'Page: {s.get("title") or "(untitled)"} — {s.get("url")}']
    vp, sc = s.get("viewport", {}), s.get("scroll", {})
    out.append(f'Viewport {vp.get("w")}x{vp.get("h")}, scrolled {sc.get("y", 0)}/{sc.get("maxY", 0)}px')
    for h in s.get("headings", [])[:12]:
        out.append(f'{"#" * min(max(h.get("level", 2), 1), 3)} {h["text"]}')
    for f in s.get("frames", []):
        note = f' ERROR {f["error"]}' if f.get("error") else f' ({f.get("elements", 0)} elements)'
        out.append(f'frame {f["n"]}: {f.get("url", "")[:80]}{" [cross-origin]" if f.get("crossOrigin") else ""}{note}')
    els = s.get("elements", [])
    out.append(f"Elements ({len(els)}{', truncated' if s.get('truncated') else ''}):")
    for e in els:
        flags = []
        for k in ("disabled", "checked", "selected", "required", "focused", "covered"):
            if e.get(k):
                flags.append(k)
        if "expanded" in e:
            flags.append("expanded" if e["expanded"] else "collapsed")
        if not e.get("inView", True):
            flags.append("offscreen")
        extra = ""
        if e.get("type"):
            extra += f' type={e["type"]}'
        if e.get("value"):
            extra += f' value={json.dumps(e["value"])}'
        if e.get("href"):
            extra += f' href={e["href"]}'
        name = e.get("name") or ""
        out.append(f'[{e["ref"]}] {e["role"]} {json.dumps(name)}{extra}{" (" + ", ".join(flags) + ")" if flags else ""} @({e["x"]},{e["y"]})')
    return "\n".join(out)


def _flags(e: dict) -> str:
    flags = [k for k in ("disabled", "checked", "selected", "required", "focused", "covered") if e.get(k)]
    if "expanded" in e:
        flags.append("expanded" if e["expanded"] else "collapsed")
    if e.get("inView") is False:
        flags.append("offscreen")
    return f" ({', '.join(flags)})" if flags else ""


def format_tree(s: dict) -> str:
    """Indented outline: landmarks, headings, text and controls in document order."""
    out = [f'Page: {s.get("title") or "(untitled)"} — {s.get("url")}']
    vp, sc = s.get("viewport", {}), s.get("scroll", {})
    out.append(f'Viewport {vp.get("w")}x{vp.get("h")}, scrolled {sc.get("y", 0)}/{sc.get("maxY", 0)}px')
    for f in s.get("frames", []):
        note = f' ERROR {f["error"]}' if f.get("error") else f' ({f.get("elements", 0)} nodes)'
        out.append(f'frame {f["n"]}: {f.get("url", "")[:80]}{" [cross-origin]" if f.get("crossOrigin") else ""}{note}')
    nodes = s.get("nodes", [])
    out.append(f"Outline ({len(nodes)} nodes{', truncated' if s.get('truncated') else ''}); [ref] = usable with click/hover/scroll/screenshot:")
    for n in nodes:
        pad = "  " * min(n.get("depth", 0), 12)
        k = n.get("kind")
        ref = f'[{n["ref"]}] ' if n.get("ref") else ""
        if k == "control":
            extra = (f' type={n["type"]}' if n.get("type") else "") + (f' value={json.dumps(n["value"])}' if n.get("value") else "") + (f' href={n["href"]}' if n.get("href") else "")
            out.append(f'{pad}{ref}{n["role"]} {json.dumps(n.get("name") or "")}{extra}{_flags(n)}')
        elif k == "heading":
            out.append(f'{pad}{ref}{"#" * n.get("level", 2)} {n["text"]}')
        elif k == "landmark":
            out.append(f'{pad}{ref}<{n["role"]}{" " + json.dumps(n["name"]) if n.get("name") else ""}>')
        else:
            more = "…" if n.get("chars", 0) > len(n["text"]) else ""
            out.append(f'{pad}{ref}{json.dumps(n["text"], ensure_ascii=False)}{more}')
    return "\n".join(out)


# ── tool table ────────────────────────────────────────────────────

def _obj(props: dict, required: Optional[list] = None) -> dict:
    return {"type": "object", "properties": props, "required": required or [], "additionalProperties": False}


TAB = {"type": "integer", "description": "Tab id from `tabs` or `new_tab`."}
REF = {"type": "string", "description": "Element ref from `snapshot` (e.g. e12, f2e5). Preferred over selector."}
SEL = {"type": "string", "description": "CSS selector (pierces open shadow DOM). Use when no ref is available."}
FRAME = {"type": "string", "description": "frameId from `frames` to act inside an iframe (not needed with refs)."}
TIMEOUT = {"type": "integer", "description": "Timeout in milliseconds."}
SETTLE = {"type": "boolean", "description": "Wait for the page to settle (DOM quiet, navigation done) before returning. Default true; false returns immediately."}

TOOLS: list = []


def tool(name: str, description: str, schema: dict):
    def deco(fn: Callable[[dict], Any]):
        TOOLS.append({"name": name, "description": description, "inputSchema": schema, "fn": fn})
        return fn
    return deco


def _target(a: dict) -> dict:
    return {"ref": a.get("ref") or "", "selector": a.get("selector") or "", "frame_id": a.get("frame_id") or ""}


@tool("tabs", "List open Chrome tabs (id, title, url). chrome:// pages are hidden.", _obj({}))
def t_tabs(a):
    return [f'{t["id"]}{" *" if t.get("active") else ""}  {t["title"][:60]}  {t["url"][:100]}{"  [group: " + t["groupTitle"] + "]" if t.get("groupTitle") else ""}'
            for t in bridge().list_tabs()] or ["(no tabs)"]


@tool("new_tab", "Open a new tab (waits for it to load) and return its tab id. Use this to start a task without disturbing the user's tabs.",
      _obj({"url": {"type": "string"}, "active": {"type": "boolean", "description": "Focus it (default true)."}}, ["url"]))
def t_new_tab(a):
    return bridge().new_tab(a["url"], active=a.get("active", True))


@tool("group_tab", "Move an existing tab into the 'Hermes' tab group so the user can see it is agent-controlled. (new_tab already does this.)",
      _obj({"tab_id": TAB, "title": {"type": "string", "description": "Group name (default Hermes)."}}, ["tab_id"]))
def t_group(a):
    return bridge().group_tab(a["tab_id"], a.get("title") or "")


@tool("close_group", "Close every tab in the 'Hermes' group: one-call cleanup of everything the agent opened.",
      _obj({"title": {"type": "string", "description": "Group name (default Hermes)."}}))
def t_close_group(a):
    return bridge().close_group(a.get("title") or "")


@tool("close_tab", "Close a tab.", _obj({"tab_id": TAB}, ["tab_id"]))
def t_close_tab(a):
    return bridge().close_tab(a["tab_id"])


@tool("activate_tab", "Bring a tab (and its window) to the front.", _obj({"tab_id": TAB}, ["tab_id"]))
def t_activate(a):
    return bridge().activate_tab(a["tab_id"])


@tool("navigate", "Navigate a tab to an http(s)/file URL and wait for it to load. Invalidates refs: snapshot again afterwards.",
      _obj({"tab_id": TAB, "url": {"type": "string"}}, ["tab_id", "url"]))
def t_navigate(a):
    return bridge().navigate(a["tab_id"], a["url"])


@tool("snapshot", "START HERE. Lists the page's interactive elements (buttons, links, inputs, ...) with role, accessible name, state and a `ref`, "
      "including inside iframes and shadow DOM. Act on elements with their ref via click/type/select_option/etc. Refs are invalidated by navigation.",
      _obj({"tab_id": TAB, "viewport_only": {"type": "boolean", "description": "Only elements currently on screen."},
            "max": {"type": "integer", "description": "Max elements (default 300)."},
            "query": {"type": "string", "description": "Only elements whose role/name/value/href contains this (case-insensitive). Cheap way to find 'the checkout button' on a big page."},
            "roles": {"type": "array", "items": {"type": "string"}, "description": "Only these roles, e.g. [\"button\", \"textbox\"]."},
            "source": {"type": "string", "enum": ["dom", "ax"], "description": "dom (default, fast, sees iframes incl. cross-origin and bare clickable divs) or ax: Chrome's accessibility tree — exact computed roles/names when precision matters (elements mode, no cross-origin iframes)."},
            "mode": {"type": "string", "enum": ["elements", "tree"], "description": "elements (default): flat list of interactive elements. tree: the whole page outline (landmarks, headings, paragraphs, controls) — use it to read a page's content/structure or to reference non-interactive text; text blocks get refs too."}}, ["tab_id"]))
def t_snapshot(a):
    tree = a.get("mode") == "tree"
    snap = bridge().snapshot(a["tab_id"], viewport_only=a.get("viewport_only", False), max_elements=a.get("max", 800 if tree else 300),
                             query=a.get("query") or "", roles=a.get("roles"), mode="tree" if tree else "elements", source=a.get("source", "dom"))
    text = format_tree(snap) if tree else format_snapshot(snap)
    if "matched" in snap:
        text += f'\n({snap["matched"]} of {snap["total"]} elements match the filter; refs keep their numbers)'
    return text


@tool("click", "Click an element by ref (best), CSS selector, visible text, or x/y viewport coordinates. Real (trusted) mouse events; supports right-click and double/triple-click. "
      "If the click opens a new tab or popup, the result lists it under openedTabs (use that tab_id next).",
      _obj({"tab_id": TAB, "ref": REF, "selector": SEL, "text": {"type": "string", "description": "Click the first visible link/button containing this text."},
            "x": {"type": "number"}, "y": {"type": "number"}, "frame_id": FRAME, "settle": SETTLE,
            "button": {"type": "string", "enum": ["left", "right", "middle"], "description": "right opens context menus."},
            "click_count": {"type": "integer", "description": "2 = double-click (edit-in-place, open), 3 = triple-click (select a line/paragraph)."},
            "force": {"type": "boolean", "description": "Skip the pre-click checks (visible, enabled, still, not covered). By default a click that would land on something else (cookie banner, modal) fails and says what is on top."}}, ["tab_id"]))
def t_click(a):
    b, t, st = bridge(), a["tab_id"], a.get("settle")
    btn, cnt, fc = a.get("button", "left"), a.get("click_count", 1), a.get("force", False)
    if a.get("ref") or a.get("selector"):
        return b.click(a.get("selector") or "", t, frame_id=a.get("frame_id") or "", ref=a.get("ref") or "", settle=st, button=btn, count=cnt, force=fc)
    if a.get("text"):
        return b.click_by_text(a["text"], t, settle=st, button=btn, count=cnt, force=fc)
    if a.get("x") is not None and a.get("y") is not None:
        return b.click_at_xy(a["x"], a["y"], t, settle=st, button=btn, count=cnt)
    raise BridgeError("click needs ref, selector, text, or x and y")


@tool("type", "Type text into an input/textarea/contenteditable (clears it first unless clear=false). submit=true presses Enter afterwards.",
      _obj({"tab_id": TAB, "text": {"type": "string"}, "ref": REF, "selector": SEL, "clear": {"type": "boolean"},
            "submit": {"type": "boolean", "description": "Press Enter after typing."},
            "fast": {"type": "boolean", "description": "Insert the whole string at once instead of key by key."}, "frame_id": FRAME}, ["tab_id", "text"]))
def t_type(a):
    b, t = bridge(), a["tab_id"]
    r = b.type(a.get("selector") or "", a["text"], t, clear=a.get("clear", True), insert=a.get("fast", False),
               frame_id=a.get("frame_id") or "", ref=a.get("ref") or "")
    if a.get("submit"):
        b.press_key("Enter", t)
    return r


@tool("press_key", "Press a key: Enter, Tab, Escape, Backspace, Delete, Space, ArrowUp/Down/Left/Right, Home, End, PageUp, PageDown, or one character. "
      "Modifiers: Alt, Control, Meta, Shift (e.g. key=a modifiers=[Meta] selects all on macOS).",
      _obj({"tab_id": TAB, "key": {"type": "string"}, "modifiers": {"type": "array", "items": {"type": "string"}}, "times": {"type": "integer"}, "settle": SETTLE}, ["tab_id", "key"]))
def t_press_key(a):
    return bridge().press_key(a["key"], a["tab_id"], modifiers=a.get("modifiers"), times=a.get("times", 1), settle=a.get("settle"))


@tool("select_option", "Choose an option in a <select> by label, value or index.",
      _obj({"tab_id": TAB, "ref": REF, "selector": SEL, "label": {"type": "string"}, "value": {"type": "string"}, "index": {"type": "integer"}, "frame_id": FRAME}, ["tab_id"]))
def t_select(a):
    return bridge().select_option(a["tab_id"], selector=a.get("selector") or "", ref=a.get("ref") or "", value=a.get("value"),
                                  label=a.get("label"), index=a.get("index"), frame_id=a.get("frame_id") or "")


@tool("upload_file", "Attach local files (absolute paths) to an <input type=file>.",
      _obj({"tab_id": TAB, "files": {"type": "array", "items": {"type": "string"}}, "ref": REF, "selector": SEL, "frame_id": FRAME}, ["tab_id", "files"]))
def t_upload(a):
    return bridge().upload_file(a["tab_id"], a["files"], selector=a.get("selector") or "", ref=a.get("ref") or "", frame_id=a.get("frame_id") or "")


@tool("scroll", "Scroll the page by dy/dx pixels, to top/bottom, or bring an element (ref/selector) into view. To scroll INSIDE a scrollable pane "
      "(chat list, modal, table body, sidebar) use within_ref/within (scrolls that element's content; reports atBottom) or at_x/at_y (turns the mouse wheel there).",
      _obj({"tab_id": TAB, "dy": {"type": "number"}, "dx": {"type": "number"}, "to": {"type": "string", "enum": ["top", "bottom"]}, "ref": REF, "selector": SEL, "frame_id": FRAME,
            "within_ref": {"type": "string", "description": "Ref of the scrollable element to scroll inside."}, "within": {"type": "string", "description": "CSS selector of the scrollable element."},
            "at_x": {"type": "number"}, "at_y": {"type": "number"}}, ["tab_id"]))
def t_scroll(a):
    at = (a["at_x"], a["at_y"]) if a.get("at_x") is not None and a.get("at_y") is not None else None
    return bridge().scroll(a["tab_id"], dy=a.get("dy", 0), dx=a.get("dx", 0), selector=a.get("selector") or "", to=a.get("to") or "",
                           frame_id=a.get("frame_id") or "", ref=a.get("ref") or "", within=a.get("within") or "", within_ref=a.get("within_ref") or "", at=at)


@tool("hover", "Move the mouse over an element (ref/selector) or point (x, y) to trigger hover menus/tooltips.",
      _obj({"tab_id": TAB, "ref": REF, "selector": SEL, "x": {"type": "number"}, "y": {"type": "number"}, "frame_id": FRAME}, ["tab_id"]))
def t_hover(a):
    return bridge().hover(a["tab_id"], selector=a.get("selector") or "", x=a.get("x"), y=a.get("y"), frame_id=a.get("frame_id") or "", ref=a.get("ref") or "")


@tool("drag", "Drag from one element/point to another. Does real native HTML5 drag-and-drop for draggable sources (kanban cards, reorderable lists, images), "
      "and a press/move/release mouse drag otherwise (sliders, mouse-driven sortables). The result says which mode ran.",
      _obj({"tab_id": TAB, "from_ref": {"type": "string"}, "to_ref": {"type": "string"}, "from_selector": {"type": "string"}, "to_selector": {"type": "string"},
            "from_x": {"type": "number"}, "from_y": {"type": "number"}, "to_x": {"type": "number"}, "to_y": {"type": "number"},
            "html5": {"type": "boolean", "description": "Force native HTML5 drag-and-drop (true) or a plain mouse drag (false). Default: native when the source is draggable, else mouse."}}, ["tab_id"]))
def t_drag(a):
    fx = (a["from_x"], a["from_y"]) if a.get("from_x") is not None else None
    tx = (a["to_x"], a["to_y"]) if a.get("to_x") is not None else None
    return bridge().drag(a["tab_id"], from_selector=a.get("from_selector") or "", to_selector=a.get("to_selector") or "",
                         from_ref=a.get("from_ref") or "", to_ref=a.get("to_ref") or "", from_xy=fx, to_xy=tx, html5=a.get("html5"))


@tool("get_text", "Visible text of the page (works on PDF tabs too: the file is downloaded with your cookies and read). mode=article returns only the main content (no nav, footers, sidebars), which is far fewer tokens for reading an article/doc. "
      "Prefer `snapshot` for finding things to act on.",
      _obj({"tab_id": TAB, "frame_id": FRAME, "mode": {"type": "string", "enum": ["full", "article"], "description": "full (default) or article."}}, ["tab_id"]))
def t_get_text(a):
    return bridge().get_text(a["tab_id"], frame_id=a.get("frame_id") or "", mode="article" if a.get("mode") == "article" else "")


@tool("screenshot", "Screenshot of a tab (default: JPEG scaled to max_width 1280 to keep it cheap). Use `region` + `zoom` to read small text, `ref`/`selector` for one element, "
      "full_page for the whole page. The reply also says how image pixels map to viewport coordinates for click x/y.",
      _obj({"tab_id": TAB, "full_page": {"type": "boolean"}, "format": {"type": "string", "enum": ["jpeg", "png"]},
            "max_width": {"type": "integer", "description": "Downscale to at most this many pixels wide (default 1280)."},
            "zoom": {"type": "number", "description": "Magnify (e.g. 2) — mostly with `region`."},
            "region": {"type": "object", "description": "Viewport CSS-pixel rectangle {x, y, width, height}.",
                       "properties": {"x": {"type": "number"}, "y": {"type": "number"}, "width": {"type": "number"}, "height": {"type": "number"}}},
            "ref": REF, "selector": SEL,
            "annotate": {"type": "boolean", "description": "Draw each on-screen element's ref (e12, ...) on it. Then say \"click e12\" instead of estimating coordinates; the refs work with click/type/etc. afterwards."}}, ["tab_id"]))
def t_screenshot(a):
    shot = bridge().screenshot_ex(a["tab_id"], full_page=a.get("full_page", False), format=a.get("format", "jpeg"),
                                  max_width=a.get("max_width", 1280), zoom=a.get("zoom"), region=a.get("region"),
                                  ref=a.get("ref") or "", selector=a.get("selector") or "", annotate=a.get("annotate", False))
    note = ""
    if shot.get("pxPerCss"):
        rg = shot.get("region", {})
        note = (f'Image {shot["width"]}x{shot["height"]}px covers {shot["cssWidth"]:.0f}x{shot["cssHeight"]:.0f} CSS px; '
                f'to click image point (px, py) use x = {rg.get("x", 0):.0f} + px/{shot["pxPerCss"]:.3f}, y = {rg.get("y", 0):.0f} + py/{shot["pxPerCss"]:.3f}.')
    if shot.get("annotated"):
        note += f' Labelled elements (use these refs): {", ".join(shot["annotated"])}.'
    return {"__image__": shot["data"], "__mime__": shot["mimeType"], "__note__": note.strip()}


@tool("evaluate", "Run JavaScript in the page (awaits promises) and return the JSON-serializable result.",
      _obj({"tab_id": TAB, "expression": {"type": "string"}, "frame_id": FRAME, "timeout_ms": TIMEOUT}, ["tab_id", "expression"]))
def t_evaluate(a):
    return bridge().evaluate(a["expression"], a["tab_id"], timeout_ms=a.get("timeout_ms", 10_000), frame_id=a.get("frame_id") or "")


@tool("wait", "Wait for something: a selector to appear, text to appear, the URL to match, or the network to go idle. Give exactly one of "
      "selector / text / url / pattern / idle=true.",
      _obj({"tab_id": TAB, "selector": SEL, "text": {"type": "string"}, "url": {"type": "string", "description": "Substring of the URL."},
            "pattern": {"type": "string", "description": "Regex for the URL."}, "idle": {"type": "boolean"}, "timeout_ms": TIMEOUT}, ["tab_id"]))
def t_wait(a):
    b, t, to = bridge(), a["tab_id"], a.get("timeout_ms", 10_000)
    if a.get("selector"):
        return {"found": b.wait_for(a["selector"], t, timeout_ms=to)}
    if a.get("text"):
        return {"found": b.wait_for_text(a["text"], t, timeout_ms=to)}
    if a.get("url") or a.get("pattern"):
        return b.wait_for_url(t, url=a.get("url") or "", pattern=a.get("pattern") or "", timeout_ms=to)
    if a.get("idle"):
        return {"idle": b.wait_for_idle(t, timeout_ms=to)}
    raise BridgeError("wait needs one of selector, text, url, pattern, idle")


@tool("handle_dialog", "Accept or dismiss an open JavaScript alert/confirm/prompt. While one is open every other command on the tab fails with 'dialog is open'.",
      _obj({"tab_id": TAB, "accept": {"type": "boolean"}, "text": {"type": "string", "description": "Text for a prompt()."}}, ["tab_id"]))
def t_dialog(a):
    return bridge().handle_dialog(a["tab_id"], accept=a.get("accept", True), text=a.get("text"))


@tool("frames", "List the page's frames (frameId, url, cross-origin). Only needed for the frame_id parameters; snapshot already covers iframes.",
      _obj({"tab_id": TAB}, ["tab_id"]))
def t_frames(a):
    return bridge().frame_tree(a["tab_id"])


@tool("console", "Console messages and uncaught exceptions from the page. Capture starts at the first call, so call once early, act, then call again.",
      _obj({"tab_id": TAB, "level": {"type": "string"}, "limit": {"type": "integer"}, "clear": {"type": "boolean"}}, ["tab_id"]))
def t_console(a):
    rows = bridge().console_log(a["tab_id"], level=a.get("level") or "", limit=a.get("limit", 100), clear=a.get("clear", False))
    return rows or "(no console messages captured yet — capture starts at the first call to this tool; do something on the page, then call it again)"


@tool("network", "Recent network requests (id, url, method, status, ms, failed). Capture starts at the first call. Use `network_body` with an id to read a response.",
      _obj({"tab_id": TAB, "filter": {"type": "string", "description": "URL substring."}, "failed_only": {"type": "boolean"}, "limit": {"type": "integer"},
            "headers": {"type": "boolean", "description": "Include request/response headers."}}, ["tab_id"]))
def t_network(a):
    rows = bridge().network_log(a["tab_id"], filter=a.get("filter") or "", failed_only=a.get("failed_only", False), limit=a.get("limit", 100), headers=a.get("headers", False))
    return rows or "(no matching requests captured yet — capture starts at the first call to this tool; do something on the page, then call it again)"



def _camel(k: str) -> str:
    head, *rest = k.split("_")
    return head + "".join(w.capitalize() for w in rest)


BATCH_ACTIONS = ["click", "click_by_text", "click_at_xy", "type", "press_key", "select_option", "form_fill", "upload_file", "scroll", "hover", "drag",
                 "navigate", "go_back", "go_forward", "reload", "new_tab", "wait_for", "wait_for_text", "wait_for_url", "wait_for_idle", "get_text", "snapshot",
                 "evaluate", "screenshot", "handle_dialog", "drop_files", "choose_file", "emulate"]


def _brief(v: Any, n: int = 110) -> str:
    t = json.dumps(v, ensure_ascii=False, default=str)
    return t if len(t) <= n else t[:n] + "…"


@tool("batch", "Run several actions in ONE call (much faster than separate calls). Each step is {action, ...params} using the same params as the matching tool "
      "(tab_id is inherited from the batch; use tab_id=\"$tab\" to mean the tab a previous new_tab step opened). Stops at the first error unless stop_on_error=false. "
      "Good for known sequences (fill a form, click through a wizard); take a `snapshot` first to get refs. Actions: " + ", ".join(BATCH_ACTIONS) + ".",
      _obj({"tab_id": TAB, "steps": {"type": "array", "items": {"type": "object", "properties": {"action": {"type": "string", "enum": BATCH_ACTIONS}}, "required": ["action"]}},
            "stop_on_error": {"type": "boolean"}}, ["steps"]))
def t_batch(a):
    steps = [_batch_step(st) for st in a["steps"]]
    r = bridge().batch(steps, tab_id=a.get("tab_id"), stop_on_error=a.get("stop_on_error", True))
    return _format_batch(r, len(steps))


def _batch_step(st: dict) -> dict:
    st = dict(st)
    action = st.pop("action", None)
    if action not in BATCH_ACTIONS:
        raise BridgeError(f"unknown batch action {action!r}; allowed: {', '.join(BATCH_ACTIONS)}")
    return {"cmd": action, "args": {_camel(k): v for k, v in st.items()}}


def _format_batch(r: dict, nsteps: int) -> str:
    lines = []
    for i, res in enumerate(r["results"], 1):
        if not res["ok"]:
            lines.append(f'{i}. {res["cmd"]}: ERROR {res["error"]}')
        elif res["cmd"] == "snapshot":
            lines.append(f'{i}. snapshot:\n{format_snapshot(res["result"])}')
        elif res["cmd"] == "get_text":
            txt = res["result"].get("text", "")
            lines.append(f'{i}. get_text: {len(txt)} chars\n{txt[:2000]}')
        elif res["cmd"] == "screenshot":
            lines.append(f'{i}. screenshot: {res["result"].get("width")}x{res["result"].get("height")} (use the screenshot tool to view images)')
        else:
            lines.append(f'{i}. {res["cmd"]}: ok {_brief(res["result"])}')
    lines.append(f'{r["completed"]} of {nsteps} steps completed, {r["failed"]} failed' + (f', stopped at step {r["stoppedAt"] + 1}' if "stoppedAt" in r else ""))
    return "\n".join(lines)


@tool("form_fill", "Fill several form controls in one call. fields maps a ref (or CSS selector) to a value: text → string; select → option value or visible label; "
      "checkbox/radio → true/false. Faster and more reliable than typing into each field.",
      _obj({"tab_id": TAB, "fields": {"type": "object", "description": "{\"e3\": \"Ada\", \"e4\": true, \"e5\": \"Canada\"}"},
            "continue_on_error": {"type": "boolean"}, "settle": SETTLE}, ["tab_id", "fields"]))
def t_form_fill(a):
    r = bridge().form_fill(a["tab_id"], a["fields"], continue_on_error=a.get("continue_on_error", False), settle=a.get("settle"))
    lines = [f'{f["target"]}: ' + ("ok" + (f' → {f["value"]}' if "value" in f else f' (checked={f["checked"]})' if "checked" in f else "") if f["ok"]
                                   else f'ERROR {f["error"]}' + (f' (options: {", ".join(f["options"][:10])})' if f.get("options") else "")) for f in r["fields"]]
    lines.append(f'{r["filled"]} filled, {r["failed"]} failed')
    return "\n".join(lines)


@tool("resize_window", "Resize or move the browser window containing a tab, or maximize/minimize/fullscreen it.",
      _obj({"tab_id": TAB, "width": {"type": "integer"}, "height": {"type": "integer"}, "left": {"type": "integer"}, "top": {"type": "integer"},
            "state": {"type": "string", "enum": ["normal", "minimized", "maximized", "fullscreen"]}}, ["tab_id"]))
def t_resize(a):
    return bridge().resize_window(a["tab_id"], width=a.get("width"), height=a.get("height"), left=a.get("left"), top=a.get("top"), state=a.get("state") or "")


@tool("list_downloads", "Recent downloads (newest first) with state and local file path.", _obj({"limit": {"type": "integer"}, "state": {"type": "string", "enum": ["in_progress", "interrupted", "complete"]}}))
def t_list_downloads(a):
    return bridge().list_downloads(limit=a.get("limit", 20), state=a.get("state") or "")


@tool("wait_for_download", "After clicking something that downloads a file, wait for it to finish and get its path. Considers downloads that started in the last 10 s, so call it right after the click.",
      _obj({"timeout_ms": TIMEOUT, "url_contains": {"type": "string", "description": "Only a download whose URL or filename contains this."}}))
def t_wait_download(a):
    return bridge().wait_for_download(timeout_ms=a.get("timeout_ms", 30_000), url_contains=a.get("url_contains") or "")


@tool("list_browsers", "Chrome profiles connected to the relay (id, label, version). Only needed when the user runs more than one profile.", _obj({}))
def t_list_browsers(a):
    return [f'{b["id"][:8]}  {b["label"]}{"  (selected)" if b.get("default") else ""}  {b.get("version") or ""}' for b in bridge().list_browsers()] or ["(none connected)"]


@tool("select_browser", "Choose which Chrome profile later calls go to (by label, id, or unique prefix). Required when several profiles are connected; pass nothing to clear.",
      _obj({"browser": {"type": "string"}}))
def t_select_browser(a):
    return bridge().select_browser(a.get("browser") or None)


@tool("record_start", "Start recording: a downscaled screenshot is saved after every page-changing action, to review later. Typed text is stored only as a character count.",
      _obj({"directory": {"type": "string"}, "tab_id": TAB}))
def t_record_start(a):
    return {"recording_to": bridge().start_recording(a.get("directory"), tab_id=a.get("tab_id"))}


@tool("record_stop", "Stop recording and write trail.html (open it in a browser to review the steps); gif=true also builds trail.gif when Pillow is installed.",
      _obj({"gif": {"type": "boolean"}}))
def t_record_stop(a):
    return bridge().stop_recording(gif=a.get("gif", False))



@tool("drop_files", "Drop local files (absolute paths) onto a dropzone — an element that listens for `drop` and has no file input to use upload_file on.",
      _obj({"tab_id": TAB, "files": {"type": "array", "items": {"type": "string"}}, "ref": REF, "selector": SEL, "at_x": {"type": "number"}, "at_y": {"type": "number"}, "frame_id": FRAME}, ["tab_id", "files"]))
def t_drop_files(a):
    at = (a["at_x"], a["at_y"]) if a.get("at_x") is not None and a.get("at_y") is not None else None
    return bridge().drop_files(a["tab_id"], a["files"], selector=a.get("selector") or "", ref=a.get("ref") or "", at=at, frame_id=a.get("frame_id") or "")


@tool("choose_file", "For a button that opens the browser's file picker (no <input type=file> to target): clicks it, intercepts the picker, and answers it with the given files (absolute paths).",
      _obj({"tab_id": TAB, "files": {"type": "array", "items": {"type": "string"}}, "ref": REF, "selector": SEL, "timeout_ms": TIMEOUT, "force": {"type": "boolean"}}, ["tab_id", "files"]))
def t_choose_file(a):
    return bridge().choose_file(a["tab_id"], a["files"], selector=a.get("selector") or "", ref=a.get("ref") or "", timeout_ms=a.get("timeout_ms", 5000), force=a.get("force", False))


@tool("network_body", "Read the body of a captured response (use an `id` from `network`). Large bodies are truncated (max_chars).",
      _obj({"tab_id": TAB, "id": {"type": "string"}, "max_chars": {"type": "integer"}}, ["tab_id", "id"]))
def t_network_body(a):
    r = bridge().network_body(a["tab_id"], a["id"], max_chars=a.get("max_chars", 100_000))
    return r["body"] + (f'\n… [truncated, {r["size"] - len(r["body"])} more characters]' if r["truncated"] else "") + ("\n(base64)" if r["base64Encoded"] else "")


@tool("export_har", "Save the captured network traffic as a HAR file (opens in DevTools / any HAR viewer) and return its path (under ~/.hermes/har, or $HERMES_BRIDGE_HAR_DIR).",
      _obj({"tab_id": TAB}, ["tab_id"]))
def t_export_har(a):
    import time as _t
    d = Path(os.environ.get("HERMES_BRIDGE_HAR_DIR") or "~/.hermes/har").expanduser()
    r = bridge().export_har(a["tab_id"], path=str(d / f"capture-{_t.strftime('%Y%m%d-%H%M%S')}.har"))
    return {"path": r["path"], "entries": r["entries"]}


@tool("mock_response", "Answer matching requests from the page with a canned response (test error states, fake data, silence a tracker). url_pattern is a substring or a glob with *. "
      "json sends JSON; times=N expires the rule after N uses. Undo with clear_network_rules.",
      _obj({"tab_id": TAB, "url_pattern": {"type": "string"}, "status": {"type": "integer"}, "body": {"type": "string"}, "json": {"description": "Any JSON value to send as the body."},
            "content_type": {"type": "string"}, "headers": {"type": "object"}, "method": {"type": "string"}, "times": {"type": "integer"}}, ["tab_id", "url_pattern"]))
def t_mock(a):
    return bridge().mock_response(a["tab_id"], a["url_pattern"], body=a.get("body", ""), status=a.get("status", 200), json=a.get("json"),
                                  content_type=a.get("content_type") or "", headers=a.get("headers"), method=a.get("method") or "", times=a.get("times", 0))


@tool("block_requests", "Block requests whose URL matches any pattern (substring or glob, e.g. *analytics*, *.png). They appear as failed in `network`.",
      _obj({"tab_id": TAB, "urls": {"type": "array", "items": {"type": "string"}}}, ["tab_id", "urls"]))
def t_block(a):
    return bridge().block_requests(a["tab_id"], a["urls"])


@tool("network_rules", "List the mock and block rules active on a tab.", _obj({"tab_id": TAB}, ["tab_id"]))
def t_net_rules(a):
    return bridge().network_rules(a["tab_id"])


@tool("clear_network_rules", "Remove all mock and block rules from a tab.", _obj({"tab_id": TAB}, ["tab_id"]))
def t_clear_rules(a):
    return bridge().clear_network_rules(a["tab_id"])


@tool("emulate", "Make a tab behave like another device, place or connection: device (iphone-14, pixel-7, ipad, desktop-1080p, laptop) or width/height; geolocation; timezone; locale; "
      "color_scheme (dark/light); cpu_throttle (4 = 4x slower); offline / latency_ms / download_kbps / upload_kbps. Lasts until clear_emulation. Reload the page to see layout changes take effect on some sites.",
      _obj({"tab_id": TAB, "device": {"type": "string"}, "width": {"type": "integer"}, "height": {"type": "integer"}, "device_scale_factor": {"type": "number"}, "mobile": {"type": "boolean"},
            "user_agent": {"type": "string"}, "touch": {"type": "boolean"},
            "geolocation": {"type": "object", "properties": {"latitude": {"type": "number"}, "longitude": {"type": "number"}, "accuracy": {"type": "number"}}},
            "timezone": {"type": "string"}, "locale": {"type": "string"}, "color_scheme": {"type": "string", "enum": ["dark", "light"]}, "reduced_motion": {"type": "boolean"},
            "cpu_throttle": {"type": "number"}, "offline": {"type": "boolean"}, "latency_ms": {"type": "integer"}, "download_kbps": {"type": "integer"}, "upload_kbps": {"type": "integer"}}, ["tab_id"]))
def t_emulate(a):
    tab = a.pop("tab_id")
    return bridge().emulate(tab, **{k: v for k, v in a.items() if k in ("device", "width", "height", "device_scale_factor", "mobile", "user_agent", "touch", "geolocation", "timezone",
                                                                         "locale", "color_scheme", "reduced_motion", "cpu_throttle", "offline", "latency_ms", "download_kbps", "upload_kbps")})


@tool("clear_emulation", "Undo everything `emulate` did on a tab.", _obj({"tab_id": TAB}, ["tab_id"]))
def t_clear_emulation(a):
    return bridge().clear_emulation(a["tab_id"])


@tool("run_js", "Run a JavaScript function body in the page and `return` a value. Unlike `evaluate`, a `state` object persists between calls "
      "(even across navigations), so you can scrape in steps; also in scope: args, $(sel), $$(sel), text(sel), sleep(ms), waitFor(selOrFn, ms), "
      "fetchJson(url), fetchText(url), log(...). Same-origin fetches carry the user's login. Errors come back with the stack and anything logged.",
      _obj({"tab_id": TAB, "code": {"type": "string", "description": "Body of an async function. Use `return`."}, "args": {"type": "object"},
            "frame_id": FRAME, "timeout_ms": TIMEOUT, "reset": {"type": "boolean", "description": "Clear `state` first."}}, ["tab_id", "code"]))
def t_run_js(a):
    r = bridge().run_js(a["code"], a["tab_id"], args=a.get("args"), frame_id=a.get("frame_id") or "", timeout_ms=a.get("timeout_ms", 30_000), reset=a.get("reset", False))
    return {k: v for k, v in r.items() if v not in ([], None) or k == "result"}


@tool("search_tabs", "Find the open tab you want by words in its title/URL; content=true also searches what is on each page (no tabs touched).",
      _obj({"query": {"type": "string"}, "content": {"type": "boolean"}, "limit": {"type": "integer"}}, ["query"]))
def t_search_tabs(a):
    r = bridge().search_tabs(a["query"], content=a.get("content", False), limit=a.get("limit", 20))
    lines = [f'{t["id"]}{"*" if t["active"] else ""} [{t["matched"]}] {t["title"][:70]} — {t["url"][:110]}' + (f'\n    …{t["snippet"]}…' if t.get("snippet") else "") for t in r["tabs"]]
    tail = f' (searched page text of {r["searchedContent"]} tab(s), skipped {r["skipped"]})' if "searchedContent" in r else ""
    return "\n".join(lines) + tail if lines else "no matching tabs" + tail


@tool("history_search", "Search the browser's history (title/URL words; empty query = most recent). Needs the one-time popup opt-in.",
      _obj({"query": {"type": "string"}, "days": {"type": "integer", "description": "How far back (default 30; 0 = all)."}, "limit": {"type": "integer"}}))
def t_history(a):
    items = bridge().history_search(a.get("query", ""), days=a.get("days", 30), limit=a.get("limit", 25))["items"]
    return [f'{i["lastVisit"][:16]}  {i["title"][:70]} — {i["url"][:120]}' for i in items] or ["(no matches)"]


@tool("bookmark_search", "Search bookmarks (empty query = most recent). Needs the one-time popup opt-in.",
      _obj({"query": {"type": "string"}, "limit": {"type": "integer"}}))
def t_bookmarks(a):
    items = bridge().bookmark_search(a.get("query", ""), limit=a.get("limit", 25))["items"]
    return [f'{i["title"][:70]} — {i["url"][:120]}' + (f' [{i["folder"]}]' if i["folder"] else "") for i in items] or ["(no matches)"]


@tool("site_list", "Site adapters: one-call commands that run in a tab of the site with the user's login (e.g. hackernews/top, github/repo, wikipedia/summary, "
      "npm/package, pypi/package, web/links, web/tables, web/meta, plus any saved with site_save). Arguments marked * are required.", _obj({}))
def t_site_list(a):
    out = []
    for s in bridge().list_sites():
        needs = ", ".join(k + ("" if (isinstance(v, dict) and "default" in v) else "*") for k, v in s["args"].items())
        out.append(f'{s["name"]}({needs}) — {s["description"]}' + ("" if s["open"] else " [runs on the tab you pass]"))
    return out


@tool("site_run", "Run a site adapter and get structured data back. Opens a background tab of the site if needed (closed afterwards). "
      "Adapters marked `[runs on the tab you pass]` (web/*) need tab_id.",
      _obj({"name": {"type": "string", "description": "e.g. github/repo"}, "args": {"type": "object"}, "tab_id": TAB, "keep_tab": {"type": "boolean"}, "timeout_ms": TIMEOUT}, ["name"]))
def t_site_run(a):
    r = bridge().run_site(a["name"], a.get("args"), tab_id=a.get("tab_id"), keep_tab=a.get("keep_tab", False), timeout_ms=a.get("timeout_ms", 30_000))
    return {"result": r["result"], **({"logs": r["logs"]} if r["logs"] else {})}


@tool("site_save", "Save your own adapter for a site you keep needing. `code` is a run_js function body that reads `args` and returns data; "
      "test it first with run_js. `open` is the page it must run on (so fetches carry the login). Saved under ~/.hermes/sites.",
      _obj({"name": {"type": "string", "description": "<site>/<command>, lowercase, e.g. linear/my-issues"}, "code": {"type": "string"}, "description": {"type": "string"},
            "open": {"type": "string", "description": "https URL to run on; omit for 'current tab' adapters."},
            "args": {"type": "object", "description": 'Declared arguments: {"q": {"required": true, "description": "..."}, "n": {"default": 10}}'}}, ["name", "code"]))
def t_site_save(a):
    return {"saved": bridge().save_site(a["name"], a["code"], a.get("description", ""), a.get("open"), a.get("args"))}


@tool("site_delete", "Delete one of your saved adapters (bundled ones can't be deleted).", _obj({"name": {"type": "string"}}, ["name"]))
def t_site_delete(a):
    return {"deleted": bridge().delete_site(a["name"])}


@tool("go_back", "Browser Back in a tab (waits for the page). Errors if there is no history.", _obj({"tab_id": TAB}, ["tab_id"]))
def t_back(a):
    return bridge().go_back(a["tab_id"])


@tool("go_forward", "Browser Forward in a tab.", _obj({"tab_id": TAB}, ["tab_id"]))
def t_forward(a):
    return bridge().go_forward(a["tab_id"])


@tool("reload", "Reload a tab (hard=true bypasses the cache).", _obj({"tab_id": TAB, "hard": {"type": "boolean"}}, ["tab_id"]))
def t_reload(a):
    return bridge().reload(a["tab_id"], hard=a.get("hard", False))


@tool("events", "What happened since a previous call: tabs/popups opened, dialogs shown, downloads started/finished, navigations. Pass last_seq from the previous reply as `since`.",
      _obj({"since": {"type": "integer"}, "tab_id": TAB, "types": {"type": "array", "items": {"type": "string"}}}))
def t_events(a):
    r = bridge().get_events(since=a.get("since", 0), tab_id=a.get("tab_id"), types=a.get("types"))
    lines = [f'#{e["seq"]} {e["type"]}' + "".join(f' {k}={json.dumps(v)}' for k, v in e.items() if k not in ("seq", "type", "at")) for e in r["events"]]
    return "\n".join(lines + [f'last_seq={r["lastSeq"]}'])


@tool("read_pdf", "Read a PDF's text. source = a PDF URL, or the tab_id of a tab showing one. Downloaded with the browser's cookies (so signed-in PDFs work). "
      "Scanned/image-only PDFs have no text to extract.", _obj({"url": {"type": "string"}, "tab_id": TAB}))
def t_read_pdf(a):
    if a.get("url"):
        return bridge().read_pdf(a["url"])
    if a.get("tab_id") is not None:
        return bridge().read_pdf(a["tab_id"])
    raise BridgeError("read_pdf needs url or tab_id")


@tool("print_to_pdf", "Render a tab to a PDF file with Chrome's print engine and return its path (saved under ~/.hermes/pdfs, or $HERMES_BRIDGE_PDF_DIR).",
      _obj({"tab_id": TAB, "landscape": {"type": "boolean"}}, ["tab_id"]))
def t_print_pdf(a):
    import time as _t
    d = Path(os.environ.get("HERMES_BRIDGE_PDF_DIR") or "~/.hermes/pdfs").expanduser()
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"page-{_t.strftime('%Y%m%d-%H%M%S')}.pdf"
    data = bridge().print_to_pdf(a["tab_id"], landscape=a.get("landscape", False))
    path.write_bytes(data)
    return {"path": str(path), "bytes": len(data)}


@tool("workflow_save", "Save a reusable named sequence of actions (like `batch` steps, same action vocabulary). Strings may contain {{param}} placeholders; "
      "params maps each name to its default value (null = required).",
      _obj({"name": {"type": "string"}, "steps": {"type": "array", "items": {"type": "object"}}, "description": {"type": "string"},
            "params": {"type": "object", "description": "{\"email\": null, \"plan\": \"pro\"}"}}, ["name", "steps"]))
def t_wf_save(a):
    steps = [_batch_step(st) for st in a["steps"]]
    return {"saved": bridge().save_workflow(a["name"], steps, a.get("description", ""), a.get("params") or {})}


@tool("workflow_run", "Run a saved workflow in one call, filling its {{params}}. Use workflow_list to see what exists.",
      _obj({"name": {"type": "string"}, "tab_id": TAB, "params": {"type": "object"}, "stop_on_error": {"type": "boolean"}}, ["name"]))
def t_wf_run(a):
    r = bridge().run_workflow(a["name"], tab_id=a.get("tab_id"), params=a.get("params") or {}, stop_on_error=a.get("stop_on_error", True))
    total = next((w["steps"] for w in bridge().list_workflows() if w["name"] == a["name"]), r["completed"])
    return _format_batch(r, total)


@tool("workflow_list", "Saved workflows: name, description, parameters, step count.", _obj({}))
def t_wf_list(a):
    return [f'{w["name"]} ({w["steps"]} steps) {json.dumps(w["params"]) if w["params"] else ""} {w["description"]}'.strip() for w in bridge().list_workflows()] or ["(none saved)"]


@tool("workflow_delete", "Delete a saved workflow.", _obj({"name": {"type": "string"}}, ["name"]))
def t_wf_delete(a):
    return {"deleted": bridge().delete_workflow(a["name"])}


@tool("doctor", "Diagnose the bridge itself: relay up, extension connected, versions match, permissions granted, a command round-trips. Use when tools fail mysteriously.", _obj({}))
def t_doctor(a):
    from relay import doctor
    lines: list = []
    ok = doctor.run(emit=lines.append)
    return "\n".join(lines + ["all good" if ok else "problems found (see ✗)"])


_BY_NAME = {t["name"]: t for t in TOOLS}


# ── JSON-RPC plumbing ─────────────────────────────────────────────

def _text(value: Any) -> dict:
    if isinstance(value, str):
        text = value
    elif isinstance(value, list) and all(isinstance(v, str) for v in value):
        text = "\n".join(value)
    else:
        text = json.dumps(value, indent=1, ensure_ascii=False)
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT] + f"\n… [truncated, {len(text) - MAX_TEXT} more characters]"
    return {"type": "text", "text": text}


def call_tool(name: str, args: dict) -> dict:
    t = _BY_NAME.get(name)
    if t is None:
        return {"content": [{"type": "text", "text": f"unknown tool {name!r}"}], "isError": True}
    try:
        result = t["fn"](args or {})
        if isinstance(result, dict) and "__image__" in result:
            content = [{"type": "image", "data": base64.b64encode(result["__image__"]).decode(), "mimeType": result.get("__mime__", "image/png")}]
            if result.get("__note__"):
                content.append({"type": "text", "text": result["__note__"]})
            return {"content": content}
        return {"content": [_text(result)]}
    except BridgeError as e:
        hint = " (is the relay running and the extension connected?)" if "extension" in str(e) or "relay" in str(e) else ""
        return {"content": [{"type": "text", "text": f"{e}{hint}"}], "isError": True}
    except KeyError as e:
        return {"content": [{"type": "text", "text": f"missing required argument {e}"}], "isError": True}
    except Exception as e:  # noqa: BLE001
        print(traceback.format_exc(), file=sys.stderr)
        return {"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}], "isError": True}


def handle(msg: dict) -> Optional[dict]:
    method, mid = msg.get("method"), msg.get("id")
    if method is None:  # a response to something we never asked; ignore
        return None
    if mid is None:  # notification
        return None
    try:
        if method == "initialize":
            wanted = (msg.get("params") or {}).get("protocolVersion")
            version = wanted if wanted in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
            result = {"protocolVersion": version, "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO,
                      "instructions": "Drive the user's Chrome. Call `snapshot` on a tab, then act on elements by ref."}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [{k: t[k] for k in ("name", "description", "inputSchema")} for t in TOOLS]}
        elif method == "tools/call":
            p = msg.get("params") or {}
            result = call_tool(p.get("name", ""), p.get("arguments") or {})
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    except Exception as e:  # noqa: BLE001
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}) + "\n")
            sys.stdout.flush()
            continue
        out = [handle(m) for m in msg] if isinstance(msg, list) else [handle(msg)]
        for o in out:
            if o is not None:
                sys.stdout.write(json.dumps(o) + "\n")
                sys.stdout.flush()


if __name__ == "__main__":
    main()
