"""Coverage for capacity, selective extraction, and read-only media verification."""

import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import warnings
import zipfile
import zlib
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from config.config_loader import ConfigLoader
from config.settings import Settings
from execution.models import ExtractionPlan
from extractor.extractor_models import ExtractionStatus
from extractor.seven_zip import SevenZipExtractor
from rules.password_rules import strip_empty_folder_password_prefixes
from security.archive_content_inspector import BatchPlan, inspect_dry_run_capacity
from security.post_extract_verifier import verify_no_wrapped_media
from tools.models import ToolName
from tools.tool_manager import ToolManager


# Minimal empty archives accepted by 7zz t, plus a standard liblz4 frame.
RAR4 = bytes.fromhex("526172211a0700cf907300000d0000000000000004b07b00000700")
RAR5 = bytes.fromhex("526172211a070100c51a33320301000019b23a3503050000")
LZ4 = bytes.fromhex(
    "04224d186040821500008073796e746865746963206c7a34207061796c6f616400000000"
)
# STEGO with deterministic synthetic salt/nonce and an AES-GCM-encrypted RAR5.
STEGO = bytes.fromhex(
    "535445474f0000000000000050000102030405060708090a0b0c0d0e0f101112131415161718191a1b"
    "486ebf2e7ea966a28676190513969b3899d462f1db9f4a30376e5d4d64856f797015ab2cc5cb1ffed"
    "9821b4294e672a969177e95"
)


def png_chunk(kind: bytes, data: bytes = b"") -> bytes:
    return struct.pack("!I", len(data)) + kind + data + struct.pack("!I", zlib.crc32(kind + data))


def one_pixel_png(extra: bytes = b"") -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", struct.pack("!2I5B", 1, 1, 8, 2, 0, 0, 0))
        + extra
        + png_chunk(b"IDAT", zlib.compress(bytes(4)))
        + png_chunk(b"IEND")
    )


class TemporaryWorkspaceTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)


