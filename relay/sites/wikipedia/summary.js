/* @hermes {
  "description": "The summary paragraph of a Wikipedia article.",
  "open": "https://en.wikipedia.org/",
  "args": {"title": {"required": true, "description": "article title, e.g. Alan Turing"}}
} */
const r = await fetchJson(`/api/rest_v1/page/summary/${encodeURIComponent(args.title.replace(/ /g, "_"))}`);
return { title: r.title, description: r.description, extract: r.extract, url: r.content_urls && r.content_urls.desktop && r.content_urls.desktop.page };
