"""Regression tests for delivery, history persistence, and split-volume scans."""

import errno
import hashlib
import multiprocessing
import os
import shutil
import tempfile
import time
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from application.app_service import GameArchiveService
from config.settings import Settings
from history.models import TaskHistoryRecord
from history.storage import HistoryStorage
from organizer.models import FinalContentCandidate
from organizer.output_organizer import OutputOrganizer
from scanner.archive_finder import ArchiveFinder, ArchiveScanMode
from task.models import TaskStatus


def history_record(task_id, root):
    now = datetime.now().astimezone()
    return TaskHistoryRecord(
        task_id, root, TaskStatus.COMPLETED, now, now, True, "fixture"
    )


class SlowHistoryStorage(HistoryStorage):
    def _write_all(self, *args, **kwargs):
        # Give competing writers time to read the same snapshot without a lock.
        time.sleep(0.1)
        return super()._write_all(*args, **kwargs)


def save_history_in_process(history_file, start, index):
    storage = SlowHistoryStorage(history_file)
    start.wait(timeout=10)
    for attempt in range(3):
        storage.save(history_record(f"{index}-{attempt}", history_file.parent))


class P1ReliabilityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.input = self.root / "input"
        self.input.mkdir()
        self.history = HistoryStorage(self.root / "history.json")

    def service(self):
        return GameArchiveService(
            settings=Settings(seven_zip_path=shutil.which("7z")),
            config_path=self.root / "config.json",
            history_storage=self.history,
            log_directory=self.root / "logs",
        )

    def make_zip(self, name="good.zip", payload=b"real archive payload"):
        path = self.input / name
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("data.txt", payload)
        return path

    def assert_delivered(self, report, original, before):
        self.assertEqual("DELIVERED", report.delivery_status, report.summary)
        self.assertEqual(1, len(report.output_paths))
        self.assertEqual(
            b"real archive payload", (report.output_paths[0] / "data.txt").read_bytes()
        )
        self.assertEqual(before, hashlib.sha256(original.read_bytes()).digest())

    def test_mixed_archive_results_deliver_good_output_but_history_is_false(self):
        archive = self.make_zip()
        broken = self.input / "bad.zip"
        broken.write_bytes(b"PK\x03\x04truncated")
        before = hashlib.sha256(archive.read_bytes()).digest()
        broken_before = hashlib.sha256(broken.read_bytes()).digest()

        report = self.service().execute_task(self.input)

        self.assertEqual(
            (1, 1), (report.success_count, report.failed_count), report.summary
        )
        self.assert_delivered(report, archive, before)
        self.assertEqual(broken_before, hashlib.sha256(broken.read_bytes()).digest())
        record, = self.history.read_all()
        self.assertFalse(record.success)
        self.assertEqual(report.output_paths, record.output_paths)
        self.assertEqual(broken, record.failure_details[0].file_path)

    def test_explicit_ordinary_file_reports_no_archives_and_creates_no_output(self):
        ordinary = self.input / "notes.txt"
        ordinary.write_text("plain text", encoding="utf-8")
        self.make_zip("unselected.zip")
        before = sorted(self.input.iterdir())

        report = self.service().execute_task(ordinary)

        self.assertEqual("FAILED", report.task_status)
        self.assertEqual(0, report.total_archives)
        self.assertIn("未发现可处理的压缩包", report.summary)
        self.assertIn("未发现可处理的压缩包", report.failure_details[0].reason)
        self.assertEqual([], report.output_paths)
        self.assertNotEqual("DELIVERED", report.delivery_status)
        self.assertEqual(before, sorted(self.input.iterdir()))
        record, = self.history.read_all()
        self.assertFalse(record.success)

    def test_history_write_error_keeps_real_delivery_and_logs_warning(self):
        archive = self.make_zip()
        before = hashlib.sha256(archive.read_bytes()).digest()

        with patch("os.replace", side_effect=OSError("sensitive-fixture")):
            report = self.service().execute_task(archive)

        self.assertEqual("COMPLETED", report.task_status, report.summary)
        self.assertEqual((1, 0), (report.success_count, report.failed_count))
        self.assert_delivered(report, archive, before)
        self.assertIn("历史保存失败", report.summary)
        log_file, = (self.root / "logs").glob("task_*.log")
        log = log_file.read_text(encoding="utf-8")
        self.assertIn("| WARNING |", log)
        self.assertIn("历史保存失败", log)
        self.assertNotIn("sensitive-fixture", log + report.summary)

    def test_history_replace_is_unique_atomic_and_cleans_failed_write(self):
        replace = os.replace
        with patch("os.replace", wraps=replace) as atomic_replace:
            self.history.save(history_record("first", self.root))
            self.history.save(history_record("second", self.root))
        self.assertEqual(2, atomic_replace.call_count)
        first_temp, second_temp = [
            Path(call.args[0]) for call in atomic_replace.call_args_list
        ]
        self.assertNotEqual(first_temp, second_temp)
        self.assertEqual(self.root, first_temp.parent)
        self.assertEqual(self.root, second_temp.parent)
        self.assertEqual(
            [self.history.history_file] * 2,
            [Path(call.args[1]) for call in atomic_replace.call_args_list],
        )
        self.assertFalse(first_temp.exists())
        self.assertFalse(second_temp.exists())
        before = set(self.root.iterdir())
        contents = self.history.history_file.read_bytes()
        with patch("os.replace", side_effect=OSError("replace failed")):
            with self.assertRaisesRegex(OSError, "replace failed"):
                self.history.save(history_record("third", self.root))
        self.assertEqual(before, set(self.root.iterdir()))
        self.assertEqual(contents, self.history.history_file.read_bytes())

    def test_concurrent_processes_keep_all_history_records(self):
        self.history.save(history_record("existing", self.root))
        context = multiprocessing.get_context("spawn")
        start = context.Barrier(4)
        processes = [
            context.Process(
                target=save_history_in_process,
                args=(self.history.history_file, start, index),
            )
            for index in range(4)
        ]
        for process in processes:
            process.start()
        try:
            for process in processes:
                process.join(timeout=15)
                self.assertEqual(0, process.exitcode)
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=5)

        expected = {"existing"} | {f"{i}-{j}" for i in range(4) for j in range(3)}
        records = self.history.read_all()
        self.assertCountEqual(expected, [record.task_id for record in records])

    def test_copy_reserves_space_before_creating_destination_and_honors_exclusions(self):
        source = self.input / "source"
        excluded = source / "internal"
        excluded.mkdir(parents=True)
        (source / "one.txt").write_bytes(b"a" * 20)
        (source / "two.txt").write_bytes(b"b" * 30)
        (excluded / "large.bin").write_bytes(b"c" * 200)
        candidate = FinalContentCandidate(
            physical_root=source, logical_root=source, content_root=source,
            source_archive=None, depth=0, parent_archive=None, status="COMPLETED",
            is_archive_leaf=False, has_meaningful_parent_content=True,
            game_confidence=0, excluded_owned_outputs=[excluded],
        )
        destination = self.root / "delivery"
        organizer = OutputOrganizer()
        reserve = 64 * 1024 * 1024

        with patch("organizer.output_organizer.shutil.disk_usage") as disk_usage:
            disk_usage.return_value = SimpleNamespace(free=reserve + 49)
            with self.assertRaisesRegex(OSError, "磁盘空间不足") as raised:
                organizer._copy_candidate(candidate, destination)
            self.assertEqual(errno.ENOSPC, raised.exception.errno)
            disk_usage.assert_called_once_with(destination.parent)
            self.assertFalse(destination.exists())

            disk_usage.return_value = SimpleNamespace(free=60)
            organizer = OutputOrganizer(copy_reserve_bytes=10)
            organizer._copy_candidate(candidate, destination)
            organizer._verify_copy(candidate, destination)

        self.assertEqual(
            ["one.txt", "two.txt"], sorted(path.name for path in destination.iterdir())
        )
        self.assertEqual(b"c" * 200, (excluded / "large.bin").read_bytes())

    def test_service_reports_insufficient_delivery_space_and_preserves_extraction(self):
        archive = self.make_zip()
        before = hashlib.sha256(archive.read_bytes()).digest()

        with patch(
            "organizer.output_organizer.shutil.disk_usage",
            return_value=SimpleNamespace(free=0),
        ):
            report = self.service().execute_task(archive)

        self.assertEqual([], report.output_paths)
        self.assertIn("磁盘空间不足", report.failure_details[0].reason)
        self.assertEqual("DELIVERY", report.failure_details[0].stage)
        self.assertFalse((self.input / "good").exists())
        self.assertEqual(1, len(report.residual_internal_directories))
        extracted = report.residual_internal_directories[0].path
        self.assertEqual(b"real archive payload", (extracted / "data.txt").read_bytes())
        self.assertEqual(before, hashlib.sha256(archive.read_bytes()).digest())

    def test_space_for_only_one_of_two_deliveries_creates_no_partial_output(self):
        first = self.make_zip("first.zip", b"a" * 20)
        second = self.make_zip("second.zip", b"b" * 30)
        before = {path: path.read_bytes() for path in (first, second)}
        destinations = {self.input / "first": 20, self.input / "second": 30}
        reserve = 64 * 1024 * 1024

        def disk_usage(_):
            used = sum(size for path, size in destinations.items() if path.exists())
            return SimpleNamespace(free=reserve + 49 - used)

        with patch("organizer.output_organizer.shutil.disk_usage", side_effect=disk_usage):
            report = self.service().execute_task(
                self.input, content_selection_callback=lambda units: list(range(len(units)))
            )

        self.assertEqual([], report.output_paths)
        self.assertIn("磁盘空间不足", report.failure_details[0].reason)
        self.assertFalse(any(path.exists() for path in destinations))
        self.assertEqual(2, len(report.residual_internal_directories))
        self.assertEqual(before, {path: path.read_bytes() for path in before})

    def test_explicit_split_archive_cache_tracks_sibling_changes(self):
        archive = self.make_zip()
        original = archive.read_bytes()
        first_volume = self.input / "split.zip.001"
        second_volume = self.input / "split.zip.002"
        first_volume.write_bytes(original[:60])
        finder = ArchiveFinder()

        with patch.object(
            finder.analyzer, "analyze", wraps=finder.analyzer.analyze
        ) as analyze:
            def find():
                result, = finder.find(first_volume, ArchiveScanMode.INITIAL_SCAN)
                return result

            self.assertEqual([second_volume], find().missing_volume_files)
            self.assertEqual([second_volume], find().missing_volume_files)
            self.assertEqual(1, analyze.call_count)

            second_volume.write_bytes(original[60:])
            self.assertEqual([], find().missing_volume_files)
            self.assertEqual([first_volume, second_volume], find().volume_files)
            self.assertEqual(2, analyze.call_count)

            previous = second_volume.stat()
            second_volume.write_bytes(original[60:] + b"x")
            os.utime(second_volume, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            find()
            self.assertEqual(3, analyze.call_count)

            os.utime(second_volume, ns=(previous.st_atime_ns, previous.st_mtime_ns + 10**9))
            find()
            self.assertEqual(4, analyze.call_count)

            second_volume.unlink()
            self.assertEqual([second_volume], find().missing_volume_files)
            self.assertEqual(5, analyze.call_count)
        self.assertEqual(original[:60], first_volume.read_bytes())

    @unittest.skipUnless(os.name == "posix", "POSIX symbolic-link fixture")
    def test_split_volume_cache_handles_unusable_and_retargeted_sibling_links(self):
        original = self.make_zip().read_bytes()
        first = self.input / "split.zip.001"
        second = self.input / "split.zip.002"
        first.write_bytes(original[:60])
        left = self.root / "left"
        right = self.root / "right"
        left.write_bytes(original[60:])
        os.link(left, right)
        second.symlink_to(second)
        finder = ArchiveFinder()

        result, = finder.find(first, ArchiveScanMode.INITIAL_SCAN)
        self.assertEqual([second], result.missing_volume_files)
        second.unlink()
        second.symlink_to(left)
        result, = finder.find(first, ArchiveScanMode.INITIAL_SCAN)
        self.assertEqual([first, left], result.volume_files)

        second.unlink()
        second.symlink_to(right)
        result, = finder.find(first, ArchiveScanMode.INITIAL_SCAN)
        self.assertEqual([first, right], result.volume_files)


if __name__ == "__main__":
    unittest.main()