class CapacityAndExtractionIntegrationTests(TemporaryWorkspaceTests):
    def setUp(self):
        super().setUp()
        self.manager = ToolManager()
        info = self.manager.get_tool_status(ToolName.SEVEN_ZIP)
        if not info.verified:
            self.skipTest("A real 7-Zip binary is required")
        self.seven_zip = str(info.path)
        self.source = self.root / "input"
        self.source.mkdir()
        (self.source / "nested").mkdir()
        (self.source / "z-empty").mkdir()
        self.payloads = {
            "a-large.bin": b"a" * 120,
            "nested/中文 = 数据.bin": b"b" * 20,
            "nested/other.bin": b"c" * 30,
        }
        for name, payload in self.payloads.items():
            (self.source / name).write_bytes(payload)

    def make_7z(self, password=None):
        archive = self.root / "fixture.7z"
        command = [self.seven_zip, "a", "-t7z", "-sccUTF-8", str(archive), "."]
        if password:
            command.extend((f"-p{password}", "-mhe=on"))
        subprocess.run(command, cwd=self.source, capture_output=True, check=True, timeout=15)
        return archive

    def test_real_listing_capacity_batches_and_missing_target(self):
        archive = self.make_7z()
        target = self.root / "missing" / "nested" / "target"
        report = inspect_dry_run_capacity(archive, target, safety_reserve_bytes=0)
        self.assertTrue(report.fits_single_pass)
        self.assertEqual(170, report.total_uncompressed_bytes)
        self.assertEqual(3, report.file_count)
        self.assertEqual([], report.suggested_batches)
        self.assertFalse(target.exists())
        self.assertEqual({"nested", "z-empty"}, {entry.path for entry in report.members if entry.is_dir})
        self.assertEqual(
            {name: len(payload) for name, payload in self.payloads.items()},
            {entry.path.replace("\\", "/"): entry.size_bytes for entry in report.members if not entry.is_dir},
        )

        with patch(
            "security.archive_content_inspector.shutil.disk_usage",
            return_value=SimpleNamespace(free=90),
        ) as disk_usage:
            tight = inspect_dry_run_capacity(
                archive, target, safety_reserve_bytes=30, seven_zip_bin=self.seven_zip
            )
        disk_usage.assert_called_once_with(self.root.resolve())
        self.assertFalse(tight.fits_single_pass)
        self.assertEqual(-110, tight.safety_margin_bytes)
        self.assertEqual(
            [(1, 120, True), (2, 50, False)],
            [(batch.batch_index, batch.total_bytes, batch.exceeds_budget) for batch in tight.suggested_batches],
        )
        payload = json.loads(json.dumps(tight.to_dict()))
        self.assertEqual(str(target.resolve()), payload["target_dir"])
        self.assertTrue(payload["suggested_batches"][0]["exceeds_budget"])
        self.assertFalse(BatchPlan(1, ["member.bin"], 1).to_dict()["exceeds_budget"])

        explicit = inspect_dry_run_capacity(
            archive, target, safety_reserve_bytes=0, batch_max_bytes=35,
        )
        self.assertTrue(explicit.fits_single_pass)
        self.assertEqual(
            [entry.size_bytes for entry in explicit.members if not entry.is_dir],
            [batch.total_bytes for batch in explicit.suggested_batches],
        )

    def test_encrypted_listing_and_selected_extraction_with_progress(self):
        password = "synthetic-w1b-fixture-2026"
        archive = self.make_7z(password)
        initial_digest = hashlib.sha256(archive.read_bytes()).digest()
        report = inspect_dry_run_capacity(
            archive, self.root, password=password, safety_reserve_bytes=0,
        )
        self.assertEqual(3, report.file_count)
        self.assertNotIn(password, json.dumps(report.to_dict()))
        wrong_password = "synthetic-w1b-incorrect"
        with self.assertRaisesRegex(ValueError, "7-Zip listing failed") as failure:
            inspect_dry_run_capacity(archive, self.root, password=wrong_password)
        self.assertNotIn(wrong_password, str(failure.exception))

        member = next(entry.path for entry in report.members if "中文" in entry.path)
        out = self.root / "selected"
        plan = ExtractionPlan(archive, "7Z", ToolName.SEVEN_ZIP, out, requires_password=True)
        progress = []
        temp_dir = self.root / "temp"
        temp_dir.mkdir()
        popen = subprocess.Popen
        listfiles = []

        def track_listfile(command, *args, **kwargs):
            self.assertIn("-bsp1", command)
            self.assertIn("-scsUTF-8", command)
            self.assertNotIn(password, "\n".join(command))
            listfile = Path(next(arg[1:] for arg in command if arg.startswith("@")))
            self.assertEqual(f'"{member}"\n', listfile.read_text(encoding="utf-8"))
            listfiles.append(listfile)
            return popen(command, *args, **kwargs)

        with patch("tempfile.tempdir", str(temp_dir)), patch(
            "extractor.seven_zip.subprocess.Popen", side_effect=track_listfile,
        ):
            result = SevenZipExtractor(tool_manager=self.manager).extract(
                plan, password=password, members=[member],
                on_progress=lambda percent, line: progress.append((percent, line)),
            )
        self.assertTrue(result.success, result.error)
        extracted = {
            path.relative_to(out).as_posix(): path.read_bytes()
            for path in out.rglob("*") if path.is_file()
        }
        self.assertEqual({"nested/中文 = 数据.bin": b"b" * 20}, extracted)
        percentages = [percent for percent, _ in progress]
        self.assertTrue(percentages)
        self.assertTrue(all(type(percent) is int and 0 <= percent <= 100 for percent in percentages))
        self.assertEqual(sorted(set(percentages)), percentages)
        self.assertNotIn(password, repr(progress))
        self.assertEqual(1, len(listfiles))
        self.assertFalse(listfiles[0].exists())
        self.assertEqual(initial_digest, hashlib.sha256(archive.read_bytes()).digest())

    @unittest.skipUnless(os.name == "posix", "Literal wildcard filenames require POSIX")
    def test_wildcards_and_spaced_member_names_stay_literal(self):
        archive = self.root / "exact.zip"
        with zipfile.ZipFile(archive, "w") as fixture:
            for name in ("data*.txt", "data1.txt", " spaced.txt ", "spaced.txt"):
                fixture.writestr(name, name)
        out = self.root / "exact"
        plan = ExtractionPlan(archive, "ZIP", ToolName.SEVEN_ZIP, out)
        result = SevenZipExtractor(tool_manager=self.manager).extract(
            plan, members=["data*.txt", " spaced.txt "],
        )
        self.assertTrue(result.success, result.error)
        self.assertEqual({"data*.txt", " spaced.txt "}, {path.name for path in out.iterdir()})

    def test_real_7z_members_and_png_trailer(self):
        archive = self.make_7z()
        output = self.root / "output"
        output.mkdir()
        for name, data in (("archive.MP4", archive.read_bytes()), ("trailer.png", one_pixel_png() + archive.read_bytes())):
            (output / name).write_bytes(data)
        corrupted = bytearray(archive.read_bytes())
        corrupted[8] ^= 1
        (output / "bad-header.jpg").write_bytes(corrupted)
        corrupted[8] ^= 1
        next_header = 32 + int.from_bytes(corrupted[12:20], "little")
        corrupted[next_header] ^= 1
        (output / "bad-next-header.pdf").write_bytes(corrupted)

        report = verify_no_wrapped_media(output)
        self.assertEqual(4, report.scanned_file_count)
        self.assertEqual(
            [("archive.MP4", "7Z", "7Z", 0), ("trailer.png", "PNG_TRAILING_ARCHIVE", "7Z", len(one_pixel_png()))],
            [(finding.path, finding.kind, finding.archive_format, finding.offset) for finding in report.findings],
        )

    def test_real_capacity_batch_flows_into_extraction_and_final_verification(self):
        inner = self.make_7z()
        wrapper = self.source / "disguised.mp4"
        wrapper.write_bytes(inner.read_bytes())
        outer = self.root / "outer.7z"
        subprocess.run(
            [self.seven_zip, "a", str(outer), wrapper.name, "a-large.bin"],
            cwd=self.source, capture_output=True, check=True, timeout=15,
        )
        target = self.root / "delivery"
        capacity = inspect_dry_run_capacity(
            outer, target, safety_reserve_bytes=0,
            batch_max_bytes=wrapper.stat().st_size,
        )
        selected = next(batch for batch in capacity.suggested_batches if wrapper.name in batch.members)
        self.assertEqual([wrapper.name], selected.members)
        plan = ExtractionPlan(outer, "7Z", ToolName.SEVEN_ZIP, target)
        result = SevenZipExtractor(tool_manager=self.manager).extract(plan, members=selected.members)
        self.assertTrue(result.success, result.error)
        self.assertEqual([wrapper.name], [path.name for path in target.iterdir()])
        verification = verify_no_wrapped_media(target)
        self.assertEqual(1, verification.finding_count)
        self.assertEqual("7Z", verification.findings[0].kind)


