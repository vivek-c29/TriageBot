"""Rebuild the Chroma duplicate index from every issue in Jira.

Run from the project folder: python scripts/rebuild_index.py
Run it again whenever issues were created or changed directly in Jira (the bot indexes its own tickets).
"""

import logging
import sys
from pathlib import Path

# This file lives in scripts/, but the triagebot package lives in the project folder one level up.
# Python only looks for imports next to the script being run, so add the project folder too.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from triagebot.services import search_index  # imported after the sys.path line on purpose


def main():
    """Rebuild the index from Jira and print how many issues it now holds."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs every request at INFO; too noisy
    print(f"indexed {search_index.sync_from_jira()} issues")


if __name__ == "__main__":
    main()
