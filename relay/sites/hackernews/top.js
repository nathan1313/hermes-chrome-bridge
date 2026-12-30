/* @hermes {
  "description": "Top Hacker News stories (title, url, score, author, comments).",
  "open": "https://hacker-news.firebaseio.com/v0/maxitem.json",
  "args": {"n": {"default": 10, "description": "how many stories (max 50)"}}
} */
const n = Math.max(1, Math.min(50, args.n));
const ids = (await fetchJson("/v0/topstories.json")).slice(0, n);
const items = await Promise.all(ids.map((id) => fetchJson(`/v0/item/${id}.json`)));
return items.filter(Boolean).map((s) => ({
  title: s.title, url: s.url || `https://news.ycombinator.com/item?id=${s.id}`, score: s.score, by: s.by,
  comments: s.descendants || 0, discussion: `https://news.ycombinator.com/item?id=${s.id}`,
}));
