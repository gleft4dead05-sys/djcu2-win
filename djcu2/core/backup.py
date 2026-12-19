"""Timestamped backup management for target DJ libraries and databases."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from typing import Optional

from djcu2.core.model import FormatId
from djcu2.core.platform_paths import app_data_dir


@dataclass
class BackupEntry:
    """Metadata describing a stored backup snapshot."""

    backup_id: str
    backup_path: str
    original_path: str
    format_name: str
    created_at: str
    is_directory: bool
    size_bytes: int


def default_backup_root() -> Path:
    """Return the default backup root under the platform app data directory (or DJCU2_BACKUP_DIR)."""
    env_override = (os.environ.get("DJCU2_BACKUP_DIR") or "").strip()
    if env_override:
        return Path(env_override).expanduser()
    return app_data_dir() / "backups"


def _compute_size(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    total = 0
    for item in path.rglob("*"):
        if item.is_file():
            total += item.stat().st_size
    return total


class BackupManager:
    """Creates, lists, and restores timestamped backups of files or directories."""

    MANIFEST_NAME = "djcu2_backup_manifest.json"

    def __init__(self, backup_dir: Optional[str] = None) -> None:
        self.backup_root = Path(backup_dir) if backup_dir else default_backup_root()

    def create_backup(
        self,
        target_path: str,
        format_id: Optional[FormatId] = None,
    ) -> Optional[str]:
        """Create a timestamped backup of target_path if it exists; return backup path or None."""
        src = Path(target_path)
        if not src.exists():
            return None

        self.backup_root.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y%m%d_%H%M%S_%f")
        short_hash = hashlib.sha1(str(src.resolve()).encode("utf-8")).hexdigest()[:8]
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", src.name).strip("_") or "target"
        fmt_prefix = format_id.value if format_id else "backup"
        snapshot_dir = self.backup_root / f"{stamp}_{fmt_prefix}_{safe_name}_{short_hash}"
        snapshot_dir.mkdir(parents=True, exist_ok=True)

        payload_name = src.name or "payload"
        payload_dest = snapshot_dir / payload_name
        is_dir = src.is_dir()
        if is_dir:
            shutil.copytree(src, payload_dest)
        else:
            shutil.copy2(src, payload_dest)

        manifest = {
            "backup_id": snapshot_dir.name,
            "original_path": str(src),
            "format_name": format_id.value if format_id else "",
            "created_at": now.isoformat(),
            "is_directory": is_dir,
            "payload_name": payload_name,
            "size_bytes": _compute_size(payload_dest),
        }
        (snapshot_dir / self.MANIFEST_NAME).write_text(
            json.dumps(manifest, indent=2), encoding="utf-8"
        )
        return str(snapshot_dir)

    def list_backups(self) -> list[BackupEntry]:
        """Return all stored backups sorted newest first."""
        if not self.backup_root.exists():
            return []
        entries: list[BackupEntry] = []
        for child in self.backup_root.iterdir():
            if not child.is_dir():
                continue
            manifest_path = child / self.MANIFEST_NAME
            if not manifest_path.exists():
                continue
            try:
                data = json.loads(manifest_path.read_text(encoding="utf-8"))
                entries.append(
                    BackupEntry(
                        backup_id=data.get("backup_id", child.name),
                        backup_path=str(child),
                        original_path=data["original_path"],
                        format_name=data.get("format_name", ""),
                        created_at=data.get("created_at", ""),
                        is_directory=bool(data.get("is_directory", False)),
                        size_bytes=int(data.get("size_bytes", 0)),
                    )
                )
            except (OSError, KeyError, ValueError):
                continue
        entries.sort(key=lambda e: e.created_at, reverse=True)
        return entries

    def restore_backup(self, backup_path: str, restore_to: Optional[str] = None) -> str:
        """Restore a backup snapshot to its original location or restore_to."""
        snap_dir = Path(backup_path)
        manifest_path = snap_dir / self.MANIFEST_NAME
        if not manifest_path.exists():
            raise FileNotFoundError(f"Backup manifest not found in {backup_path}")
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        payload_src = snap_dir / data["payload_name"]
        if not payload_src.exists():
            raise FileNotFoundError(f"Backup payload missing: {payload_src}")

        dest = Path(restore_to) if restore_to else Path(data["original_path"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        if data.get("is_directory", False):
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(payload_src, dest)
        else:
            shutil.copy2(payload_src, dest)
        return str(dest)

    def delete_backup(self, backup_path: str) -> bool:
        """Delete a stored backup snapshot directory."""
        snap_dir = Path(backup_path)
        if snap_dir.exists() and snap_dir.is_dir() and (snap_dir / self.MANIFEST_NAME).exists():
            shutil.rmtree(snap_dir)
            return True
        return False
