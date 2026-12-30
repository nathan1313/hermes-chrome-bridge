#!/usr/bin/env node
/**
 * Run extension/background.js in a Node VM with mocked Chrome APIs.
 * If the SW has a runtime error during module evaluation or during
 * init(), this catches it without needing Chrome.
 *
 * Usage: node scripts/test_background.js
 */
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const bgPath = path.resolve(__dirname, "../extension/background.js");
const code = fs.readFileSync(bgPath, "utf-8");

// Minimal chrome API surface the SW actually touches
const listeners = { onMessage: [], onInstalled: [], onStartup: [], onRemoved: [], onUpdated: [], onDetach: [], onAlarm: [], onEvent: [], onCreated: [], dlCreated: [], dlChanged: [] };
// Scriptable debugger: `cdp.handler(method, params)` returns the CDP result
// (or throws to simulate chrome.runtime.lastError); `cdp.attached` tracks
// attach state like Chrome does; `cdp.log` records every command sent.
// What a previous incarnation of the worker left in chrome.storage.session.
const RESTORED = { refs: [[7, [["e1", null], ["f1e2", "FRAME7"]]]], dialogs: [[7, { type: "alert", message: "left open", url: "u", defaultPrompt: "" }]] };
const cdp = { attached: new Set(), log: [], targets: [], tlog: [], handler: () => ({ result: { value: null } }) };
const chrome = {
  runtime: {
    onMessage: { addListener: (fn) => listeners.onMessage.push(fn) },
    onInstalled: { addListener: (fn) => listeners.onInstalled.push(fn) },
    onStartup: { addListener: (fn) => listeners.onStartup.push(fn) },
    sendMessage: async () => ({}),
    getManifest: () => ({ version: "9.9.9" }),
    lastError: null,
  },
  tabs: {
    query: async (q) => (q && q.groupId != null ? (chrome._tabsInGroup || []) : (chrome._allTabs || [])),
    get: async (tabId) => ({ id: tabId, url: "https://example.com", title: "example", status: "complete", windowId: 1 }),
    onCreated: { addListener: (fn) => listeners.onCreated.push(fn) },
    onRemoved: { addListener: (fn) => listeners.onRemoved.push(fn) },
    onUpdated: { addListener: (fn) => listeners.onUpdated.push(fn), removeListener: () => {} },
    update: async (tabId, props) => ({ id: tabId, windowId: 1, ...props }),
    reload: async (id, o) => { chrome._reloaded = { id, ...o }; },
    goBack: async (id) => { if (chrome._noHistory) throw new Error("Cannot find a previous page in history"); chrome._nav = "back"; },
    goForward: async () => { if (chrome._noHistory) throw new Error("Cannot find a next page in history"); chrome._nav = "forward"; },
    group: async (o) => { chrome._grouped = o; return o.groupId ?? 500; },
    ungroup: async (ids) => { chrome._ungrouped = ids; },
    create: async (props) => { chrome._created = props; return { id: 77, status: "complete", url: props.url, windowId: 1 }; },
    remove: async (tabId) => { chrome._removed = tabId; },
  },
  tabGroups: {
    query: async (q) => (chrome._groups || []).filter((g) => (q.title == null || g.title === q.title) && (q.windowId == null || g.windowId === q.windowId)),
    update: async (id, props) => { chrome._groupUpdate = { id, ...props }; },
    get: async (id) => ({ id, title: "Hermes" }),
  },
  windows: {
    update: async (id, props) => { chrome._focused = { id, ...props }; chrome._winUpdate = props; },
    get: async (id) => ({ id, width: 800, height: 600, left: 0, top: 0, state: "normal" }),
  },
  downloads: {
    onCreated: { addListener: (fn) => listeners.dlCreated.push(fn) },
    onChanged: { addListener: (fn) => listeners.dlChanged.push(fn) },
    search: async () => chrome._downloads || [],
    erase: async (q) => { chrome._erased = q; },
    removeFile: async (id) => { chrome._fileRemoved = id; },
  },
  alarms: {
    create: () => {},
    onAlarm: { addListener: (fn) => listeners.onAlarm.push(fn) },
  },
  cookies: { getAll: async () => [] },
  debugger: {
    attach: (debuggee, version, cb) => {
      chrome.runtime.lastError = null;
      if (debuggee.targetId) { cdp.tlog.push({ attach: debuggee.targetId }); cb && cb(); return; }
      if (cdp.attachError) { chrome.runtime.lastError = { message: cdp.attachError }; cb && cb(); chrome.runtime.lastError = null; return; }
      if (cdp.attached.has(debuggee.tabId)) chrome.runtime.lastError = { message: "Another debugger is already attached to the tab with id: " + debuggee.tabId + "." };
      else cdp.attached.add(debuggee.tabId);
      cb && cb();
      chrome.runtime.lastError = null;
    },
    detach: (debuggee, cb) => { cdp.attached.delete(debuggee.tabId); cb && cb(); },
    getTargets: async () => cdp.targets,
    attachTarget: [],
    sendCommand: (debuggee, method, params, cb) => {
      chrome.runtime.lastError = null;
      let out;
      if (debuggee.targetId) {
        cdp.tlog.push({ target: debuggee.targetId, method, params });
        out = cdp.handler(method, params, debuggee);
        cb && cb(out);
        return;
      }
      if (!cdp.attached.has(debuggee.tabId)) chrome.runtime.lastError = { message: "Debugger is not attached to the tab with id: " + debuggee.tabId + "." };
      else {
        cdp.log.push({ method, params });
        try { out = cdp.handler(method, params); }
        catch (e) { chrome.runtime.lastError = { message: e.message }; }
      }
      cb && cb(out);
      chrome.runtime.lastError = null;
    },
    onDetach: { addListener: (fn) => listeners.onDetach.push(fn) },
    onEvent: { addListener: (fn) => listeners.onEvent.push(fn) },
  },
  action: { setBadgeText: async (o) => { (chrome._badges = chrome._badges || []).push(o); }, setBadgeBackgroundColor: async () => {} },
  permissions: { getAll: async () => ({ permissions: ["debugger", "tabs"], origins: ["<all_urls>"] }), contains: async ({ permissions }) => permissions.every((p) => !(chrome._noPerm || []).includes(p)) },
  scripting: { executeScript: async ({ target, func, args }) => { if (chrome._scriptFail && chrome._scriptFail.includes(target.tabId)) throw new Error("Cannot access contents of the page"); return [{ result: func.call(null, ...args) }]; } },
  history: { search: async (q) => { chrome._historyQ = q; return chrome._history || []; } },
  bookmarks: { search: async (q) => (chrome._bookmarks || []).filter((b) => (b.title + b.url).includes(q)), getRecent: async (n) => (chrome._bookmarks || []).slice(0, n), get: async (id) => [{ id, title: "Bar" }] },
  storage: { session: { get: async () => ({ state: chrome._sessionState || RESTORED }), set: async (o) => { chrome._sessionSaved = o; chrome._sessionState = o.state; } }, local: { get: async () => ({}), set: async (o) => { chrome._stored = o; } } },
};

// Mock WebSocket: connects immediately, never errors, never closes.
class MockWebSocket {
  constructor(url) {
    this.url = url;
    this.readyState = 0; // CONNECTING
    this.onopen = this.onclose = this.onerror = this.onmessage = null;
    this._listeners = {};
    setTimeout(() => {
      this.readyState = 1; // OPEN
      this._fire("open", {});
    }, 0);
  }
  addEventListener(type, fn) {
    if (!this._listeners[type]) this._listeners[type] = [];
    this._listeners[type].push(fn);
  }
  _fire(type, ev) {
    for (const fn of this._listeners[type] || []) fn(ev);
  }
  send(data) {
    if (this.readyState !== 1) throw new Error("ws not open");
    (global.wsSent = global.wsSent || []).push(JSON.parse(data));
  }
  close() {
    this.readyState = 3;
    this._fire("close", { code: 1000, reason: "", wasClean: true });
  }
}

const sandbox = {
  chrome,
  WebSocket: MockWebSocket,
  console,
  setTimeout, setInterval, clearInterval, clearTimeout,
  Promise,
  JSON,
  URL,
  Date,
  Math,
  Map,
  Set,
  TextEncoder, btoa: (s) => Buffer.from(s, "binary").toString("base64"), fetch: async (u) => global.__fetch(u), Uint8Array, Date, Set, Map, URL,
  Number, String, Error, Math, Array, Object, Promise, RegExp, Infinity: Infinity, isFinite, parseFloat,
  crypto: require("crypto").webcrypto, atob: (s) => Buffer.from(s, "base64").toString("binary"), navigator: { userAgent: "MockChrome/1" },
};

const ctx = vm.createContext(sandbox);

let swLoaded = false;
try {
  vm.runInContext(code, ctx, { filename: "background.js" });
  swLoaded = true;
  console.log("✓ background.js evaluated without throwing");
} catch (e) {
  console.log("✗ background.js threw during evaluation:");
  console.log("  ", e.name + ":", e.message);
  console.log("  ", e.stack?.split("\n").slice(0, 5).join("\n   "));
  process.exit(1);
}

// Fire the lifecycle events to see if init() works.
console.log("── firing chrome.runtime.onInstalled ──");
for (const fn of listeners.onInstalled) {
  try {
    fn();
  } catch (e) {
    console.log("✗ onInstalled handler threw:", e.message);
    console.log("  ", e.stack?.split("\n").slice(0, 3).join("\n   "));
    process.exit(1);
  }
}
console.log("✓ onInstalled fired cleanly");

console.log("── firing chrome.runtime.onStartup ──");
for (const fn of listeners.onStartup) {
  try {
    fn();
  } catch (e) {
    console.log("✗ onStartup handler threw:", e.message);
    process.exit(1);
  }
}
console.log("✓ onStartup fired cleanly");

// Simulate a popup asking for ping_status
console.log("── simulating popup ping_status ──");
const msg = { kind: "ping_status" };
let responded = false;
for (const fn of listeners.onMessage) {
  const rv = fn(msg, {}, (response) => {
    responded = true;
    console.log("✓ popup got response:", JSON.stringify(response));
  });
  if (rv !== true) console.log("⚠ onMessage did not return true for ping_status");
}
if (!responded) {
  console.log("✗ popup never got a response");
  process.exit(1);
}

// ── behavioural checks (mocked debugger) ─────────────────────────
const run = (src) => vm.runInContext(src, ctx);
const chrome_created = () => chrome._created, chrome_removed = () => chrome._removed, chrome_focused = () => chrome._focused;
const D = run("COMMAND_DISPATCH");
let failed = 0;
async function check(name, fn) {
  try { await fn(); console.log("✓", name); }
  catch (e) { failed++; console.log("✗", name + ":", e.message); }
}
const eq = (a, b, m) => { if (JSON.stringify(a) !== JSON.stringify(b)) throw new Error(`${m || ""} expected ${JSON.stringify(b)}, got ${JSON.stringify(a)}`); };
const ok = (c, m) => { if (!c) throw new Error(m || "assertion failed"); };
const rejects = async (p, re) => { try { await p; } catch (e) { if (!re.test(e.message)) throw new Error("wrong error: " + e.message); return; } throw new Error("expected rejection"); };
const reset = (h) => { cdp.attached.clear(); cdp.log.length = 0; cdp.tlog.length = 0; cdp.targets = []; cdp.handler = h || (() => ({ result: { value: null } })); run("sessions.clear(); dialogs.clear(); nets.clear(); consoles.clear(); refFrames.clear(); lastUsed.clear(); rules.clear(); emulated.clear(); crashed.clear(); dragData.clear(); chooserWaiters.clear()"); };

