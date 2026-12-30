// Hermes Chrome Bridge — background service worker.
// Owns a single WebSocket to ws://localhost:9333, multiplexes Chrome
// DevTools Protocol commands per incoming request id. One request → one
// response. No request is dropped on the floor; if the WS is down we
// return a structured error to the caller.
//
// Manifest v3 service workers get torn down after ~30s of inactivity.
// We wake on WS message, command, or any debugger event we listen for.

const WS_URL = "ws://localhost:9333";
const RECONNECT_BASE_MS = 500;
const RECONNECT_MAX_MS = 8000;
const KEEPALIVE_MS = 20_000;
const REPLACED_CLOSE_CODE = 4001; // relay: a newer extension instance took over
const REPLACED_BACKOFF_MS = 20_000;
const ALARM_NAME = "hermes-bridge-wake";

// Per-tab debugger session: { tabId -> { attached: bool } }
const sessions = new Map();

// Runtime config (persisted in chrome.storage.local).
//   dialogPolicy: "manual" (default; commands fail fast while a JS dialog is
//                 open until handle_dialog) | "accept" | "dismiss" (auto)
//   idleDetachMs: detach the debugger from tabs unused for this long, which
//                 also removes Chrome's "started debugging this browser" bar
//                 (0 = never). Re-attaching is automatic on the next command.
//   tabGroup:     name of the Chrome tab group that new_tab puts agent-opened
//                 tabs into ("" = don't group). Existing tabs are never moved
//                 unless group_tab is called on them.
//   settleMs:     after click/press_key/select_option/form_fill/navigate, wait
//                 until the page has had no DOM changes for this long (and any
//                 navigation has finished) before replying; 0 disables. A
//                 per-call `settle: false` or `settleMs` overrides it.
//   browserLabel: name shown by list_browsers when several Chrome profiles
//                 are connected to one relay.
//   indicator:    show a small "Hermes is controlling this tab" badge on the page
//                 (and the toolbar icon) while the agent is active there.
//   actionTimeoutMs: how long click/click_by_text wait for the target to be
//                 visible, enabled, still, and not covered by something else
//                 (cookie banner, modal) before failing with the reason; 0 = skip
//                 the checks. Per call: `force: true`.
const config = { dialogPolicy: "manual", idleDetachMs: 300_000, tabGroup: "Hermes", settleMs: 200, browserLabel: "", indicator: true, actionTimeoutMs: 1500 };
const START_TIME = Date.now();
const dragData = new Map();        // tabId -> data Chrome handed us when a native (HTML5) drag started
const chooserWaiters = new Map(); // tabId -> {resolve} waiting for a native file chooser to open
const rules = new Map();           // tabId -> {mocks: [...], blocked: [...]} network rules (Fetch domain / blocked URLs)
const emulated = new Map();        // tabId -> the emulation currently applied
const crashed = new Map();         // tabId -> when Chrome reported the renderer crashed ("Aw, Snap!")
const actionStart = new Map();   // tabId -> when the current command began (to spot tabs it opened)
const events = [];               // recent things that happened between commands
let eventSeq = 0;
function pushEvent(e) {
  events.push({ seq: ++eventSeq, at: Date.now(), ...e });
  if (events.length > 200) events.shift();
}
let configReady = Promise.resolve();

// A stable id for this Chrome profile, so the relay can tell profiles apart
// (and let a reconnecting profile replace only its own old connection).
let identityPromise = null;
function getIdentity() {
  if (!identityPromise) {
    identityPromise = (async () => {
      const got = await chrome.storage.local.get("browserId").catch(() => ({}));
      let id = got?.browserId;
      if (!id) {
        id = crypto.randomUUID();
        await chrome.storage.local.set({ browserId: id }).catch(() => {});
      }
      return id;
    })();
  }
  return identityPromise;
}
const lastUsed = new Map();   // tabId -> ms of last command
const dialogs = new Map();    // tabId -> open JS dialog {type, message, url, defaultPrompt}
const dialogLog = [];         // dialogs auto-handled by policy (newest last, capped)
const nets = new Map();       // tabId -> {on, inflight: Map, last, log: [], byId: Map}
const consoles = new Map();   // tabId -> {entries: []}
const refFrames = new Map();  // tabId -> Map(ref -> frameId|null) from the last snapshot
const LOG_CAP = 500;

let ws = null;
let wsReady = null; // resolves to a connected ws; recreated on reconnect
let wsReadyResolve = null;
let wsReadyReject = null;
let reconnectAttempts = 0;
let keepaliveTimer = null;

function log(...args) {
  console.log("[hermes-bridge]", ...args);
}

function broadcastStatus() {
  chrome.runtime.sendMessage({ kind: "status", connected: ws?.readyState === 1, tabId: activeTabId() }).catch(() => {});
}

function activeTabId() {
  // The "active" tab is whichever one the agent most recently attached
  // to. If none, fall back to the current window's active tab.
  return sessions.size > 0
    ? [...sessions.entries()].find(([, s]) => s.attached)?.[0] ?? null
    : null;
}

function scheduleReconnect(minDelay = 0) {
  const delay = Math.max(minDelay, Math.min(RECONNECT_BASE_MS * 2 ** reconnectAttempts, RECONNECT_MAX_MS));
  reconnectAttempts++;
  setTimeout(connect, delay + Math.random() * 250);
}

function startKeepalive() {
  if (keepaliveTimer) clearInterval(keepaliveTimer);
  keepaliveTimer = setInterval(() => {
    if (ws?.readyState === 1) {
      try { ws.send(JSON.stringify({ kind: "ping" })); } catch {}
    }
  }, KEEPALIVE_MS);
}

function connect() {
  if (ws && (ws.readyState === 0 || ws.readyState === 1)) return;
  try {
    ws = new WebSocket(WS_URL);
  } catch (e) {
    log("ws constructor failed:", e.message);
    scheduleReconnect();
    return;
  }

  ws.addEventListener("open", () => {
    log("ws connected");
    reconnectAttempts = 0;
    // Identify ourselves to the server so it routes us as the
    // extension instead of an agent. Without this hello the server's
    // 5s "first message required" timeout fires and closes us. It must
    // be the first frame, so send it before waking any queued sendWs().
    const sock = ws;
    Promise.all([getIdentity(), configReady]).then(([id]) => {
      if (ws !== sock || sock.readyState !== 1) return;
      try {
        sock.send(JSON.stringify({
          kind: "extension", browserId: id, label: config.browserLabel || `chrome-${id.slice(0, 4)}`,
          version: chrome.runtime.getManifest().version, userAgent: typeof navigator !== "undefined" ? navigator.userAgent : "",
          extensionId: chrome.runtime.id,
        }));
      } catch {}
      wsReadyResolve?.(sock);
      startKeepalive();
      broadcastStatus();
    });
  });

  ws.addEventListener("message", (ev) => onWsMessage(ev.data).catch((e) => log("onWsMessage error:", e?.message || e)));

  ws.addEventListener("close", (ev) => {
    // Surface the close code + reason so the next failure is
    // self-diagnosing. MV3 SW teardowns show code=1006 reason="".
    log(`ws closed code=${ev.code} reason="${ev.reason || ""}" wasClean=${ev.wasClean}`);
    // Only reset state if this is still the active WS — if a
    // replacement was already created (race with init()), don't
    // orphan it by nulling the module-level reference.
    if (ws !== ev.target) return;
    ws = null;
    wsReady = new Promise((res, rej) => { wsReadyResolve = res; wsReadyReject = rej; });
    if (keepaliveTimer) { clearInterval(keepaliveTimer); keepaliveTimer = null; }
    broadcastStatus();
    // A second Chrome profile/instance evicted us. Reconnecting at once
    // would evict it right back, so back off hard instead of ping-ponging.
    scheduleReconnect(ev.code === REPLACED_CLOSE_CODE ? REPLACED_BACKOFF_MS : 0);
  });

  ws.addEventListener("error", (e) => {
    log("ws error:", e?.message || e);
    // close handler will run
  });
}

async function sendWs(obj) {
  // Wait for an open connection, send the message. Throws if connection
  // never comes up within a short window so callers don't hang forever.
  if (!wsReady) wsReady = new Promise((res, rej) => { wsReadyResolve = res; wsReadyReject = rej; });
  const ready = await Promise.race([
    wsReady,
    new Promise((_, rej) => setTimeout(() => rej(new Error("ws not ready in 2s")), 2000)),
  ]);
  ready.send(JSON.stringify(obj));
}

// Reply to the relay; a lost reply otherwise leaves the agent waiting out
// its full timeout with no clue why, so at least leave a trace.
function reply(obj) {
  return sendWs(obj).catch((e) => log(`reply for id=${obj.id} not delivered:`, e?.message || e));
}

// ── Chrome DevTools Protocol helpers ────────────────────────────────

// Chrome's raw debugger errors are cryptic; say what to do about them.
function friendly(msg) {
  if (/Cannot access a chrome:\/\/|Cannot access contents of (the )?(url|page)|extensions gallery|Cannot attach to this target/i.test(msg)) {
    return `this page can't be controlled by an extension (chrome:// pages, the Chrome Web Store and some other extensions' pages are off limits): ${msg}`;
  }
  if (/Another debugger is already attached/i.test(msg)) return `DevTools or another extension is already attached to this tab; close it and retry: ${msg}`;
  if (/No tab with given id|No target with given id/i.test(msg)) return `that tab no longer exists (was it closed?): ${msg}`;
  return msg;
}

const NOT_ATTACHED_RE = /not attached|detached|No target with given id|Cannot access/i;

function attach(tabId) {
  if (sessions.get(tabId)?.attached) return Promise.resolve();
  return new Promise((resolve, reject) => {
    chrome.debugger.attach({ tabId }, "1.3", () => {
      const err = chrome.runtime.lastError?.message;
      // The MV3 worker is torn down regularly, which wipes `sessions` while
      // Chrome keeps the debugger attached to us. Re-attaching then reports
      // "already attached" — that is success, not failure.
      if (err && !/already attached/i.test(err)) {
        // A tab Chrome discarded to save memory has no process to attach to.
        return chrome.tabs.get(tabId).then((t) => reject(new Error(t?.discarded ? "this tab was discarded by Chrome to save memory; call reload (or activate_tab) to bring it back" : friendly(err))), () => reject(new Error(friendly(err))));
      }
      sessions.set(tabId, { attached: true });
      // Page events (JS dialogs) and crashes only flow once these domains are enabled.
      // (Resolves "tolerated" when Chrome said "already attached": either our own
      // attachment from before a worker restart, or someone else's — see sendCdp.)
      const tolerated = err ? "tolerated" : undefined;
      const enable = () => sendCdpOnce({ tabId }, "Page.enable", {}).catch(() => {}).then(() => sendCdpOnce({ tabId }, "Inspector.enable", {})).then(() => sendCdpOnce({ tabId }, "Emulation.setFocusEmulationEnabled", { enabled: true })).catch(() => {});
      if (tolerated) {
        // Already attached (before a worker restart): the domains are already enabled, and if a
        // JS dialog is open the page is frozen so these calls would block forever. Don't wait.
        enable();
        resolve(tolerated);
      } else {
        enable().then(() => resolve());
      }
    });
  });
}

// Refs from the last snapshot and open-dialog flags would otherwise vanish
// whenever Chrome restarts the worker, turning the next click into a baffling
// "unknown ref" (or a hang on a dialog we no longer know about).
let stateReady = Promise.resolve();
let persistTimer = null;
function persistState() {
  clearTimeout(persistTimer);
  persistTimer = setTimeout(() => {
    chrome.storage.session?.set({ state: { refs: [...refFrames].map(([t, m]) => [t, [...m]]), dialogs: [...dialogs], rules: [...rules] } }).catch(() => {});
  }, 150);
}

function forgetTab(tabId) {
  sessions.delete(tabId);
  dialogs.delete(tabId);
  nets.delete(tabId);
  consoles.delete(tabId);
  refFrames.delete(tabId);
  lastUsed.delete(tabId);
  crashed.delete(tabId);
  rules.delete(tabId);
  jsState.delete(tabId);
  emulated.delete(tabId);
  actionStart.delete(tabId);
  indicatorAt.delete(tabId);
  chrome.action?.setBadgeText({ tabId, text: "" }).catch(() => {});
  persistState();
}

function detach(tabId) {
  return new Promise((resolve) => {
    chrome.debugger.detach({ tabId }, () => {
      void chrome.runtime.lastError;
      forgetTab(tabId);
      resolve();
    });
  });
}

function sendCdpOnce(debuggee, method, params) {
  return new Promise((resolve, reject) => {
    chrome.debugger.sendCommand(debuggee, method, params, (result) => {
      if (chrome.runtime.lastError) return reject(new Error(chrome.runtime.lastError.message));
      resolve(result);
    });
  });
}

// Send a CDP command to the tab. If Chrome says the debugger has gone
// (user dismissed the infobar, tab crashed/discarded, worker restarted)
// re-attach once and retry instead of failing forever on a stale session.
// Input.* events are dispatched at browser level, so viewport coordinates
// reach iframes without any frame routing; Runtime.* needs resolveFrame().
async function sendCdp(tabId, method, params = {}) {
  try {
    return await sendCdpOnce({ tabId }, method, params);
  } catch (e) {
    if (!NOT_ATTACHED_RE.test(e.message)) throw new Error(friendly(e.message));
    sessions.delete(tabId);
    const how = await attach(tabId);
    try { return await sendCdpOnce({ tabId }, method, params); } catch (e2) {
      // We were told "already attached" yet can't use the tab: the other attachment isn't ours.
      if (how === "tolerated" && NOT_ATTACHED_RE.test(e2.message)) throw new Error(friendly("Another debugger is already attached to the tab with id: " + tabId));
      throw new Error(friendly(e2.message));
    }
  }
}

// A small badge on the page (closed shadow root, click-through) and on the
// toolbar icon while the agent is working in a tab. It removes itself a few
// seconds after the last command, hides during screenshots, and is skipped
// by snapshot. Fire-and-forget: it must never delay or hang a command.
const indicatorAt = new Map();
const INDICATOR_JS = (ms) => `(() => {
  let h = document.getElementById("__hermes_indicator");
  if (!h) {
    h = document.createElement("div");
    h.id = "__hermes_indicator";
    h.setAttribute("data-hermes-indicator", "");
    h.style.cssText = "all:initial;position:fixed;top:10px;right:10px;z-index:2147483647;pointer-events:none;";
    const r = h.attachShadow({ mode: "closed" });
    r.innerHTML = '<div style="font:600 12px/1 system-ui,sans-serif;color:#fff;background:#6d28d9;padding:6px 10px;border-radius:999px;box-shadow:0 2px 8px rgba(0,0,0,.35);opacity:.92">● Hermes is controlling this tab</div>';
    (document.documentElement || document.body).appendChild(h);
  }
  clearTimeout(window.__hermesIndicatorTimer);
  window.__hermesIndicatorTimer = setTimeout(() => h.remove(), ${ms});
})()`;
function pingIndicator(tabId) {
  if (!config.indicator || dialogs.has(tabId)) return;
  const now = Date.now();
  if (now - (indicatorAt.get(tabId) ?? 0) < 2000) return;
  indicatorAt.set(tabId, now);
  chrome.action?.setBadgeText({ tabId, text: "AI" }).catch(() => {});
  chrome.action?.setBadgeBackgroundColor?.({ tabId, color: "#6d28d9" })?.catch?.(() => {});
  sendCdp(tabId, "Runtime.evaluate", { expression: INDICATOR_JS(8000) }).catch(() => {});
}

async function ensureAttached(tabId, { allowDialog = false, allowCrashed = false } = {}) {
  if (!Number.isInteger(tabId)) throw new Error("tabId (integer) required; call list_tabs first");
  if (crashed.has(tabId) && !allowCrashed) throw new Error("this tab crashed (Chrome's \"Aw, Snap!\" page); call reload to recover it");
  if (!sessions.get(tabId)?.attached) await attach(tabId);
  lastUsed.set(tabId, Date.now());
  actionStart.set(tabId, Date.now());
  pingIndicator(tabId);
  const d = dialogs.get(tabId);
  if (d && !allowDialog) {
    // A JS dialog freezes the page: anything we sent would just hang.
    throw new Error(`a JavaScript ${d.type} dialog is open (${JSON.stringify(d.message.slice(0, 120))}); call handle_dialog first`);
  }
  return tabId;
}

async function evalRaw(tabId, expression, extra = {}, frameId = null) {
  let debuggee = { tabId }, params = { expression, returnByValue: true, ...extra };
  let r;
  if (frameId) {
    const f = await resolveFrame(tabId, frameId);
    debuggee = f.debuggee;
    if (f.contextId) params.contextId = f.contextId;
    r = await sendCdpOnce(debuggee, "Runtime.evaluate", params);
  } else {
    r = await sendCdp(tabId, "Runtime.evaluate", params);
  }
  if (r.exceptionDetails) {
    const d = r.exceptionDetails;
    throw new Error("page script threw: " + (d.exception?.description || d.text || JSON.stringify(d)));
  }
  return { result: r.result, debuggee };
}

async function evalValue(tabId, expression, extra = {}, frameId = null) {
  return (await evalRaw(tabId, expression, extra, frameId)).result?.value;
}

// ── Frames ──────────────────────────────────────────────────────────
// chrome.debugger can't route a tab session into a child frame, so:
//  - cross-origin iframes (out-of-process, their frame id doubles as a
//    debugger target id) are attached to directly as their own target;
//  - same-process iframes get an isolated world and we evaluate in its
//    execution context.
async function resolveFrame(tabId, frameId) {
  frameId = String(frameId);
  const targets = await chrome.debugger.getTargets();
  // Chrome reports out-of-process iframes as targets of type "other"
  // (older builds: "iframe"), with no tabId.
  const t = targets.find((x) => x.id === frameId && (x.type === "iframe" || x.type === "other") && x.tabId == null);
  if (t) {
    if (!t.attached) {
      await new Promise((resolve, reject) => {
        chrome.debugger.attach({ targetId: t.id }, "1.3", () => {
          const err = chrome.runtime.lastError?.message;
          if (err && !/already attached/i.test(err)) return reject(new Error(err));
          resolve();
        });
      });
    }
    return { debuggee: { targetId: t.id } };
  }
  const w = await sendCdp(tabId, "Page.createIsolatedWorld", { frameId, worldName: "hermes-bridge" });
  return { debuggee: { tabId }, contextId: w.executionContextId };
}

