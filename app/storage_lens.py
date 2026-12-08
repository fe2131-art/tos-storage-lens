#!/usr/bin/env python3
"""Storage Lens backend.

Storage Lens is a read-only storage usage analyzer for TerraMaster TOS.
It scans shared folders that the NAS administrator has authorized for the
application user, stores aggregate scan history in SQLite, and serves a
small JSON API to the bundled WebUI.

The scanner never creates, moves, modifies, or deletes files in scanned
folders.  Its only writes are the SQLite history database, the Unix socket
used by the TOS platform proxy, and log lines on stdout/stderr.
"""

from __future__ import annotations

import argparse
import heapq
import json
import mimetypes
import os
import re
import signal
import socketserver
import sqlite3
import sys
import threading
import time
import traceback
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, urlparse

APP_ID = "storage-lens-fe2131art"
APP_NAME = "Storage Lens"
VERSION = "1.0.0"

DEFAULT_DATA_DIR = Path(f"/usr/local/{APP_ID}/data")
DEFAULT_SOCKET_PATH = Path(f"/var/api/{APP_ID}.sock")
DEFAULT_WEBUI_DIR = Path(f"/usr/local/{APP_ID}/webui")

MAX_FOLDER_STATS = 250_000
MAX_EXTENSION_STATS = 10_000
MAX_LARGEST_FILES = 200
MAX_ERROR_SAMPLES = 20
RETAIN_SCANS = 50

# Direct children of a TOS volume with these names are platform internals,
# not user shared folders.  Scanning them would double-count application
# data and snapshots and could make a scan effectively unbounded.
RESERVED_VOLUME_CHILDREN = {
    "@apps",
    "@sysSnapShoot",
    "DockerAppData",
    "lost+found",
}

# Directory names skipped at any depth.  #recycle is the TOS recycle bin;
# its contents are already accounted for by TOS as deleted data and are
# usually not what an administrator is looking for in a usage report.
SKIPPED_DIRECTORY_NAMES = {"#recycle"}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(level: str, message: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] [{level}] [storage-lens] {message}", flush=True)


@dataclass(frozen=True)
class Root:
    id: str
    label: str
    path: Path

    def as_dict(self) -> dict[str, Any]:
        accessible = True
        error = None
        try:
            with os.scandir(self.path) as entries:
                next(entries, None)
        except OSError as exc:
            accessible = False
            error = f"{type(exc).__name__}: {exc.strerror or exc}"
        return {
            "id": self.id,
            "label": self.label,
            "path": str(self.path),
            "accessible": accessible,
            "error": error,
        }


@dataclass
class FolderStat:
    path: str
    root_id: str
    depth: int
    bytes: int = 0
    files: int = 0
    dirs: int = 0


@dataclass
class ScanProgress:
    scan_id: int
    root_ids: list[str]
    started_at: str
    status: str = "running"
    finished_at: str | None = None
    files_seen: int = 0
    dirs_seen: int = 0
    bytes_seen: int = 0
    errors_count: int = 0
    current_path: str | None = None
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.scan_id,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "root_ids": list(self.root_ids),
            "files_seen": self.files_seen,
            "dirs_seen": self.dirs_seen,
            "bytes_seen": self.bytes_seen,
            "errors_count": self.errors_count,
            "current_path": self.current_path,
            "error": self.error,
        }


@dataclass
class ScanResult:
    totals: dict[str, int]
    roots: list[dict[str, Any]]
    folders: list[FolderStat]
    largest_files: list[dict[str, Any]]
    extensions: list[dict[str, Any]]
    error_samples: list[str] = field(default_factory=list)
    truncated_folder_stats: bool = False


