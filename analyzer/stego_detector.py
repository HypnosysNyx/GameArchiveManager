"""Detect and restore archive volumes appended to a PNG IEND chunk."""

import hashlib
import hmac
import os
import re
import struct
import tempfile
import zlib
from collections.abc import Iterable
from dataclasses import dataclass
from operator import itemgetter
from pathlib import Path
from typing import BinaryIO

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:
    AESGCM = None

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
DEFAULT_MAX_PAYLOAD_BYTES = 64 * 1024 * 1024
_STEGO_HEADER = struct.Struct("!5sQ")
_PNG_CHUNK = struct.Struct("!I4s")
_ARCHIVE_SIGNATURES = {
    "7Z": (b"7z\xbc\xaf\x27\x1c",),
    "RAR": (b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00"),
    "ZIP": (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"),
}


@dataclass(frozen=True)
class StegoDetection:
    path: Path
    encrypted: bool
    payload_offset: int
    payload_length: int
    archive_format: str | None


@dataclass(frozen=True)
class StegoRestoreResult:
    restored_path: Path
    archive_format: str
    filename: str
    encrypted: bool


class StegoRestoreError(ValueError):
    """Restoration failed before a verified volume was published."""


class _AuthenticationError(StegoRestoreError):
    pass


def _archive_format(header: bytes) -> str | None:
    for archive_format, signatures in _ARCHIVE_SIGNATURES.items():
        if any(header.startswith(signature) for signature in signatures):
            if archive_format == "7Z" and (
                len(header) < 32
                or zlib.crc32(header[12:32]) != int.from_bytes(header[8:12], "little")
            ):
                return None
            return archive_format
    return None


def _detect(
    source: BinaryIO, path: Path, limit: int, *, include_invalid: bool = False,
) -> StegoDetection | None:
    total = os.fstat(source.fileno()).st_size
    if source.read(len(PNG_SIGNATURE)) != PNG_SIGNATURE:
        return None

    while total - source.tell() >= _PNG_CHUNK.size + 4:
        chunk = source.read(_PNG_CHUNK.size)
        if len(chunk) != _PNG_CHUNK.size:
            return None
        length, kind = _PNG_CHUNK.unpack(chunk)
        if length > min(total - source.tell() - 4, 0x7FFFFFFF):
            return None
        if kind == b"IEND":
            if length != 0 or len(source.read(4)) != 4:
                return None
            break
        source.seek(length + 4, os.SEEK_CUR)
    else:
        return None

    trailer_offset = source.tell()
    header = source.read(32)
    if header.startswith(b"STEGO"):
        payload_offset = trailer_offset + _STEGO_HEADER.size
        length = (
            _STEGO_HEADER.unpack_from(header)[1] if len(header) >= _STEGO_HEADER.size else 0
        )
        if include_invalid or (44 <= length <= limit and length == total - payload_offset):
            return StegoDetection(path, True, payload_offset, length, None)
        return None

    archive_format = _archive_format(header)
    if archive_format is None:
        return None
    return StegoDetection(path, False, trailer_offset, total - trailer_offset, archive_format)


def detect_stego_container(
    path: str | Path, max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES, *,
    include_invalid: bool = False,
) -> StegoDetection | None:
    """Identify a trailer using bounded reads, optionally including malformed STEGO."""
    try:
        path = Path(path).expanduser().resolve()
        if path.is_file():
            with path.open("rb") as source:
                return _detect(source, path, max_payload_bytes, include_invalid=include_invalid)
    except (OSError, RuntimeError):
        pass
    return None


def _safe_filename(name: str) -> str:
    # Use the same basename restrictions even when restoring on POSIX.
    if (
        not name or name == "." or ".." in name or name.endswith((" ", "."))
        or any(char in '/\\<>:"|?*' or ord(char) < 32 for char in name)
        or re.fullmatch(r"CON|PRN|AUX|NUL|(?:COM|LPT)[1-9¹²³]",
                        name.partition(".")[0].rstrip().upper())
    ):
        raise StegoRestoreError("Unsafe archive filename in PNG trailer")
    return name


def _plain_filename(path: Path, archive_format: str) -> str:
    extension = f".{archive_format.lower()}"
    stem = path.stem
    # Preserve a numbered first-volume name before an image/decoy suffix.
    for candidate in (path.name, stem):
        if candidate.casefold().endswith((extension + ".001", extension)):
            return _safe_filename(candidate)
    return _safe_filename(stem + extension)


def _decrypt_blob(blob: bytes, passwords: Iterable[str], force_pure_python: bool) -> bytes:
    salt, nonce, ciphertext_and_tag = blob[:16], blob[16:28], blob[28:]
    for password in passwords:
        try:
            key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100_000, 32)
        except UnicodeEncodeError:
            continue
        try:
            return _decrypt_gcm(key, nonce, ciphertext_and_tag, force_pure_python)
        except _AuthenticationError:
            continue
    raise StegoRestoreError("STEGO authentication failed for all candidate passwords")


def restore_stego_volume(
    path: str | Path,
    dest_dir: str | Path,
    passwords: Iterable[str],
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
    *,
    force_pure_python: bool = False,
) -> StegoRestoreResult:
    """Authenticate or copy a PNG trailer and atomically publish a new volume."""
    path = Path(path).expanduser().resolve()
    with path.open("rb") as source:
        detection = _detect(source, path, max_payload_bytes)
        if detection is None:
            raise StegoRestoreError("No supported archive trailer in PNG")
        source.seek(detection.payload_offset)
        payload = None
        if detection.encrypted:
            blob = source.read(detection.payload_length)
            if len(blob) != detection.payload_length:
                raise StegoRestoreError("Truncated STEGO payload")
            filename_bytes, separator, payload = _decrypt_blob(
                blob, passwords, force_pure_python
            ).partition(b"\0")
            if not separator:
                raise StegoRestoreError("Missing STEGO filename separator")
            try:
                filename = _safe_filename(filename_bytes.decode("utf-8"))
            except UnicodeDecodeError:
                raise StegoRestoreError("STEGO filename is not valid UTF-8") from None
            archive_format = _archive_format(payload[:32])
            if archive_format is None:
                raise StegoRestoreError("Invalid archive header in STEGO payload")
        else:
            archive_format = detection.archive_format
            assert archive_format is not None
            filename = _plain_filename(path, archive_format)

        destination = Path(dest_dir).expanduser().resolve()
        destination.mkdir(parents=True, exist_ok=True)
        restored_path = destination / filename
        with tempfile.TemporaryDirectory(prefix="gam-stego-", dir=destination) as directory:
            with tempfile.NamedTemporaryFile(dir=directory, suffix=".partial", delete=False) as temp:
                temp_path = Path(temp.name)
                if payload is not None:
                    temp.write(payload)
                else:
                    remaining = detection.payload_length
                    while remaining:
                        block = source.read(min(remaining, 1024 * 1024))
                        if not block:
                            raise StegoRestoreError("Truncated archive trailer")
                        temp.write(block)
                        remaining -= len(block)
            completed = Path(directory) / "volume"
            os.replace(temp_path, completed)
            # Publish the complete file atomically with no clobber, including
            # concurrent restores or a pre-existing dangling symlink.
            if os.name == "nt":
                os.rename(completed, restored_path)
            else:
                os.link(completed, restored_path)
    return StegoRestoreResult(restored_path, archive_format, filename, detection.encrypted)


# FIPS 197 AES-256 encryption. GCM uses the forward AES cipher in both directions.
_S_BOX = bytes.fromhex(
    "637c777bf26b6fc53001672bfed7ab76ca82c97dfa5947f0add4a2af9ca472c0"
    "b7fd9326363ff7cc34a5e5f171d8311504c723c31896059a071280e2eb27b275"
    "09832c1a1b6e5aa0523bd6b329e32f8453d100ed20fcb15b6acbbe394a4c58cf"
    "d0efaafb434d338545f9027f503c9fa851a3408f929d38f5bcb6da2110fff3d2"
    "cd0c13ec5f974417c4a77e3d645d197360814fdc222a908846eeb814de5e0bdb"
    "e0323a0a4906245cc2d3ac629195e479e7c8376d8dd54ea96c56f4ea657aae08"
    "ba78252e1ca6b4c6e8dd741f4bbd8b8a703eb5664803f60e613557b986c11d9e"
    "e1f8981169d98e949b1e87e9ce5528df8ca1890dbfe6426841992d0fb054bb16"
)
_DOUBLE = bytes((value << 1) ^ (0x11B if value & 0x80 else 0) for value in range(256))
_SHIFT_ROWS = itemgetter(0, 5, 10, 15, 4, 9, 14, 3, 8, 13, 2, 7, 12, 1, 6, 11)


def _round_keys(key: bytes) -> list[int]:
    words = [key[index:index + 4] for index in range(0, 32, 4)]
    round_constant = 1
    for index in range(8, 60):
        word = words[-1]
        if index % 8 == 0:
            rotated = (word[1:] + word[:1]).translate(_S_BOX)
            word = bytes((rotated[0] ^ round_constant,)) + rotated[1:]
            round_constant = _DOUBLE[round_constant]
        elif index % 8 == 4:
            word = word.translate(_S_BOX)
        words.append(bytes(left ^ right for left, right in zip(words[index - 8], word)))
    return [int.from_bytes(b"".join(words[index:index + 4]), "big") for index in range(0, 60, 4)]


def _encrypt_block(block: bytes, round_keys: list[int]) -> bytes:
    state = (int.from_bytes(block, "big") ^ round_keys[0]).to_bytes(16, "big")
    for key in round_keys[1:-1]:
        shifted = bytearray(_SHIFT_ROWS(state.translate(_S_BOX)))
        for column in range(0, 16, 4):
            a, b, c, d = shifted[column:column + 4]
            total = a ^ b ^ c ^ d
            shifted[column] = a ^ total ^ _DOUBLE[a ^ b]
            shifted[column + 1] = b ^ total ^ _DOUBLE[b ^ c]
            shifted[column + 2] = c ^ total ^ _DOUBLE[c ^ d]
            shifted[column + 3] = d ^ total ^ _DOUBLE[d ^ a]
        state = (int.from_bytes(shifted, "big") ^ key).to_bytes(16, "big")
    shifted = bytes(_SHIFT_ROWS(state.translate(_S_BOX)))
    return (int.from_bytes(shifted, "big") ^ round_keys[-1]).to_bytes(16, "big")


def _ghash(hash_key: bytes, ciphertext: bytes) -> bytes:
    # SP 800-38D uses the high bit as the coefficient of x^0. Precompute
    # each byte position's contribution for multiplication by H in GF(2^128).
    factor = int.from_bytes(hash_key, "big")
    tables = []
    for _ in range(16):
        table = [0]
        basis = []
        for _ in range(8):
            basis.append(factor)
            factor = (factor >> 1) ^ (0xE1000000000000000000000000000000 if factor & 1 else 0)
        for value in reversed(basis):
            table += [entry ^ value for entry in table]
        tables.append(table)

    accumulator = 0

    def update(block: bytes) -> None:
        nonlocal accumulator
        mixed = (accumulator ^ int.from_bytes(block, "big")).to_bytes(16, "big")
        accumulator = 0
        for table, byte in zip(tables, mixed):
            accumulator ^= table[byte]

    for offset in range(0, len(ciphertext), 16):
        update(ciphertext[offset:offset + 16].ljust(16, b"\0"))
    # Empty AAD, then the big-endian bit length of the ciphertext.
    update(struct.pack("!QQ", 0, len(ciphertext) * 8))
    return accumulator.to_bytes(16, "big")


def _gcm_ctr(round_keys: list[int], nonce: bytes, data: bytes) -> bytes:
    result = bytearray(len(data))
    # For a 96-bit nonce, J0 ends in 1 and the first data block uses inc32(J0).
    for counter, offset in enumerate(range(0, len(data), 16), start=2):
        stream = _encrypt_block(nonce + counter.to_bytes(4, "big"), round_keys)
        result[offset:offset + 16] = bytes(
            left ^ right for left, right in zip(data[offset:offset + 16], stream)
        )
    return bytes(result)


def _gcm_tag(round_keys: list[int], nonce: bytes, ciphertext: bytes) -> bytes:
    hash_key = _encrypt_block(bytes(16), round_keys)
    tag_mask = _encrypt_block(nonce + b"\0\0\0\1", round_keys)
    return bytes(left ^ right for left, right in zip(_ghash(hash_key, ciphertext), tag_mask))


def _decrypt_gcm(
    key: bytes, nonce: bytes, ciphertext_and_tag: bytes, force_pure_python: bool
) -> bytes:
    if AESGCM is not None and not force_pure_python:
        try:
            return AESGCM(key).decrypt(nonce, ciphertext_and_tag, None)
        except InvalidTag:
            raise _AuthenticationError("Invalid STEGO authentication tag") from None
    round_keys = _round_keys(key)
    ciphertext, tag = ciphertext_and_tag[:-16], ciphertext_and_tag[-16:]
    if not hmac.compare_digest(_gcm_tag(round_keys, nonce, ciphertext), tag):
        raise _AuthenticationError("Invalid STEGO authentication tag")
    return _gcm_ctr(round_keys, nonce, ciphertext)


def _encrypt_gcm(key: bytes, nonce: bytes, plaintext: bytes, force_pure_python: bool) -> bytes:
    """Encrypt using the same wire format for synthetic fixtures and tools."""
    if AESGCM is not None and not force_pure_python:
        return AESGCM(key).encrypt(nonce, plaintext, None)
    round_keys = _round_keys(key)
    ciphertext = _gcm_ctr(round_keys, nonce, plaintext)
    return ciphertext + _gcm_tag(round_keys, nonce, ciphertext)