class SelectiveExtractionSafetyTests(TemporaryWorkspaceTests):
    def setUp(self):
        super().setUp()
        archive = self.root / "fixture.7z"
        archive.write_bytes(b"placeholder")
        self.plan = ExtractionPlan(archive, "7Z", ToolName.SEVEN_ZIP, self.root / "out")
        self.manager = Mock()
        self.manager.get_tool_status.return_value = SimpleNamespace(
            available=True, verified=True, path=Path(sys.executable),
        )

    def test_rejects_bad_listfiles_before_starting_tool(self):
        extractor = SevenZipExtractor(tool_manager=self.manager)
        selections = (
            [], [""], ["-switch"], ["a\0b"], ["../escape"], ["dir\\..\\escape"],
            ["/absolute"], ["\\rooted"], ["C:relative"], ["C:\\absolute"],
            ["file\nsecond"], ["./"],
        )
        for members in selections:
            with self.subTest(members=members):
                result = extractor.extract(self.plan, members=members)
                self.assertIs(result.status, ExtractionStatus.FAILED)
                self.assertFalse(self.plan.output_path.exists())
        self.manager.check_tool.assert_not_called()

    def test_progress_streams_before_exit_and_redacts_tool_output(self):
        callback_seen = self.root / "callback-seen"
        script = (
            "import pathlib, sys, time\n"
            "password = sys.stdin.readline().strip()\n"
            "sys.stdout.write('2'); sys.stdout.flush()\n"
            "time.sleep(0.03)\n"
            "sys.stdout.write('0% ' + password + '\\r'); sys.stdout.flush()\n"
            "while not pathlib.Path(sys.argv[1]).exists(): time.sleep(0.01)\n"
            "sys.stdout.write('10% too late\\n20% repeated\\b70% done\\n100%'); sys.stdout.flush()\n"
            "sys.stderr.write('wrong password: ' + password + '\\n' + 'x' * 100000)\n"
            "sys.exit(2)\n"
        )
        extractor = SevenZipExtractor(tool_manager=self.manager, timeout_seconds=5)
        popen = subprocess.Popen
        password = "synthetic-stream-fixture"
        lines = []

        def callback(percent, line):
            lines.append((percent, line))
            callback_seen.touch()

        def launch(command, *args, **kwargs):
            return popen([sys.executable, "-u", "-c", script, str(callback_seen)], *args, **kwargs)

        with patch("extractor.seven_zip.subprocess.Popen", side_effect=launch):
            result = extractor.extract(self.plan, password=password, on_progress=callback)
        self.assertIs(result.status, ExtractionStatus.WRONG_PASSWORD)
        self.assertEqual([(20, "20% [REDACTED]"), (70, "70% done"), (100, "100%")], lines)
        self.assertNotIn(password, result.error)

    def test_progress_cancellation_and_timeout_reap_child_and_remove_listfile(self):
        popen = subprocess.Popen
        for mode in ("cancelled", "timeout"):
            with self.subTest(mode=mode):
                output = self.root / mode
                plan = ExtractionPlan(self.plan.archive_path, "7Z", ToolName.SEVEN_ZIP, output)
                children, listfiles, progress = [], [], []

                def launch(command, *args, **kwargs):
                    listfiles.append(Path(next(arg[1:] for arg in command if arg.startswith("@"))))
                    child = popen(
                        [sys.executable, "-u", "-c", "import time; print('42%'); time.sleep(20)"],
                        *args, **kwargs,
                    )
                    children.append(child)
                    return child

                extractor = SevenZipExtractor(tool_manager=self.manager, timeout_seconds=1)
                with patch("extractor.seven_zip.subprocess.Popen", side_effect=launch):
                    result = extractor.extract(
                        plan, members=["safe.bin"],
                        cancelled=lambda: mode == "cancelled" and bool(progress),
                        on_progress=lambda percent, line: progress.append(percent),
                    )
                self.assertFalse(result.success)
                self.assertIn("取消" if mode == "cancelled" else "超时", result.message)
                self.assertEqual([42], progress)
                self.assertIsNotNone(children[0].returncode)
                self.assertFalse(listfiles[0].exists())


