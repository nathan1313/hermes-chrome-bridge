/* @hermes {
  "description": "Every link on the current page (text + absolute URL), optionally filtered. Runs on the tab you pass.",
  "args": {"match": {"default": "", "description": "keep links whose text or URL contains this"}, "n": {"default": 200, "description": "max links"}}
} */
const m = args.match.toLowerCase();
const seen = new Set();
const out = [];
for (const a of $$("a[href]")) {
  const href = a.href, label = (a.innerText || a.getAttribute("aria-label") || a.title || "").trim().replace(/\s+/g, " ");
  if (!href || href.startsWith("javascript:") || seen.has(href + label)) continue;
  if (m && !(label + " " + href).toLowerCase().includes(m)) continue;
  seen.add(href + label);
  out.push({ text: label.slice(0, 120), href });
  if (out.length >= args.n) break;
}
return out;
