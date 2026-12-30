/* @hermes {
  "description": "Page metadata: title, description, canonical URL, Open Graph / Twitter tags, JSON-LD. Runs on the tab you pass.",
  "args": {}
} */
const meta = {};
for (const m of $$("meta[name], meta[property]")) {
  const k = m.getAttribute("name") || m.getAttribute("property");
  if (/^(description|keywords|author|robots|og:|twitter:|article:)/i.test(k)) meta[k] = m.content;
}
const ld = [];
for (const s of $$('script[type="application/ld+json"]')) { try { ld.push(JSON.parse(s.textContent)); } catch {} }
return { title: document.title, url: location.href, canonical: ($('link[rel="canonical"]') || {}).href || null, lang: document.documentElement.lang || null, meta, jsonLd: ld.slice(0, 5) };
