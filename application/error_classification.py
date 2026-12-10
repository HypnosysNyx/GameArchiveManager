"""Stable outcome codes for application results and machine callers."""

import errno
import subprocess
from dataclasses import dataclass
from enum import Enum


class ErrorClass(str, Enum):
    OK = "ok"
    CONTENT_BLOCKED = "content_blocked"
    TRANSIENT_FAILURE = "transient_failure"


@dataclass(frozen=True)
class ErrorClassification:
    error_class: ErrorClass
    retryable: bool
    reason_code: str
    exit_code: int

    def fields(self) -> dict[str, str | bool]:
        return {
            "error_class": self.error_class.value,
            "retryable": self.retryable,
            "error_reason_code": self.reason_code,
        }


_CONTENT_CODES = {
    "password_exhausted", "missing_volume", "corrupt_archive", "unsafe_member",
    "unsupported_format", "unsupported_method", "archive_limit_exceeded",
    "invalid_stego", "unknown_archive", "invalid_request",
}
_TRANSIENT_CODES = {
    "timeout", "insufficient_space", "io_error", "tool_crash", "tool_missing",
    "cancelled", "runtime_error", "output_conflict", "input_changed",
}
_ALIASES = {
    "password_required": "password_exhausted",
    "wrong_password": "password_exhausted",
    "password_candidates_exhausted": "password_exhausted",
    "user_skipped_password_archive": "password_exhausted",
    "password_unresolved": "password_exhausted",
    "incompletestagedarchive": "missing_volume",
    "ambiguous_volume": "missing_volume",
    "volumeconflicterror": "missing_volume",
    "badzipfile": "corrupt_archive",
    "unsafe_content": "unsafe_member",
    "archive_start_rejected": "corrupt_archive",
    "max_initial_archive_tasks": "archive_limit_exceeded",
    "max_recursive_depth": "archive_limit_exceeded",
    "max_new_tasks": "archive_limit_exceeded",
    "max_embedded_candidates": "archive_limit_exceeded",
    "output_quota_reached": "archive_limit_exceeded",
    "scan_limit_reached": "archive_limit_exceeded",
    "raw_hit_limit_reached": "archive_limit_exceeded",
    "candidate_limit_reached": "archive_limit_exceeded",
    "validation_limit_reached": "archive_limit_exceeded",
    "carve_budget_reached": "archive_limit_exceeded",
    "stego_restore_failed": "invalid_stego",
    "stegorestoreerror": "invalid_stego",
    "empty_input": "unknown_archive",
    "unsafe_input": "invalid_request",
    "unsafe_output": "invalid_request",
    "unsafe_result_path": "invalid_request",
    "sensitive_request_path": "invalid_request",
    "sensitive_result": "invalid_request",
    "unsafe_progress_path": "invalid_request",
    "empty_members_file": "invalid_request",
    "password_file_not_found": "invalid_request",
    "password_file_unreadable": "invalid_request",
    "password_file_invalid_encoding": "invalid_request",
    "password_env_unset": "invalid_request",
    "password_env_empty": "invalid_request",
    "invalid_password_line": "invalid_request",
    "reserved_output_member": "invalid_request",
    "single_archive_required": "invalid_request",
    "timeoutexpired": "timeout",
    "timeouterror": "timeout",
    "process_timeout": "timeout",
    "insufficient_disk": "insufficient_space",
    "disk_reserve_reached": "insufficient_space",
    "tool_not_found": "tool_missing",
    "tool_unavailable": "tool_missing",
    "user_cancelled_task": "cancelled",
    "keyboardinterrupt": "cancelled",
    "output_exists_review_required": "output_conflict",
    "result_exists_review_required": "output_conflict",
    "output_changed": "output_conflict",
}