class PasswordCapacityAndWrappedMediaUnitTests(TemporaryWorkspaceTests):
    def test_prefixes_keep_raw_then_add_one_candidate(self):
        for original in (
            "解压缩密码：abc", "解压密码=abc", "解压码-abc", "提取码_abc", "密码 abc",
            "口令abc", "PASSWORD:abc", "Passwd=abc", "pWd-[abc]", "PW【abc】",
            "【密码：abc】", "[PassWord : 【abc】]", "密码：abc】",
        ):
            with self.subTest(original=original):
                self.assertEqual([original, "abc"], strip_empty_folder_password_prefixes(f" {original} "))
        self.assertEqual(["abc"], strip_empty_folder_password_prefixes("  abc "))
        self.assertEqual(["密码"], strip_empty_folder_password_prefixes("密码"))
        self.assertEqual(["密码：[]"], strip_empty_folder_password_prefixes("密码：[]"))
        self.assertEqual([], strip_empty_folder_password_prefixes(" \t"))

    def test_config_defaults_round_trip_and_invalid_input_redaction(self):
        config_path = self.root / "config.json"
        loader = ConfigLoader(config_path)
        defaults = loader.load()
        self.assertTrue(defaults.auto_empty_folder_passwords)
        self.assertFalse(defaults.verify_no_wrapped_media)
        self.assertEqual([], defaults.stego_passwords)
        defaults.stego_passwords.append("synthetic")
        self.assertEqual([], Settings().stego_passwords)

        candidate = " 合成 fixture "
        configured = Settings(
            auto_empty_folder_passwords=False,
            stego_passwords=[candidate],
            verify_no_wrapped_media=True,
        )
        fields = ("auto_empty_folder_passwords", "stego_passwords", "verify_no_wrapped_media")
        serialized = {key: value for key, value in asdict(configured).items() if key in fields}
        config_path.write_text(json.dumps(serialized), encoding="utf-8")
        restored = loader.load()
        self.assertEqual(configured, restored)
        self.assertEqual([], loader.warnings)
        self.assertNotIn(candidate, repr(restored))

        config_path.write_text(json.dumps({
            "auto_empty_folder_passwords": 1,
            "stego_passwords": [candidate, 7],
            "verify_no_wrapped_media": "true",
        }), encoding="utf-8")
        with warnings.catch_warnings(record=True) as captured:
            warnings.simplefilter("always")
            self.assertEqual(Settings(), loader.load())
        self.assertEqual(3, len(captured))
        self.assertNotIn(candidate, repr(loader.warnings))

    def test_capacity_parses_folder_records_and_rejects_incomplete_listing(self):
        target = self.root / "missing"
        listing = (
            "Path = ignored.7z\r\nSize = 444\r\n----------\r\n"
            "Path = dir\r\nFolder = +\r\n\r\n"
            "Path = dir/has = equals\r\nSize = 2\r\nFolder = -\r\n"
            "Path = dir/zero\r\nSize = 0\r\n"
        )
        with patch("security.archive_content_inspector.subprocess.run") as run:
            run.return_value = SimpleNamespace(returncode=0, stdout=listing)
            report = inspect_dry_run_capacity(self.root / "a.7z", target, seven_zip_bin="7zz")
            self.assertEqual(2, report.file_count)
            self.assertEqual(2, report.total_uncompressed_bytes)
            self.assertEqual(["dir", "dir/has = equals", "dir/zero"], [member.path for member in report.members])
            for damaged in (listing.replace("----------", ""), listing.replace("Size = 2", "Size = -1")):
                with self.subTest(damaged=damaged):
                    run.return_value.stdout = damaged
                    with self.assertRaises(ValueError):
                        inspect_dry_run_capacity(self.root / "a.7z", target, seven_zip_bin="7zz")

    def test_wrapped_formats_and_genuine_headers_without_writes(self):
        plain_png = one_pixel_png()
        output = self.root / "output"
        output.mkdir()
        nested = output / "nested"
        nested.mkdir()
        fixtures = {
            "nested/rar4.jpg": RAR4,
            "nested/rar5.pdf": RAR5,
            "frame.mp4": LZ4,
            "payload.WEBP": STEGO,
            "encrypted.png": plain_png + STEGO,
            "rar4-tail.png": plain_png + RAR4,
            "rar5-tail.png": plain_png + RAR5,
            "visible.pdf": b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n",
            "visible.mp4": struct.pack("!I4s4sI4s", 20, b"ftyp", b"isom", 0, b"isom"),
            "visible.jpg": b"\xff\xd8\xff\xe0\0\x10JFIF\0",
            "visible.png": plain_png,
            "embedded-decoy.png": one_pixel_png(png_chunk(b"raNd", png_chunk(b"IEND") + RAR5)),
            "short-stego.png": plain_png + STEGO[:-1],
            "ignored.bin": RAR4,
        }
        for name, data in fixtures.items():
            (output / name).write_bytes(data)
        archive = output / "archive.avi"
        with zipfile.ZipFile(archive, "w") as zipped:
            zipped.writestr("sample.txt", "synthetic ZIP")
        (output / "zip-tail.png").write_bytes(plain_png + archive.read_bytes())
        with zipfile.ZipFile(output / "empty.zip.pdf", "w"):
            pass

        def snapshot():
            return {path: hashlib.sha256(path.read_bytes()).digest() for path in output.rglob("*") if path.is_file()}

        original = snapshot()
        report = verify_no_wrapped_media(output)
        self.assertEqual(original, snapshot())
        self.assertEqual(len(original) - 1, report.scanned_file_count)
        self.assertEqual([], report.scan_errors)
        self.assertEqual({
            "nested/rar4.jpg": ("RAR4", "RAR4", 0),
            "nested/rar5.pdf": ("RAR5", "RAR5", 0),
            "frame.mp4": ("LZ4", "LZ4", 0),
            "payload.WEBP": ("STEGO", "STEGO", 0),
            "encrypted.png": ("STEGO", "STEGO", len(plain_png)),
            "rar4-tail.png": ("PNG_TRAILING_ARCHIVE", "RAR4", len(plain_png)),
            "rar5-tail.png": ("PNG_TRAILING_ARCHIVE", "RAR5", len(plain_png)),
            "archive.avi": ("ZIP", "ZIP", 0),
            "zip-tail.png": ("PNG_TRAILING_ARCHIVE", "ZIP", len(plain_png)),
            "empty.zip.pdf": ("ZIP", "ZIP", 0),
        }, {
            finding.path: (finding.kind, finding.archive_format, finding.offset)
            for finding in report.findings
        })
        serialized = json.loads(json.dumps(report.to_dict()))
        self.assertEqual(10, serialized["finding_count"])
        self.assertFalse(serialized["clean"])

        clean = self.root / "clean"
        clean.mkdir()
        (clean / "genuine.PNG").write_bytes(plain_png)
        self.assertTrue(verify_no_wrapped_media(clean).clean)
        self.assertFalse(verify_no_wrapped_media(clean / "missing").clean)

    def test_wrapped_media_scan_does_not_follow_symlinks(self):
        output = self.root / "output"
        output.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        archive = outside / "wrapped.jpg"
        archive.write_bytes(RAR4)
        try:
            (output / "linked.jpg").symlink_to(archive)
            (output / "linked-directory").symlink_to(outside, target_is_directory=True)
        except OSError as error:
            self.skipTest(f"Symlinks are unavailable: {error}")
        report = verify_no_wrapped_media(output)
        self.assertEqual(0, report.scanned_file_count)
        self.assertEqual([], report.findings)
        self.assertEqual(2, len(report.scan_errors))
        self.assertFalse(report.clean)
