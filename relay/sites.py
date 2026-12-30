"""Site adapters: one small JavaScript file per command, run inside a tab of the site.

    hermes-bridge site list
    hermes-bridge site run hackernews/top n=5
    hermes-bridge site run github/repo repo=microsoft/playwright-mcp

An adapter is `<site>/<command>.js` with a header comment and an async function body (like `run_js`):

    /* @hermes {"description": "...", "open": "https://example.com/",
                 "args": {"q": {"required": true, "description": "..."}, "n": {"default": 10}}} */
    const r = await fetchJson(`/api/search?q=${encodeURIComponent(args.q)}`);
    return r.items;

`open` is the page the code needs to run on (so same-origin fetches carry your login): an existing tab
of that site is reused, otherwise one is opened in the background and closed afterwards. An adapter without
`open` works on the tab you pass. Yours live in ~/.hermes/sites (override: $HERMES_BRIDGE_SITES) and win
over the bundled ones in relay/sites.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

BUNDLED = Path(__file__).resolve().parent / "sites"
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}/[a-z0-9][a-z0-9_-]{0,40}$")


class SiteError(RuntimeError):
    pass


def user_dir() -> Path:
    return Path(os.environ.get("HERMES_BRIDGE_SITES") or "~/.hermes/sites").expanduser()


def parse(source: str) -> tuple:
    """(meta, code) from an adapter file. The `/* @hermes {json} */` header is required."""
    m = re.match(r"\s*/\*\s*@hermes\s*", source)
    if not m:
        raise SiteError("missing the `/* @hermes {...} */` header comment")
    try:
        meta, end = json.JSONDecoder().raw_decode(source, m.end())
    except ValueError as e:
        raise SiteError(f"the @hermes header is not valid JSON ({e})") from e
    rest = source[end:].lstrip()
    if not rest.startswith("*/"):
        raise SiteError("the @hermes header must end with `*/`")
    if not isinstance(meta, dict):
        raise SiteError("the @hermes header must be a JSON object")
    return meta, rest[2:].lstrip("\n")


def _check_name(name: str) -> str:
    name = (name or "").strip().lower()
    if not _NAME_RE.match(name):
        raise SiteError(f"bad adapter name {name!r}: use <site>/<command> with letters, digits, '-' and '_' (e.g. github/repo)")
    return name


def _files() -> dict:
    """name -> (path, 'yours'|'bundled'); yours win."""
    found: dict = {}
    for root, origin in ((BUNDLED, "bundled"), (user_dir(), "yours")):
        if not root.is_dir():
            continue
        for p in sorted(root.glob("*/*.js")):
            name = f"{p.parent.name}/{p.stem}".lower()
            if _NAME_RE.match(name):
                found[name] = (p, origin)
    return found


def list_sites() -> list:
    out = []
    for name, (path, origin) in sorted(_files().items()):
        try:
            meta, _ = parse(path.read_text())
        except (OSError, SiteError) as e:
            out.append({"name": name, "origin": origin, "description": f"(broken: {e})", "args": {}, "open": None})
            continue
        out.append({"name": name, "origin": origin, "description": meta.get("description", ""), "args": meta.get("args", {}), "open": meta.get("open")})
    return out


def load(name: str) -> dict:
    name = _check_name(name)
    files = _files()
    if name not in files:
        raise SiteError(f"no adapter named {name!r}; available: {', '.join(sorted(files)) or 'none'}")
    path, origin = files[name]
    meta, code = parse(path.read_text())
    return {"name": name, "origin": origin, "path": str(path), "meta": meta, "code": code}


def save(name: str, code: str, description: str = "", open_url: Optional[str] = None, args: Optional[dict] = None) -> str:
    """Write ~/.hermes/sites/<site>/<command>.js. `code` is the function body (no header)."""
    name = _check_name(name)
    if not (code or "").strip():
        raise SiteError("an adapter needs code")
    meta: dict = {"description": description or ""}
    if open_url:
        if not re.match(r"^https?://", open_url):
            raise SiteError("`open` must be an http(s) URL")
        meta["open"] = open_url
    meta["args"] = args or {}
    path = user_dir() / (name + ".js")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("/* @hermes " + json.dumps(meta, indent=1) + " */\n" + code.rstrip() + "\n")
    parse(path.read_text())  # round-trip check
    return str(path)


def delete(name: str) -> bool:
    path = user_dir() / (_check_name(name) + ".js")
    if path.exists():
        path.unlink()
        return True
    return False


def _coerce(key: str, value: Any, spec: dict) -> Any:
    """Command-line style values arrive as strings; give them the type of the declared default."""
    dflt = spec.get("default")
    if isinstance(value, str) and not isinstance(dflt, str):
        try:
            if isinstance(dflt, bool):
                return value.lower() in ("1", "true", "yes", "y", "on")
            if isinstance(dflt, int):
                return int(value)
            if isinstance(dflt, float):
                return float(value)
        except ValueError as e:
            raise SiteError(f"argument {key}: expected a number, got {value!r}") from e
    return value


def resolve_args(meta: dict, given: Optional[dict]) -> dict:
    declared = meta.get("args") or {}
    given = dict(given or {})
    unknown = set(given) - set(declared)
    if unknown:
        raise SiteError(f"unknown argument(s): {', '.join(sorted(unknown))}; this adapter takes: {', '.join(declared) or 'none'}")
    out = {}
    for key, spec in declared.items():
        spec = spec if isinstance(spec, dict) else {}
        if key in given:
            out[key] = _coerce(key, given[key], spec)
        elif "default" in spec:
            out[key] = spec["default"]
        else:
            raise SiteError(f"missing required argument {key!r}" + (f" ({spec['description']})" if spec.get("description") else ""))
    return out


def _origin(url: str) -> str:
    u = urlsplit(url)
    return f"{u.scheme}://{u.netloc}".lower()


def run(bridge, name: str, args: Optional[dict] = None, tab_id: Optional[int] = None, keep_tab: bool = False, timeout_ms: int = 30_000) -> dict:
    """Run an adapter. Returns {"result", "logs", "tabId", "openedTab"}."""
    site = load(name)
    meta = site["meta"]
    values = resolve_args(meta, args)
    opened = False
    if tab_id is None:
        target = meta.get("open")
        if not target:
            raise SiteError(f"{site['name']} works on a page you already have open: pass tab_id")
        want = _origin(target)
        tab_id = next((t["id"] for t in bridge.list_tabs() if _origin(t["url"]) == want), None)
        if tab_id is None:
            tab_id = bridge.new_tab(target, active=False)["tabId"]
            opened = True
    try:
        r = bridge.run_js(site["code"], tab_id, args=values, timeout_ms=timeout_ms)
    finally:
        if opened and not keep_tab:
            try:
                bridge.close_tab(tab_id)
            except Exception:
                pass
    return {"result": r.get("result"), "logs": r.get("logs", []), "tabId": tab_id, "openedTab": opened and keep_tab}


# ── CLI ──────────────────────────────────────────────────────────

USAGE = """usage: hermes-bridge site <list|run|show|delete> ...

  list                          adapters you can run
  show <site/command>           its description, arguments and code
  run <site/command> [key=value ...] [--tab ID] [--keep-tab]
  delete <site/command>         remove one of yours
