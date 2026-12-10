"""Exercise PNG restoration and numbered archive assembly with synthetic data."""

import hashlib
import hmac
import os
import random
import shutil
import struct
import subprocess
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from analyzer import stego_detector as stego
from analyzer.archive_analyzer import ArchiveAnalyzer
from analyzer.volume_detector import SplitArchiveDetector, VolumeConflictError, VolumeStagingArea
from scanner.archive_finder import ArchiveFinder, ArchiveScanMode


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack("!I", len(data)) + kind + data + struct.pack("!I", zlib.crc32(kind + data))


_PNG = (
    stego.PNG_SIGNATURE
    + _png_chunk(b"IHDR", struct.pack("!IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
    + _png_chunk(b"IDAT", zlib.compress(b"\0\0"))
    + _png_chunk(b"IEND", b"")
)
_7Z_START = struct.pack("<QQI", 100, 8, 0)
_7Z = b"7z\xbc\xaf\x27\x1c\0\x04" + struct.pack("<I", zlib.crc32(_7Z_START)) + _7Z_START
_ZIP = b"PK\x05\x06" + bytes(18)
_PASSWORD = "fixture passphrase 🗝"
_SEVEN_ZIP = shutil.which("7zz")


def _encrypted(plaintext: bytes, *, pure: bool = True) -> bytes:
    salt, nonce = os.urandom(16), os.urandom(12)
    key = hashlib.pbkdf2_hmac("sha256", _PASSWORD.encode(), salt, 100_000, 32)
    blob = salt + nonce + stego._encrypt_gcm(key, nonce, plaintext, pure)
    return _PNG + struct.pack("!5sQ", b"STEGO", len(blob)) + blob


class StegoTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.cover = self.root / "cover.png"
        self.output = self.root / "restored"

    def test_pure_aes_gcm_known_vector_and_constant_time_tag_comparison(self) -> None:
        key, nonce, message = bytes(32), bytes(12), bytes(16)
        result = bytes.fromhex("cea7403d4d606b6e074ec5d3baf39d18d0d1c8a799996bf0265b98b5d48ab919")
        with patch.object(stego, "AESGCM", None):
            self.assertEqual(result, stego._encrypt_gcm(key, nonce, message, False))
            with patch.object(stego.hmac, "compare_digest", wraps=hmac.compare_digest) as compare:
                self.assertEqual(message, stego._decrypt_gcm(key, nonce, result, False))
                compare.assert_called_once_with(result[-16:], result[-16:])
                bad_tag = result[:-1] + bytes([result[-1] ^ 1])
                with patch.object(stego, "_gcm_ctr") as decrypt:
                    with self.assertRaises(stego.StegoRestoreError):
                        stego._decrypt_gcm(key, nonce, bad_tag, False)
                    decrypt.assert_not_called()
                self.assertEqual(2, compare.call_count)
        self.cover.write_bytes(_encrypted(b"fixture.7z.001\0" + _7Z))
        with patch.object(stego, "AESGCM", None):
            result_without_dependency = stego.restore_stego_volume(self.cover, self.output, [_PASSWORD])
        self.assertEqual(_7Z, result_without_dependency.restored_path.read_bytes())

    @unittest.skipIf(stego.AESGCM is None, "optional cryptography unavailable")
    def test_cryptography_and_pure_python_interoperate_both_ways(self) -> None:
        payload = _7Z + bytes(range(221))
        with patch.object(stego, "AESGCM", wraps=stego.AESGCM) as native:
            for encrypt_pure in (False, True):
                with self.subTest(encrypt_pure=encrypt_pure):
                    self.cover.write_bytes(_encrypted(b"game.7z.001\0" + payload, pure=encrypt_pure))
                    detection = stego.detect_stego_container(self.cover)
                    self.assertTrue(detection.encrypted)
                    self.assertIsNone(detection.archive_format)
                    result = stego.restore_stego_volume(
                        self.cover, self.output / str(encrypt_pure), ["incorrect fixture", _PASSWORD],
                        force_pure_python=not encrypt_pure,
                    )
                    self.assertEqual(("7Z", "game.7z.001"), (result.archive_format, result.filename))
                    self.assertEqual(payload, result.restored_path.read_bytes())
            self.assertEqual(3, native.call_count)  # Native encryption once, decryption twice.

    def test_plain_png_trailers_restore_without_passwords(self) -> None:
        for archive_format, payload in (
            ("7Z", _7Z),
            ("RAR", b"Rar!\x1a\x07\x00payload"),
            ("RAR", b"Rar!\x1a\x07\x01\x00payload"),
            ("ZIP", b"PK\x03\x04payload"),
            ("ZIP", _ZIP),
            ("ZIP", b"PK\x07\x08PK\x03\x04payload"),
        ):
            with self.subTest(payload=payload[:8]):
                self.cover.write_bytes(_PNG + payload)
                detection = stego.detect_stego_container(self.cover)
                self.assertFalse(detection.encrypted)
                self.assertEqual((len(_PNG), len(payload)), (detection.payload_offset, detection.payload_length))
                self.assertEqual(archive_format, detection.archive_format)
                result = stego.restore_stego_volume(self.cover, self.output, ())
                self.assertFalse(result.encrypted)
                self.assertEqual(archive_format, result.archive_format)
                self.assertEqual(payload, result.restored_path.read_bytes())
                result.restored_path.unlink()

    def test_malformed_png_trailer_lengths_and_bad_7z_crc_are_ignored(self) -> None:
        bad_crc = _7Z[:8] + bytes(4) + _7Z[12:]
        for image in (
            _PNG,
            _PNG[:-1],
            stego.PNG_SIGNATURE + struct.pack("!I4s", 0xFFFFFFFF, b"IDAT") + _PNG,
            stego.PNG_SIGNATURE + _png_chunk(b"IEND", b"x") + _ZIP,
            _PNG + b"STEGO",
            _PNG + struct.pack("!5sQ", b"STEGO", 43) + bytes(43),
            _PNG + struct.pack("!5sQ", b"STEGO", 100) + bytes(99),
            _PNG + struct.pack("!5sQ", b"STEGO", 44) + bytes(45),
            _PNG + bad_crc,
            _PNG + _7Z[:31],
        ):
            with self.subTest(size=len(image)):
                self.cover.write_bytes(image)
                self.assertIsNone(stego.detect_stego_container(self.cover))
                self.assertEqual("UNKNOWN", ArchiveAnalyzer().analyze(self.cover).real_format)
        self.cover.write_bytes(_encrypted(b"game.7z.001\0" + _7Z))
        size = stego.detect_stego_container(self.cover).payload_length
        self.assertIsNone(stego.detect_stego_container(self.cover, size - 1))
        self.assertIsNotNone(stego.detect_stego_container(self.cover, size))

    def test_wrong_password_tampered_tag_unsafe_names_and_invalid_frame(self) -> None:
        valid = _encrypted(b"game.7z\0" + _7Z)
        cases = [
            (valid, ["incorrect fixture"], "authentication failed"),
            (valid[:-1] + bytes([valid[-1] ^ 1]), [_PASSWORD], "authentication failed"),
            (_encrypted(b"noseparator"), [_PASSWORD], "filename separator"),
            (_encrypted(b"fake.zip\0bogus"), [_PASSWORD], "Invalid archive header"),
            (_encrypted(b"fake.7z\0" + _7Z[:31]), [_PASSWORD], "Invalid archive header"),
        ]
        for filename in (b"../evil.7z", b"sub/evil.7z", b"sub\\evil.7z", b"C:evil.7z", b"..", b"", b"NUL.rar"):
            cases.append((_encrypted(filename + b"\0" + _7Z), [_PASSWORD], "Unsafe archive filename"))
        for image, passwords, error in cases:
            with self.subTest(error=error):
                self.cover.write_bytes(image)
                with self.assertRaisesRegex(stego.StegoRestoreError, error):
                    stego.restore_stego_volume(self.cover, self.output, passwords, force_pure_python=True)
                self.assertFalse(self.output.exists())

    def test_restore_refuses_existing_output_and_cleans_up_failed_replace(self) -> None:
        self.cover.write_bytes(_PNG + _ZIP)
        self.output.mkdir()
        final = self.output / "cover.zip"
        final.write_bytes(b"a preexisting file")
        with self.assertRaises(FileExistsError):
            stego.restore_stego_volume(self.cover, self.output, ())
        self.assertEqual(b"a preexisting file", final.read_bytes())
        self.assertEqual([final], list(self.output.iterdir()))
        final.unlink()
        with patch.object(stego.os, "replace", side_effect=OSError("fixture publish failure")):
            with self.assertRaisesRegex(OSError, "publish failure"):
                stego.restore_stego_volume(self.cover, self.output, ())
        self.assertEqual([], list(self.output.iterdir()))


class CrossDirectorySplitTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.task = self.root / "task"
        for name in ["1", "2"]:
            (self.task / name).mkdir(parents=True)
        self.detector = SplitArchiveDetector()

    def test_post_index_disguises_require_a_matching_archive_header(self) -> None:
        for name, header, archive_format in (
            ("a.7z.001.pdf", _7Z, "7Z"),
            ("b.7z.001.mp4", _7Z, "7Z"),
            ("c.rar.001.pdf", b"Rar!\x1a\x07\x00", "RAR"),
            ("d.zip.001.pdf", _ZIP, "ZIP"),
            ("e.7z.001.png", _encrypted(b"e.7z.001\0" + _7Z), "STEGO"),
            ("f.zip.001.png", _PNG + _ZIP, "ZIP"),
        ):
            first = self.task / "1" / name
            first.write_bytes(header)
            follower = self.task / "2" / (first.stem.upper()[:-3] + "002")
            follower.write_bytes(b"PK\x03\x04follower with own header")
            info = ArchiveAnalyzer().analyze(first, task_root=self.task)
            self.assertEqual(archive_format, info.real_format)
            self.assertEqual([first, follower], info.volume_files)
            self.assertFalse(info.missing_volume_files)
        decoy = self.task / "1" / "g.7z.001.pdf"
        decoy.write_bytes(b"%PDF-1.5")
        self.assertIsNone(self.detector.detect(decoy))
        self.assertEqual("UNKNOWN", ArchiveAnalyzer().analyze(decoy).real_format)
        finder = ArchiveFinder()
        for mode in ArchiveScanMode:
            found = finder.find(self.task, mode)
            self.assertEqual(6, len(found))
            self.assertTrue(all(info.file_path.parent == self.task / "1" for info in found))

    def test_duplicate_indices_are_flagged_without_choosing_a_source(self) -> None:
        first = self.task / "1" / "demo.7z.001.pdf"
        first.write_bytes(_7Z)
        duplicates = [self.task / index / "demo.7z.002" for index in ("1", "2")]
        for path in duplicates:
            path.write_bytes(_ZIP)
        volume_set = self.detector.detect(first, task_root=self.task)
        self.assertEqual({2: duplicates}, volume_set.duplicate_indices)
        with VolumeStagingArea() as stage:
            with self.assertRaisesRegex(VolumeConflictError, "002"):
                stage.stage(volume_set)
            self.assertEqual([], list(stage.path.iterdir()))
        finder = ArchiveFinder()
        self.assertEqual([], finder.find(self.task))
        self.assertEqual([{2: duplicates}], [group.duplicate_indices for group in finder.last_volume_conflicts])

    def test_missing_index_blocks_staging_and_link_error_falls_back_to_copy(self) -> None:
        first = self.task / "1" / "demo.7z.001.pdf"
        first.write_bytes(_7Z)
        third = self.task / "2" / "demo.7z.003"
        third.write_bytes(b"third volume")
        with VolumeStagingArea() as stage:
            incomplete = self.detector.detect(first, task_root=self.task)
            self.assertEqual([first.parent / "demo.7z.002"], incomplete.missing_files)
            with self.assertRaisesRegex(ValueError, "incomplete"):
                stage.stage(incomplete)
            second = third.with_suffix(".002")
            second.write_bytes(b"second volume")
            with patch("analyzer.volume_detector.os.symlink", side_effect=NotImplementedError):
                staged = stage.stage(self.detector.detect(first, task_root=self.task))
            self.assertEqual(_7Z, staged.read_bytes())
            self.assertEqual(second.read_bytes(), staged.with_suffix(".002").read_bytes())
            self.assertFalse(staged.is_symlink())
            self.assertEqual(b"third volume", third.read_bytes())
        self.assertFalse(stage.path.exists())
        stage.cleanup()

    def test_initial_scan_does_not_borrow_followers_from_pruned_or_external_paths(self) -> None:
        first = self.task / "1" / "demo.7z.001.pdf"
        first.write_bytes(_7Z)
        excluded = self.task / "GameArchive_Output"
        excluded.mkdir()
        (excluded / "demo.7z.002").write_bytes(b"legacy output")
        outside = self.root / "outside.7z.002"
        outside.write_bytes(b"outside task")
        if os.name == "posix":
            (self.task / "2" / "demo.7z.002").symlink_to(outside)
        result, = ArchiveFinder().find(self.task, ArchiveScanMode.INITIAL_SCAN)
        self.assertEqual([first], result.volume_files)
        self.assertEqual([first.parent / "demo.7z.002"], result.missing_volume_files)

    def _run_7zz(self, *arguments: str, cwd: Path) -> str:
        completed = subprocess.run(
            [_SEVEN_ZIP, *arguments], cwd=cwd, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertIn("Everything is Ok", completed.stdout)
        return completed.stdout

    def _make_split(self, base: str) -> tuple[Path, Path, bytes]:
        payload = random.Random(42).randbytes(5500)
        (self.root / "payload.bin").write_bytes(payload)
        self._run_7zz("a", "-t7z", "-mx=0", "-v4k", f"{base}.7z", "payload.bin", cwd=self.root)
        first, second = sorted(self.root.glob(f"{base}.7z.*"))
        return first, second, payload

    def _assert_extracts(self, first: Path, payload: bytes) -> None:
        output = self.root / "output"
        self._run_7zz("t", str(first), cwd=self.root)
        self._run_7zz("x", "-y", f"-o{output}", str(first), cwd=self.root)
        self.assertEqual(payload, (output / "payload.bin").read_bytes())

    @unittest.skipUnless(_SEVEN_ZIP and os.name == "posix", "7zz and symlinks required")
    def test_cross_directory_disguised_volume_links_and_real_extraction(self) -> None:
        first, second, payload = self._make_split("demo")
        # The follower sorts before the first volume and is still never surfaced separately.
        disguised = first.rename(self.task / "2" / "demo.7z.001.pdf")
        follower = second.rename(self.task / "1" / "demo.7z.002")
        found, = ArchiveFinder().find(self.task)
        self.assertEqual(disguised, found.file_path)
        self.assertEqual([disguised, follower], found.volume_files)
        original = {path: hashlib.sha256(path.read_bytes()).digest() for path in found.volume_files}
        with VolumeStagingArea() as stage:
            with patch("analyzer.volume_detector.shutil.copyfileobj", side_effect=AssertionError("unexpected copy")):
                entry = stage.stage(self.detector.detect(disguised, task_root=self.task))
            for staged, source in zip([entry, entry.with_suffix(".002")], found.volume_files):
                self.assertTrue(os.path.islink(staged))
                self.assertEqual(source, staged.resolve())
            self._assert_extracts(entry, payload)
        self.assertFalse(stage.path.exists())
        self.assertEqual(original, {path: hashlib.sha256(path.read_bytes()).digest() for path in found.volume_files})

    @unittest.skipUnless(_SEVEN_ZIP and os.name == "posix", "7zz and symlinks required")
    def test_encrypted_cover_restores_first_volume_for_real_extraction(self) -> None:
        first, second, payload = self._make_split("pack")
        cover = self.task / "cover.png"
        cover.write_bytes(_encrypted(b"pack.7z.001\0" + first.read_bytes()))
        original_cover = hashlib.sha256(cover.read_bytes()).digest()
        follower = second.rename(self.task / "2" / "pack.7z.002")
        (self.task / "ordinary.png").write_bytes(_PNG)
        self.assertEqual("STEGO", ArchiveAnalyzer().analyze(cover, scan_embedded=False).real_format)
        finder = ArchiveFinder()
        found, = finder.find(self.task, ArchiveScanMode.INITIAL_SCAN)
        self.assertEqual((cover, "STEGO"), (found.file_path, found.real_format))
        pending, = finder.last_deferred_volume_sets
        self.assertEqual([follower], pending.volume_files)
        with VolumeStagingArea() as stage:
            restored = stego.restore_stego_volume(cover, stage.path, ["incorrect fixture", _PASSWORD])
            volumes = self.detector.detect_restored(restored.restored_path, self.task)
            entry = stage.stage(volumes, restored_first=restored.restored_path)
            self.assertEqual(restored.restored_path, entry)
            self.assertEqual(first.read_bytes(), entry.read_bytes())
            self.assertFalse(entry.is_symlink())
            self.assertTrue(os.path.islink(entry.with_suffix(".002")))
            self.assertEqual(follower, entry.with_suffix(".002").resolve())
            self._assert_extracts(entry, payload)
        self.assertFalse(stage.path.exists())
        self.assertEqual(original_cover, hashlib.sha256(cover.read_bytes()).digest())
