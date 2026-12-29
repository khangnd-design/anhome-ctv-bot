"""Encrypted, bounded state snapshots. Hub uploads contain no plaintext state."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import shutil
import sqlite3
import tarfile
import tempfile
import threading
from contextlib import closing
from pathlib import Path, PurePosixPath, PureWindowsPath

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from huggingface_hub import HfApi, hf_hub_download
from huggingface_hub.errors import RemoteEntryNotFoundError

from app.config import settings

logger = logging.getLogger(__name__)
SNAPSHOT = "state_snapshot.tar.gz.enc"
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
MAX_RESTORE_BYTES = 4 * 1024 * 1024 * 1024
_sync_lock = threading.Lock()
_cache_dirs = {"cache", "code cache", "gpucache", "grshadercache", "shadercache", "cachestorage"}
_lock_files = {"singletonlock", "singletonsocket", "singletoncookie", "lock", "lockfile", "devtoolsactiveport"}


class StateSyncError(RuntimeError):
    """Only fixed, secret-free messages may cross the cloud boundary."""


def cloud_state_configured() -> bool:
    return bool(settings.hf_token and settings.hf_state_dataset_repo and settings.state_encryption_key)


def _fernet(secret: str, salt: bytes) -> Fernet:
    if not secret:
        raise StateSyncError("State encryption key is required.")
    try:
        return Fernet(secret.encode())
    except (ValueError, TypeError):
        kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=1_200_000)
        return Fernet(base64.urlsafe_b64encode(kdf.derive(secret.encode())))


def encrypt_archive(data: bytes, secret: str) -> bytes:
    if len(data) > MAX_ARCHIVE_BYTES:
        raise StateSyncError("Snapshot exceeds the encrypted archive size limit.")
    salt = os.urandom(16)
    return b"ANHOME1\0" + salt + _fernet(secret, salt).encrypt(data)


def _decrypt_archive(data: bytes, secret: str) -> bytes:
    if len(data) > MAX_ARCHIVE_BYTES * 2 or not data.startswith(b"ANHOME1\0"):
        raise StateSyncError("Invalid encrypted snapshot format or size.")
    try:
        return _fernet(secret, data[8:24]).decrypt(data[24:])
    except (InvalidToken, ValueError, TypeError):
        raise StateSyncError("Cannot decrypt snapshot. Check the state encryption key.") from None


def _profile_excluded(path: Path) -> bool:
    return any(part.casefold() in _cache_dirs for part in path.parts) or (
        path.name.casefold() in _lock_files or path.suffix.lower() == ".log"
    )


def _sqlite_copy(source: Path, destination: Path) -> None:
    # SQLite backup includes committed WAL data while the source remains online.
    with (
        closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)) as original,
        closing(sqlite3.connect(destination)) as copied,
    ):
        original.backup(copied, pages=256, sleep=0.05)
        if copied.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise StateSyncError("SQLite snapshot validation failed.")


def create_encrypted_snapshot(data_dir: Path, destination: Path, secret: str) -> None:
    root = data_dir.resolve()
    db = root / "anhome_bot.db"
    if not db.is_file() or db.is_symlink():
        raise StateSyncError("No local SQLite database to back up.")
    with tempfile.TemporaryDirectory(prefix=".cloud-backup-", dir=root.parent) as temp:
        staging = Path(temp)
        _sqlite_copy(db, staging / "anhome_bot.db")
        with tarfile.open(staging / "snapshot.tar.gz", "w:gz") as archive:
            archive.add(staging / "anhome_bot.db", arcname="anhome_bot.db")
            manifest = json.dumps({"images_dir": str(root / "images"), "version": 1}).encode()
            member = tarfile.TarInfo("state_manifest.json")
            member.size = len(manifest)
            archive.addfile(member, io.BytesIO(manifest))
            for directory in ("images", "browser_profiles"):
                source = root / directory
                if source.is_symlink():
                    raise StateSyncError("State directories must not be symbolic links.")
                for base, dirs, files in os.walk(source, followlinks=False):
                    current = Path(base)
                    dirs[:] = [name for name in dirs if not (current / name).is_symlink() and (
                        directory != "browser_profiles" or not _profile_excluded((current / name).relative_to(source))
                    )]
                    for name in files:
                        path = current / name
                        if path.is_symlink() or not path.is_file():
                            continue
                        if directory == "browser_profiles" and _profile_excluded(path.relative_to(source)):
                            continue
                        try:
                            archive.add(path, arcname=path.relative_to(root).as_posix(), recursive=False)
                        except FileNotFoundError:
                            # Chromium can remove temporary files during an online snapshot.
                            logger.info("A browser temporary file disappeared during backup.")
        compressed = staging / "snapshot.tar.gz"
        if compressed.stat().st_size > MAX_ARCHIVE_BYTES:
            raise StateSyncError("Snapshot exceeds the encrypted archive size limit.")
        destination.write_bytes(encrypt_archive(compressed.read_bytes(), secret))


def _rebase_images(db_path: Path, old_root: str, new_root: Path) -> None:
    """Rebase Windows image references in the restored copy, leaving source DB intact."""
    with closing(sqlite3.connect(db_path)) as db, db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ("rooms", "post_queue"):
            if table not in tables:
                continue
            for key, raw in db.execute(f"SELECT id, image_paths_json FROM {table}").fetchall():
                paths = json.loads(raw or "[]")
                converted = []
                for value in paths:
                    old = PureWindowsPath(old_root) if "\\" in old_root else PurePosixPath(old_root)
                    original = type(old)(value)
                    try:
                        relative = original.relative_to(old)
                    except ValueError:
                        converted.append(value)
                        continue
                    if ".." in relative.parts:
                        raise StateSyncError("Unsafe image reference in snapshot.")
                    converted.append(str(new_root.joinpath(*relative.parts)))
                db.execute(f"UPDATE {table} SET image_paths_json=? WHERE id=?", (json.dumps(converted), key))


def restore_encrypted_snapshot(source: Path, data_dir: Path, secret: str) -> None:
    if source.stat().st_size > MAX_ARCHIVE_BYTES * 2:
        raise StateSyncError("Snapshot exceeds the encrypted archive size limit.")
    decoded = _decrypt_archive(source.read_bytes(), secret)
    if data_dir.is_symlink():
        raise StateSyncError("State directories must not be symbolic links.")
    root = data_dir.resolve()
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".cloud-restore-", dir=root.parent) as temp:
        stage = Path(temp)
        try:
            with tarfile.open(fileobj=io.BytesIO(decoded), mode="r:gz") as archive:
                members = archive.getmembers()
                total = 0
                seen = set()
                for member in members:
                    path = PurePosixPath(member.name)
                    parts = member.name.split("/")
                    if (
                        not member.name or path.is_absolute() or ".." in parts
                        or any(c in member.name for c in ("\\", ":", "\0"))
                        or path.parts[0] not in {"anhome_bot.db", "images", "browser_profiles", "state_manifest.json"}
                        or not (member.isfile() or member.isdir()) or member.name in seen
                        or (path.parts[0] in {"anhome_bot.db", "state_manifest.json"} and len(path.parts) != 1)
                    ):
                        raise StateSyncError("Unsafe archive entry rejected.")
                    seen.add(member.name)
                    total += member.size
                    if total > MAX_RESTORE_BYTES or len(members) > 100_000:
                        raise StateSyncError("Snapshot exceeds the restore size limit.")
                    target = root.joinpath(*path.parts)
                    if any(p.is_symlink() for p in [target, *target.parents] if p != root.parent):
                        raise StateSyncError("Restore target contains a symbolic link.")
                # Validate every entry before creating any restored files.
                for member in members:
                    target = stage / member.name
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        stream = archive.extractfile(member)
                        if stream is None:
                            raise StateSyncError("Invalid archive file.")
                        with stream, target.open("wb") as output:
                            shutil.copyfileobj(stream, output)
            db_path = stage / "anhome_bot.db"
            if not db_path.is_file():
                raise StateSyncError("Snapshot does not contain a database.")
            with closing(sqlite3.connect(db_path)) as db:
                if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    raise StateSyncError("Restored database validation failed.")
            manifest = stage / "state_manifest.json"
            if manifest.is_file():
                _rebase_images(db_path, json.loads(manifest.read_text())["images_dir"], root / "images")
            root.mkdir(parents=True, exist_ok=True)
            for directory in ("images", "browser_profiles"):
                if (stage / directory).exists():
                    shutil.copytree(stage / directory, root / directory, dirs_exist_ok=True)
            # The DB becomes visible only after decryption, validation and media copies succeed.
            # Keep the final temporary DB on the target filesystem. /app/data may
            # be a separate Docker volume, where renaming from /app raises EXDEV.
            descriptor, temporary = tempfile.mkstemp(prefix=".restore-db-", dir=root)
            os.close(descriptor)
            try:
                shutil.copyfile(db_path, temporary)
                os.replace(temporary, root / "anhome_bot.db")
            finally:
                Path(temporary).unlink(missing_ok=True)
            # Startup/maintenance restore has no open DB handles. Old WAL/rollback
            # journals must never be replayed over the newly restored database.
            for suffix in ("-wal", "-shm", "-journal"):
                (root / ("anhome_bot.db" + suffix)).unlink(missing_ok=True)
        except (tarfile.TarError, sqlite3.Error, ValueError, KeyError, TypeError, OSError):
            raise StateSyncError("Snapshot validation or restore failed.") from None


def _private_api() -> HfApi:
    api = HfApi(token=settings.hf_token)
    api.create_repo(repo_id=settings.hf_state_dataset_repo, repo_type="dataset", private=True, exist_ok=True)
    info = api.repo_info(repo_id=settings.hf_state_dataset_repo, repo_type="dataset")
    if not info.private:
        raise StateSyncError("The state dataset must be private.")
    return api


def _backup() -> dict:
    with _sync_lock:
        try:
            api = _private_api()
            with tempfile.TemporaryDirectory(prefix=".cloud-upload-", dir=settings.data_dir.parent) as temp:
                encrypted = Path(temp) / SNAPSHOT
                create_encrypted_snapshot(settings.data_dir, encrypted, settings.state_encryption_key)
                api.upload_file(path_or_fileobj=str(encrypted), path_in_repo=SNAPSHOT,
                                repo_id=settings.hf_state_dataset_repo, repo_type="dataset",
                                commit_message="Encrypted state snapshot")
            return {"status": "ok", "message": "Đã sao lưu trạng thái được mã hóa lên Cloud."}
        except Exception:  # noqa: BLE001 -- redact third-party HTTP errors at this boundary
            # Hub/HTTP exceptions can contain request headers, URLs or tokens.
            raise StateSyncError("Cloud backup failed. Check private dataset access and configuration.") from None


async def backup_state_to_hf() -> dict:
    if not cloud_state_configured():
        return {"status": "disabled", "message": "Chưa cấu hình đủ thông tin sao lưu Cloud."}
    return await asyncio.to_thread(_backup)


def _restore(force: bool) -> dict:
    with _sync_lock:
        if (settings.data_dir / "anhome_bot.db").exists() and not force:
            return {"status": "skipped"}
        try:
            _private_api()
            with tempfile.TemporaryDirectory(prefix=".cloud-download-", dir=settings.data_dir.parent) as temp:
                try:
                    source = hf_hub_download(repo_id=settings.hf_state_dataset_repo, filename=SNAPSHOT,
                                             repo_type="dataset", token=settings.hf_token, local_dir=temp)
                except RemoteEntryNotFoundError:
                    return {"status": "empty"}
                restore_encrypted_snapshot(Path(source), settings.data_dir, settings.state_encryption_key)
            return {"status": "restored"}
        except Exception:  # noqa: BLE001 -- redact third-party HTTP errors at this boundary
            raise StateSyncError("Cloud restore failed. Startup stopped to protect remote state.") from None


async def restore_state_from_hf(*, force: bool = False) -> dict:
    if not cloud_state_configured():
        return {"status": "disabled"}
    return await asyncio.to_thread(_restore, force)
