"""Check real 7zz metadata, machine outcomes and optional media probing."""

import errno
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

from analyzer.models import ArchiveInfo
from application.app_service import GameArchiveService
from application.error_classification import ErrorClass, classify_outcome
from config.settings import Settings
from history.storage import HistoryStorage
from security.archive_content_inspector import ArchiveContentInspector
from security.archive_safety import ArchiveSafetyChecker
from security.post_extract_verifier import verify_no_wrapped_media


ROOT = Path(__file__).resolve().parents[1]
LOCAL_7ZZ = Path.home() / ".local/bin/7zz"
SEVEN_ZIP = str(LOCAL_7ZZ) if LOCAL_7ZZ.is_file() else shutil.which("7zz")
FFPROBE = shutil.which("ffprobe")
FFMPEG = shutil.which("ffmpeg")
PAYLOAD = b"RAR5 SLT verification payload\n"
RAR5_MEMBER = (
    "Path = payload.txt\nFolder = -\nSize = 30\nAttributes = A\n"
    "Alternate Stream = -\nSymbolic Link = \nHard Link =\nCopy Link = \n"
)


def rar5_fixture(payload=PAYLOAD, *, corrupt=False):
    """Build a small stored RAR5 record with a real file CRC."""
    def block(header, data=b""):
        body = bytes([len(header)]) + header
        return zlib.crc32(body).to_bytes(4, "little") + body + data

    name = b"payload.txt"
    checksum = zlib.crc32(payload).to_bytes(4, "little")
    file_header = bytes([2, 2, len(payload), 4, len(payload), 32])
    file_header += checksum + bytes([0, 0, len(name)]) + name
    data = payload if not corrupt else payload[:-1] + b"!"
    return (
        b"Rar!\x1a\x07\x01\x00" + block(bytes([1, 0, 0]))
        + block(file_header, data) + block(bytes([5, 0, 0]))
    )


