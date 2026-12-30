# Hermes Chrome Bridge

A small, local Chrome extension + WebSocket relay that lets the Hermes
agent (or any other tool) drive your **own** Chrome browser — including
all your saved logins, cookies, and 1Password autofill. Think of it as
a much smaller "Claude in Chrome" you can install in one minute and
own end-to-end.

The architecture is two pieces:

```
┌──────────────────────┐         ┌────────────────────┐
│  Chrome (yours)      │         │  Hermes agent       │
│  ┌────────────────┐  │         │                    │
│  │ Extension SW   │  │  WS 1   │  ┌──────────────┐  │
│  │ background.js  │◄─┼─────────┼──┤ Bridge()     │  │
│  └───────▲────────┘  │ :9333   │  │  client.py   │  │
│          │ CDP       │         │  └──────────────┘  │
│  ┌───────┴────────┐  │         │                    │
│  │  your tabs     │  │         │  python3 …        │
│  │  + your logins │  │         │                    │
│  └────────────────┘  │         └────────────────────┘
└──────────────────────┘
```

The extension attaches to Chrome's DevTools Protocol to read and click
inside your real tabs. The relay is a tiny local WebSocket server
(binds `127.0.0.1:9333`, no remote) that forwards commands. Your
agent (or any tool) opens a WebSocket, sends `{cmd, args?}`, gets back
`{ok, result | error}`. The protocol is documented in
`relay/server.py`.

Everything stays on your machine. No external server, no telemetry,
no auth dance. The only network traffic is between the extension and
the relay on localhost.

---

## Install

1. **Install Python deps** (uses `websockets>=13`):
   ```bash
   cd /path/to/hermes-chrome-bridge
   python3 -m pip install --user -r requirements.txt
   ```
   Or install it as a package, which gives you the `hermes-bridge` command
   (`hermes-bridge relay | mcp | doctor`) and `hermes-bridge-mcp`:
   ```bash
   python3 -m pip install --user .            # + extras: ".[pdf]" (pypdf), ".[gif]" (Pillow)
   ```
   Everything also works straight from the checkout as `python3 -m relay <relay|mcp|doctor>`.

2. **Load the extension in Chrome:**
   - Open `chrome://extensions`
   - Toggle **Developer mode** (top right)
   - Click **Load unpacked** → select `/path/to/hermes-chrome-bridge/extension`
   - Pin the "Hermes Bridge" icon to the toolbar

3. **Start the relay** (leave it running in a terminal):
   ```bash
   python3 /path/to/hermes-chrome-bridge/relay/server.py
   ```
   You should see `listening on ws://127.0.0.1:9333`.

4. **Confirm the bridge is up:**
   - Click the Hermes Bridge icon in Chrome's toolbar
   - The dot should turn teal (connected)
   - The popup shows your open tabs

5. **Smoke test:**
   ```bash
   bash /path/to/hermes-chrome-bridge/scripts/smoke.sh
   ```
   Should print `{"pong": …, "extension_connected": …}` followed by
   the available command list, and exit with `smoke test OK`.

   After pulling an update, reload the extension at `chrome://extensions`
   (v0.2 needs Chrome 116+ and adds the `alarms` permission) and restart
   the relay.

## Use

The agent (or any tool) connects with `Bridge()`:

```python
from relay.client import Bridge, BridgeError

with Bridge() as b:
    if not b.wait_for_extension(timeout_ms=10_000):
        raise SystemExit("open the extension popup to attach the debugger")

    tabs = b.list_tabs()
    tab = next(t for t in tabs if "supabase" in t["url"])
    b.attach(tab["id"])
    print(b.get_title(tab_id=tab["id"]))
    b.navigate(tab_id=tab["id"], url="https://supabase.com/dashboard")
    b.wait_for(selector='input[type="email"]', tab_id=tab["id"])
    b.type(selector='input[type="email"]', text="me@example.com", tab_id=tab["id"])
    b.click(selector='button[type="submit"]', tab_id=tab["id"])
    print(b.get_text(tab_id=tab["id"])[:500])
```

Every method returns a parsed dict and raises `BridgeError` on failure.
Full command list: `b.list_commands()`.

## Command reference

