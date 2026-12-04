#!/usr/bin/env python3
"""Report session record counts and filter a Dexie database export."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def load_database(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as file:
        return json.load(file)


def get_tables(database: dict[str, Any]) -> list[dict[str, Any]]:
    return database["data"]["data"]


def count_sessions(tables: list[dict[str, Any]]) -> tuple[list[str], dict[int, dict[str, int]]]:
    table_names = [table["tableName"] for table in tables]
    counts_by_session: dict[int, dict[str, int]] = {}

    for table in tables:
        counts = Counter(row["sessionId"] for row in table["rows"])
        for session_id, count in counts.items():
            counts_by_session.setdefault(session_id, {})[table["tableName"]] = count

    return table_names, counts_by_session


def print_report(table_names: list[str], counts_by_session: dict[int, dict[str, int]]) -> None:
    columns = ["sessionId", "sessionStart", *table_names, "total"]
    print("\t".join(columns))

    for session_id in sorted(counts_by_session):
        counts = [counts_by_session[session_id].get(table_name, 0) for table_name in table_names]
        total = sum(counts)
        start = datetime.fromtimestamp(session_id / 1000, timezone.utc)
        values = [
            str(session_id),
            start.isoformat(timespec="milliseconds"),
            *(str(count) for count in counts),
            str(total),
        ]
        print("\t".join(values))


def filter_database(
    database: dict[str, Any],
    counts_by_session: dict[int, dict[str, int]],
    minimum_total: int,
) -> tuple[dict[str, Any], set[int]]:
    kept_session_ids = {
        session_id
        for session_id, counts in counts_by_session.items()
        if sum(counts.values()) >= minimum_total
    }

    for table in get_tables(database):
        table["rows"] = [row for row in table["rows"] if row["sessionId"] in kept_session_ids]
        for metadata in database["data"]["tables"]:
            if metadata["name"] == table["tableName"]:
                metadata["rowCount"] = len(table["rows"])
                break

    return database, kept_session_ids


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Dexie database export to read")
    parser.add_argument("output", type=Path, help="Path for the filtered export")
    parser.add_argument(
        "--minimum-total",
        type=int,
        default=100,
        help="Keep sessions whose total row count is at least this value (default: 100)",
    )
    args = parser.parse_args()

    database = load_database(args.input)
    table_names, counts_by_session = count_sessions(get_tables(database))
    print_report(table_names, counts_by_session)
    filtered_database, kept_session_ids = filter_database(
        database, counts_by_session, args.minimum_total
    )

    with args.output.open("w", encoding="utf-8") as file:
        json.dump(filtered_database, file, separators=(",", ":"))
        file.write("\n")

    print(
        f"Kept {len(kept_session_ids)} of {len(counts_by_session)} sessions "
        f"with minimum total {args.minimum_total}; wrote {args.output}"
    )


if __name__ == "__main__":
    main()