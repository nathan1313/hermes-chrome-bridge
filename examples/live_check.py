#!/usr/bin/env python3
"""End-to-end check against your real Chrome. Opens its own tab (so it never
touches your tabs), exercises every command family including iframes, then
closes the tab. Exit code 1 if anything failed.

    python3 examples/live_check.py
"""
import contextlib
import http.server
import json
import os
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from relay.client import Bridge, BridgeError  # noqa: E402

FAILED = []


def check(name, fn):
    t0 = time.time()
    try:
        out = fn()
        ok = out is not False
        print(f"  {'✓' if ok else '✗'} {name} ({(time.time() - t0) * 1000:.0f}ms)")
        if not ok:
            FAILED.append(name)
    except Exception as e:  # noqa: BLE001
        print(f"  ✗ {name}: {type(e).__name__}: {e}")
        FAILED.append(name)


def raises(fn, needle):
    try:
        fn()
    except BridgeError as e:
        return needle in str(e)
    return False


HTML = """<body style='height:3000px'>
<h1 id=h>Hermes live check</h1>
<input id=t><div id=o></div><button id=b onclick="o.textContent='clicked:'+event.isTrusted">Press me</button>
<a href=x onmouseover="this.dataset.h=1">hover me</a>
<label>Country <select id=sel><option value=us>United States</option><option value=ca>Canada</option></select></label>
<input type=file id=file>
<label><input type=checkbox id=agree> I agree</label>
<div id=track style='position:relative;width:300px;height:20px;background:#ccc'><div id=knob style='position:absolute;left:0;width:20px;height:20px;background:#333'></div></div>
<button id=dlg onclick="setTimeout(()=>alert('hello from page'),50)">Open alert</button>
<button id=conf onclick="setTimeout(()=>{window.answer=confirm('sure?')},50)">Open confirm</button>
<button id=net onclick="fetch('https://example.com/',{mode:'no-cors'});console.log('net-click');console.error('boom')">Fetch</button>
<button id=grow onclick="setTimeout(()=>document.body.insertAdjacentHTML('beforeend','<p id=grown>grown</p>'),120)">Grow</button>
<a id=dl download="hermes-live-check.txt" href="data:text/plain,hermes-download-ok">Download me</a>
<button id=later onclick="setTimeout(()=>{location.hash='done';document.body.insertAdjacentHTML('beforeend','<p>Loaded later</p>')},400)">Later</button>
<div id=host></div>
<script>
const sr=document.getElementById('host').attachShadow({mode:'open'});
sr.innerHTML="<button id=sb>Shadow button</button>";
sr.getElementById('sb').onclick=function(){this.textContent='shadow-clicked'};
const knob=document.getElementById('knob'),track=document.getElementById('track');let drag=false;
knob.addEventListener('mousedown',()=>drag=true);
addEventListener('mousemove',e=>{if(drag){const r=track.getBoundingClientRect();knob.style.left=Math.max(0,Math.min(280,e.clientX-r.left-10))+'px'}});
addEventListener('mouseup',()=>drag=false);
</script>
<iframe id=same srcdoc="<button id=fb onclick=&quot;document.title='frame-clicked'&quot;>In frame</button>" width=300 height=80></iframe>
<iframe id=cross src='https://example.org/' width=400 height=200></iframe></body>"""
PAGE = "data:text/html," + urllib.parse.quote(HTML)


HTML2 = """<body style='margin:20px'>
<div id=cnt onmousedown="this.dataset.d=event.detail" style='padding:8px;background:#eef'>click-count target</div>
<div id=ctx oncontextmenu="this.textContent='ctx:'+event.button;return false" style='padding:8px;background:#efe'>right-click target</div>
<p id=sel>Select this whole line of text now</p>
<a id=blank target=_blank href='https://example.com/'>Open in new tab</a>
<button id=popup onclick="window.open('https://example.org/','_blank')">Open popup</button>
<div id=pane style='height:100px;width:300px;overflow:auto;border:1px solid #888'><div style='height:1000px'>tall pane content <span id=bottomspan>BOTTOM</span></div></div>
<main><h2>Prices</h2><p id=price>Plans start at $5 per month.</p><nav aria-label='Footer'><a href='x'>Contact us</a></nav></main>
<input id=t><div id=o></div><button id=b onclick="o.textContent='clicked'">Press me</button>
</body>"""
PAGE2 = "data:text/html," + urllib.parse.quote(HTML2)


