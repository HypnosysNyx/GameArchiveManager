"""Regression tests for password storage isolation and process cancellation."""

import hashlib
import os
import signal
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from application.app_service import GameArchiveService
from config.settings import Settings
from execution.models import ExtractionPlan
from extractor.lz4 import Lz4Extractor
from extractor.seven_zip import SevenZipExtractor
from extractor.winrar import WinRarExtractor
from history.storage import HistoryStorage
from password.session_store import PasswordStoreError, SessionPasswordStore
from tools.models import ToolName


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.input = self.root / "input"
        self.input.mkdir()
        self.archive = self.input / "game.zip"
        self.payload = b"archive reliability fixture"
        with zipfile.ZipFile(self.archive, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("data.txt", self.payload)
        self.library = self.root / "passwords.json"
        path_patch = patch("password.session_store.user_data_directory", return_value=self.root)
        path_patch.start()
        self.addCleanup(path_patch.stop)

    def service(self, **settings):
        return GameArchiveService(
            settings=Settings(**settings),
            config_path=self.root / "config.json",
            history_storage=HistoryStorage(self.root / "history.json"),
            log_directory=self.root / "logs",
        )

    def test_corrupt_password_library_does_not_block_real_zip(self):
        invalid = b'{"malformed": "sensitive-test-marker"'
        self.library.write_bytes(invalid)
        service = self.service(save_passwords=False, auto_try_password=False)
        store = service.session_password_store
        store.add_verified("session-only-test-value")
        self.assertEqual(["session-only-test-value"], store.verified_passwords())

        source_digest = hashlib.sha256(self.archive.read_bytes()).digest()
        report = service.execute_task(self.archive, cancelled=lambda: False)
        self.assertEqual("COMPLETED", report.task_status, report.summary)
        self.assertEqual((1, 0), (report.success_count, report.failed_count))
        self.assertEqual(1, len(report.output_paths))
        delivered = list(Path(report.output_paths[0]).rglob("data.txt"))
        self.assertEqual([self.payload], [path.read_bytes() for path in delivered])
        self.assertEqual(source_digest, hashlib.sha256(self.archive.read_bytes()).digest())

        for use_saved_library in (
            store.passwords,
            store.candidates,
            store.save,
            lambda: store.replace(["fixture-replacement"]),
            SessionPasswordStore,
            lambda: self.service(save_passwords=True),
            lambda: self.service(auto_try_password=True),
        ):
            with self.subTest(operation=use_saved_library):
                with self.assertRaises(PasswordStoreError) as raised:
                    use_saved_library()
                self.assertNotIn("sensitive-test-marker", str(raised.exception))
                self.assertEqual(invalid, self.library.read_bytes())

    def test_zip_cancelled_before_start_through_coordinator_and_service(self):
        service = self.service(save_passwords=False, auto_try_password=False)
        coordinator = service.task_executor.coordinator
        with patch("subprocess.Popen", side_effect=AssertionError("process launched")):
            result = coordinator.process(self.archive, cancelled=lambda: True)
            self.assertFalse(result.success)
            self.assertEqual("CANCEL_TASK", result.control_action)
            report = service.execute_task(self.archive, cancelled=lambda: True)
        self.assertEqual("CANCELLED", report.task_status)
        self.assertEqual(0, report.success_count)
        self.assertEqual([], report.output_paths)
        self.assertEqual([self.archive], list(self.input.iterdir()))

    def test_enabling_password_options_on_existing_service_checks_library(self):
        invalid = b"corrupt library"
        self.library.write_bytes(invalid)
        for option in ("save_passwords", "auto_try_password"):
            with self.subTest(option=option):
                service = self.service(save_passwords=False, auto_try_password=False)
                setattr(service.settings, option, True)
                with self.assertRaises(PasswordStoreError):
                    service.execute_task(self.archive)
                self.assertEqual(invalid, self.library.read_bytes())

    def child_launcher(self, ready, *, match=lambda command: True):
        """Substitute the command only; the child and its process lifecycle are real."""
        script = (
            "import os, pathlib, sys, time\n"
            "ready = pathlib.Path(sys.argv[1])\n"
            "temp = ready.with_suffix('.pid')\n"
            "temp.write_text(str(os.getpid()))\n"
            "temp.replace(ready)\n"
            "time.sleep(30)\n"
        )
        real_popen = subprocess.Popen
        children = []

        def launch(command, **options):
            if not match(command):
                return real_popen(command, **options)
            child = real_popen([sys.executable, "-c", script, str(ready)], **options)
            children.append(child)
            self.addCleanup(self.stop_child, child)
            return child

        return launch, children

    @staticmethod
    def stop_child(child):
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)

    def assert_child_killed(self, ready, children):
        self.assertEqual(1, len(children))
        child = children[0]
        self.assertEqual(child.pid, int(ready.read_text()))
        # A cached code proves production observed OS process exit before returning.
        self.assertIsNotNone(child.returncode)
        if os.name == "posix":
            self.assertEqual(-signal.SIGKILL, child.returncode)
        else:
            self.assertNotEqual(0, child.returncode)

    def test_running_child_is_killed_and_reaped_by_each_adapter(self):
        manager = Mock()
        manager.get_tool_status.return_value = Mock(
            available=True, verified=True, path=Path(sys.executable)
        )
        manager.get_tool_path.return_value = Path(sys.executable)
        for adapter, tool, archive_format in (
            (SevenZipExtractor, ToolName.SEVEN_ZIP, "ZIP"),
            (WinRarExtractor, ToolName.WINRAR, "RAR"),
            (Lz4Extractor, ToolName.LZ4, "LZ4"),
        ):
            with self.subTest(tool=tool):
                ready = self.root / f"{tool.value}.ready"
                launch, children = self.child_launcher(ready)
                plan = ExtractionPlan(
                    archive_path=self.archive,
                    detected_format=archive_format,
                    selected_tool=tool,
                    output_path=self.root / tool.value,
                )
                extractor = adapter(tool_manager=manager, timeout_seconds=5)
                with patch("subprocess.Popen", side_effect=AssertionError("process launched")):
                    stopped = extractor.extract(plan, cancelled=lambda: True)
                self.assertFalse(stopped.success)
                self.assertFalse(plan.output_path.exists())
                with patch("subprocess.Popen", side_effect=launch):
                    result = extractor.extract(plan, cancelled=ready.is_file)
                self.assertFalse(result.success)
                self.assertEqual("用户取消任务", result.message)
                self.assert_child_killed(ready, children)

    def test_running_child_cancellation_reaches_service_report(self):
        service = self.service(save_passwords=False, auto_try_password=False)
        ready = self.root / "service.ready"
        launch, children = self.child_launcher(ready, match=lambda command: command[1:2] == ["x"])
        with patch("subprocess.Popen", side_effect=launch):
            report = service.execute_task(self.archive, cancelled=ready.is_file)
        self.assert_child_killed(ready, children)
        self.assertEqual("CANCELLED", report.task_status)
        self.assertEqual("USER_CANCELLED_TASK", report.failure_details[0].error_type)
        self.assertEqual([], report.output_paths)
        self.assertFalse(list(self.input.rglob("data.txt")))

    def test_timeout_kills_child_with_cancellation_callback_active(self):
        service = self.service(extraction_timeout_seconds=2)
        ready = self.root / "timeout.ready"
        launch, children = self.child_launcher(ready, match=lambda command: command[1:2] == ["x"])
        with patch("subprocess.Popen", side_effect=launch):
            report = service.execute_task(self.archive, cancelled=lambda: False)
        self.assert_child_killed(ready, children)
        self.assertEqual("FAILED", report.task_status)
        self.assertIn("超过 2 秒", report.failure_details[0].reason)


if __name__ == "__main__":
    unittest.main()