# External tools and older safety checks expose human-readable failures.
_MARKERS = (
    ("cancelled", ("cancelled", "canceled", "用户取消任务")),
    ("insufficient_space", ("no space left", "not enough space", "insufficient space",
                            "disk full", "not enough disk space", "disk_space", "磁盘空间不足")),
    ("timeout", ("timed out", "timeout", "执行超时", "列表超时", "time_budget")),
    ("unsafe_member", ("不安全路径:", "符号链接或重解析点", "unsafe archive content",
                       "dangerous special member", "unsafe member", "path traversal")),
    ("archive_limit_exceeded", ("超过限制", "超过任务限制", "archive bomb",
                                "size limit exceeded", "file-count limit exceeded",
                                "file count limit exceeded")),
    ("missing_volume", ("missing volume", "missing split volume", "cannot find volume", "缺少分卷")),
    ("unsupported_method", ("unsupported method", "不支持该压缩算法")),
    ("unsupported_format", ("unsupported format", "不支持的压缩格式", "only supports:")),
    ("password_exhausted", ("wrong password", "incorrect password", "password required",
                            "password is required", "encrypted archive", "enter password",
                            "password exhausted", "密码错误", "需要密码", "输入密码")),
    ("corrupt_archive", ("crc error", "crc failed", "data error", "headers error",
                         "header error", "archive is corrupt", "archive is damaged", "corrupt archive",
                         "unexpected end", "unrecognized header", "checksum invalid",
                         "decompression error", "无法读取 zip 内容目录", "校验错误", "数据错误", "损坏",
                         "cannot open the file as", "can not open the file as",
                         "can not open the file as archive")),
    ("invalid_stego", ("invalid stego", "corrupt stego", "stego authentication failed")),
    ("unknown_archive", ("unknown archive", "unrecognized archive", "未知格式",
                         "未发现可处理的压缩包", "no validated embedded candidate")),
    ("tool_missing", ("tool_unavailable", "tool not found", "tool missing", "7-zip is unavailable")),
    ("tool_crash", ("tool crash", "segmentation fault")),
    ("io_error", ("i/o error", "input/output error", "permission denied", "access is denied",
                  "无法读取压缩包文件信息", "无法读取输出目录内容", "无法读取输出文件信息")),
)


def classify_outcome(
    success: bool = False, *, code: str = "", message: str = "",
    error: BaseException | None = None, tool_exit_code: int | None = None,
) -> ErrorClassification:
    """Classify a final outcome. Public fields never include raw diagnostics."""
    if success:
        return ErrorClassification(ErrorClass.OK, False, "ok", 0)
    if isinstance(error, OutcomeError):
        return error.classification
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        code = "timeout"
    elif isinstance(error, OSError) and error.errno in {errno.ENOSPC, getattr(errno, "EDQUOT", -1)}:
        code = "insufficient_space"
    elif isinstance(error, KeyboardInterrupt):
        code = "cancelled"
    elif not code and error is not None:
        code = type(error).__name__
    reason = code.casefold().strip()
    reason = _ALIASES.get(reason, reason)
    if reason not in _CONTENT_CODES and reason not in _TRANSIENT_CODES:
        if isinstance(error, OSError):
            reason = "io_error"
        elif tool_exit_code == 255:
            reason = "cancelled"
        elif tool_exit_code is not None and (tool_exit_code < 0 or tool_exit_code >= 0xC0000000):
            reason = "tool_crash"
        else:
            normalized = message.casefold()
            reason = next(
                (candidate for candidate, markers in _MARKERS
                 if any(marker in normalized for marker in markers)),
                "runtime_error",
            )
    if reason in _CONTENT_CODES:
        return ErrorClassification(ErrorClass.CONTENT_BLOCKED, False, reason, 20)
    return ErrorClassification(ErrorClass.TRANSIENT_FAILURE, True, reason, 10)


def classify_7zip_failure(
    returncode: int, stderr: str, stdout: str = "", *, code: str = "",
) -> ErrorClassification:
    return classify_outcome(
        code=code, message=seven_zip_diagnostics(f"{stderr}\n{stdout}"), tool_exit_code=returncode,
    )


def seven_zip_diagnostics(output: str) -> str:
    """Ignore paths echoed by the executable when interpreting failure text."""
    diagnostics = []
    for line in output.splitlines():
        detail = line.strip()
        if detail.casefold().startswith((
            "extracting archive:", "listing archive:", "testing archive:",
            "processing archive:", "path =",
        )):
            continue
        # 7-Zip can put the archive path before a diagnostic and a member after it.
        detail, _, suffix = detail.partition(" : ")
        if detail.startswith("ERROR: "):
            value = detail.removeprefix("ERROR: ")
            if value.startswith(("/", "\\")) or value[1:3] in {":\\", ":/"}:
                detail = suffix.partition(" : ")[0]
                if detail.startswith(("/", "\\")) or detail[1:3] in {":\\", ":/"}:
                    continue
        diagnostics.append(detail)
    return "\n".join(diagnostics)


def combine_failures(failures) -> ErrorClassification:
    """A blocked member prevents a retry from completing the whole request."""
    failures = list(failures)
    return next(
        (failure for failure in failures if failure.error_class is ErrorClass.CONTENT_BLOCKED),
        failures[0] if failures else classify_outcome(),
    )


class OutcomeError(ValueError):
    """Carry an outcome across a service operation that cannot return a report."""

    def __init__(self, message: str, classification: ErrorClassification) -> None:
        super().__init__(message)
        self.classification = classification
