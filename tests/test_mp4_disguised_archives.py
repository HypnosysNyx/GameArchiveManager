"""Regression tests for disguised .mp4 archive detection, recursion, and diagnostics."""

import shutil
import struct
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

from analyzer.archive_analyzer import ArchiveAnalyzer
from analyzer.embedded_detector import EmbeddedArchiveDetector, EmbeddedValidationResult
from analyzer.volume_detector import SplitArchiveDetector
from application.app_service import GameArchiveService
from config.settings import Settings
from extractor.seven_zip import SevenZipExtractor


class Mp4DisguisedArchiveTests(unittest.TestCase):
    """End-to-end and unit regressions for disguised .mp4 archive chains."""

    def test_embedded_zip64_inside_mp4_is_validated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mp4 = Path(tmp) / "movie_zip64.mp4"
            mp4_header = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64
            local_header = (
                struct.pack("<4s5H3L2H", b"PK\x03\x04", 45, 0, 0, 0, 0, 0, 0, 0, 8, 0)
                + b"game.exe"
            )
            cd_offset = len(local_header)
            cd_entry = b"PK\x01\x02" + b"\x00" * 42
            cd_size = len(cd_entry)
            z64_eocd_offset = cd_offset + cd_size
            z64_eocd = struct.pack(
                "<4sQHHLLQQQQ",
                b"PK\x06\x06",
                44,
                45,
                45,
                0,
                0,
                1,
                1,
                cd_size,
                cd_offset,
            )
            z64_locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, z64_eocd_offset, 1)
            eocd = struct.pack(
                "<4s4H2LH",
                b"PK\x05\x06",
                0,
                0,
                0xFFFF,
                0xFFFF,
                0xFFFFFFFF,
                0xFFFFFFFF,
                0,
            )
            mp4.write_bytes(mp4_header + local_header + cd_entry + z64_eocd + z64_locator + eocd)

            candidate = EmbeddedArchiveDetector().detect(mp4)
            self.assertIsNotNone(candidate)
            self.assertEqual(candidate.format, "ZIP")
            self.assertEqual(candidate.offset, len(mp4_header))
            self.assertEqual(candidate.validation_result, EmbeddedValidationResult.VALID)

    def test_embedded_zip64_sentinel_without_locator_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mp4 = Path(tmp) / "bogus_zip64.mp4"
            mp4_header = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
            local_header = (
                struct.pack("<4s5H3L2H", b"PK\x03\x04", 45, 0, 0, 0, 0, 0, 0, 0, 8, 0)
                + b"game.exe"
            )
            eocd = struct.pack(
                "<4s4H2LH",
                b"PK\x05\x06",
                0,
                0,
                0xFFFF,
                0xFFFF,
                0xFFFFFFFF,
                0xFFFFFFFF,
                0,
            )
            mp4.write_bytes(mp4_header + local_header + eocd)

            self.assertIsNone(EmbeddedArchiveDetector().detect(mp4))

    def test_disguised_split_mp4_001_detected_only_with_valid_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            part1 = root / "game.mp4.001"
            part2 = root / "game.mp4.002"
            part1.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"\x00" * 64)
            part2.write_bytes(b"\x00" * 64)

            detector = SplitArchiveDetector()
            volume_set = detector.detect(part1)
            self.assertIsNotNone(volume_set)
            self.assertEqual(volume_set.archive_format, "7Z")
            self.assertEqual(volume_set.missing_files, [])
            self.assertEqual(len(volume_set.volume_files), 2)

            # Plain video chunks without archive headers must NOT be treated as archives.
            plain1 = root / "clip.mp4.001"
            plain2 = root / "clip.mp4.002"
            plain1.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32)
            plain2.write_bytes(b"\x00" * 32)
            self.assertIsNone(detector.detect(plain1))

    def test_seven_zip_type_flag_added_for_disguised_mp4(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_7z = root / "movie.mp4"
            fake_7z.write_bytes(b"7z\xbc\xaf\x27\x1c")
            fake_rar5 = root / "video.mp4"
            fake_rar5.write_bytes(b"Rar!\x1a\x07\x01\x00")
            normal_7z = root / "normal.7z"
            normal_7z.write_bytes(b"7z\xbc\xaf\x27\x1c")

            self.assertEqual(SevenZipExtractor._seven_zip_type_flag(fake_7z, "7Z"), "-t7z")
            self.assertEqual(SevenZipExtractor._seven_zip_type_flag(fake_rar5, "RAR"), "-trar5")
            self.assertIsNone(SevenZipExtractor._seven_zip_type_flag(normal_7z, "7Z"))

    def test_timeout_setting_propagates_to_embedded_limits(self) -> None:
        settings = Settings(extraction_timeout_seconds=1234)
        service = GameArchiveService(settings=settings)
        executor = service._create_task_executor(service._create_tool_manager())
        self.assertEqual(executor.coordinator.embedded_limits["timeout_seconds"], 1234)
        self.assertEqual(executor.coordinator.embedded_limits["process_timeout_seconds"], 1234)

    def test_additional_media_extensions_allowed_for_embedded_scan(self) -> None:
        for ext in (".mp4", ".mkv", ".gif", ".avi", ".mov", ".webm", ".ts", ".flv"):
            self.assertTrue(ArchiveAnalyzer._allows_embedded_scan(Path(f"sample{ext}")))
        for blocked in (".exe", ".dll", ".dat", ".bin", ".pak"):
            self.assertFalse(ArchiveAnalyzer._allows_embedded_scan(Path(f"sample{blocked}")))

    @unittest.skipUnless(shutil.which("7z"), "7z binary required for real extraction test")
    def test_outer_zip_with_inner_empty_folder_password_unlocks_disguised_mp4(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task_dir = root / "task"
            task_dir.mkdir()
            payload = root / "game.exe"
            payload.write_bytes(b"MZ" + b"game-payload" * 100)

            enc_7z = root / "inner_enc.7z"
            subprocess.run(
                ["7z", "a", "-pinnerpwd999", "-mhe=on", str(enc_7z), str(payload)],
                check=True,
                capture_output=True,
            )
            inner_mp4 = root / "movie.mp4"
            inner_mp4.write_bytes(enc_7z.read_bytes())

            outer_zip = task_dir / "outer.zip"
            with zipfile.ZipFile(outer_zip, "w") as zf:
                zf.write(inner_mp4, arcname="movie.mp4")
                zf.writestr("innerpwd999/", "")

            service = GameArchiveService(settings=Settings())
            report = service.execute_task(task_dir)
            self.assertEqual(report.task_status, "COMPLETED")
            self.assertEqual(report.failed_count, 0)
            self.assertEqual(report.success_count, 2)
            self.assertEqual(report.delivery_status, "DELIVERED")
            delivered_games = [
                p for out in report.output_paths for p in Path(out).rglob("game.exe")
            ]
            self.assertEqual(len(delivered_games), 1)
            self.assertEqual(delivered_games[0].read_bytes(), payload.read_bytes())


if __name__ == "__main__":
    unittest.main()
