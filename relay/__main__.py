"""`python3 -m relay <relay|mcp|doctor> [args]` (also installed as `hermes-bridge`)."""
from __future__ import annotations

import sys

USAGE = """usage: hermes-bridge <command> [args]

commands:
  relay    run the local relay (add --help for options: --port, --extension-id, --init-token, ...)
  mcp      run the MCP server on stdio (for Claude Code / Claude Desktop)
  doctor   diagnose the install: relay, extension, versions, permissions, round trip
  site     run site adapters (hackernews/top, github/repo, ... or your own): `site list`
  secure   one step: require an agent token + pin your extension's ID (restarts a launchd relay)
"""


def main(argv: list | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "relay":
        from relay import server
        sys.argv = ["hermes-bridge relay", *rest]
        server.cli()
        return 0
    if cmd == "mcp":
        from relay import mcp_server
        mcp_server.main()
        return 0
    if cmd == "doctor":
        from relay import doctor
        return doctor.main(rest)
    if cmd == "site":
        from relay import sites
        return sites.main(rest)
    if cmd == "secure":
        from relay import secure
        return secure.main(rest)
    print(f"unknown command {cmd!r}\n\n{USAGE}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
