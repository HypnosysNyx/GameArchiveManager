"""Exercise nested delivery with the real 7-Zip executable."""

import hashlib
import io
import os
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path

from application.app_service import GameArchiveService
from config.settings import Settings
from history.storage import HistoryStorage


SEVEN_ZIP = (
    shutil.which("7z") or shutil.which("7z.exe")
    if os.name == "nt"
    else "/usr/bin/7z"
)


@unittest.skipUnless(SEVEN_ZIP and Path(SEVEN_ZIP).is_file(), "7-Zip required")
class NestedDeliverySafetyTests(unittest.TestCase):
    def test_real_nested_zip_preserves_outer_and_inner_user_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            task = root / "task"
            task.mkdir()
            inner = io.BytesIO()
            with zipfile.ZipFile(inner, "w") as archive:
                archive.writestr("inner-note.txt", b"inner user content")
            outer = task / "outer.zip"
            with zipfile.ZipFile(outer, "w") as archive:
                archive.writestr("outer-note.txt", b"outer user content")
                archive.writestr("inner.zip", inner.getvalue())
            before = hashlib.sha256(outer.read_bytes()).hexdigest()

            service = GameArchiveService(
                settings=Settings(seven_zip_path=Path(SEVEN_ZIP)),
                history_storage=HistoryStorage(root / "history.json"),
                log_directory=root / "logs",
            )
            report = service.execute_task(task)

            self.assertEqual(report.task_status, "COMPLETED", report.failure_details)
            self.assertEqual(report.delivery_status, "DELIVERED")
            self.assertEqual(report.success_count, 2)
            self.assertEqual(report.failed_count, 0)
            self.assertEqual(report.residual_internal_directories, [])
            self.assertFalse((task / "outer_extracted").exists())
            self.assertFalse((task / "GameArchive_Output").exists())
            self.assertEqual(
                {
                    path.relative_to(task).as_posix(): path.read_bytes()
                    for output in report.output_paths
                    for path in output.rglob("*")
                    if path.is_file()
                },
                {
                    "outer/outer-note.txt": b"outer user content",
                    "inner/inner-note.txt": b"inner user content",
                },
            )
            self.assertEqual(hashlib.sha256(outer.read_bytes()).hexdigest(), before)


if __name__ == "__main__":
    unittest.main()
