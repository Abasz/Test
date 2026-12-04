"""
ESPRowingMonitor – Dexie JSON Database Navigator
=================================================
Streams a Dexie export into a local SQLite cache, then provides a Tkinter GUI
for browsing every table, deleting whole sessions or orphaned rows, toggling
the uploaded state of sessions, and exporting the result as a new Dexie file.

Each row's original JSON is stored verbatim next to a few extracted columns,
so the export reproduces every field (including `$types`) that was not edited.

Requirements (pip install once):
    pip install ijson

Usage:
    python db_navigator.py [path/to/database.json]

Python >= 3.9  |  Windows / Linux / macOS
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import sqlite3
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable, Iterable

try:
    import ijson  # type: ignore

    HAS_IJSON = True
except ImportError:
    HAS_IJSON = False

# ---------------------------------------------------------------------------
# Table model
# ---------------------------------------------------------------------------

SESSION_DATA = "sessionData"
SESSION_UPLOADS = "sessionUploads"
CONNECTED_DEVICE = "connectedDevice"


def _field(name: str) -> Callable[[dict], Any]:
    return lambda row: row.get(name)


def _length(name: str) -> Callable[[dict], Any]:
    return lambda row: len(row[name]) if isinstance(row.get(name), list) else None


def _heart_rate(row: dict) -> Any:
    heart_rate = row.get("heartRate")
    return heart_rate.get("heartRate") if isinstance(heart_rate, dict) else None


# Display / query columns extracted per table; the full row always lives in `raw`.
TABLE_COLUMNS: dict[str, list[tuple[str, Callable[[dict], Any]]]] = {
    SESSION_DATA: [
        ("sessionId", _field("sessionId")),
        ("timeStamp", _field("timeStamp")),
        ("elapsedTime", _field("elapsedTime")),
        ("distance", _field("distance")),
        ("strokeCount", _field("strokeCount")),
        ("strokeRate", _field("strokeRate")),
        ("speed", _field("speed")),
        ("avgStrokePower", _field("avgStrokePower")),
        ("dragFactor", _field("dragFactor")),
        ("distPerStroke", _field("distPerStroke")),
        ("driveDuration", _field("driveDuration")),
        ("recoveryDuration", _field("recoveryDuration")),
        ("heartRate", _heart_rate),
    ],
    "deltaTimes": [
        ("sessionId", _field("sessionId")),
        ("timeStamp", _field("timeStamp")),
        ("deltaTimeCount", _length("deltaTimes")),
    ],
    "handleForces": [
        ("sessionId", _field("sessionId")),
        ("timeStamp", _field("timeStamp")),
        ("strokeId", _field("strokeId")),
        ("driveLength", _field("driveLength")),
        ("forceSampleCount", _length("handleForces")),
    ],
    CONNECTED_DEVICE: [
        ("sessionId", _field("sessionId")),
        ("deviceName", _field("deviceName")),
    ],
    "laps": [
        ("sessionId", _field("sessionId")),
        ("timeStamp", _field("timeStamp")),
        ("strokeIndex", _field("strokeIndex")),
        ("type", _field("type")),
        ("isPause", _field("isPause")),
    ],
    SESSION_UPLOADS: [
        ("sessionId", _field("sessionId")),
        ("uploadedAt", _field("uploadedAt")),
    ],
}

GENERIC_COLUMNS = [("sessionId", _field("sessionId")), ("timeStamp", _field("timeStamp"))]


def columns_for(table_name: str) -> list[tuple[str, Callable[[dict], Any]]]:
    return TABLE_COLUMNS.get(table_name, GENERIC_COLUMNS)


def quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _bindable(value: Any) -> Any:
    return value if isinstance(value, (int, float, str)) else None


def dump_row(row: dict) -> str:
    return json.dumps(row, separators=(",", ":"), ensure_ascii=False)


# ---------------------------------------------------------------------------
# SQLite cache
# ---------------------------------------------------------------------------

META_DDL = """
CREATE TABLE IF NOT EXISTS _meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS _tables (position INTEGER PRIMARY KEY, name TEXT UNIQUE, inbound TEXT);
CREATE TABLE IF NOT EXISTS _changes (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, description TEXT);
"""


def connect(path: str) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA cache_size=-65536")
    connection.executescript(META_DDL)
    connection.commit()
    return connection


def get_meta(connection: sqlite3.Connection, key: str) -> str | None:
    row = connection.execute("SELECT value FROM _meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute("INSERT OR REPLACE INTO _meta(key, value) VALUES(?, ?)", (key, value))


def table_names(connection: sqlite3.Connection) -> list[str]:
    return [row[0] for row in connection.execute("SELECT name FROM _tables ORDER BY position")]


def source_signature(json_path: str) -> str:
    stat = os.stat(json_path)
    return f"{os.path.abspath(json_path)}|{stat.st_size}|{int(stat.st_mtime)}"


def cache_state(connection: sqlite3.Connection, json_path: str) -> str:
    """Return 'fresh', 'edited' (fresh with unexported changes) or 'stale'."""
    if get_meta(connection, "imported") != "1" or get_meta(connection, "source") != source_signature(json_path):
        return "stale"
    return "edited" if pending_change_count(connection) else "fresh"


def pending_change_count(connection: sqlite3.Connection) -> int:
    exported = int(get_meta(connection, "exported_change_id") or 0)
    return connection.execute("SELECT count(*) FROM _changes WHERE id > ?", (exported,)).fetchone()[0]


def reset_cache(connection: sqlite3.Connection) -> None:
    stale_tables = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT IN ('_meta', '_tables', '_changes') "
        "AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    for (name,) in stale_tables:
        connection.execute(f"DROP TABLE IF EXISTS {quote(name)}")
    connection.executescript("DELETE FROM _meta; DELETE FROM _tables; DELETE FROM _changes;")
    connection.commit()


def create_table(connection: sqlite3.Connection, table_name: str, inbound: Any) -> None:
    column_definitions = "".join(f", {quote(name)}" for name, _ in columns_for(table_name))
    connection.execute(
        f"CREATE TABLE {quote(table_name)} (row_order INTEGER PRIMARY KEY{column_definitions}, raw TEXT NOT NULL)"
    )
    connection.execute(
        f"CREATE INDEX {quote('idx_' + table_name + '_session')} ON {quote(table_name)}(sessionId)"
    )
    position = connection.execute("SELECT coalesce(max(position), -1) + 1 FROM _tables").fetchone()[0]
    connection.execute(
        "INSERT INTO _tables(position, name, inbound) VALUES(?, ?, ?)",
        (position, table_name, json.dumps(inbound)),
    )


def insert_rows(connection: sqlite3.Connection, table_name: str, rows: list[dict]) -> None:
    columns = columns_for(table_name)
    placeholders = ", ".join("?" * (len(columns) + 1))
    column_list = ", ".join(quote(name) for name, _ in columns)
    connection.executemany(
        f"INSERT INTO {quote(table_name)}({column_list}, raw) VALUES({placeholders})",
        [[_bindable(extract(row)) for _, extract in columns] + [dump_row(row)] for row in rows],
    )


def _iter_export(file_handle) -> Iterable[tuple[str, Any]]:
    """Yield ('header', dict), ('table', (name, inbound)) and ('row', dict) events from a Dexie export.

    Rows are built one at a time so peak memory stays at a single row, not a whole table.
    """
    header_builder = ijson.ObjectBuilder()
    row_builder: Any = None
    table_name: str | None = None
    inbound: Any = None
    table_announced = False

    for prefix, event, value in ijson.parse(file_handle, use_float=True):
        if prefix.startswith("data.data.item.rows.item"):
            if row_builder is None:
                row_builder = ijson.ObjectBuilder()
            row_builder.event(event, value)
            if prefix == "data.data.item.rows.item" and event in ("end_map", "end_array"):
                yield "row", row_builder.value
                row_builder = None
            continue

        if prefix == "data.data.item.rows" and event == "start_array":
            if table_name is None:
                raise ValueError("Table rows appear before their tableName")
            yield "table", (table_name, inbound)
            table_announced = True
            continue

        if prefix == "data.data.item":
            if event == "start_map":
                table_name, inbound, table_announced = None, None, False
            elif event == "end_map" and not table_announced and table_name:
                yield "table", (table_name, inbound)
            continue

        if prefix == "data.data.item.tableName":
            table_name = value
            continue
        if prefix == "data.data.item.inbound":
            inbound = value
            continue

        if prefix == "data.data" or prefix.startswith("data.data."):
            continue
        # The map key that opens the nested data.data array belongs to the skipped subtree.
        if prefix == "data" and event == "map_key" and value == "data":
            continue
        header_builder.event(event, value)

    yield "header", header_builder.value


def import_json(
    json_path: str,
    db_path: str,
    progress: Callable[[float, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> bool:
    """Import a Dexie export into a fresh cache. Returns False when cancelled."""
    if not HAS_IJSON:
        raise RuntimeError("The 'ijson' package is required:  pip install ijson")

    connection = connect(db_path)
    try:
        reset_cache(connection)
        file_size = os.path.getsize(json_path) or 1
        batch: list[dict] = []
        current_table: str | None = None
        total_rows = 0
        started = time.time()

        def flush() -> None:
            nonlocal batch
            if current_table and batch:
                insert_rows(connection, current_table, batch)
            batch = []

        with open(json_path, "rb") as file_handle:
            for kind, payload in _iter_export(file_handle):
                if kind == "row":
                    batch.append(payload)
                    total_rows += 1
                    if len(batch) < 2000:
                        continue
                    flush()
                    if cancel_event and cancel_event.is_set():
                        connection.rollback()
                        return False
                    if progress:
                        elapsed = time.time() - started
                        progress(
                            min(100.0, file_handle.tell() * 100 / file_size),
                            f"Importing {current_table}… {total_rows:,} rows  ({total_rows / max(elapsed, 0.001):,.0f} rows/s)",
                        )
                elif kind == "table":
                    flush()
                    current_table, inbound = payload
                    if current_table in table_names(connection):
                        raise ValueError(f"Table {current_table!r} appears twice in the export")
                    create_table(connection, current_table, inbound)
                elif kind == "header":
                    flush()
                    set_meta(connection, "header", json.dumps(payload))

        set_meta(connection, "source", source_signature(json_path))
        set_meta(connection, "exported_change_id", "0")
        set_meta(connection, "imported", "1")
        connection.commit()
        return True
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

def export_json(
    connection: sqlite3.Connection,
    output_path: str,
    progress: Callable[[float, str], None] | None = None,
) -> dict[str, int]:
    """Write a Dexie export with the original envelope and updated rowCounts. Returns row counts."""
    header = json.loads(get_meta(connection, "header") or "{}")
    names = table_names(connection)
    row_counts = {
        name: connection.execute(f"SELECT count(*) FROM {quote(name)}").fetchone()[0] for name in names
    }
    for descriptor in header.get("data", {}).get("tables", []):
        if descriptor.get("name") in row_counts:
            descriptor["rowCount"] = row_counts[descriptor["name"]]

    top_level = {key: value for key, value in header.items() if key != "data"}
    database = {key: value for key, value in header.get("data", {}).items() if key != "data"}
    total = sum(row_counts.values()) or 1
    written = 0
    temporary_path = output_path + ".partial"

    with open(temporary_path, "w", encoding="utf-8", newline="") as file_handle:
        file_handle.write(dump_row(top_level)[:-1])
        file_handle.write(("," if top_level else "") + '"data":')
        file_handle.write(dump_row(database)[:-1])
        file_handle.write(("," if database else "") + '"data":[')

        for table_index, (name, inbound) in enumerate(
            connection.execute("SELECT name, inbound FROM _tables ORDER BY position").fetchall()
        ):
            if table_index:
                file_handle.write(",")
            file_handle.write(
                f'{{"tableName":{json.dumps(name, ensure_ascii=False)},"inbound":{inbound},"rows":['
            )
            cursor = connection.execute(f"SELECT raw FROM {quote(name)} ORDER BY row_order")
            first = True
            while chunk := cursor.fetchmany(5000):
                if not first:
                    file_handle.write(",")
                file_handle.write(",".join(raw for (raw,) in chunk))
                first = False
                written += len(chunk)
                if progress:
                    progress(written * 100 / total, f"Exporting {name}… {written:,} / {total:,} rows")
            file_handle.write("]}")

        file_handle.write("]}}")

    os.replace(temporary_path, output_path)
    return row_counts


# ---------------------------------------------------------------------------
# Session analysis and edits
# ---------------------------------------------------------------------------

SESSION_FILTERS = {
    "All sessions": "1",
    "Orphans (no sessionData)": "status = 'orphan'",
    "Short (< min rows)": "status = 'short'",
    "Orphans + short": "status IN ('orphan', 'short')",
    "Uploaded": "uploaded = 'yes'",
    "Not uploaded": "uploaded = '' AND status <> 'orphan'",
    "No connected device": "deviceName IS NULL",
}


def rebuild_sessions(connection: sqlite3.Connection, minimum_rows: int) -> None:
    """Materialize one summary row per sessionId found in any table into _sessions."""
    names = table_names(connection)
    connection.execute("DROP TABLE IF EXISTS temp._sessions")
    if not names:
        connection.execute("CREATE TEMP TABLE _sessions(sessionId INTEGER, status TEXT, uploaded TEXT, deviceName TEXT)")
        return

    union = " UNION ".join(f"SELECT sessionId FROM {quote(name)} WHERE sessionId IS NOT NULL" for name in names)
    count_columns = ",\n".join(
        f"(SELECT count(*) FROM {quote(name)} t WHERE t.sessionId = ids.sessionId) AS {quote('rows_' + name)}"
        for name in names
    )
    has_session_data = SESSION_DATA in names
    has_uploads = SESSION_UPLOADS in names
    has_devices = CONNECTED_DEVICE in names

    session_data_join = (
        f"""LEFT JOIN (
            SELECT sessionId, count(*) AS row_count, min(timeStamp) AS first_ts, max(timeStamp) AS last_ts,
                   max(distance) AS distance, max(strokeCount) AS strokes, max(elapsedTime) AS elapsed
            FROM {quote(SESSION_DATA)} GROUP BY sessionId
        ) sd ON sd.sessionId = ids.sessionId"""
        if has_session_data
        else "LEFT JOIN (SELECT NULL AS sessionId, NULL AS row_count, NULL AS first_ts, NULL AS last_ts, "
        "NULL AS distance, NULL AS strokes, NULL AS elapsed) sd ON 0"
    )
    uploads_join = (
        f"LEFT JOIN {quote(SESSION_UPLOADS)} up ON up.sessionId = ids.sessionId"
        if has_uploads
        else "LEFT JOIN (SELECT NULL AS sessionId, NULL AS uploadedAt, NULL AS row_order) up ON 0"
    )
    device_select = (
        f"(SELECT deviceName FROM {quote(CONNECTED_DEVICE)} cd WHERE cd.sessionId = ids.sessionId)"
        if has_devices
        else "NULL"
    )

    connection.execute(
        f"""
