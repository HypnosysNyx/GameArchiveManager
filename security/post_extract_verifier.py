"""Read-only checks for archive payloads in extracted media and documents."""

import os
import shutil
import stat
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import BinaryIO

from analyzer.archive_analyzer import ArchiveAnalyzer
from analyzer.embedded_detector import EmbeddedArchiveDetector
from security.extraction_safety import ExtractionSafetyChecker


_VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".avi", ".mov", ".ts", ".flv", ".wmv", ".m4v", ".webm",
}
_MEDIA_EXTENSIONS = _VIDEO_EXTENSIONS | {".jpg", ".jpeg", ".png", ".webp", ".pdf"}
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_IEND_CRC = b"\xae\x42\x60\x82"
_ZIP_EMPTY_HEADER = b"PK\x05\x06" + bytes(16)


@dataclass
class WrappedMediaFinding:
    path: str
    kind: str
    archive_format: str
    offset: int

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class VideoProbeFinding:
    path: str
    reason_code: str = "unplayable_video"


@dataclass
class PostExtractVerificationReport:
    target_dir: str
    scanned_file_count: int = 0
    findings: list[WrappedMediaFinding] = field(default_factory=list)
    scan_errors: list[str] = field(default_factory=list)
    ffprobe_available: bool | None = None
    video_findings: list[VideoProbeFinding] = field(default_factory=list)

    @property
    def finding_count(self) -> int:
        return len(self.findings) + len(self.video_findings)

    @property
    def clean(self) -> bool:
        return not self.finding_count and not self.scan_errors

    def to_dict(self) -> dict:
        return {**asdict(self), "finding_count": self.finding_count, "clean": self.clean}


def verify_no_wrapped_media(
    target_dir: str | Path, *, use_ffprobe: bool = False,
) -> PostExtractVerificationReport:
    """Inspect archive signatures and optionally probe surviving video files."""
    root = Path(target_dir).expanduser().absolute()
    report = PostExtractVerificationReport(target_dir=str(root))
    ffprobe = shutil.which("ffprobe") if use_ffprobe else None
    if use_ffprobe:
        report.ffprobe_available = ffprobe is not None
    is_link = ExtractionSafetyChecker._is_link_or_reparse_point
    if is_link(root) or not root.is_dir():
        report.scan_errors.append("Target must be a directory without a link or reparse point")
        return report

    detector = EmbeddedArchiveDetector()

    def walk_error(error: OSError) -> None:
        report.scan_errors.append(f"Directory scan failed: {error.filename}")

    for current, directories, files in os.walk(root, onerror=walk_error, followlinks=False):
        parent = Path(current)
        directories.sort()
        for name in directories[:]:
            if is_link(parent / name):
                directories.remove(name)
                relative = (parent / name).relative_to(root)
                report.scan_errors.append(f"Skipped linked directory: {relative}")
        for name in sorted(files):
            path = parent / name
            if path.suffix.casefold() not in _MEDIA_EXTENSIONS:
                continue
            relative = path.relative_to(root).as_posix()
            try:
                metadata = path.lstat()
                if is_link(path) or not stat.S_ISREG(metadata.st_mode):
                    report.scan_errors.append(f"Skipped non-regular file: {relative}")
                    continue
                finding = _inspect_media(path, relative, metadata.st_size, detector)
            except OSError:
                report.scan_errors.append(f"Could not read media file: {relative}")
                continue
            report.scanned_file_count += 1
            if finding is not None:
                report.findings.append(finding)
            elif ffprobe and report.ffprobe_available and path.suffix.casefold() in _VIDEO_EXTENSIONS:
                _probe_video(ffprobe, path, relative, report)
    return report


def _probe_video(
    ffprobe: str, path: Path, relative: str, report: PostExtractVerificationReport,
) -> None:
    try:
        completed = subprocess.run(
            [ffprobe, "-v", "error",
             "-protocol_whitelist", "file",
             "-format_whitelist", "mov,matroska,webm,avi,mpegts,flv,asf,m4v",
             "-show_entries", "format=format_name",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, stdin=subprocess.DEVNULL, check=False, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError:
        report.ffprobe_available = False
    except subprocess.TimeoutExpired:
        report.scan_errors.append(f"ffprobe timed out: {relative}")
    except OSError:
        report.scan_errors.append(f"Could not run ffprobe: {relative}")
    else:
        if completed.returncode or not completed.stdout.strip() or completed.stderr.strip():
            report.video_findings.append(VideoProbeFinding(relative))


def _inspect_media(
    path: Path, relative: str, size: int, detector: EmbeddedArchiveDetector
) -> WrappedMediaFinding | None:
    with path.open("rb") as source:
        offset = 0
        header = source.read(32)
        if header.startswith(_PNG_SIGNATURE):
            png_end = _png_end_offset(source, size)
            if png_end is None or png_end == size:
                return None
            offset = png_end
            header = source.read(32)

    archive_format = _archive_format(path, offset, size, header, detector)
    if archive_format is None:
        return None
    kind = "PNG_TRAILING_ARCHIVE" if offset and archive_format != "STEGO" else archive_format
    return WrappedMediaFinding(relative, kind, archive_format, offset)


def _png_end_offset(source: BinaryIO, size: int) -> int | None:
    """Follow PNG chunk lengths so IEND-like bytes inside image data are ignored."""
    offset = len(_PNG_SIGNATURE)
    first_chunk = True
    while offset + 12 <= size:
        source.seek(offset)
        header = source.read(8)
        if len(header) != 8:
            return None
        length = int.from_bytes(header[:4], "big")
        kind = header[4:]
        end = offset + length + 12
        if length > 0x7FFFFFFF or end > size:
            return None
        if first_chunk and (kind != b"IHDR" or length != 13):
            return None
        if kind == b"IEND":
            return end if length == 0 and source.read(4) == _PNG_IEND_CRC else None
        first_chunk = False
        offset = end
    return None


def _archive_format(
    path: Path, offset: int, size: int, header: bytes,
    detector: EmbeddedArchiveDetector,
) -> str | None:
    if header.startswith(b"STEGO") and len(header) >= 13:
        # STEGO + big-endian length + salt, nonce, ciphertext and GCM tag.
        payload_length = int.from_bytes(header[5:13], "big")
        if 44 <= payload_length == size - offset - 13:
            return "STEGO"
    if header.startswith(ArchiveAnalyzer.LZ4_SIGNATURE) and len(header) >= 11:
        flags, block_descriptor = header[4:6]
        if flags & 0xC2 == 0x40 and block_descriptor in (0x40, 0x50, 0x60, 0x70):
            return "LZ4"
    if header.startswith(_ZIP_EMPTY_HEADER) and len(header) >= 22:
        comment_length = int.from_bytes(header[20:22], "little")
        if offset + 22 + comment_length == size:
            return "ZIP"

    for format_name, signatures in detector.SIGNATURES.items():
        if header.startswith(signatures):
            validation, _ = detector.validate_candidate(path, offset, format_name)
            if validation in detector.VALID_RESULTS:
                if format_name == "RAR":
                    return "RAR5" if header.startswith(signatures[1]) else "RAR4"
                return format_name
    return None
