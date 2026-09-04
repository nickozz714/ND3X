#!/usr/bin/env python3
"""
scripts/export_system_cognition.py

Export the built-in System Cognition data (memories, beliefs, curiosity jobs)
to JSON before the tables are dropped.

System Cognition was removed from ND3X — long-term memory now lives OUTSIDE the
app, behind hooks (see docs/HOOKS.md). This script exists so the knowledge that
accumulated in the embedded store is not lost: run it once against the live
database, keep the JSON, and feed it into whatever backend you hang on the
UserPromptSubmit hook (HiveMind/Nectar, a vector store, …).

Deliberately raw SQL and stdlib only: it must keep working after the SQLAlchemy
models are gone, and against a database whose app code no longer knows the
tables exist.

USAGE
    # SQLite (default dev path)
    python scripts/export_system_cognition.py --sqlite db/nd3x.dev.db -o cognition-export.json

    # Any SQLAlchemy URL (MySQL in production)
    python scripts/export_system_cognition.py --url mysql+pymysql://user:pw@host/nd3x -o out.json

    # Inside the running container
    docker exec nd3x-api-interface python /app/scripts/export_system_cognition.py \
        --url "$DB_URL" -o /data/cognition-export.json

Embeddings are skipped by default (they are large, model-specific and worthless
in another system); pass --with-embeddings if you really want them.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List

TABLES = ("system_memories", "system_beliefs", "system_curiosity_jobs")
EMBEDDING_COLUMNS = ("embedding", "embedding_model", "embedding_hash", "embedding_updated_at")


def _rows_sqlite(path: str, table: str) -> List[Dict[str, Any]]:
    import sqlite3
    conn = sqlite3.connect(path)
    try:
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.execute(f"SELECT * FROM {table}")  # noqa: S608 — fixed allowlist above
        except sqlite3.OperationalError:
            return []          # table already dropped / never existed
        return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def _rows_url(url: str, table: str) -> List[Dict[str, Any]]:
    from sqlalchemy import create_engine, text
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            try:
                res = conn.execute(text(f"SELECT * FROM {table}"))  # noqa: S608
            except Exception:  # noqa: BLE001 — missing table is not an error here
                return []
            return [dict(r._mapping) for r in res]
    finally:
        engine.dispose()


def _clean(row: Dict[str, Any], with_embeddings: bool) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in row.items():
        if not with_embeddings and k in EMBEDDING_COLUMNS:
            continue
        # JSON columns come back as text on SQLite; re-parse so the export is
        # real JSON rather than strings-containing-JSON.
        if isinstance(v, str) and v[:1] in ("{", "["):
            try:
                v = json.loads(v)
            except Exception:  # noqa: BLE001
                pass
        if isinstance(v, (bytes, bytearray)):
            v = v.decode("utf-8", errors="replace")
        if isinstance(v, datetime):
            v = v.isoformat()
        out[k] = v
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--sqlite", help="path to the SQLite database file")
    src.add_argument("--url", help="SQLAlchemy database URL")
    ap.add_argument("-o", "--out", default="cognition-export.json", help="output file")
    ap.add_argument("--with-embeddings", action="store_true",
                    help="include embedding vectors (large, rarely useful elsewhere)")
    args = ap.parse_args()

    export: Dict[str, Any] = {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "source": args.sqlite or args.url,
        "note": ("ND3X System Cognition export. The feature was removed; long-term "
                 "memory now lives behind hooks (docs/HOOKS.md)."),
        "tables": {},
    }

    total = 0
    for table in TABLES:
        rows = _rows_sqlite(args.sqlite, table) if args.sqlite else _rows_url(args.url, table)
        cleaned = [_clean(r, args.with_embeddings) for r in rows]
        export["tables"][table] = cleaned
        total += len(cleaned)
        print(f"  {table:<26} {len(cleaned):>6} rijen", file=sys.stderr)

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(export, f, ensure_ascii=False, indent=2)

    print(f"\n{total} rijen geëxporteerd naar {args.out}", file=sys.stderr)
    if total == 0:
        print("Let op: niets gevonden — waren de tabellen al verwijderd?", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
