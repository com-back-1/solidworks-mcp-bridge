"""Launcher entry point for solidworks-mcp stdio server."""

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from solidworks_mcp.server import main  # noqa: E402

if __name__ == "__main__":
    main()
