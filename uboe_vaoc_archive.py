"""Persistent snapshot archive for automatic VAOC."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import pathlib
import re
import shutil
import stat
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any


class ArchiveError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SnapshotArchive:
    def __init__(self, directory: pathlib.Path, credentials: pathlib.Path | None = None,
                 prune_uploaded: bool = True):
        self.directory = directory.expanduser()
        self.credentials = credentials.expanduser() if credentials is not None else None
        self.backend = "nextcloud" if self.credentials is not None else "local"
        self.prune_uploaded = prune_uploaded and self.backend == "nextcloud"
        self.error: str | None = None
        self.pending = 0
        self.incomplete = 0
        self.wake = asyncio.Event()
        self.task: asyncio.Task | None = None

    def _write(self, path: pathlib.Path, data: bytes):
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())

    def _ensure_directory(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.directory.stat().st_mode & 0o077:
            raise ArchiveError("Snapshot archive directory must be private")

    def _store(self, image: bytes, metadata: dict[str, Any]):
        self._ensure_directory()
        name = uuid.uuid4().hex
        staging = self.directory / f".{name}.partial"
        staging.mkdir(mode=0o700)
        extension = ".jpg" if image.startswith(b"\xff\xd8\xff") else ".bin"
        record = {
            **metadata,
            "id": name,
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "image_file": f"image{extension}",
            "sha256": hashlib.sha256(image).hexdigest(),
        }
        self._write(staging / "record.json", json.dumps(record, sort_keys=True).encode("utf-8"))
        self._write(staging / record["image_file"], image)
        staging.rename(self.directory / name)

    async def store(self, image: bytes, metadata: dict[str, Any]):
        await asyncio.to_thread(self._store, image, metadata)
        if self.backend == "nextcloud":
            self.pending += 1
            self.wake.set()

    def _credentials(self):
        if self.credentials is None:
            raise ArchiveError("Nextcloud credentials are not configured")
        info = self.credentials.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise ArchiveError("Nextcloud credential file must be a private regular file")
        with self.credentials.open(encoding="utf-8") as file:
            data = json.load(file)
        if not isinstance(data, dict):
            raise ArchiveError("Nextcloud credential file must contain an object")
        url = data.get("share_url")
        password = data.get("share_password", "")
        if not isinstance(url, str) or not isinstance(password, str):
            raise ArchiveError("Nextcloud share URL and password must be strings")
        parsed = urllib.parse.urlsplit(url)
        parts = parsed.path.strip("/").split("/")
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or len(parts) != 2 or parts[0] != "s"
                or not re.fullmatch(r"[A-Za-z0-9]+", parts[1])):
            raise ArchiveError("Nextcloud share URL must be an HTTPS public share URL")
        base = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "/public.php/webdav/", "", ""))
        auth = base64.b64encode(f"{parts[1]}:{password}".encode()).decode("ascii")
        return base, {"Authorization": f"Basic {auth}", "X-Requested-With": "XMLHttpRequest"}

    def _pending_records(self):
        self._ensure_directory()
        return sorted(p for p in self.directory.iterdir()
                      if p.is_dir() and re.fullmatch(r"[0-9a-f]{32}", p.name)
                      and not (p / "uploaded").exists())

    def _recover_partial_records(self):
        self._ensure_directory()
        incomplete = 0
        for directory in self.directory.iterdir():
            if not directory.is_dir() or not re.fullmatch(r"\.[0-9a-f]{32}\.partial", directory.name):
                continue
            name = directory.name[1:33]
            try:
                record = json.loads((directory / "record.json").read_bytes())
                image_name = record["image_file"]
                if image_name not in ("image.jpg", "image.bin") or record["id"] != name:
                    raise ArchiveError("Invalid partial snapshot record")
                image = (directory / image_name).read_bytes()
                if hashlib.sha256(image).hexdigest() != record["sha256"]:
                    raise ArchiveError("Partial snapshot checksum mismatch")
                directory.rename(self.directory / name)
            except (OSError, ValueError, TypeError, KeyError, ArchiveError):
                incomplete += 1
                logging.error("VAOC snapshot archive has an incomplete record: %s", directory)
        return incomplete

    def _sync(self, records: list[pathlib.Path]):
        if not records:
            return
        base, headers = self._credentials()
        opener = urllib.request.build_opener(NoRedirect)
        for directory in records:
            record_bytes = (directory / "record.json").read_bytes()
            record = json.loads(record_bytes)
            image_name = record["image_file"]
            if image_name not in ("image.jpg", "image.bin") or record["id"] != directory.name:
                raise ArchiveError("Invalid snapshot archive record")
            image = (directory / image_name).read_bytes()
            if hashlib.sha256(image).hexdigest() != record["sha256"]:
                raise ArchiveError("Snapshot archive checksum mismatch")
            for name, body in ((directory.name + pathlib.Path(image_name).suffix, image),
                               (directory.name + ".json", record_bytes)):
                url = base + urllib.parse.quote(name, safe="")
                request = urllib.request.Request(
                    url, data=body, method="PUT",
                    headers={**headers, "Content-Type": "application/octet-stream", "If-None-Match": "*"},
                )
                try:
                    with opener.open(request, timeout=30):
                        pass
                except urllib.error.HTTPError as exc:
                    if exc.code != 412:
                        raise
                with opener.open(urllib.request.Request(url, headers=headers), timeout=30) as response:
                    if hashlib.sha256(response.read()).digest() != hashlib.sha256(body).digest():
                        raise ArchiveError("Nextcloud snapshot checksum mismatch")
            self._write(directory / "uploaded", b"verified\n")
            if self.prune_uploaded:
                # The upload was verified by reading it back and comparing
                # checksums, so the local copy is no longer needed.
                shutil.rmtree(directory, ignore_errors=True)

    async def _run(self):
        while True:
            self.wake.clear()
            try:
                records = await asyncio.to_thread(self._pending_records)
                self.pending = len(records)
                await asyncio.to_thread(self._sync, records)
                self.pending = len(await asyncio.to_thread(self._pending_records))
                self.error = None
            except (OSError, ValueError, TypeError, KeyError, ArchiveError) as exc:
                detail = f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__
                message = f"Snapshot upload pending ({detail})"
                if message != self.error:
                    logging.warning("VAOC %s", message)
                self.error = message
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=60)
            except asyncio.TimeoutError:
                pass

    async def start(self):
        self.incomplete = await asyncio.to_thread(self._recover_partial_records)
        if self.backend == "nextcloud":
            self.task = asyncio.create_task(self._run())
            self.task.add_done_callback(self._worker_done)

    def _worker_done(self, task: asyncio.Task):
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            self.error = "Snapshot uploader stopped unexpectedly"
            logging.error("VAOC snapshot uploader stopped: %s", type(error).__name__)

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
