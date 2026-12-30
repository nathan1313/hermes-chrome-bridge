/* @hermes {
  "description": "A GitHub repository's vitals: stars, forks, open issues, language, license, last push, topics.",
  "open": "https://github.com/",
  "args": {"repo": {"required": true, "description": "owner/name, e.g. microsoft/playwright-mcp"}}
} */
if (!/^[\w.-]+\/[\w.-]+$/.test(args.repo)) throw new Error("repo must look like owner/name");
const r = await fetchJson(`https://api.github.com/repos/${args.repo}`);
return {
  repo: r.full_name, description: r.description, stars: r.stargazers_count, forks: r.forks_count, openIssues: r.open_issues_count,
  language: r.language, license: r.license && r.license.spdx_id, pushedAt: r.pushed_at, archived: r.archived,
  topics: r.topics, homepage: r.homepage, url: r.html_url,
};
