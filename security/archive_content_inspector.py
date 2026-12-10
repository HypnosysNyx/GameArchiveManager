"""解压前读取压缩包内部元数据，不写入任何文件。"""

import re
import shutil
import stat
import subprocess
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from analyzer.models import ArchiveInfo
from application.error_classification import OutcomeError, classify_7zip_failure, classify_outcome
from security.models import ArchiveContentInfo
from tools.models import ToolName
from tools.tool_manager import ToolManager


_LINK_FIELDS = ("Symbolic Link", "Hard Link", "Copy Link")
_UNIX_MODE = re.compile(r"[-dlpcbs][rwxstST-]{9}[+@.]?")
_WINDOWS_ATTRIBUTES = re.compile(r"[A-Z._-]+")
_ZONE_IDENTIFIER = re.compile(r"([^:]+):Zone\.Identifier(?::\$DATA)?", re.IGNORECASE)


def _active_value(value: str) -> bool:
    return value.strip() not in {"", "-"}


def _windows_attributes(attributes: str) -> str:
    return "".join(token for token in attributes.split() if _WINDOWS_ATTRIBUTES.fullmatch(token))


def _is_directory(record: dict[str, str]) -> bool:
    if "Folder" in record:
        return record["Folder"] == "+"
    attributes = record.get("Attributes", "")
    return "D" in _windows_attributes(attributes) or any(
        token.startswith("d") and _UNIX_MODE.fullmatch(token)
        for token in (record.get("Mode", "") + " " + attributes).split()
    )


def _skipped_zone_stream(record: dict[str, str]) -> bool:
    if not _active_value(record.get("Alternate Stream", "")):
        return False
    match = _ZONE_IDENTIFIER.fullmatch(record.get("Path", ""))
    return bool(match and not ArchiveContentInspector._get_unsafe_path_reason(match[1]))


@dataclass
class ArchiveMemberEntry:
    path: str
    size_bytes: int
    is_dir: bool

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class BatchPlan:
    batch_index: int
    members: list[str]
    total_bytes: int
    exceeds_budget: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class DryRunCapacityReport:
    archive_path: str
    total_uncompressed_bytes: int
    file_count: int
    target_dir: str
    target_free_bytes: int
    safety_reserve_bytes: int
    safety_margin_bytes: int
    fits_single_pass: bool
    members: list[ArchiveMemberEntry]
    suggested_batches: list[BatchPlan]

    def to_dict(self) -> dict:
        return asdict(self)


def inspect_dry_run_capacity(
    archive_path: str | Path,
    target_dir: str | Path,
    *,
    password: str | None = None,
    safety_reserve_bytes: int = 256 * 1024 * 1024,
    batch_max_bytes: int | None = None,
    seven_zip_bin: str | Path | None = None,
) -> DryRunCapacityReport:
    """Estimate output capacity from a read-only 7-Zip technical listing."""
    if type(safety_reserve_bytes) is not int or safety_reserve_bytes < 0:
        raise ValueError("safety_reserve_bytes must be a non-negative integer")
    if batch_max_bytes is not None and (
        type(batch_max_bytes) is not int or batch_max_bytes <= 0
    ):
        raise ValueError("batch_max_bytes must be a positive integer")

    archive = Path(archive_path).expanduser().resolve()
    target = Path(target_dir).expanduser().resolve()
    existing_parent = target
    while not existing_parent.exists() and existing_parent != existing_parent.parent:
        existing_parent = existing_parent.parent
    if not existing_parent.is_dir():
        raise NotADirectoryError(existing_parent)

    if seven_zip_bin is None:
        status = ToolManager().get_tool_status(ToolName.SEVEN_ZIP)
        if not status.available or not status.verified or status.path is None:
            raise OutcomeError("7-Zip is unavailable", classify_outcome(code="tool_missing"))
        seven_zip_bin = status.path

    command = [str(seven_zip_bin), "l", "-slt", "-sccUTF-8"]
    # Keep credentials off the child command line, as for extraction.
    if password is None:
        command.append("-p-")
        input_options = {"stdin": subprocess.DEVNULL}
    else:
        input_options = {"input": password + "\n"}
    command.extend(("--", str(archive)))
    try:
        completed = subprocess.run(
            command, capture_output=True,
            encoding="utf-8", errors="strict", check=False, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            **input_options,
        )
    except (subprocess.TimeoutExpired, OSError) as error:
        raise OutcomeError("7-Zip could not list the archive", classify_outcome(error=error)) from None
    except UnicodeError:
        raise ValueError("Could not decode the 7-Zip listing") from None
    if completed.returncode != 0:
        classification = classify_7zip_failure(completed.returncode, completed.stderr, completed.stdout)
        raise OutcomeError(f"7-Zip listing failed (exit code {completed.returncode})", classification)

    members = _parse_capacity_listing(completed.stdout)
    files = [member for member in members if not member.is_dir]
    total_bytes = sum(member.size_bytes for member in files)
    free_bytes = shutil.disk_usage(existing_parent).free
    available_bytes = free_bytes - safety_reserve_bytes
    margin_bytes = available_bytes - total_bytes
    budget = batch_max_bytes
    if budget is None and margin_bytes < 0:
        budget = max(1, available_bytes)
    return DryRunCapacityReport(
        archive_path=str(archive),
        total_uncompressed_bytes=total_bytes,
        file_count=len(files),
        target_dir=str(target),
        target_free_bytes=free_bytes,
        safety_reserve_bytes=safety_reserve_bytes,
        safety_margin_bytes=margin_bytes,
        fits_single_pass=margin_bytes >= 0,
        members=members,
        suggested_batches=_plan_batches(files, budget) if budget is not None else [],
    )


