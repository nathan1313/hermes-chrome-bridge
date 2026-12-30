// Popup-side renderer. Polls the background service worker for status
// and renders the open-tab list. The "connect" UI is implicit: if the
// WS isn't up, the dot stays grey and the status reads disconnected.

const $ = (sel) => document.querySelector(sel);
const dot = $("#dot");
const stateEl = $("#state");
const tabEl = $("#tab");
const tabList = $("#tab-list");

async function refresh() {
  let status;
  try { status = await chrome.runtime.sendMessage({ kind: "ping_status" }); }
  catch { status = { connected: false }; }
  if (status.connected) {
    dot.classList.remove("dot-off");
    dot.classList.add("dot-on");
    stateEl.textContent = "connected — ready for Hermes";
  } else {
    dot.classList.add("dot-off");
    dot.classList.remove("dot-on");
    stateEl.textContent = "disconnected — start the relay server";
  }
  if (status.tabId) {
    tabEl.textContent = `attached to tab ${status.tabId}`;
  } else {
    tabEl.textContent = "no tab attached";
  }

  let tabs;
  try { tabs = (await chrome.runtime.sendMessage({ kind: "list_tabs" })).tabs || []; }
  catch { tabs = []; }
  tabList.innerHTML = "";
  for (const t of tabs.slice(0, 12)) {
    const li = document.createElement("li");
    const title = document.createElement("div");
    title.className = "title";
    title.textContent = t.title || "(untitled)";
    const url = document.createElement("div");
    url.className = "url";
    url.textContent = t.url;
    li.appendChild(title);
    li.appendChild(url);
    tabList.appendChild(li);
  }
}

// History/bookmarks are optional permissions: Chrome only grants them from a click in extension UI.
const PERMS = { permissions: ["history", "bookmarks"] };
async function showPermButton() {
  const has = await chrome.permissions.contains(PERMS).catch(() => true);
  $("#perm").hidden = has;
}
$("#allow").addEventListener("click", async () => {
  await chrome.permissions.request(PERMS).catch(() => false);
  showPermButton();
});
showPermButton();

refresh();
setInterval(refresh, 1500);