class SltSafetyTests(unittest.TestCase):
    def test_empty_rar5_fields_and_windows_attributes_are_benign(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive.rar"
            archive.write_bytes(rar5_fixture())
            info = ArchiveInfo(archive, ".rar", "RAR", is_fake_extension=False, confidence=1.0)
            inspector = ArchiveContentInspector()
            for attributes in ("A", "D", "R", "H", "S", "-", "AHS", "A_ -rw-r--r--"):
                with self.subTest(attributes=attributes):
                    listing = RAR5_MEMBER.replace("Attributes = A", f"Attributes = {attributes}")
                    listing = listing.replace("Hard Link =", "Hard Link = -")
                    content = inspector._parse_seven_zip_listing(listing)
                    self.assertTrue(ArchiveSafetyChecker().check(info, content).safe)
                    self.assertEqual([], content.warnings)
            content = inspector._parse_seven_zip_listing(RAR5_MEMBER.replace("Folder = -\n", ""))
            self.assertEqual((1, 30), (content.file_count, content.estimated_size))

    def test_dangerous_values_are_content_blocks(self):
        cases = (
            ("Symbolic Link", "file"), ("Hard Link", "file"), ("Copy Link", "file"),
            ("Mode", "lrwxrwxrwx"), ("Mode", "prw-r--r--"), ("Mode", "crw-rw-r--"),
            ("Mode", "brw-rw-r--"), ("Mode", "srw-rw-r--"),
            ("Attributes", "L"), ("Attributes", "A L"), ("Attributes", "A_ lrwxrwxrwx"),
            ("Alternate Stream", "+"), ("Alternate Stream", "Yes"),
            ("Path", "../escape"),
        )
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive.rar"
            archive.write_bytes(rar5_fixture())
            info = ArchiveInfo(archive, ".rar", "RAR", is_fake_extension=False, confidence=1.0)
            for field, value in cases:
                with self.subTest(field=field, value=value):
                    lines = [line for line in RAR5_MEMBER.splitlines()
                             if not line.startswith(field + " =")]
                    lines.append(f"{field} = {value}")
                    content = ArchiveContentInspector()._parse_seven_zip_listing("\n".join(lines))
                    safety = ArchiveSafetyChecker().check(info, content)
                    self.assertFalse(safety.safe)
                    outcome = classify_outcome(message="\n".join(safety.reasons))
                    self.assertEqual((ErrorClass.CONTENT_BLOCKED, False, "unsafe_member", 20),
                                     (outcome.error_class, outcome.retryable,
                                      outcome.reason_code, outcome.exit_code))

    def test_zone_identifier_requires_safe_path_and_has_no_link_exception(self):
        inspector = ArchiveContentInspector()
        entries = RAR5_MEMBER + (
            "\nPath = payload.txt:Zone.Identifier:$DATA\n"
            "Size = 24\nAlternate Stream = +\n"
        )
        content = inspector._parse_seven_zip_listing(entries)
        self.assertEqual((["payload.txt"], 1, 30, []),
                         (content.paths, content.file_count, content.estimated_size, content.warnings))
        for listing in (
            entries.replace("payload.txt:Zone", "../payload.txt:Zone"),
            entries.replace("payload.txt:Zone", "C:\\payload.txt:Zone"),
            entries + "Copy Link = payload.txt\n",
            entries.replace("Zone.Identifier", "Other.Stream"),
            entries + "Path = innocent.txt\n",
        ):
            with self.subTest(listing=listing):
                self.assertTrue(inspector._parse_seven_zip_listing(listing).warnings)


class ErrorClassificationTests(unittest.TestCase):
    def test_content_failures(self):
        for diagnostics, reason in (
            ({"code": "PASSWORD_CANDIDATES_EXHAUSTED"}, "password_exhausted"),
            ({"message": "Wrong password"}, "password_exhausted"),
            ({"code": "MISSING_VOLUME"}, "missing_volume"),
            ({"message": "CRC Failed"}, "corrupt_archive"),
            ({"message": "Data Error"}, "corrupt_archive"),
            ({"message": "Headers Error"}, "corrupt_archive"),
            ({"message": "dangerous special member"}, "unsafe_member"),
            ({"message": "path traversal"}, "unsafe_member"),
            ({"message": "Unsupported format"}, "unsupported_format"),
            ({"message": "Unsupported Method"}, "unsupported_method"),
            ({"message": "archive bomb"}, "archive_limit_exceeded"),
            ({"message": "size limit exceeded"}, "archive_limit_exceeded"),
            ({"message": "file-count limit exceeded"}, "archive_limit_exceeded"),
            ({"code": "STEGO_RESTORE_FAILED"}, "invalid_stego"),
            ({"message": "unrecognized archive"}, "unknown_archive"),
        ):
            with self.subTest(reason=reason, diagnostics=diagnostics):
                outcome = classify_outcome(**diagnostics)
                self.assertEqual(ErrorClass.CONTENT_BLOCKED, outcome.error_class)
                self.assertFalse(outcome.retryable)
                self.assertEqual((reason, 20), (outcome.reason_code, outcome.exit_code))

    def test_transient_failures_and_success(self):
        for diagnostics, reason in (
            ({"error": subprocess.TimeoutExpired(["7zz"], 1)}, "timeout"),
            ({"error": OSError(errno.ENOSPC, "write failed")}, "insufficient_space"),
            ({"message": "not enough space on disk"}, "insufficient_space"),
            ({"error": OSError(errno.EIO, "read failed")}, "io_error"),
            ({"tool_exit_code": -11}, "tool_crash"),
            ({"code": "TOOL_NOT_FOUND"}, "tool_missing"),
            ({"error": KeyboardInterrupt()}, "cancelled"),
            ({"error": RuntimeError()}, "runtime_error"),
        ):
            with self.subTest(reason=reason):
                outcome = classify_outcome(**diagnostics)
                self.assertEqual(ErrorClass.TRANSIENT_FAILURE, outcome.error_class)
                self.assertTrue(outcome.retryable)
                self.assertEqual((reason, 10), (outcome.reason_code, outcome.exit_code))
        outcome = classify_outcome(True)
        self.assertEqual((ErrorClass.OK, False, "ok", 0), (
            outcome.error_class, outcome.retryable, outcome.reason_code, outcome.exit_code,
        ))

    def test_cli_argument_failure_uses_standardized_exit_code(self):
        process = subprocess.run(
            [sys.executable, "-B", str(ROOT / "pan_machine.py")],
            capture_output=True, text=True, timeout=10,
        )
        outcome = classify_outcome(code="invalid_request")
        self.assertEqual(outcome.exit_code, process.returncode)
        data = json.loads(process.stdout)
        self.assertEqual(outcome.fields(), {key: data[key] for key in outcome.fields()})


@unittest.skipUnless(SEVEN_ZIP, "The real 7zz executable is required")
class NativeArchiveTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        runtime = str(self.root / "profile")
        self.env = {
            **os.environ, "SEVEN_ZIP": SEVEN_ZIP, "LOCALAPPDATA": runtime,
            "XDG_CONFIG_HOME": runtime, "XDG_STATE_HOME": runtime, "XDG_DATA_HOME": runtime,
        }
        self.env.pop("GAM_STEGO_PASSWORDS", None)
        (self.root / "payload.txt").write_bytes(PAYLOAD)

    def check_machine(self, archive, label, expected, *flags, entrypoint="pan_machine.py"):
        result = self.root / (label + ".json")
        process = subprocess.run(
            [sys.executable, "-B", str(ROOT / entrypoint), "--input", str(archive),
             "--output", str(self.root / label), "--result", str(result),
             "--progress-jsonl", "-", *flags],
            capture_output=True, text=True, env=self.env, cwd=self.root, timeout=30,
        )
        self.assertEqual(expected.exit_code, process.returncode, process.stdout)
        data = json.loads(process.stdout)
        terminal, = [event for event in map(json.loads, process.stderr.splitlines())
                     if event["event"] == "finished"]
        for key, value in expected.fields().items():
            self.assertEqual(value, data[key], key)
            self.assertEqual(value, terminal[key], key)
        if result.exists():
            from pan_machine import stdout_summary
            full = json.loads(result.read_text(encoding="utf-8"))
            self.assertEqual(data, stdout_summary(full))
            data = full
        return data

    def test_real_rar5_listing_and_delivery(self):
        archive = self.root / "healthy.rar"
        archive.write_bytes(rar5_fixture())
        listing = subprocess.run([SEVEN_ZIP, "l", "-slt", str(archive)], check=True,
                                 capture_output=True, text=True, timeout=20).stdout
        self.assertIn("Type = Rar5", listing)
        for attribute in ("Attributes = A", "Alternate Stream = -", "Symbolic Link = ",
                          "Hard Link = ", "Copy Link = "):
            self.assertIn(attribute + "\n", listing)
        self.assertEqual([], ArchiveContentInspector()._parse_seven_zip_listing(listing).warnings)
        data = self.check_machine(archive, "rar-delivery", classify_outcome(True))
        self.assertEqual(PAYLOAD, Path(data["files"][0]).read_bytes())
        self.assertEqual(rar5_fixture(), archive.read_bytes())

    def test_real_7zz_extracts_7z_and_zip_with_sns_disabled(self):
        for extension in ("7z", "zip"):
            with self.subTest(extension=extension):
                archive = self.root / f"sample.{extension}"
                subprocess.run(
                    [SEVEN_ZIP, "a", f"-t{extension}", str(archive), "payload.txt"],
                    cwd=self.root, capture_output=True, check=True, timeout=20,
                )
                original = hashlib.sha256(archive.read_bytes()).hexdigest()
                target = self.root / f"native-{extension}"
                native = subprocess.run(
                    [SEVEN_ZIP, "x", "-sns-", f"-o{target}", "-y", str(archive)],
                    capture_output=True, text=True, check=True, timeout=20,
                )
                self.assertIn("Everything is Ok", native.stdout)
                self.assertEqual(PAYLOAD, (target / "payload.txt").read_bytes())
                data = self.check_machine(archive, f"app-{extension}", classify_outcome(True))
                self.assertEqual(PAYLOAD, Path(data["files"][0]).read_bytes())
                self.assertEqual(original, hashlib.sha256(archive.read_bytes()).hexdigest())

    def test_machine_permanent_and_transient_failures(self):
        corrupt = self.root / "timeout.rar"
        corrupt.write_bytes(rar5_fixture(corrupt=True))
        unknown = self.root / "unknown.7z"
        unknown.write_bytes(b"Unrecognized input")
        malformed = self.root / "invalid-stego.png"
        # A structurally complete PNG IEND followed by a truncated STEGO header.
        malformed.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x00IEND\xae\x42\x60\x82STEGO")
        special = self.root / "symlink.zip"
        link = ZipInfo("fixture-link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        with ZipFile(special, "w") as archive:
            archive.writestr(link, "payload.txt")
        for source, code in (
            (corrupt, "corrupt_archive"), (unknown, "unknown_archive"),
            (special, "unsafe_member"), (malformed, "invalid_stego"),
            (self.root / "absent.zip", "io_error"),
        ):
            with self.subTest(reason=code):
                data = self.check_machine(source, "result-" + code, classify_outcome(code=code))
                self.assertEqual(0, data["file_count"])
        data = self.check_machine(
            unknown, "dry-invalid", classify_outcome(code="unknown_archive"), "--dry-run",
        )
        self.assertEqual("failed", data["status"])

    def test_service_exposes_quota_and_cancelled_outcomes(self):
        archive = self.root / "fixture.zip"
        with ZipFile(archive, "w") as fixture:
            fixture.writestr("payload.txt", PAYLOAD)
        service = GameArchiveService(
            settings=Settings(seven_zip_path=Path(SEVEN_ZIP), max_extracted_files=0,
                              auto_try_password=False, auto_empty_folder_passwords=False),
            history_storage=HistoryStorage(self.root / "history.json"),
            log_directory=self.root / "logs",
        )
        for code, is_cancelled in (("archive_limit_exceeded", False), ("cancelled", True)):
            events = []
            report = service.execute_task(
                archive, cancelled=lambda: is_cancelled, progress_jsonl_callback=events.append,
            )
            for field, expected in classify_outcome(code=code).fields().items():
                self.assertEqual(expected, getattr(report, field), field)
                self.assertEqual(expected, events[-1][field], field)

    @unittest.skipUnless(FFMPEG and FFPROBE, "Native ffmpeg and ffprobe are required")
    def test_main_cli_ffprobe_finds_corrupt_video_after_delivery(self):
        video = self.root / "valid.mp4"
        subprocess.run(
            [FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=size=32x32:rate=1",
             "-frames:v", "1", "-c:v", "mpeg4", str(video)],
            capture_output=True, check=True, timeout=20,
        )
        corrupt = self.root / "decoy.mp4"
        corrupt.write_bytes(video.read_bytes()[:32])
        archive = self.root / "videos.zip"
        with ZipFile(archive, "w") as fixture:
            fixture.write(video, video.name)
            fixture.write(corrupt, corrupt.name)
        data = self.check_machine(
            archive, "verify-video", classify_outcome(True), "--verify-ffprobe", entrypoint="main.py",
        )
        report, = data["wrapped_media_verification"]
        self.assertTrue(report["ffprobe_available"])
        self.assertEqual(2, report["scanned_file_count"])
        self.assertEqual([], report["findings"])
        self.assertEqual([{"path": "decoy.mp4", "reason_code": "unplayable_video"}],
                         report["video_findings"])
        self.assertFalse(report["clean"])


class ProbeAvailabilityTests(unittest.TestCase):
    def test_disabled_or_missing_ffprobe_keeps_magic_inspection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "plain.mp4").write_bytes(b"plain undecodable data")
            with ZipFile(root / "archive.mp4", "w") as archive:
                archive.writestr("payload.txt", PAYLOAD)
            with patch("security.post_extract_verifier.shutil.which", return_value=None) as which:
                disabled = verify_no_wrapped_media(root)
                which.assert_not_called()
                missing = verify_no_wrapped_media(root, use_ffprobe=True)
                which.assert_called_once_with("ffprobe")
            self.assertIsNone(disabled.ffprobe_available)
            self.assertFalse(missing.ffprobe_available)
            self.assertEqual(2, missing.scanned_file_count)
            self.assertEqual(["archive.mp4"], [finding.path for finding in missing.findings])
            self.assertEqual([], missing.scan_errors)
            self.assertEqual([], missing.video_findings)


if __name__ == "__main__":
    unittest.main()
