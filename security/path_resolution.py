"""Canonical path resolution when a Windows filesystem cannot return a long path."""

import os
import stat
from pathlib import Path


def resolve_path(path: Path, *, strict: bool = False) -> Path:
    try:
        return path.resolve(strict=strict)
    except OSError as error:
        if (os.name != "nt" or getattr(error, "winerror", None) not in {206, 234}
                or not path.is_absolute() or path != Path(os.path.abspath(path))):
            raise
        # Without a canonical name from Windows, accept the absolute spelling
        # only when every existing component can be inspected and is ordinary.
        for entry in (*reversed(path.parents), path):
            metadata = entry.lstat()
            if (stat.S_ISLNK(metadata.st_mode)
                    or metadata.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise error
        return path