// Top-left of an iframe's content box in main-viewport coordinates, so a
// point found inside the frame can be clicked with browser-level input.
async function frameOffset(tabId, frameId) {
  try {
    await sendCdp(tabId, "DOM.enable", {});
    await sendCdp(tabId, "DOM.getDocument", { depth: 0 });
    const owner = await sendCdp(tabId, "DOM.getFrameOwner", { frameId: String(frameId) });
    const box = await sendCdp(tabId, "DOM.getBoxModel", { backendNodeId: owner.backendNodeId });
    return { x: box.model.content[0], y: box.model.content[1] };
  } catch (e) {
    // Out-of-process frames aren't visible to the tab's DOM agent. Find the
    // <iframe> element in the main page by the frame target's origin instead.
    const t = (await chrome.debugger.getTargets()).find((x) => x.id === String(frameId));
    if (!t) throw e;
    const r = await evalValue(tabId, `(() => {
      const origin = new URL(${JSON.stringify(t.url)}).origin;
      for (const f of document.querySelectorAll("iframe")) {
        let o; try { o = new URL(f.src, location.href).origin; } catch { continue; }
        if (o !== origin) continue;
        const b = f.getBoundingClientRect();
        return { x: b.left + f.clientLeft, y: b.top + f.clientTop };
      }
      return null;
    })()`);
    if (!r) throw new Error(`cannot locate the iframe element for frame ${frameId}: ${e.message}`);
    return r;
  }
}

// In-page selector lookup that also pierces open shadow roots.
const DEEP_Q = `const deepQuery = (sel, root = document) => {
  const hit = root.querySelector(sel);
  if (hit) return hit;
  for (const el of root.querySelectorAll("*")) {
    if (el.shadowRoot) { const r = deepQuery(sel, el.shadowRoot); if (r) return r; }
  }
  return null;
};`;

// Turn {selector | ref, frameId} into a concrete selector + frame. A ref
// ("e12", "f2e5") comes from snapshot and remembers which frame it lives in.
function resolveTarget(tabId, args) {
  if (args.ref) {
    const ref = String(args.ref);
    const m = refFrames.get(tabId);
    if (!m || !m.has(ref)) throw new Error(`unknown ref ${JSON.stringify(ref)}; take a fresh snapshot`);
    return { selector: `[data-hermes-ref="${ref}"]`, frameId: m.get(ref) || args.frameId || null, ref };
  }
  return { selector: String(args.selector ?? ""), frameId: args.frameId || null, ref: null };
}

const noMatch = (t, what) => `${what} ${t.ref || t.selector}: no element matched${t.ref ? " (stale ref? take a fresh snapshot)" : ""}`;

// In-page expression: find an element, scroll it to the middle of the
// viewport and report its centre. Real input is then dispatched via CDP
// (trusted events) — synthetic dispatchEvent clicks have isTrusted=false
// and are ignored by many sites.
// Like locateExpr, but waits (up to `timeout` ms) until the target is visible,
// enabled, standing still and actually receives pointer events at its centre
// (nothing such as a cookie banner or modal on top of it), re-scrolling with
// different alignments to get out from under sticky headers. Resolves with the
// fresh click point, or {ok:false, reason, error} saying exactly what is wrong,
// so a click can never silently land on the wrong element.
function actionableExpr(findBody, timeout) {
  return `new Promise((resolve) => {
    ${DEEP_Q}
    const find = () => { ${findBody} };
    const deepAt = (x, y) => {
      let t = document.elementFromPoint(x, y);
      for (let i = 0; t && t.shadowRoot && i < 10; i++) { const inner = t.shadowRoot.elementFromPoint(x, y); if (!inner || inner === t) break; t = inner; }
      return t;
    };
    const label = (t) => t.tagName.toLowerCase() + (t.id ? "#" + t.id : "") + (typeof t.className === "string" && t.className.trim() ? "." + t.className.trim().split(/\\s+/)[0] : "");
    const aligns = ["center", "nearest", "start", "end"];
    const t0 = Date.now(), timeout = ${timeout};
    let prev = "", still = 0, coveredTicks = 0, attempt = 0, reason = "missing", detail = "no element matched", scrolled = false;
    const finish = (ok, extra) => resolve({ ok, waited: Date.now() - t0, ...extra });
    const tick = () => {
      const el = find();
      const give = () => Date.now() - t0 >= timeout;
      if (!el) { reason = "missing"; detail = "no element matched"; return give() ? finish(false, { reason, error: detail }) : setTimeout(tick, 60); }
      if (!scrolled) { el.scrollIntoView({ block: "center", inline: "center" }); scrolled = true; }
      const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
      if (r.width <= 0 || r.height <= 0 || cs.visibility === "hidden" || cs.display === "none") {
        reason = "hidden"; detail = "element has no size or is hidden";
        return give() ? finish(false, { reason, error: detail }) : setTimeout(tick, 60);
      }
      if (el.disabled === true || el.getAttribute("aria-disabled") === "true" || (el.closest && el.closest("fieldset[disabled]") && !el.closest("legend"))) {
        reason = "disabled"; detail = "element is disabled";
        return give() ? finish(false, { reason, error: detail }) : setTimeout(tick, 60);
      }
      const L = Math.max(r.left, 0), R = Math.min(r.right, innerWidth), T = Math.max(r.top, 0), B = Math.min(r.bottom, innerHeight);
      if (R <= L || B <= T) {   // entirely off screen: try another alignment
        reason = "offscreen"; detail = "element is outside the viewport";
        el.scrollIntoView({ block: aligns[++attempt % aligns.length], inline: "center" });
        return give() ? finish(false, { reason, error: detail }) : setTimeout(tick, 60);
      }
      const x = (L + R) / 2, y = (T + B) / 2;
      const sig = [r.left, r.top, r.width, r.height].map((v) => Math.round(v * 2)).join(",");
      still = sig === prev ? still + 1 : 0;
      prev = sig;
      // (one confirming sample 16ms after the first is enough to call it still; keep the happy path ~20ms)
      const top = deepAt(x, y);
      const hit = !top || top === el || el.contains(top) || top.contains(el) || (top.getRootNode && top.getRootNode().host && el.contains(top.getRootNode().host));
      if (!hit) {
        coveredTicks++;
        reason = "covered"; detail = "covered by <" + label(top) + ">" + ((top.innerText || "").trim() ? ' "' + top.innerText.trim().slice(0, 40) + '"' : "") + " at (" + Math.round(x) + ", " + Math.round(y) + ")";
        if (coveredTicks % 3 === 0) el.scrollIntoView({ block: aligns[++attempt % aligns.length], inline: "center" });
        return give() ? finish(false, { reason, error: detail, by: label(top) }) : setTimeout(tick, 60);
      }
      coveredTicks = 0;
      if (still < 1 && !give()) { reason = "moving"; return setTimeout(tick, 16); }
      return finish(true, { tag: el.tagName, text: (el.innerText || el.value || el.getAttribute("aria-label") || "").trim().slice(0, 80), x, y, w: r.width, h: r.height, ...(still < 1 ? { unstable: true } : {}) });
    };
    tick();
  })`;
}

// Find-and-locate for a click: with checks (default) or the legacy instant lookup.
async function locateForClick(tabId, findBody, frameId, args) {
  const timeout = args.force === true ? 0 : Math.max(0, Math.min(15_000, Number(args.actionTimeoutMs ?? config.actionTimeoutMs)));
  if (!timeout) return evalValue(tabId, locateExpr(findBody), {}, frameId);
  return evalValue(tabId, actionableExpr(findBody, timeout), { awaitPromise: true }, frameId);
}

