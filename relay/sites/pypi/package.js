/* @hermes {
  "description": "A PyPI package: latest version, summary, license, Python requirement, dependencies.",
  "open": "https://pypi.org/",
  "args": {"name": {"required": true, "description": "package name, e.g. requests"}}
} */
const p = await fetchJson(`/pypi/${encodeURIComponent(args.name)}/json`);
const i = p.info;
return { name: i.name, latest: i.version, summary: i.summary, license: i.license, requiresPython: i.requires_python, requires: i.requires_dist, homepage: i.home_page || (i.project_urls && Object.values(i.project_urls)[0]), releases: Object.keys(p.releases || {}).length };
