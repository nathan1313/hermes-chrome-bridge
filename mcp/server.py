#!/usr/bin/env python3
"""Entry point kept at this path so `claude mcp add ... -- python3 .../mcp/server.py` keeps working.
The implementation lives in relay/mcp_server.py (so it is importable when pip-installed)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from relay.mcp_server import main  # noqa: E402

if __name__ == "__main__":
    main()
