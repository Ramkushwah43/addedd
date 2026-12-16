"""Run a small M2 walkthrough against a temporary SQLite database."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

# Make the documented src/ layout available when this file is run directly from
# a fresh checkout, before an editable install has been performed.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from assistant.data import ConflictError, Database, Repository


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="assistant-m2-") as temporary:
        repository = Repository(Database(Path(temporary) / "assistant.sqlite3"))
        note = repository.create("note", {"title": "Beacon baseline", "body": "Compare baseline and candidate models."})
        repository.update("note", note["id"], {"body": "Compare the baseline with candidate models."}, expected_version=1)
        try:
            repository.update("note", note["id"], {"body": "stale writer"}, expected_version=1)
        except ConflictError:
            print("stale concurrent update: rejected")
        print("search:", json.dumps(repository.search("baseline"), ensure_ascii=False))
        restored = repository.restore("note", note["id"], version=1, expected_version=2)
        print("restored version:", restored["version"], restored["data"]["body"])


if __name__ == "__main__":
    main()