class StorageLens:
    """Scanner, history store, and API state."""

    def __init__(
        self,
        data_dir: Path,
        configured_roots: list[Path] | None = None,
        volume_parent: Path = Path("/"),
    ) -> None:
        self.data_dir = data_dir
        self.configured_roots = configured_roots or []
        self.volume_parent = volume_parent
        self.db_path = data_dir / "history.sqlite3"
        self._db_lock = threading.Lock()
        self._scan_lock = threading.Lock()
        self._progress: ScanProgress | None = None
        self._cancel_requested = threading.Event()
        self._init_db()

    # ------------------------------------------------------------------
    # Root discovery
    # ------------------------------------------------------------------

    def discover_roots(self) -> list[Root]:
        """Return configured roots or TOS shared folders.

        On TOS, shared folders are direct children of /Volume<N>.  The
        application user only sees the contents of folders for which the
        administrator granted read access; inaccessible folders are still
        listed so the UI can explain the permission step.
        """
        if self.configured_roots:
            roots = []
            for index, path in enumerate(self.configured_roots, start=1):
                label = path.name or str(path)
                roots.append(Root(id=f"root-{index}", label=label, path=path))
            return roots

        roots: list[Root] = []
        try:
            volume_entries = sorted(os.scandir(self.volume_parent), key=lambda e: e.name)
        except OSError:
            return roots

        for volume in volume_entries:
            if not re.fullmatch(r"Volume[0-9]+", volume.name):
                continue
            try:
                if not volume.is_dir(follow_symlinks=False):
                    continue
                children = sorted(os.scandir(volume.path), key=lambda e: e.name.lower())
            except OSError:
                continue
            for child in children:
                if child.name in RESERVED_VOLUME_CHILDREN:
                    continue
                if child.name.startswith((".", "@")):
                    continue
                try:
                    if not child.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                root_id = f"{volume.name.lower()}-{len(roots) + 1}"
                roots.append(
                    Root(
                        id=root_id,
                        label=f"{child.name} ({volume.name})",
                        path=Path(child.path),
                    )
                )
        return roots

    # ------------------------------------------------------------------
    # Database
    # ------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def _init_db(self) -> None:
        with self._db_lock, self._connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS scans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    root_ids_json TEXT NOT NULL,
                    total_bytes INTEGER NOT NULL DEFAULT 0,
                    total_files INTEGER NOT NULL DEFAULT 0,
                    total_dirs INTEGER NOT NULL DEFAULT 0,
                    errors_count INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    error_samples_json TEXT NOT NULL DEFAULT '[]',
                    truncated_folder_stats INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS scan_roots (
                    scan_id INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
                    root_id TEXT NOT NULL,
                    label TEXT NOT NULL,
                    path TEXT NOT NULL,
                    bytes INTEGER NOT NULL,
                    files INTEGER NOT NULL,
                    dirs INTEGER NOT NULL,
                    PRIMARY KEY (scan_id, root_id)
                );
                CREATE TABLE IF NOT EXISTS folder_stats (
                    scan_id INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
                    root_id TEXT NOT NULL,
                    path TEXT NOT NULL,
                    depth INTEGER NOT NULL,
                    bytes INTEGER NOT NULL,
                    files INTEGER NOT NULL,
                    dirs INTEGER NOT NULL,
                    PRIMARY KEY (scan_id, path)
                );
                CREATE INDEX IF NOT EXISTS folder_stats_scan_bytes
                    ON folder_stats(scan_id, bytes DESC);
                CREATE TABLE IF NOT EXISTS largest_files (
                    scan_id INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
                    root_id TEXT NOT NULL,
                    path TEXT NOT NULL,
                    bytes INTEGER NOT NULL,
                    modified_at TEXT
                );
                CREATE INDEX IF NOT EXISTS largest_files_scan_bytes
                    ON largest_files(scan_id, bytes DESC);
                CREATE TABLE IF NOT EXISTS extension_stats (
                    scan_id INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
                    extension TEXT NOT NULL,
                    bytes INTEGER NOT NULL,
                    files INTEGER NOT NULL,
                    PRIMARY KEY (scan_id, extension)
                );
                """
            )
            # A process restart during a scan leaves a running row behind.
            # Mark it interrupted so history never claims it is still live.
            db.execute(
                "UPDATE scans SET status='interrupted', finished_at=?, "
                "error=COALESCE(error, 'Service restarted during scan') "
                "WHERE status='running'",
                (utc_now(),),
            )

    def _create_scan(self, root_ids: list[str], started_at: str) -> int:
        with self._db_lock, self._connect() as db:
            cursor = db.execute(
                "INSERT INTO scans(status, started_at, root_ids_json) VALUES(?,?,?)",
                ("running", started_at, json.dumps(root_ids)),
            )
            return int(cursor.lastrowid)

    def _finish_scan(
        self,
        progress: ScanProgress,
        result: ScanResult | None,
        error: str | None,
    ) -> None:
        status = "completed" if error is None else "failed"
        finished_at = utc_now()
        with self._db_lock, self._connect() as db:
            if result is None:
                db.execute(
                    "UPDATE scans SET status=?, finished_at=?, total_bytes=?, "
                    "total_files=?, total_dirs=?, errors_count=?, error=? WHERE id=?",
                    (
                        status,
                        finished_at,
                        progress.bytes_seen,
                        progress.files_seen,
                        progress.dirs_seen,
                        progress.errors_count,
                        error,
                        progress.scan_id,
                    ),
                )
                progress.finished_at = finished_at
                progress.error = error
                progress.current_path = None
                progress.status = status
                return

            totals = result.totals
            db.execute(
                "UPDATE scans SET status=?, finished_at=?, total_bytes=?, "
                "total_files=?, total_dirs=?, errors_count=?, error=?, "
                "error_samples_json=?, truncated_folder_stats=? WHERE id=?",
                (
                    status,
                    finished_at,
                    totals["bytes"],
                    totals["files"],
                    totals["dirs"],
                    totals["errors"],
                    error,
                    json.dumps(result.error_samples),
                    1 if result.truncated_folder_stats else 0,
                    progress.scan_id,
                ),
            )
            db.executemany(
                "INSERT INTO scan_roots(scan_id, root_id, label, path, bytes, files, dirs) "
                "VALUES(?,?,?,?,?,?,?)",
                [
                    (
                        progress.scan_id,
                        root["id"],
                        root["label"],
                        root["path"],
                        root["bytes"],
                        root["files"],
                        root["dirs"],
                    )
                    for root in result.roots
                ],
            )
            db.executemany(
                "INSERT INTO folder_stats(scan_id, root_id, path, depth, bytes, files, dirs) "
                "VALUES(?,?,?,?,?,?,?)",
                [
                    (
                        progress.scan_id,
                        folder.root_id,
                        folder.path,
                        folder.depth,
                        folder.bytes,
                        folder.files,
                        folder.dirs,
                    )
                    for folder in result.folders
                ],
            )
            db.executemany(
                "INSERT INTO largest_files(scan_id, root_id, path, bytes, modified_at) "
                "VALUES(?,?,?,?,?)",
                [
                    (
                        progress.scan_id,
                        item["root_id"],
                        item["path"],
                        item["bytes"],
                        item["modified_at"],
                    )
                    for item in result.largest_files
                ],
            )
            db.executemany(
                "INSERT INTO extension_stats(scan_id, extension, bytes, files) VALUES(?,?,?,?)",
                [
                    (progress.scan_id, item["extension"], item["bytes"], item["files"])
                    for item in result.extensions
                ],
            )
            # Keep history useful without letting the database grow forever.
            db.execute(
                "DELETE FROM scans WHERE id NOT IN "
                "(SELECT id FROM scans ORDER BY id DESC LIMIT ?)",
                (RETAIN_SCANS,),
            )
        # Publish completion only after history is committed, so a client
        # that sees "completed" can immediately read the summary.
        progress.finished_at = finished_at
        progress.error = error
        progress.current_path = None
        progress.status = status

    # ------------------------------------------------------------------
    # Scanning
    # ------------------------------------------------------------------

    def start_scan(self, root_ids: list[str] | None) -> tuple[int, dict[str, Any]]:
        roots = self.discover_roots()
        by_id = {root.id: root for root in roots}
        if root_ids:
            unknown = [root_id for root_id in root_ids if root_id not in by_id]
            if unknown:
                return 400, {"error": f"Unknown root id(s): {', '.join(unknown)}"}
            selected = [by_id[root_id] for root_id in root_ids]
        else:
            selected = roots
        if not selected:
            return 400, {
                "error": "No shared folders were found. Grant the Storage Lens "
                "application user read-only access to a shared folder in TOS, "
                "then reload this page."
            }

        with self._scan_lock:
            if self._progress is not None and self._progress.status == "running":
                return 409, {
                    "error": "A scan is already running.",
                    "scan": self._progress.as_dict(),
                }
            started_at = utc_now()
            selected_ids = [root.id for root in selected]
            scan_id = self._create_scan(selected_ids, started_at)
            progress = ScanProgress(
                scan_id=scan_id,
                root_ids=selected_ids,
                started_at=started_at,
            )
            self._progress = progress
            self._cancel_requested.clear()

        thread = threading.Thread(
            target=self._scan_worker,
            args=(selected, progress),
            name=f"storage-lens-scan-{scan_id}",
            daemon=True,
        )
        thread.start()
        return 202, {"scan": progress.as_dict()}

    def _scan_worker(self, roots: list[Root], progress: ScanProgress) -> None:
        log("INFO", f"Scan {progress.scan_id} started for {len(roots)} root(s)")
        try:
            result = self.scan_roots(roots, progress)
            self._finish_scan(progress, result, None)
            log(
                "INFO",
                f"Scan {progress.scan_id} completed: {progress.files_seen} files, "
                f"{progress.bytes_seen} bytes, {progress.errors_count} errors",
            )
        except Exception as exc:  # keep the service alive after a bad scan
            log("ERROR", f"Scan {progress.scan_id} failed: {exc}")
            traceback.print_exc()
            try:
                self._finish_scan(progress, None, f"{type(exc).__name__}: {exc}")
            except Exception:
                progress.status = "failed"
                progress.finished_at = utc_now()
                progress.error = f"{type(exc).__name__}: {exc}"

    def scan_roots(self, roots: list[Root], progress: ScanProgress) -> ScanResult:
        folder_stats: dict[str, FolderStat] = {}
        root_totals: dict[str, dict[str, Any]] = {}
        extension_bytes: Counter[str] = Counter()
        extension_files: Counter[str] = Counter()
        largest: list[tuple[int, str, str, str | None]] = []
        error_samples: list[str] = []
        seen_hardlinks: set[tuple[int, int]] = set()
        truncated = False

        def record_error(path: Path | str, exc: OSError) -> None:
            progress.errors_count += 1
            if len(error_samples) < MAX_ERROR_SAMPLES:
                error_samples.append(f"{path}: {exc.strerror or exc}")

        def ensure_folder(root: Root, path: Path, depth: int) -> FolderStat | None:
            nonlocal truncated
            key = str(path)
            existing = folder_stats.get(key)
            if existing is not None:
                return existing
            if len(folder_stats) >= MAX_FOLDER_STATS:
                truncated = True
                return None
            stat = FolderStat(path=key, root_id=root.id, depth=depth)
            folder_stats[key] = stat
            return stat

        for root in roots:
            root_total = {
                "id": root.id,
                "label": root.label,
                "path": str(root.path),
                "bytes": 0,
                "files": 0,
                "dirs": 0,
            }
            root_totals[root.id] = root_total
            ensure_folder(root, root.path, 0)

            # Each stack item carries its ancestor chain so file sizes can
            # be accumulated into every containing folder in one pass.
            stack: list[tuple[Path, int, tuple[Path, ...]]] = [
                (root.path, 0, (root.path,))
            ]
            while stack:
                if self._cancel_requested.is_set():
                    raise RuntimeError("Scan cancelled")
                directory, depth, ancestors = stack.pop()
                progress.current_path = str(directory)
                try:
                    with os.scandir(directory) as iterator:
                        entries = list(iterator)
                except OSError as exc:
                    record_error(directory, exc)
                    continue

                for entry in entries:
                    path = Path(entry.path)
                    try:
                        is_symlink = entry.is_symlink()
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError as exc:
                        record_error(path, exc)
                        continue

                    if is_dir and not is_symlink:
                        if entry.name in SKIPPED_DIRECTORY_NAMES:
                            continue
                        progress.dirs_seen += 1
                        root_total["dirs"] += 1
                        child_ancestors = ancestors + (path,)
                        ensure_folder(root, path, depth + 1)
                        for ancestor in ancestors:
                            stat = folder_stats.get(str(ancestor))
                            if stat is not None:
                                stat.dirs += 1
                        stack.append((path, depth + 1, child_ancestors))
                        continue

                    # Files, symlinks, sockets, devices, and other leaf
                    # entries.  Symlink targets are never followed.
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        record_error(path, exc)
                        continue

                    size = int(info.st_size)
                    if info.st_nlink > 1 and not is_symlink:
                        identity = (int(info.st_dev), int(info.st_ino))
                        if identity in seen_hardlinks:
                            size = 0
                        else:
                            seen_hardlinks.add(identity)

                    progress.files_seen += 1
                    progress.bytes_seen += size
                    root_total["files"] += 1
                    root_total["bytes"] += size
                    for ancestor in ancestors:
                        stat = folder_stats.get(str(ancestor))
                        if stat is not None:
                            stat.bytes += size
                            stat.files += 1

                    extension = Path(entry.name).suffix.lower() or "(none)"
                    if extension in extension_bytes or len(extension_bytes) < MAX_EXTENSION_STATS:
                        extension_bytes[extension] += size
                        extension_files[extension] += 1

                    modified_at = datetime.fromtimestamp(
                        info.st_mtime, tz=timezone.utc
                    ).isoformat(timespec="seconds")
                    item = (size, str(path), root.id, modified_at)
                    if len(largest) < MAX_LARGEST_FILES:
                        heapq.heappush(largest, item)
                    elif size > largest[0][0]:
                        heapq.heapreplace(largest, item)

        folders = sorted(folder_stats.values(), key=lambda item: item.bytes, reverse=True)
        largest_files = [
            {
                "path": path,
                "root_id": root_id,
                "bytes": size,
                "modified_at": modified_at,
            }
            for size, path, root_id, modified_at in sorted(largest, reverse=True)
        ]
        extensions = [
            {
                "extension": extension,
                "bytes": extension_bytes[extension],
                "files": extension_files[extension],
            }
            for extension in sorted(
                extension_bytes, key=lambda ext: extension_bytes[ext], reverse=True
            )[:100]
        ]
        return ScanResult(
            totals={
                "bytes": progress.bytes_seen,
                "files": progress.files_seen,
                "dirs": progress.dirs_seen,
                "errors": progress.errors_count,
            },
            roots=list(root_totals.values()),
            folders=folders,
            largest_files=largest_files,
            extensions=extensions,
            error_samples=error_samples,
            truncated_folder_stats=truncated,
        )

    # ------------------------------------------------------------------
    # API data
    # ------------------------------------------------------------------

    def roots_payload(self) -> dict[str, Any]:
        return {
            "roots": [root.as_dict() for root in self.discover_roots()],
            "permission_hint": (
                "Storage Lens is read-only. In TOS, grant the "
                f"{APP_ID} application user read-only access to each shared "
                "folder you want to analyze, then reload this page."
            ),
        }

    def status_payload(self) -> dict[str, Any]:
        latest_id = None
        with self._db_lock, self._connect() as db:
            row = db.execute(
                "SELECT id FROM scans WHERE status='completed' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row is not None:
                latest_id = int(row["id"])
        return {
            "scan": self._progress.as_dict() if self._progress else None,
            "latest_scan_id": latest_id,
        }

    def _scan_row(self, db: sqlite3.Connection, scan_id: str | None) -> sqlite3.Row | None:
        if scan_id and scan_id != "latest":
            try:
                numeric_id = int(scan_id)
            except ValueError:
                return None
            return db.execute("SELECT * FROM scans WHERE id=?", (numeric_id,)).fetchone()
        return db.execute(
            "SELECT * FROM scans WHERE status='completed' ORDER BY id DESC LIMIT 1"
        ).fetchone()

    @staticmethod
    def _scan_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "status": row["status"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "root_ids": json.loads(row["root_ids_json"]),
            "bytes": int(row["total_bytes"]),
            "files": int(row["total_files"]),
            "dirs": int(row["total_dirs"]),
            "errors_count": int(row["errors_count"]),
            "error": row["error"],
            "error_samples": json.loads(row["error_samples_json"] or "[]"),
            "truncated_folder_stats": bool(row["truncated_folder_stats"]),
        }

    def summary_payload(self, scan_id: str | None) -> tuple[int, dict[str, Any]]:
        with self._db_lock, self._connect() as db:
            scan = self._scan_row(db, scan_id)
            if scan is None:
                return 404, {"error": "No completed scan is available yet."}
            sid = int(scan["id"])
            roots = [
                dict(row)
                for row in db.execute(
                    "SELECT root_id AS id, label, path, bytes, files, dirs "
                    "FROM scan_roots WHERE scan_id=? ORDER BY bytes DESC",
                    (sid,),
                )
            ]
            folders = [
                dict(row)
                for row in db.execute(
                    "SELECT path, root_id, bytes, files, dirs, depth "
                    "FROM folder_stats WHERE scan_id=? AND depth>0 "
                    "ORDER BY bytes DESC LIMIT 200",
                    (sid,),
                )
            ]
            largest = [
                dict(row)
                for row in db.execute(
                    "SELECT path, root_id, bytes, modified_at FROM largest_files "
                    "WHERE scan_id=? ORDER BY bytes DESC LIMIT 100",
                    (sid,),
                )
            ]
            extensions = [
                dict(row)
                for row in db.execute(
                    "SELECT extension, bytes, files FROM extension_stats "
                    "WHERE scan_id=? ORDER BY bytes DESC LIMIT 30",
                    (sid,),
                )
            ]
        scan_data = self._scan_dict(scan)
        return 200, {
            "scan": scan_data,
            "totals": {
                "bytes": scan_data["bytes"],
                "files": scan_data["files"],
                "dirs": scan_data["dirs"],
                "errors": scan_data["errors_count"],
            },
            "roots": roots,
            "folders": folders,
            "largest_files": largest,
            "extensions": extensions,
        }

    def history_payload(self) -> dict[str, Any]:
        with self._db_lock, self._connect() as db:
            rows = db.execute(
                "SELECT * FROM scans ORDER BY id DESC LIMIT ?", (RETAIN_SCANS,)
            ).fetchall()
            scans = [self._scan_dict(row) for row in rows]
            completed = [scan for scan in scans if scan["status"] == "completed"]
            growth: list[dict[str, Any]] = []
            compared = None
            if len(completed) >= 2:
                current, previous = completed[0], completed[1]
                common_roots = set(current["root_ids"]) & set(previous["root_ids"])
                if common_roots:
                    compared = {
                        "current_scan_id": current["id"],
                        "previous_scan_id": previous["id"],
                    }
                    placeholders = ",".join("?" for _ in common_roots)
                    query = f"""
                        SELECT cur.path AS path, cur.root_id AS root_id,
                               cur.bytes - COALESCE(prev.bytes, 0) AS bytes_delta,
                               cur.bytes AS current_bytes,
                               COALESCE(prev.bytes, 0) AS previous_bytes
                        FROM folder_stats cur
                        LEFT JOIN folder_stats prev
                          ON prev.scan_id=? AND prev.path=cur.path
                        WHERE cur.scan_id=? AND cur.depth>0
                          AND cur.root_id IN ({placeholders})
                        ORDER BY bytes_delta DESC
                        LIMIT 100
                    """
                    growth = [
                        dict(row)
                        for row in db.execute(
                            query,
                            (previous["id"], current["id"], *sorted(common_roots)),
                        )
                        if int(row["bytes_delta"]) != 0
                    ]
        return {"scans": scans, "growth": growth, "compared": compared}


def parse_cookie_header(value: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in value.split(";"):
        if "=" not in part:
            continue
        key, item = part.split("=", 1)
        cookies[key.strip()] = item.strip()
    return cookies


def valid_tos_auth(headers: Any) -> bool:
    """Validate the TOS proxy authentication channel.

    The platform proxy is responsible for validating the TOS session.  The
    application-side requirement from the TOS guide is that both the
    Cookie header (carrying TMSESSNAME and X-Csrf-Token) and the separate
    X-Csrf-Token header are present and agree.
    """
    cookie = headers.get("Cookie", "")
    csrf = headers.get("X-Csrf-Token", "")
    if not cookie or not csrf:
        return False
    cookies = parse_cookie_header(cookie)
    return bool(cookies.get("TMSESSNAME")) and cookies.get("X-Csrf-Token") == csrf


class RequestHandler(BaseHTTPRequestHandler):
    server_version = f"StorageLens/{VERSION}"
    protocol_version = "HTTP/1.1"

    # Set by make_handler().
    lens: StorageLens
    webui_dir: Path
    require_tos_auth: bool

    def address_string(self) -> str:
        # Unix-socket clients have no IP address; BaseHTTPRequestHandler
        # would otherwise fail while logging the first response.
        if isinstance(self.client_address, (tuple, list)) and self.client_address:
            return str(self.client_address[0])
        return "unix-socket"

    def log_message(self, format: str, *args: Any) -> None:
        log("INFO", f"{self.address_string()} {format % args}")

    def do_GET(self) -> None:
        self._handle()

    def do_POST(self) -> None:
        self._handle()

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._send_common_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers", "Content-Type, X-Csrf-Token, Cookie"
        )
        self.send_header("Access-Control-Allow-Credentials", "true")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_common_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_common_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _route(self) -> tuple[str, dict[str, list[str]]]:
        parsed = urlparse(self.path)
        path = parsed.path
        for prefix in (f"/v2/proxy/{APP_ID}", f"/{APP_ID}"):
            if path == prefix:
                path = "/"
                break
            if path.startswith(prefix + "/"):
                path = path[len(prefix) :]
                break
        return path, parse_qs(parsed.query)

    def _authorized(self) -> bool:
        return not self.require_tos_auth or valid_tos_auth(self.headers)

    def _handle(self) -> None:
        route, query = self._route()
        try:
            if route == "/health" and self.command == "GET":
                self._send_json(200, {"status": "ok", "version": VERSION})
                return

            api_routes = {"/roots", "/scan", "/status", "/summary", "/history"}
            if route in api_routes:
                if not self._authorized():
                    self._send_json(
                        401,
                        {
                            "error": "TOS authentication is required. Reload the "
                            "application from the TOS desktop."
                        },
                    )
                    return
                self._handle_api(route, query)
                return

            if self.command == "GET" and route in {
                "/",
                "/index.html",
                "/app.js",
                "/styles.css",
            }:
                self._serve_static(route)
                return

            self._send_json(404, {"error": "Not found"})
        except BrokenPipeError:
            return
        except Exception as exc:
            log("ERROR", f"Request failed: {exc}")
            traceback.print_exc()
            try:
                self._send_json(500, {"error": "Internal server error"})
            except Exception:
                pass

    def _handle_api(self, route: str, query: dict[str, list[str]]) -> None:
        if route == "/roots" and self.command == "GET":
            self._send_json(200, self.lens.roots_payload())
        elif route == "/status" and self.command == "GET":
            self._send_json(200, self.lens.status_payload())
        elif route == "/summary" and self.command == "GET":
            scan_id = query.get("scan_id", ["latest"])[0]
            status, payload = self.lens.summary_payload(scan_id)
            self._send_json(status, payload)
        elif route == "/history" and self.command == "GET":
            self._send_json(200, self.lens.history_payload())
        elif route == "/scan" and self.command == "POST":
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length > 64 * 1024:
                self._send_json(413, {"error": "Request body too large"})
                return
            raw = self.rfile.read(length) if length else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "Request body must be JSON"})
                return
            root_ids = payload.get("root_ids")
            if root_ids is not None and (
                not isinstance(root_ids, list)
                or not all(isinstance(item, str) for item in root_ids)
            ):
                self._send_json(400, {"error": "root_ids must be a list of strings"})
                return
            status, result = self.lens.start_scan(root_ids)
            self._send_json(status, result)
        else:
            self._send_json(405, {"error": "Method not allowed"})

    def _serve_static(self, route: str) -> None:
        filename = "index.html" if route in {"/", "/index.html"} else route.lstrip("/")
        path = self.webui_dir / filename
        if not path.is_file():
            self._send_json(404, {"error": "WebUI file not found"})
            return
        body = path.read_bytes()
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type.endswith("javascript"):
            content_type += "; charset=utf-8"
        self.send_response(200)
        self._send_common_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def make_handler(
    lens: StorageLens, webui_dir: Path, require_tos_auth: bool
) -> type[RequestHandler]:
    class Handler(RequestHandler):
        pass

    Handler.lens = lens
    Handler.webui_dir = webui_dir
    Handler.require_tos_auth = require_tos_auth
    return Handler


class ThreadingUnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: str, handler: type[RequestHandler]) -> None:
        self.server_name = "storage-lens"
        self.server_port = 0
        super().__init__(address, handler)


class ThreadingTCPHTTPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], handler: type[RequestHandler]) -> None:
        self.server_name = address[0]
        self.server_port = address[1]
        super().__init__(address, handler)
        self.server_port = int(self.server_address[1])


def configured_roots_from_env(value: str | None) -> list[Path]:
    if not value:
        return []
    return [Path(item) for item in value.split(os.pathsep) if item]


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=f"{APP_NAME} {VERSION}")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(os.environ.get("STORAGE_LENS_DATA_DIR", DEFAULT_DATA_DIR)),
    )
    parser.add_argument(
        "--socket",
        type=Path,
        default=Path(os.environ.get("STORAGE_LENS_SOCKET", DEFAULT_SOCKET_PATH)),
        help="Unix socket path for TOS platform proxy mode",
    )
    parser.add_argument(
        "--http-host",
        default=os.environ.get("STORAGE_LENS_HTTP_HOST"),
        help="Serve HTTP on this host instead of the Unix socket (local testing)",
    )
    parser.add_argument(
        "--http-port",
        type=int,
        default=int(os.environ.get("STORAGE_LENS_HTTP_PORT", "18126")),
    )
    parser.add_argument(
        "--webui-dir",
        type=Path,
        default=Path(os.environ.get("STORAGE_LENS_WEBUI_DIR", DEFAULT_WEBUI_DIR)),
    )
    parser.add_argument(
        "--roots",
        default=os.environ.get("STORAGE_LENS_ROOTS"),
        help=f"Scan roots separated by {os.pathsep!r}; default is TOS shared folders",
    )
    parser.add_argument(
        "--require-tos-auth",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Require TOS Cookie + X-Csrf-Token headers (default: socket mode only)",
    )
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    args = build_arg_parser().parse_args(list(argv) if argv is not None else None)
    lens = StorageLens(
        data_dir=args.data_dir,
        configured_roots=configured_roots_from_env(args.roots),
    )
    require_auth = (
        args.require_tos_auth
        if args.require_tos_auth is not None
        else args.http_host is None
    )
    handler = make_handler(lens, args.webui_dir, require_auth)

    if args.http_host:
        server: socketserver.BaseServer = ThreadingTCPHTTPServer(
            (args.http_host, args.http_port), handler
        )
        log("INFO", f"{APP_NAME} {VERSION} listening on http://{args.http_host}:{args.http_port}")
    else:
        args.socket.parent.mkdir(parents=True, exist_ok=True)
        try:
            args.socket.unlink()
        except FileNotFoundError:
            pass
        server = ThreadingUnixHTTPServer(str(args.socket), handler)
        os.chmod(args.socket, 0o660)
        log("INFO", f"{APP_NAME} {VERSION} listening on {args.socket}")

    def stop(signum: int, _frame: Any) -> None:
        log("INFO", f"Received signal {signum}; shutting down")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        if not args.http_host:
            try:
                args.socket.unlink()
            except FileNotFoundError:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
