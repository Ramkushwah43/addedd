"""Import the M2 seed folders into a local database without editing source files."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Support direct execution from a source checkout as well as an editable install.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from assistant.data import Database, Repository
from assistant.data.seed import import_seed_directory


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seed_root", type=Path, help="folder containing notes/, tasks/, calendar/, conversations/")
    parser.add_argument("--database", type=Path, required=True, help="destination SQLite file")
    args = parser.parse_args()
    try:
        report = import_seed_directory(Repository(Database(args.database)), args.seed_root)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
