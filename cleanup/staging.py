"""Filesystem operations for private, run-owned workspaces."""

import os
from pathlib import Path
import shutil
import stat
import sys
from time import sleep


def _clone_input(source: Path, target: Path) -> bool:
    from fcntl import ioctl

    created = False
    try:
        with source.open("rb") as original, target.open("xb") as clone:
            created = True
            ioctl(clone.fileno(), 0x40049409, original.fileno())  # Linux FICLONE
    except OSError:
        if created:
            target.unlink()
        return False
    return True


def link_input(source: Path, target: Path, attributes: int) -> bool:
    """Clone or link a read-only input so callers can avoid a full copy."""
    # Windows can refuse to remove a hard link to a read-only file. Clearing
    # that attribute on the link would also change the original.
    if attributes & stat.FILE_ATTRIBUTE_READONLY:
        return False
    if sys.platform == "linux" and _clone_input(source, target):
        return True
    try:
        os.link(source, target, follow_symlinks=False)
    except (OSError, NotImplementedError):
        return False
    return True


def remove_owned_tree(root: Path) -> None:
    """Remove a private tree without changing attributes on shared files."""
    def retry_readonly(function, name, exc_info):
        error = exc_info[1]
        if isinstance(error, FileNotFoundError):
            return
        if os.name == "nt" and isinstance(error, PermissionError) and function in (os.unlink, os.rmdir):
            path = Path(name)
            metadata = path.lstat()
            if (not metadata.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    and (stat.S_ISDIR(metadata.st_mode) or metadata.st_nlink == 1)):
                path.chmod(stat.S_IWRITE)
                function(name)
                return
        raise error

    for attempt in range(3):
        try:
            shutil.rmtree(root, onerror=retry_readonly)
            return
        except PermissionError:
            if attempt == 2:
                raise
            sleep(0.1 * (attempt + 1))
