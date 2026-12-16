"""Index supported text documents from a supplied seed folder into the M6 knowledge base."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from assistant.data import Database
from assistant.services.knowledge import KnowledgeBase, KnowledgeError


BUCKETS = {"documents", "knowledge", "knowledge_base", "memory", "notes", "mail", "meetings", "chats"}
SUPPORTED = {".txt", ".md", ".csv", ".json", ".jsonl"}


def import_seed(seed_root: Path, database_path: Path) -> dict[str, Any]:
    root = seed_root.expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError("seed root must be a directory")
    database = Database(database_path)
    database.migrate()
    knowledge = KnowledgeBase(database)
    report: dict[str, Any] = {"indexed": 0, "unchanged": 0, "unsupported": [], "errors": []}
    for bucket in sorted(BUCKETS):
        folder = root / bucket
        if not folder.exists():
            continue
        if folder.is_symlink() or not folder.is_dir():
            report["errors"].append({"path": bucket, "error": "seed bucket must be a real directory"})
            continue
        for candidate in sorted(folder.rglob("*")):
            relative = candidate.relative_to(root).as_posix()
            if candidate.is_symlink():
                report["errors"].append({"path": relative, "error": "symbolic links are not followed"})
                continue
            if not candidate.is_file():
                continue
            if candidate.suffix.lower() not in SUPPORTED:
                report["unsupported"].append(relative)
                continue
            try:
                resolved = candidate.resolve(strict=True)
                resolved.relative_to(root)
                record = knowledge.ingest_file(resolved, source=relative)
                report["unchanged" if record["unchanged"] else "indexed"] += 1
            except (OSError, UnicodeError, ValueError) as exc:
                report["errors"].append({"path": relative, "error": str(exc)[:300]})
    report["stats"] = knowledge.stats()
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seed_root", type=Path, help="folder containing documents/, notes/, memory/, mail/, meetings/, or chats/")
    parser.add_argument("--database", type=Path, required=True, help="destination SQLite database")
    args = parser.parse_args()
    try:
        report = import_seed(args.seed_root, args.database)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