def _parse_capacity_listing(output: str) -> list[ArchiveMemberEntry]:
    members: list[ArchiveMemberEntry] = []
    record: dict[str, str] = {}

    def finish_record() -> None:
        if not record:
            return
        if not record.get("Path") or record.get("Folder", "-") not in {"+", "-"}:
            raise ValueError("Could not parse 7-Zip member metadata")
        is_dir = _is_directory(record)
        size = record.get("Size", "")
        if is_dir and not size:
            size = "0"
        if not size.isascii() or not size.isdecimal():
            raise ValueError("Could not parse 7-Zip member size")
        if not _skipped_zone_stream(record):
            members.append(ArchiveMemberEntry(record["Path"], int(size), is_dir))
        record.clear()

    lines = iter(output.split("\n"))
    if not any(line.strip() == "----------" for line in lines):
        raise ValueError("7-Zip listing has no member section")
    for line in lines:
        line = line.rstrip("\r")
        if not line.strip():
            finish_record()
            continue
        key, separator, value = line.partition(" = ")
        if not separator:
            raise ValueError("Could not parse 7-Zip member metadata")
        if key == "Path":
            finish_record()
        elif key in {"Size", "Folder", "Attributes"} and key in record:
            raise ValueError("Could not parse duplicate 7-Zip member metadata")
        record[key] = value
    finish_record()
    return members


def _plan_batches(files: list[ArchiveMemberEntry], budget: int) -> list[BatchPlan]:
    batches: list[BatchPlan] = []
    members: list[str] = []
    total = 0
    for member in files:
        if members and total + member.size_bytes > budget:
            batches.append(BatchPlan(len(batches) + 1, members, total))
            members, total = [], 0
        if member.size_bytes > budget:
            batches.append(
                BatchPlan(len(batches) + 1, [member.path], member.size_bytes, True)
            )
        else:
            members.append(member.path)
            total += member.size_bytes
    if members:
        batches.append(BatchPlan(len(batches) + 1, members, total))
    return batches


