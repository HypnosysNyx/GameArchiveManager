"""Exercise Wave 2 through the service, native 7-Zip, and both CLI entry points."""

from io import BytesIO
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from analyzer import stego_detector as stego
from application.app_service import GameArchiveService
from config.config_loader import ConfigLoader
from config.settings import Settings
from history.storage import HistoryStorage
from tests.test_stego_and_cross_dir_splits import _PNG


ROOT = Path(__file__).resolve().parents[1]
SEVEN_ZIP = shutil.which("7zz") or shutil.which("7z") or shutil.which("7za")
PAYLOAD = random.Random(2911).randbytes(1900)
STEGO_PASSWORD = "wave-two fixture ; punctuation : and spaces"
FOLDER_PASSWORD = "SyntheticPass99"


def seal(name, contents, password=STEGO_PASSWORD):
    salt, nonce = os.urandom(16), os.urandom(12)
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 100_000, 32)
    body = salt + nonce + stego._encrypt_gcm(key, nonce, name.encode() + b"\0" + contents, False)
    return _PNG + struct.pack("!5sQ", b"STEGO", len(body)) + body


@unittest.skipUnless(SEVEN_ZIP, "Native 7-Zip is required for Wave 2 extraction")
class BattleHardeningEndToEndTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.fixtures = self.root / "fixtures"
        self.fixtures.mkdir()
        self.fixture = self.fixtures / "payload.bin"
        self.fixture.write_bytes(PAYLOAD)
        self.staging = self.root / "temporary"
        self.staging.mkdir()
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.env = dict(os.environ, SEVEN_ZIP=SEVEN_ZIP, QT_QPA_PLATFORM="offscreen",
                        TMPDIR=str(self.staging), XDG_CONFIG_HOME=str(self.runtime),
                        XDG_STATE_HOME=str(self.runtime), XDG_DATA_HOME=str(self.runtime),
                        LOCALAPPDATA=str(self.runtime),
                        DBUS_SESSION_BUS_ADDRESS=f"unix:path={self.runtime / 'no-keyring'}")
        self.env.pop("GAM_STEGO_PASSWORDS", None)
        self.addCleanup(self.check_staging_clean)

    def check_staging_clean(self):
        self.assertEqual([], sorted(self.staging.iterdir()))

    def service(self, **settings):
        return GameArchiveService(
            settings=Settings(seven_zip_path=Path(SEVEN_ZIP), **settings),
            history_storage=HistoryStorage(self.runtime / "service-history.json"),
            log_directory=self.runtime / "service-logs", config_path=self.runtime / "config.json",
        )

    def make_7z(self, path, *files, password=None, split=False):
        command = [SEVEN_ZIP, "a", "-t7z", "-mx=0"]
        if split:
            command.append("-v1024b")
        if password is not None:
            command.extend((f"-p{password}", "-mhe=on"))
        subprocess.run(command + [str(path), *files], cwd=self.fixtures,
                       capture_output=True, check=True, timeout=20)

    def cli(self, source, label, *flags, main=False, env=None, expected=0):
        process = subprocess.run(
            [sys.executable, "-B", str(ROOT / ("main.py" if main else "pan_machine.py")),
             "--input", str(source), "--output", str(self.root / label),
             "--result", str(self.root / f"{label}.json"), *flags],
            capture_output=True, cwd=self.root, env=self.env if env is None else env,
            text=True, encoding="utf-8", timeout=40,
        )
        self.assertEqual(expected, process.returncode, process.stdout)
        self.assertEqual(1, len(process.stdout.splitlines()))
        data = json.loads(process.stdout)
        from pan_machine import stdout_summary
        full = json.loads((self.root / f"{label}.json").read_text(encoding="utf-8"))
        self.assertEqual(data, stdout_summary(full))
        return process, full

    def assert_no_secret(self, secret, *values):
        present = any(secret in value for value in values)
        self.assertFalse(present, "A credential escaped into a public output")

    def assert_payload(self, paths):
        payloads = [file for path in paths for file in Path(path).rglob("payload.bin")]
        self.assertEqual(1, len(payloads))
        self.assertEqual(PAYLOAD, payloads[0].read_bytes())
        self.assertNotIn("GameArchive_Output", payloads[0].parts)

    def assert_cli_payload(self, data):
        self.assertEqual("verified_extraction", data["code"])
        self.assertEqual(1, len(data["files"]))
        self.assertEqual(PAYLOAD, Path(data["files"][0]).read_bytes())
        self.assertNotIn("GameArchive_Output", Path(data["files"][0]).parts)
        self.assertEqual(hashlib.sha256(PAYLOAD).hexdigest(), data["manifest"][0]["sha256"])

    def test_cli_capacity_members_progress_and_wrapped_media(self):
        hidden = BytesIO()
        with ZipFile(hidden, "w") as archive:
            archive.writestr("inner.txt", "synthetic hidden content")
        (self.fixtures / "hidden.mp4").write_bytes(hidden.getvalue())
        archive = self.root / "collection.7z"
        self.make_7z(archive, "payload.bin", "hidden.mp4")
        source_hash = hashlib.sha256(archive.read_bytes()).digest()
        _, dry = self.cli(archive, "capacity-target", "--dry-run", "--batch-max-bytes", "1000")
        capacity = dry["capacity"]
        self.assertEqual("dry_run_capacity", dry["code"])
        self.assertEqual(2, capacity["file_count"])
        self.assertEqual(len(PAYLOAD) + len(hidden.getvalue()), capacity["total_uncompressed_bytes"])
        self.assertEqual(2, len(capacity["suggested_batches"]))
        self.assertTrue(any(batch["exceeds_budget"] for batch in capacity["suggested_batches"]))
        self.assertFalse((self.root / "capacity-target").exists())

        selection = self.root / "members.txt"
        selection.write_text("\ufeffhidden.mp4\n\n", encoding="utf-8")
        process, selected = self.cli(
            archive, "members", "--members-file", str(selection), "--progress-jsonl", "-",
            "--verify-no-wrapped-media", main=True,
        )
        events = [json.loads(line) for line in process.stderr.splitlines()]
        self.assertEqual("started", events[0]["event"])
        self.assertEqual("finished", events[-1]["event"])
        self.assertTrue(any(event["stage"] == "EXTRACTION" for event in events))
        self.assertTrue(all(set(event) == {
            "ts", "event", "stage", "percent", "archive", "message",
        } for event in events[:-1]))
        self.assertEqual("ok", events[-1]["error_class"])
        self.assertFalse(events[-1]["retryable"])
        self.assertEqual("ok", events[-1]["error_reason_code"])
        self.assertEqual([str(self.root / "members" / "hidden.mp4")], selected["files"])
        check, = selected["wrapped_media_verification"]
        self.assertEqual(1, check["finding_count"])
        self.assertEqual("hidden.mp4", check["findings"][0]["path"])
        self.assertFalse(check["clean"])
        self.assertEqual(hidden.getvalue(), Path(selected["files"][0]).read_bytes())
        self.assertEqual(source_hash, hashlib.sha256(archive.read_bytes()).digest())

    def test_encrypted_capacity_and_subset_with_memory_store_and_file_sink(self):
        archive = self.root / "protected.7z"
        self.make_7z(archive, "payload.bin", password=FOLDER_PASSWORD)
        service = self.service(verify_no_wrapped_media=True)
        service.session_password_store.add_verified(FOLDER_PASSWORD)
        dry = service.dry_run_capacity(archive, self.root / "dry", password=FOLDER_PASSWORD)
        self.assertEqual(1, dry.file_count)
        self.assertFalse((self.root / "dry").exists())
        events = []
        trace = self.root / "service.jsonl"

        def check_flushed(payload):
            events.append(payload)
            self.assertEqual(payload, json.loads(trace.read_text(encoding="utf-8").splitlines()[-1]))

        target = self.root / "selected"
        result = service.extract_member_subset(
            archive, target, ["payload.bin"], progress_jsonl_path=trace, progress_jsonl_callback=check_flushed,
        )
        self.assertTrue(result.success, result)
        self.assertTrue(result.wrapped_media_verification.clean)
        self.assertEqual(PAYLOAD, (target / "payload.bin").read_bytes())
        self.assertEqual("finished", events[-1]["event"])
        self.assert_no_secret(FOLDER_PASSWORD, repr(result), json.dumps(dry.to_dict()), trace.read_text())
        with self.assertRaises(ValueError):
            service.extract_member_subset(archive, self.root / "bad", ["../payload.bin"])
        self.assertFalse((self.root / "bad").exists())
        with self.assertRaises(ValueError):
            service.extract_member_subset(archive, target, ["payload.bin"])
        self.assertEqual(PAYLOAD, (target / "payload.bin").read_bytes())

    def test_recursive_pipeline_respects_empty_folder_password_setting(self):
        inner = self.fixtures / "inner.7z"
        self.make_7z(inner, "payload.bin", password=FOLDER_PASSWORD)
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                directory = self.root / str(enabled)
                directory.mkdir()
                outer = directory / "outer.zip"
                with ZipFile(outer, "w") as archive:
                    archive.write(inner, "inner.7z")
                    archive.writestr(f"解压密码：{FOLDER_PASSWORD}/", b"")
                report = self.service(auto_empty_folder_passwords=enabled).execute_task(outer)
                self.assertEqual(int(not enabled), report.failed_count, report.summary)
                if enabled:
                    self.assert_payload(report.output_paths)
                self.assert_no_secret(FOLDER_PASSWORD, repr(report))

    @unittest.skipIf(os.name == "nt", "Synthetic archive requires POSIX symlink creation")
    def test_subset_refuses_archive_link_before_writing(self):
        (self.fixtures / "escape").symlink_to(self.root / "unrelated")
        archive = self.root / "links.7z"
        subprocess.run(
            [SEVEN_ZIP, "a", "-snl", str(archive), "escape", "payload.bin"],
            cwd=self.fixtures, capture_output=True, check=True, timeout=20,
        )
        target = self.root / "selected"
        with self.assertRaisesRegex(ValueError, "path or quota safety"):
            self.service().extract_member_subset(archive, target, ["payload.bin"])
        self.assertFalse(target.exists())
        self.assertFalse((self.root / "unrelated").exists())

    def test_standalone_stego_through_settings_cli_and_environment(self):
        normal = self.root / "native.7z"
        self.make_7z(normal, "payload.bin")
        source = self.root / "source"
        source.mkdir()
        cover = source / "cover.png"
        cover.write_bytes(seal("native.7z", normal.read_bytes()))
        original = cover.read_bytes()
        service = self.service(stego_passwords=[STEGO_PASSWORD], verify_no_wrapped_media=True)
        with patch("tempfile.tempdir", str(self.staging)):
            capacity = service.dry_run_capacity(cover, self.root / "stego-dry")
            self.assertEqual(str(cover), capacity.archive_path)
            self.assertEqual(1, capacity.file_count)
            report = service.execute_task(cover)
            self.check_staging_clean()
        self.assertEqual(0, report.failed_count, report.summary)
        self.assertTrue(all(check.clean for check in report.wrapped_media_verification))
        self.assert_payload(report.output_paths)
        process, via_flag = self.cli(cover, "flag", "--stego-password", STEGO_PASSWORD)
        self.assert_cli_payload(via_flag)
        self.assert_no_secret(STEGO_PASSWORD, process.stdout, process.stderr, repr(report))
        env = dict(self.env, GAM_STEGO_PASSWORDS=json.dumps(["synthetic wrong", STEGO_PASSWORD]))
        _, via_env = self.cli(cover, "env", env=env, main=True)
        self.assert_cli_payload(via_env)
        self.assertEqual(original, cover.read_bytes())

    def test_cross_subdirectory_disguised_and_stego_split_through_both_entry_points(self):
        native = self.root / "demo.7z"
        self.make_7z(native, "payload.bin", split=True)
        volumes = sorted(self.root.glob("demo.7z.*"))
        self.assertEqual(2, len(volumes))
        for encrypted in (False, True):
            with self.subTest(stego_first=encrypted):
                source = self.root / ("stego-split" if encrypted else "disguised-split")
                (source / "1").mkdir(parents=True)
                (source / "2").mkdir()
                first = source / "1" / ("cover.png" if encrypted else "demo.7z.001.pdf")
                first.write_bytes(seal(volumes[0].name, volumes[0].read_bytes())
                                  if encrypted else volumes[0].read_bytes())
                following = source / "2" / volumes[1].name
                shutil.copy2(volumes[1], following)
                original = {path: path.read_bytes() for path in (first, following)}
                service = self.service(stego_passwords=[STEGO_PASSWORD] if encrypted else [])
                with patch("tempfile.tempdir", str(self.staging)):
                    dry = service.dry_run_capacity(first, self.root / "unused", task_root=source)
                    self.assertEqual(len(PAYLOAD), dry.total_uncompressed_bytes)
                    _, data = self.cli(
                        source, source.name + "-cli",
                        *(("--stego-password", STEGO_PASSWORD) if encrypted else ()),
                    )
                    self.assert_cli_payload(data)
                    selection = self.root / f"{source.name}.txt"
                    selection.write_text("payload.bin\n", encoding="utf-8")
                    _, selected = self.cli(
                        source, source.name + "-cli-subset", "--members-file", str(selection),
                        *(("--stego-password", STEGO_PASSWORD) if encrypted else ()),
                    )
                    self.assert_cli_payload(selected)
                    result = service.extract_member_subset(
                        first, self.root / (source.name + "-subset"), ["payload.bin"], task_root=source,
                    )
                    self.assertTrue(result.success)
                    self.assertEqual(PAYLOAD, (result.output_path / "payload.bin").read_bytes())
                    report = service.execute_task(source)
                    self.assertEqual(0, report.failed_count, report.summary)
                    self.assert_payload(report.output_paths)
                    self.check_staging_clean()
                self.assertEqual(original, {path: path.read_bytes() for path in original})

    def test_empty_folder_password_toggle_and_persisted_artifact_redaction(self):
        for index, prefix in enumerate(("解压密码：{}", "[pwd：{}]" if os.name == "nt" else "[pwd: {}]")):
            with self.subTest(prefix=prefix):
                directory = self.root / f"case-{index}"
                directory.mkdir()
                archive = directory / "locked.7z"
                self.make_7z(archive, "payload.bin", password=FOLDER_PASSWORD)
                (directory / prefix.format(FOLDER_PASSWORD)).mkdir()
                for enabled in (False, True):
                    label = f"folder-{index}-{enabled}"
                    flag = ("--auto-empty-folder-passwords" if enabled
                            else "--no-auto-empty-folder-passwords")
                    trace = self.root / f"{label}.jsonl"
                    process, data = self.cli(
                        archive, label, flag, "--progress-jsonl", str(trace), expected=0 if enabled else 20,
                    )
                    self.assertEqual("", process.stderr)
                    self.assert_no_secret(FOLDER_PASSWORD, process.stdout, process.stderr, trace.read_text())
                    for diagnostic in (self.root / label).rglob("*"):
                        if diagnostic.suffix in {".log", ".json"} and diagnostic.is_file():
                            self.assert_no_secret(FOLDER_PASSWORD, diagnostic.read_text(encoding="utf-8"))
                    if enabled:
                        self.assert_cli_payload(data)
                        events = [json.loads(line) for line in trace.read_text().splitlines()]
                        self.assertTrue(any(event["stage"] == "EXTRACTION" for event in events))
                    else:
                        self.assertEqual("extraction_or_delivery_failed", data["code"])
                        self.assertEqual("password_exhausted", data["error_reason_code"])
                        terminal = json.loads(trace.read_text().splitlines()[-1])
                        self.assertEqual("content_blocked", terminal["error_class"])
                        self.assertFalse(terminal["retryable"])
                report = self.service().execute_task(archive)
                self.assertEqual(0, report.failed_count, report.summary)
                self.assert_payload(report.output_paths)
                self.assert_no_secret(FOLDER_PASSWORD, repr(report))

    def test_wrong_stego_password_and_missing_follower_leave_no_staging(self):
        native = self.root / "demo.7z"
        self.make_7z(native, "payload.bin", split=True)
        source = self.root / "source"
        source.mkdir()
        cover = source / "cover.png"
        cover.write_bytes(seal("demo.7z.001", (self.root / "demo.7z.001").read_bytes()))
        for password, code, reason in (
            ("synthetic incorrect", "STEGO_RESTORE_FAILED", "invalid_stego"),
            (STEGO_PASSWORD, "MISSING_VOLUME", "missing_volume"),
        ):
            with self.subTest(code=code):
                process, result = self.cli(
                    cover, code, "--stego-password", password, "--progress-jsonl", "-", expected=20,
                )
                self.assertIn(code, result["failure_types"])
                self.assertEqual(reason, result["error_reason_code"])
                self.assert_no_secret(password, process.stdout, process.stderr)
                self.check_staging_clean()


