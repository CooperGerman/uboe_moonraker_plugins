#!/usr/bin/env python3
"""Remove bulky extrusion sample points from Moonraker's SQLite database."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import sqlite3
import sys
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_FIELD = "extrusion_sample_points"
DEFAULT_DATABASE_PATHS = (
    "~/printer_data/database/moonraker-sql.db",
    "~/moonraker_data/database/moonraker-sql.db",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Remove extrusion_sample_points from current gcode metadata and "
            "historical Moonraker job metadata."
        )
    )
    parser.add_argument(
        "--database",
        type=pathlib.Path,
        help=(
            "Path to moonraker-sql.db. If omitted, common printer data paths "
            "are checked."
        ),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Modify the database. The default is a read-only dry run.",
    )
    parser.add_argument(
        "--no-vacuum",
        action="store_true",
        help="Do not run VACUUM after applying the cleanup.",
    )
    parser.add_argument(
        "--allow-running",
        action="store_true",
        help=(
            "Allow cleanup while a process has the database open. This is "
            "unsafe because Moonraker can overwrite the migrated data."
        ),
    )
    return parser.parse_args()


def find_database(path: Optional[pathlib.Path]) -> pathlib.Path:
    if path is not None:
        database = path.expanduser().resolve()
        if not database.is_file():
            raise FileNotFoundError(f"Database does not exist: {database}")
        return database

    configured = os.environ.get("MOONRAKER_DATABASE")
    candidates = (
        [pathlib.Path(configured)]
        if configured
        else [pathlib.Path(item) for item in DEFAULT_DATABASE_PATHS]
    )
    found = [item.expanduser().resolve() for item in candidates if item.expanduser().is_file()]
    if not found:
        paths = ", ".join(str(item) for item in candidates)
        raise FileNotFoundError(
            f"Could not find Moonraker's database. Checked: {paths}. "
            "Use --database to specify it."
        )
    if len(found) > 1:
        paths = "\n  ".join(str(item) for item in found)
        raise RuntimeError(
            f"Multiple Moonraker databases found:\n  {paths}\n"
            "Use --database to select one."
        )
    return found[0]


def find_database_users(database: pathlib.Path) -> List[int]:
    target = database.resolve()
    users = set()
    proc = pathlib.Path("/proc")
    if not proc.is_dir():
        return []
    for process in proc.iterdir():
        if not process.name.isdigit() or int(process.name) == os.getpid():
            continue
        try:
            for fd in (process / "fd").iterdir():
                try:
                    resolved = fd.resolve()
                except OSError:
                    continue
                if resolved == target or resolved.name.startswith(database.name):
                    users.add(int(process.name))
                    break
        except (OSError, PermissionError):
            continue
    return sorted(users)


def decode_json_value(value: Any) -> Tuple[Any, bool]:
    binary = isinstance(value, (bytes, bytearray, memoryview))
    raw = bytes(value) if binary else value
    if isinstance(raw, str):
        return json.loads(raw), False
    if isinstance(raw, bytes):
        return json.loads(raw.decode("utf-8")), True
    raise TypeError(f"Unsupported JSON storage type: {type(value).__name__}")


def encode_json_value(value: Any, binary: bool, prefix: bytes = b"") -> Any:
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    encoded = prefix + raw
    return encoded if binary else encoded.decode("utf-8")


def decode_namespace_record(value: Any) -> Tuple[Dict[str, Any], bool]:
    if not isinstance(value, (bytes, bytearray, memoryview)):
        raise TypeError("Namespace records are expected to be binary values")
    raw = bytes(value)
    if not raw or raw[:1] != b"{":
        raise ValueError("Namespace record is not a JSON object")
    decoded, _ = decode_json_value(raw)
    if not isinstance(decoded, dict):
        raise ValueError("Namespace record did not decode to an object")
    return decoded, True


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        is not None
    )


def storage_size(value: Any) -> int:
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, (bytes, bytearray, memoryview)):
        return len(value)
    return 0


def clean_job_history(conn: sqlite3.Connection, apply: bool) -> Dict[str, int]:
    result = {"matched": 0, "updated": 0, "bytes_saved": 0, "errors": 0}
    if not table_exists(conn, "job_history"):
        return result

    rows = conn.execute("SELECT job_id, metadata FROM job_history").fetchall()
    for job_id, raw in rows:
        if raw is None:
            continue
        try:
            metadata, binary = decode_json_value(raw)
            if not isinstance(metadata, dict) or DEFAULT_FIELD not in metadata:
                continue
            result["matched"] += 1
            metadata.pop(DEFAULT_FIELD)
            encoded = encode_json_value(metadata, binary)
            result["bytes_saved"] += max(0, storage_size(raw) - storage_size(encoded))
            if apply:
                conn.execute(
                    "UPDATE job_history SET metadata = ? WHERE job_id = ?",
                    (encoded, job_id),
                )
                result["updated"] += 1
        except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
            result["errors"] += 1
    return result


def clean_current_metadata(
    conn: sqlite3.Connection, apply: bool
) -> Dict[str, int]:
    result = {"matched": 0, "updated": 0, "bytes_saved": 0, "errors": 0}
    if not table_exists(conn, "namespace_store"):
        return result

    rows = conn.execute(
        "SELECT rowid, key, value FROM namespace_store "
        "WHERE namespace = 'gcode_metadata'"
    ).fetchall()
    for row_id, _key, raw in rows:
        try:
            metadata, binary = decode_namespace_record(raw)
            if DEFAULT_FIELD not in metadata:
                continue
            result["matched"] += 1
            metadata.pop(DEFAULT_FIELD)
            encoded = encode_json_value(metadata, binary)
            result["bytes_saved"] += max(0, storage_size(raw) - storage_size(encoded))
            if apply:
                conn.execute(
                    "UPDATE namespace_store SET value = ? WHERE rowid = ?",
                    (encoded, row_id),
                )
                result["updated"] += 1
        except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
            result["errors"] += 1
    return result


def clean_legacy_history(conn: sqlite3.Connection, apply: bool) -> Dict[str, int]:
    result = {"matched": 0, "updated": 0, "bytes_saved": 0, "errors": 0}
    if not table_exists(conn, "namespace_store"):
        return result

    rows = conn.execute(
        "SELECT rowid, value FROM namespace_store WHERE namespace = 'history'"
    ).fetchall()
    for row_id, raw in rows:
        try:
            entry, binary = decode_namespace_record(raw)
            metadata = entry.get("metadata")
            if not isinstance(metadata, dict) or DEFAULT_FIELD not in metadata:
                continue
            result["matched"] += 1
            metadata.pop(DEFAULT_FIELD)
            encoded = encode_json_value(entry, binary)
            result["bytes_saved"] += max(0, storage_size(raw) - storage_size(encoded))
            if apply:
                conn.execute(
                    "UPDATE namespace_store SET value = ? WHERE rowid = ?",
                    (encoded, row_id),
                )
                result["updated"] += 1
        except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
            result["errors"] += 1
    return result


def make_backup(database: pathlib.Path) -> pathlib.Path:
    timestamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = database.with_name(f"{database.name}.before-uboe-cleanup-{timestamp}")
    if backup.exists():
        raise FileExistsError(f"Backup already exists: {backup}")
    with sqlite3.connect(database) as source:
        with sqlite3.connect(backup) as destination:
            source.backup(destination)
    return backup


def check_database(conn: sqlite3.Connection) -> None:
    result = conn.execute("PRAGMA quick_check").fetchone()
    if result is None or result[0] != "ok":
        raise RuntimeError(f"SQLite quick check failed: {result}")


def print_report(title: str, report: Dict[str, int]) -> None:
    saved = report["bytes_saved"]
    unit = "B"
    display = float(saved)
    for candidate in ("KiB", "MiB", "GiB"):
        if display < 1024:
            break
        display /= 1024
        unit = candidate
    invalid = f", {report['errors']} invalid records" if report["errors"] else ""
    print(
        f"{title}: {report['matched']} matched, {report['updated']} updated, "
        f"{display:.2f} {unit} removed{invalid}"
    )


def run() -> int:
    args = parse_args()
    try:
        database = find_database(args.database)
        users = find_database_users(database)
        if args.apply and users and not args.allow_running:
            pids = ", ".join(str(pid) for pid in users)
            raise RuntimeError(
                f"Moonraker must be stopped before applying. "
                f"Processes using {database}: {pids}"
            )

        if args.apply:
            backup = make_backup(database)
            print(f"Backup created: {backup}")

        mode = "apply" if args.apply else "dry-run"
        print(f"Mode: {mode}")
        print(f"Database: {database}")
        if users:
            print(f"Warning: database is open by process IDs {users}")

        with sqlite3.connect(database, timeout=30) as conn:
            check_database(conn)
            if args.apply:
                conn.execute("BEGIN EXCLUSIVE")
            job_history = clean_job_history(conn, args.apply)
            current_metadata = clean_current_metadata(conn, args.apply)
            legacy_history = clean_legacy_history(conn, args.apply)
            if args.apply:
                conn.commit()

        print_report("job_history", job_history)
        print_report("gcode_metadata", current_metadata)
        print_report("legacy history namespace", legacy_history)
        total = job_history["bytes_saved"] + current_metadata["bytes_saved"]
        total += legacy_history["bytes_saved"]
        print(f"Total JSON bytes removed: {total}")
        errors = (
            job_history["errors"]
            + current_metadata["errors"]
            + legacy_history["errors"]
        )
        if args.apply and not args.no_vacuum:
            with sqlite3.connect(database, timeout=30) as conn:
                conn.execute("VACUUM")
            print("VACUUM complete")
        if args.apply:
            print("Restart Moonraker to reload the cleaned metadata cache.")
        else:
            print("Dry run only; rerun with --apply to modify the database.")
        return 1 if errors else 0
    except (FileNotFoundError, FileExistsError, RuntimeError, sqlite3.Error) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(run())