function locateExpr(findBody) {
  return `(() => {
    const el = (() => { ${findBody} })();
    if (!el) return { ok: false, error: "no element matched" };
    el.scrollIntoView({ block: "center", inline: "center" });
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) return { ok: false, error: "element has no size (hidden?)" };
    return { ok: true, tag: el.tagName, text: (el.innerText || el.value || el.getAttribute("aria-label") || "").trim().slice(0, 80),
             x: r.left + r.width / 2, y: r.top + r.height / 2, w: r.width, h: r.height };
  })()`;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// Wait for the page to calm down after an action: let a click-triggered
// navigation start and finish, then wait until the DOM has been quiet for
// `settleMs`. Never blocks longer than `settleTimeoutMs` and never hangs on a
// JS dialog (the page is frozen then, so the in-page timer would not fire).
async function settleTab(tabId, args = {}) {
  const t0 = actionStart.get(tabId) ?? Date.now();
  const quiet = args.settle === false ? 0 : Number(args.settleMs ?? config.settleMs);
  const out = quiet ? await settleQuiet(tabId, quiet, args) : {};
  const opened = await openedSince(tabId, t0);
  if (opened.length) out.openedTabs = opened;
  return out;
}

// Tabs/popups created by the page in `tabId` since `t0` (target=_blank links,
// window.open). Without this the agent has no idea a click spawned a new tab.
async function openedSince(tabId, t0) {
  const mine = events.filter((e) => e.type === "tab_opened" && e.openerTabId === tabId && e.at >= t0);
  const out = [];
  for (const e of mine) {
    const t = await chrome.tabs.get(e.tabId).catch(() => null);
    if (t) out.push({ tabId: t.id, url: t.url || t.pendingUrl || e.url, title: t.title || "" });
  }
  return out;
}

async function settleQuiet(tabId, quiet, args) {
  const cap = Math.max(100, Math.min(10_000, Number(args.settleTimeoutMs ?? 3000)));
  const t0 = Date.now();
  await sleep(40); // a click's navigation/dialog needs a moment to start
  if (dialogs.has(tabId)) return { settled: false, dialog: true };
  try {
    if ((await chrome.tabs.get(tabId)).status === "loading") await waitForLoad(tabId, cap, true);
  } catch { /* tab gone */ }
  const left = Math.max(50, cap - (Date.now() - t0));
  const quietCheck = evalValue(tabId, `new Promise((resolve) => {
    let last = Date.now();
    const obs = new MutationObserver(() => { last = Date.now(); });
    obs.observe(document, { subtree: true, childList: true, attributes: true, characterData: true });
    const iv = setInterval(() => { if (Date.now() - last >= ${quiet}) done(true); }, 25);
    const timer = setTimeout(() => done(false), ${left});
    function done(v) { clearInterval(iv); clearTimeout(timer); obs.disconnect(); resolve(v); }
  })`, { awaitPromise: true }).catch(() => false); // context destroyed by a navigation
  const settled = await Promise.race([quietCheck, sleep(left + 400).then(() => false)]);
  return { settled: settled === true, ...(dialogs.has(tabId) ? { dialog: true } : {}) };
}

async function mouseClick(tabId, x, y, button = "left", count = 1) {
  const buttons = { left: 1, right: 2, middle: 4 }[button];
  if (!buttons) throw new Error(`unknown mouse button ${JSON.stringify(button)} (left, right, middle)`);
  count = Math.max(1, Math.min(3, Number(count) || 1));
  await sendCdp(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", x, y });
  // A double/triple click is N press+release pairs with a rising clickCount;
  // that is what makes the page see dblclick (and select a word/line).
  for (let i = 1; i <= count; i++) {
    await sendCdp(tabId, "Input.dispatchMouseEvent", { type: "mousePressed", x, y, button, buttons, clickCount: i });
    await sendCdp(tabId, "Input.dispatchMouseEvent", { type: "mouseReleased", x, y, button, buttons: 0, clickCount: i });
  }
}

// Which button / how many clicks a command asked for.
const clickOpts = (args) => ({ button: args.button || (args.middle ? "middle" : "left"), count: args.clickCount ?? args.count ?? 1 });

const SPECIAL_KEYS = {
  "\n": { key: "Enter", code: "Enter", windowsVirtualKeyCode: 13, text: "\r" },
  "\r": { key: "Enter", code: "Enter", windowsVirtualKeyCode: 13, text: "\r" },
  "\t": { key: "Tab", code: "Tab", windowsVirtualKeyCode: 9 },
};

async function pressChar(tabId, ch) {
  const k = SPECIAL_KEYS[ch] || { key: ch, text: ch, unmodifiedText: ch };
  await sendCdp(tabId, "Input.dispatchKeyEvent", { type: k.text ? "keyDown" : "rawKeyDown", ...k });
  await sendCdp(tabId, "Input.dispatchKeyEvent", { type: "keyUp", ...k, text: undefined });
}

function waitForLoad(tabId, timeoutMs, assumeLoading = false) {
  let cancel;
  const promise = new Promise((resolve) => {
    let sawLoading = assumeLoading;
    const done = (loaded) => {
      chrome.tabs.onUpdated.removeListener(listener);
      clearTimeout(timer);
      resolve(loaded);
    };
    const listener = (id, info) => {
      if (id !== tabId) return;
      if (info.status === "loading") sawLoading = true;
      if (info.status === "complete" && sawLoading) done(true);
    };
    const timer = setTimeout(() => done(false), timeoutMs);
    chrome.tabs.onUpdated.addListener(listener);
    cancel = () => done(false);
  });
  promise.cancel = cancel;
  return promise;
}

const NAMED_KEYS = {
  Enter: { code: "Enter", vk: 13, text: "\r" }, Tab: { code: "Tab", vk: 9 }, Escape: { code: "Escape", vk: 27 },
  Backspace: { code: "Backspace", vk: 8 }, Delete: { code: "Delete", vk: 46 }, Space: { code: "Space", vk: 32, text: " " },
  ArrowLeft: { code: "ArrowLeft", vk: 37 }, ArrowUp: { code: "ArrowUp", vk: 38 },
  ArrowRight: { code: "ArrowRight", vk: 39 }, ArrowDown: { code: "ArrowDown", vk: 40 },
  Home: { code: "Home", vk: 36 }, End: { code: "End", vk: 35 }, PageUp: { code: "PageUp", vk: 33 }, PageDown: { code: "PageDown", vk: 34 },
};
const MODIFIER_BITS = { Alt: 1, Control: 2, Ctrl: 2, Meta: 4, Cmd: 4, Shift: 8 };

// Press one key (optionally with modifiers) as real keyDown/keyUp events.
async function pressKey(tabId, key, modifiers = []) {
  const mods = modifiers.reduce((m, n) => {
    const bit = MODIFIER_BITS[n];
    if (!bit) throw new Error(`unknown modifier ${JSON.stringify(n)} (use Alt, Control, Meta, Shift)`);
    return m | bit;
  }, 0);
  const named = NAMED_KEYS[key];
  if (!named && [...key].length !== 1) throw new Error(`unknown key ${JSON.stringify(key)}`);
  const k = named
    ? { key: key === "Space" ? " " : key, code: named.code, windowsVirtualKeyCode: named.vk }
    : { key, code: /^[a-z]$/i.test(key) ? "Key" + key.toUpperCase() : /^\d$/.test(key) ? "Digit" + key : "", windowsVirtualKeyCode: key.toUpperCase().charCodeAt(0) };
  // A shortcut (Ctrl/Meta/Alt held) must not also insert text.
  const text = mods & (1 | 2 | 4) ? undefined : named ? named.text : key;
  await sendCdp(tabId, "Input.dispatchKeyEvent", { type: text ? "keyDown" : "rawKeyDown", modifiers: mods, text, ...k });
  await sendCdp(tabId, "Input.dispatchKeyEvent", { type: "keyUp", modifiers: mods, ...k });
}

async function cmdListTabs() {
  const tabs = await chrome.tabs.query({});
  const titles = new Map(); // groupId -> title
  for (const t of tabs) {
    if (t.groupId != null && t.groupId >= 0 && !titles.has(t.groupId)) {
      titles.set(t.groupId, (await chrome.tabGroups.get(t.groupId).catch(() => null))?.title ?? "");
    }
  }
  return tabs
    .filter((t) => t.url && !t.url.startsWith("chrome://") && !t.url.startsWith("chrome-extension://"))
    .map((t) => ({
      id: t.id,
      windowId: t.windowId,
      title: t.title || "",
      url: t.url,
      active: t.active,
      favIconUrl: t.favIconUrl || null,
      groupId: t.groupId != null && t.groupId >= 0 ? t.groupId : null,
      groupTitle: t.groupId != null && t.groupId >= 0 ? titles.get(t.groupId) : null,
    }));
}

async function cmdAttach(args) {
  await ensureAttached(args.tabId);
  return { tabId: args.tabId, attached: true };
}

async function cmdDetach(args) {
  await detach(args.tabId);
  return { tabId: args.tabId, attached: false };
}

async function cmdGetUrl(args) {
  const t = await chrome.tabs.get(args.tabId);
  return { url: t.url, title: t.title };
}

// In-page extraction of the main article/content: score each block's parent
// by the paragraph text it holds, take the best, drop nav/aside/forms.
const ARTICLE_JS = `(() => {
  const drop = "nav,aside,footer,header,form,script,style,noscript,button,iframe,svg,[role=navigation],[role=banner],[role=complementary],[aria-hidden=true]";
  const scores = new Map();
  for (const p of document.querySelectorAll("p,pre,blockquote,li,td")) {
    const len = (p.innerText || "").trim().length;
    if (len < 25) continue;
    const par = p.parentElement, gp = par && par.parentElement;
    if (par) scores.set(par, (scores.get(par) || 0) + len);
    if (gp) scores.set(gp, (scores.get(gp) || 0) + len / 2);
  }
  let best = document.querySelector("article, main, [role=main]"), top = best ? (best.innerText || "").length : 0;
  for (const [el, sc] of scores) {
    const links = [...el.querySelectorAll("a")].reduce((n, a) => n + (a.innerText || "").length, 0);
    const adj = sc * (1 - Math.min(0.9, links / Math.max(1, (el.innerText || "").length)));
    if (adj > top && !el.closest("nav,aside,footer")) { best = el; top = adj; }
  }
  best = best || document.body;
  const clone = best.cloneNode(true);
  clone.querySelectorAll(drop).forEach((n) => n.remove());
  const text = (clone.innerText || clone.textContent || "").replace(/\\n{3,}/g, "\\n\\n").trim();
  return { title: document.title, text, chars: text.length, tag: best.tagName.toLowerCase() };
})()`;

async function cmdGetText(args) {
  const tabId = await ensureAttached(args.tabId);
  // Wait (briefly) for the load event so text isn't read off a half-loaded page.
  const ready = `(async () => {
    if (document.readyState !== "complete") {
      await Promise.race([new Promise((r) => addEventListener("load", r, { once: true })), new Promise((r) => setTimeout(r, 10000))]);
    }
  })()`;
  if (!args.frameId) {
    // Chrome's PDF viewer has no DOM text; tell the client to read the file instead.
    const url = (await chrome.tabs.get(tabId)).url || "";
    let isPdf = false;
    try { isPdf = /\.pdf$/i.test(new URL(url).pathname); } catch { /* not a URL */ }
    if (!isPdf) isPdf = !!(await evalValue(tabId, `!!document.querySelector('embed[type="application/pdf"]') || document.contentType === "application/pdf"`).catch(() => false));
    if (isPdf) return { text: "", pdf: { url }, note: "this tab is a PDF; use read_pdf (get_text on the client does it for you)" };
  }
  if (args.mode === "article") {
    await evalValue(tabId, ready, { awaitPromise: true }, args.frameId);
    const a = await evalValue(tabId, ARTICLE_JS, {}, args.frameId);
    return { text: a.text, title: a.title, mode: "article", container: a.tag };
  }
  const text = await evalValue(tabId, `(async () => {
    await ${ready};
    return (document.body && document.body.innerText) || "";
  })()`, { awaitPromise: true }, args.frameId);
  return { text: text ?? "" };
}

async function cmdGetTitle(args) {
  const tabId = await ensureAttached(args.tabId);
  return { title: (await evalValue(tabId, "document.title || ''")) ?? "" };
}

async function cmdEvaluate(args) {
  const tabId = await ensureAttached(args.tabId);
  const value = await evalValue(tabId, String(args.expression ?? ""), {
    awaitPromise: true,
    timeout: Math.max(1, Math.min(60_000, Number(args.timeoutMs ?? 10_000))),
  }, args.frameId);
  // `?? null` keeps the key in the JSON reply when the page returns undefined.
  return { result: value ?? null };
}

async function cmdNavigate(args) {
  const tabId = await ensureAttached(args.tabId);
  const url = String(args.url ?? "");
  // (data: is excluded on purpose: Chrome blocks scripted top-frame
  // navigation to data: URLs, which would otherwise look like a hang.
  // new_tab can still open one.)
  if (!/^(https?|file|about):/i.test(url)) throw new Error(`refusing to navigate to non-web URL: ${url.slice(0, 80)}`);
  // chrome.tabs.update is the canonical way to navigate a tab; the tab
  // record (and thus get_url) is updated reliably. By default we wait for
  // the load to finish so the next command doesn't race the old page.
  const wait = args.wait !== false;
  const timeoutMs = Math.max(1, Math.min(60_000, Number(args.timeoutMs ?? 15_000)));
  const loading = wait ? waitForLoad(tabId, timeoutMs) : null;
  // Navigating to the page's own URL is a no-op for tabs.update; reload instead.
  if ((await chrome.tabs.get(tabId)).url === url) await chrome.tabs.reload(tabId);
  else await chrome.tabs.update(tabId, { url });
  const loaded = loading ? await loading : null;
  return { navigated: true, url, loaded, ...(wait ? await settleTab(tabId, args) : {}) };
}

async function cmdClick(args) {
  const tabId = await ensureAttached(args.tabId);
  const t = resolveTarget(tabId, args);
  const p = await locateForClick(tabId, `${DEEP_Q} return deepQuery(${JSON.stringify(t.selector)});`, t.frameId, args);
  if (!p?.ok) throw clickError(t, "click", p, args);
  await clickLocated(tabId, p, t.frameId, args);
  return { ...p, ...(await settleTab(tabId, args)) };
}

// A failed pre-click check says what is wrong and what to do about it.
function clickError(t, what, p, args) {
  const name = t.ref || t.selector || JSON.stringify(args.text ?? "");
  if (!p || p.reason === "missing" || p.error === "no element matched") return new Error(t.selector !== undefined && args.text === undefined ? noMatch(t, what) : `${what} ${name}: no element matched`);
  const hint = p.reason === "covered" ? " — dismiss whatever is on top (banner/modal), scroll, or pass force=true to click anyway"
    : p.reason === "disabled" ? " — enable it first, or pass force=true" : p.reason === "hidden" ? " — it is not visible" : "";
  return new Error(`${what} ${name}: ${p.error || "failed"}${hint}`);
}

async function clickLocated(tabId, p, frameId, args = {}) {
  if (frameId) {
    const off = await frameOffset(tabId, frameId);
    p.x += off.x;
    p.y += off.y;
  }
  const { button, count } = clickOpts(args);
  await mouseClick(tabId, p.x, p.y, button, count);
}

async function cmdType(args) {
  const tabId = await ensureAttached(args.tabId);
  const t = resolveTarget(tabId, args);
  const text = String(args.text ?? "");
  const clear = args.clear !== false;
  // Focus the field and (unless clear:false) empty it through the native
  // value setter + an input event, so React/Vue controlled inputs notice.
  const prep = await evalValue(tabId, `(() => {
    ${DEEP_Q}
    const el = deepQuery(${JSON.stringify(t.selector)});
    if (!el) return { ok: false, error: "no element matched" };
    el.scrollIntoView({ block: "center" });
    el.focus();
    if (${JSON.stringify(clear)}) {
      if (el.tagName === "INPUT" || el.tagName === "TEXTAREA") {
        const proto = el.tagName === "INPUT" ? HTMLInputElement.prototype : HTMLTextAreaElement.prototype;
        Object.getOwnPropertyDescriptor(proto, "value").set.call(el, "");
        el.dispatchEvent(new Event("input", { bubbles: true }));
      } else if (el.isContentEditable) {
        el.textContent = "";
        el.dispatchEvent(new Event("input", { bubbles: true }));
      }
    }
    return { ok: true, tag: el.tagName };
  })()`, {}, t.frameId);
  if (!prep?.ok) throw new Error(prep?.error === "no element matched" ? noMatch(t, "type") : `type ${t.ref || t.selector}: ${prep?.error || "failed"}`);
  if (args.insert) {
    // Fast path: one CDP call for the whole string (no per-key events).
    if (text) await sendCdp(tabId, "Input.insertText", { text });
  } else {
    // Per-key events keep the human-typing feel for autocomplete,
    // password strength meters, and so on.
    for (const ch of text) await pressChar(tabId, ch);
  }
  return { typed: [...text].length };
}

async function cmdClickByText(args) {
  const tabId = await ensureAttached(args.tabId);
  const needle = JSON.stringify(String(args.text ?? ""));
  const exact = JSON.stringify(!!args.exact);
  const tagFilter = JSON.stringify((args.tag || "").toUpperCase());
  const p = await locateForClick(tabId, `
    const needle = ${needle}, exact = ${exact}, tagFilter = ${tagFilter};
    const lower = needle.toLowerCase();
    const all = document.querySelectorAll(tagFilter || "a, button, [role=button], [role=link], input[type=submit], input[type=button]");
    for (const el of all) {
      if (el.offsetParent === null || el.disabled) continue;
      const t = (el.innerText || el.textContent || el.value || el.getAttribute("aria-label") || "").trim();
      if (t && (exact ? t === needle : t.toLowerCase().includes(lower))) return el;
    }
    return null;`, args.frameId, args);
  if (!p?.ok) throw clickError({ ref: null, selector: undefined }, "click_by_text", p, args);
  await clickLocated(tabId, p, args.frameId, args);
  return { ...p, ...(await settleTab(tabId, args)) };
}

const rootFrameId = (frames) => frames.find((x) => x.parentId === null)?.frameId ?? null;

async function cmdFrameTree(args) {
  const tabId = await ensureAttached(args.tabId);
  const r = await sendCdp(tabId, "Page.getFrameTree", {});
  // Flatten so callers can identify iframes by their host or src
  // substring (Persona, Stripe Identity, Onfido...).
  const rootOrigin = r.frameTree.frame.securityOrigin;
  const frames = [];
  const walk = (node, parentId) => {
    frames.push({
      frameId: node.frame.id,
      parentId,
      url: (node.frame.url || "").slice(0, 200),
      loaderId: node.frame.loaderId,
      isCrossOrigin: parentId !== null && node.frame.securityOrigin !== rootOrigin,
    });
    for (const c of node.childFrames || []) walk(c, node.frame.id);
  };
  walk(r.frameTree, null);
  // Page.getFrameTree omits out-of-process (cross-origin) iframes. They only
  // show up as debugger targets with no tabId, so attribute a candidate to
  // this tab when the page really has an <iframe> pointing at its origin.
  const srcs = (await evalValue(tabId, `[...document.querySelectorAll("iframe")].map((f) => f.src)`)) || [];
  const origins = new Set(srcs.map((u) => { try { return new URL(u).origin; } catch { return null; } }));
  for (const t of await chrome.debugger.getTargets()) {
    if (t.tabId != null || !(t.type === "other" || t.type === "iframe") || !/^https?:/i.test(t.url)) continue;
    if (!origins.has(new URL(t.url).origin)) continue;
    frames.push({ frameId: t.id, parentId: rootFrameId(frames), url: t.url.slice(0, 200), loaderId: null, isCrossOrigin: true, outOfProcess: true });
  }
  return { frames };
}

async function cmdClickAtXy(args) {
  // Click at viewport coordinates. Works through cross-origin iframes
  // because CDP's Input.dispatchMouseEvent is at the browser level.
  const tabId = await ensureAttached(args.tabId);
  const x = Number(args.x), y = Number(args.y);
  if (!Number.isFinite(x) || !Number.isFinite(y)) throw new Error("x and y must be numbers");
  const { button, count } = clickOpts(args);
  await mouseClick(tabId, x, y, button, count);
  return { clicked: true, x, y, button, count, ...(await settleTab(tabId, args)) };
}

async function cmdTypeAtXy(args) {
  // Click at xy first (to focus the field), then dispatch key events.
  const tabId = await ensureAttached(args.tabId);
  const x = Number(args.x), y = Number(args.y);
  if (!Number.isFinite(x) || !Number.isFinite(y)) throw new Error("x and y must be numbers");
  const text = String(args.text ?? "");
  await mouseClick(tabId, x, y);
  if (args.insert) {
    if (text) await sendCdp(tabId, "Input.insertText", { text });
  } else {
    for (const ch of text) await pressChar(tabId, ch);
  }
  return { typed: [...text].length, x, y };
}

async function cmdQuery(args) {
  // Light-weight DOM probe: like evaluate() but synchronous only (no
  // awaitPromise), so it can't hang on a never-resolving promise.
  const tabId = await ensureAttached(args.tabId);
  return { result: (await evalValue(tabId, String(args.expression ?? "null"), {}, args.frameId)) ?? null };
}

// Overlay that labels each element with its ref (set-of-marks for vision models).
// Click-through, closed shadow root, removed right after the capture.
const MARKS_JS = (marks) => `(() => {
  document.getElementById("__hermes_marks")?.remove();
  const h = document.createElement("div");
  h.id = "__hermes_marks";
  h.setAttribute("data-hermes-indicator", "");
  h.style.cssText = "all:initial;position:fixed;inset:0;z-index:2147483646;pointer-events:none;";
  const r = h.attachShadow({ mode: "closed" });
  const colors = ["#e11d48", "#2563eb", "#059669", "#d97706", "#7c3aed"];
  r.innerHTML = ${JSON.stringify(marks)}.map((m, i) => {
    const c = colors[i % colors.length], l = m.x - m.w / 2, t = m.y - m.h / 2;
    return '<div style="position:absolute;left:' + l + 'px;top:' + t + 'px;width:' + m.w + 'px;height:' + m.h + 'px;border:2px solid ' + c + ';background:' + c + '14;box-sizing:border-box"></div>' +
           '<div style="position:absolute;left:' + l + 'px;top:' + Math.max(0, t - 15) + 'px;background:' + c + ';color:#fff;font:700 11px/13px ui-monospace,monospace;padding:1px 4px;border-radius:3px">' + m.ref + '</div>';
  }).join("");
  (document.documentElement || document.body).appendChild(h);
})()`;

// Image dimensions straight from the PNG/JPEG header (no decoding).
function imageSize(b64) {
  const bin = atob(b64.slice(0, 8192));
  const b = (i) => bin.charCodeAt(i);
  if (b(0) === 0x89 && bin.slice(1, 4) === "PNG") {
    return { width: ((b(16) << 24) | (b(17) << 16) | (b(18) << 8) | b(19)) >>> 0, height: ((b(20) << 24) | (b(21) << 16) | (b(22) << 8) | b(23)) >>> 0 };
  }
  for (let i = 2; i < bin.length - 9;) {
    if (b(i) !== 0xff) { i++; continue; }
    const m = b(i + 1);
    if (m >= 0xc0 && m <= 0xcf && m !== 0xc4 && m !== 0xc8 && m !== 0xcc) return { height: (b(i + 5) << 8) | b(i + 6), width: (b(i + 7) << 8) | b(i + 8) };
    i += 2 + ((b(i + 2) << 8) | b(i + 3));
  }
  return null;
}

// Screenshot with control over cost: format png|jpeg(+quality), maxWidth
// (downscale), zoom (>1 magnifies), a viewport `region` {x,y,width,height},
// an element (ref/selector), or fullPage. The reply says how image pixels map
// back to viewport CSS pixels (pxPerCss, region) so coordinates can be recovered.
async function cmdScreenshot(args) {
  const tabId = await ensureAttached(args.tabId);
  const jpeg = args.format === "jpeg";
  const m = await sendCdp(tabId, "Page.getLayoutMetrics", {});
  const vv = m.cssVisualViewport || m.visualViewport;
  const content = m.cssContentSize || m.contentSize;
  let clip; // page (document) coordinates
  if (args.ref || args.selector) {
    const t = resolveTarget(tabId, args);
    const p = await evalValue(tabId, locateExpr(`${DEEP_Q} return deepQuery(${JSON.stringify(t.selector)});`), {}, t.frameId);
    if (!p?.ok) throw new Error(noMatch(t, "screenshot"));
    let x = p.x - p.w / 2, y = p.y - p.h / 2;
    if (t.frameId) { const off = await frameOffset(tabId, t.frameId); x += off.x; y += off.y; }
    const vv2 = (await sendCdp(tabId, "Page.getLayoutMetrics", {})).cssVisualViewport; // scrollIntoView moved us
    clip = { x: x + vv2.pageX, y: y + vv2.pageY, width: p.w, height: p.h };
  } else if (args.region) {
    const r = args.region;
    clip = { x: Number(r.x) + vv.pageX, y: Number(r.y) + vv.pageY, width: Number(r.width), height: Number(r.height) };
    if (![clip.x, clip.y, clip.width, clip.height].every(Number.isFinite) || clip.width <= 0 || clip.height <= 0) throw new Error("region needs numeric x, y, width, height > 0");
  } else if (args.fullPage) {
    clip = { x: 0, y: 0, width: content.width, height: content.height };
  } else {
    clip = { x: vv.pageX, y: vv.pageY, width: vv.clientWidth, height: vv.clientHeight };
  }
  // Annotate: take a fresh viewport snapshot (so refs and positions are current and usable
  // afterwards) and draw each element's ref on top of it for the duration of the capture.
  let marks = null;
  if (args.annotate) {
    const snap = await cmdSnapshot({ tabId, viewportOnly: true, frames: true, max: Math.max(1, Math.min(300, Number(args.annotateMax ?? 80))), source: args.annotateSource });
    marks = snap.elements.filter((e) => e.inView && e.w > 0 && e.h > 0).map((e) => ({ ref: e.ref, x: e.x, y: e.y, w: e.w, h: e.h }));
    await evalValue(tabId, MARKS_JS(marks));
  }
  const dpr = Number(await evalValue(tabId, "window.devicePixelRatio")) || 1;
  let scale = Math.max(0.05, Math.min(8, Number(args.zoom ?? 1)));
  const maxWidth = Number(args.maxWidth) || 0;
  if (maxWidth) scale = Math.min(scale, maxWidth / (clip.width * dpr));
  const shoot = (sc) => sendCdp(tabId, "Page.captureScreenshot", {
    format: jpeg ? "jpeg" : "png", ...(jpeg ? { quality: Math.max(1, Math.min(100, Number(args.quality ?? 70))) } : {}),
    clip: { ...clip, scale: sc }, captureBeyondViewport: !!args.fullPage || !!args.region || !!(args.ref || args.selector),
  });
  // Hide the "Hermes is controlling" badge so it isn't baked into the image.
  const badge = (v) => evalValue(tabId, `(() => { const h = document.getElementById("__hermes_indicator"); if (h) h.style.visibility = ${JSON.stringify(v)}; })()`).catch(() => {});
  await badge("hidden");
  let r, size;
  try {
    r = await shoot(scale);
    size = imageSize(r.data);
    // Our estimate of device pixels per CSS pixel can be off; correct once.
    if (maxWidth && size && size.width > maxWidth * 1.01) {
      scale *= maxWidth / size.width;
      r = await shoot(scale);
      size = imageSize(r.data);
    }
  } finally {
    await badge("visible");
    if (marks) await evalValue(tabId, `document.getElementById("__hermes_marks")?.remove()`).catch(() => {});
  }
  return {
    data: r.data, mimeType: jpeg ? "image/jpeg" : "image/png",
    width: size?.width ?? null, height: size?.height ?? null,
    cssWidth: clip.width, cssHeight: clip.height,
    pxPerCss: size ? size.width / clip.width : null,
    region: { x: clip.x - vv.pageX, y: clip.y - vv.pageY },
    ...(marks ? { annotated: marks.map((m) => m.ref) } : {}),
  };
}

async function cmdWaitFor(args) {
  const tabId = await ensureAttached(args.tabId);
  const t = resolveTarget(tabId, args);
  const sel = JSON.stringify(t.selector);
  const timeoutMs = Math.max(1, Math.min(60_000, Number(args.timeoutMs ?? 5000)));
  // One round-trip: the page watches the DOM itself and resolves the
  // moment the selector appears (or on its own timer), instead of the
  // worker polling over CDP every 150ms.
  const found = await evalValue(tabId, `new Promise((resolve) => {
    ${DEEP_Q}
    if (deepQuery(${sel})) return resolve(true);
    const obs = new MutationObserver(() => {
      if (deepQuery(${sel})) { obs.disconnect(); clearTimeout(timer); resolve(true); }
    });
    const timer = setTimeout(() => { obs.disconnect(); resolve(!!deepQuery(${sel})); }, ${timeoutMs});
    obs.observe(document, { childList: true, subtree: true, attributes: true });
  })`, { awaitPromise: true }, t.frameId);
  return found ? { found: true } : { found: false, error: `selector not found within ${timeoutMs}ms` };
}

async function cmdCookiesGet(args) {
  const tabId = await ensureAttached(args.tabId);
  const t = await chrome.tabs.get(tabId);
  const url = new URL(t.url);
  const cookies = await chrome.cookies.getAll({ domain: url.hostname });
  return { cookies: cookies.map((c) => ({ name: c.name, value: c.value, domain: c.domain, path: c.path })) };
}

// Put a tab into the named group of its window (creating the group on first
// use) so the user can see, collapse or close everything the agent opened.
async function groupTab(tabId, title) {
  if (!title) return null;
  const tab = await chrome.tabs.get(tabId);
  const existing = await chrome.tabGroups.query({ windowId: tab.windowId, title });
  const groupId = await chrome.tabs.group(existing.length ? { tabIds: [tabId], groupId: existing[0].id } : { tabIds: [tabId], createProperties: { windowId: tab.windowId } });
  if (!existing.length) await chrome.tabGroups.update(groupId, { title, color: "purple" });
  return groupId;
}

async function cmdNewTab(args) {
  const url = String(args.url ?? "about:blank");
  if (!/^(https?|file|about|data):/i.test(url)) throw new Error(`refusing to open non-web URL: ${url.slice(0, 80)}`);
  const timeoutMs = Math.max(1, Math.min(60_000, Number(args.timeoutMs ?? 15_000)));
  const tab = await chrome.tabs.create({ url, active: args.active !== false });
  let groupId = null;
  if (args.group !== false) groupId = await groupTab(tab.id, typeof args.group === "string" ? args.group : config.tabGroup).catch((e) => { log("tab grouping failed:", e.message); return null; });
  let loaded = null;
  if (args.wait !== false && url !== "about:blank") {
    // Poll rather than listen: the load can finish before a listener exists,
    // and a fresh tab briefly reports "complete" for its initial about:blank.
    loaded = false;
    for (const deadline = Date.now() + timeoutMs; Date.now() < deadline; await new Promise((r) => setTimeout(r, 100))) {
      const now = await chrome.tabs.get(tab.id);
      if (now.status === "complete" && now.url && now.url !== "about:blank") { loaded = true; break; }
    }
  }
  return { tabId: tab.id, url, loaded, groupId };
}

async function cmdGroupTab(args) {
  if (!Number.isInteger(args.tabId)) throw new Error("tabId (integer) required");
  const title = args.title != null ? String(args.title) : config.tabGroup;
  if (!title) throw new Error("no group name: pass title or configure tabGroup");
  return { tabId: args.tabId, groupId: await groupTab(args.tabId, title), title };
}

async function cmdUngroupTab(args) {
  if (!Number.isInteger(args.tabId)) throw new Error("tabId (integer) required");
  await chrome.tabs.ungroup([args.tabId]);
  return { tabId: args.tabId, ungrouped: true };
}

async function cmdCloseGroup(args) {
  const title = args.title != null ? String(args.title) : config.tabGroup;
  if (!title) throw new Error("no group name: pass title or configure tabGroup");
  const groups = await chrome.tabGroups.query({ title });
  const ids = [];
  for (const g of groups) for (const t of await chrome.tabs.query({ groupId: g.id })) ids.push(t.id);
  for (const id of ids) await detach(id);
  if (ids.length) await chrome.tabs.remove(ids);
  return { closed: ids.length, title };
}

async function cmdCloseTab(args) {
  if (!Number.isInteger(args.tabId)) throw new Error("tabId (integer) required");
  await detach(args.tabId);
  await chrome.tabs.remove(args.tabId);
  return { tabId: args.tabId, closed: true };
}

async function cmdActivateTab(args) {
  if (!Number.isInteger(args.tabId)) throw new Error("tabId (integer) required");
  const t = await chrome.tabs.update(args.tabId, { active: true });
  await chrome.windows.update(t.windowId, { focused: true });
  return { tabId: args.tabId, active: true };
}

async function cmdPressKey(args) {
  const tabId = await ensureAttached(args.tabId);
  const key = String(args.key ?? "");
  const mods = Array.isArray(args.modifiers) ? args.modifiers : args.modifiers ? [args.modifiers] : [];
  const times = Math.max(1, Math.min(100, Number(args.times ?? 1)));
  for (let i = 0; i < times; i++) await pressKey(tabId, key, mods);
  return { pressed: key, modifiers: mods, times, ...(await settleTab(tabId, args)) };
}

async function cmdHover(args) {
  const tabId = await ensureAttached(args.tabId);
  let x = Number(args.x), y = Number(args.y);
  if (args.selector || args.ref) {
    const t = resolveTarget(tabId, args);
    const p = await evalValue(tabId, locateExpr(`${DEEP_Q} return deepQuery(${JSON.stringify(t.selector)});`), {}, t.frameId);
    if (!p?.ok) throw new Error(p?.error === "no element matched" ? noMatch(t, "hover") : `hover ${t.ref || t.selector}: ${p?.error || "failed"}`);
    if (t.frameId) { const off = await frameOffset(tabId, t.frameId); p.x += off.x; p.y += off.y; }
    ({ x, y } = p);
  }
  if (!Number.isFinite(x) || !Number.isFinite(y)) throw new Error("hover needs a selector/ref or numeric x and y");
  await sendCdp(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", x, y });
  return { hovered: true, x, y };
}

// ── Dialogs, config, waiting ─────────────────────────────────────

async function cmdHandleDialog(args) {
  const tabId = await ensureAttached(args.tabId, { allowDialog: true });
  const d = dialogs.get(tabId);
  if (!d) throw new Error("no JavaScript dialog is open on this tab");
  const accept = args.accept !== false;
  await sendCdp(tabId, "Page.handleJavaScriptDialog", { accept, promptText: args.text == null ? d.defaultPrompt : String(args.text) });
  dialogs.delete(tabId);
  persistState();
  return { handled: true, accepted: accept, dialog: d };
}

async function cmdGetDialog(args) {
  const tabId = await ensureAttached(args.tabId, { allowDialog: true });
  return { dialog: dialogs.get(tabId) || null, autoHandled: dialogLog.filter((d) => d.tabId === tabId).slice(-20) };
}

async function cmdConfigure(args) {
  if (args.dialogPolicy != null) {
    if (!["manual", "accept", "dismiss"].includes(args.dialogPolicy)) throw new Error("dialogPolicy must be manual, accept or dismiss");
    config.dialogPolicy = args.dialogPolicy;
  }
  if (args.idleDetachMs != null) {
    const n = Number(args.idleDetachMs);
    if (!Number.isFinite(n) || n < 0) throw new Error("idleDetachMs must be >= 0 (0 disables)");
    config.idleDetachMs = n;
  }
  if (args.tabGroup != null) config.tabGroup = String(args.tabGroup).slice(0, 60);
  if (args.settleMs != null) {
    const n = Number(args.settleMs);
    if (!Number.isFinite(n) || n < 0) throw new Error("settleMs must be >= 0 (0 disables)");
    config.settleMs = n;
  }
  if (args.browserLabel != null) config.browserLabel = String(args.browserLabel).slice(0, 40);
  if (args.indicator != null) config.indicator = !!args.indicator;
  if (args.actionTimeoutMs != null) {
    const n = Number(args.actionTimeoutMs);
    if (!Number.isFinite(n) || n < 0) throw new Error("actionTimeoutMs must be >= 0 (0 disables the checks)");
    config.actionTimeoutMs = n;
  }
  await chrome.storage.local.set({ config }).catch(() => {});
  return { ...config };
}

async function cmdWaitForUrl(args) {
  const tabId = await ensureAttached(args.tabId);
  const timeoutMs = Math.max(1, Math.min(120_000, Number(args.timeoutMs ?? 10_000)));
  const re = args.pattern ? new RegExp(String(args.pattern)) : null;
  const sub = args.url != null ? String(args.url) : null;
  if (!re && sub === null) throw new Error("wait_for_url needs url (substring) or pattern (regex)");
  let url = "";
  for (const deadline = Date.now() + timeoutMs; ; await new Promise((r) => setTimeout(r, 100))) {
    url = (await chrome.tabs.get(tabId)).url || "";
    if (re ? re.test(url) : url.includes(sub)) return { matched: true, url };
    if (Date.now() >= deadline) return { matched: false, url };
  }
}

async function cmdWaitForText(args) {
  const tabId = await ensureAttached(args.tabId);
  const timeoutMs = Math.max(1, Math.min(120_000, Number(args.timeoutMs ?? 10_000)));
  const needle = JSON.stringify(String(args.text ?? ""));
  const ic = args.ignoreCase !== false;
  const found = await evalValue(tabId, `new Promise((resolve) => {
    const needle = ${ic ? `${needle}.toLowerCase()` : needle};
    const has = () => { const t = (document.body && document.body.innerText) || ""; return (${ic ? "t.toLowerCase()" : "t"}).includes(needle); };
    if (has()) return resolve(true);
    // CSS/visibility changes alter innerText without mutating the DOM, so poll too.
    const iv = setInterval(() => { if (has()) done(true); }, 250);
    const obs = new MutationObserver(() => { if (has()) done(true); });
    const timer = setTimeout(() => done(has()), ${timeoutMs});
    function done(v) { clearInterval(iv); obs.disconnect(); clearTimeout(timer); resolve(v); }
    obs.observe(document, { childList: true, subtree: true, characterData: true });
  })`, { awaitPromise: true }, args.frameId);
  return found ? { found: true } : { found: false, error: `text not found within ${timeoutMs}ms` };
}

// Network activity per tab. Capture starts the first time something needs
// it (wait_for_idle / network_log) so ordinary use pays nothing for it.
async function ensureNetwork(tabId) {
  let n = nets.get(tabId);
  if (!n) { n = { on: false, inflight: new Map(), last: Date.now(), log: [], byId: new Map() }; nets.set(tabId, n); }
  if (!n.on) { await sendCdp(tabId, "Network.enable", {}); n.on = true; }
  return n;
}

async function cmdWaitForIdle(args) {
  const tabId = await ensureAttached(args.tabId);
  const idleMs = Math.max(50, Number(args.idleMs ?? 500));
  const timeoutMs = Math.max(idleMs, Math.min(120_000, Number(args.timeoutMs ?? 15_000)));
  const n = await ensureNetwork(tabId);
  const start = Date.now();
  for (;;) {
    const now = Date.now();
    // Requests open for >10s are long-polls/streams, not page loading.
    let busy = 0;
    for (const t0 of n.inflight.values()) if (now - t0 < 10_000) busy++;
    if (busy === 0 && now - n.last >= idleMs) return { idle: true, waitedMs: now - start };
    if (now - start >= timeoutMs) return { idle: false, inflight: busy, waitedMs: now - start };
    await new Promise((r) => setTimeout(r, 50));
  }
}

async function cmdNetworkLog(args) {
  const tabId = await ensureAttached(args.tabId);
  const n = await ensureNetwork(tabId);
  let rows = n.log;
  if (args.filter) rows = rows.filter((r) => r.url.includes(String(args.filter)));
  if (args.failedOnly) rows = rows.filter((r) => r.failed || r.status >= 400);
  rows = rows.slice(-Math.max(1, Math.min(LOG_CAP, Number(args.limit ?? 100))));
  const out = rows.map(({ reqHeaders, respHeaders, wall, t0, bytes, ...r }) => (args.headers ? { ...r, reqHeaders, respHeaders } : r));
  if (args.clear) { n.log.length = 0; n.byId.clear(); }
  return { requests: out, inflight: n.inflight.size, note: "capture starts at the first call; earlier requests are not included" };
}

async function cmdConsoleLog(args) {
  const tabId = await ensureAttached(args.tabId);
  let c = consoles.get(tabId);
  if (!c) {
    c = { entries: [] };
    consoles.set(tabId, c);
    await sendCdp(tabId, "Runtime.enable", {});
    await sendCdp(tabId, "Log.enable", {});
  }
  let rows = c.entries;
  if (args.level) rows = rows.filter((e) => e.level === args.level);
  rows = rows.slice(-Math.max(1, Math.min(LOG_CAP, Number(args.limit ?? 100))));
  const out = rows.map((e) => ({ ...e }));
  if (args.clear) c.entries.length = 0;
  return { entries: out, note: "capture starts at the first call; earlier messages are not included" };
}

// ── Forms and pointer ────────────────────────────────────────────

async function cmdUploadFile(args) {
  const tabId = await ensureAttached(args.tabId);
  const t = resolveTarget(tabId, args);
  const files = (Array.isArray(args.files) ? args.files : [args.files]).filter(Boolean).map(String);
  if (!files.length) throw new Error("files (absolute paths) required");
  const { result, debuggee } = await evalRaw(tabId,
    `(() => { ${DEEP_Q} const el = deepQuery(${JSON.stringify(t.selector)}); return el && el.tagName === "INPUT" && el.type === "file" ? el : null; })()`,
    { returnByValue: false }, t.frameId);
  if (!result?.objectId) throw new Error(`upload_file ${t.ref || t.selector}: no <input type=file> matched`);
  await sendCdpOnce(debuggee, "DOM.setFileInputFiles", { files, objectId: result.objectId });
  return { uploaded: files.length };
}

async function cmdSelectOption(args) {
  const tabId = await ensureAttached(args.tabId);
  const t = resolveTarget(tabId, args);
  const want = JSON.stringify({ value: args.value ?? null, label: args.label ?? null, index: args.index ?? null });
  const r = await evalValue(tabId, `(() => {
    ${DEEP_Q}
    const el = deepQuery(${JSON.stringify(t.selector)});
    if (!el || el.tagName !== "SELECT") return { ok: false, error: "no <select> matched" };
    const w = ${want};
    const opts = [...el.options];
    const i = w.index != null ? w.index
      : w.value != null ? opts.findIndex((o) => o.value === String(w.value))
      : opts.findIndex((o) => o.text.trim() === String(w.label).trim());
    if (i < 0 || i >= opts.length) return { ok: false, error: "no such option", options: opts.map((o) => o.text.trim()).slice(0, 50) };
    el.selectedIndex = i;
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    return { ok: true, value: el.value, label: opts[i].text.trim() };
  })()`, {}, t.frameId);
  if (!r?.ok) throw new Error(`select_option ${t.ref || t.selector}: ${r?.error || "failed"}${r?.options ? " (options: " + JSON.stringify(r.options) + ")" : ""}`);
  return { ...r, ...(await settleTab(tabId, args)) };
}

async function pointFor(tabId, args, prefix) {
  const sel = args[prefix + "Selector"], ref = args[prefix + "Ref"];
  if (sel || ref) {
    const t = resolveTarget(tabId, { selector: sel, ref, frameId: args[prefix + "FrameId"] });
    const p = await evalValue(tabId, locateExpr(`${DEEP_Q} return deepQuery(${JSON.stringify(t.selector)});`), {}, t.frameId);
    if (!p?.ok) throw new Error(noMatch(t, "drag"));
    if (t.frameId) { const off = await frameOffset(tabId, t.frameId); p.x += off.x; p.y += off.y; }
    return { x: p.x, y: p.y };
  }
  const x = Number(args[prefix + "X"]), y = Number(args[prefix + "Y"]);
  if (!Number.isFinite(x) || !Number.isFinite(y)) throw new Error(`drag needs ${prefix}Selector/${prefix}Ref or ${prefix}X and ${prefix}Y`);
  return { x, y };
}

// ── Drag and drop ────────────────────────────────────────────────

// Does pressing the mouse here start a native (HTML5) drag?
async function startsNativeDrag(tabId, t) {
  try {
    return !!(await evalValue(tabId, `(() => { ${DEEP_Q} const el = deepQuery(${JSON.stringify(t.selector)}); return !!el && (!!el.closest("[draggable=true]") || el.tagName === "IMG" || el.tagName === "A" || (el.tagName === "INPUT" && el.type === "file")); })()`, {}, t.frameId));
  } catch { return false; }
}

const dragOp = (tabId, type, x, y, data) => sendCdp(tabId, "Input.dispatchDragEvent", { type, x, y, data });

async function mouseDrag(tabId, a, b, steps) {
  await sendCdp(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", x: a.x, y: a.y });
  await sendCdp(tabId, "Input.dispatchMouseEvent", { type: "mousePressed", x: a.x, y: a.y, button: "left", buttons: 1, clickCount: 1 });
  for (let i = 1; i <= steps; i++) {
    await sendCdp(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", x: a.x + ((b.x - a.x) * i) / steps, y: a.y + ((b.y - a.y) * i) / steps, button: "left", buttons: 1 });
  }
  await sendCdp(tabId, "Input.dispatchMouseEvent", { type: "mouseReleased", x: b.x, y: b.y, button: "left", buttons: 0, clickCount: 1 });
}

// Native HTML5 drag-and-drop: Chrome doesn't synthesize dragstart/dragover/drop
// from plain mouse events over CDP, so intercept the drag it would start and
// replay it as drag events at the target. Used automatically when the source is
// draggable (or html5:true); otherwise (sliders, mouse-driven sortable lists)
// it is a press / stepped move / release.
async function cmdDrag(args) {
  const tabId = await ensureAttached(args.tabId);
  const a = await pointFor(tabId, args, "from");
  const b = await pointFor(tabId, args, "to");
  const steps = Math.max(1, Math.min(100, Number(args.steps ?? 10)));
  let native = args.html5;
  if (native == null && (args.fromSelector || args.fromRef)) {
    native = await startsNativeDrag(tabId, resolveTarget(tabId, { selector: args.fromSelector, ref: args.fromRef, frameId: args.fromFrameId }));
  }
  if (native) {
    await sendCdp(tabId, "Input.setInterceptDrags", { enabled: true });
    try {
      dragData.delete(tabId);
      await sendCdp(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", x: a.x, y: a.y });
      await sendCdp(tabId, "Input.dispatchMouseEvent", { type: "mousePressed", x: a.x, y: a.y, button: "left", buttons: 1, clickCount: 1 });
      for (let i = 1; i <= 3; i++) await sendCdp(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", x: a.x + ((b.x - a.x) * i) / 3, y: a.y + ((b.y - a.y) * i) / 3, button: "left", buttons: 1 });
      for (const end = Date.now() + 800; !dragData.has(tabId) && Date.now() < end;) await sleep(15);
      const data = dragData.get(tabId);
      if (data) {
        await dragOp(tabId, "dragEnter", b.x, b.y, data);
        await dragOp(tabId, "dragOver", b.x, b.y, data);
        await dragOp(tabId, "dragOver", b.x + 1, b.y + 1, data);
        await dragOp(tabId, "drop", b.x, b.y, data);
        await sendCdp(tabId, "Input.dispatchMouseEvent", { type: "mouseReleased", x: b.x, y: b.y, button: "left", buttons: 0, clickCount: 1 });
        return { dragged: true, mode: "html5", from: a, to: b, ...(await settleTab(tabId, args)) };
      }
      // No native drag started after all: release and fall through to a plain mouse drag.
      await sendCdp(tabId, "Input.dispatchMouseEvent", { type: "mouseReleased", x: b.x, y: b.y, button: "left", buttons: 0, clickCount: 1 });
    } finally {
      await sendCdp(tabId, "Input.setInterceptDrags", { enabled: false }).catch(() => {});
    }
  }
  await mouseDrag(tabId, a, b, steps);
  return { dragged: true, mode: "mouse", from: a, to: b, ...(await settleTab(tabId, args)) };
}

// Drop local files onto a dropzone (an element listening for `drop`, with no
// <input type=file> to use upload_file on). Paths must be absolute.
async function cmdDropFiles(args) {
  const tabId = await ensureAttached(args.tabId);
  const files = (Array.isArray(args.files) ? args.files : [args.files]).filter(Boolean).map(String);
  if (!files.length) throw new Error("files (absolute paths) required");
  let x = Number(args.x), y = Number(args.y);
  if (args.selector || args.ref) {
    const t = resolveTarget(tabId, args);
    const p = await evalValue(tabId, locateExpr(`${DEEP_Q} return deepQuery(${JSON.stringify(t.selector)});`), {}, t.frameId);
    if (!p?.ok) throw new Error(p?.error === "no element matched" ? noMatch(t, "drop_files") : `drop_files ${t.ref || t.selector}: ${p?.error || "failed"}`);
    if (t.frameId) { const off = await frameOffset(tabId, t.frameId); p.x += off.x; p.y += off.y; }
    ({ x, y } = p);
  }
  if (!Number.isFinite(x) || !Number.isFinite(y)) throw new Error("drop_files needs a selector/ref or numeric x and y");
  const data = { items: [], files, dragOperationsMask: 1 };
  await dragOp(tabId, "dragEnter", x, y, data);
  await dragOp(tabId, "dragOver", x, y, data);
  await dragOp(tabId, "drop", x, y, data);
  return { dropped: files.length, x, y, ...(await settleTab(tabId, args)) };
}

// Some sites create an <input type=file> only when you click (and click() it
// from script), so there is nothing to upload_file to. Intercept the chooser
// that click opens and answer it with the files.
async function cmdChooseFile(args) {
  const tabId = await ensureAttached(args.tabId);
  const files = (Array.isArray(args.files) ? args.files : [args.files]).filter(Boolean).map(String);
  if (!files.length) throw new Error("files (absolute paths) required");
  const timeoutMs = Math.max(200, Math.min(30_000, Number(args.timeoutMs ?? 5000)));
  await sendCdp(tabId, "Page.setInterceptFileChooserDialog", { enabled: true });
  let timer;
  const opened = new Promise((resolve, reject) => {
    chooserWaiters.set(tabId, { resolve });
    timer = setTimeout(() => reject(new Error(`no file chooser opened within ${timeoutMs}ms after clicking ${args.ref || args.selector}`)), timeoutMs);
  });
  opened.catch(() => {}); // (handled below; avoid an unhandled rejection if the click itself throws first)
  try {
    await cmdClick({ tabId, ref: args.ref, selector: args.selector, frameId: args.frameId, force: args.force, settle: false });
    const ev = await opened;
    if (files.length > 1 && ev.mode === "selectSingle") throw new Error("this file chooser accepts a single file; pass one path");
    await sendCdp(tabId, "DOM.setFileInputFiles", { files, backendNodeId: ev.backendNodeId });
    return { chosen: files.length, mode: ev.mode, ...(await settleTab(tabId, args)) };
  } finally {
    clearTimeout(timer);
    chooserWaiters.delete(tabId);
    await sendCdp(tabId, "Page.setInterceptFileChooserDialog", { enabled: false }).catch(() => {});
  }
}


// ── snapshot: a compact, ref-addressable view of the page ─────────

// Runs inside a document. Lists interactive elements with role, accessible
// name, state and viewport centre, stamping each with data-hermes-ref so a
// later click/type/... can address it exactly. Pierces open shadow roots.
// Helpers shared by the flat (snapshotScript) and outline (treeScript) page
// walkers: what counts as interactive, role and accessible-name rules, and the
// record built for one element.
const SNAP_HELPERS = `
    const INTERACTIVE = 'a[href],button,input:not([type=hidden]),select,textarea,summary,[role=button],[role=link],[role=checkbox],[role=radio],[role=tab],[role=menuitem],[role=menuitemcheckbox],[role=menuitemradio],[role=switch],[role=combobox],[role=option],[role=textbox],[role=searchbox],[role=slider],[role=treeitem],[contenteditable=""],[contenteditable=true],[onclick],[tabindex]:not([tabindex="-1"])';
    const roots = [];
    const collect = (root) => { roots.push(root); for (const el of root.querySelectorAll("*")) if (el.shadowRoot) collect(el.shadowRoot); };
    collect(document);
    for (const r of roots) for (const el of r.querySelectorAll("[data-hermes-ref]")) el.removeAttribute("data-hermes-ref");
    const clean = (t) => (t || "").replace(/\\s+/g, " ").trim();
    const roleOf = (el) => {
      const explicit = el.getAttribute("role");
      if (explicit) return explicit.split(" ")[0];
      const tag = el.tagName.toLowerCase();
      if (tag === "a") return "link";
      if (tag === "button" || tag === "summary") return "button";
      if (tag === "select") return el.multiple ? "listbox" : "combobox";
      if (tag === "textarea") return "textbox";
      if (tag === "input") {
        const t = (el.type || "text").toLowerCase();
        if (["button", "submit", "reset", "image"].includes(t)) return "button";
        if (t === "checkbox" || t === "radio") return t;
        if (t === "range") return "slider";
        if (t === "search") return "searchbox";
        if (t === "file") return "file";
        return "textbox";
      }
      return "generic";
    };
    const nameOf = (el) => {
      const al = el.getAttribute("aria-label"); if (al) return clean(al);
      const lb = el.getAttribute("aria-labelledby");
      if (lb) { const t = clean(lb.split(/\\s+/).map((id) => (el.getRootNode().getElementById ? el.getRootNode().getElementById(id) : document.getElementById(id))?.textContent || "").join(" ")); if (t) return t; }
      if (el.labels && el.labels.length) { const t = clean(el.labels[0].innerText || el.labels[0].textContent); if (t) return t; }
      const tag = el.tagName.toLowerCase();
      if (tag === "input" && ["button", "submit", "reset"].includes((el.type || "").toLowerCase()) && el.value) return clean(el.value);
      if (tag === "input" && el.type === "image") return clean(el.alt);
      const txt = clean(el.innerText || el.textContent);
      if (txt) return txt.slice(0, 80);
      const img = el.querySelector && el.querySelector("img[alt]"); if (img && clean(img.alt)) return clean(img.alt).slice(0, 80);
      return clean(el.getAttribute("title") || el.getAttribute("placeholder") || el.getAttribute("name") || "").slice(0, 80);
    };
    const vw = innerWidth, vh = innerHeight;
    const pos = (el) => {
      const r = el.getBoundingClientRect();
      const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
      return { x: Math.round(cx), y: Math.round(cy), w: Math.round(r.width), h: Math.round(r.height), inView: cx >= 0 && cy >= 0 && cx <= vw && cy <= vh, _cx: cx, _cy: cy };
    };
    const describe = (el, ref) => {
      const p = pos(el);
      const e = { ref, role: roleOf(el), name: nameOf(el), tag: el.tagName.toLowerCase(), x: p.x, y: p.y, w: p.w, h: p.h, inView: p.inView };
      if (p.inView) {
        const top = document.elementFromPoint(p._cx, p._cy);
        if (top && !(top === el || el.contains(top) || top.contains(el)) && !(top.getRootNode().host && el.contains(top.getRootNode().host))) e.covered = true;
      }
      if (el.disabled || el.getAttribute("aria-disabled") === "true") e.disabled = true;
      if (el.checked === true || el.getAttribute("aria-checked") === "true") e.checked = true;
      if (el.getAttribute("aria-selected") === "true" || el.selected === true) e.selected = true;
      const ex = el.getAttribute("aria-expanded"); if (ex) e.expanded = ex === "true";
      if (el.required) e.required = true;
      if (el.tagName === "INPUT" || el.tagName === "TEXTAREA") {
        const t = (el.type || "").toLowerCase();
        if (t !== "password" && t !== "checkbox" && t !== "radio" && t !== "file" && el.value) e.value = el.value.slice(0, 60);
        if (t === "password" && el.value) e.value = "(set)";
        if (t && t !== "text") e.type = t;
      } else if (el.tagName === "SELECT") {
        e.value = clean(el.selectedOptions && el.selectedOptions[0] ? el.selectedOptions[0].text : "").slice(0, 60);
      }
      if (el.tagName === "A" && el.href) e.href = el.href.slice(0, 100);
      if (document.activeElement === el) e.focused = true;
      return e;
    };
    const pageInfo = () => ({ url: location.href, title: document.title, viewport: { w: vw, h: vh }, scroll: { x: Math.round(scrollX), y: Math.round(scrollY), maxY: Math.max(0, document.documentElement.scrollHeight - vh) } });
`;

// Flat list of interactive elements (the default snapshot).
function snapshotScript(prefix, max) {
  return `(() => {
    const PREFIX = ${JSON.stringify(prefix)}, MAX = ${max};
    ${SNAP_HELPERS}
    const elements = []; let n = 0, truncated = false;
    outer: for (const root of roots) {
      for (const el of root.querySelectorAll(INTERACTIVE)) {
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) continue;
        const cs = getComputedStyle(el);
        if (cs.visibility === "hidden" || cs.display === "none") continue;
        if (el.closest("[data-hermes-indicator]")) continue;
        if (n >= MAX) { truncated = true; break outer; }
        const ref = PREFIX + (++n);
        el.setAttribute("data-hermes-ref", ref);
        elements.push(describe(el, ref));
      }
    }
    const headings = [...document.querySelectorAll("h1,h2,h3,[role=heading]")].slice(0, 25)
      .map((h) => ({ level: Number(h.tagName[1]) || Number(h.getAttribute("aria-level")) || 2, text: clean(h.innerText || h.textContent).slice(0, 100) }))
      .filter((h) => h.text);
    return { ...pageInfo(), elements, headings, truncated };
  })()`;
}

// Outline of the whole page: landmarks, headings, text blocks and controls in
// document order with their nesting depth, so non-interactive content can be
// read, referenced (ref = click/hover/screenshot target) and located too.
function treeScript(prefix, max) {
  return `(() => {
    const PREFIX = ${JSON.stringify(prefix)}, MAX = ${max};
    ${SNAP_HELPERS}
    const SKIP = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE", "SVG", "IFRAME", "HEAD", "LINK", "META"]);
    const TEXT_BLOCK = new Set(["P", "LI", "TD", "TH", "DT", "DD", "BLOCKQUOTE", "PRE", "FIGCAPTION", "CAPTION", "LABEL", "LEGEND"]);
    const LANDMARK = { NAV: "navigation", MAIN: "main", HEADER: "banner", FOOTER: "contentinfo", ASIDE: "complementary", FORM: "form", ARTICLE: "article", DIALOG: "dialog", UL: "list", OL: "list", TABLE: "table" };
    const ROLE_LANDMARKS = new Set(["navigation", "main", "banner", "contentinfo", "complementary", "form", "search", "region", "dialog", "alert", "list", "table", "tablist", "menu", "toolbar"]);
    const nodes = []; let n = 0, truncated = false, last = "";
    const stamp = (el) => { const ref = PREFIX + (++n); el.setAttribute("data-hermes-ref", ref); return ref; };
    const room = () => { if (nodes.length >= MAX) { truncated = true; return false; } return true; };
    const walk = (el, depth) => {
      if (truncated || el.nodeType !== 1) return;
      const tag = el.tagName.toUpperCase();
      if (SKIP.has(tag) || el.hasAttribute("data-hermes-indicator") || el.getAttribute("aria-hidden") === "true") return;
      const cs = getComputedStyle(el);
      if (cs.display === "none" || cs.visibility === "hidden") return;
      if (el.matches(INTERACTIVE)) {
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0 || !room()) return;
        nodes.push({ kind: "control", depth, ...describe(el, stamp(el)) });
        return;
      }
      if (/^H[1-6]$/.test(tag)) {
        const text = clean(el.innerText); if (!text || !room()) return;
        nodes.push({ kind: "heading", depth, level: Number(tag[1]), text: text.slice(0, 160), ref: stamp(el), ...strip(pos(el)) });
        return;
      }
      let d = depth;
      const role = el.getAttribute("role");
      const lm = ROLE_LANDMARKS.has(role) ? role : LANDMARK[tag];
      if (lm && (tag !== "UL" && tag !== "OL" || el.children.length > 1)) {
        if (!room()) return;
        nodes.push({ kind: "landmark", depth, role: lm, name: clean(el.getAttribute("aria-label") || "").slice(0, 60), ref: stamp(el), ...strip(pos(el)) });
        d = depth + 1;
      }
      if (TEXT_BLOCK.has(tag) && !el.querySelector(INTERACTIVE)) {
        const text = clean(el.innerText);
        if (text && room() && text !== last) { last = text; nodes.push({ kind: "text", depth: d, text: text.slice(0, 160), chars: text.length, ref: stamp(el), ...strip(pos(el)) }); }
        return;
      }
      const leaf = el.children.length === 0 && !el.shadowRoot;
      for (const ch of el.childNodes) {
        if (truncated) return;
        if (ch.nodeType === 3) {
          const t = clean(ch.nodeValue);
          if (t.length < 2 || t === last || !room()) continue;
          last = t;
          if (leaf) nodes.push({ kind: "text", depth: d, text: t.slice(0, 160), chars: t.length, ref: stamp(el), ...strip(pos(el)) });
          else nodes.push({ kind: "text", depth: d, text: t.slice(0, 160), chars: t.length });
        } else walk(ch, d);
      }
      if (el.shadowRoot) for (const ch of el.shadowRoot.children) walk(ch, d);
    };
    const strip = (p) => ({ x: p.x, y: p.y, w: p.w, h: p.h, inView: p.inView });
    walk(document.body || document.documentElement, 0);
    return { ...pageInfo(), nodes, truncated };
  })()`;
}

// Keep the nodes matching `pred` and, for context, their ancestors.
function keepWithAncestors(nodes, pred) {
  const keep = nodes.map(pred);
  for (let i = nodes.length - 1; i >= 0; i--) {
    if (!keep[i]) continue;
    let depth = nodes[i].depth;
    for (let j = i - 1; j >= 0 && depth > 0; j--) if (nodes[j].depth < depth) { keep[j] = true; depth = nodes[j].depth; }
  }
  return nodes.filter((_, i) => keep[i]);
}

// ── Accessibility-tree snapshot (source: "ax") ───────────────────

// Roles worth acting on. The DOM walker guesses roles and names from tags and
// attributes; Chrome's accessibility tree has the *computed* answer (ARIA, label
// associations, hidden-ness, content-derived names), so it is the exact one when
// precision matters. Trade-offs: elements with no accessible role (a bare
// <div onclick>) aren't listed, it costs a few extra calls per element, and it
// doesn't see into cross-origin iframes (use the default source for those).
const AX_ROLES = new Set(["button", "link", "textbox", "searchbox", "combobox", "listbox", "option", "checkbox", "radio", "switch", "slider", "spinbutton",
  "menuitem", "menuitemcheckbox", "menuitemradio", "tab", "treeitem", "textarea", "PopUpButton", "DisclosureTriangle", "ComboBoxSelect", "ColorWell", "DateTime"]);
const axProp = (n, name) => n.properties?.find((p) => p.name === name)?.value?.value;

async function axFrame(tabId, frameId, prefix, max) {
  const { nodes } = await sendCdp(tabId, "Accessibility.getFullAXTree", frameId ? { frameId } : {});
  const picks = (nodes || []).filter((n) => !n.ignored && n.backendDOMNodeId != null && AX_ROLES.has(n.role?.value)).slice(0, max);
  const headings = (nodes || []).filter((n) => !n.ignored && n.role?.value === "heading" && n.name?.value).slice(0, 25)
    .map((n) => ({ level: Number(axProp(n, "level")) || 2, text: String(n.name.value).slice(0, 100) }));
  if (!picks.length) return { elements: [], headings, truncated: false };
  const { nodeIds } = await sendCdp(tabId, "DOM.pushNodesByBackendIdsToFrontend", { backendNodeIds: picks.map((n) => n.backendDOMNodeId) });
  const out = new Array(picks.length).fill(null);
  const one = async (i) => {
    const n = picks[i], nodeId = nodeIds[i];
    if (!nodeId) return;
    const q = (await sendCdp(tabId, "DOM.getContentQuads", { backendNodeId: n.backendDOMNodeId }).catch(() => null))?.quads?.[0];
    if (!q) return;                                              // no layout box: not rendered
    const xs = [q[0], q[2], q[4], q[6]], ys = [q[1], q[3], q[5], q[7]];
    const x0 = Math.min(...xs), x1 = Math.max(...xs), y0 = Math.min(...ys), y1 = Math.max(...ys);
    if (x1 - x0 <= 0 || y1 - y0 <= 0) return;
    out[i] = { n, nodeId, x0, y0, w: x1 - x0, h: y1 - y0 };
  };
  for (let i = 0; i < picks.length; i += 40) {          // layout lookups, 40 in flight at a time
    const batch = [];
    for (let k = i; k < Math.min(i + 40, picks.length); k++) batch.push(one(k));
    await Promise.all(batch);
  }
  const elements = [];
  for (const o of out) {
    if (!o) continue;
    const ref = prefix + (elements.length + 1);
    await sendCdp(tabId, "DOM.setAttributeValue", { nodeId: o.nodeId, name: "data-hermes-ref", value: ref });
    const { n } = o;
    const e = { ref, role: String(n.role.value), name: String(n.name?.value ?? "").slice(0, 80), x: Math.round(o.x0 + o.w / 2), y: Math.round(o.y0 + o.h / 2), w: Math.round(o.w), h: Math.round(o.h) };
    if (axProp(n, "disabled")) e.disabled = true;
    const checked = axProp(n, "checked"); if (checked === "true" || checked === true || checked === "mixed") e.checked = true;
    if (axProp(n, "selected")) e.selected = true;
    const exp = axProp(n, "expanded"); if (exp !== undefined) e.expanded = exp === true || exp === "true";
    if (axProp(n, "required")) e.required = true;
    if (axProp(n, "focused")) e.focused = true;
    if (axProp(n, "invalid") && axProp(n, "invalid") !== "false") e.invalid = true;
    if (axProp(n, "readonly")) e.readonly = true;
    const v = n.value?.value; if (v !== undefined && v !== "" && e.role !== "link") e.value = e.role === "textbox" && /password/i.test(String(n.description?.value ?? "")) ? "(set)" : String(v).slice(0, 60);
    const url = axProp(n, "url"); if (url) e.href = String(url).slice(0, 100);
    elements.push(e);
  }
  return { elements, headings, truncated: (nodes || []).filter((n) => !n.ignored && n.backendDOMNodeId != null && AX_ROLES.has(n.role?.value)).length > max };
}

async function axSnapshot(tabId, args) {
  const max = Math.max(1, Math.min(1000, Number(args.max ?? 300)));
  await sendCdp(tabId, "Accessibility.enable", {});
  await sendCdp(tabId, "DOM.enable", {});
  await sendCdp(tabId, "DOM.getDocument", { depth: 0 });
  // clear the previous snapshot's refs everywhere before stamping new ones
  const page = await evalValue(tabId, `(() => {
    const roots = [document]; const collect = (r) => { for (const el of r.querySelectorAll("*")) if (el.shadowRoot) { roots.push(el.shadowRoot); collect(el.shadowRoot); } };
    collect(document);
    for (const r of roots) for (const el of r.querySelectorAll("[data-hermes-ref]")) el.removeAttribute("data-hermes-ref");
    return { url: location.href, title: document.title, viewport: { w: innerWidth, h: innerHeight },
             scroll: { x: Math.round(scrollX), y: Math.round(scrollY), maxY: Math.max(0, document.documentElement.scrollHeight - innerHeight) } };
  })()`);
  const map = new Map();
  const main = await axFrame(tabId, null, "e", max);
  main.elements.forEach((e) => map.set(e.ref, null));
  const all = [...main.elements];
  const frames = [];
  let truncated = main.truncated;
  if (args.frames !== false) {
    const kids = (await cmdFrameTree({ tabId })).frames.filter((f) => f.parentId !== null);
    const targets = await chrome.debugger.getTargets();
    for (let i = 0; i < kids.length && all.length < max; i++) {
      const f = kids[i], n = i + 1;
      if (f.outOfProcess || targets.some((t) => t.id === f.frameId && t.tabId == null)) {
        frames.push({ n, frameId: f.frameId, url: f.url, crossOrigin: true, error: "cross-origin frame is not covered by source=ax; use the default source" });
        continue;
      }
      try {
        const sub = await axFrame(tabId, f.frameId, `f${n}e`, max - all.length);
        for (const e of sub.elements) { e.frame = n; map.set(e.ref, f.frameId); }
        all.push(...sub.elements);
        truncated = truncated || sub.truncated;
        frames.push({ n, frameId: f.frameId, url: f.url, crossOrigin: !!f.isCrossOrigin, elements: sub.elements.length });
      } catch (e) { frames.push({ n, frameId: f.frameId, url: f.url, error: String(e.message).slice(0, 120) }); }
    }
  }
  for (const e of all) e.inView = e.x >= 0 && e.y >= 0 && e.x <= page.viewport.w && e.y <= page.viewport.h;
  refFrames.set(tabId, map);
  persistState();
  let elements = all;
  if (args.viewportOnly) elements = elements.filter((e) => e.inView);
  const afterView = elements.length;
  const q = args.query ? String(args.query).toLowerCase() : null;
  if (q) elements = elements.filter((e) => `${e.role} ${e.name} ${e.value ?? ""} ${e.href ?? ""}`.toLowerCase().includes(q));
  if (args.roles) { const roles = new Set([].concat(args.roles).map(String)); elements = elements.filter((e) => roles.has(e.role)); }
  return { ...page, elements, headings: main.headings, frames, truncated, source: "ax", ...(args.query || args.roles ? { matched: elements.length, total: afterView } : {}) };
}

// mode "elements" (default): flat list of interactive elements.
// mode "tree": the whole page outline (see treeScript).
async function cmdSnapshot(args) {
  const tabId = await ensureAttached(args.tabId);
  const tree = args.mode === "tree";
  if (args.source === "ax") {
    if (tree) throw new Error('source "ax" supports mode "elements" only (the outline needs the DOM walker)');
    return axSnapshot(tabId, args);
  }
  const key = tree ? "nodes" : "elements";
  const script = tree ? treeScript : snapshotScript;
  const max = Math.max(1, Math.min(tree ? 3000 : 1000, Number(args.max ?? (tree ? 800 : 300))));
  const map = new Map();
  const main = await evalValue(tabId, script("e", max));
  for (const e of main[key]) if (e.ref) map.set(e.ref, null);
  const frames = [];
  let truncated = main.truncated;
  let total = main[key].length;
  if (args.frames !== false) {
    const kids = (await cmdFrameTree({ tabId })).frames.filter((f) => f.parentId !== null);
    for (let i = 0; i < kids.length && total < max; i++) {
      const f = kids[i], n = i + 1;
      try {
        const sub = await evalValue(tabId, script(`f${n}e`, max - total), {}, f.frameId);
        const off = await frameOffset(tabId, f.frameId);
        for (const e of sub[key]) {
          if (e.x != null) {
            e.x += Math.round(off.x); e.y += Math.round(off.y);
            e.inView = e.x >= 0 && e.y >= 0 && e.x <= main.viewport.w && e.y <= main.viewport.h;
          }
          e.frame = n;
          delete e.covered; // occlusion is only checked inside the frame's own document
          if (e.ref) map.set(e.ref, f.frameId);
        }
        main[key].push(...sub[key]);
        total += sub[key].length;
        truncated = truncated || sub.truncated;
        frames.push({ n, frameId: f.frameId, url: f.url, crossOrigin: !!f.isCrossOrigin, [key]: sub[key].length, elements: sub[key].length });
      } catch (e) {
        frames.push({ n, frameId: f.frameId, url: f.url, error: e.message.slice(0, 120) });
      }
    }
  }
  refFrames.set(tabId, map);
  persistState();
  const filtered = !!(args.query || args.roles || args.viewportOnly);
  const totalAll = main[key].length;
  const q = args.query ? String(args.query).toLowerCase() : null;
  const roles = args.roles ? new Set([].concat(args.roles).map(String)) : null;
  const text = (e) => `${e.role ?? ""} ${e.name ?? ""} ${e.text ?? ""} ${e.value ?? ""} ${e.href ?? ""} ${e.type ?? ""}`.toLowerCase();
  if (tree) {
    if (args.viewportOnly) main.nodes = keepWithAncestors(main.nodes, (e) => e.inView === true);
    if (q) main.nodes = keepWithAncestors(main.nodes, (e) => text(e).includes(q));
    if (roles) main.nodes = keepWithAncestors(main.nodes, (e) => e.kind === "control" && roles.has(e.role));
  } else {
    if (args.viewportOnly) main.elements = main.elements.filter((e) => e.inView);
    const afterView = main.elements.length;
    if (q) main.elements = main.elements.filter((e) => text(e).includes(q));
    if (roles) main.elements = main.elements.filter((e) => roles.has(e.role));
    if (args.query || args.roles) return { ...main, frames, truncated, matched: main.elements.length, total: afterView };
  }
  return { ...main, frames, truncated, mode: tree ? "tree" : "elements", ...(filtered && tree ? { matched: main.nodes.length, total: totalAll } : {}) };
}

// ── batch, forms, windows, downloads ─────────────────────────────

// Run several commands in one round trip, in order. Steps are {cmd, args};
// a step without tabId inherits the batch's, and "$tab" means "the tab id
// from the most recent step that returned one" (e.g. after new_tab).
async function cmdBatch(args) {
  const steps = Array.isArray(args.steps) ? args.steps : [];
  if (!steps.length) throw new Error("batch needs a non-empty steps array");
  if (steps.length > 100) throw new Error("batch is limited to 100 steps");
  const stopOnError = args.stopOnError !== false;
  const results = [];
  let lastTab = args.tabId ?? null, failed = 0;
  for (let i = 0; i < steps.length; i++) {
    const { cmd, args: a0 } = steps[i] || {};
    const fn = COMMAND_DISPATCH[cmd];
    if (!fn || cmd === "batch" || cmd === "reload_extension") {
      results.push({ cmd, ok: false, error: `cannot run ${JSON.stringify(cmd)} inside a batch` });
      failed++;
      if (stopOnError) return { results, completed: i, failed, stoppedAt: i };
      continue;
    }
    const a = { ...(a0 || {}) };
    if (a.tabId === "$tab") a.tabId = lastTab;
    else if (a.tabId == null && lastTab != null) a.tabId = lastTab;
    try {
      const result = await fn(a);
      if (Number.isInteger(result?.tabId)) lastTab = result.tabId;
      results.push({ cmd, ok: true, result });
    } catch (e) {
      failed++;
      results.push({ cmd, ok: false, error: e?.message || String(e) });
      if (stopOnError) return { results, completed: i, failed, stoppedAt: i };
    }
  }
  return { results, completed: steps.length, failed };
}

// Set many form controls at once. `fields` is [{ref|selector, value, frameId?}]
// or a {ref-or-selector: value} map. Text/number/date/range/textarea/
// contenteditable get the value (native setter + input/change events so
// frameworks notice), selects match by value or visible label, checkboxes and
// radios take true/false.
async function cmdFormFill(args) {
  const tabId = await ensureAttached(args.tabId);
  let fields = args.fields;
  if (fields && !Array.isArray(fields) && typeof fields === "object") {
    fields = Object.entries(fields).map(([k, v]) => (/^f?\d*e\d+$/.test(k) ? { ref: k, value: v } : { selector: k, value: v }));
  }
  if (!Array.isArray(fields) || !fields.length) throw new Error("form_fill needs fields");
  const out = [];
  for (const f of fields) {
    const t = resolveTarget(tabId, f);
    let r;
    try {
      r = await evalValue(tabId, `(() => {
        ${DEEP_Q}
        const el = deepQuery(${JSON.stringify(t.selector)});
        if (!el) return { ok: false, error: "no element matched" };
        const v = ${JSON.stringify(f.value ?? null)};
        const fire = (n) => el.dispatchEvent(new Event(n, { bubbles: true }));
        const tag = el.tagName, type = (el.type || "").toLowerCase();
        el.scrollIntoView({ block: "center" });
        if (tag === "SELECT") {
          const opts = [...el.options];
          const i = opts.findIndex((o) => o.value === String(v)) >= 0 ? opts.findIndex((o) => o.value === String(v)) : opts.findIndex((o) => o.text.trim() === String(v).trim());
          if (i < 0) return { ok: false, error: "no such option", options: opts.map((o) => o.text.trim()).slice(0, 50) };
          el.selectedIndex = i; fire("input"); fire("change");
          return { ok: true, value: el.value };
        }
        if (tag === "INPUT" && (type === "checkbox" || type === "radio")) {
          const want = v === true || v === "true" || v === "on" || v === 1;
          if (type === "radio" && !want) return { ok: true, checked: el.checked, note: "radio buttons are chosen by selecting another one" };
          if (el.checked !== want) el.click();
          return { ok: true, checked: el.checked };
        }
        if (tag === "INPUT" && type === "file") return { ok: false, error: "use upload_file for file inputs" };
        if (tag === "INPUT" || tag === "TEXTAREA") {
          el.focus();
          const proto = tag === "INPUT" ? HTMLInputElement.prototype : HTMLTextAreaElement.prototype;
          Object.getOwnPropertyDescriptor(proto, "value").set.call(el, v == null ? "" : String(v));
          fire("input"); fire("change");
          return { ok: true, value: type === "password" ? "(set)" : el.value.slice(0, 60) };
        }
        if (el.isContentEditable) { el.focus(); el.textContent = v == null ? "" : String(v); fire("input"); return { ok: true }; }
        return { ok: false, error: "not a form control: " + tag };
      })()`, {}, t.frameId);
    } catch (e) {
      r = { ok: false, error: e.message };
    }
    const row = { target: t.ref || t.selector, ...r };
    if (!r.ok && r.error === "no element matched" && t.ref) row.error += " (stale ref? take a fresh snapshot)";
    out.push(row);
    if (!r.ok && !args.continueOnError) return { fields: out, filled: out.filter((x) => x.ok).length, failed: 1, stoppedAt: out.length - 1 };
  }
  return { fields: out, filled: out.filter((x) => x.ok).length, failed: out.filter((x) => !x.ok).length, ...(await settleTab(tabId, args)) };
}

async function cmdResizeWindow(args) {
  let windowId = args.windowId;
  if (windowId == null) {
    if (!Number.isInteger(args.tabId)) throw new Error("tabId or windowId required");
    windowId = (await chrome.tabs.get(args.tabId)).windowId;
  }
  const upd = {};
  for (const k of ["width", "height", "left", "top"]) if (args[k] != null) upd[k] = Math.round(Number(args[k]));
  if (args.state) upd.state = String(args.state);
  else if (upd.width != null || upd.height != null) upd.state = "normal"; // a maximized window ignores size changes
  if (!Object.keys(upd).length) throw new Error("give width/height/left/top and/or state (normal|minimized|maximized|fullscreen)");
  await chrome.windows.update(windowId, upd);
  const w = await chrome.windows.get(windowId);
  return { windowId, width: w.width, height: w.height, left: w.left, top: w.top, state: w.state };
}

const shapeDownload = (d) => ({
  id: d.id, filename: d.filename, url: (d.finalUrl || d.url || "").slice(0, 200), mime: d.mime, state: d.state,
  bytesReceived: d.bytesReceived, totalBytes: d.totalBytes, startTime: d.startTime, endTime: d.endTime || null,
  error: d.error || null, exists: d.exists !== false,
});

async function cmdListDownloads(args) {
  const q = { orderBy: ["-startTime"], limit: Math.max(1, Math.min(100, Number(args.limit ?? 20))) };
  if (args.state) q.state = String(args.state);
  return { downloads: (await chrome.downloads.search(q)).map(shapeDownload) };
}

// Wait for a download that started recently (default: within the last 10s,
// so `click` then `wait_for_download` can't miss one that began during the
// click's settle) and finished. Returns its local path.
async function cmdWaitForDownload(args) {
  const timeoutMs = Math.max(100, Math.min(300_000, Number(args.timeoutMs ?? 30_000)));
  const since = Date.now() - Math.max(0, Number(args.sinceMs ?? 10_000));
  const contains = args.urlContains ? String(args.urlContains) : null;
  for (const deadline = Date.now() + timeoutMs; ; await sleep(100)) {
    const items = await chrome.downloads.search({ orderBy: ["-startTime"], limit: 10 });
    const d = items.find((x) => Date.parse(x.startTime) >= since && (!contains || (x.finalUrl || x.url || "").includes(contains) || (x.filename || "").includes(contains)));
    if (d && d.state === "complete") return { completed: true, download: shapeDownload(d), path: d.filename };
    if (d && d.state === "interrupted") return { completed: false, download: shapeDownload(d), error: d.error || "interrupted" };
    if (Date.now() >= deadline) return { completed: false, error: d ? "download still in progress" : "no matching download started", ...(d ? { download: shapeDownload(d) } : {}) };
  }
}

async function cmdRemoveDownload(args) {
  const id = Number(args.id);
  if (!Number.isInteger(id)) throw new Error("download id required");
  if (args.deleteFile) await chrome.downloads.removeFile(id).catch(() => {});
  await chrome.downloads.erase({ id });
  return { removed: id, fileDeleted: !!args.deleteFile };
}

// ── History, events, scrolling inside panes, PDFs ────────────────

// back / forward / reload. A page restored from the back-forward cache may
// never report "loading", so besides the load event we also watch for the
// URL changing to a finished page.
async function historyNav(args, how) {
  // A crashed or discarded tab can't be attached to, but reload is exactly how to revive it.
  if (how === "reload" && Number.isInteger(args.tabId) && (crashed.has(args.tabId) || sessions.has(args.tabId) === false)) {
    crashed.delete(args.tabId);
  }
  const tabId = how === "reload" && Number.isInteger(args.tabId) ? args.tabId : await ensureAttached(args.tabId);
  const wait = args.wait !== false;
  const timeoutMs = Math.max(1, Math.min(60_000, Number(args.timeoutMs ?? 15_000)));
  const tab0 = await chrome.tabs.get(tabId);
  const before = tab0.url;
  if (how === "reload" && (tab0.discarded || !sessions.get(tabId)?.attached)) sessions.delete(tabId);
  const loading = wait ? waitForLoad(tabId, timeoutMs) : null;
  try {
    if (how === "back") await chrome.tabs.goBack(tabId);
    else if (how === "forward") await chrome.tabs.goForward(tabId);
    else await chrome.tabs.reload(tabId, { bypassCache: !!args.hard });
  } catch (e) {
    loading?.cancel();
    throw new Error(`${how === "reload" ? "reload" : "go_" + how}: ${/history|previous|next/i.test(e.message) ? "no page to go " + how + " to" : e.message}`);
  }
  let loaded = null;
  if (loading) {
    const poll = (async () => {
      for (const end = Date.now() + timeoutMs; Date.now() < end; await sleep(60)) {
        if (how === "reload") return false; // same URL: only the load event can tell
        const t = await chrome.tabs.get(tabId);
        if (t.url !== before && t.status === "complete") return true;
      }
      return false;
    })();
    loaded = await Promise.race([loading, poll.then((ok) => (ok ? true : loading))]);
    loading.cancel();
  }
  const t = await chrome.tabs.get(tabId);
  return { url: t.url, title: t.title, loaded, ...(wait ? await settleTab(tabId, args) : {}) };
}
const cmdGoBack = (args) => historyNav(args, "back");
const cmdGoForward = (args) => historyNav(args, "forward");
const cmdReload = (args) => historyNav(args, "reload");

// Things that happened between commands: tabs/popups opened, dialogs shown,
// downloads started/finished, attached tabs navigating.
async function cmdGetEvents(args) {
  const since = Number(args.since ?? 0);
  let rows = events.filter((e) => e.seq > since && (args.tabId == null || e.tabId === args.tabId || e.openerTabId === args.tabId));
  if (args.types) rows = rows.filter((e) => [].concat(args.types).includes(e.type));
  rows = rows.slice(-Math.max(1, Math.min(200, Number(args.limit ?? 100))));
  return { events: rows, lastSeq: eventSeq };
}

// Wheel-scroll at a viewport point (scrolls whatever pane is under it), or
// scroll one element's own content (`within`/`withinRef`), or the page.
async function cmdScroll(args) {
  const tabId = await ensureAttached(args.tabId);
  const dx = Number(args.dx ?? 0), dy = Number(args.dy ?? 0);
  // (1) a specific scrollable element's own content
  if (args.within || args.withinRef) {
    const t = resolveTarget(tabId, { selector: args.within, ref: args.withinRef, frameId: args.frameId });
    const spec = JSON.stringify({ selector: t.selector, to: args.to ?? null, dx, dy });
    const r = await evalValue(tabId, `(() => {
      ${DEEP_Q}
      const a = ${spec};
      const el = deepQuery(a.selector);
      if (!el) return { ok: false, error: "no element matched" };
      if (a.to === "top") el.scrollTo({ top: 0 });
      else if (a.to === "bottom") el.scrollTo({ top: el.scrollHeight });
      else el.scrollBy({ left: a.dx, top: a.dy });
      return { ok: true, scrollTop: Math.round(el.scrollTop), scrollLeft: Math.round(el.scrollLeft), scrollHeight: el.scrollHeight, clientHeight: el.clientHeight,
               atBottom: el.scrollTop + el.clientHeight >= el.scrollHeight - 1 };
    })()`, {}, t.frameId);
    if (!r?.ok) throw new Error(noMatch(t, "scroll within"));
    return r;
  }
  // (2) a real mouse wheel at a point: scrolls whichever pane is under it
  if (args.x != null && args.y != null && (dx || dy)) {
    const x = Number(args.x), y = Number(args.y);
    if (!Number.isFinite(x) || !Number.isFinite(y)) throw new Error("x and y must be numbers");
    await sendCdp(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", x, y });
    await sendCdp(tabId, "Input.dispatchMouseEvent", { type: "mouseWheel", x, y, deltaX: dx, deltaY: dy });
    await sleep(60); // let smooth scrolling start
    return { wheel: true, x, y, deltaX: dx, deltaY: dy };
  }
  // (3) the page, or bring an element into view
  const t = args.selector || args.ref ? resolveTarget(tabId, args) : { selector: null, frameId: args.frameId || null };
  const spec = JSON.stringify({ selector: t.selector, to: args.to ?? null, dx, dy });
  const r = await evalValue(tabId, `(() => {
    ${DEEP_Q}
    const a = ${spec};
    if (a.selector) {
      const el = deepQuery(a.selector);
      if (!el) return { ok: false, error: "no element matched" };
      el.scrollIntoView({ block: "center", inline: "center" });
    } else if (a.to === "top") scrollTo(0, 0);
    else if (a.to === "bottom") scrollTo(0, document.documentElement.scrollHeight);
    else scrollBy(a.dx, a.dy);
    return { ok: true, x: Math.round(scrollX), y: Math.round(scrollY), maxY: document.documentElement.scrollHeight - innerHeight };
  })()`, {}, t.frameId);
  if (!r?.ok) throw new Error(noMatch(t, "scroll"));
  return r;
}

async function cmdPrintToPdf(args) {
  const tabId = await ensureAttached(args.tabId);
  const r = await sendCdp(tabId, "Page.printToPDF", {
    printBackground: args.background !== false, landscape: !!args.landscape,
    ...(args.scale ? { scale: Number(args.scale) } : {}), ...(args.paperWidth ? { paperWidth: Number(args.paperWidth) } : {}), ...(args.paperHeight ? { paperHeight: Number(args.paperHeight) } : {}),
  });
  const pad = r.data.endsWith("==") ? 2 : r.data.endsWith("=") ? 1 : 0;
  return { data: r.data, mimeType: "application/pdf", size: Math.floor((r.data.length * 3) / 4) - pad };
}

// Download a URL with the browser's cookies (so signed-in PDFs work) and
// return it base64-encoded for the client to parse.
async function cmdFetchBytes(args) {
  const url = String(args.url ?? "");
  if (!/^https?:/i.test(url)) throw new Error("fetch_bytes only supports http(s) URLs");
  const maxBytes = Math.max(1, Math.min(60_000_000, Number(args.maxBytes ?? 30_000_000)));
  const res = await fetch(url, { credentials: "include" });
  if (!res.ok) throw new Error(`fetch ${url.slice(0, 100)}: HTTP ${res.status}`);
  const len = Number(res.headers.get("content-length") || 0);
  if (len > maxBytes) throw new Error(`file is ${len} bytes, over the ${maxBytes} byte limit`);
  const buf = new Uint8Array(await res.arrayBuffer());
  if (buf.length > maxBytes) throw new Error(`file is ${buf.length} bytes, over the ${maxBytes} byte limit`);
  let bin = "";
  for (let i = 0; i < buf.length; i += 0x8000) bin += String.fromCharCode(...buf.subarray(i, i + 0x8000));
  return { data: btoa(bin), contentType: res.headers.get("content-type") || "", size: buf.length, status: res.status };
}

async function cmdDiagnose() {
  const perms = await chrome.permissions.getAll().catch(() => ({}));
  return {
    version: chrome.runtime.getManifest().version, extensionId: chrome.runtime.id, browserId: await getIdentity(),
    permissions: perms.permissions || [], hostPermissions: perms.origins || [], config: { ...config },
    attachedTabs: [...sessions].filter(([, v]) => v.attached).map(([k]) => k), openDialogs: dialogs.size,
    wsConnected: ws?.readyState === 1, uptimeMs: Date.now() - START_TIME, eventSeq,
  };
}

// Forget everything held in memory and reload it from session storage: what
// happens when Chrome restarts the service worker (it does so whenever it is
// idle). Debugger attachments survive that, so sessions are dropped too and
// re-attach on the next command. Handy for testing recovery.
async function cmdResetState() {
  clearTimeout(persistTimer);
  await chrome.storage.session?.set({ state: { refs: [...refFrames].map(([t, m]) => [t, [...m]]), dialogs: [...dialogs], rules: [...rules] } });
  const had = { refs: refFrames.size, dialogs: dialogs.size, sessions: sessions.size };
  refFrames.clear(); dialogs.clear(); sessions.clear(); nets.clear(); consoles.clear(); lastUsed.clear(); crashed.clear(); actionStart.clear(); indicatorAt.clear(); rules.clear();
  stateReady = restoreState();
  await stateReady;
  return { had, restored: { refs: refFrames.size, dialogs: dialogs.size } };
}

// ── Network: bodies, HAR, blocking, mocking ──────────────────────

// The body of a captured response, by the `id` shown in network_log. Chrome only
// keeps bodies for a while, and not for redirects or cancelled requests.
async function cmdNetworkBody(args) {
  const tabId = await ensureAttached(args.tabId);
  await ensureNetwork(tabId);
  const maxChars = Math.max(1, Math.min(2_000_000, Number(args.maxChars ?? 100_000)));
  let r;
  try { r = await sendCdp(tabId, "Network.getResponseBody", { requestId: String(args.id) }); }
  catch (e) { throw new Error(`no body available for request ${args.id} (${e.message}); bodies are only kept briefly and not for redirects/cancelled requests`); }
  const body = r.body || "";
  return { body: body.slice(0, maxChars), base64Encoded: !!r.base64Encoded, truncated: body.length > maxChars, size: body.length };
}

// The captured traffic as a HAR 1.2 document (open it in DevTools or any HAR viewer).
async function cmdExportHar(args) {
  const tabId = await ensureAttached(args.tabId);
  const n = await ensureNetwork(tabId);
  const hdr = (o) => Object.entries(o || {}).map(([name, value]) => ({ name, value: String(value) }));
  const entries = n.log.map((r) => ({
    startedDateTime: new Date(r.wall || r.t0).toISOString(), time: r.ms ?? 0,
    request: { method: r.method, url: r.url, httpVersion: "HTTP/1.1", headers: hdr(r.reqHeaders), queryString: [], cookies: [], headersSize: -1, bodySize: -1 },
    response: { status: r.status ?? 0, statusText: r.failed ? String(r.failed) : "", httpVersion: "HTTP/1.1", headers: hdr(r.respHeaders), cookies: [],
                content: { size: r.size ?? 0, mimeType: r.mime || "" }, redirectURL: "", headersSize: -1, bodySize: r.size ?? -1 },
    cache: {}, timings: { send: 0, wait: r.ms ?? 0, receive: 0 }, _resourceType: r.type, ...(r.failed ? { _failed: String(r.failed) } : {}),
  }));
  return { har: { log: { version: "1.2", creator: { name: "hermes-chrome-bridge", version: chrome.runtime.getManifest().version }, pages: [], entries } }, entries: entries.length };
}

const globRe = (g) => new RegExp("^" + g.replace(/[.+?^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*") + "$");
const urlMatches = (pattern, url) => (pattern.includes("*") ? globRe(pattern).test(url) : url.includes(pattern));
const b64 = (str) => { const b = new TextEncoder().encode(str); let bin = ""; for (let i = 0; i < b.length; i += 0x8000) bin += String.fromCharCode(...b.subarray(i, i + 0x8000)); return btoa(bin); };
const ruleSet = (tabId) => { if (!rules.has(tabId)) rules.set(tabId, { mocks: [], blocked: [], seq: 0 }); return rules.get(tabId); };

// Every paused request MUST be answered or the page hangs, so anything unexpected continues it.
function onRequestPaused(tabId, ev) {
  const rs = rules.get(tabId);
  const rule = rs?.mocks.find((m) => (!m.times || m.hits < m.times) && urlMatches(m.pattern, ev.request.url) && (!m.method || m.method === ev.request.method));
  if (!rule) { sendCdp(tabId, "Fetch.continueRequest", { requestId: ev.requestId }).catch(() => {}); return; }
  rule.hits++;
  if (rule.times && rule.hits >= rule.times) rs.mocks = rs.mocks.filter((m) => m !== rule);
  persistState();
  sendCdp(tabId, "Fetch.fulfillRequest", { requestId: ev.requestId, responseCode: rule.status, responseHeaders: rule.headers, body: rule.body })
    .catch(() => sendCdp(tabId, "Fetch.continueRequest", { requestId: ev.requestId }).catch(() => {}));
}

async function cmdMockResponse(args) {
  const tabId = await ensureAttached(args.tabId);
  const pattern = String(args.urlPattern ?? "");
  if (!pattern) throw new Error("urlPattern required (substring, or a glob with *)");
  const status = Math.round(Number(args.status ?? 200));
  if (!(status >= 100 && status <= 599)) throw new Error("status must be 100-599");
  let body = args.body ?? "";
  let contentType = args.contentType;
  if (args.json !== undefined) { body = JSON.stringify(args.json); contentType = contentType || "application/json"; }
  const headers = { "content-type": contentType || "text/plain; charset=utf-8", "access-control-allow-origin": "*", ...(args.headers || {}) };
  const rs = ruleSet(tabId);
  const first = !rs.mocks.length;
  const rule = { id: ++rs.seq, pattern, method: args.method ? String(args.method).toUpperCase() : null, status, body: b64(String(body)), headers: Object.entries(headers).map(([name, value]) => ({ name, value: String(value) })), times: args.times ? Number(args.times) : 0, hits: 0 };
  rs.mocks.push(rule);
  if (first) await sendCdp(tabId, "Fetch.enable", { patterns: [{ urlPattern: "*" }] });
  persistState();
  return { ruleId: rule.id, pattern, status, mocks: rs.mocks.length };
}

async function cmdBlockRequests(args) {
  const tabId = await ensureAttached(args.tabId);
  const urls = [].concat(args.urls ?? []).map(String).filter(Boolean);
  if (!urls.length) throw new Error("urls required (substring/glob patterns, e.g. ['*analytics*', '*.png'])");
  await ensureNetwork(tabId);
  const rs = ruleSet(tabId);
  rs.blocked = [...new Set([...rs.blocked, ...urls])];
  await sendCdp(tabId, "Network.setBlockedURLs", { urls: rs.blocked });
  return { blocked: rs.blocked };
}

async function cmdNetworkRules(args) {
  const tabId = await ensureAttached(args.tabId);
  const rs = rules.get(tabId);
  return { mocks: (rs?.mocks || []).map(({ id, pattern, method, status, times, hits }) => ({ id, pattern, method, status, times, hits })), blocked: rs?.blocked || [] };
}

async function cmdClearNetworkRules(args) {
  const tabId = await ensureAttached(args.tabId);
  const rs = rules.get(tabId);
  const had = { mocks: rs?.mocks.length || 0, blocked: rs?.blocked.length || 0 };
  rules.delete(tabId);
  if (had.mocks) await sendCdp(tabId, "Fetch.disable", {}).catch(() => {});
  if (had.blocked) await sendCdp(tabId, "Network.setBlockedURLs", { urls: [] }).catch(() => {});
  persistState();
  return { cleared: had };
}

// ── Emulation ────────────────────────────────────────────────────

const DEVICES = {
  "iphone-14": { width: 390, height: 844, deviceScaleFactor: 3, mobile: true, touch: true, userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1" },
  "pixel-7": { width: 412, height: 915, deviceScaleFactor: 2.625, mobile: true, touch: true, userAgent: "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36" },
  "ipad": { width: 820, height: 1180, deviceScaleFactor: 2, mobile: true, touch: true, userAgent: "Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1" },
  "desktop-1080p": { width: 1920, height: 1080, deviceScaleFactor: 1, mobile: false },
  "laptop": { width: 1440, height: 900, deviceScaleFactor: 2, mobile: false },
};

// Pretend to be a phone / another place / a slow connection, for this tab. It
// lasts while the debugger stays attached (idle tabs with emulation on are not
// detached); `clear_emulation` undoes everything.
async function cmdEmulate(args) {
  const tabId = await ensureAttached(args.tabId);
  const dev = args.device ? DEVICES[String(args.device).toLowerCase()] : null;
  if (args.device && !dev) throw new Error(`unknown device ${JSON.stringify(args.device)}; presets: ${Object.keys(DEVICES).join(", ")} (or give width/height)`);
  const num = (v, name, lo, hi) => { const n = Number(v); if (!Number.isFinite(n) || n < lo || n > hi) throw new Error(`${name} must be a number between ${lo} and ${hi}`); return n; };
  const applied = { ...(emulated.get(tabId) || {}) };
  const spec = { ...dev, ...Object.fromEntries(["width", "height", "deviceScaleFactor", "mobile", "userAgent", "touch"].filter((k) => args[k] != null).map((k) => [k, args[k]])) };
  if (spec.width != null || spec.height != null) {
    const width = num(spec.width ?? applied.width ?? 1280, "width", 50, 10000), height = num(spec.height ?? applied.height ?? 800, "height", 50, 10000);
    const dpr = num(spec.deviceScaleFactor ?? applied.deviceScaleFactor ?? 1, "deviceScaleFactor", 0.5, 8);
    await sendCdp(tabId, "Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: dpr, mobile: !!(spec.mobile ?? applied.mobile), screenWidth: width, screenHeight: height });
    Object.assign(applied, { width, height, deviceScaleFactor: dpr, mobile: !!(spec.mobile ?? applied.mobile) });
  }
  if (spec.userAgent) { await sendCdp(tabId, "Emulation.setUserAgentOverride", { userAgent: String(spec.userAgent) }); applied.userAgent = String(spec.userAgent); }
  if (spec.touch != null) { await sendCdp(tabId, "Emulation.setTouchEmulationEnabled", { enabled: !!spec.touch, maxTouchPoints: 5 }); applied.touch = !!spec.touch; }
  if (args.geolocation) {
    const g = args.geolocation;
    const geo = { latitude: num(g.latitude, "latitude", -90, 90), longitude: num(g.longitude, "longitude", -180, 180), accuracy: num(g.accuracy ?? 50, "accuracy", 0, 100000) };
    await sendCdp(tabId, "Emulation.setGeolocationOverride", geo);
    applied.geolocation = geo;
  }
  if (args.timezone) { await sendCdp(tabId, "Emulation.setTimezoneOverride", { timezoneId: String(args.timezone) }); applied.timezone = String(args.timezone); }
  if (args.locale) { await sendCdp(tabId, "Emulation.setLocaleOverride", { locale: String(args.locale) }); applied.locale = String(args.locale); }
  if (args.colorScheme || args.reducedMotion) {
    const features = [];
    if (args.colorScheme) features.push({ name: "prefers-color-scheme", value: String(args.colorScheme) });
    if (args.reducedMotion) features.push({ name: "prefers-reduced-motion", value: args.reducedMotion === true ? "reduce" : String(args.reducedMotion) });
    await sendCdp(tabId, "Emulation.setEmulatedMedia", { features });
    Object.assign(applied, { colorScheme: args.colorScheme, reducedMotion: args.reducedMotion });
  }
  if (args.cpuThrottle != null) { await sendCdp(tabId, "Emulation.setCPUThrottlingRate", { rate: num(args.cpuThrottle, "cpuThrottle", 1, 50) }); applied.cpuThrottle = Number(args.cpuThrottle); }
  if (args.offline != null || args.latencyMs != null || args.downloadKbps != null || args.uploadKbps != null) {
    await ensureNetwork(tabId);
    const kbps = (v) => (v == null ? -1 : Math.round((num(v, "kbps", 0, 10_000_000) * 1024) / 8));
    await sendCdp(tabId, "Network.emulateNetworkConditions", { offline: !!args.offline, latency: args.latencyMs == null ? 0 : num(args.latencyMs, "latencyMs", 0, 60000), downloadThroughput: kbps(args.downloadKbps), uploadThroughput: kbps(args.uploadKbps) });
    Object.assign(applied, { offline: !!args.offline, latencyMs: args.latencyMs, downloadKbps: args.downloadKbps, uploadKbps: args.uploadKbps });
  }
  emulated.set(tabId, applied);
  return { emulating: applied };
}

async function cmdClearEmulation(args) {
  const tabId = await ensureAttached(args.tabId);
  const had = emulated.get(tabId) || {};
  const steps = [["Emulation.clearDeviceMetricsOverride", {}], ["Emulation.setUserAgentOverride", { userAgent: "" }], ["Emulation.setTouchEmulationEnabled", { enabled: false }],
    ["Emulation.clearGeolocationOverride", {}], ["Emulation.setTimezoneOverride", { timezoneId: "" }], ["Emulation.setLocaleOverride", { locale: "" }],
    ["Emulation.setEmulatedMedia", { features: [] }], ["Emulation.setCPUThrottlingRate", { rate: 1 }],
    ["Network.emulateNetworkConditions", { offline: false, latency: 0, downloadThroughput: -1, uploadThroughput: -1 }]];
  for (const [m, p] of steps) await sendCdp(tabId, m, p).catch(() => {});
  emulated.delete(tabId);
  return { cleared: Object.keys(had) };
}

async function cmdReloadExtension() {
  // Lets a developer push a new background.js without touching
  // chrome://extensions. The reply goes out first; the worker then restarts
  // and reconnects on its own.
  setTimeout(() => chrome.runtime.reload(), 150);
  return { reloading: true, version: chrome.runtime.getManifest().version };
}

async function cmdListTargets() {
  // Raw debugger targets, including out-of-process iframes (which
  // Page.getFrameTree omits). Useful for diagnosing frame routing.
  const targets = await chrome.debugger.getTargets();
  return { targets: targets.map((t) => ({ id: t.id, type: t.type, tabId: t.tabId ?? null, url: (t.url || "").slice(0, 200), attached: !!t.attached })) };
}

// ── Scripts with memory, and searching what you already have open/visited ──

// run_js: an async function body that runs in the page with a few helpers and a `state`
// object that survives between calls (and across navigations, via the worker's copy).
// The user's code is spliced in as source (not eval'd), so page CSP can't block it.
const jsState = new Map();         // tabId -> JSON of the last `state` object
const JS_STATE_MAX = 1_000_000;

function runJsExpression(code, argsObj, seed, reset) {
  return "(async () => {\n" +
    "const __logs = [];\n" +
    "const __fmt = (v) => { if (typeof v === 'string') return v; try { return JSON.stringify(v); } catch { return String(v); } };\n" +
    "const __log = (...a) => { if (__logs.length < 200) __logs.push(a.map(__fmt).join(' ').slice(0, 2000)); };\n" +
    (reset ? "delete window.__hermesRun;\n" : "") +
    "const __H = (window.__hermesRun ||= { state: " + JSON.stringify(seed) + " });\n" +
    "const state = __H.state, args = " + JSON.stringify(argsObj ?? {}) + ";\n" +
    "const console = { log: __log, info: __log, warn: __log, error: __log, debug: __log }, log = __log;\n" +
    "const $ = (s, r = document) => r.querySelector(s);\n" +
    "const $$ = (s, r = document) => [...r.querySelectorAll(s)];\n" +
    "const sleep = (ms) => new Promise((r) => setTimeout(r, ms));\n" +
    "const text = (s, r = document) => (r.querySelector(s)?.innerText ?? '').trim();\n" +
    "const waitFor = async (f, ms = 5000) => { const end = Date.now() + ms; for (;;) { const v = typeof f === 'string' ? document.querySelector(f) : await f(); if (v) return v; if (Date.now() > end) throw new Error('waitFor timed out after ' + ms + ' ms: ' + (typeof f === 'string' ? f : 'condition')); await sleep(50); } };\n" +
    "const fetchText = async (u, i) => { const r = await fetch(u, { credentials: 'same-origin', ...i }); if (!r.ok) throw new Error('HTTP ' + r.status + ' ' + r.statusText + ' for ' + u); return r.text(); };\n" +
    "const fetchJson = async (u, i) => JSON.parse(await fetchText(u, { ...i, headers: { accept: 'application/json', ...(i && i.headers) } }));\n" +
    "try {\n" +
    "  const __value = await (async () => {\n" + code + "\n  })();\n" +
    "  let value = null; try { value = __value === undefined ? null : JSON.parse(JSON.stringify(__value)); } catch { value = String(__value); }\n" +
    "  let st = null; try { st = JSON.stringify(state); } catch {}\n" +
    "  return { ok: true, value, undef: __value === undefined, logs: __logs, state: st };\n" +
    "} catch (e) {\n" +
    "  return { ok: false, error: String((e && (e.stack || e.message)) || e).slice(0, 4000), logs: __logs };\n" +
    "}\n})()";
}

async function cmdRunJs(args) {
  const code = String(args.code ?? "");
  if (!code.trim()) throw new Error("run_js needs `code`: the body of an async function; `return` a value, e.g. return $$('a').length");
  const tabId = await ensureAttached(args.tabId);
  if (args.reset) jsState.delete(tabId);
  let seed = {};
  try { seed = JSON.parse(jsState.get(tabId) || "{}"); } catch {}
  const r = await evalValue(tabId, runJsExpression(code, args.args, seed, !!args.reset), {
    awaitPromise: true,
    timeout: Math.max(1, Math.min(120_000, Number(args.timeoutMs ?? 30_000))),
  }, args.frameId);
  if (!r) throw new Error("run_js: the page returned nothing (it may have navigated away mid-script)");
  const logs = (r.logs || []).length ? "\nconsole:\n  " + r.logs.join("\n  ") : "";
  if (!r.ok) throw new Error("run_js: " + r.error + logs);
  if (typeof r.state === "string" && r.state.length <= JS_STATE_MAX) jsState.set(tabId, r.state);
  return {
    result: r.value,
    logs: r.logs || [],
    ...(r.undef && !(r.logs || []).length ? { hint: "the script returned nothing — add `return <value>` to get a result back" } : {}),
  };
}

const WEB_TAB = /^(https?|file|data):/i;

// Which of the open tabs is "the one with X in it": title/URL match, optionally page text too.
// Page text is read with chrome.scripting (no debugger banner, tabs aren't touched).
async function cmdSearchTabs(args) {
  const words = String(args.query ?? "").toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length) throw new Error("search_tabs needs a `query`");
  const limit = Math.max(1, Math.min(100, Number(args.limit ?? 20)));
  const tabs = (await chrome.tabs.query({})).filter((t) => t.url && WEB_TAB.test(t.url));
  const hits = [];
  const rest = [];
  for (const t of tabs) {
    const hay = ((t.title || "") + " " + t.url).toLowerCase();
    if (words.every((w) => hay.includes(w))) hits.push({ id: t.id, windowId: t.windowId, title: t.title || "", url: t.url, active: !!t.active, matched: "title/url" });
    else rest.push(t);
  }
  let searched = 0, skipped = 0;
  if (args.content) {
    const queue = rest.slice(0, 80);
    skipped += rest.length - queue.length;
    const worker = async () => {
      for (let t; (t = queue.shift());) {
        if (t.discarded) { skipped++; continue; }
        try {
          const [res] = await chrome.scripting.executeScript({
            target: { tabId: t.id },
            func: (ws) => {
              const text = (document.body && document.body.innerText) || "";
              const low = text.toLowerCase();
              if (!ws.every((w) => low.includes(w))) return null;
              const i = low.indexOf(ws[0]);
              return text.slice(Math.max(0, i - 60), i + 140).replace(/\s+/g, " ").trim();
            },
            args: [words],
          });
          searched++;
          if (res?.result) hits.push({ id: t.id, windowId: t.windowId, title: t.title || "", url: t.url, active: !!t.active, matched: "page text", snippet: res.result });
        } catch { skipped++; }  // chrome:// pages, the Web Store, PDFs, crashed tabs
      }
    };
    await Promise.all([worker(), worker(), worker(), worker()]);
  }
  hits.sort((a, b) => (a.matched === b.matched ? 0 : a.matched === "title/url" ? -1 : 1));
  return { tabs: hits.slice(0, limit), total: hits.length, ...(args.content ? { searchedContent: searched, skipped } : {}) };
}

// History and bookmarks are optional permissions: Chrome only grants them after a click
// in the extension's popup, so enabling them can't silently disable the extension.
async function needPermission(name) {
  if (await chrome.permissions.contains({ permissions: [name] })) return;
  throw new Error(`${name} access is off. One-time setup: click the Hermes Bridge toolbar icon and press "Allow history & bookmarks search".`);
}

async function cmdHistorySearch(args) {
  await needPermission("history");
  const limit = Math.max(1, Math.min(200, Number(args.limit ?? 25)));
  const days = Math.max(0, Number(args.days ?? 30));
  const items = await chrome.history.search({
    text: String(args.query ?? ""),
    maxResults: limit,
    startTime: days ? Date.now() - days * 86_400_000 : 0,
  });
  return {
    items: items.map((h) => ({ title: h.title || "", url: h.url, lastVisit: new Date(h.lastVisitTime).toISOString(), visits: h.visitCount })),
  };
}

async function cmdBookmarkSearch(args) {
  await needPermission("bookmarks");
  const limit = Math.max(1, Math.min(200, Number(args.limit ?? 25)));
  const q = String(args.query ?? "").trim();
  const found = q ? await chrome.bookmarks.search(q) : await chrome.bookmarks.getRecent(limit);
  const items = [];
  for (const b of found.filter((x) => x.url).slice(0, limit)) {
    const parent = b.parentId ? (await chrome.bookmarks.get(b.parentId).catch(() => []))[0] : null;
    items.push({ title: b.title || "", url: b.url, folder: parent?.title || "", added: b.dateAdded ? new Date(b.dateAdded).toISOString() : null });
  }
  return { items };
}

const COMMAND_DISPATCH = {
  list_tabs: cmdListTabs,
  attach: cmdAttach,
  detach: cmdDetach,
  get_url: cmdGetUrl,
  get_text: cmdGetText,
  get_title: cmdGetTitle,
  evaluate: cmdEvaluate,
  navigate: cmdNavigate,
  click: cmdClick,
  type: cmdType,
  click_by_text: cmdClickByText,
  frame_tree: cmdFrameTree,
  click_at_xy: cmdClickAtXy,
  type_at_xy: cmdTypeAtXy,
  query: cmdQuery,
  screenshot: cmdScreenshot,
  wait_for: cmdWaitFor,
  cookies_get: cmdCookiesGet,
  new_tab: cmdNewTab,
  close_tab: cmdCloseTab,
  activate_tab: cmdActivateTab,
  press_key: cmdPressKey,
  scroll: cmdScroll,
  hover: cmdHover,
  reload_extension: cmdReloadExtension,
  list_targets: cmdListTargets,
  handle_dialog: cmdHandleDialog,
  get_dialog: cmdGetDialog,
  configure: cmdConfigure,
  wait_for_url: cmdWaitForUrl,
  wait_for_text: cmdWaitForText,
  wait_for_idle: cmdWaitForIdle,
  network_log: cmdNetworkLog,
  console_log: cmdConsoleLog,
  upload_file: cmdUploadFile,
  select_option: cmdSelectOption,
  drag: cmdDrag,
  snapshot: cmdSnapshot,
  group_tab: cmdGroupTab,
  ungroup_tab: cmdUngroupTab,
  close_group: cmdCloseGroup,
  batch: cmdBatch,
  form_fill: cmdFormFill,
  resize_window: cmdResizeWindow,
  list_downloads: cmdListDownloads,
  wait_for_download: cmdWaitForDownload,
  remove_download: cmdRemoveDownload,
  go_back: cmdGoBack,
  go_forward: cmdGoForward,
  reload: cmdReload,
  get_events: cmdGetEvents,
  print_to_pdf: cmdPrintToPdf,
  fetch_bytes: cmdFetchBytes,
  diagnose: cmdDiagnose,
  reset_state: cmdResetState,
  drop_files: cmdDropFiles,
  choose_file: cmdChooseFile,
  network_body: cmdNetworkBody,
  export_har: cmdExportHar,
  mock_response: cmdMockResponse,
  block_requests: cmdBlockRequests,
  network_rules: cmdNetworkRules,
  clear_network_rules: cmdClearNetworkRules,
  emulate: cmdEmulate,
  clear_emulation: cmdClearEmulation,
  run_js: cmdRunJs,
  search_tabs: cmdSearchTabs,
  history_search: cmdHistorySearch,
  bookmark_search: cmdBookmarkSearch,
};

async function onWsMessage(raw) {
  let msg;
  try { msg = JSON.parse(raw); } catch { return; }
  if (msg.kind === "ping") return; // keepalive
  if (msg.kind === "pong") return;
  if (msg.id == null || !msg.cmd) return;
  await stateReady; // refs/dialogs restored after a worker restart

  const fn = COMMAND_DISPATCH[msg.cmd];
  if (!fn) {
    await reply({ id: msg.id, ok: false, error: `unknown command: ${msg.cmd}` });
    return;
  }
  try {
    const result = await fn(msg.args || {});
    await reply({ id: msg.id, ok: true, result });
  } catch (e) {
    await reply({ id: msg.id, ok: false, error: e?.message || String(e) });
  }
}

// ── Lifecycle ─────────────────────────────────────────────────────

// MV3 service workers get torn down after ~30s of inactivity. The WS
// gets closed with them, and on the next wake-up the module-level
// `ws` is still a closed handle. So we don't just "init once" — we
// run `init()` on every lifecycle event that can wake the worker
// (install, browser startup, popup open, message from any context).
// init() is idempotent; it only creates a new WS if there isn't a
// live one already.
function init() {
  if (ws && ws.readyState <= 1) return; // already CONNECTING or OPEN
  wsReady = new Promise((res, rej) => { wsReadyResolve = res; wsReadyReject = rej; });
  reconnectAttempts = 0;
  connect();
}

chrome.runtime.onInstalled.addListener(init);
chrome.runtime.onStartup.addListener(init);

// The worker can also be woken by neither of those (Chrome just restarts
// it for an event), and a pending reconnect setTimeout dies with it. An
// alarm is the one timer that outlives the worker: it wakes us every 30s
// to make sure the socket is up, so the bridge self-heals if the relay is
// started after Chrome or restarted later.
chrome.alarms.create(ALARM_NAME, { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener((a) => { if (a.name === ALARM_NAME) init(); });
init(); // every worker start, not just install/startup

// Every message from the popup or any other context also wakes the
// worker — init() there too so the popup's `ping_status` returns a
// truthful answer.
chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg?.kind === "ping_status") {
    init();
    sendResponse({ connected: ws?.readyState === 1, tabId: activeTabId() });
    return true;
  }
  if (msg?.kind === "list_tabs") {
    init();
    cmdListTabs().then((tabs) => sendResponse({ tabs })).catch((e) => sendResponse({ error: e.message }));
    return true;
  }
  return false;
});

// Tabs opened by pages (links with target=_blank, window.open) are recorded so
// click results can report them, and joined to the agent's tab group when the
// opener is one we are driving.
chrome.tabs.onCreated.addListener((tab) => {
  pushEvent({ type: "tab_opened", tabId: tab.id, openerTabId: tab.openerTabId ?? null, url: tab.pendingUrl || tab.url || "" });
  if (tab.openerTabId != null && sessions.get(tab.openerTabId)?.attached && config.tabGroup) {
    groupTab(tab.id, config.tabGroup).catch(() => {});
  }
});
chrome.downloads?.onCreated.addListener((d) => pushEvent({ type: "download_started", id: d.id, url: (d.finalUrl || d.url || "").slice(0, 200), filename: d.filename || "" }));
chrome.downloads?.onChanged.addListener((d) => {
  if (d.state?.current === "complete" || d.state?.current === "interrupted") pushEvent({ type: "download_" + d.state.current, id: d.id });
});

// Tabs lifecycle: keep debugger sessions clean.
chrome.tabs.onRemoved.addListener((tabId) => { forgetTab(tabId); });
chrome.tabs.onUpdated.addListener((tabId, info) => {
  if (info.url && sessions.get(tabId)?.attached) pushEvent({ type: "navigated", tabId, url: info.url.slice(0, 200) });
  if (info.discarded) { forgetTab(tabId); pushEvent({ type: "tab_discarded", tabId }); }
  // A navigation invalidates snapshot refs (the elements are gone).
  if (info.status === "loading") refFrames.delete(tabId);
});
// The user closing the "is debugging this browser" infobar, DevTools
// taking over, or a crash detaches us without telling the command layer;
// forget the session so the next command re-attaches instead of failing.
chrome.debugger.onDetach.addListener((source, reason) => {
  if (source.tabId != null) {
    forgetTab(source.tabId);
    log(`debugger detached from tab ${source.tabId}: ${reason}`);
  }
  // (iframe targets we attached to are re-attached on demand by resolveFrame)
});

// ── Debugger events: dialogs, network, console ────────────────────
const cap = (arr) => { if (arr.length > LOG_CAP) arr.splice(0, arr.length - LOG_CAP); };

chrome.debugger.onEvent.addListener((source, method, params) => {
  const tabId = source.tabId;
  if (tabId == null) return;
  if (method === "Page.javascriptDialogOpening") {
    const info = { type: params.type, message: params.message || "", url: params.url, defaultPrompt: params.defaultPrompt || "" };
    pushEvent({ type: "dialog", tabId, dialogType: info.type, message: info.message.slice(0, 200) });
    if (config.dialogPolicy === "manual") { dialogs.set(tabId, info); persistState(); return; }
    const accept = config.dialogPolicy === "accept";
    dialogLog.push({ tabId, ...info, accepted: accept, at: Date.now() });
    cap(dialogLog);
    sendCdp(tabId, "Page.handleJavaScriptDialog", { accept, promptText: info.defaultPrompt }).catch((e) => log("auto dialog handling failed:", e.message));
    return;
  }
  if (method === "Page.javascriptDialogClosed") { dialogs.delete(tabId); persistState(); return; }
  if (method === "Input.dragIntercepted") { dragData.set(tabId, params.data); return; }
  if (method === "Page.fileChooserOpened") { chooserWaiters.get(tabId)?.resolve(params); return; }
  if (method === "Inspector.targetCrashed") {
    crashed.set(tabId, Date.now());
    pushEvent({ type: "tab_crashed", tabId });
    return;
  }

  if (method === "Fetch.requestPaused") { onRequestPaused(tabId, params); return; }

  const n = nets.get(tabId);
  if (n?.on && method.startsWith("Network.")) {
    if (method === "Network.requestWillBeSent") {
      const id = params.requestId;
      n.inflight.set(id, Date.now());
      n.last = Date.now();
      const row = { id, url: params.request.url.slice(0, 300), method: params.request.method, type: params.type || "", status: null, ms: null, failed: null, t0: Date.now(),
        wall: params.wallTime ? Math.round(params.wallTime * 1000) : Date.now(), reqHeaders: params.request.headers || {}, respHeaders: null, mime: null, size: null, bytes: 0 };
      n.byId.set(id, row);
      n.log.push(row);
      cap(n.log);
    } else if (method === "Network.responseReceived") {
      const row = n.byId.get(params.requestId);
      if (row) { row.status = params.response.status; row.respHeaders = params.response.headers || {}; row.mime = params.response.mimeType || null; }
    } else if (method === "Network.dataReceived") {
      const row = n.byId.get(params.requestId);
      if (row) row.bytes += params.dataLength || 0;                       // decoded bytes, counted as they arrive
    } else if (method === "Network.loadingFinished" || method === "Network.loadingFailed") {
      const id = params.requestId;
      n.inflight.delete(id);
      n.last = Date.now();
      const row = n.byId.get(id);
      if (row) {
        row.ms = Date.now() - row.t0;
        // bytes on the wire, or (cached/same-origin responses report 0) the decoded size we counted
        row.size = params.encodedDataLength > 0 ? params.encodedDataLength : row.bytes;
        if (method === "Network.loadingFailed") {
          row.failed = params.errorText || (params.blockedReason === "inspector" ? "net::ERR_BLOCKED_BY_CLIENT" : params.blockedReason ? `blocked: ${params.blockedReason}` : params.canceled ? "canceled" : "failed");
        }
        n.byId.delete(id);
      }
    }
    return;
  }

  const c = consoles.get(tabId);
  if (c) {
    if (method === "Runtime.consoleAPICalled") {
      c.entries.push({ level: params.type === "warning" ? "warning" : params.type, text: (params.args || []).map((a) => a.value !== undefined ? (typeof a.value === "string" ? a.value : JSON.stringify(a.value)) : a.description || a.type).join(" ").slice(0, 500), at: Date.now() });
      cap(c.entries);
    } else if (method === "Runtime.exceptionThrown") {
      const d = params.exceptionDetails || {};
      c.entries.push({ level: "exception", text: (d.exception?.description || d.text || "exception").slice(0, 500), url: d.url, line: d.lineNumber, at: Date.now() });
      cap(c.entries);
    } else if (method === "Log.entryAdded") {
      const e = params.entry || {};
      c.entries.push({ level: e.level === "warning" ? "warning" : e.level, text: (e.text || "").slice(0, 500), url: e.url, source: e.source, at: Date.now() });
      cap(c.entries);
    }
  }
});

// ── Idle sweep + persisted config ─────────────────────────────────
// Tabs we haven't touched for a while get the debugger released, which
// also drops Chrome's "debugging this browser" bar. The next command
// re-attaches transparently. Tabs with capture on or a dialog open stay.
async function sweepIdle() {
  if (!config.idleDetachMs) return;
  const now = Date.now();
  for (const [tabId, sess] of [...sessions]) {
    if (!sess.attached) continue;
    if (now - (lastUsed.get(tabId) ?? 0) < config.idleDetachMs) continue;
    if (dialogs.has(tabId) || nets.get(tabId)?.on || consoles.has(tabId) || rules.has(tabId) || emulated.has(tabId)) continue;
    log(`detaching idle tab ${tabId}`);
    await detach(tabId);
  }
}
chrome.alarms.onAlarm.addListener((a) => { if (a.name === ALARM_NAME) sweepIdle().catch(() => {}); });

function restoreState() {
  return chrome.storage.session?.get("state").then((v) => {
    const st = v?.state;
    if (!st) return;
    for (const [t, m] of st.refs || []) if (!refFrames.has(t)) refFrames.set(t, new Map(m));
    for (const [t, d] of st.dialogs || []) if (!dialogs.has(t)) dialogs.set(t, d);
    for (const [t, r] of st.rules || []) if (!rules.has(t)) rules.set(t, r);   // mocks keep answering paused requests after a restart
  }).catch(() => {}) ?? Promise.resolve();
}
stateReady = restoreState();
configReady = chrome.storage.local.get("config").then((v) => { if (v?.config) Object.assign(config, v.config); }).catch(() => {});