class ArchiveContentInspector:
    """使用标准库检查 ZIP，并可用本地 7-Zip 只读列出 RAR/7Z。"""

    def __init__(
        self,
        tool_manager: ToolManager | None = None,
        timeout_seconds: int = 30,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds 必须大于 0")
        self.tool_manager = tool_manager
        self.timeout_seconds = timeout_seconds

    def inspect(self, archive_info: ArchiveInfo) -> ArchiveContentInfo:
        """返回压缩包内容信息，不解压或写入用户文件。"""
        archive_format = archive_info.real_format.upper()
        if (
            archive_format in {"RAR", "7Z"}
            or (archive_format == "ZIP" and archive_info.is_multi_volume)
        ) and self.tool_manager is not None:
            return self._inspect_with_seven_zip(archive_info)
        if archive_format != "ZIP":
            return ArchiveContentInfo(
                file_count=0,
                estimated_size=0,
                warnings=[
                    f"暂不支持 {archive_info.real_format} 内容预检查"
                ],
            )

        try:
            with zipfile.ZipFile(archive_info.file_path, "r") as archive:
                entries = archive.infolist()
        except zipfile.BadZipFile as error:
            raise ValueError(f"无法读取 ZIP 内容目录: {error}") from error

        file_count = 0
        estimated_size = 0
        paths: list[str] = []
        warnings: list[str] = []

        for entry in entries:
            entry_path = entry.filename
            paths.append(entry_path)
            unsafe_reason = self._get_unsafe_path_reason(entry_path)
            if unsafe_reason:
                warnings.append(
                    f"不安全路径: {entry_path}（{unsafe_reason}）"
                )
            mode = entry.external_attr >> 16 if entry.create_system == 3 else 0
            if stat.S_IFMT(mode) not in {0, stat.S_IFREG, stat.S_IFDIR}:
                warnings.append(f"不安全路径: {entry_path}（包含特殊文件条目）")

            if not entry.is_dir():
                file_count += 1
                estimated_size += max(entry.file_size, 0)

        return ArchiveContentInfo(
            file_count=file_count,
            estimated_size=estimated_size,
            paths=paths,
            warnings=warnings,
        )

    def _inspect_with_seven_zip(
        self, archive_info: ArchiveInfo
    ) -> ArchiveContentInfo:
        """通过 7-Zip 的 list 模式读取 RAR/7Z 元数据。"""
        status = self.tool_manager.get_tool_status(ToolName.SEVEN_ZIP)
        if not status.available or not status.verified or status.path is None:
            return self._unsupported(archive_info.real_format, "7-Zip 不可用")

        command = [
            str(status.path),
            "l",
            "-slt",
            "-ba",
            "-sccUTF-8",
            "-p-",
        ]
        if not archive_info.is_multi_volume:
            fmt = archive_info.real_format.upper()
            expected = f".{fmt.lower()}"
            if archive_info.file_path.suffix.casefold() != expected:
                if fmt == "7Z":
                    command.append("-t7z")
                elif fmt == "ZIP":
                    command.append("-tzip")
                elif fmt == "RAR":
                    try:
                        with archive_info.file_path.open("rb") as src:
                            is_rar5 = src.read(8) == b"Rar!\x1a\x07\x01\x00"
                    except OSError:
                        is_rar5 = False
                    command.append("-trar5" if is_rar5 else "-trar")
        command.append(str(archive_info.file_path))
        try:
            completed = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=self.timeout_seconds,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            return self._unsupported(archive_info.real_format, "7-Zip 列表超时")
        except OSError as error:
            return self._unsupported(
                archive_info.real_format, f"7-Zip 无法启动: {error}"
            )

        if completed.returncode != 0:
            output = f"{completed.stdout}\n{completed.stderr}".casefold()
            if "encrypted archive" in output or "wrong password" in output:
                return self._unsupported(
                    archive_info.real_format,
                    "归档目录已加密，获得正确密码前无法预检查",
                )
            return self._unsupported(
                archive_info.real_format,
                f"7-Zip 列表失败（退出码 {completed.returncode}）",
            )

        return self._parse_seven_zip_listing(completed.stdout)

    def _parse_seven_zip_listing(self, output: str) -> ArchiveContentInfo:
        file_count = 0
        estimated_size = 0
        paths: list[str] = []
        warnings: list[str] = []
        current: dict[str, str] = {}

        def finish_record() -> None:
            nonlocal file_count, estimated_size
            entry_path = current.get("Path")
            if not entry_path:
                if current:
                    warnings.append("不安全路径: 7-Zip 列表条目缺少路径")
                current.clear()
                return
            special_reason = self._special_member_reason(current)
            skip_zone = _skipped_zone_stream(current)
            unsafe_reason = special_reason or (
                None if skip_zone else self._get_unsafe_path_reason(entry_path)
            )
            if unsafe_reason:
                warnings.append(f"不安全路径: {entry_path}（{unsafe_reason}）")
            if skip_zone:
                current.clear()
                return
            paths.append(entry_path)
            if not _is_directory(current):
                file_count += 1
                try:
                    estimated_size += max(int(current.get("Size", "0")), 0)
                except ValueError:
                    warnings.append(
                        f"不安全路径: {entry_path}（无法解析声明大小）"
                    )
            current.clear()

        lines = [line.rstrip("\r") for line in output.split("\n")]
        if output.lstrip().startswith("7-Zip ") and "----------" in lines:
            lines = lines[lines.index("----------") + 1:]
        for line in lines:
            if not line.strip():
                finish_record()
                continue
            key, separator, value = line.partition(" =")
            if not separator or (value and not value.startswith(" ")):
                warnings.append("不安全路径: 无法可靠解析 7-Zip 列表输出")
                continue
            if key in current:
                warnings.append("不安全路径: 7-Zip 列表包含重复元数据")
            current[key] = value.removeprefix(" ")
        finish_record()
        return ArchiveContentInfo(
            file_count=file_count,
            estimated_size=estimated_size,
            paths=paths,
            warnings=warnings,
        )

    @staticmethod
    def _special_member_reason(record: dict[str, str]) -> str | None:
        if any(_active_value(record.get(field, "")) for field in _LINK_FIELDS):
            return "包含链接条目"
        attributes = record.get("Attributes", "")
        if "L" in _windows_attributes(attributes) or any(
            token[0] in "lpcbs" and _UNIX_MODE.fullmatch(token)
            for token in (record.get("Mode", "") + " " + attributes).split()
        ):
            return "包含特殊文件条目"
        if _active_value(record.get("Alternate Stream", "")) and not _skipped_zone_stream(record):
            return "包含 NTFS 备用数据流"
        return None

    @staticmethod
    def _unsupported(archive_format: str, reason: str) -> ArchiveContentInfo:
        return ArchiveContentInfo(
            file_count=0,
            estimated_size=0,
            warnings=[f"暂不支持 {archive_format} 内容预检查: {reason}"],
        )

    @staticmethod
    def _get_unsafe_path_reason(entry_path: str) -> str | None:
        """识别绝对路径、Windows 驱动器路径和父目录穿越。"""
        normalized = entry_path.replace("\\", "/")
        posix_path = PurePosixPath(normalized)
        windows_path = PureWindowsPath(entry_path)

        if posix_path.is_absolute() or windows_path.is_absolute():
            return "包含绝对路径"
        if windows_path.drive:
            return "包含驱动器路径"
        if ".." in posix_path.parts:
            return "包含父目录穿越"
        if ":" in normalized:
            return "包含 NTFS 备用数据流路径"
        return None