CREATE TEMP TABLE _sessions AS
SELECT
    ids.sessionId,
    datetime(ids.sessionId / 1000, 'unixepoch', 'localtime') AS started,
    CASE WHEN sd.row_count IS NULL THEN 'orphan'
         WHEN sd.row_count < {int(minimum_rows)} THEN 'short'
         ELSE 'ok' END AS status,
    {device_select} AS deviceName,
    time(sd.elapsed, 'unixepoch') AS duration,
    round(sd.distance / 100.0, 1) AS distance_m,
    sd.strokes,
    CASE WHEN up.row_order IS NULL THEN '' ELSE 'yes' END AS uploaded,
    CASE WHEN up.uploadedAt IS NULL THEN NULL
         ELSE datetime(up.uploadedAt / 1000, 'unixepoch', 'localtime') END AS uploadedAt,
    {count_columns}
FROM ({union}) ids
{session_data_join}
{uploads_join}
"""
    )


def session_row_counts(connection: sqlite3.Connection, session_ids: list[int]) -> dict[str, int]:
    counts = {}
    for name in table_names(connection):
        counts[name] = sum(
            connection.execute(
                f"SELECT count(*) FROM {quote(name)} WHERE sessionId IN ({','.join('?' * len(chunk))})", chunk
            ).fetchone()[0]
            for chunk in _chunks(session_ids)
        )
    return counts


def _chunks(values: list[int], size: int = 500) -> Iterable[list[int]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def record_change(connection: sqlite3.Connection, description: str) -> None:
    connection.execute(
        "INSERT INTO _changes(at, description) VALUES(datetime('now', 'localtime'), ?)", (description,)
    )


def delete_sessions(connection: sqlite3.Connection, session_ids: list[int]) -> dict[str, int]:
    """Delete every row of the given sessions from all tables in one transaction."""
    deleted: dict[str, int] = {}
    with connection:
        for name in table_names(connection):
            deleted[name] = sum(
                connection.execute(
                    f"DELETE FROM {quote(name)} WHERE sessionId IN ({','.join('?' * len(chunk))})", chunk
                ).rowcount
                for chunk in _chunks(session_ids)
            )
        record_change(connection, f"Deleted {len(session_ids)} session(s): {_describe_counts(deleted)}")
    return deleted


def orphan_row_counts(connection: sqlite3.Connection) -> dict[str, int]:
    return {
        name: connection.execute(
            f"SELECT count(*) FROM {quote(name)} WHERE sessionId IS NULL "
            f"OR sessionId NOT IN (SELECT sessionId FROM {quote(SESSION_DATA)})"
        ).fetchone()[0]
        for name in table_names(connection)
        if name != SESSION_DATA
    }


def delete_orphans(connection: sqlite3.Connection) -> dict[str, int]:
    """Delete rows in every table whose sessionId has no sessionData rows (the app cannot list them)."""
    deleted: dict[str, int] = {}
    with connection:
        for name in table_names(connection):
            if name == SESSION_DATA:
                continue
            deleted[name] = connection.execute(
                f"DELETE FROM {quote(name)} WHERE sessionId IS NULL "
                f"OR sessionId NOT IN (SELECT sessionId FROM {quote(SESSION_DATA)})"
            ).rowcount
        record_change(connection, f"Deleted orphan rows: {_describe_counts(deleted)}")
    return deleted


def delete_rows(connection: sqlite3.Connection, table_name: str, row_orders: list[int]) -> int:
    with connection:
        deleted = sum(
            connection.execute(
                f"DELETE FROM {quote(table_name)} WHERE row_order IN ({','.join('?' * len(chunk))})", chunk
            ).rowcount
            for chunk in _chunks(row_orders)
        )
        record_change(connection, f"Deleted {deleted} row(s) from {table_name}")
    return deleted


def clear_uploaded(connection: sqlite3.Connection, session_ids: list[int]) -> int:
    with connection:
        cleared = sum(
            connection.execute(
                f"DELETE FROM {quote(SESSION_UPLOADS)} WHERE sessionId IN ({','.join('?' * len(chunk))})", chunk
            ).rowcount
            for chunk in _chunks(session_ids)
        )
        record_change(connection, f"Cleared uploaded flag on {cleared} session(s)")
    return cleared


def mark_uploaded(connection: sqlite3.Connection, session_ids: list[int], uploaded_at: int) -> int:
    """Add a sessionUploads row for sessions that do not have one yet."""
    with connection:
        existing = {row[0] for row in connection.execute(f"SELECT sessionId FROM {quote(SESSION_UPLOADS)}")}
        rows = [
            {"sessionId": session_id, "uploadedAt": uploaded_at}
            for session_id in session_ids
            if session_id not in existing
        ]
        insert_rows(connection, SESSION_UPLOADS, rows)
        record_change(connection, f"Marked {len(rows)} session(s) as uploaded")
    return len(rows)


def _describe_counts(counts: dict[str, int]) -> str:
    return ", ".join(f"{name} {count:,}" for name, count in counts.items() if count) or "nothing"


# ---------------------------------------------------------------------------
# Reusable paginated, sortable table widget
# ---------------------------------------------------------------------------

class TableView(ttk.Frame):
    def __init__(self, master, page_size: int = 200, on_activate: Callable[[dict], None] | None = None, **kw):
        super().__init__(master, **kw)
        self._page_size = page_size
        self._on_activate = on_activate
        self._offset = 0
        self._total = 0
        self._query = ""
        self._params: tuple = ()
        self._order_by: str | None = None
        self._descending = False
        self._columns: list[str] = []
        self._con: sqlite3.Connection | None = None

        top = ttk.Frame(self)
        top.pack(fill="x", padx=4, pady=2)
        self._lbl_info = ttk.Label(top, text="")
        self._lbl_info.pack(side="left")
        ttk.Button(top, text="Next ▶", command=self._next).pack(side="right", padx=2)
        ttk.Button(top, text="◀ Prev", command=self._prev).pack(side="right", padx=2)

        frame = ttk.Frame(self)
        frame.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(frame, show="headings", selectmode="extended")
        vertical = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        vertical.pack(side="right", fill="y")
        horizontal.pack(side="bottom", fill="x")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<Double-1>", self._activate)

    def load(self, con: sqlite3.Connection, query: str, params: tuple = (), keep_position: bool = False):
        self._con = con
        if not keep_position or query != self._query:
            self._offset = 0
            self._order_by = None
        self._query = query
        self._params = params
        try:
            self._total = con.execute(f"SELECT count(*) FROM ({query})", params).fetchone()[0]
        except sqlite3.Error as error:
            messagebox.showerror("Query error", str(error))
            return
        self._offset = min(self._offset, max(0, (self._total - 1) // self._page_size * self._page_size))
        self._refresh()

    def clear(self):
        self._con = None
        self.tree.delete(*self.tree.get_children())
        self._lbl_info.config(text="")

    def reload(self):
        if self._con:
            self.load(self._con, self._query, self._params, keep_position=True)

    def selected_rows(self) -> list[dict]:
        return [dict(zip(self._columns, self.tree.item(item, "values"))) for item in self.tree.selection()]

    def select_all(self):
        self.tree.selection_set(self.tree.get_children())

    def _refresh(self):
        if not self._con:
            return
        order = ""
        if self._order_by:
            order = f" ORDER BY {quote(self._order_by)}{' DESC' if self._descending else ''}"
        try:
            cursor = self._con.execute(
                f"SELECT * FROM ({self._query}){order} LIMIT {self._page_size} OFFSET {self._offset}", self._params
            )
        except sqlite3.Error as error:
            messagebox.showerror("Query error", str(error))
            return
        self._columns = [description[0] for description in cursor.description]
        rows = cursor.fetchall()

        self.tree.configure(columns=self._columns)
        for column in self._columns:
            arrow = (" ▼" if self._descending else " ▲") if column == self._order_by else ""
            self.tree.heading(column, text=column + arrow, command=lambda name=column: self._sort(name))
            width = 400 if column == "raw" else max(80, min(200, len(column) * 9))
            self.tree.column(column, width=width, stretch=column == "raw")
        self.tree.delete(*self.tree.get_children())
        for row in rows:
            self.tree.insert("", "end", values=["" if value is None else str(value) for value in row])

        page = self._offset // self._page_size + 1
        pages = max(1, (self._total + self._page_size - 1) // self._page_size)
        first = self._offset + 1 if self._total else 0
        self._lbl_info.config(
            text=f"Page {page}/{pages}  |  rows {first}–{min(self._offset + self._page_size, self._total)} of {self._total:,}"
        )

    def _sort(self, column: str):
        self._descending = column == self._order_by and not self._descending
        self._order_by = column
        self._offset = 0
        self._refresh()

    def _activate(self, event):
        item = self.tree.identify_row(event.y)
        if item and self._on_activate:
            self._on_activate(dict(zip(self._columns, self.tree.item(item, "values"))))

    def _prev(self):
        if self._offset >= self._page_size:
            self._offset -= self._page_size
            self._refresh()

    def _next(self):
        if self._offset + self._page_size < self._total:
            self._offset += self._page_size
            self._refresh()


# ---------------------------------------------------------------------------
# Main application window
# ---------------------------------------------------------------------------

class App(tk.Tk):
    def __init__(self, json_path: str | None = None):
        super().__init__()
        self.title("ESPRowingMonitor – DB Navigator")
        self.geometry("1300x800")
        self._con: sqlite3.Connection | None = None
        self._json_path: str | None = None
        self._db_path: str | None = None
        self._cancel = threading.Event()
        self._busy = False
        self._events: queue.Queue = queue.Queue()

        self._build_menu()
        self._build_status_bar()
        self._build_notebook()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        if json_path:
            self.after(200, lambda: self._open_json(json_path))

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------

    def _build_menu(self):
        menu_bar = tk.Menu(self)
        self.config(menu=menu_bar)
        file_menu = tk.Menu(menu_bar, tearoff=False)
        menu_bar.add_cascade(label="File", menu=file_menu)
        file_menu.add_command(label="Open Dexie JSON…", command=self._ask_open_json)
        file_menu.add_command(label="Re-import (discard edits)", command=self._reimport)
        file_menu.add_command(label="Export edited JSON…", command=self._export)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self._on_close)

    def _build_status_bar(self):
        self._status_var = tk.StringVar(value="Ready – open a Dexie JSON export to begin.")
        bar = ttk.Frame(self, relief="sunken")
        bar.pack(side="bottom", fill="x")
        self._cancel_button = ttk.Button(bar, text="Cancel", command=self._cancel.set, state="disabled")
        self._cancel_button.pack(side="right", padx=4, pady=2)
        self._progress = ttk.Progressbar(bar, length=200, mode="determinate")
        self._progress.pack(side="right", padx=4, pady=2)
        self._pending_var = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self._pending_var, foreground="darkorange").pack(side="right", padx=8)
        ttk.Label(bar, textvariable=self._status_var, anchor="w").pack(side="left", fill="x", expand=True, padx=4)

    def _build_notebook(self):
        self._notebook = ttk.Notebook(self)
        self._notebook.pack(fill="both", expand=True, padx=4, pady=4)
        self._build_overview_tab()
        self._build_sessions_tab()
        self._build_tables_tab()
        self._build_sql_tab()

    def _build_overview_tab(self):
        frame = ttk.Frame(self._notebook)
        self._notebook.add(frame, text="Overview")
        self._overview_view = TableView(frame)
        self._overview_view.pack(fill="both", expand=True)
        ttk.Label(frame, text="Change log (edits since import):").pack(anchor="w", padx=4)
        self._changes_view = TableView(frame, page_size=50)
        self._changes_view.pack(fill="both", expand=True)

    def _build_sessions_tab(self):
        frame = ttk.Frame(self._notebook)
        self._notebook.add(frame, text="Sessions")

        filters = ttk.Frame(frame)
        filters.pack(fill="x", pady=2)
        ttk.Label(filters, text="Show:").pack(side="left", padx=4)
        self._session_filter = ttk.Combobox(filters, values=list(SESSION_FILTERS), state="readonly", width=26)
        self._session_filter.current(0)
        self._session_filter.bind("<<ComboboxSelected>>", lambda _: self._load_sessions())
        self._session_filter.pack(side="left")
        ttk.Label(filters, text="  'short' = fewer sessionData rows than:").pack(side="left")
        self._minimum_rows = tk.IntVar(value=20)
        ttk.Spinbox(filters, from_=0, to=100000, width=7, textvariable=self._minimum_rows).pack(side="left")
        ttk.Button(filters, text="Apply", command=self._refresh_sessions).pack(side="left", padx=4)

        actions = ttk.Frame(frame)
        actions.pack(fill="x", pady=2)
        ttk.Button(actions, text="Select all shown", command=lambda: self._sessions_view.select_all()).pack(side="left", padx=4)
        ttk.Button(actions, text="Delete selected sessions…", command=self._delete_selected_sessions).pack(side="left", padx=4)
        ttk.Button(actions, text="Delete all orphan rows…", command=self._delete_orphans).pack(side="left", padx=4)
        ttk.Separator(actions, orient="vertical").pack(side="left", fill="y", padx=8)
        ttk.Button(actions, text="Clear uploaded flag", command=self._clear_uploaded).pack(side="left", padx=4)
        ttk.Button(actions, text="Mark as uploaded", command=self._mark_uploaded).pack(side="left", padx=4)
        ttk.Label(actions, text="Double-click a session to browse its rows.").pack(side="right", padx=4)

        self._sessions_view = TableView(frame, page_size=1000, on_activate=self._show_session_rows)
        self._sessions_view.pack(fill="both", expand=True)

    def _build_tables_tab(self):
        frame = ttk.Frame(self._notebook)
        self._tables_frame = frame
        self._notebook.add(frame, text="Tables")

        toolbar = ttk.Frame(frame)
        toolbar.pack(fill="x", pady=2)
        ttk.Label(toolbar, text="Table:").pack(side="left", padx=4)
        self._table_choice = ttk.Combobox(toolbar, state="readonly", width=20)
        self._table_choice.bind("<<ComboboxSelected>>", lambda _: self._load_table())
        self._table_choice.pack(side="left")
        ttk.Label(toolbar, text="  sessionId:").pack(side="left")
        self._table_session = ttk.Entry(toolbar, width=18)
        self._table_session.bind("<Return>", lambda _: self._load_table())
        self._table_session.pack(side="left")
        self._show_raw = tk.BooleanVar(value=False)
        ttk.Checkbutton(toolbar, text="Show raw JSON column", variable=self._show_raw, command=self._load_table).pack(side="left", padx=6)
        ttk.Button(toolbar, text="Load", command=self._load_table).pack(side="left", padx=4)
        ttk.Button(toolbar, text="Delete selected rows…", command=self._delete_selected_rows).pack(side="right", padx=4)
        ttk.Label(toolbar, text="Double-click a row for its full JSON.").pack(side="right", padx=8)

        self._table_view = TableView(frame, on_activate=self._show_table_row)
        self._table_view.pack(fill="both", expand=True)

    def _build_sql_tab(self):
        frame = ttk.Frame(self._notebook)
        self._notebook.add(frame, text="SQL Query")
        ttk.Label(
            frame,
            text="Read-only SQL. Tables use the Dexie names plus row_order and raw (row JSON; use json_extract(raw, '$.field')). "
            "_sessions holds the session summary.",
        ).pack(anchor="w", padx=4)
        self._sql_editor = tk.Text(frame, height=6, font=("Courier New", 10))
        self._sql_editor.pack(fill="x", padx=4)
        self._sql_editor.insert("end", "SELECT * FROM _sessions WHERE status <> 'ok'")
        ttk.Button(frame, text="Run ▶", command=self._run_sql).pack(anchor="w", padx=4, pady=2)
        self._sql_view = TableView(frame, on_activate=self._show_sql_row)
        self._sql_view.pack(fill="both", expand=True)

    # ------------------------------------------------------------------
    # Background jobs (import / export) – workers only post to the queue
    # ------------------------------------------------------------------

    def _run_job(self, work: Callable[[Callable[[float, str], None]], Any], on_done: Callable[[Any], None], cancellable: bool):
        self._busy = True
        self._cancel.clear()
        self._progress["value"] = 0
        self._cancel_button.config(state="normal" if cancellable else "disabled")

        def report(percent: float, text: str):
            self._events.put(("progress", percent, text))

        def worker():
            try:
                self._events.put(("done", work(report), None))
            except Exception as error:  # noqa: BLE001 – surfaced to the user
                self._events.put(("error", error, None))

        threading.Thread(target=worker, daemon=True).start()
        self.after(100, lambda: self._poll_job(on_done))

    def _poll_job(self, on_done: Callable[[Any], None]):
        try:
            while True:
                kind, payload, text = self._events.get_nowait()
                if kind == "progress":
                    self._progress["value"] = payload
                    self._status_var.set(text)
                    continue
                self._busy = False
                self._progress["value"] = 0
                self._cancel_button.config(state="disabled")
                if kind == "error":
                    self._status_var.set("Failed.")
                    messagebox.showerror("Error", str(payload))
                    on_done(None)
                else:
                    on_done(payload)
                return
        except queue.Empty:
            self.after(100, lambda: self._poll_job(on_done))

    def _ensure_idle(self) -> bool:
        if self._busy:
            messagebox.showinfo("Busy", "Wait for the running import/export to finish.")
            return False
        if not self._con:
            messagebox.showinfo("No database", "Open a Dexie JSON export first.")
            return False
        return True

    # ------------------------------------------------------------------
    # Open / import
    # ------------------------------------------------------------------

    def _ask_open_json(self):
        if self._busy or not self._confirm_discard():
            return
        path = filedialog.askopenfilename(
            title="Select Dexie JSON export", filetypes=[("JSON files", "*.json"), ("All files", "*.*")]
        )
        if path:
            self._open_json(path)

    def _open_json(self, json_path: str):
        if not HAS_IJSON:
            messagebox.showerror("ijson missing", "The 'ijson' package is required.\n\nInstall with:  pip install ijson")
            return
        self._close_connection()
        self._json_path = json_path
        self._db_path = json_path.rsplit(".", 1)[0] + "_cache.db"

        if os.path.exists(self._db_path):
            connection = connect(self._db_path)
            state = cache_state(connection, json_path)
            pending = pending_change_count(connection)
            if state == "fresh" or (
                state == "edited"
                and messagebox.askyesno(
                    "Unexported edits",
                    f"The cache for this file holds {pending} edit(s) that were not exported.\n\n"
                    "Yes = keep editing them\nNo = discard them and re-import",
                )
            ):
                self._attach(connection)
                self._status_var.set(f"Loaded cache: {self._db_path}")
                return
            connection.close()

        self._start_import()

    def _reimport(self):
        if self._busy or not self._json_path:
            return
        if self._con and pending_change_count(self._con) and not messagebox.askyesno("Discard edits", "Discard all edits and re-import the source file?"):
            return
        self._close_connection()
        self._start_import()

    def _start_import(self):
        json_path, db_path = self._json_path, self._db_path
        started = time.time()

        def done(completed: bool | None):
            if not completed:
                if completed is False:
                    self._status_var.set("Import cancelled – the cache is incomplete and will be rebuilt next time.")
                return
            self._attach(connect(db_path))
            self._status_var.set(f"Imported in {time.time() - started:.1f}s – {os.path.basename(json_path)}")

        self._status_var.set("Importing…")
        self._run_job(
            lambda report: import_json(json_path, db_path, progress=report, cancel_event=self._cancel),
            done,
            cancellable=True,
        )

    def _attach(self, connection: sqlite3.Connection):
        self._con = connection
        names = table_names(connection)
        self._table_choice.config(values=names)
        if names:
            self._table_choice.current(names.index(SESSION_DATA) if SESSION_DATA in names else 0)
        self.title(f"ESPRowingMonitor – DB Navigator – {os.path.basename(self._json_path or '')}")
        self._refresh_all()
        self._load_table()

    def _close_connection(self):
        if self._con:
            self._con.close()
        self._con = None
        for view in (self._overview_view, self._changes_view, self._sessions_view, self._table_view, self._sql_view):
            view.clear()
        self._pending_var.set("")

    # ------------------------------------------------------------------
    # Views
    # ------------------------------------------------------------------

    def _refresh_all(self):
        self._refresh_sessions()
        self._load_overview()
        self._table_view.reload()
        pending = pending_change_count(self._con) if self._con else 0
        self._pending_var.set(f"{pending} unexported edit(s)" if pending else "")

    def _refresh_sessions(self):
        if not self._con:
            return
        try:
            minimum_rows = int(self._minimum_rows.get())
        except (tk.TclError, ValueError):
            minimum_rows = 0
        rebuild_sessions(self._con, minimum_rows)
        self._load_sessions(keep_position=True)

    def _load_sessions(self, keep_position: bool = False):
        if not self._con:
            return
        condition = SESSION_FILTERS[self._session_filter.get()]
        self._sessions_view.load(
            self._con, f"SELECT * FROM _sessions WHERE {condition} ORDER BY sessionId", keep_position=keep_position
        )

    def _load_overview(self):
        names = table_names(self._con)
        has_session_data = SESSION_DATA in names
        parts = []
        for name in names:
            orphan_count = (
                f"(SELECT count(*) FROM {quote(name)} WHERE sessionId IS NULL OR sessionId NOT IN (SELECT sessionId FROM {quote(SESSION_DATA)}))"
                if has_session_data and name != SESSION_DATA
                else "0"
            )
            parts.append(
                f"SELECT {json.dumps(name)} AS tableName, count(*) AS rows, count(DISTINCT sessionId) AS sessions, "
                f"{orphan_count} AS orphan_rows, "
                f"datetime(min(sessionId) / 1000, 'unixepoch', 'localtime') AS first_session, "
                f"datetime(max(sessionId) / 1000, 'unixepoch', 'localtime') AS last_session "
                f"FROM {quote(name)}"
            )
        query = " UNION ALL ".join(parts) or "SELECT NULL AS tableName WHERE 0"
        self._overview_view.load(self._con, query)
        self._changes_view.load(self._con, "SELECT id, at, description FROM _changes ORDER BY id DESC")

    def _load_table(self):
        if not self._con or not self._table_choice.get():
            return
        name = self._table_choice.get()
        columns = ", ".join(quote(column) for column, _ in columns_for(name))
        raw = ", raw" if self._show_raw.get() else ""
        query = f"SELECT row_order, {columns}{raw} FROM {quote(name)}"
        session_text = self._table_session.get().strip()
        if not session_text:
            self._table_view.load(self._con, query + " ORDER BY row_order")
            return
        try:
            session_id = int(session_text)
        except ValueError:
            messagebox.showerror("sessionId", "sessionId must be an integer.")
            return
        self._table_view.load(self._con, query + " WHERE sessionId = ? ORDER BY row_order", (session_id,))

    def _show_session_rows(self, row: dict):
        self._table_session.delete(0, "end")
        self._table_session.insert(0, row["sessionId"])
        self._load_table()
        self._notebook.select(self._tables_frame)

    def _show_table_row(self, row: dict):
        stored = self._con.execute(
            f"SELECT raw FROM {quote(self._table_choice.get())} WHERE row_order = ?", (int(row["row_order"]),)
        ).fetchone()
        self._show_json(json.loads(stored[0]) if stored else row)

    def _show_sql_row(self, row: dict):
        try:
            self._show_json(json.loads(row["raw"]) if row.get("raw") else row)
        except json.JSONDecodeError:
            self._show_json(row)

    def _show_json(self, value: Any):
        window = tk.Toplevel(self)
        window.title("Row JSON")
        window.geometry("700x600")
        viewer = tk.Text(window, font=("Courier New", 10), wrap="none")
        scrollbar = ttk.Scrollbar(window, orient="vertical", command=viewer.yview)
        viewer.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        viewer.pack(fill="both", expand=True)
        viewer.insert("end", json.dumps(value, indent=2, ensure_ascii=False))
        viewer.config(state="disabled")

    def _run_sql(self):
        if not self._ensure_idle():
            return
        sql = self._sql_editor.get("1.0", "end").strip().rstrip(";")
        self._con.execute("PRAGMA query_only = ON")
        try:
            self._sql_view.load(self._con, sql)
        finally:
            self._con.execute("PRAGMA query_only = OFF")

    # ------------------------------------------------------------------
    # Edits
    # ------------------------------------------------------------------

    def _selected_session_ids(self) -> list[int]:
        session_ids = [int(row["sessionId"]) for row in self._sessions_view.selected_rows()]
        if not session_ids:
            messagebox.showinfo("No selection", "Select one or more sessions first (Ctrl/Shift-click or 'Select all shown').")
        return session_ids

    def _delete_selected_sessions(self):
        if not self._ensure_idle():
            return
        session_ids = self._selected_session_ids()
        if not session_ids:
            return
        counts = session_row_counts(self._con, session_ids)
        preview = "\n".join(f"  {name}: {count:,}" for name, count in counts.items())
        listed = ", ".join(str(session_id) for session_id in session_ids[:10])
        more = f" … (+{len(session_ids) - 10})" if len(session_ids) > 10 else ""
        if not messagebox.askyesno(
            "Delete sessions",
            f"Delete {len(session_ids)} session(s) from every table?\n\n{listed}{more}\n\nRows to delete:\n{preview}",
            icon="warning",
        ):
            return
        deleted = delete_sessions(self._con, session_ids)
        self._status_var.set(f"Deleted {len(session_ids)} session(s): {_describe_counts(deleted)}")
        self._refresh_all()

    def _delete_orphans(self):
        if not self._ensure_idle():
            return
        if SESSION_DATA not in table_names(self._con):
            messagebox.showerror("Orphans", "The export has no sessionData table.")
            return
        counts = orphan_row_counts(self._con)
        if not any(counts.values()):
            messagebox.showinfo("Orphans", "No orphan rows found.")
            return
        preview = "\n".join(f"  {name}: {count:,}" for name, count in counts.items() if count)
        if not messagebox.askyesno(
            "Delete orphan rows",
            f"Delete rows whose sessionId has no sessionData (the app cannot show these)?\n\n{preview}",
            icon="warning",
        ):
            return
        deleted = delete_orphans(self._con)
        self._status_var.set(f"Deleted orphan rows: {_describe_counts(deleted)}")
        self._refresh_all()

    def _delete_selected_rows(self):
        if not self._ensure_idle():
            return
        name = self._table_choice.get()
        row_orders = [int(row["row_order"]) for row in self._table_view.selected_rows()]
        if not row_orders:
            messagebox.showinfo("No selection", "Select one or more rows first.")
            return
        if not messagebox.askyesno("Delete rows", f"Delete {len(row_orders)} row(s) from {name}?", icon="warning"):
            return
        deleted = delete_rows(self._con, name, row_orders)
        self._status_var.set(f"Deleted {deleted} row(s) from {name}")
        self._refresh_all()

    def _clear_uploaded(self):
        if not self._ensure_idle() or not self._require_uploads_table():
            return
        session_ids = self._selected_session_ids()
        if not session_ids:
            return
        cleared = clear_uploaded(self._con, session_ids)
        self._status_var.set(f"Cleared uploaded flag on {cleared} session(s)")
        self._refresh_all()

    def _mark_uploaded(self):
        if not self._ensure_idle() or not self._require_uploads_table():
            return
        session_ids = self._selected_session_ids()
        if not session_ids:
            return
        marked = mark_uploaded(self._con, session_ids, int(time.time() * 1000))
        self._status_var.set(f"Marked {marked} session(s) as uploaded")
        self._refresh_all()

    def _require_uploads_table(self) -> bool:
        if SESSION_UPLOADS in table_names(self._con):
            return True
        messagebox.showerror("sessionUploads", "This export has no sessionUploads table (database version < 4).")
        return False

    # ------------------------------------------------------------------
    # Export / close
    # ------------------------------------------------------------------

    def _export(self):
        if not self._ensure_idle():
            return
        base, extension = os.path.splitext(os.path.basename(self._json_path or "database.json"))
        path = filedialog.asksaveasfilename(
            title="Export edited Dexie JSON",
            initialdir=os.path.dirname(self._json_path or ""),
            initialfile=f"{base} - edited{extension or '.json'}",
            defaultextension=".json",
            filetypes=[("JSON", "*.json"), ("All", "*.*")],
        )
        if not path:
            return
        if self._json_path and os.path.abspath(path) == os.path.abspath(self._json_path):
            messagebox.showerror("Export", "Choose a new file – the source export is kept untouched as the backup.")
            return

        db_path = self._db_path
        last_change = self._con.execute("SELECT coalesce(max(id), 0) FROM _changes").fetchone()[0]

        def work(report):
            connection = sqlite3.connect(db_path)
            try:
                return export_json(connection, path, progress=report)
            finally:
                connection.close()

        def done(row_counts: dict[str, int] | None):
            if row_counts is None:
                return
            set_meta(self._con, "exported_change_id", str(last_change))
            self._con.commit()
            self._refresh_all()
            summary = "\n".join(f"  {name}: {count:,}" for name, count in row_counts.items())
            self._status_var.set(f"Exported to {path}")
            messagebox.showinfo(
                "Exported",
                f"Saved to {path}\n\n{summary}\n\n"
                "The app's import merges into the existing database, so clear the app's data before importing "
                "this file, otherwise deleted sessions remain.",
            )

        self._run_job(work, done, cancellable=False)

    def _confirm_discard(self) -> bool:
        if not self._con or not pending_change_count(self._con):
            return True
        return messagebox.askyesno(
            "Unexported edits",
            "There are edits that have not been exported. They stay in the cache and are offered again next time "
            "this file is opened.\n\nContinue?",
        )

    def _on_close(self):
        if self._busy and not messagebox.askyesno("Busy", "An import/export is running. Quit anyway?"):
            return
        if not self._busy and not self._confirm_discard():
            return
        self._close_connection()
        self.destroy()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="ESPRowingMonitor DB Navigator")
    parser.add_argument("json_file", nargs="?", help="Path to Dexie JSON export")
    args = parser.parse_args()

    app = App(json_path=args.json_file)
    app.mainloop()


if __name__ == "__main__":
    main()