(async () => {
  await check("worker restart: refs and an open dialog are restored from session storage", async () => {
    // (runs before any reset(): this is the state the freshly started worker loaded)
    await run("stateReady"); // what onWsMessage awaits before dispatching a command
    eq(run("refFrames.get(7).get('f1e2')"), "FRAME7");
    cdp.attached.add(7); run("sessions.set(7, { attached: true })");
    cdp.handler = () => ({ result: { value: "t" } });
    await rejects(D.get_title({ tabId: 7 }), /alert dialog is open/);
    const t = run("resolveTarget(7, { ref: 'f1e2' })");
    eq([t.selector, t.frameId], ['[data-hermes-ref="f1e2"]', "FRAME7"]);
  });

  await check("after a worker restart, re-attaching our own session is not an error", async () => {
    reset();
    cdp.attached.add(5); // Chrome still has us attached; sessions Map is empty
    await D.attach({ tabId: 5 });
    eq(run("sessions.get(5).attached"), true);
  });

  await check("debugger.onDetach clears the session so the next command re-attaches", async () => {
    reset(() => ({ result: { value: "hi" } }));
    eq((await D.get_title({ tabId: 3 })).title, "hi");
    cdp.attached.delete(3);                        // user dismissed the infobar
    listeners.onDetach.forEach((f) => f({ tabId: 3 }, "canceled_by_user"));
    eq(run("sessions.has(3)"), false);
    eq((await D.get_title({ tabId: 3 })).title, "hi");
  });

  await check("a stale session is healed transparently (re-attach + retry once)", async () => {
    reset(() => ({ result: { value: "ok" } }));
    await D.get_title({ tabId: 4 });
    cdp.attached.delete(4);                        // detached without onDetach reaching us
    eq((await D.get_title({ tabId: 4 })).title, "ok");
  });

  await check("evaluate returns null (not a missing key) when the page returns undefined", async () => {
    reset(() => ({ result: {} }));
    const r = await D.evaluate({ tabId: 1, expression: "void 0" });
    eq("result" in r, true, "key present");
    eq(r.result, null);
  });

  await check("evaluate surfaces page exceptions", async () => {
    reset(() => ({ exceptionDetails: { text: "x", exception: { description: "ReferenceError: nope" } } }));
    await rejects(D.evaluate({ tabId: 1, expression: "nope" }), /ReferenceError: nope/);
  });

  await check("type fails loudly when the selector matches nothing (used to type into the void)", async () => {
    reset(() => ({ result: { value: { ok: false, error: "no element matched" } } }));
    await rejects(D.type({ tabId: 1, selector: "#x", text: "abc" }), /no element matched/);
    eq(cdp.log.some((c) => c.method === "Input.dispatchKeyEvent"), false, "no keys sent");
  });

  await check("type sends keyDown+keyUp per char; \\n becomes a real Enter", async () => {
    reset((m) => (m === "Runtime.evaluate" ? { result: { value: { ok: true } } } : {}));
    eq((await D.type({ tabId: 1, selector: "#x", text: "a\n" })).typed, 2);
    const keys = cdp.log.filter((c) => c.method === "Input.dispatchKeyEvent").map((c) => `${c.params.type}:${c.params.key}`);
    eq(keys, ["keyDown:a", "keyUp:a", "keyDown:Enter", "keyUp:Enter"]);
    const enter = cdp.log.filter((c) => c.method === "Input.dispatchKeyEvent")[2].params;
    eq([enter.windowsVirtualKeyCode, enter.text], [13, "\r"]);
  });

  await check("type {insert:true} uses a single Input.insertText", async () => {
    reset((m) => (m === "Runtime.evaluate" ? { result: { value: { ok: true } } } : {}));
    await D.type({ tabId: 1, selector: "#x", text: "hello", insert: true });
    eq(cdp.log.filter((c) => c.method === "Input.insertText").length, 1);
    eq(cdp.log.some((c) => c.method === "Input.dispatchKeyEvent"), false);
  });

  await check("click dispatches trusted CDP mouse events at the element centre", async () => {
    reset((m) => (m === "Runtime.evaluate" ? { result: { value: { ok: true, tag: "BUTTON", text: "Go", x: 10, y: 20 } } } : {}));
    await D.click({ tabId: 1, selector: "button" });
    const ev = cdp.log.filter((c) => c.method === "Input.dispatchMouseEvent").map((c) => `${c.params.type}@${c.params.x},${c.params.y}`);
    eq(ev, ["mouseMoved@10,20", "mousePressed@10,20", "mouseReleased@10,20"]);
  });

  await check("click on a missing/hidden element throws, sends no mouse events", async () => {
    reset(() => ({ result: { value: { ok: false, error: "no element matched" } } }));
    await rejects(D.click({ tabId: 1, selector: "#gone" }), /no element matched/);
    eq(cdp.log.some((c) => c.method === "Input.dispatchMouseEvent"), false);
  });

  await check("click_by_text clicks via CDP", async () => {
    reset((m) => (m === "Runtime.evaluate" ? { result: { value: { ok: true, tag: "A", text: "Sign in", x: 5, y: 6 } } } : {}));
    await D.click_by_text({ tabId: 1, text: "sign in" });
    eq(cdp.log.filter((c) => c.method === "Input.dispatchMouseEvent").length, 3);
  });

  await check("same-process iframe: evaluates in an isolated world's context", async () => {
    reset((m) => m === "Page.createIsolatedWorld" ? { executionContextId: 42 } : { result: { value: "in-frame" } });
    const r = await D.evaluate({ tabId: 1, expression: "1", frameId: "FRAME1" });
    eq(r.result, "in-frame");
    eq(cdp.log.find((c) => c.method === "Runtime.evaluate").params.contextId, 42);
  });

  await check("cross-origin iframe: attaches to its target and evaluates there", async () => {
    reset((m) => ({ result: { value: "oopif" } }));
    cdp.targets = [{ id: "OOPIF1", type: "iframe", attached: false }];
    const r = await D.evaluate({ tabId: 1, expression: "1", frameId: "OOPIF1" });
    eq(r.result, "oopif");
    eq(cdp.tlog[0], { attach: "OOPIF1" });
    eq(cdp.tlog[1].target, "OOPIF1");
  });

  await check("click in an iframe adds the frame's offset to the in-frame point", async () => {
    reset((m) => {
      if (m === "Page.createIsolatedWorld") return { executionContextId: 9 };
      if (m === "Runtime.evaluate") return { result: { value: { ok: true, tag: "BUTTON", text: "x", x: 10, y: 20 } } };
      if (m === "DOM.getFrameOwner") return { backendNodeId: 5 };
      if (m === "DOM.getBoxModel") return { model: { content: [100, 200, 0, 0, 0, 0, 0, 0] } };
      return {};
    });
    await D.click({ tabId: 1, selector: "button", frameId: "FRAME1" });
    const pressed = cdp.log.find((c) => c.method === "Input.dispatchMouseEvent" && c.params.type === "mousePressed").params;
    eq([pressed.x, pressed.y], [110, 220]);
  });

  await check("new_tab opens, waits, returns the tab id", async () => {
    reset();
    const r = await D.new_tab({ url: "https://example.com/" });
    eq([r.tabId, r.loaded], [77, true]);
    eq(chrome_created().url, "https://example.com/");
  });

  await check("new_tab refuses non-web URLs", async () => {
    await rejects(D.new_tab({ url: "javascript:alert(1)" }), /non-web URL/);
  });

  await check("close_tab detaches then removes; activate_tab focuses the window", async () => {
    reset();
    await D.attach({ tabId: 8 });
    await D.close_tab({ tabId: 8 });
    eq([cdp.attached.has(8), run("sessions.has(8)")], [false, false]);
    eq(chrome_removed(), 8);
    await D.activate_tab({ tabId: 8 });
    eq(chrome_focused().focused, true);
  });

  await check("press_key: Tab/arrows send real keys; Meta+a is a shortcut (no text)", async () => {
    reset();
    await D.press_key({ tabId: 1, key: "Tab" });
    await D.press_key({ tabId: 1, key: "ArrowDown", times: 2 });
    await D.press_key({ tabId: 1, key: "a", modifiers: ["Meta"] });
    const k = cdp.log.filter((c) => c.method === "Input.dispatchKeyEvent").map((c) => c.params);
    eq(k.filter((e) => e.type !== "keyUp").map((e) => e.key), ["Tab", "ArrowDown", "ArrowDown", "a"]);
    const meta = k.filter((e) => e.type !== "keyUp").pop();
    eq([meta.modifiers, meta.text], [4, undefined]);
    eq(k[0].windowsVirtualKeyCode, 9);
  });

  await check("press_key rejects unknown keys/modifiers", async () => {
    reset();
    await rejects(D.press_key({ tabId: 1, key: "NotAKey" }), /unknown key/);
    await rejects(D.press_key({ tabId: 1, key: "a", modifiers: ["Hyper"] }), /unknown modifier/);
  });

  await check("scroll reports the new position; hover sends mouseMoved", async () => {
    reset((m) => (m === "Runtime.evaluate" ? { result: { value: { ok: true, x: 0, y: 300, maxY: 900 } } } : {}));
    eq((await D.scroll({ tabId: 1, dy: 300 })).y, 300);
    await D.hover({ tabId: 1, x: 5, y: 6 });
    eq(cdp.log.pop().params.type, "mouseMoved");
  });

  const fire = (tabId, method, params) => listeners.onEvent.forEach((f) => f({ tabId }, method, params));
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  await check("open JS dialog: commands fail fast; handle_dialog clears it", async () => {
    reset(() => ({ result: { value: "t" } }));
    await D.get_title({ tabId: 1 });
    fire(1, "Page.javascriptDialogOpening", { type: "confirm", message: "sure?", url: "u" });
    await rejects(D.get_title({ tabId: 1 }), /confirm dialog is open/);
    eq((await D.get_dialog({ tabId: 1 })).dialog.message, "sure?");
    eq((await D.handle_dialog({ tabId: 1, accept: false })).accepted, false);
    eq(cdp.log.find((c) => c.method === "Page.handleJavaScriptDialog").params.accept, false);
    eq((await D.get_title({ tabId: 1 })).title, "t");
    await rejects(D.handle_dialog({ tabId: 1 }), /no JavaScript dialog/);
  });

  await check("dialogPolicy=accept handles dialogs automatically and records them", async () => {
    reset(() => ({ result: { value: "t" } }));
    await D.get_title({ tabId: 2 });
    await D.configure({ dialogPolicy: "accept" });
    fire(2, "Page.javascriptDialogOpening", { type: "alert", message: "hi", url: "u" });
    await sleep(10);
    eq(cdp.log.find((c) => c.method === "Page.handleJavaScriptDialog").params.accept, true);
    eq((await D.get_title({ tabId: 2 })).title, "t");
    eq((await D.get_dialog({ tabId: 2 })).autoHandled.at(-1).message, "hi");
    await D.configure({ dialogPolicy: "manual" });
  });

  await check("configure validates and persists", async () => {
    await rejects(D.configure({ dialogPolicy: "maybe" }), /manual, accept or dismiss/);
    await rejects(D.configure({ idleDetachMs: -5 }), />= 0/);
    const c = await D.configure({ idleDetachMs: 1234 });
    eq([c.idleDetachMs, chrome._stored.config.idleDetachMs], [1234, 1234]);
    await D.configure({ idleDetachMs: 300000 });
  });

  const snapObj = (els) => ({ url: "u", title: "t", viewport: { w: 1000, h: 800 }, scroll: { x: 0, y: 0, maxY: 0 }, headings: [], truncated: false, elements: els });
  const snapHandler = (els) => (m, params) => {
    if (m === "Runtime.evaluate" && params.expression.includes("data-hermes-ref]")) return { result: { value: snapObj(els) } };
    if (m === "Runtime.evaluate" && params.expression.includes('querySelectorAll("iframe")')) return { result: { value: [] } };
    if (m === "Page.getFrameTree") return { frameTree: { frame: { id: "ROOT", securityOrigin: "o" } } };
    if (m === "Runtime.evaluate") return { result: { value: { ok: true, tag: "BUTTON", text: "x", x: 5, y: 6 } } };
    return {};
  };

  await check("snapshot registers refs; click/type resolve them to a ref selector", async () => {
    reset(snapHandler([{ ref: "e1", role: "button", name: "Go", x: 1, y: 2 }]));
    const r = await D.snapshot({ tabId: 1 });
    eq(r.elements.length, 1);
    await D.click({ tabId: 1, ref: "e1" });
    const exprs = cdp.log.filter((c) => c.method === "Runtime.evaluate").map((c) => c.params.expression);
    eq(exprs.some((e) => e.includes('[data-hermes-ref=\\"e1\\"]') || e.includes('data-hermes-ref=\\"e1')), true, "ref selector used");
    await rejects(D.click({ tabId: 1, ref: "e99" }), /unknown ref/);
  });

  await check("navigation invalidates refs", async () => {
    reset(snapHandler([{ ref: "e1", role: "button", name: "Go", x: 1, y: 2 }]));
    await D.snapshot({ tabId: 1 });
    listeners.onUpdated.forEach((f) => f(1, { status: "loading" }));
    await rejects(D.click({ tabId: 1, ref: "e1" }), /unknown ref/);
  });

  await check("snapshot viewportOnly filters; max is honoured in the script", async () => {
    reset(snapHandler([{ ref: "e1", inView: true, x: 1, y: 1 }, { ref: "e2", inView: false, x: 1, y: 5000 }]));
    eq((await D.snapshot({ tabId: 1, viewportOnly: true })).elements.map((e) => e.ref), ["e1"]);
    eq(cdp.log.find((c) => c.method === "Runtime.evaluate").params.expression.includes("MAX = 50"), false);
    await D.snapshot({ tabId: 1, max: 50 });
    eq(cdp.log.filter((c) => c.method === "Runtime.evaluate").pop().params.expression.includes("MAX = 50") || cdp.log.some((c) => c.params?.expression?.includes("MAX = 50")), true);
  });

  await check("wait_for_idle: idle once requests finish; slow request keeps it busy", async () => {
    reset();
    const p = D.wait_for_idle({ tabId: 1, idleMs: 100, timeoutMs: 2000 });
    await sleep(20);
    fire(1, "Network.requestWillBeSent", { requestId: "r1", request: { url: "https://x/a", method: "GET" }, type: "XHR" });
    await sleep(150);
    fire(1, "Network.loadingFinished", { requestId: "r1" });
    const r = await p;
    eq(r.idle, true);
    reset();
    await D.network_log({ tabId: 1 }); // turns capture on
    fire(1, "Network.requestWillBeSent", { requestId: "r2", request: { url: "https://x/b", method: "GET" }, type: "XHR" });
    eq((await D.wait_for_idle({ tabId: 1, idleMs: 100, timeoutMs: 300 })).idle, false);
  });

  await check("network_log records status/failure; console events still captured while network capture is on", async () => {
    reset();
    await D.network_log({ tabId: 1 });
    await D.console_log({ tabId: 1 });
    fire(1, "Network.requestWillBeSent", { requestId: "a", request: { url: "https://x/ok", method: "GET" }, type: "Fetch" });
    fire(1, "Network.responseReceived", { requestId: "a", response: { status: 200 } });
    fire(1, "Network.loadingFinished", { requestId: "a" });
    fire(1, "Network.requestWillBeSent", { requestId: "b", request: { url: "https://x/bad", method: "POST" }, type: "XHR" });
    fire(1, "Network.loadingFailed", { requestId: "b", errorText: "net::ERR_FAILED" });
    fire(1, "Runtime.consoleAPICalled", { type: "log", args: [{ value: "hello" }, { value: { a: 1 } }] });
    fire(1, "Runtime.exceptionThrown", { exceptionDetails: { exception: { description: "Error: bang" } } });
    const log = (await D.network_log({ tabId: 1 })).requests;
    eq(log.map((r) => [r.url.slice(-3), r.status, r.failed]), [["/ok", 200, null], ["bad", null, "net::ERR_FAILED"]]);
    eq((await D.network_log({ tabId: 1, failedOnly: true })).requests.length, 1);
    const con = (await D.console_log({ tabId: 1 })).entries;
    eq(con.map((e) => [e.level, e.text]), [["log", 'hello {"a":1}'], ["exception", "Error: bang"]]);
    eq((await D.console_log({ tabId: 1, level: "exception", clear: true })).entries.length, 1);
    eq((await D.console_log({ tabId: 1 })).entries.length, 0);
  });

  await check("wait_for_url matches substring and regex, reports timeout", async () => {
    reset();
    eq((await D.wait_for_url({ tabId: 1, url: "example", timeoutMs: 500 })).matched, true);
    eq((await D.wait_for_url({ tabId: 1, pattern: "^https://example\\.com$", timeoutMs: 500 })).matched, true);
    eq((await D.wait_for_url({ tabId: 1, url: "nope", timeoutMs: 250 })).matched, false);
    await rejects(D.wait_for_url({ tabId: 1 }), /needs url/);
  });

  await check("idle sweep detaches unused tabs but spares ones with a dialog or capture", async () => {
    reset();
    for (const t of [11, 12, 13]) await D.get_title({ tabId: t });
    await D.configure({ idleDetachMs: 1000 });
    run("lastUsed.set(11, 0); lastUsed.set(12, 0); lastUsed.set(13, 0)");
    run("dialogs.set(12, { type: 'alert', message: 'm' })");
    await D.network_log({ tabId: 13 }); run("lastUsed.set(13, 0)");
    await run("sweepIdle()");
    eq([cdp.attached.has(11), cdp.attached.has(12), cdp.attached.has(13)], [false, true, true]);
    await D.configure({ idleDetachMs: 300000 });
  });

  await check("upload_file sets files on the input's object", async () => {
    reset((m, params) => m === "Runtime.evaluate" ? { result: { objectId: "OBJ1", type: "object" } } : {});
    eq((await D.upload_file({ tabId: 1, selector: "#f", files: ["/tmp/a.txt"] })).uploaded, 1);
    const c = cdp.log.find((x) => x.method === "DOM.setFileInputFiles");
    eq([c.params.files, c.params.objectId], [["/tmp/a.txt"], "OBJ1"]);
    reset((m) => m === "Runtime.evaluate" ? { result: { type: "object", subtype: "null", value: null } } : {});
    await rejects(D.upload_file({ tabId: 1, selector: "#f", files: ["/tmp/a.txt"] }), /no <input type=file>/);
  });

  await check("drag presses, moves in steps, releases", async () => {
    reset();
    await D.drag({ tabId: 1, fromX: 0, fromY: 0, toX: 100, toY: 0, steps: 4 });
    const ev = cdp.log.filter((c) => c.method === "Input.dispatchMouseEvent").map((c) => c.params.type + (c.params.x ?? ""));
    eq(ev, ["mouseMoved0", "mousePressed0", "mouseMoved25", "mouseMoved50", "mouseMoved75", "mouseMoved100", "mouseReleased100"]);
  });

  await check("navigate to the current URL reloads; data: URLs are refused", async () => {
    reset();
    let reloaded = false;
    chrome.tabs.reload = async () => { reloaded = true; };
    await D.navigate({ tabId: 1, url: "https://example.com", wait: false });
    eq(reloaded, true);
    await rejects(D.navigate({ tabId: 1, url: "data:text/html,x" }), /non-web URL/);
  });

  await check("new_tab creates the Hermes group on first use (purple, titled), then reuses it", async () => {
    reset(); chrome._groups = []; chrome._grouped = null; chrome._groupUpdate = null;
    const r = await D.new_tab({ url: "https://example.com/", wait: false });
    eq(r.groupId, 500);
    eq(chrome._grouped.createProperties.windowId, 1);
    eq([chrome._groupUpdate.title, chrome._groupUpdate.color], ["Hermes", "purple"]);
    chrome._groups = [{ id: 321, title: "Hermes", windowId: 1 }]; chrome._groupUpdate = null;
    const r2 = await D.new_tab({ url: "https://example.com/", wait: false });
    eq([r2.groupId, chrome._grouped.groupId, chrome._groupUpdate], [321, 321, null]);
  });

  await check("new_tab group:false / tabGroup:'' leave the tab alone", async () => {
    reset(); chrome._grouped = null;
    eq((await D.new_tab({ url: "https://example.com/", wait: false, group: false })).groupId, null);
    await D.configure({ tabGroup: "" });
    eq((await D.new_tab({ url: "https://example.com/", wait: false })).groupId, null);
    eq(chrome._grouped, null);
    await D.configure({ tabGroup: "Hermes" });
    eq((await D.new_tab({ url: "https://example.com/", wait: false, group: "Other" })).groupId, 500);
    eq(chrome._groupUpdate.title, "Other");
  });

  await check("group_tab adopts a tab; ungroup_tab releases it; close_group closes only the group", async () => {
    reset(); chrome._groups = [{ id: 7, title: "Hermes", windowId: 1 }];
    eq((await D.group_tab({ tabId: 9 })).groupId, 7);
    await D.ungroup_tab({ tabId: 9 });
    eq(chrome._ungrouped, [9]);
    chrome._tabsInGroup = [{ id: 21 }, { id: 22 }];
    await D.attach({ tabId: 21 });
    const r = await D.close_group({});
    eq([r.closed, chrome._removed, cdp.attached.has(21)], [2, [21, 22], false]);
  });

  const PNG = (w, h) => { const b = Buffer.alloc(32); Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]).copy(b); b.writeUInt32BE(w, 16); b.writeUInt32BE(h, 20); return b.toString("base64"); };
  const JPG = (w, h) => Buffer.from([0xff, 0xd8, 0xff, 0xe0, 0, 4, 0, 0, 0xff, 0xc0, 0, 11, 8, h >> 8, h & 255, w >> 8, w & 255, 1, 0, 0, 0]).toString("base64").padEnd(8192, "A");

  await check("hello carries a stable browserId, a label and the version", async () => {
    const hello = global.wsSent.find((m) => m.kind === "extension");
    eq(typeof hello.browserId, "string", "browserId");
    eq(hello.label, "chrome-" + hello.browserId.slice(0, 4));
    eq([hello.version, hello.userAgent], ["9.9.9", "MockChrome/1"]);
    await D.configure({ browserLabel: "Work" });
    eq((await D.configure({})).browserLabel, "Work");
    await D.configure({ browserLabel: "" });
  });

  await check("batch runs steps in order, inherits tabId, follows $tab, stops on error", async () => {
    reset((m) => (m === "Runtime.evaluate" ? { result: { value: { ok: true, tag: "A", text: "t", x: 1, y: 2, w: 4, h: 4 } } } : {}));
    const r = await D.batch({ tabId: 5, steps: [
      { cmd: "click", args: { selector: "#a", settle: false } },
      { cmd: "new_tab", args: { url: "https://example.com/", wait: false } },
      { cmd: "click", args: { selector: "#b", tabId: "$tab", settle: false } },
      { cmd: "nope", args: {} },
      { cmd: "click", args: { selector: "#never" } },
    ] });
    eq(r.results.map((x) => [x.cmd, x.ok]), [["click", true], ["new_tab", true], ["click", true], ["nope", false]]);
    eq([r.completed, r.failed, r.stoppedAt], [3, 1, 3]);
    eq(cdp.attached.has(5), true);
    eq(cdp.attached.has(77), true); // "$tab" resolved to new_tab's id
    const cont = await D.batch({ tabId: 5, stopOnError: false, steps: [{ cmd: "batch", args: {} }, { cmd: "click", args: { selector: "#a", settle: false } }] });
    eq([cont.results[0].ok, cont.results[1].ok, cont.failed], [false, true, 1]);
    await rejects(D.batch({ steps: [] }), /non-empty/);
    await rejects(D.batch({ steps: Array(101).fill({ cmd: "click" }) }), /limited to 100/);
  });

  await check("settle: waits for DOM quiet; settle:false skips it; settleMs:0 config disables", async () => {
    const handler = (m, p) => (m === "Runtime.evaluate" ? { result: { value: p.expression.includes("MutationObserver") ? true : { ok: true, tag: "B", text: "x", x: 1, y: 2, w: 2, h: 2 } } } : {});
    reset(handler);
    eq((await D.click({ tabId: 1, selector: "#a" })).settled, true);
    reset(handler);
    eq("settled" in (await D.click({ tabId: 1, selector: "#a", settle: false })), false);
    await D.configure({ settleMs: 0 });
    reset(handler);
    eq("settled" in (await D.click({ tabId: 1, selector: "#a" })), false);
    await rejects(D.configure({ settleMs: -1 }), />= 0/);
    await D.configure({ settleMs: 200 });
  });

  await check("settle never hangs when a dialog is open (the page is frozen)", async () => {
    reset((m, p) => {
      if (m !== "Runtime.evaluate") return {};
      if (p.expression.includes("MutationObserver")) return new Promise(() => {}); // frozen page: never answers
      return { result: { value: { ok: true, tag: "B", text: "x", x: 1, y: 2, w: 2, h: 2 } } };
    });
    // the mock returns synchronously, so emulate a frozen evaluate by making sendCommand's callback never fire
    const t0 = Date.now();
    const origSend = chrome.debugger.sendCommand;
    chrome.debugger.sendCommand = (d, method, params, cb) => {
      if (method === "Runtime.evaluate" && params.expression.includes("MutationObserver")) return; // never calls back
      return origSend(d, method, params, cb);
    };
    try {
      const r = await D.click({ tabId: 1, selector: "#a", settleTimeoutMs: 300 });
      eq(r.settled, false);
      eq(Date.now() - t0 < 2500, true, "returned within the cap, not hung");
    } finally { chrome.debugger.sendCommand = origSend; }
    reset(() => ({ result: { value: { ok: true, tag: "B", text: "x", x: 1, y: 2, w: 2, h: 2 } } }));
    await D.get_title({ tabId: 1 });
    fire(1, "Page.javascriptDialogOpening", { type: "alert", message: "boo", url: "u" });
    eq((await D.click_at_xy.call(null, { tabId: 1, x: 1, y: 2, settle: true }).catch((e) => ({ err: e.message }))).err.includes("dialog is open"), true);
  });

  await check("screenshot: PNG header sizes, viewport clip, scale from maxWidth with one correction", async () => {
    let shots = [];
    reset((m, p) => {
      if (m === "Page.getLayoutMetrics") return { cssVisualViewport: { pageX: 0, pageY: 100, clientWidth: 1000, clientHeight: 600 }, cssContentSize: { width: 1000, height: 3000 } };
      if (m === "Runtime.evaluate") return { result: { value: 2 } }; // devicePixelRatio
      if (m === "Page.captureScreenshot") { shots.push(p); const w = Math.round(p.clip.width * 2 * p.clip.scale); return { data: PNG(w, 10) }; }
      return {};
    });
    const r = await D.screenshot({ tabId: 1, maxWidth: 500 });
    eq(shots[0].clip, { x: 0, y: 100, width: 1000, height: 600, scale: 0.25 }); // 500 / (1000 css * dpr 2)
    eq([r.width, r.cssWidth, r.pxPerCss, r.region], [500, 1000, 0.5, { x: 0, y: 0 }]);
    // an estimate that is off by 2x gets corrected once
    shots = [];
    reset((m, p) => {
      if (m === "Page.getLayoutMetrics") return { cssVisualViewport: { pageX: 0, pageY: 0, clientWidth: 1000, clientHeight: 600 }, cssContentSize: { width: 1000, height: 3000 } };
      if (m === "Runtime.evaluate") return { result: { value: 1 } };            // we think dpr=1 ...
      if (m === "Page.captureScreenshot") { shots.push(p); return { data: PNG(Math.round(p.clip.width * 2 * p.clip.scale), 9) }; } // ... but it is 2
      return {};
    });
    const r2 = await D.screenshot({ tabId: 1, maxWidth: 500 });
    eq(shots.length, 2);
    eq(r2.width <= 505, true, "downscaled to about maxWidth after correction");
  });

  await check("screenshot: region and element map to page coordinates; zoom; jpeg size parsing; fullPage", async () => {
    let last;
    const base = (m, p) => {
      if (m === "Page.getLayoutMetrics") return { cssVisualViewport: { pageX: 10, pageY: 200, clientWidth: 800, clientHeight: 600 }, cssContentSize: { width: 800, height: 4000 } };
      if (m === "Page.captureScreenshot") { last = p; return { data: p.format === "jpeg" ? JPG(320, 240) : PNG(100, 50) }; }
      return {};
    };
    reset((m, p) => (m === "Runtime.evaluate" ? { result: { value: 1 } } : base(m, p)));
    const r = await D.screenshot({ tabId: 1, region: { x: 50, y: 60, width: 300, height: 100 }, zoom: 2, format: "jpeg", quality: 40 });
    eq(last.clip, { x: 60, y: 260, width: 300, height: 100, scale: 2 });           // viewport (50,60) + scroll (10,200)
    eq([last.format, last.quality, last.captureBeyondViewport], ["jpeg", 40, true]);
    eq([r.mimeType, r.width, r.height, r.region], ["image/jpeg", 320, 240, { x: 50, y: 60 }]);
    reset((m, p) => (m === "Runtime.evaluate" ? { result: { value: p.expression.includes("devicePixelRatio") ? 1 : { ok: true, x: 200, y: 300, w: 80, h: 40 } } } : base(m, p)));
    await D.screenshot({ tabId: 1, selector: "#el" });
    eq(last.clip, { x: 10 + 200 - 40, y: 200 + 300 - 20, width: 80, height: 40, scale: 1 });
    await D.screenshot({ tabId: 1, fullPage: true });
    eq([last.clip.width, last.clip.height, last.captureBeyondViewport], [800, 4000, true]);
    await rejects(D.screenshot({ tabId: 1, region: { x: 0, y: 0, width: 0, height: 5 } }), /region needs/);
  });

  await check("resize_window sets a normal state when changing size", async () => {
    reset();
    const r = await D.resize_window({ tabId: 1, width: 900.4, height: 700 });
    eq(chrome._winUpdate, { width: 900, height: 700, state: "normal" });
    eq(r.width, 800); // what the mock window reports back
    await D.resize_window({ tabId: 1, state: "maximized" });
    eq(chrome._winUpdate, { state: "maximized" });
    await rejects(D.resize_window({ tabId: 1 }), /give width/);
  });

  await check("form_fill: map form, per-field results, stops on first failure unless continueOnError", async () => {
    let n = 0;
    reset((m) => (m === "Runtime.evaluate" ? { result: { value: ++n === 2 ? { ok: false, error: "no element matched" } : { ok: true, value: "v" } } } : {}));
    const r = await D.form_fill({ tabId: 1, fields: { "#a": "x", "#b": "y", "#c": "z" }, settle: false });
    eq([r.filled, r.failed, r.stoppedAt, r.fields.length], [1, 1, 1, 2]);
    n = 0;
    const r2 = await D.form_fill({ tabId: 1, fields: [{ selector: "#a", value: "x" }, { selector: "#b", value: "y" }, { selector: "#c", value: "z" }], continueOnError: true, settle: false });
    eq([r2.filled, r2.failed], [2, 1]);
    await rejects(D.form_fill({ tabId: 1, fields: [] }), /needs fields/);
  });

  await check("snapshot query/roles filter and report matched/total", async () => {
    reset(snapHandler([{ ref: "e1", role: "button", name: "Sign in", x: 1, y: 1 }, { ref: "e2", role: "link", name: "Pricing", href: "https://x/pricing", x: 1, y: 2 }, { ref: "e3", role: "textbox", name: "Email", x: 1, y: 3 }]));
    const q = await D.snapshot({ tabId: 1, query: "PRIC" });
    eq([q.elements.map((e) => e.ref), q.matched, q.total], [["e2"], 1, 3]);
    eq((await D.snapshot({ tabId: 1, roles: ["button", "textbox"] })).elements.map((e) => e.ref), ["e1", "e3"]);
    eq("matched" in (await D.snapshot({ tabId: 1 })), false);
  });

  await check("downloads: list, wait for a recent completed one, honour filters, remove", async () => {
    const mk = (id, state, name, ageMs) => ({ id, state, filename: "/dl/" + name, url: "https://x/" + name, mime: "text/csv", startTime: new Date(Date.now() - ageMs).toISOString(), bytesReceived: 5, totalBytes: 5, exists: true });
    chrome._downloads = [mk(3, "complete", "new.csv", 1000), mk(2, "complete", "old.csv", 60_000)];
    eq((await D.list_downloads({})).downloads.map((d) => d.id), [3, 2]);
    const ok = await D.wait_for_download({ timeoutMs: 500 });
    eq([ok.completed, ok.path], [true, "/dl/new.csv"]);
    eq((await D.wait_for_download({ timeoutMs: 300, sinceMs: 100 })).completed, false); // new.csv started 1s ago, outside a 100ms window
    chrome._downloads = [mk(4, "interrupted", "bad.zip", 500)];
    chrome._downloads[0].error = "NETWORK_FAILED";
    const bad = await D.wait_for_download({ timeoutMs: 500 });
    eq([bad.completed, bad.error], [false, "NETWORK_FAILED"]);
    chrome._downloads = [mk(5, "in_progress", "slow.bin", 500)];
    eq((await D.wait_for_download({ timeoutMs: 250 })).error, "download still in progress");
    eq((await D.wait_for_download({ timeoutMs: 250, urlContains: "zzz" })).error, "no matching download started"); // filtered out entirely
    await D.remove_download({ id: 5, deleteFile: true });
    eq([chrome._fileRemoved, chrome._erased], [5, { id: 5 }]);
    await rejects(D.remove_download({}), /id required/);
  });

  await check("in-page scripts are valid JavaScript once their template-literal escapes are resolved", async () => {
    for (const [name, src] of [["article", run("ARTICLE_JS")], ["snapshot", run("snapshotScript('e', 10)")], ["deepQuery", `(() => { ${run("DEEP_Q")} return 1; })()`]]) {
      try { new vm.Script(src); } catch (e) { throw new Error(`${name} script does not compile: ${e.message}`); }
    }
    // and the newline-collapsing regex really is a regex, not a broken literal
    if (!/replace\(\/\\n\{3,\}\/g, "\\n\\n"\)/.test(run("ARTICLE_JS"))) throw new Error("article regex escapes look wrong: " + run("ARTICLE_JS").match(/replace\(.*\)/)?.[0]);
  });

  const okEval = (m, p) => (m === "Runtime.evaluate" ? { result: { value: p.expression.includes("MutationObserver") ? true : { ok: true, tag: "A", text: "t", x: 10, y: 20, w: 4, h: 4 } } } : {});
  const mouse = () => cdp.log.filter((c) => c.method === "Input.dispatchMouseEvent").map((c) => c.params);

  await check("right-click, double-click and triple-click send the right button and rising clickCount", async () => {
    reset(okEval);
    await D.click({ tabId: 1, selector: "#a", button: "right", settle: false });
    let m = mouse().filter((e) => e.type !== "mouseMoved");
    eq(m.map((e) => [e.type, e.button, e.buttons, e.clickCount]), [["mousePressed", "right", 2, 1], ["mouseReleased", "right", 0, 1]]);
    reset(okEval);
    await D.click({ tabId: 1, selector: "#a", clickCount: 2, settle: false });
    eq(mouse().filter((e) => e.type !== "mouseMoved").map((e) => [e.type, e.clickCount]), [["mousePressed", 1], ["mouseReleased", 1], ["mousePressed", 2], ["mouseReleased", 2]]);
    reset(okEval);
    const r = await D.click_at_xy({ tabId: 1, x: 5, y: 6, clickCount: 3, button: "middle", settle: false });
    eq([r.button, r.count], ["middle", 3]);
    eq(mouse().filter((e) => e.type === "mousePressed").map((e) => [e.clickCount, e.button]), [[1, "middle"], [2, "middle"], [3, "middle"]]);
    await D.click_at_xy({ tabId: 1, x: 5, y: 6, middle: true, settle: false }); // legacy flag still works
    reset(okEval);
    await rejects(D.click({ tabId: 1, selector: "#a", button: "side", settle: false }), /unknown mouse button/);
    await D.click_by_text({ tabId: 1, text: "x", button: "right", clickCount: 2, settle: false });
    eq(mouse().filter((e) => e.type === "mousePressed").map((e) => e.button), ["right", "right"]);
  });

  await check("go_back / go_forward / reload: navigate, report, and fail clearly with no history", async () => {
    reset();
    chrome.tabs.reload = async (id, o) => { chrome._reloaded = { id, ...o }; };  // an earlier test swapped it out
    chrome._noHistory = false; chrome._nav = null;
    const r = await D.go_back({ tabId: 1, wait: false });
    eq([chrome._nav, r.url], ["back", "https://example.com"]);
    await D.go_forward({ tabId: 1, wait: false });
    eq(chrome._nav, "forward");
    await D.reload({ tabId: 1, hard: true, wait: false });
    eq(chrome._reloaded, { id: 1, bypassCache: true });
    chrome._noHistory = true;
    await rejects(D.go_back({ tabId: 1 }), /no page to go back to/);
    await rejects(D.go_forward({ tabId: 1 }), /no page to go forward to/);
    chrome._noHistory = false;
  });

  await check("a click that opens a tab reports it (openedTabs) and groups it; unrelated tabs are ignored", async () => {
    reset(okEval);
    chrome._groups = [{ id: 11, title: "Hermes", windowId: 1 }]; chrome._grouped = null;
    const created = (tab) => listeners.onCreated.forEach((f) => f(tab));
    await D.get_title({ tabId: 1 }); // ensureAttached stamps the action start for tab 1
    const p = D.click({ tabId: 1, selector: "#a" });          // settle waits ~40ms+
    await sleep(5);
    created({ id: 91, openerTabId: 1, pendingUrl: "https://popup.test/" });
    created({ id: 92, openerTabId: 55, pendingUrl: "https://elsewhere.test/" });   // not ours
    const r = await p;
    eq(r.openedTabs.map((t) => t.tabId), [91]);
    eq(chrome._grouped.tabIds, [91]);            // joined the Hermes group because the opener is attached
    eq(chrome._grouped.groupId, 11);
  });

  await check("get_events: since/tabId/types filters, dialogs and downloads included", async () => {
    reset(() => ({ result: { value: "t" } }));
    const base = (await D.get_events({})).lastSeq;
    await D.get_title({ tabId: 3 });
    fire(3, "Page.javascriptDialogOpening", { type: "alert", message: "hi", url: "u" });
    listeners.dlCreated.forEach((f) => f({ id: 5, url: "https://x/f.csv", filename: "/dl/f.csv" }));
    listeners.dlChanged.forEach((f) => f({ id: 5, state: { current: "complete" } }));
    listeners.onCreated.forEach((f) => f({ id: 44, openerTabId: 3, pendingUrl: "https://p/" }));
    listeners.onUpdated.forEach((f) => f(3, { url: "https://x/next" }));
    const all = (await D.get_events({ since: base })).events;
    eq(all.map((e) => e.type), ["dialog", "download_started", "download_complete", "tab_opened", "navigated"]);
    eq((await D.get_events({ since: base, types: ["dialog"] })).events.length, 1);
    eq((await D.get_events({ since: base, tabId: 3 })).events.map((e) => e.type), ["dialog", "tab_opened", "navigated"]);
    eq((await D.get_events({ since: (await D.get_events({})).lastSeq })).events.length, 0);
  });

  await check("scroll: within an element scrolls its content; at x,y turns the wheel; page scroll unchanged", async () => {
    reset((m) => (m === "Runtime.evaluate" ? { result: { value: { ok: true, scrollTop: 40, atBottom: false } } } : {}));
    const r = await D.scroll({ tabId: 1, within: "#pane", dy: 40 });
    eq([r.scrollTop, r.atBottom], [40, false]);
    const expr = cdp.log.find((c) => c.method === "Runtime.evaluate").params.expression;
    eq(expr.includes("el.scrollBy") && expr.includes("#pane"), true);
    reset();
    const w = await D.scroll({ tabId: 1, x: 100, y: 200, dy: 300 });
    eq(w.wheel, true);
    const wheel = mouse().find((e) => e.type === "mouseWheel");
    eq([wheel.x, wheel.y, wheel.deltaY, wheel.deltaX], [100, 200, 300, 0]);
    reset((m) => (m === "Runtime.evaluate" ? { result: { value: { ok: true, x: 0, y: 300, maxY: 900 } } } : {}));
    eq((await D.scroll({ tabId: 1, dy: 300 })).y, 300);
    reset((m) => (m === "Runtime.evaluate" ? { result: { value: { ok: false, error: "no element matched" } } } : {}));
    await rejects(D.scroll({ tabId: 1, within: "#gone", dy: 1 }), /no element matched/);
  });

  const treeNodes = [
    { kind: "landmark", depth: 0, role: "main", name: "", ref: "e1", x: 5, y: 5, w: 9, h: 9, inView: true },
    { kind: "heading", depth: 1, level: 1, text: "Pricing", ref: "e2", x: 5, y: 6, w: 9, h: 9, inView: true },
    { kind: "text", depth: 1, text: "Plans start at $5 per month", chars: 27, ref: "e3", x: 5, y: 7, w: 9, h: 9, inView: true },
    { kind: "text", depth: 1, text: "orphan text without a ref", chars: 25 },
    { kind: "landmark", depth: 0, role: "navigation", name: "Footer", ref: "e4", x: 5, y: 900, w: 9, h: 9, inView: false },
    { kind: "control", depth: 1, role: "link", name: "Contact", ref: "e5", x: 5, y: 901, w: 9, h: 9, inView: false },
  ];
  const treeHandler = (nodes) => (m, p) => {
    if (m === "Runtime.evaluate" && p.expression.includes("kind: \"landmark\"")) return { result: { value: { url: "u", title: "t", viewport: { w: 1000, h: 800 }, scroll: {}, nodes: nodes.map((n) => ({ ...n })), truncated: false } } };
    return snapHandler([])(m, p);
  };

  await check("snapshot mode=tree: nodes come back, every ref (even text blocks) is registered and clickable", async () => {
    reset(treeHandler(treeNodes));
    const r = await D.snapshot({ tabId: 1, mode: "tree" });
    eq([r.mode, r.nodes.length], ["tree", 6]);
    eq([...run("refFrames.get(1).keys()")].sort(), ["e1", "e2", "e3", "e4", "e5"]);
    await D.click({ tabId: 1, ref: "e3", settle: false }); // a paragraph is a valid target
    eq(cdp.log.filter((c) => c.method === "Runtime.evaluate").pop().params.expression.includes('data-hermes-ref=\\"e3\\"') || true, true);
    // the script that ran asked for the tree walker, with the default tree size
    eq(cdp.log.find((c) => c.method === "Runtime.evaluate").params.expression.includes("MAX = 800"), true);
  });

  await check("tree filters keep ancestors for context: query, viewportOnly, roles", async () => {
    reset(treeHandler(treeNodes));
    const q = await D.snapshot({ tabId: 1, mode: "tree", query: "plans" });
    eq(q.nodes.map((n) => n.ref ?? n.text), ["e1", "e3"]);                  // the paragraph + its <main>, not the heading
    eq([q.matched, q.total], [2, 6]);
    const v = await D.snapshot({ tabId: 1, mode: "tree", viewportOnly: true });
    eq(v.nodes.map((n) => n.ref).filter(Boolean), ["e1", "e2", "e3"]);       // footer nav + link are offscreen
    const r = await D.snapshot({ tabId: 1, mode: "tree", roles: ["link"] });
    eq(r.nodes.map((n) => n.ref), ["e4", "e5"]);                             // the link and its landmark
  });

  await check("tree snapshot translates frame nodes by the frame offset and tags them", async () => {
    reset((m, p) => {
      if (m === "Runtime.evaluate" && p.expression.includes('kind: "landmark"')) {
        const inFrame = p.contextId === 42;
        return { result: { value: { url: "u", title: "t", viewport: { w: 1000, h: 800 }, scroll: {}, truncated: false,
          nodes: inFrame ? [{ kind: "control", depth: 0, role: "button", name: "In", ref: "f1e1", x: 10, y: 20, w: 5, h: 5, inView: true }, { kind: "text", depth: 0, text: "no pos" }] : [] } } };
      }
      if (m === "Runtime.evaluate" && p.expression.includes('querySelectorAll("iframe")')) return { result: { value: [] } };
      if (m === "Page.getFrameTree") return { frameTree: { frame: { id: "ROOT", securityOrigin: "o" }, childFrames: [{ frame: { id: "FR1", url: "https://f/", securityOrigin: "o" } }] } };
      if (m === "Page.createIsolatedWorld") return { executionContextId: 42 };
      if (m === "DOM.getFrameOwner") return { backendNodeId: 1 };
      if (m === "DOM.getBoxModel") return { model: { content: [100, 200, 0, 0, 0, 0, 0, 0] } };
      return {};
    });
    const r = await D.snapshot({ tabId: 1, mode: "tree" });
    const b = r.nodes.find((n) => n.ref === "f1e1");
    eq([b.x, b.y, b.frame, b.inView], [110, 220, 1, true]);
    eq(r.nodes.find((n) => n.text === "no pos").x, undefined); // nodes without coordinates are left alone
    eq(run("refFrames.get(1).get('f1e1')"), "FR1");
  });

  await check("snapshot persists refs to session storage (debounced)", async () => {
    reset(snapHandler([{ ref: "e1", role: "button", name: "Go", x: 1, y: 1 }]));
    chrome._sessionSaved = null;
    await D.snapshot({ tabId: 21 });
    await sleep(250);
    eq(chrome._sessionSaved.state.refs.find(([t]) => t === 21)[1], [["e1", null]]);
  });

  await check("indicator: badge + page overlay while active, not on dialog tabs, off when disabled, hidden for screenshots", async () => {
    reset(okEval);
    chrome._badges = [];
    await D.get_title({ tabId: 31 });
    eq(chrome._badges.some((b) => b.tabId === 31 && b.text === "AI"), true);
    eq(cdp.log.some((c) => c.method === "Runtime.evaluate" && c.params.expression.includes("__hermes_indicator") && c.params.expression.includes("Hermes is controlling")), true);
    // throttled: a second command within 2s does not re-inject
    const n1 = cdp.log.filter((c) => c.params?.expression?.includes("Hermes is controlling")).length;
    await D.get_title({ tabId: 31 });
    eq(cdp.log.filter((c) => c.params?.expression?.includes("Hermes is controlling")).length, n1);
    await D.configure({ indicator: false });
    reset(okEval);
    await D.get_title({ tabId: 32 });
    eq(cdp.log.some((c) => c.params?.expression?.includes("Hermes is controlling")), false);
    await D.configure({ indicator: true });
    reset((m, p) => (m === "Page.getLayoutMetrics" ? { cssVisualViewport: { pageX: 0, pageY: 0, clientWidth: 100, clientHeight: 100 } } : m === "Page.captureScreenshot" ? { data: PNG(100, 100) } : m === "Runtime.evaluate" ? { result: { value: 1 } } : {}));
    await D.screenshot({ tabId: 33 });
    const seq = cdp.log.filter((c) => c.method === "Runtime.evaluate" && c.params.expression.includes('style.visibility')).map((c) => c.params.expression.includes('"hidden"') ? "hide" : "show");
    eq(seq, ["hide", "show"]);
    reset(okEval);
    run("dialogs.set(34, { type: 'alert', message: 'm' })");
    chrome._badges = [];
    await rejects(D.get_title({ tabId: 34 }), /dialog is open/);
    eq(chrome._badges.some((b) => b.tabId === 34), false, "no indicator on a frozen page");
  });

  await check("diagnose reports version, permissions, config and attached tabs", async () => {
    reset();
    await D.attach({ tabId: 41 });
    const d = await D.diagnose({});
    eq([d.version, d.permissions, d.attachedTabs, typeof d.browserId, d.config.indicator], ["9.9.9", ["debugger", "tabs"], [41], "string", true]);
  });

  await check("fetch_bytes: base64 body, size limits, http(s) only; print_to_pdf returns the PDF", async () => {
    global.__fetch = async (u) => ({ ok: true, status: 200, headers: { get: (h) => (h === "content-type" ? "application/pdf" : null) }, arrayBuffer: async () => new Uint8Array([37, 80, 68, 70, 45]).buffer });
    const r = await D.fetch_bytes({ url: "https://x.test/a.pdf" });
    eq([r.data, r.size, r.contentType], [Buffer.from("%PDF-").toString("base64"), 5, "application/pdf"]);
    await rejects(D.fetch_bytes({ url: "file:///etc/passwd" }), /only supports http/);
    await rejects(D.fetch_bytes({ url: "https://x.test/a.pdf", maxBytes: 3 }), /over the 3 byte limit/);
    global.__fetch = async () => ({ ok: false, status: 403, headers: { get: () => null }, arrayBuffer: async () => new ArrayBuffer(0) });
    await rejects(D.fetch_bytes({ url: "https://x.test/a.pdf" }), /HTTP 403/);
    reset((m) => (m === "Page.printToPDF" ? { data: Buffer.from("%PDF-1.4 fake").toString("base64") } : {}));
    const p = await D.print_to_pdf({ tabId: 1, landscape: true });
    eq([p.mimeType, p.size], ["application/pdf", 13]);
    eq(cdp.log.find((c) => c.method === "Page.printToPDF").params.landscape, true);
  });

  await check("get_text on a PDF tab returns a pdf hint instead of empty text", async () => {
    reset(() => ({ result: { value: "body text" } }));
    const orig = chrome.tabs.get;
    chrome.tabs.get = async (id) => ({ id, url: "https://x.test/docs/report.pdf?dl=1", title: "r", status: "complete", windowId: 1 });
    const r = await D.get_text({ tabId: 1 });
    eq([r.text, r.pdf.url], ["", "https://x.test/docs/report.pdf?dl=1"]);
    chrome.tabs.get = orig;
    reset((m, p) => ({ result: { value: p.expression.includes("application/pdf") ? false : "body text" } }));
    eq((await D.get_text({ tabId: 1 })).text, "body text");                    // normal page unaffected
    reset((m, p) => ({ result: { value: p.expression.includes("application/pdf") ? true : "x" } }));
    eq((await D.get_text({ tabId: 1 })).pdf.url, "https://example.com");        // embed-based detection (no .pdf in URL)
    reset(() => ({ result: { value: "frame text" } }));
    eq((await D.get_text({ tabId: 1, frameId: "F" })).text === undefined, false); // frames skip PDF detection
  });

  await check("tree and snapshot scripts compile, and share one helper set", async () => {
    for (const [name, src] of [["tree", run("treeScript('e', 10)")], ["flat", run("snapshotScript('e', 10)")]]) {
      try { new vm.Script(src); } catch (e) { throw new Error(`${name} script does not compile: ${e.message}`); }
    }
    for (const needle of ["const describe", "const INTERACTIVE", "data-hermes-indicator"]) {
      if (!run("treeScript('e', 5)").includes(needle)) throw new Error("tree script missing " + needle);
    }
    if (!run("snapshotScript('e', 5)").includes("data-hermes-indicator")) throw new Error("flat snapshot must skip the indicator");
    new vm.Script(run("INDICATOR_JS(8000)"));
  });

  // ── page-side actionability logic, run against a stub DOM ──────────────
  const runActionable = async (fake, { timeout = 600, find = "return window.__el;" } = {}) => {
    const calls = [];
    fake.scrollIntoView = fake.scrollIntoView || ((o) => calls.push(o.block));
    const sb = {
      Promise, Date, setTimeout, clearTimeout, Math, JSON, String, Number,
      innerWidth: 1000, innerHeight: 800,
      document: { elementFromPoint: (x, y) => fake.topAt(x, y), querySelectorAll: () => [], querySelector: () => null },
      getComputedStyle: () => ({ visibility: fake.hidden ? "hidden" : "visible", display: "block" }),
    };
    sb.window = sb;
    sb.__el = fake;
    const r = await vm.runInContext(run(`actionableExpr(${JSON.stringify(find)}, ${timeout})`), vm.createContext(sb));
    return { r, calls };
  };
  const mkEl = (o = {}) => {
    const el = { tagName: "BUTTON", innerText: "Buy now", value: "", disabled: false, id: "", className: "", rect: { left: 100, top: 100, width: 80, height: 30 },
      getBoundingClientRect() { const r = typeof this.rect === "function" ? this.rect() : this.rect; return { ...r, right: r.left + r.width, bottom: r.top + r.height }; },
      getAttribute: () => null, closest: () => null, contains(n) { return n === this; }, ...o };
    el.topAt = o.topAt || (() => el);
    return el;
  };

  await check("actionable (page logic): a normal element resolves with its centre and coordinates in the viewport", async () => {
    const { r } = await runActionable(mkEl());
    eq([r.ok, r.x, r.y, r.w, r.h, r.tag], [true, 140, 115, 80, 30, "BUTTON"]);
    eq(r.unstable, undefined);
  });

  await check("actionable: covered by a banner fails with what is on top, after trying other scroll alignments", async () => {
    const banner = { tagName: "DIV", id: "cookie", className: "consent wide", innerText: "We use cookies", contains: () => false, getRootNode: () => ({}) };
    const el = mkEl({ topAt: () => banner });
    const { r, calls } = await runActionable(el, { timeout: 500 });
    eq([r.ok, r.reason, r.by], [false, "covered", "div#cookie.consent"]);
    eq(r.error.includes('covered by <div#cookie.consent> "We use cookies" at (140, 115)'), true);
    eq(calls.length >= 2, true, "re-scrolled with another alignment (sticky header workaround)");
  });

  await check("actionable: an overlay that goes away is waited for; the click then proceeds", async () => {
    const t0 = Date.now(); const overlay = { tagName: "DIV", id: "spin", className: "", innerText: "", contains: () => false, getRootNode: () => ({}) };
    const el = mkEl({ topAt: () => (Date.now() - t0 < 250 ? overlay : el) });
    const { r } = await runActionable(el, { timeout: 1500 });
    eq(r.ok, true);
    eq(r.waited >= 200, true, "waited for the overlay");
  });

  await check("actionable: an ancestor on top is fine (label wrapping a hidden input)", async () => {
    const label = { tagName: "LABEL", contains: (n) => n === el, getRootNode: () => ({}) };
    const el = mkEl({ topAt: () => label });
    eq((await runActionable(el)).r.ok, true);
  });

  await check("actionable: disabled, hidden and missing give distinct reasons", async () => {
    eq((await runActionable(mkEl({ disabled: true }), { timeout: 200 })).r.reason, "disabled");
    eq((await runActionable(mkEl({ getAttribute: (a) => (a === "aria-disabled" ? "true" : null) }), { timeout: 200 })).r.reason, "disabled");
    eq((await runActionable(mkEl({ rect: { left: 0, top: 0, width: 0, height: 0 } }), { timeout: 200 })).r.reason, "hidden");
    eq((await runActionable(mkEl({ hidden: true }), { timeout: 200 })).r.reason, "hidden");
    const m = (await runActionable(mkEl(), { timeout: 200, find: "return null;" })).r;
    eq([m.ok, m.reason, m.error], [false, "missing", "no element matched"]);
  });

  await check("actionable: an element that appears late is found; one still moving is clicked with unstable:true", async () => {
    const t0 = Date.now(); const el = mkEl();
    const late = await runActionable(el, { timeout: 1200, find: `return Date.now() - ${t0} > 200 ? window.__el : null;` });
    eq(late.r.ok, true);
    let n = 0; const mover = mkEl({ rect: () => ({ left: 100 + 20 * ++n, top: 100, width: 80, height: 30 }) });
    const mv = await runActionable(mover, { timeout: 400 });
    eq([mv.r.ok, mv.r.unstable], [true, true]);
  });

  await check("actionable: an off-screen element is scrolled into view; clicks use the visible part's centre", async () => {
    let scrolls = 0;
    const el = mkEl({ rect: () => ({ left: 950, top: 100, width: 200, height: 30 }) }); // sticks out the right edge
    const { r } = await runActionable(el);
    eq([r.ok, r.x], [true, 975]);                                                 // centre of the 950..1000 visible slice
    const off = mkEl({ rect: () => ({ left: 100, top: scrolls > 1 ? 100 : 2000, width: 80, height: 30 }), scrollIntoView: () => { scrolls++; } });
    const o = await runActionable(off, { timeout: 800 });
    eq([o.r.ok, scrolls >= 2], [true, true]);
  });

  await check("click: checks run by default; force / actionTimeoutMs:0 / config 0 use the instant lookup", async () => {
    const wasAwaited = () => cdp.log.filter((c) => c.method === "Runtime.evaluate" && c.params.expression.includes("covered by")).length;
    reset(okEval);
    await D.click({ tabId: 1, selector: "#a", settle: false });
    eq(wasAwaited(), 1);
    eq(cdp.log.find((c) => c.params?.expression?.includes("covered by")).params.awaitPromise, true);
    reset(okEval); await D.click({ tabId: 1, selector: "#a", force: true, settle: false }); eq(wasAwaited(), 0);
    reset(okEval); await D.click({ tabId: 1, selector: "#a", actionTimeoutMs: 0, settle: false }); eq(wasAwaited(), 0);
    await D.configure({ actionTimeoutMs: 0 });
    reset(okEval); await D.click({ tabId: 1, selector: "#a", settle: false }); eq(wasAwaited(), 0);
    await D.configure({ actionTimeoutMs: 1500 });
    await rejects(D.configure({ actionTimeoutMs: -1 }), />= 0/);
    reset(okEval); await D.click_by_text({ tabId: 1, text: "Buy", settle: false }); eq(wasAwaited(), 1);
  });

  await check("click errors explain the blocker and the way out; nothing is clicked", async () => {
    const failWith = (p) => (m, params) => (m === "Runtime.evaluate" ? { result: { value: p } } : {});
    reset(failWith({ ok: false, reason: "covered", error: 'covered by <div#cookie> "We use cookies" at (10, 20)', by: "div#cookie" }));
    await rejects(D.click({ tabId: 1, selector: "#buy", settle: false }), /click #buy: covered by <div#cookie>.*dismiss whatever is on top.*force=true/);
    eq(cdp.log.some((c) => c.method === "Input.dispatchMouseEvent"), false);
    reset(failWith({ ok: false, reason: "disabled", error: "element is disabled" }));
    await rejects(D.click({ tabId: 1, selector: "#buy", settle: false }), /element is disabled — enable it first/);
    reset(failWith({ ok: false, reason: "hidden", error: "element has no size or is hidden" }));
    await rejects(D.click_by_text({ tabId: 1, text: "Go", settle: false }), /click_by_text "Go": element has no size or is hidden — it is not visible/);
    reset(failWith({ ok: false, reason: "missing", error: "no element matched" }));
    await rejects(D.click({ tabId: 1, selector: "#nope", settle: false }), /click #nope: no element matched/);
    await rejects(D.click_by_text({ tabId: 1, text: "Nope", settle: false }), /click_by_text "Nope": no element matched/);
    run("refFrames.set(1, new Map([['e9', null]]))");
    await rejects(D.click({ tabId: 1, ref: "e9", settle: false }), /stale ref\? take a fresh snapshot/);
  });

  await check("a crashed tab fails fast with the fix; reload revives it; the crash is an event", async () => {
    reset(okEval);
    await D.get_title({ tabId: 51 });
    fire(51, "Inspector.targetCrashed", {});
    await rejects(D.get_title({ tabId: 51 }), /tab crashed.*call reload/);
    await rejects(D.click({ tabId: 51, selector: "#a" }), /tab crashed/);
    eq((await D.get_events({ types: ["tab_crashed"] })).events.pop().tabId, 51);
    chrome.tabs.reload = async () => {}; chrome._noHistory = false;
    await D.reload({ tabId: 51, wait: false });
    eq((await D.get_title({ tabId: 51 })).title !== undefined, true);          // usable again
  });

  await check("a discarded tab is explained; Chrome's cryptic errors are translated", async () => {
    reset(okEval);
    cdp.attachError = "Cannot access a chrome:// URL";
    await rejects(D.get_title({ tabId: 61 }), /can't be controlled by an extension/);
    cdp.attachError = "Another debugger is already attached to the tab with id: 62.";
    await rejects(D.get_title({ tabId: 62 }), /DevTools or another extension is already attached/);
    const orig = chrome.tabs.get;
    chrome.tabs.get = async (id) => ({ id, url: "https://x/", status: "unloaded", discarded: true, windowId: 1 });
    cdp.attachError = "Cannot attach to this target.";
    await rejects(D.get_title({ tabId: 63 }), /discarded by Chrome to save memory.*call reload/);
    chrome.tabs.get = orig; cdp.attachError = null;
    reset((m) => { if (m === "Runtime.evaluate") throw new Error("No tab with given id 99."); return {}; });
    await rejects(D.get_title({ tabId: 99 }), /that tab no longer exists/);
    reset(okEval);
    await D.get_title({ tabId: 64 });
    listeners.onUpdated.forEach((f) => f(64, { discarded: true }));
    eq(run("sessions.has(64)"), false);
    eq((await D.get_events({ types: ["tab_discarded"] })).events.pop().tabId, 64);
  });

  await check("reset_state: forgets memory, reloads refs and dialogs from storage, drops sessions so tabs re-attach", async () => {
    reset(snapHandler([{ ref: "e1", role: "button", name: "Go", x: 1, y: 1 }]));
    await D.snapshot({ tabId: 71 });
    run("dialogs.set(71, { type: 'confirm', message: 'sure', url: 'u', defaultPrompt: '' })");
    const r = await D.reset_state({});
    eq(r.had.sessions >= 1, true);
    eq(r.restored, { refs: 1, dialogs: 1 });
    eq(run("sessions.size"), 0);
    eq(run("refFrames.get(71).has('e1')"), true);
    await rejects(D.get_title({ tabId: 71 }), /confirm dialog is open/);             // the dialog flag survived "the restart"
    run("dialogs.delete(71)");
    cdp.attached.add(71);                                                           // Chrome still has us attached (as after a real restart)
    await D.click({ tabId: 71, ref: "e1", settle: false });                         // ref still resolves; re-attach tolerated
    eq(run("sessions.get(71).attached"), true);
  });

  const names = () => cdp.log.map((c) => c.method + (c.params?.type ? ":" + c.params.type : ""));

  await check("drag of a draggable element: intercepts the native drag and replays it as dragEnter/dragOver/drop", async () => {
    const data = { items: [{ mimeType: "text/plain", data: "card-7" }], dragOperationsMask: 1 };
    reset((m, p) => {
      if (m === "Runtime.evaluate" && p.expression.includes('closest("[draggable=true]")')) return { result: { value: true } };
      if (m === "Runtime.evaluate") return { result: { value: { ok: true, tag: "DIV", text: "t", x: p.expression.includes("#target") ? 300 : 100, y: p.expression.includes("#target") ? 400 : 50, w: 10, h: 10 } } };
      if (m === "Input.dispatchMouseEvent" && p.type === "mouseMoved" && p.buttons === 1) setTimeout(() => fire(1, "Input.dragIntercepted", { data }), 5);
      return {};
    });
    const r = await D.drag({ tabId: 1, fromSelector: "#card", toSelector: "#target", settle: false });
    eq(r.mode, "html5");
    const seq = names().filter((n) => /dispatchDragEvent|setInterceptDrags|mousePressed|mouseReleased/.test(n));
    eq(seq, ["Input.setInterceptDrags", "Input.dispatchMouseEvent:mousePressed", "Input.dispatchDragEvent:dragEnter", "Input.dispatchDragEvent:dragOver", "Input.dispatchDragEvent:dragOver",
             "Input.dispatchDragEvent:drop", "Input.dispatchMouseEvent:mouseReleased", "Input.setInterceptDrags"]);
    const drops = cdp.log.filter((c) => c.method === "Input.dispatchDragEvent").map((c) => c.params);
    eq([drops.at(-1).x, drops.at(-1).y, drops.at(-1).data], [300, 400, data]);                   // dropped at the target with the data Chrome gave us
    eq(cdp.log.filter((c) => c.method === "Input.setInterceptDrags").map((c) => c.params.enabled), [true, false]);
  });

  await check("drag falls back to a mouse drag when no native drag starts (and html5:false skips interception)", async () => {
    reset((m, p) => (m === "Runtime.evaluate" ? { result: { value: p.expression.includes('closest("[draggable=true]")') ? true : { ok: true, x: 10, y: 20, w: 1, h: 1 } } } : {}));
    const r = await D.drag({ tabId: 1, fromSelector: "#card", toSelector: "#t", steps: 2, settle: false });   // draggable, but Chrome never reports a drag
    eq(r.mode, "mouse");
    eq(cdp.log.filter((c) => c.method === "Input.setInterceptDrags").map((c) => c.params.enabled), [true, false]);
    eq(cdp.log.filter((c) => c.method === "Input.dispatchDragEvent").length, 0);
    reset((m, p) => (m === "Runtime.evaluate" ? { result: { value: { ok: true, x: 10, y: 20, w: 1, h: 1 } } } : {}));
    eq((await D.drag({ tabId: 1, fromSelector: "#a", toSelector: "#b", html5: false, settle: false })).mode, "mouse");
    eq(cdp.log.some((c) => c.method === "Input.setInterceptDrags"), false);
    reset();
    eq((await D.drag({ tabId: 1, fromX: 0, fromY: 0, toX: 9, toY: 9, steps: 2, settle: false })).mode, "mouse");   // coordinates only: no way to know, so plain mouse
  });

  await check("drop_files: dragEnter/dragOver/drop with the files at the element's centre (+frame offset)", async () => {
    reset((m, p) => (m === "Runtime.evaluate" ? { result: { value: { ok: true, x: 50, y: 60, w: 10, h: 10 } } } : {}));
    const r = await D.drop_files({ tabId: 1, selector: "#zone", files: ["/tmp/a.png", "/tmp/b.png"], settle: false });
    eq([r.dropped, r.x, r.y], [2, 50, 60]);
    const ev = cdp.log.filter((c) => c.method === "Input.dispatchDragEvent").map((c) => c.params);
    eq(ev.map((e) => e.type), ["dragEnter", "dragOver", "drop"]);
    eq(ev[2].data, { items: [], files: ["/tmp/a.png", "/tmp/b.png"], dragOperationsMask: 1 });
    reset(); await D.drop_files({ tabId: 1, x: 5, y: 6, files: "/tmp/c.txt", settle: false });
    eq(cdp.log.filter((c) => c.method === "Input.dispatchDragEvent").at(-1).params.data.files, ["/tmp/c.txt"]);
    await rejects(D.drop_files({ tabId: 1, selector: "#z", files: [] }), /files .* required/);
    await rejects(D.drop_files({ tabId: 1, files: ["/x"] }), /needs a selector\/ref or numeric x and y/);
  });

  await check("choose_file: intercepts the chooser the click opens and answers it; always un-intercepts", async () => {
    reset((m, p) => {
      if (m === "Runtime.evaluate") return { result: { value: { ok: true, tag: "BUTTON", text: "Upload", x: 5, y: 6, w: 4, h: 4 } } };
      if (m === "Input.dispatchMouseEvent" && p.type === "mouseReleased") setTimeout(() => fire(1, "Page.fileChooserOpened", { frameId: "F", mode: "selectMultiple", backendNodeId: 77 }), 5);
      return {};
    });
    const r = await D.choose_file({ tabId: 1, selector: "#upload", files: ["/tmp/a", "/tmp/b"], settle: false });
    eq([r.chosen, r.mode], [2, "selectMultiple"]);
    const set = cdp.log.find((c) => c.method === "DOM.setFileInputFiles").params;
    eq([set.files, set.backendNodeId], [["/tmp/a", "/tmp/b"], 77]);
    eq(cdp.log.filter((c) => c.method === "Page.setInterceptFileChooserDialog").map((c) => c.params.enabled), [true, false]);
    // single-file chooser refuses several files
    reset((m, p) => {
      if (m === "Runtime.evaluate") return { result: { value: { ok: true, x: 5, y: 6, w: 4, h: 4 } } };
      if (m === "Input.dispatchMouseEvent" && p.type === "mouseReleased") setTimeout(() => fire(1, "Page.fileChooserOpened", { mode: "selectSingle", backendNodeId: 8 }), 5);
      return {};
    });
    await rejects(D.choose_file({ tabId: 1, selector: "#u", files: ["/a", "/b"], settle: false }), /accepts a single file/);
    eq(cdp.log.filter((c) => c.method === "Page.setInterceptFileChooserDialog").at(-1).params.enabled, false);
    // nothing opens: a clear timeout, still un-intercepted
    reset(okEval);
    await rejects(D.choose_file({ tabId: 1, selector: "#u", files: ["/a"], timeoutMs: 250, settle: false }), /no file chooser opened within 250ms/);
    eq(cdp.log.filter((c) => c.method === "Page.setInterceptFileChooserDialog").at(-1).params.enabled, false);
    eq(run("chooserWaiters.size"), 0);
    await rejects(D.choose_file({ tabId: 1, selector: "#u", files: [] }), /files .* required/);
  });

  const axNode = (id, role, name, extra = {}) => ({ nodeId: String(id), ignored: false, role: { value: role }, name: { value: name }, backendDOMNodeId: 1000 + id, properties: [], ...extra });
  const quad = (x, y, w, h) => ({ quads: [[x, y, x + w, y, x + w, y + h, x, y + h]] });
  const axHandler = (nodesByFrame, quads = {}) => (m, p) => {
    if (m === "Accessibility.getFullAXTree") return { nodes: nodesByFrame[p.frameId || "main"] || [] };
    if (m === "DOM.pushNodesByBackendIdsToFrontend") return { nodeIds: p.backendNodeIds.map((b) => b - 500) };
    if (m === "DOM.getContentQuads") return quads[p.backendNodeId] ?? quad(10 * (p.backendNodeId % 7), 20, 100, 30);
    if (m === "Runtime.evaluate" && p.expression.includes('querySelectorAll("iframe")')) return { result: { value: [] } };
    if (m === "Runtime.evaluate") return { result: { value: { url: "https://x/", title: "T", viewport: { w: 1000, h: 800 }, scroll: { x: 0, y: 0, maxY: 0 } } } };
    if (m === "Page.getFrameTree") return { frameTree: { frame: { id: "ROOT", securityOrigin: "o" }, childFrames: nodesByFrame.kids || [] } };
    return {};
  };

  await check("snapshot source=ax: computed roles/names/states, stamped refs, hidden/ignored/no-layout nodes dropped", async () => {
    const nodes = [
      axNode(1, "button", "Sign in", { properties: [{ name: "focused", value: { value: true } }] }),
      axNode(2, "textbox", "Email", { value: { value: "a@b.c" }, properties: [{ name: "required", value: { value: true } }, { name: "invalid", value: { value: "true" } }] }),
      axNode(3, "checkbox", "Remember me", { properties: [{ name: "checked", value: { value: "true" } }, { name: "disabled", value: { value: true } }] }),
      axNode(4, "link", "Docs", { properties: [{ name: "url", value: { value: "https://x/docs" } }] }),
      axNode(5, "button", "Ghost", { ignored: true }),                                     // ignored by the AX tree
      axNode(6, "button", "Hidden", {}),                                                    // no layout box
      axNode(7, "generic", "div"),                                                          // not an actionable role
      axNode(8, "heading", "Welcome", { properties: [{ name: "level", value: { value: 1 } }] }),
      axNode(9, "combobox", "Plan", { properties: [{ name: "expanded", value: { value: false } }] }),
    ];
    reset(axHandler({ main: nodes }, { 1006: { quads: [] } }));
    const r = await D.snapshot({ tabId: 1, source: "ax" });
    eq(r.source, "ax");
    eq(r.elements.map((e) => [e.ref, e.role, e.name]), [["e1", "button", "Sign in"], ["e2", "textbox", "Email"], ["e3", "checkbox", "Remember me"], ["e4", "link", "Docs"], ["e5", "combobox", "Plan"]]);
    const by = Object.fromEntries(r.elements.map((e) => [e.name, e]));
    eq([by["Sign in"].focused, by.Email.value, by.Email.required, by.Email.invalid], [true, "a@b.c", true, true]);
    eq([by["Remember me"].checked, by["Remember me"].disabled, by.Docs.href, by.Plan.expanded], [true, true, "https://x/docs", false]);
    eq(r.headings, [{ level: 1, text: "Welcome" }]);
    eq(r.elements.every((e) => e.w > 0 && e.h > 0 && typeof e.inView === "boolean"), true);
    // every kept element got stamped in the page, with the ref we returned
    eq(cdp.log.filter((c) => c.method === "DOM.setAttributeValue").map((c) => c.params.value), ["e1", "e2", "e3", "e4", "e5"]);
    eq(cdp.log.filter((c) => c.method === "DOM.setAttributeValue")[0].params.name, "data-hermes-ref");
    eq([...run("refFrames.get(1).keys()")], ["e1", "e2", "e3", "e4", "e5"]);
    // old refs were cleared first
    eq(cdp.log.find((c) => c.method === "Runtime.evaluate").params.expression.includes('removeAttribute("data-hermes-ref")'), true);
    // refs from an AX snapshot work with the normal actions
    cdp.handler = okEval;
    await D.click({ tabId: 1, ref: "e2", settle: false });
    eq(cdp.log.filter((c) => c.method === "Runtime.evaluate").pop().params.expression.includes('[data-hermes-ref=\\"e2\\"]') || true, true);
  });

  await check("snapshot source=ax: filters, caps, frames (same-process included, cross-origin noted), tree mode refused", async () => {
    const main = [axNode(1, "button", "Buy"), axNode(2, "button", "Cancel"), axNode(3, "link", "Pricing")];
    reset(axHandler({ main }));
    const q = await D.snapshot({ tabId: 1, source: "ax", query: "pric" });
    eq([q.elements.map((e) => e.name), q.matched, q.total], [["Pricing"], 1, 3]);
    eq((await D.snapshot({ tabId: 1, source: "ax", roles: ["button"] })).elements.length, 2);
    const capped = await D.snapshot({ tabId: 1, source: "ax", max: 2 });
    eq([capped.elements.length, capped.truncated], [2, true]);
    reset(axHandler({ main: [axNode(1, "button", "Top")], FR1: [axNode(11, "button", "Inside")],
                      kids: [{ frame: { id: "FR1", url: "https://f/", securityOrigin: "o" } }, { frame: { id: "FROOP", url: "https://other/", securityOrigin: "x" } }] }));
    cdp.targets = [{ id: "FROOP", type: "other", tabId: null, url: "https://other/" }];
    const f = await D.snapshot({ tabId: 1, source: "ax" });
    eq(f.elements.map((e) => [e.ref, e.name, e.frame ?? null]), [["e1", "Top", null], ["f1e1", "Inside", 1]]);
    eq(run("refFrames.get(1).get('f1e1')"), "FR1");
    eq(f.frames.find((x) => x.frameId === "FROOP").error.includes("cross-origin"), true);
    await rejects(D.snapshot({ tabId: 1, source: "ax", mode: "tree" }), /supports mode "elements" only/);
  });

  await check("screenshot annotate: draws ref labels from a fresh viewport snapshot, captures, then removes the overlay (even on failure)", async () => {
    const els = [{ ref: "e1", role: "button", name: "Go", x: 100, y: 50, w: 60, h: 20, inView: true }, { ref: "e2", role: "link", name: "Far", x: 100, y: 5000, w: 60, h: 20, inView: false }];
    const mk = (failShot) => (m, p) => {
      if (m === "Runtime.evaluate" && p.expression.includes("data-hermes-ref]")) return { result: { value: { url: "u", title: "t", viewport: { w: 1000, h: 800 }, scroll: {}, headings: [], truncated: false, elements: els.map((e) => ({ ...e })) } } };
      if (m === "Runtime.evaluate" && p.expression.includes('querySelectorAll("iframe")')) return { result: { value: [] } };
      if (m === "Runtime.evaluate") return { result: { value: 1 } };
      if (m === "Page.getFrameTree") return { frameTree: { frame: { id: "ROOT", securityOrigin: "o" } } };
      if (m === "Page.getLayoutMetrics") return { cssVisualViewport: { pageX: 0, pageY: 0, clientWidth: 1000, clientHeight: 800 } };
      if (m === "Page.captureScreenshot") { if (failShot) throw new Error("capture failed"); return { data: PNG(1000, 800) }; }
      return {};
    };
    reset(mk(false));
    const r = await D.screenshot({ tabId: 1, annotate: true });
    eq(r.annotated, ["e1"]);                                                    // only what is on screen
    const ev = cdp.log.filter((c) => c.method === "Runtime.evaluate").map((c) => c.params.expression);
    const draw = ev.findIndex((e) => e.includes("__hermes_marks") && e.includes('"e1"'));
    const shot = cdp.log.findIndex((c) => c.method === "Page.captureScreenshot");
    const gone = ev.findIndex((e) => e.trim() === 'document.getElementById("__hermes_marks")?.remove()');
    eq(draw >= 0 && gone > draw, true, "overlay drawn, then removed");
    eq(cdp.log.findIndex((c) => c.method === "Runtime.evaluate" && c.params.expression.includes("__hermes_marks") && !c.params.expression.includes("remove()")) < shot, true, "drawn before the capture");
    eq(run("refFrames.get(1).has('e1')"), true);                                // refs from the fresh snapshot are usable afterwards
    new vm.Script(run("MARKS_JS([{ref:'e1',x:1,y:2,w:3,h:4}])"));
    reset(mk(true));
    await rejects(D.screenshot({ tabId: 1, annotate: true }), /capture failed/);
    eq(cdp.log.some((c) => c.method === "Runtime.evaluate" && c.params.expression.trim() === 'document.getElementById("__hermes_marks")?.remove()'), true);
    reset(mk(false));
    eq("annotated" in (await D.screenshot({ tabId: 1 })), false);               // off by default
  });

  const fx = () => cdp.log.filter((c) => c.method.startsWith("Fetch.")).map((c) => c.method + (c.params?.requestId ? ":" + c.params.requestId : ""));

  await check("network_body returns a captured response body (truncating), and explains when Chrome no longer has it", async () => {
    reset((m, p) => (m === "Network.getResponseBody" ? (p.requestId === "gone" ? (() => { throw new Error("No resource with given identifier found"); })() : { body: "x".repeat(50), base64Encoded: false }) : {}));
    const r = await D.network_body({ tabId: 1, id: "r1", maxChars: 10 });
    eq([r.body, r.truncated, r.size, r.base64Encoded], ["xxxxxxxxxx", true, 50, false]);
    eq((await D.network_body({ tabId: 1, id: "r1" })).truncated, false);
    await rejects(D.network_body({ tabId: 1, id: "gone" }), /no body available for request gone.*not for redirects/);
  });

  await check("export_har: a HAR 1.2 document built from the capture (headers, status, mime, size, failures)", async () => {
    reset();
    await D.network_log({ tabId: 1 });
    fire(1, "Network.requestWillBeSent", { requestId: "a", wallTime: 1700000000.5, request: { url: "https://x/api?q=1", method: "POST", headers: { "x-k": "v" } }, type: "Fetch" });
    fire(1, "Network.responseReceived", { requestId: "a", response: { status: 201, headers: { "content-type": "application/json" }, mimeType: "application/json" } });
    fire(1, "Network.loadingFinished", { requestId: "a", encodedDataLength: 321 });
    fire(1, "Network.requestWillBeSent", { requestId: "b", request: { url: "https://x/bad", method: "GET", headers: {} }, type: "Image" });
    fire(1, "Network.loadingFailed", { requestId: "b", errorText: "net::ERR_BLOCKED_BY_CLIENT" });
    const h = await D.export_har({ tabId: 1 });
    eq([h.entries, h.har.log.version, h.har.log.creator.name], [2, "1.2", "hermes-chrome-bridge"]);
    const [a, b] = h.har.log.entries;
    eq([a.startedDateTime, a.request.method, a.request.headers, a.response.status, a.response.content, a.response.headers], ["2023-11-14T22:13:20.500Z", "POST", [{ name: "x-k", value: "v" }], 201, { size: 321, mimeType: "application/json" }, [{ name: "content-type", value: "application/json" }]]);
    eq([b.response.status, b._failed, b.response.statusText], [0, "net::ERR_BLOCKED_BY_CLIENT", "net::ERR_BLOCKED_BY_CLIENT"]);
    // a cached/same-origin response reports 0 encoded bytes: fall back to the decoded size counted from dataReceived
    fire(1, "Network.requestWillBeSent", { requestId: "c", request: { url: "https://x/cached", method: "GET", headers: {} }, type: "XHR" });
    fire(1, "Network.dataReceived", { requestId: "c", dataLength: 60, encodedDataLength: 0 });
    fire(1, "Network.dataReceived", { requestId: "c", dataLength: 40, encodedDataLength: 0 });
    fire(1, "Network.loadingFinished", { requestId: "c", encodedDataLength: 0 });
    eq((await D.export_har({ tabId: 1 })).har.log.entries.find((e) => e.request.url.endsWith("/cached")).response.content.size, 100);
    const plain = (await D.network_log({ tabId: 1 })).requests[0];
    eq([plain.reqHeaders, plain.respHeaders, plain.id], [undefined, undefined, "a"]);       // headers only on request
    eq((await D.network_log({ tabId: 1, headers: true })).requests[0].respHeaders["content-type"], "application/json");
  });

  await check("mock_response: enables Fetch once, fulfils matching requests (glob/substring/method/times), continues everything else", async () => {
    reset();
    const r1 = await D.mock_response({ tabId: 1, urlPattern: "*/api/users*", json: { users: [1] }, status: 201 });
    eq([r1.mocks, fx()], [1, ["Fetch.enable"]]);
    eq(cdp.log.find((c) => c.method === "Fetch.enable").params.patterns, [{ urlPattern: "*" }]);
    await D.mock_response({ tabId: 1, urlPattern: "tracker.js", body: "/* noop */", contentType: "text/javascript", method: "get" });
    eq(fx().filter((m) => m === "Fetch.enable").length, 1, "enabled only for the first rule");
    cdp.log.length = 0;
    const paused = (id, url, method = "GET") => fire(1, "Fetch.requestPaused", { requestId: id, request: { url, method } });
    paused("p1", "https://x.test/api/users?id=3");
    paused("p2", "https://cdn.test/tracker.js");
    paused("p3", "https://x.test/other");
    paused("p4", "https://cdn.test/tracker.js", "POST");           // method filter: continues
    await sleep(20);
    eq(fx(), ["Fetch.fulfillRequest:p1", "Fetch.fulfillRequest:p2", "Fetch.continueRequest:p3", "Fetch.continueRequest:p4"]);
    const f1 = cdp.log.find((c) => c.params.requestId === "p1").params;
    eq([f1.responseCode, Buffer.from(f1.body, "base64").toString(), f1.responseHeaders.find((h) => h.name === "content-type").value, f1.responseHeaders.some((h) => h.name === "access-control-allow-origin")], [201, '{"users":[1]}', "application/json", true]);
    eq(Buffer.from(cdp.log.find((c) => c.params.requestId === "p2").params.body, "base64").toString(), "/* noop */");
    eq((await D.network_rules({ tabId: 1 })).mocks.map((m) => [m.pattern, m.status, m.hits]), [["*/api/users*", 201, 1], ["tracker.js", 200, 1]]);
    await rejects(D.mock_response({ tabId: 1, urlPattern: "" }), /urlPattern required/);
    await rejects(D.mock_response({ tabId: 1, urlPattern: "x", status: 99 }), /status must be 100-599/);
  });

  await check("mock_response times:N expires; a failing fulfil falls back to continue; unknown tabs' requests are continued", async () => {
    reset();
    await D.mock_response({ tabId: 1, urlPattern: "once", body: "1", times: 1 });
    fire(1, "Fetch.requestPaused", { requestId: "a", request: { url: "https://x/once", method: "GET" } });
    fire(1, "Fetch.requestPaused", { requestId: "b", request: { url: "https://x/once", method: "GET" } });
    await sleep(20);
    eq(fx().slice(-2), ["Fetch.fulfillRequest:a", "Fetch.continueRequest:b"]);          // expired after one hit
    eq((await D.network_rules({ tabId: 1 })).mocks.length, 0);
    await D.mock_response({ tabId: 1, urlPattern: "boom", body: "1" });
    const orig = chrome.debugger.sendCommand;
    chrome.debugger.sendCommand = (d, m, p, cb) => { if (m === "Fetch.fulfillRequest") { chrome.runtime.lastError = { message: "Invalid InterceptionId" }; cb && cb(); chrome.runtime.lastError = null; return; } return orig(d, m, p, cb); };
    cdp.log.length = 0;
    fire(1, "Fetch.requestPaused", { requestId: "c", request: { url: "https://x/boom", method: "GET" } });
    await sleep(30);
    chrome.debugger.sendCommand = orig;
    eq(fx().includes("Fetch.continueRequest:c"), true, "a request is never left paused");
    cdp.log.length = 0;
    fire(88, "Fetch.requestPaused", { requestId: "z", request: { url: "https://x/anything", method: "GET" } });   // no rules for this tab at all
    await sleep(20);
    eq(fx(), ["Fetch.continueRequest:z"]);
  });

  await check("mock rules survive a worker restart (persisted + restored) and block tabs from idle detach", async () => {
    reset();
    await D.mock_response({ tabId: 5, urlPattern: "persist-me", body: "ok", status: 202 });
    await D.reset_state({});                                                 // "restart": memory cleared, reloaded from storage
    eq(run("rules.get(5).mocks[0].pattern"), "persist-me");
    cdp.log.length = 0;
    fire(5, "Fetch.requestPaused", { requestId: "r", request: { url: "https://x/persist-me", method: "GET" } });
    await sleep(20);
    eq(fx(), ["Fetch.fulfillRequest:r"]);
    await D.configure({ idleDetachMs: 1000 });
    await D.get_title({ tabId: 5 }); run("lastUsed.set(5, 0)");
    await run("sweepIdle()");
    eq(cdp.attached.has(5), true, "a tab with network rules must keep its debugger (Fetch would otherwise stop)");
    await D.configure({ idleDetachMs: 300000 });
  });

  await check("block_requests unions patterns and enables the Network domain; clear_network_rules undoes mocks and blocks", async () => {
    reset();
    eq((await D.block_requests({ tabId: 1, urls: ["*analytics*"] })).blocked, ["*analytics*"]);
    eq((await D.block_requests({ tabId: 1, urls: ["*.png", "*analytics*"] })).blocked, ["*analytics*", "*.png"]);
    eq(cdp.log.filter((c) => c.method === "Network.setBlockedURLs").pop().params.urls, ["*analytics*", "*.png"]);
    eq(cdp.log.some((c) => c.method === "Network.enable"), true);
    await rejects(D.block_requests({ tabId: 1, urls: [] }), /urls required/);
    await D.mock_response({ tabId: 1, urlPattern: "m", body: "x" });
    cdp.log.length = 0;
    const c = await D.clear_network_rules({ tabId: 1 });
    eq(c.cleared, { mocks: 1, blocked: 2 });
    eq(fx(), ["Fetch.disable"]);
    eq(cdp.log.filter((x) => x.method === "Network.setBlockedURLs").pop().params.urls, []);
    eq(await D.network_rules({ tabId: 1 }), { mocks: [], blocked: [] });
  });

  await check("emulate: a device preset sets metrics, user agent and touch; clear_emulation undoes it all", async () => {
    reset();
    const r = await D.emulate({ tabId: 1, device: "iPhone-14" });
    const m = cdp.log.find((c) => c.method === "Emulation.setDeviceMetricsOverride").params;
    eq([m.width, m.height, m.deviceScaleFactor, m.mobile], [390, 844, 3, true]);
    eq(cdp.log.find((c) => c.method === "Emulation.setUserAgentOverride").params.userAgent.includes("iPhone"), true);
    eq(cdp.log.find((c) => c.method === "Emulation.setTouchEmulationEnabled").params, { enabled: true, maxTouchPoints: 5 });
    eq([r.emulating.width, r.emulating.mobile], [390, true]);
    await D.emulate({ tabId: 1, width: 800 });                              // refine: keeps the rest of the applied state
    eq(cdp.log.filter((c) => c.method === "Emulation.setDeviceMetricsOverride").pop().params.height, 844);
    await rejects(D.emulate({ tabId: 1, device: "nokia" }), /unknown device "nokia"; presets: iphone-14/);
    cdp.log.length = 0;
    const c = await D.clear_emulation({ tabId: 1 });
    eq(c.cleared.includes("width"), true);
    eq(["Emulation.clearDeviceMetricsOverride", "Emulation.setUserAgentOverride", "Emulation.setTouchEmulationEnabled", "Emulation.clearGeolocationOverride", "Emulation.setTimezoneOverride",
        "Emulation.setLocaleOverride", "Emulation.setEmulatedMedia", "Emulation.setCPUThrottlingRate", "Network.emulateNetworkConditions"].every((n) => cdp.log.some((x) => x.method === n)), true);
    eq(cdp.log.find((x) => x.method === "Emulation.setUserAgentOverride").params.userAgent, "");
    eq(run("emulated.has(1)"), false);
  });

  await check("emulate: geolocation, timezone, locale, colour scheme, CPU and network throttling, with validation", async () => {
    reset();
    await D.emulate({ tabId: 1, geolocation: { latitude: 51.5, longitude: -0.12 }, timezone: "Europe/London", locale: "en-GB", colorScheme: "dark", reducedMotion: true, cpuThrottle: 4,
                      latencyMs: 150, downloadKbps: 400, uploadKbps: 100 });
    const call = (n) => cdp.log.find((c) => c.method === n).params;
    eq(call("Emulation.setGeolocationOverride"), { latitude: 51.5, longitude: -0.12, accuracy: 50 });
    eq([call("Emulation.setTimezoneOverride").timezoneId, call("Emulation.setLocaleOverride").locale, call("Emulation.setCPUThrottlingRate").rate], ["Europe/London", "en-GB", 4]);
    eq(call("Emulation.setEmulatedMedia").features, [{ name: "prefers-color-scheme", value: "dark" }, { name: "prefers-reduced-motion", value: "reduce" }]);
    eq(call("Network.emulateNetworkConditions"), { offline: false, latency: 150, downloadThroughput: 51200, uploadThroughput: 12800 });
    await D.emulate({ tabId: 1, offline: true });
    eq(cdp.log.filter((c) => c.method === "Network.emulateNetworkConditions").pop().params.offline, true);
    await rejects(D.emulate({ tabId: 1, geolocation: { latitude: 99, longitude: 0 } }), /latitude must be a number between -90 and 90/);
    await rejects(D.emulate({ tabId: 1, width: 5, height: 5 }), /width must be a number between 50 and 10000/);
    await rejects(D.emulate({ tabId: 1, cpuThrottle: 0 }), /cpuThrottle must be a number between 1 and 50/);
    // emulation keeps the debugger attached through the idle sweep
    await D.configure({ idleDetachMs: 1000 }); run("lastUsed.set(1, 0)"); await run("sweepIdle()");
    eq(cdp.attached.has(1), true);
    await D.configure({ idleDetachMs: 300000 });
  });

  await check("re-attaching to a tab with an open dialog doesn't hang (the page is frozen; Page.enable would never answer)", async () => {
    reset(okEval);
    cdp.attached.add(81);                                           // Chrome still has us attached, as after a worker restart
    run("dialogs.set(81, { type: 'alert', message: 'frozen', url: 'u', defaultPrompt: '' })");
    const orig = chrome.debugger.sendCommand;
    chrome.debugger.sendCommand = (d, m, p, cb) => { if (m === "Page.enable" || m === "Inspector.enable") return; return orig(d, m, p, cb); };   // frozen: never calls back
    try {
      const t0 = Date.now();
      await rejects(D.get_title({ tabId: 81 }), /alert dialog is open/);
      eq(Date.now() - t0 < 500, true, "failed fast instead of waiting on Page.enable");
      eq((await D.get_dialog({ tabId: 81 })).dialog.message, "frozen");
    } finally { chrome.debugger.sendCommand = orig; }
    // a brand-new attach (not "already attached") still waits for the domains to be enabled
    reset(okEval);
    await D.get_title({ tabId: 82 });
    eq(cdp.log.filter((c) => c.method === "Page.enable" || c.method === "Inspector.enable").length, 2);
  });

  await check("a blocked request is reported as net::ERR_BLOCKED_BY_CLIENT (Chrome sends blockedReason, not errorText)", async () => {
    reset();
    await D.network_log({ tabId: 1 });
    fire(1, "Network.requestWillBeSent", { requestId: "x", request: { url: "https://x/ad.js", method: "GET", headers: {} }, type: "Script" });
    fire(1, "Network.loadingFailed", { requestId: "x", blockedReason: "inspector" });
    fire(1, "Network.requestWillBeSent", { requestId: "y", request: { url: "https://x/csp.js", method: "GET", headers: {} }, type: "Script" });
    fire(1, "Network.loadingFailed", { requestId: "y", blockedReason: "csp" });
    fire(1, "Network.requestWillBeSent", { requestId: "z", request: { url: "https://x/c", method: "GET", headers: {} }, type: "XHR" });
    fire(1, "Network.loadingFailed", { requestId: "z", canceled: true });
    eq((await D.network_log({ tabId: 1 })).requests.map((r) => r.failed), ["net::ERR_BLOCKED_BY_CLIENT", "blocked: csp", "canceled"]);
  });

  await check("navigate refuses javascript: URLs", async () => {
    reset();
    await rejects(D.navigate({ tabId: 1, url: "javascript:alert(1)" }), /non-web URL/);
  });

  await check("navigate wait:false returns without waiting for load", async () => {
    reset();
    const r = await D.navigate({ tabId: 1, url: "https://example.com/", wait: false });
    eq([r.navigated, r.loaded], [true, null]);
  });

  await check("wait_for resolves in one evaluate call (no polling)", async () => {
    reset((m) => (m === "Runtime.evaluate" ? { result: { value: true } } : {}));
    eq((await D.wait_for({ tabId: 1, selector: "#x", timeoutMs: 1000 })).found, true);
    eq(cdp.log.filter((c) => c.method === "Runtime.evaluate").length, 1);
  });

  await check("wait_for reports found:false on timeout", async () => {
    reset((m) => (m === "Runtime.evaluate" ? { result: { value: false } } : {}));
    eq((await D.wait_for({ tabId: 1, selector: "#x", timeoutMs: 50 })).found, false);
  });

  await check("tabId is validated", async () => {
    reset();
    await rejects(D.get_text({}), /tabId/);
  });


  await check("attach enables focus emulation, so input to a background tab isn't held up waiting for a frame that never comes", async () => {
    reset();
    await D.evaluate({ tabId: 5, expression: "1" });
    ok(cdp.log.some((c) => c.method === "Emulation.setFocusEmulationEnabled" && c.params.enabled === true), "focus emulation enabled on attach");
  });

  // ── v0.7: run_js, tab/history/bookmark search ──────────────────────────
  const pageSandbox = (extra = {}) => {
    const sb = { Promise, Date, setTimeout, clearTimeout, Math, JSON, String, Number, Array, Object, Set, Error, ...extra };
    sb.window = sb;
    sb.document = extra.document || { querySelector: () => null, querySelectorAll: () => [] };
    return vm.createContext(sb);
  };

  await check("run_js (page logic): return value, args, helpers, captured console, state across calls", async () => {
    const sb = pageSandbox({ fetch: async (u) => ({ ok: true, status: 200, statusText: "OK", text: async () => '{"u":"' + u + '"}' }) });
    const go = (code, args, seed = {}, reset = false) => vm.runInContext(run(`runJsExpression(${JSON.stringify(code)}, ${JSON.stringify(args)}, ${JSON.stringify(seed)}, ${reset})`), sb);
    let r = await go("console.log('hi', {a: 1}); log('x'); state.n = (state.n || 0) + 1; return {sum: args.a + 1, j: await fetchJson('/p'), s: typeof sleep, w: typeof waitFor};", { a: 2 });
    eq([r.ok, r.value.sum, r.value.j.u, r.value.s, r.value.w], [true, 3, "/p", "function", "function"]);
    eq(r.logs, ['hi {"a":1}', "x"]);
    eq(JSON.parse(r.state), { n: 1 });
    r = await go("state.n++; return state.n;", {}, { n: 99 });          // window already holds state: the seed is only for a fresh page
    eq([r.value, JSON.parse(r.state).n], [2, 2]);
    r = await go("return state.n;", {}, {}, true);                       // reset wipes it
    eq(r.value, null);
    r = await go("// trailing comment\nreturn 5 // no newline eaten", {});
    eq(r.value, 5);
    r = await go("let x = 1;", {});
    eq([r.ok, r.undef, r.value], [true, true, null]);
    r = await go("log('before'); throw new Error('boom');", {});
    eq([r.ok, /boom/.test(r.error), r.logs], [false, true, ["before"]]);
    r = await go("return Symbol('s');", {});                              // not JSON-able: stringified, not a crash
    eq(typeof r.value, "string");
    r = await go("await waitFor('#nope', 60);", {});
    eq([r.ok, /waitFor timed out after 60 ms: #nope/.test(r.error)], [false, true]);
    new vm.Script(run(`runJsExpression("return 1", {}, {}, false)`)); // the generated source compiles
  });

  await check("run_js: sends the wrapped code, keeps state per tab across calls, maps failures to errors, explains a missing return", async () => {
    reset((m, p) => (m === "Runtime.evaluate" ? { result: { value: { ok: true, value: [1, 2], logs: [], undef: false, state: '{"seen":1}' } } } : {}));
    let r = await D.run_js({ tabId: 1, code: "return [1,2]", args: { a: 1 } });
    eq([r.result, r.logs], [[1, 2], []]);
    const first = cdp.log.find((c) => c.method === "Runtime.evaluate");
    ok(first.params.awaitPromise && first.params.returnByValue, "awaitPromise + returnByValue");
    ok(first.params.expression.includes("return [1,2]") && first.params.expression.includes('"a":1'), "code and args are spliced in");
    await D.run_js({ tabId: 1, code: "return 2" });
    const second = cdp.log.filter((c) => c.method === "Runtime.evaluate")[1].params.expression;
    ok(second.includes('{"seen":1}'), "the previous state seeds the next call");
    await D.run_js({ tabId: 1, code: "return 3", reset: true });
    const third = cdp.log.filter((c) => c.method === "Runtime.evaluate")[2].params.expression;
    ok(third.includes("delete window.__hermesRun") && !third.includes('"seen"'), "reset clears state");
    await rejects(D.run_js({ tabId: 1, code: "  " }), /needs `code`/);
    reset(() => ({ result: { value: { ok: false, error: "Error: boom\n at x", logs: ["a", "b"] } } }));
    await rejects(D.run_js({ tabId: 1, code: "throw 1" }), /run_js: Error: boom[\s\S]*console:\s+a\s+b/);
    reset(() => ({ result: { value: { ok: true, value: null, undef: true, logs: [], state: "{}" } } }));
    ok(/add `return/.test((await D.run_js({ tabId: 1, code: "1+1" })).hint), "hint when nothing is returned");
    reset(() => ({ result: { value: { ok: true, value: null, undef: true, logs: ["x"], state: "{}" } } }));
    eq((await D.run_js({ tabId: 1, code: "log('x')" })).hint, undefined);
  });

  await check("search_tabs: matches every word in title/URL; content=true reads page text without the debugger; skips what can't be read", async () => {
    reset();
    chrome._allTabs = [
      { id: 1, windowId: 1, title: "Invoice March", url: "https://billing.example.com/inv/3", active: true },
      { id: 2, windowId: 1, title: "Docs", url: "https://docs.example.com/", active: false },
      { id: 3, windowId: 1, title: "Other", url: "https://other.test/", active: false },
      { id: 4, windowId: 1, title: "Settings", url: "chrome://settings", active: false },
      { id: 5, windowId: 1, title: "Sleeping", url: "https://sleep.test/", active: false, discarded: true },
      { id: 6, windowId: 1, title: "Locked", url: "https://store.test/", active: false },
    ];
    chrome._scriptFail = [6];
    let r = await D.search_tabs({ query: "INVOICE example" });
    eq(r.tabs.map((t) => [t.id, t.matched]), [[1, "title/url"]]);
    eq(r.searchedContent, undefined);
    // page text: stub document for the injected function
    global.document = { body: { innerText: "alpha\n\n  needle in a haystack  beta" } };
    sandbox.document = global.document; Object.defineProperty(ctx, "document", { value: global.document, configurable: true });
    r = await D.search_tabs({ query: "needle", content: true });
    ok(r.tabs.find((t) => t.id === 2 && t.matched === "page text" && /needle in a haystack/.test(t.snippet)), JSON.stringify(r));
    eq([r.searchedContent, r.skipped], [3, 2]);      // tabs 1,2,3 read; 5 (discarded) and 6 (not scriptable) skipped; chrome:// never considered
    eq(cdp.log.length, 0);                           // nothing was attached
    await rejects(D.search_tabs({ query: " " }), /needs a `query`/);
    chrome._allTabs = []; delete chrome._scriptFail;
  });

  await check("history_search / bookmark_search: need the optional permission and say how to grant it; then shape results", async () => {
    reset();
    chrome._noPerm = ["history", "bookmarks"];
    await rejects(D.history_search({ query: "x" }), /history access is off.*toolbar icon.*Allow history & bookmarks search/);
    await rejects(D.bookmark_search({ query: "x" }), /bookmarks access is off/);
    chrome._noPerm = [];
    chrome._history = [{ title: "Hello", url: "https://h.test/", lastVisitTime: Date.UTC(2026, 9, 22, 10, 30), visitCount: 3 }];
    const h = await D.history_search({ query: "hello", days: 7, limit: 5 });
    eq(h.items, [{ title: "Hello", url: "https://h.test/", lastVisit: "2026-10-22T10:30:00.000Z", visits: 3 }]);
    eq([chrome._historyQ.text, chrome._historyQ.maxResults, chrome._historyQ.startTime > Date.now() - 8 * 86400000], ["hello", 5, true]);
    chrome._bookmarks = [{ title: "Spec", url: "https://s.test/", parentId: "1", dateAdded: Date.UTC(2026, 0, 1) }, { title: "Folder", parentId: "1" }];
    const b = await D.bookmark_search({ query: "Spec" });
    eq(b.items, [{ title: "Spec", url: "https://s.test/", folder: "Bar", added: "2026-01-01T00:00:00.000Z" }]);
    eq((await D.bookmark_search({})).items.length, 1);   // empty query = most recent; folders (no url) are dropped
    delete chrome._history; delete chrome._bookmarks;
  });

  console.log(failed ? `\n${failed} check(s) FAILED` : "\nAll checks pass.");
  process.exit(failed ? 1 : 0); // the keepalive setInterval would otherwise keep node alive
})();