class BattleHardeningSettingsTests(unittest.TestCase):
    def test_qt_dialog_and_settings_panel_round_trip(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.json"
            path.write_text('{"auto_empty_folder_passwords": false, "verify_no_wrapped_media": true}')
            code = """
import sys
from pathlib import Path
from PySide6.QtWidgets import QApplication
from config.config_loader import ConfigLoader
from gui import settings_panel
from gui.qt_dialogs import SettingsDialog
app = QApplication([])
path = Path(sys.argv[1])
dialog = SettingsDialog(path, language="en")
dialog.show()
app.processEvents()
assert not dialog.bool_checks["auto_empty_folder_passwords"].isChecked()
assert dialog.bool_checks["verify_no_wrapped_media"].isChecked()
dialog.bool_checks["auto_empty_folder_passwords"].setChecked(True)
dialog.bool_checks["verify_no_wrapped_media"].setChecked(False)
dialog._save()
values = settings_panel.load_form_values(path)
assert values["auto_empty_folder_passwords"] is True
assert values["verify_no_wrapped_media"] is False
values.update(auto_empty_folder_passwords=False, verify_no_wrapped_media=True)
assert settings_panel.save_form_values(path, values) is None
settings = ConfigLoader(path).load()
assert settings.auto_empty_folder_passwords is False
assert settings.verify_no_wrapped_media is True
"""
            process = subprocess.run(
                [sys.executable, "-B", "-c", code, str(path)], cwd=ROOT,
                env=dict(os.environ, QT_QPA_PLATFORM="offscreen"), capture_output=True,
                text=True, timeout=30,
            )
            if "No module named 'PySide6'" in process.stderr:
                self.skipTest("Optional PySide6 is unavailable")
            self.assertEqual(0, process.returncode, process.stderr)
            self.assertTrue(ConfigLoader(path).load().verify_no_wrapped_media)

    def test_tk_settings_panel_checkboxes(self):
        try:
            import tkinter as tk
        except ImportError:
            self.skipTest("Optional Tkinter is unavailable")
        from gui import settings_panel, theme

        try:
            window = tk.Tk()
        except tk.TclError:
            self.skipTest("Tkinter needs a display")
        self.addCleanup(window.destroy)
        window.withdraw()
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.json"
            form = settings_panel.build(window, path, theme.palette("light"), language="en")
            self.assertTrue(form.variables["auto_empty_folder_passwords"].get())
            self.assertFalse(form.variables["verify_no_wrapped_media"].get())
            form._field_widgets["auto_empty_folder_passwords"].invoke()
            form._field_widgets["verify_no_wrapped_media"].invoke()
            with patch.object(settings_panel.messagebox, "showinfo"):
                form.save()
            loaded = ConfigLoader(path).load()
            self.assertFalse(loaded.auto_empty_folder_passwords)
            self.assertTrue(loaded.verify_no_wrapped_media)
