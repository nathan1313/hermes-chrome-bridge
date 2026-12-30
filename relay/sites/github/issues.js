/* @hermes {
  "description": "Issues (and pull requests) of a GitHub repository.",
  "open": "https://github.com/",
  "args": {
    "repo": {"required": true, "description": "owner/name"},
    "state": {"default": "open", "description": "open, closed or all"},
    "n": {"default": 15, "description": "how many (max 50)"}
  }
} */
if (!/^[\w.-]+\/[\w.-]+$/.test(args.repo)) throw new Error("repo must look like owner/name");
const n = Math.max(1, Math.min(50, args.n));
const list = await fetchJson(`https://api.github.com/repos/${args.repo}/issues?state=${encodeURIComponent(args.state)}&per_page=${n}`);
return list.map((i) => ({ number: i.number, title: i.title, state: i.state, pullRequest: !!i.pull_request, by: i.user && i.user.login, comments: i.comments, labels: i.labels.map((l) => l.name), updated: i.updated_at, url: i.html_url }));