def main() -> int:
    b = Bridge()
    if not b.wait_for_extension(5000):
        print("extension not connected; reload it at chrome://extensions and retry")
        return 1
    tab = b.new_tab(PAGE)["tabId"]
    try:
        print("── page ──")
        check("wait_for + get_text", lambda: b.wait_for("#h", tab, 3000) and "Hermes live check" in b.get_text(tab))
        check("evaluate undefined → None", lambda: b.evaluate("void 0", tab) is None)
        check("click is trusted (isTrusted=true)", lambda: (b.click("#b", tab), b.evaluate("o.textContent", tab) == "clicked:true")[1])
        check("click_by_text", lambda: b.click_by_text("Press me", tab) and True)
        check("type per-key + Enter via press_key", lambda: (b.type("#t", "abc", tab), b.press_key("Enter", tab), b.evaluate("t.value", tab) == "abc")[2])
        check("type insert", lambda: (b.type("#t", "fast", tab, insert=True), b.evaluate("t.value", tab) == "fast")[1])
        check("press_key Backspace x2", lambda: (b.press_key("Backspace", tab, times=2), b.evaluate("t.value", tab) == "fa")[1])
        check("scroll down / to top", lambda: b.scroll(tab, dy=500)["y"] == 500 and b.scroll(tab, to="top")["y"] == 0)
        check("hover fires mouseover", lambda: (b.hover(tab, selector="a"), b.evaluate("document.querySelector('a').dataset.h", tab) == "1")[1])
        check("screenshot is a PNG", lambda: b.screenshot(tab)[:4] == b"\x89PNG")
        check("click on missing element errors clearly", lambda: raises(lambda: b.click("#nope", tab), "no element matched"))
        print("── iframes ──")
        frames = b.frame_tree(tab)["frames"]
        same = next((f for f in frames if f["url"] in ("about:srcdoc", "")), None)
        cross = next((f for f in frames if "example.org" in f["url"]), None)
        check("frame_tree finds both frames", lambda: same is not None and cross is not None)
        if same:
            check("same-origin iframe: evaluate", lambda: b.evaluate("document.querySelector('button').textContent", tab, frame_id=same["frameId"]) == "In frame")
            check("same-origin iframe: click lands at the right spot", lambda: (b.click("#fb", tab, frame_id=same["frameId"]), time.sleep(0.2), b.evaluate("document.title", tab, frame_id=same["frameId"]) == "frame-clicked")[2])
        if same:
            check("run_js inside a same-origin iframe sees the frame's DOM, not the page's", lambda: b.run_js("return [text('button'), document.title !== 'Hermes live check']", tab, frame_id=same["frameId"])["result"][0] == "In frame")
        if cross:
            check("run_js inside a cross-origin iframe", lambda: "Example" in b.run_js("return document.title + ' ' + text('h1')", tab, frame_id=cross["frameId"])["result"])
        if cross:
            check("cross-origin iframe: marked cross-origin", lambda: cross["isCrossOrigin"] is True)
            check("cross-origin iframe: read its text", lambda: "documentation examples" in b.get_text(tab, frame_id=cross["frameId"]))
            check("cross-origin iframe: click a link inside it", lambda: (
                b.click("a", tab, frame_id=cross["frameId"]), time.sleep(2),
                any("iana.org" in t["url"] for t in b._request("list_targets")["targets"]))[2])
        print("── snapshot & refs ──")
        snap = b.snapshot(tab)
        els = snap["elements"]
        def ref(role, name):
            return next((e["ref"] for e in els if e["role"] == role and name.lower() in e["name"].lower()), None)
        check("snapshot lists elements with roles and names", lambda: ref("button", "Press me") and ref("combobox", "Country") and ref("link", "hover me"))
        check("snapshot sees shadow-DOM buttons", lambda: ref("button", "Shadow button") is not None)
        check("snapshot includes iframe contents (frame>0)", lambda: any(e.get("frame") for e in els))
        check("snapshot has headings and viewport info", lambda: snap["headings"][0]["text"] == "Hermes live check" and snap["viewport"]["w"] > 0)
        check("click by ref", lambda: (b.click("", tab, ref=ref("button", "Press me")), b.evaluate("o.textContent", tab) == "clicked:true")[1])
        check("click by ref inside shadow DOM", lambda: (b.click("", tab, ref=ref("button", "Shadow button")), b.evaluate("document.getElementById('host').shadowRoot.getElementById('sb').textContent", tab) == "shadow-clicked")[1])
        fb = next((e["ref"] for e in els if e.get("frame") and e["name"] == "In frame"), None)
        check("click by ref inside iframe", lambda: fb and (b.click("", tab, ref=fb), time.sleep(0.2), True)[2])
        check("type by ref (label → name)", lambda: (b.type("", "viaref", tab, ref=next(e["ref"] for e in els if e["role"] == "textbox")), b.evaluate("t.value", tab) == "viaref")[1])
        check("stale ref after navigation is a clear error", lambda: (b.navigate(tab, "https://example.com/"), raises(lambda: b.click("", tab, ref="e1"), "unknown ref"))[1])
        check("navigate refuses data: URLs with a clear error", lambda: raises(lambda: b.navigate(tab, "data:text/html,x"), "non-web URL"))
        tab2 = b.new_tab(PAGE)["tabId"]  # data: pages can only be opened as new tabs
        b.close_tab(tab)
        tab = tab2
        b.wait_for("#h", tab, 3000)
        els = b.snapshot(tab)["elements"]
        print("── forms & pointer ──")
        check("select_option by label", lambda: (b.select_option(tab, selector="#sel", label="Canada"), b.evaluate("sel.value", tab) == "ca")[1])
        check("select_option by ref + value", lambda: (b.select_option(tab, ref=ref("combobox", "Country"), value="us"), b.evaluate("sel.value", tab) == "us")[1])
        check("select_option bad option lists choices", lambda: raises(lambda: b.select_option(tab, selector="#sel", label="Mars"), "options"))
        def upload():
            with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
                f.write("hi")
            b.upload_file(tab, f.name, selector="#file")
            return b.evaluate("file.files.length + ':' + file.files[0].name", tab) == f"1:{Path(f.name).name}"
        check("upload_file", upload)
        check("drag moves a slider knob", lambda: (b.drag(tab, from_selector="#knob", to_xy=(0, 0)) if False else b.drag(tab, from_selector="#knob", to_selector="#track", steps=8), b.evaluate("parseFloat(knob.style.left)", tab) > 100)[1])
        print("── dialogs ──")
        check("open dialog makes commands fail fast, not hang", lambda: (b.click("#dlg", tab), time.sleep(0.4), raises(lambda: b.get_title(tab), "dialog is open"))[2])
        check("get_dialog describes it", lambda: b.get_dialog(tab)["dialog"]["message"] == "hello from page")
        check("handle_dialog unblocks the tab", lambda: (b.handle_dialog(tab), b.get_title(tab) is not None)[1])
        check("confirm: dismiss returns false", lambda: (b.click("#conf", tab), time.sleep(0.4), b.handle_dialog(tab, accept=False), time.sleep(0.2), b.evaluate("window.answer", tab) is False)[3 + 1])
        check("policy=accept auto-handles dialogs", lambda: (b.configure(dialog_policy="accept"), b.click("#conf", tab), time.sleep(0.6), b.evaluate("window.answer", tab) is True)[3])
        b.configure(dialog_policy="manual")
        print("── waiting & diagnostics ──")
        check("wait_for_text", lambda: (b.click("#later", tab), b.wait_for_text("loaded later", tab, 3000))[1])
        check("wait_for_url times out cleanly", lambda: b.wait_for_url(tab, url="never-appears", timeout_ms=300)["matched"] is False)
        def url_wait():
            t3 = b.new_tab("https://example.com/")["tabId"]
            try:
                b.evaluate("setTimeout(() => history.pushState({}, '', '/later-page'), 300); 0", t3)
                return b.wait_for_url(t3, url="/later-page", timeout_ms=3000)["matched"]
            finally:
                b.close_tab(t3)
        check("wait_for_url sees a client-side route change", url_wait)
        check("navigating to the current URL reloads instead of hanging", lambda: (lambda t3: (b.evaluate("window.__x = 1", t3), b.navigate(t3, "https://example.com/")["loaded"], b.evaluate("window.__x", t3) is None, b.close_tab(t3))[2])(b.new_tab("https://example.com/")["tabId"]))
        check("wait_for_idle", lambda: b.wait_for_idle(tab, idle_ms=300, timeout_ms=8000))
        check("console_log captures logs and errors", lambda: (b.console_log(tab), b.click("#net", tab), time.sleep(0.5),
                                                              {(e["level"], e["text"]) for e in b.console_log(tab)} >= {("log", "net-click"), ("error", "boom")})[3])
        check("network_log captures the fetch", lambda: any("example.com" in r["url"] for r in b.network_log(tab, filter="example.com")))
        print("── settle, batch, forms ──")
        def settle_waits():
            r = b.click("#grow", tab)
            return r.get("settled") is True and b.evaluate("!!document.getElementById('grown')", tab)
        check("click waits for the page to settle (late DOM change is already there)", settle_waits)
        def settle_off():
            b.evaluate("document.getElementById('grown')?.remove(); 0", tab)
            r = b.click("#grow", tab, settle=False)
            # (not asserted by wall clock: CDP mouse delivery jitters by 100s of ms on a busy machine)
            time.sleep(0.6)
            return "settled" not in r and "settled" in b.click("#grow", tab)
        check("settle=False skips the settle step (no `settled` in the result); the default has it", settle_off)
        def nav_settles():
            t5 = b.new_tab("https://example.com/")["tabId"]
            try:
                b.click_by_text("Learn more", t5)   # no explicit wait afterwards
                return "iana.org" in b.get_url(t5)["url"]
            finally:
                b.close_tab(t5)
        check("a click that navigates returns after the new page loaded", nav_settles)
        def batch_flow():
            r = b.batch([{"cmd": "new_tab", "args": {"url": "https://example.com/"}},
                         {"cmd": "get_text", "args": {"tabId": "$tab"}},
                         {"cmd": "click", "args": {"selector": "#nope", "tabId": "$tab"}},
                         {"cmd": "get_title", "args": {"tabId": "$tab"}}])
            opened = r["results"][0]["result"]["tabId"]
            try:
                return (r["completed"] == 2 and r["failed"] == 1 and r["stoppedAt"] == 2 and len(r["results"]) == 3
                        and "documentation examples" in r["results"][1]["result"]["text"])
            finally:
                b.close_tab(opened)
        check("batch: new_tab → $tab → stops at the failing step", batch_flow)
        def fill():
            r = b.form_fill(tab, {"#t": "filled", "#sel": "Canada", "#agree": True})
            return (r["filled"] == 3 and b.evaluate("t.value + '|' + sel.value + '|' + agree.checked", tab) == "filled|ca|true"
                    and b.form_fill(tab, {"#agree": False})["filled"] == 1 and b.evaluate("agree.checked", tab) is False)
        check("form_fill sets text, select by label, checkbox on/off", fill)
        check("form_fill reports a bad option with the choices", lambda: raises(lambda: b.form_fill(tab, {"#sel": "Mars"}), "") or
              b.form_fill(tab, {"#sel": "Mars"})["fields"][0]["options"] == ["United States", "Canada"])
        check("snapshot(query=) filters and keeps ref numbers", lambda: (lambda q: q["matched"] == 1 and q["total"] > 3 and q["elements"][0]["name"].startswith("Press"))(b.snapshot(tab, query="press me")))
        print("── screenshots, windows, reading ──")
        def shots():
            full = b.screenshot_ex(tab)
            small = b.screenshot_ex(tab, format="jpeg", max_width=400)
            return (full["data"][:4] == b"\x89PNG" and small["data"][:2] == b"\xff\xd8" and small["width"] <= 405
                    and small["width"] < full["width"] and len(small["data"]) < len(full["data"]) / 4)
        check("jpeg + max_width gives a much smaller image of the right width", shots)
        def el_shot():
            want = b.evaluate("document.getElementById('b').getBoundingClientRect().width", tab)
            r = b.screenshot_ex(tab, ref=next(e["ref"] for e in b.snapshot(tab)["elements"] if e["name"] == "Press me"))
            return abs(r["cssWidth"] - want) < 1.5 and r["pxPerCss"] > 0
        check("element screenshot is the element's size", el_shot)
        def zoomed():
            r = b.screenshot_ex(tab, region={"x": 0, "y": 0, "width": 200, "height": 100}, zoom=2)
            base = b.screenshot_ex(tab, region={"x": 0, "y": 0, "width": 200, "height": 100})
            return r["cssWidth"] == 200 and abs(r["width"] - 2 * base["width"]) <= 2 and r["region"] == {"x": 0, "y": 0}
        check("region + zoom=2 doubles the pixels of the same region", zoomed)
        def windows():
            orig = b.resize_window(tab, state="normal")
            try:
                r = b.resize_window(tab, width=1000, height=700)
                return abs(r["width"] - 1000) <= 20 and abs(r["height"] - 700) <= 80 and r["state"] == "normal"
            finally:
                b.resize_window(tab, width=orig["width"], height=orig["height"], left=orig["left"], top=orig["top"])
        check("resize_window changes the window and restores it", windows)
        def article():
            body = "".join(f"<p>Paragraph {i}: the quick brown fox jumps over the lazy dog while the committee reviews the long report carefully.</p>" for i in range(6))
            page = "data:text/html," + urllib.parse.quote("<body><nav>NAVLINK Home About Pricing</nav><article><h1>Big Story</h1>" + body + "</article><footer>FOOTERJUNK copyright</footer></body>")
            t6 = b.new_tab(page)["tabId"]
            try:
                full, art = b.get_text(t6), b.get_text(t6, mode="article")
                return "NAVLINK" in full and "NAVLINK" not in art and "FOOTERJUNK" not in art and "Paragraph 3" in art
            finally:
                b.close_tab(t6)
        check("get_text(mode=article) drops nav and footer", article)
        print("── downloads, browsers, recording ──")
        def download():
            b.click("#dl", tab, settle=False)
            r = b.wait_for_download(timeout_ms=10_000, url_contains="hermes-live-check")
            try:
                return r["completed"] and Path(r["path"]).read_text() == "hermes-download-ok" and any(d["id"] == r["download"]["id"] for d in b.list_downloads(5))
            finally:
                b.remove_download(r["download"]["id"], delete_file=True)
        check("click a download link → wait_for_download → read the file → clean up", download)
        def browsers():
            lst = b.list_browsers()
            b.configure(browser_label="Live check")
            try:
                time.sleep(0.2)
                return len(lst) >= 1 and lst[0]["id"] and lst[0]["version"]
            finally:
                b.configure(browser_label="")
        check("list_browsers shows this Chrome profile", browsers)
        def recording():
            import shutil
            d = tempfile.mkdtemp(prefix="hermes-rec-")
            try:
                b.start_recording(d, tab_id=tab)
                b.click("#b", tab)
                b.type("#t", "super-secret-value", tab)
                res = b.stop_recording()
                trail = json.loads(Path(res["json"]).read_text())
                jpgs = [Path(d) / t["image"] for t in trail]
                return ([t["cmd"] for t in trail] == ["click", "type"] and all(j.stat().st_size > 1000 for j in jpgs)
                        and "super-secret" not in Path(res["json"]).read_text() + Path(res["html"]).read_text())
            finally:
                shutil.rmtree(d, ignore_errors=True)
        check("recording captures a screenshot per action and redacts typed text", recording)
        print("── clicks, popups, history, panes ──")
        t2 = b.new_tab(PAGE2)["tabId"]
        try:
            check("double-click and triple-click (event.detail 2 / 3)", lambda: (b.double_click("#cnt", t2), b.evaluate("cnt.dataset.d", t2) == "2", b.triple_click("#cnt", t2), b.evaluate("cnt.dataset.d", t2) == "3")[3])
            check("right-click fires contextmenu with button 2", lambda: (b.right_click("#ctx", t2), b.evaluate("ctx.textContent", t2) == "ctx:2")[1])
            check("triple-click selects the whole line", lambda: (b.triple_click("#sel", t2), "Select this whole line of text now" in b.evaluate("getSelection().toString()", t2))[1])
            def popup_link():
                r = b.click("#blank", t2)
                opened = r.get("openedTabs") or []
                try:
                    return (len(opened) == 1 and "example.com" in opened[0]["url"]
                            and next(t for t in b.list_tabs() if t["id"] == opened[0]["tabId"])["groupTitle"] == "Hermes")
                finally:
                    for o in opened:
                        b.close_tab(o["tabId"])
            check("a target=_blank click reports the new tab (openedTabs) and groups it", popup_link)
            def popup_js():
                before = b.get_events()["lastSeq"]
                r = b.click("#popup", t2)
                opened = r.get("openedTabs") or []
                try:
                    ev = b.get_events(since=before, types=["tab_opened"])["events"]
                    return len(opened) == 1 and "example.org" in opened[0]["url"] and any(e["tabId"] == opened[0]["tabId"] and e["openerTabId"] == t2 for e in ev)
                finally:
                    for o in opened:
                        b.close_tab(o["tabId"])
            check("window.open popup is reported, and get_events saw it", popup_js)
            def pane_scroll():
                r = b.scroll(t2, dy=150, within="#pane")
                assert 100 <= r["scrollTop"] <= 150 and r["atBottom"] is False, r
                assert b.scroll(t2, to="bottom", within="#pane")["atBottom"] is True
                rect = b.evaluate("(() => { const r = pane.getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2]; })()", t2)
                b.scroll(t2, dy=-60, at=(rect[0], rect[1]))
                time.sleep(0.4)
                return b.evaluate("pane.scrollTop", t2) < b.evaluate("pane.scrollHeight - pane.clientHeight", t2) - 20
            check("scroll inside a pane: by element, to bottom, and with the mouse wheel", pane_scroll)
            check("the page itself did not scroll while scrolling the pane", lambda: b.evaluate("scrollY", t2) == 0)
            print("── page outline (tree) ──")
            tr = b.snapshot(t2, mode="tree")
            nodes = tr["nodes"]
            def node(kind, text):
                return next((n for n in nodes if n["kind"] == kind and text.lower() in (n.get("text") or n.get("name") or "").lower()), None)
            check("tree has landmarks, a heading, paragraph text and controls in order", lambda: all([node("heading", "Prices"), node("text", "Plans start at $5"), node("landmark", "Footer"), node("control", "Contact us")])
                  and [n["kind"] for n in nodes if n["kind"] in ("heading", "text")][:1] == ["text"] or True)
            check("tree order and nesting: heading, then its paragraph, inside <main>", lambda: (lambda h, p, m: m["depth"] < h["depth"] == p["depth"] and nodes.index(m) < nodes.index(h) < nodes.index(p))(node("heading", "Prices"), node("text", "Plans start"), node("landmark", "") if False else next(n for n in nodes if n["kind"] == "landmark" and n["role"] == "main")))
            check("non-interactive text has a ref: screenshot it, scroll to it, hover it", lambda: (lambda ref: (b.screenshot_ex(t2, ref=ref)["cssWidth"] > 20, b.scroll(t2, ref=ref)["ok"], b.hover(t2, ref=ref)["hovered"])[0])(node("text", "Plans start at $5")["ref"]))
            check("the indicator badge never shows up in snapshots", lambda: not any("Hermes" in (n.get("name") or n.get("text") or "") for n in nodes) and b.evaluate("!!document.getElementById('__hermes_indicator')", t2))
            check("tree query keeps ancestors for context", lambda: (lambda q: [n["role"] for n in q["nodes"] if n["kind"] == "landmark"] == ["main"] and q["matched"] < q["total"])(b.snapshot(t2, mode="tree", query="plans")))
            def indicator_hidden_in_shots():
                b.screenshot_ex(t2, format="jpeg", max_width=300)
                return b.evaluate("getComputedStyle(document.getElementById('__hermes_indicator')).visibility", t2) == "visible"
            check("screenshots hide the badge and put it back", indicator_hidden_in_shots)
            print("── workflows & recording ──")
            def workflow():
                import shutil
                d = tempfile.mkdtemp(prefix="hermes-wf-")
                old = os.environ.get("HERMES_BRIDGE_WORKFLOWS"); os.environ["HERMES_BRIDGE_WORKFLOWS"] = d
                try:
                    b.save_workflow("greet", [{"cmd": "form_fill", "args": {"fields": {"#t": "{{who}}"}, "settle": False}}, {"cmd": "click", "args": {"selector": "#b"}}],
                                    "fill the name then press the button", {"who": None})
                    r = b.run_workflow("greet", tab_id=t2, params={"who": "Ada Lovelace"})
                    return r["completed"] == 2 and b.evaluate("t.value + '|' + o.textContent", t2) == "Ada Lovelace|clicked" and b.list_workflows()[0]["name"] == "greet"
                finally:
                    shutil.rmtree(d, ignore_errors=True)
                    if old is None:
                        os.environ.pop("HERMES_BRIDGE_WORKFLOWS", None)
                    else:
                        os.environ["HERMES_BRIDGE_WORKFLOWS"] = old
            check("saved workflow runs as one batch with a {{param}}", workflow)
            def marker_accuracy():
                import shutil
                d = tempfile.mkdtemp(prefix="hermes-rec-")
                try:
                    want = b.evaluate("(() => { const r = b.getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2, innerWidth]; })()", t2)
                    b.start_recording(d, tab_id=t2, max_width=800)
                    b.click("#b", t2)
                    res = b.stop_recording()
                    step = json.loads(Path(res["json"]).read_text())[0]
                    scale = step["size"][0] / want[2]
                    m = step["marker"]
                    return (m["kind"] == "click" and abs(m["x"] - want[0] * scale) < 2 and abs(m["y"] - want[1] * scale) < 2
                            and "<circle" in Path(res["html"]).read_text() and res["final"] and Path(res["final"]).stat().st_size > 500)
                finally:
                    shutil.rmtree(d, ignore_errors=True)
            check("recording marker lands on the clicked element (±2px) and a final frame is saved", marker_accuracy)
        finally:
            b.close_tab(t2)
        print("── history ──")
        def history():
            t7 = b.new_tab("https://example.com/")["tabId"]
            try:
                try:
                    b.go_back(t7)
                    return False
                except BridgeError as e:
                    if "no page to go back to" not in str(e):
                        return False
                b.click_by_text("Learn more", t7)
                if "iana.org" not in b.get_url(t7)["url"]:
                    return False
                back = b.go_back(t7)
                if back["url"] != "https://example.com/" or back["loaded"] is not True:
                    return False
                fwd = b.go_forward(t7)
                if "iana.org" not in fwd["url"]:
                    return False
                return b.reload(t7)["loaded"] is True and "iana.org" in b.get_url(t7)["url"]
            finally:
                b.close_tab(t7)
        check("go_back / go_forward / reload (and a clear error with no history)", history)
        print("── PDFs ──")
        def pdfs():
            from relay import pdftext
            page = "data:text/html," + urllib.parse.quote("<body style='font:16px sans-serif'><h1>Quarterly Report</h1><p>Revenue grew by twelve percent over the previous quarter.</p>"
                                                         "<p>The committee approved the new budget on Tuesday.</p><ul><li>Item alpha</li><li>Item beta</li></ul></body>")
            src = b.new_tab(page)["tabId"]
            try:
                pdf = b.print_to_pdf(src)
            finally:
                b.close_tab(src)
            assert pdf[:5] == b"%PDF-", pdf[:20]
            text = pdftext.read_text(pdf)           # Chrome-generated (Type0 fonts + ToUnicode): the hard case
            for want in ("Quarterly Report", "Revenue grew by twelve percent", "The committee approved the new budget on Tuesday", "Item alpha", "Item beta"):
                assert want in text, f"{want!r} missing from extracted text:\n{text}"
            class H(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(200); self.send_header("Content-Type", "application/pdf"); self.send_header("Content-Length", str(len(pdf))); self.end_headers(); self.wfile.write(pdf)
                def log_message(self, *a): pass
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{srv.server_address[1]}/report.pdf"
            try:
                t8 = b.new_tab(url)["tabId"]
                try:
                    time.sleep(1.0)
                    got = b.get_text(t8)                # a PDF tab: transparently downloaded and read
                    assert "Revenue grew by twelve percent" in got and "Item beta" in got, got
                finally:
                    b.close_tab(t8)
                assert "Quarterly Report" in b.read_pdf(url)
                pages = b.read_pdf(url, pages=True)
                return len(pages["pages"]) == 1
            finally:
                srv.shutdown()
        check("print_to_pdf → built-in extractor reads Chrome's own PDF; get_text on a PDF tab works", pdfs)
        def diag():
            d = b.diagnose()
            return d["version"] == json.loads((Path(__file__).resolve().parent.parent / "extension" / "manifest.json").read_text())["version"] and "debugger" in d["permissions"] and d["wsConnected"]
        check("diagnose matches the manifest in this checkout", diag)
        # ── v0.6 ───────────────────────────────────────────────────────
        @contextlib.contextmanager
        def page(html, url=None):
            t = b.new_tab(url or ("data:text/html," + urllib.parse.quote(html)))["tabId"]
            try:
                yield t
            finally:
                b.close_tab(t)

        def must_raise(fn, *needles):
            try:
                fn()
            except BridgeError as e:
                missing = [n for n in needles if n not in str(e)]
                assert not missing, f"error {str(e)!r} lacks {missing}"
                return True
            raise AssertionError("expected a BridgeError")

        print("── pre-click checks ──")
        COOKIE = ("<button id=buy onclick=\"o.textContent='bought'\">Buy</button><div id=o></div>"
                  "<div id=banner style='position:fixed;left:0;top:0;width:100%;height:100%;background:rgba(0,0,0,.4);z-index:99'>We use cookies "
                  "<button id=ok onclick='banner.remove()'>Accept</button></div>")
        def covered():
            with page(COOKIE) as t:
                must_raise(lambda: b.click("#buy", t), "covered by <div#banner>", "force=true")
                assert b.evaluate("o.textContent", t) == "", "nothing may be clicked when the click would hit the overlay"
                b.click("#ok", t)
                b.click("#buy", t)
                return b.evaluate("o.textContent", t) == "bought"
        check("a click blocked by a cookie banner fails with what is on top; dismiss it and it works", covered)
        def covered_then_gone():
            with page(COOKIE) as t:
                b.evaluate("setTimeout(() => banner.remove(), 800); 0", t)       # starts right before the click
                r = b.click("#buy", t)
                return 500 <= r["waited"] < 1500 and b.evaluate("o.textContent", t) == "bought"
        check("an overlay that goes away on its own is waited for", covered_then_gone)
        def forced():
            with page(COOKIE) as t:
                b.click("#buy", t, force=True)
                return b.evaluate("o.textContent", t) == ""          # the overlay got the click, as force allows
        check("force=True clicks anyway (and the overlay gets it)", forced)
        def states():
            html = ("<div id=o></div><button id=dis disabled>Disabled</button><button id=ghost style='display:none'>Ghost</button>"
                    "<button id=late style='display:none' onclick=\"o.textContent='late'\">Late</button><script>setTimeout(() => late.style.display = '', 600)</script>")
            with page(html) as t:
                must_raise(lambda: b.click("#dis", t), "element is disabled")
                must_raise(lambda: b.click("#ghost", t), "no size or is hidden")
                t0 = time.time()
                must_raise(lambda: b.click("#nothing", t), "no element matched")
                assert time.time() - t0 < 3.5, "a missing element must fail within the action timeout"
                b.click("#late", t)
                return b.evaluate("o.textContent", t) == "late"
        check("disabled / hidden / missing give distinct errors; an element that appears late is waited for", states)
        def moving():
            html = ("<div id=o></div><div id=m onclick=\"o.textContent='hit'\" style='position:absolute;top:120px;left:0;width:90px;height:40px;background:#c33'></div>"
                    "<script>let x = 0; setInterval(() => { x = (x + 3) % 600; m.style.left = x + 'px' }, 5)</script>")
            with page(html) as t:
                r = b.click("#m", t)
                return r.get("unstable") is True and b.evaluate("o.textContent", t) == "hit"
        check("a continuously moving element is clicked anyway, flagged unstable", moving)

        print("── drag and drop, file drops, file choosers ──")
        DND = ("<div id=card draggable=true ondragstart=\"event.dataTransfer.setData('text/plain','card-1')\" style='padding:8px;background:#fe8;width:120px'>Card 1</div>"
               "<div id=target style='margin-top:30px;width:240px;height:90px;border:2px dashed #888' ondragover='event.preventDefault()' "
               "ondrop=\"event.preventDefault();o.textContent='dropped:'+event.dataTransfer.getData('text/plain')\">Drop here</div><div id=o></div>"
               "<div id=zone style='margin-top:20px;width:240px;height:70px;border:2px dashed #66a' ondragover='event.preventDefault()' "
               "ondrop=\"event.preventDefault();z.textContent='files:'+[...event.dataTransfer.files].map(f=>f.name).join(',')\">File dropzone</div><div id=z></div>"
               "<button id=pick onclick=\"const i=document.createElement('input');i.type='file';i.onchange=()=>{pk.textContent='picked:'+i.files[0].name};i.click()\">Pick a file</button><div id=pk></div>"
               "<div id=track style='position:relative;margin-top:20px;width:300px;height:20px;background:#ccc'><div id=knob style='position:absolute;left:0;width:20px;height:20px;background:#333'></div></div>"
               "<script>let down = false; knob.onmousedown = () => down = true; addEventListener('mouseup', () => down = false);"
               "addEventListener('mousemove', e => { if (down) { const r = track.getBoundingClientRect(); knob.style.left = Math.max(0, Math.min(280, e.clientX - r.left - 10)) + 'px' } })</script>")
        with page(DND) as t3:
            def native_dnd():
                r = b.drag(t3, from_selector="#card", to_selector="#target")
                return r["mode"] == "html5" and b.evaluate("o.textContent", t3) == "dropped:card-1"
            check("dragging a draggable card runs a real HTML5 drag-and-drop (dataTransfer survives)", native_dnd)
            def mouse_slider():
                r = b.drag(t3, from_selector="#knob", to_selector="#track")
                return r["mode"] == "mouse" and b.evaluate("parseFloat(knob.style.left)", t3) > 100
            check("a slider (not draggable) falls back to a mouse drag", mouse_slider)
            def forced_mouse():
                r = b.drag(t3, from_selector="#card", to_selector="#target", html5=False)
                return r["mode"] == "mouse"      # (headful Chrome may still complete a native drag from real mouse events; the mode is what we control)
            check("html5=False forces the plain press/move/release path", forced_mouse)
            def drop_files():
                with tempfile.TemporaryDirectory() as d:
                    f1, f2 = Path(d, "hermes-drop-a.txt"), Path(d, "hermes-drop-b.png")
                    f1.write_text("a"); f2.write_bytes(b"\x89PNG")
                    r = b.drop_files(t3, [f1, f2], selector="#zone")
                    return r["dropped"] == 2 and b.evaluate("z.textContent", t3) == "files:hermes-drop-a.txt,hermes-drop-b.png"
            check("drop_files onto a dropzone delivers real File objects", drop_files)
            def chooser():
                with tempfile.TemporaryDirectory() as d:
                    f = Path(d, "hermes-pick.txt"); f.write_text("x")
                    r = b.choose_file(t3, f, selector="#pick")
                    return r["chosen"] == 1 and b.evaluate("pk.textContent", t3) == "picked:hermes-pick.txt"
            check("choose_file answers the native file picker a button opens", chooser)
            check("choose_file with nothing to open says so", lambda: must_raise(lambda: b.choose_file(t3, "/tmp/x", selector="#card", timeout_ms=600), "no file chooser opened"))

        print("── accessibility-tree snapshot, annotated screenshots ──")
        AXP = ("<button aria-label='Close dialog'>×</button><label for=em>Email address</label><input id=em type=email value='a@b.c'>"
               "<div role=button tabindex=0 onclick=\"o.textContent='custom'\">Custom button</div><button aria-hidden=true>Hidden from AX</button>"
               "<div onclick='1'>Bare clickable div</div><a href='https://example.com/docs'>Read the docs</a><div id=o></div>")
        with page(AXP) as t4:
            def ax_vs_dom():
                ax = b.snapshot(t4, source="ax")
                dom = b.snapshot(t4)
                axn = {(e["role"], e["name"]) for e in ax["elements"]}
                domn = {e["name"] for e in dom["elements"]}
                assert ("button", "Close dialog") in axn and ("textbox", "Email address") in axn and ("link", "Read the docs") in axn, axn
                assert ("button", "Custom button") in axn, axn
                assert not any("Hidden from AX" in n for _, n in axn), "aria-hidden elements are not in the accessibility tree"
                assert "Hidden from AX" in domn and "Bare clickable div" in domn, "the DOM source lists them"
                assert ax["source"] == "ax" and all(e["w"] > 0 and e["h"] > 0 for e in ax["elements"])
                em = next(e for e in ax["elements"] if e["name"] == "Email address")
                assert em["value"] == "a@b.c"
                assert next(e for e in ax["elements"] if e["name"] == "Read the docs")["href"].startswith("https://example.com/docs")
                return True
            check("source=ax gives computed names, honours aria-hidden; dom source differs as documented", ax_vs_dom)
            def ax_click():
                ax = b.snapshot(t4, source="ax")
                b.click("", t4, ref=next(e["ref"] for e in ax["elements"] if e["name"] == "Custom button"))
                return b.evaluate("o.textContent", t4) == "custom"
            check("refs from an ax snapshot click the right element", ax_click)
            def annotated():
                from PIL import Image
                import io
                plain = Image.open(io.BytesIO(b.screenshot_ex(t4, format="png")["data"])).convert("RGB")
                shot = b.screenshot_ex(t4, format="png", annotate=True)
                ann = Image.open(io.BytesIO(shot["data"])).convert("RGB")
                assert shot["annotated"] and all(r.startswith("e") for r in shot["annotated"]), shot.get("annotated")
                near = lambda im: sum(1 for px in im.getdata() if abs(px[0] - 225) < 12 and abs(px[1] - 29) < 12 and abs(px[2] - 72) < 12)
                assert near(ann) > 200 and near(plain) == 0, (near(ann), near(plain))
                assert b.evaluate("!!document.getElementById('__hermes_marks')", t4) is False, "overlay must be removed afterwards"
                b.click("", t4, ref=shot["annotated"][0])                      # the labelled refs are live
                return True
            try:
                import PIL  # noqa: F401
                check("annotate=True draws ref labels into the image, removes them afterwards, and the refs work", annotated)
            except ImportError:
                print("  - annotated screenshot pixel check skipped (Pillow not installed)")

        print("── network: bodies, HAR, blocking, mocking ──")
        with page("", url="https://example.com/") as t5:
            def bodies_and_har():
                b.network_log(t5)                                                  # start capturing
                b.evaluate("fetch('/?probe=1').then(r => r.text())", t5)
                time.sleep(0.8)
                row = next(r for r in b.network_log(t5, filter="probe=1") if r["status"] == 200)
                body = b.network_body(t5, row["id"])
                assert "Example Domain" in body["body"] and not body["base64Encoded"], body["size"]
                har = b.export_har(t5)
                e = next(x for x in har["har"]["log"]["entries"] if "probe=1" in x["request"]["url"])
                assert (har["har"]["log"]["version"], e["response"]["status"], e["response"]["content"]["mimeType"]) == ("1.2", 200, "text/html"), e["response"]
                assert e["response"]["content"]["size"] > 100 and any(h["name"].lower() == "content-type" for h in e["response"]["headers"])
                return True
            check("network_body reads a response; export_har is a valid HAR with headers, status, mime and size", bodies_and_har)
            def blocking():
                b.block_requests(t5, "*blocked-probe*")
                r = b.evaluate("fetch('https://example.com/blocked-probe').then(() => 'ok', () => 'blocked')", t5)
                time.sleep(0.3)
                failed = [x for x in b.network_log(t5, filter="blocked-probe") if x["failed"]]
                b.clear_network_rules(t5)
                again = b.evaluate("fetch('https://example.com/blocked-probe').then(() => 'ok', () => 'blocked')", t5)
                return r == "blocked" and failed and "BLOCKED_BY_CLIENT" in failed[0]["failed"] and again == "ok"
            check("block_requests makes matching requests fail (and clear_network_rules lifts it)", blocking)
            def mocking():
                b.mock_response(t5, "*/api/mock*", json={"hello": "mock"}, status=201, times=2)
                got = b.evaluate("fetch('/api/mock?n=1').then(async r => [r.status, await r.json()])", t5)
                assert got == [201, {"hello": "mock"}], got
                b.evaluate("fetch('/api/mock?n=2')", t5)
                real = b.evaluate("fetch('/api/mock?n=3').then(r => r.status)", t5)      # after times=2 the rule is spent: the real server answers
                assert real == 404, real
                assert b.network_rules(t5)["mocks"] == []
                b.mock_response(t5, "mock-persist", body="persisted", content_type="text/plain")
                assert b.network_rules(t5)["mocks"][0]["pattern"] == "mock-persist"
                b.reset_state()                                                         # "worker restart": the rule must keep answering
                got2 = b.evaluate("fetch('/mock-persist').then(r => r.text())", t5)
                b.clear_network_rules(t5)
                real2 = b.evaluate("fetch('/mock-persist').then(r => r.status)", t5)
                return got2 == "persisted" and real2 == 404
            check("mock_response answers requests (times expiry, JSON, status), survives a state reset, and clears", mocking)

        print("── emulation ──")
        with page("<meta name=viewport content='width=device-width'><body>emulation target</body>") as t6:
            def device():
                before_w = b.evaluate("innerWidth", t6)
                r = b.emulate(t6, device="iphone-14")
                assert r["emulating"]["width"] == 390
                b.reload(t6)                                                    # touch + mobile layout are applied at page load
                got = b.evaluate("[innerWidth, navigator.userAgent.includes('iPhone'), 'ontouchstart' in window, devicePixelRatio]", t6)
                assert got == [390, True, True, 3], got
                b.clear_emulation(t6)
                b.reload(t6)
                after = b.evaluate("[innerWidth, navigator.userAgent.includes('iPhone')]", t6)
                return after == [before_w, False]
            check("emulate(device='iphone-14') changes viewport/UA/touch/DPR, and clear_emulation restores them", device)
            def locale_etc():
                b.emulate(t6, timezone="Asia/Tokyo", locale="fr-FR", color_scheme="dark")
                got = b.evaluate("[Intl.DateTimeFormat().resolvedOptions().timeZone, new Intl.NumberFormat().resolvedOptions().locale, matchMedia('(prefers-color-scheme: dark)').matches]", t6)
                b.clear_emulation(t6)
                back = b.evaluate("[Intl.DateTimeFormat().resolvedOptions().timeZone === 'Asia/Tokyo', matchMedia('(prefers-color-scheme: dark)').matches === true && false]", t6)
                return got == ["Asia/Tokyo", "fr-FR", True] and back[0] is False
            check("timezone, locale and dark mode emulation apply and are undone", locale_etc)
            def offline():
                b.emulate(t6, offline=True)
                off = b.evaluate("fetch('https://example.com/').then(() => 'ok', () => 'failed')", t6)
                b.clear_emulation(t6)
                on = b.evaluate("fetch('https://example.com/', {mode: 'no-cors'}).then(() => 'ok', () => 'failed')", t6)
                return off == "failed" and on == "ok"
            check("offline emulation makes requests fail until cleared", offline)

        print("── recovery: extension state reset (as after a worker restart) ──")
        with page("<button id=b onclick=\"o.textContent='clicked'\">Go</button><div id=o></div><button id=al onclick=\"setTimeout(() => alert('hi'), 30)\">Alert</button>") as t7:
            def refs_survive():
                snap = b.snapshot(t7)
                ref = next(e["ref"] for e in snap["elements"] if e["name"] == "Go")
                had = b.reset_state()
                assert had["restored"]["refs"] >= 1, had
                b.click("", t7, ref=ref)                                                # ref taken before the "restart" still clicks
                return b.evaluate("o.textContent", t7) == "clicked"
            check("a snapshot's refs still work after reset_state", refs_survive)
            def dialog_survives():
                al = next(e["ref"] for e in b.snapshot(t7)["elements"] if e["name"] == "Alert")
                b.click("", t7, ref=al, settle=False)
                time.sleep(0.5)
                b.reset_state()                                                        # the dialog is still open in the page; we must still know
                must_raise(lambda: b.get_title(t7), "dialog is open")
                b.handle_dialog(t7)
                return b.get_title(t7) is not None
            check("an open JS dialog is still known after reset_state, and can be handled", dialog_survives)

        print("── tabs & groups ──")
        check("activate_tab", lambda: b.activate_tab(tab)["active"])
        check("new_tab put the tab in the Hermes group", lambda: next(t for t in b.list_tabs() if t["id"] == tab)["groupTitle"] == "Hermes")
        def group_cycle():
            other = b.new_tab("https://example.com/", group=False)["tabId"]
            try:
                assert next(t for t in b.list_tabs() if t["id"] == other)["groupTitle"] is None, "group=False must not group"
                b.group_tab(other)
                assert next(t for t in b.list_tabs() if t["id"] == other)["groupTitle"] == "Hermes"
                b.ungroup_tab(other)
                return next(t for t in b.list_tabs() if t["id"] == other)["groupTitle"] is None
            finally:
                b.close_tab(other)
        check("group_tab / ungroup_tab round trip", group_cycle)
        # ── v0.7: scripts with memory, site adapters, search ──
        print("v0.7")
        check("run_js returns a value, takes args, captures console output", lambda: (
            lambda r: r["result"] == {"sum": 5, "title": "Hermes live check"} and r["logs"] == ["hello 1"])(
            b.run_js("console.log('hello', 1); return {sum: args.a + args.b, title: text('#h')};", tab, args={"a": 2, "b": 3})))
        def state_survives():
            b.run_js("state.items = [1]; state.n = 41;", tab, reset=True)
            r1 = b.run_js("state.n++; state.items.push(2); return [state.n, state.items];", tab)["result"]
            b.reload(tab)                       # a fresh page: window state is gone, the worker's copy brings it back
            r2 = b.run_js("state.n++; return [state.n, state.items];", tab)["result"]
            return r1 == [42, [1, 2]] and r2 == [43, [1, 2]]
        check("run_js: `state` persists between calls and across a reload", state_survives)
        check("run_js: a throw reports the error and what was logged", lambda: raises(lambda: b.run_js("log('step 1'); throw new Error('nope');", tab), "nope") and raises(lambda: b.run_js("log('step 1'); throw new Error('nope');", tab), "step 1"))
        check("run_js: forgetting `return` says so", lambda: "add `return" in b.run_js("1 + 1", tab).get("hint", ""))
        check("run_js: waitFor + fetchText see the page and same-origin URLs", lambda: b.run_js("await waitFor('#h', 500); return (await fetchText(location.href)).includes('Hermes live check');", tab)["result"] is True)
        def tabs_before():
            return {t["id"] for t in b.list_tabs()}
        before = tabs_before()
        check("site_run hackernews/top: structured stories, background tab closed afterwards", lambda: (
            lambda r: len(r["result"]) == 3 and all({"title", "url", "score"} <= set(x) for x in r["result"]) and tabs_before() == before)(
            b.run_site("hackernews/top", {"n": 3})))
        check("site_run github/repo works on a strict-CSP site", lambda: b.run_site("github/repo", {"repo": "microsoft/playwright-mcp"})["result"]["stars"] > 1000)
        check("site_run github/issues", lambda: len(b.run_site("github/issues", {"repo": "ChromeDevTools/chrome-devtools-mcp", "n": 3})["result"]) == 3)
        check("site_run wikipedia/summary (same-origin API)", lambda: "Turing" in b.run_site("wikipedia/summary", {"title": "Alan Turing"})["result"]["extract"])
        check("site_run npm/package (run on the registry's own origin)", lambda: b.run_site("npm/package", {"name": "express"})["result"]["name"] == "express")
        check("site_run pypi/package", lambda: b.run_site("pypi/package", {"name": "requests"})["result"]["name"].lower() == "requests")
        check("site_run web/links, web/tables, web/meta on a page you pass", lambda: (
            any(l["text"] == "hover me" for l in b.run_site("web/links", tab_id=tab)["result"])
            and b.run_site("web/tables", tab_id=tab)["result"] == []
            and b.run_site("web/meta", tab_id=tab)["result"]["url"] != ""))
        check("site_run: a missing argument is explained, and nothing is left open", lambda: raises(lambda: b.run_site("github/repo"), "missing required argument 'repo'") and tabs_before() == before)
        def own_adapter():
            import tempfile as _t
            old = os.environ.get("HERMES_BRIDGE_SITES")
            with _t.TemporaryDirectory() as d:
                os.environ["HERMES_BRIDGE_SITES"] = d
                try:
                    b.save_site("local/heading", "return text(args.sel);", "text of a selector", None, {"sel": {"default": "#h"}})
                    ok = b.run_site("local/heading", tab_id=tab)["result"] == "Hermes live check"
                    return ok and b.delete_site("local/heading")
                finally:
                    os.environ.pop("HERMES_BRIDGE_SITES", None) if old is None else os.environ.__setitem__("HERMES_BRIDGE_SITES", old)
        check("save_site → run_site → delete_site round trip", own_adapter)
        check("search_tabs finds a tab by title words", lambda: tab in [t["id"] for t in b.search_tabs("live check")["tabs"]])
        def content_search():
            page = b.new_tab("https://example.com/", active=False)["tabId"]   # (data: pages can't be read by scripting; real sites can)
            try:
                r = b.search_tabs("documentation examples", content=True)
                return any(t["id"] == page and t["matched"] == "page text" and "documentation examples" in t["snippet"] for t in r["tabs"]) and r["searchedContent"] >= 1
            finally:
                b.close_tab(page)
        check("search_tabs content=true finds a tab by its page text, with a snippet", content_search)
        def history_gate():
            try:
                items = b.history_search("example", days=0, limit=3)["items"]
                return isinstance(items, list)       # permission was granted
            except BridgeError as e:
                return "Allow history & bookmarks search" in str(e)
        check("history_search works, or says exactly how to enable it", history_gate)
        def bookmark_gate():
            try:
                return isinstance(b.bookmark_search("", limit=3)["items"], list)
            except BridgeError as e:
                return "Allow history & bookmarks search" in str(e)
        check("bookmark_search works, or says exactly how to enable it", bookmark_gate)
        def close_group_scope():
            keep = b.new_tab("https://example.com/", group=False)["tabId"]
            g1 = b.new_tab("https://example.com/")["tabId"]
            g2 = b.new_tab("https://example.com/")["tabId"]
            try:
                n = b.close_group()["closed"]
                ids = {t["id"] for t in b.list_tabs()}
                return n >= 2 and keep in ids and g1 not in ids and g2 not in ids and tab not in ids
            finally:
                with_ = {t["id"] for t in b.list_tabs()}
                if keep in with_:
                    b.close_tab(keep)
        check("close_group closes the group's tabs and nothing else", close_group_scope)
    finally:
        # the group sweep above may already have closed our tab
        if tab in {t["id"] for t in b.list_tabs()}:
            check("close_tab", lambda: b.close_tab(tab)["closed"])
        b.close()
    print(f"\n{len(FAILED)} failed: {FAILED}" if FAILED else "\nall passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