| command | args | what it does |
|---|---|---|
| `list_tabs` | — | list open non-`chrome://` tabs (id, title, url) |
| `attach` | `tabId` | attach the debugger (one tab at a time is enough) |
| `detach` | `tabId` | release the debugger |
| `get_url` | `tabId` | get the tab's current URL + title |
| `get_text` | `tabId, mode?, frameId?` | visible text; `mode: "article"` returns just the main content (no nav/footer/sidebars) |
| `get_title` | `tabId` | get `document.title` |
| `evaluate` | `tabId, expression, timeoutMs?` | run JS, return the value (awaitPromise on) |
| `navigate` | `tabId, url, wait?, timeoutMs?` | `http(s)/file/about/data` only; waits for the load (default 15s, `wait:false` to skip); returns `loaded` |
| `click` | `tabId, selector\|ref, button?, clickCount?` | scrolls into view, then a trusted CDP mouse click at the element's centre; errors if missing/hidden. `button: "right"` opens context menus, `clickCount: 2` double-clicks, `3` triple-clicks (selects a line). If the click opened tabs/popups they come back as `openedTabs` |
| `drop_files` | `tabId, files, selector\|ref\|x,y` | drop local files onto a dropzone (an element listening for `drop` with no file input): real `File` objects reach the page |
| `choose_file` | `tabId, files, selector\|ref` | for a button that opens the native file picker (sites that create the input on click): clicks it, intercepts the picker, answers it |
| `run_js` | `tabId, code, args, reset, frameId, timeoutMs` | async function body with `args`, a persistent `state`, and helpers; returns `{result, logs}` |
| `search_tabs` | `query, content, limit` | open tabs by title/URL words; `content` also searches page text |
| `history_search` | `query, days, limit` | browser history (needs the popup opt-in) |
| `bookmark_search` | `query, limit` | bookmarks (needs the popup opt-in) |
| `network_body` / `export_har` | `tabId, id` / `tabId` | a captured response body by the `id` in `network_log`; the captured traffic as a HAR 1.2 file (headers, status, mime, sizes, failures) |
| `mock_response` / `block_requests` / `network_rules` / `clear_network_rules` | `tabId, urlPattern, status?, body?\|json?, times?` / `urls` | answer matching requests from the page with a canned response, or block them; rules persist across worker restarts and keep the tab attached |
| `emulate` / `clear_emulation` | `tabId, device?, width?, height?, geolocation?, timezone?, locale?, colorScheme?, cpuThrottle?, offline?, latencyMs?, downloadKbps?` | device presets (`iphone-14`, `pixel-7`, `ipad`, `desktop-1080p`, `laptop`), place, dark mode, CPU and network throttling |
| `reset_state` | — | forget the extension's in-memory state and reload it from storage, as after Chrome restarts the worker |
| `go_back` / `go_forward` / `reload` | `tabId, wait?, timeoutMs?, hard?` | browser history; a clear error when there is nothing to go back/forward to |
| `get_events` | `since?, tabId?, types?` | what happened between commands: `tab_opened`, `dialog`, `download_started/complete/interrupted`, `navigated`. Pass the last `lastSeq` as `since` |
| `print_to_pdf` | `tabId, landscape?, scale?` | render the page to a PDF with Chrome's print engine |
| `fetch_bytes` | `url, maxBytes?` | download a URL **with the browser's cookies** (what `read_pdf` uses) |
| `diagnose` | — | the extension's version, granted permissions, config, attached tabs (what `doctor` reads) |
| `click_by_text` | `tabId, text, exact?, tag?` | same, matched by visible text |
| `click_at_xy` / `type_at_xy` | `tabId, x, y, [text, insert?]` | viewport coordinates; works through iframes incl. cross-origin |
| `frame_tree` | `tabId` | flattened frames with a real `isCrossOrigin` flag; cross-origin iframes are included (`outOfProcess: true`) |
| `new_tab` / `close_tab` / `activate_tab` | `url?` / `tabId` | open (waits for load, returns `tabId`), close, focus |
| `press_key` | `tabId, key, modifiers?, times?` | Enter, Tab, Escape, Backspace, Delete, Space, arrows, Home/End, PageUp/Down or a character; modifiers Alt/Control/Meta/Shift |
| `scroll` | `tabId, dy?/dx?/to?/selector\|ref?, within\|withinRef?, x?,y?` | the page by pixels / `to: "top"/"bottom"` / an element into view; **inside a scrollable pane** with `within`/`withinRef` (scrolls that element's content, reports `atBottom`) or by turning the mouse wheel at `x,y` |
| `hover` | `tabId, selector` or `x, y` | real `mouseMoved` |
| `snapshot` | `tabId, frames?, viewportOnly?, max?` | **the way to find things**: interactive elements with `ref`, role, accessible name, state (disabled/checked/covered/…), viewport coordinates, plus headings. Covers iframes and open shadow DOM. Refs work in `click`, `type`, `hover`, `scroll`, `select_option`, `upload_file`, `drag` via `ref=`; navigation invalidates them |
| `select_option` | `tabId, selector\|ref, label\|value\|index` | choose an option, firing `input`/`change`; a miss lists the real options |
| `upload_file` | `tabId, selector\|ref, files` | set local files on an `<input type=file>` |
| `drag` | `tabId, from…, to…, steps?` | press / stepped move / release between elements or points (sliders, mouse-based drag libraries) |
| `handle_dialog` / `get_dialog` | `tabId, accept?, text?` | see **JavaScript dialogs** below |
| `wait_for_text` | `tabId, text, timeoutMs?` | page-side watcher |
| `wait_for_url` | `tabId, url\|pattern, timeoutMs?` | substring or regex; sees client-side route changes |
| `wait_for_idle` | `tabId, idleMs?, timeoutMs?` | no network requests in flight for `idleMs` (ignores requests open >10s: long-polls) |
| `console_log` / `network_log` | `tabId, level?/filter?, limit?, clear?` | console messages + uncaught exceptions / recent requests with status, timing, failure. Capture starts at the first call |
| `configure` | `dialogPolicy?, idleDetachMs?` | persisted extension settings |
| `batch` | `steps:[{cmd,args}], tabId?, stopOnError?` | many commands in **one round trip**; a step without `tabId` inherits the batch's, `"$tab"` = the tab from the latest step that returned one (e.g. `new_tab`). Per-step results/errors, never raises mid-way |
| `form_fill` | `tabId, fields:{ref\|selector: value}` | text/number/date/range/textarea, select (by value or label), checkbox/radio (true/false), contenteditable, in one call |
| `resize_window` | `tabId, width?, height?, left?, top?, state?` | resize/move the tab's window or set normal/minimized/maximized/fullscreen |
| `list_downloads` / `wait_for_download` / `remove_download` | `limit?` / `timeoutMs?, urlContains?, sinceMs?` / `id, deleteFile?` | click something that downloads, then wait for the file and get its path (considers downloads from the last 10 s, so it can't miss one that started during the click) |
| `list_targets` | — | raw debugger targets (diagnostics) |
| `reload_extension` | — | restart the extension to pick up edited files; it reconnects by itself |
| `type` | `tabId, selector, text, clear?, insert?` | focuses, clears (React-safe), then per-key events (`\n` = Enter). `insert:true` pastes in one call (fast). Errors if the selector matches nothing |
| `screenshot` | `tabId, fullPage?, format?, quality?, maxWidth?, zoom?, region?, ref?\|selector?` | PNG or JPEG; `maxWidth` downsizes (a JPEG at 1280px is ~6× smaller than the raw PNG), `zoom`+`region` read small text, `ref`/`selector` capture one element. The reply includes `pxPerCss` and `region` to map image pixels back to click coordinates |
| `wait_for` | `tabId, selector, timeoutMs?` | page-side MutationObserver; resolves the instant the selector appears (1 round-trip) |
| `cookies_get` | `tabId` | list cookies for the tab's domain |
| `ping` | — | server-side liveness check |
| `wait_for_extension` | `timeoutMs?` | block until the extension is connected |
| `list_commands` | — | this list |
| `shutdown` | — | stop the relay cleanly |

**iframes:** `get_text`, `evaluate`, `query`, `click`, `click_by_text`, `type`,
`wait_for`, `scroll` and `hover` accept `frameId` (from `frame_tree`). Same-origin
frames run in an isolated world; cross-origin frames are attached as their own
debugger target, and clicks are shifted by the frame's position. Limitation: a
cross-origin frame is attributed to a tab by its `<iframe src>`, so one that has
since navigated to another origin drops out of `frame_tree` (its `frameId` still works).

## Layout

```
hermes-chrome-bridge/
├── README.md                  this file
├── LICENSE                    MIT license
├── requirements.txt           websockets>=13
├── extension/                 Chrome extension (load unpacked)
│   ├── manifest.json          MV3; debugger, tabs, cookies, scripting, ...; history/bookmarks optional
│   ├── background.js          service worker, WS client + CDP commands
│   ├── popup.html, popup.css, popup.js  status / tab list UI
│   └── icons/                 16/32/48/128 PNGs (regen via _generate.py)
├── relay/                     the local WebSocket relay
│   ├── server.py              asyncio WS server (port 9333)
│   ├── client.py              sync Bridge() client (+ recorder, workflows)
│   ├── mcp_server.py          stdio MCP server (Claude Code & friends)
│   ├── pdftext.py             built-in PDF text extractor (stdlib only)
│   ├── doctor.py              `hermes-bridge doctor`
│   ├── secure.py              `hermes-bridge secure` (token + extension-id pinning)
│   ├── sites.py               site adapters: loader, runner, `hermes-bridge site ...`
│   ├── sites/<site>/<cmd>.js  the bundled adapters
│   ├── __main__.py            `python3 -m relay <relay|mcp|doctor|secure|site>`
│   └── __init__.py            package marker
├── mcp/
│   └── server.py              shim: `python3 mcp/server.py` still launches the MCP server
├── pyproject.toml, setup.py   packaging (setup.py is a shim for old pips)
├── examples/
│   └── live_check.py          end-to-end check against real Chrome
└── scripts/
    ├── smoke.sh               start relay, ping, list commands, teardown
    ├── direct_test.py         async ping (bypasses sync client)
    ├── qa_test.py             relay + client tests, incl. a fake extension
    ├── pdf_fixtures.py        hand-built PDFs for the extractor tests
    ├── soak_test.py           real-Chrome stress/disruption test
    ├── install_launchd.sh     start the relay at login (macOS)
    ├── install_systemd.sh     start the relay at login (Linux systemd user unit)
    ├── install_windows.ps1    start the relay at login (Windows Scheduled Task)
    └── test_background.js     extension tests under node with a mocked chrome.*
```

## Limitations (and what we don't do, deliberately)

- **No password typing.** The runtime won't accept a typed password,
  card, CVC, or 2FA code in chat or via the bridge. If the page needs
  one, 1Password autofill must do it (the user clicks, the bridge
  observes).
- **OAuth flows need the user.** "Continue with GitHub" / "Sign in
  with Google" / magic-link clicks need a real human — the bridge
  can wait for them, not perform them.
- **One extension instance at a time.** The relay evicts the previous
  extension when a new one attaches. Multi-window support is left for
  later.
- **No HTTP layer.** The relay speaks WebSocket only. The Python
  client (`relay/client.py`) wraps it in a sync API. A REST shim
  would be a small follow-up if needed.
- **Manifest v3 service-worker lifecycle.** The worker can be torn
  down at any time. It reconnects with backoff, a 30s `chrome.alarms`
  wake-up restarts it if the relay came up late, and a stale debugger
  session is re-attached transparently.
- **Tabs are scoped to the user's Chrome profile.** Whatever the
  user sees, the bridge sees. If the user has multiple Chrome
  profiles, the extension must be installed in each one separately.

## Background tabs

Chrome holds input sent to a hidden tab until a frame is drawn, which never happens, so a click took 5–7 s (the input-acknowledgement
timeout). Every attached tab now gets focus emulation, so it behaves as focused and a click in a background tab takes about as long as in
the foreground (measured: 7000 ms → 317 ms). Side effect: pages you aren't looking at believe they have focus while Hermes is attached.

## Settling (accuracy)

`click`, `click_by_text`, `click_at_xy`, `press_key`, `select_option`, `form_fill`
and `navigate` don't return until the page has calmed down: any navigation they
triggered has finished loading, and the DOM has been quiet for 200 ms (capped at 3 s,
and it never blocks on a JavaScript dialog). The result says `settled: true|false`.
Per call: `settle=False` (or `settleMs`/`settleTimeoutMs`); globally:
`Bridge.configure(settle_ms=0)` to turn it off. Without this, agents act on a
half-updated page, which is the most common cause of flaky runs.

## Several Chrome profiles

Each profile's extension identifies itself with a stable id and a label
(`chrome-ab12`, or `configure(browser_label="Work")`). The relay accepts them all at
once; a profile reconnecting replaces only its own previous connection (previously a
second profile would evict the first).

```python
b = Bridge(browser="Work")          # per connection (or HERMES_BRIDGE_BROWSER=Work)
b.list_browsers()                   # [{id, label, version, userAgent, default}]
b.select_browser("home")            # or change this connection's default later
```

With exactly one profile connected nothing changes. With several and no choice made,
a command is refused with the list of profiles instead of being sent to a random one.
Tab ids are per profile, and the per-tab queue is keyed by profile too.

## Recording what the agent did

```python
with b.recording() as folder:       # ~/.hermes/recordings/<timestamp> by default
    ...                              # drive the browser
# -> trail.html (open it), trail.json, final.jpg, and one JPEG per page-changing action;
#    trail.gif too with stop_recording(gif=True) when Pillow is installed
```

Each frame is the screenshot taken just **before** the action, with a red marker where the
click landed (or a dashed line for a drag), so you can see what the agent was looking at and
what it pressed. The markers are SVG overlays in `trail.html` (no extra libraries) and are
drawn into the GIF frames when Pillow is available; a final frame shows where it ended up.
Typed text and form values are recorded as a character count unless you pass
`include_text=True`. From MCP: `record_start` / `record_stop`.

## Clicks that can't hit the wrong thing

Before clicking, `click` / `click_by_text` wait (up to `configure(action_timeout_ms=…)`, default 1.5 s)
until the target is **visible, enabled, standing still, and actually receiving pointer events at its
centre**: nothing such as a cookie banner or modal on top. They re-scroll with different alignments to
get out from under sticky headers, click the *fresh* position, and otherwise fail with the reason:

```
click #buy: covered by <div#banner> "We use cookies Accept" at (27, 19) — dismiss whatever is on top
(banner/modal), scroll, or pass force=true to click anyway
```

Other reasons: `element is disabled`, `element has no size or is hidden`, `no element matched`. An element
that keeps moving (a carousel) is clicked after the timeout and flagged `unstable`. `force=True` (or
`action_timeout_ms=0`) skips the checks. The happy path costs about 15 ms.

## Drag and drop, file drops, file choosers

`drag` does **real native HTML5 drag-and-drop** when the source is draggable (`draggable=true`, an image,
a link): Chrome's drag is intercepted and replayed as `dragenter/dragover/drop` with the page's own
`dataTransfer`, so kanban boards and reorderable lists work. Anything else (sliders, mouse-driven sortable
libraries) is a press / stepped move / release. `result["mode"]` says which ran; `html5=True/False` forces one.
`drop_files` drops local files onto a dropzone; `choose_file` handles buttons that open the OS file picker.

## Clicks, popups and events

`click` takes `button` (`left`/`right`/`middle`) and `count` (2 = double-click, 3 = triple-click);
`Bridge.double_click / triple_click / right_click` are shortcuts. When a click or keypress makes
the page open a tab or popup (a `target=_blank` link, `window.open`), the result lists it:

```python
r = b.click("", tab, ref="e12")
r["openedTabs"]        # [{"tabId": 812, "url": "https://…", "title": "…"}]  → drive it next
```

Opened tabs join the "Hermes" tab group when the opener is one we are driving. Anything that
happens *between* commands (a dialog appears, a download starts/finishes, an attached tab
navigates, a tab opens) is queued: `b.get_events(since=last_seq)`.

## Reading a page: flat list or outline

`snapshot` lists the interactive elements. `snapshot(mode="tree")` returns the whole page as an
outline (`result["nodes"]`, each with a nesting `depth`): landmarks (`<main>`, `<nav "Footer">`),
headings, text blocks and controls in document order, including iframes and open shadow DOM.
Text and headings get refs too, so non-interactive content can be located, hovered, scrolled to or
screenshotted (`screenshot(ref=…)`), not just read. `query=` keeps the matching nodes **plus
their ancestors** for context; `viewport_only=True` trims it to what is on screen. From MCP:
`snapshot` with `mode: "tree"`.

`snapshot(source="ax")` builds the list from **Chrome's accessibility tree** instead of guessing from the
DOM: exact computed roles and names (ARIA, label associations, `aria-hidden`, content-derived names),
at a few more calls per element. Trade-offs: bare clickable `<div onclick>` with no accessible role is not
listed, and cross-origin iframes are not covered (they are noted in `frames`). The refs work exactly like
the DOM source's.

`screenshot(annotate=True)` draws each on-screen element's ref on it (a fresh viewport snapshot is taken, so
the refs are current and keep working afterwards) and lists them in `result["annotated"]`: a vision model
can say "click e14" instead of estimating coordinates. The labels are drawn only for the capture.

## Scripts with memory, site adapters, and searching what you have

**`run_js`** runs the body of an async function in the page, where `evaluate` runs one expression. `return` a value.
It gets `args`, a `state` object that **persists between calls and survives reloads and navigations** (the worker keeps a copy),
the helpers `$`, `$$`, `text(sel)`, `sleep(ms)`, `waitFor(selectorOrFn, ms)`, `fetchJson(url)`, `fetchText(url)`, and `log(...)`
(`console.log` is captured too and comes back with the result). A throw comes back with its stack and everything logged before it.
The code is spliced into the evaluated source rather than `eval`'d, so a site's CSP can't block it. Fetches are `same-origin`
by default: they carry your login to the page's own origin, and send no cookies to other origins.

```python
b.run_js("state.rows = []; for (const a of $$('a.item')) state.rows.push(a.href);", tab)
b.run_js("return state.rows.length", tab)["result"]      # still there, even after a navigation
```

**Site adapters** are `run_js` bodies saved as one file per command, for the things you keep asking for:

```bash
hermes-bridge site list
hermes-bridge site run hackernews/top n=5
hermes-bridge site run github/repo repo=microsoft/playwright-mcp
```

Bundled: `hackernews/top`, `github/repo`, `github/issues`, `wikipedia/summary`, `npm/package`, `pypi/package`, and `web/links`,
`web/tables`, `web/meta` (those three work on the tab you pass). From Python it's `b.run_site("github/repo", {"repo": "..."})`; over MCP,
`site_run`. An adapter with an `open` URL runs in an existing tab of that origin, or in a background tab that is closed afterwards.
Yours live in `~/.hermes/sites/<site>/<command>.js` (`$HERMES_BRIDGE_SITES` to move them) and override the bundled ones. An agent can write one itself:
try the code with `run_js`, then `site_save`. The file is a header comment plus the function body:

```js
/* @hermes {"description": "My open issues", "open": "https://linear.app/",
            "args": {"team": {"required": true}, "n": {"default": 20}}} */
const r = await fetchJson(`/api/issues?team=${encodeURIComponent(args.team)}&limit=${args.n}`);
return r.items.map((i) => ({ id: i.id, title: i.title }));
```

If a site's own CSP blocks fetches to another origin (Hacker News and npm do), point `open` at the API's origin instead, as the bundled
`hackernews/top` and `npm/package` do. The page there is just JSON, and the fetches are same-origin.

**Finding things you already have.** `search_tabs` matches words in the title/URL of open tabs; `content=true` also searches the page text
(read with `chrome.scripting`, so no debugger banner and nothing is attached or touched; discarded tabs, `chrome://` pages and PDFs are skipped and counted).
`history_search` and `bookmark_search` need Chrome's permission for history and bookmarks, which only Chrome can grant, from a click in the
extension's own popup: click the toolbar icon once and press **Allow history & bookmarks search**. Until then the tools say exactly that.
The permission is optional, so enabling it can't disable the extension. `--no-cookies` does not cover history or bookmarks.

## PDFs

Chrome's PDF viewer exposes no DOM text. `get_text` on a PDF tab (and `read_pdf(url_or_tab)`)
therefore downloads the file through the browser (`fetch_bytes`, so signed-in PDFs work) and reads
it with `pdftotext` or `pypdf` if installed, else the built-in extractor in `relay/pdftext.py`:
object/xref streams, Flate/ASCIIHex/ASCII85, simple fonts, Type0 fonts with ToUnicode CMaps (what
Chrome and most generators emit), and **position-aware word and line breaks** using glyph widths.
It does not OCR (scanned PDFs raise a clear error), handle encryption, or reproduce multi-column
layout exactly; `brew install poppler` gives better fidelity for hard documents. `print_to_pdf`
goes the other way, rendering any tab to a PDF.

## Saved workflows

A workflow is a named, parameterised `batch` stored in `~/.hermes/workflows/<name>.json`
(`$HERMES_BRIDGE_WORKFLOWS` to move it):

```python
b.save_workflow("login", [
    {"cmd": "click", "args": {"ref": "e3"}},
    {"cmd": "form_fill", "args": {"fields": {"#email": "{{email}}", "#plan": "{{plan}}"}}},
    {"cmd": "click", "args": {"text": "Continue"}},
], description="sign in", params={"email": None, "plan": "pro"})   # None = required
b.run_workflow("login", tab_id=tab, params={"email": "ada@example.com"})
```

A string that is exactly one `{{param}}` keeps the value's type (a number stays a number).
Missing/unknown parameters and undeclared placeholders are errors. From MCP: `workflow_save`,
`workflow_run`, `workflow_list`, `workflow_delete`.

## The "controlling this tab" indicator

While the agent is working in a tab, a small purple badge ("● Hermes is controlling this tab",
click-through, closed shadow DOM) appears on the page and the toolbar icon shows "AI"; both go
away a few seconds after the last command. It is hidden while a screenshot is taken, skipped by
`snapshot`, and never shown on a tab frozen by a JS dialog. Turn it off with
`configure(indicator=False)`.

## `doctor`

```bash
python3 -m relay doctor          # or: hermes-bridge doctor
```

Checks the relay answers, its version/auth/pin settings, that an extension is connected, that it is
the version in this checkout and holds every permission the manifest asks for, that the launchd copy
of the relay isn't stale, and that a real command round-trips; each problem comes with the fix.
Exit code 1 if anything is ✗. From MCP: the `doctor` tool, for when other tools fail mysteriously.

## Network tools and emulation

`network_log` (capture starts at the first call) records id, method, status, timing, size and failure per
request (`headers=True` adds headers); `network_body(id)` reads a response; `export_har` saves a HAR you can
open in DevTools. `block_requests(["*analytics*", "*.png"])` makes matching requests fail
(`net::ERR_BLOCKED_BY_CLIENT`), and `mock_response(pattern, json={...}, status=503, times=1)` answers them
from the extension: test error states, fake data, silence a tracker. Mocks use Chrome's Fetch domain, built
so a paused request is *always* answered (anything unexpected continues it), the rules are persisted so they
survive a worker restart, and a tab with rules is never idle-detached. `emulate` makes a tab behave like a
phone (`device="iphone-14"`: viewport, DPR, UA, touch), another place (`timezone`, `locale`), dark mode, a slow
or offline connection, or a throttled CPU; reload the page to see layout/touch changes apply, and
`clear_emulation` undoes it all. Permission prompts (camera, notifications, geolocation access) are Chrome UI
that extensions can't answer, so emulating a location does not grant the page permission to read it.

## Crashes, discards and unhelpful errors

A crashed tab ("Aw, Snap!") fails fast with `this tab crashed … call reload` (and a `tab_crashed` event);
`reload` revives it. A tab Chrome discarded to save memory says so and how to bring it back. Chrome's raw
debugger errors are translated: pages extensions can't control (chrome://, the Web Store), DevTools or another
extension already attached, a tab that no longer exists. After a worker restart, re-attaching to a tab with an
open JS dialog no longer hangs (the frozen page can't answer `Page.enable`).

## JavaScript dialogs

An `alert`/`confirm`/`prompt` freezes the page, so any command sent to it would
just hang. Instead, while one is open every other command on that tab fails
immediately with `a JavaScript confirm dialog is open (...); call handle_dialog
first`. `Bridge.get_dialog(tab)` describes it and `handle_dialog(tab, accept=…,
text=…)` clears it (it bypasses the per-tab queue, so it works even when a
command is stuck behind the dialog). For unattended runs,
`Bridge.configure(dialog_policy="accept"|"dismiss")` handles them automatically
and records what it did (`get_dialog()["autoHandled"]`); the default is `manual`.

## Use it from Claude Code (MCP)

`relay/mcp_server.py` is a dependency-free stdio MCP server over the same bridge:

```bash
claude mcp add hermes-chrome -- python3 /path/to/hermes-chrome-bridge/mcp/server.py
# or, if you pip-installed the package:   claude mcp add hermes-chrome -- hermes-bridge mcp
```

Tools (62): `tabs`, `new_tab`, `close_tab`, `group_tab`, `close_group`, `activate_tab`,
`navigate`, `go_back`, `go_forward`, `reload`, `snapshot`, `click`, `type`, `press_key`,
`select_option`, `form_fill`, `upload_file`, `scroll`, `hover`, `drag`, `batch`, `get_text`,
`read_pdf`, `print_to_pdf`, `screenshot`, `evaluate`, `wait`, `handle_dialog`, `events`, `frames`,
`console`, `network`, `resize_window`, `list_downloads`, `wait_for_download`, `list_browsers`,
`select_browser`, `record_start`, `record_stop`, `workflow_save`, `workflow_run`,
`workflow_list`, `workflow_delete`, `doctor`, `drop_files`, `choose_file`, `network_body`, `export_har`,
`mock_response`, `block_requests`, `network_rules`, `clear_network_rules`, `emulate`, `clear_emulation`, `run_js`,
`search_tabs`, `history_search`, `bookmark_search`, `site_list`, `site_run`, `site_save`, `site_delete`. The model's loop is: `snapshot`
(optionally `query="checkout"`) → act by `ref` (or `batch` a known sequence) →
`snapshot` again. `snapshot` returns compact text (`[e12] button "Sign in"
@(340,220)`), not JSON, and `screenshot` defaults to a 1280px JPEG with a note on
how to convert image points to click coordinates, to keep token use low. The relay must be running and the extension
connected; the server reconnects on its own.

## Optional hardening and ops

- **Pin the extension.** `python3 relay/server.py --extension-id <id>` (or
  `HERMES_BRIDGE_EXTENSION_ID`) accepts only that `chrome-extension://<id>`
  origin, so no *other* installed extension can talk to the relay. The relay logs
  the connecting extension's origin (`extension origin: …`) so you can copy the ID.
  Opt-in: if you load the extension from a different folder its ID changes and
  it would be refused until you update the flag.
- **Idle detach.** Tabs unused for 5 minutes (`configure(idle_detach_ms=…)`, 0 =
  never) have the debugger released, which removes Chrome's "started debugging this
  browser" bar; the next command re-attaches automatically. Tabs with a dialog open
  or console/network capture on are left alone.
- **One step: `hermes-bridge secure`.** Creates the agent token and pins your extension's ID (read from the
  connected extension, saved in `~/.hermes/relay.json`, which the relay reads at start-up; flags override it),
  then restarts the relay if it runs under launchd. Idempotent; refuses rather than half-applying if it can't
  find exactly one extension (`--extension-id` to say which, `--no-cookies` to also disable `cookies_get`,
  `--no-restart` to just write the settings). `hermes-bridge doctor` confirms the result. Opt-in: nothing
  changes until you run it.
- **Agent auth token.** `python3 relay/server.py --init-token` creates
  `~/.hermes/bridge-token` (mode 600). Once it exists (or `HERMES_BRIDGE_TOKEN`
  is set) the relay rejects agent requests without it; `Bridge()` reads it
  automatically. The extension needs no token. With no token file the relay is
  open to local processes, as before.
- **`--no-cookies`** makes the relay refuse `cookies_get`.
- **`--log-file PATH`** logs to a file instead of stderr.
- **Start at login:** `scripts/install_launchd.sh` (macOS; and `... uninstall`) runs the
  relay under launchd with auto-restart, logging to
  `~/Library/Logs/hermes-chrome-bridge.log`. Stop a hand-started relay first.
  `scripts/install_systemd.sh` (Linux, a systemd *user* service) and `scripts/install_windows.ps1`
  (Windows, a Scheduled Task at logon) do the same; **those two are written for their platforms but
  have not been run on them**.
- **Client resilience.** `Bridge()` reconnects if the relay restarts and retries
  *read-only* commands (also waiting out a brief extension gap). It never re-sends
  clicks, typing or navigation, since they may already have run.
- **Update the extension without clicking reload:** `Bridge().reload_extension()`.

## Testing

Run the test suites locally:

```bash
python3 scripts/qa_test.py        # relay, client, PDF extractor, MCP, doctor (starts its own relay on :9334)
node scripts/test_background.js   # extension logic with a mocked chrome.*
python3 examples/live_check.py    # real Chrome, end to end (opens and closes its own tabs)
python3 scripts/soak_test.py      # real Chrome under load: concurrent workers, resets, relay restarts
```

The first two don't drive a real Chrome; `live_check.py` does, including
same- and cross-origin iframes, real drag-and-drop, file pickers, mocking and emulation. `soak_test.py`
runs several workers on their own tabs for a while (default 60 s), verifying each action took effect, while
it resets the extension's state and restarts the relay underneath them; it reports latency percentiles, tab
leaks and relay memory growth, and exits 1 on any failure. After changing `background.js`, run
`Bridge().reload_extension()` first.

## License

MIT. See [LICENSE](LICENSE). No warranty. Don't put this on a network you don't trust; the
relay binds to `127.0.0.1` only and has no auth by default (enable token auth and
extension pinning with `hermes-bridge secure`), so any local process can drive
the browser unless hardened. Web pages can't: the relay refuses any WebSocket
handshake carrying a non-`chrome-extension://` `Origin`.