"""


def main(argv: list) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    cmd, rest = argv[0], argv[1:]
    try:
        if cmd == "list":
            for s in list_sites():
                needs = ", ".join(k + ("" if (isinstance(v, dict) and "default" in v) else "*") for k, v in s["args"].items())
                print(f'{s["name"]:<22} {s["description"]}' + (f"  [{needs}]" if needs else "") + (" (yours)" if s["origin"] == "yours" else ""))
            return 0
        if cmd == "show":
            s = load(rest[0])
            print(json.dumps(s["meta"], indent=1) + "\n" + s["code"])
            return 0
        if cmd == "delete":
            print("deleted" if delete(rest[0]) else "no such adapter of yours (bundled ones can't be deleted)")
            return 0
        if cmd == "run":
            from relay.client import Bridge
            name, tab, keep, given = rest[0], None, False, {}
            it = iter(rest[1:])
            for a in it:
                if a == "--tab":
                    tab = int(next(it))
                elif a == "--keep-tab":
                    keep = True
                elif "=" in a:
                    k, v = a.split("=", 1)
                    given[k] = v
                else:
                    raise SiteError(f"don't understand {a!r}; arguments are key=value")
            b = Bridge()
            try:
                out = run(b, name, given, tab_id=tab, keep_tab=keep)
            finally:
                b.close()
            for line in out["logs"]:
                print("console:", line, file=sys.stderr)
            print(json.dumps(out["result"], indent=2, ensure_ascii=False))
            return 0
    except IndexError:
        print(USAGE, file=sys.stderr)
        return 2
    except Exception as e:  # SiteError, BridgeError
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"unknown site command {cmd!r}\n\n{USAGE}", file=sys.stderr)
    return 2
