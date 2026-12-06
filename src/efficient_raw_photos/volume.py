"""Validate identity before opening an existing archive directory on macOS."""
from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path
from typing import Callable, Dict, Any

from .model import SafetyError


def disk_info(path: Path) -> Dict[str, Any]:
    result = subprocess.run(["/usr/sbin/diskutil", "info", "-plist", str(path)],
                            check=True, capture_output=True, timeout=15)
    return plistlib.loads(result.stdout)


class ExternalVolume:
    def __init__(self, mount: Path, volume_uuid: str, archive_name: str,
                 probe: Callable[[Path], Dict[str, Any]] = disk_info):
        if not mount.is_absolute() or mount == Path("/"):
            raise SafetyError("An absolute external mount is required")
        if not archive_name or archive_name in (".", "..") or "/" in archive_name:
            raise SafetyError("Archive must be a direct child of the mount")
        if not volume_uuid:
            raise SafetyError("Volume UUID is required")
        self.mount, self.uuid, self.name, self.probe = mount, volume_uuid, archive_name, probe

    def check(self) -> None:
        info = self.probe(self.mount)
        if (info.get("VolumeUUID", "").lower() != self.uuid.lower()
                or info.get("Internal") is not False
                or info.get("MountPoint") != str(self.mount)
                or not os.path.ismount(self.mount)
                or self.mount.resolve() != self.mount):
            raise SafetyError("Expected external volume is not mounted")

    def open_archive(self) -> int:
        """Pin a directory on the verified device, never mkdir a mount fallback.

        Open relative to the mount fd and refuse symlinks. Rechecking the mount
        after opening closes the normal unmount/remount window. Subsequent I/O
        uses this fd, not a path that could resolve to the internal disk.
        """
        self.check()
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        mount_fd = os.open(self.mount, flags)
        try:
            if os.fstat(mount_fd).st_dev != os.stat(self.mount).st_dev:
                raise SafetyError("Volume changed during open")
            fd = os.open(self.name, flags, dir_fd=mount_fd)
            try:
                self.check()
                if os.fstat(fd).st_dev != os.fstat(mount_fd).st_dev:
                    raise SafetyError("Archive directory is on another device")
                if os.fstat(fd).st_dev != os.stat(self.mount).st_dev:
                    raise SafetyError("Volume changed during open")
                return fd
            except BaseException:
                os.close(fd)
                raise
        finally:
            os.close(mount_fd)
