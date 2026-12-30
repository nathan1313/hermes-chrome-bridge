/* @hermes {
  "description": "An npm package: latest version, description, license, dependencies, last publish.",
  "open": "https://registry.npmjs.org/",
  "args": {"name": {"required": true, "description": "package name, e.g. express"}}
} */
const p = await fetchJson(`/${args.name.replace("/", "%2f")}`);
const latest = p["dist-tags"] && p["dist-tags"].latest;
const v = (p.versions && p.versions[latest]) || {};
return {
  name: p.name, latest, description: p.description, license: v.license || p.license, homepage: p.homepage,
  dependencies: v.dependencies || {}, publishedAt: p.time && p.time[latest], versions: Object.keys(p.versions || {}).length,
};
