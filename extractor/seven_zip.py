"""使用外部 7z.exe 执行一个 ExtractionPlan。"""

import errno
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from io import BufferedReader
from pathlib import Path, PureWindowsPath
from queue import Empty, SimpleQueue
from time import monotonic
from typing import BinaryIO, Callable

from application.error_classification import classify_7zip_failure, classify_outcome, seven_zip_diagnostics
from config.settings import Settings
from cleanup.runtime_tracker import register_created_directory
from execution.models import ExtractionPlan
from extractor.extractor_models import ExtractionResult, ExtractionStatus
from tools.models import ToolName
from tools.tool_manager import ToolManager


@dataclass
class CancelledExtraction(ExtractionResult):
    """Carry cancellation through the existing extraction result interface."""

    success: bool = False
    message: str = "用户取消任务"


def run_extraction_command(
    command: list[str], *, timeout: float, cancelled: Callable[[], bool] | None,
    input_text: str | None = None, **process_options,
) -> subprocess.CompletedProcess[str] | None:
    """Capture tool output and reap the child on cancellation or timeout."""
    options = {"text": True, "errors": "replace", **process_options}
    if input_text is not None:
        options["encoding"] = "utf-8"
    else:
        options["stdin"] = subprocess.DEVNULL
    if cancelled is None:
        input_option = {"input": input_text} if input_text is not None else {}
        return subprocess.run(
            command, capture_output=True, check=False, timeout=timeout,
            **options, **input_option,
        )
    if cancelled():
        return None

    if input_text is not None:
        options["stdin"] = subprocess.PIPE
    with subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options,
    ) as process, ThreadPoolExecutor(max_workers=1) as pipes:
        deadline = monotonic() + timeout
        try:
            # Keep polling even while Windows is blocked writing to stdin.
            # communicate also drains stdout and stderr concurrently.
            communication = pipes.submit(process.communicate, input_text)
            while not cancelled():
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                done, _ = wait((communication,), timeout=min(0.05, remaining))
                if done:
                    stdout, stderr = communication.result()
                    if cancelled():
                        return None
                    return subprocess.CompletedProcess(
                        command, process.returncode, stdout, stderr
                    )
            return None
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()


_PROGRESS_SEPARATOR = re.compile(rb"[\r\n\x08]")
_PROGRESS_PERCENT = re.compile(rb"^\s*([0-9]{1,3})%(?:\s|$)")


def _read_progress_stdout(
    source: BufferedReader, progress: SimpleQueue[tuple[int, str]]
) -> bytes:
    captured = bytearray()
    partial = b""
    last_percent = -1
    while True:
        chunk = source.read1(8192)
        captured.extend(chunk)
        lines = _PROGRESS_SEPARATOR.split(partial + chunk)
        partial = lines.pop() if chunk else b""
        for line in lines:
            match = _PROGRESS_PERCENT.match(line)
            if match is None:
                continue
            percent = int(match[1])
            if last_percent < percent <= 100:
                progress.put((percent, line.decode("utf-8", "replace").strip()))
                last_percent = percent
        if not chunk:
            return bytes(captured)


def _write_process_input(target: BinaryIO, input_text: str) -> None:
    try:
        with target:
            target.write(input_text.encode("utf-8"))
    except OSError as error:
        # The child can close stdin without consuming the optional password.
        if error.errno not in (errno.EPIPE, errno.EINVAL):
            raise


def _run_with_progress(
    command: list[str],
    *,
    timeout: float,
    cancelled: Callable[[], bool] | None,
    input_text: str | None,
    on_progress: Callable[[int, str], None],
) -> subprocess.CompletedProcess[str] | None:
    if cancelled is not None and cancelled():
        return None

    progress: SimpleQueue[tuple[int, str]] = SimpleQueue()
    with subprocess.Popen(
        command,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as process, ThreadPoolExecutor(max_workers=3) as pipes:
        deadline = monotonic() + timeout
        try:
            stdout = pipes.submit(_read_progress_stdout, process.stdout, progress)
            stderr = pipes.submit(process.stderr.read)
            streams = [stdout, stderr]
            if input_text is not None:
                streams.append(pipes.submit(_write_process_input, process.stdin, input_text))
            while cancelled is None or not cancelled():
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                finished = all(stream.done() for stream in streams) and process.poll() is not None
                try:
                    percent, line = progress.get(timeout=0 if finished else min(0.05, remaining))
                except Empty:
                    if finished:
                        for stream in streams:
                            stream.result()
                        return subprocess.CompletedProcess(
                            command, process.returncode,
                            stdout.result().decode("utf-8", "replace"),
                            stderr.result().decode("utf-8", "replace"),
                        )
                    continue
                on_progress(percent, line)
            return None
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()


def _valid_member_path(member: str) -> bool:
    normalized = member.replace("\\", "/")
    parts = normalized.split("/")
    return (
        bool(member.strip())
        and not member.startswith("-")
        and not PureWindowsPath(member).anchor
        and any(part not in {"", "."} for part in parts)
        and not any(part.rstrip(" ") == ".." for part in parts)
        and not any(ord(char) < 32 for char in member)
    )


class SevenZipExtractor:
    """调用 7-Zip 执行单个 ZIP、RAR 或 7Z 解压计划。"""

    SUPPORTED_FORMATS = {"ZIP", "RAR", "7Z"}
    PROCESS_TIMEOUT_SECONDS = 300

    def __init__(
        self,
        tool_manager: ToolManager | None = None,
        timeout_seconds: int | None = None,
        settings: Settings | None = None,
    ) -> None:
        active_settings = settings or Settings()
        self.process_timeout_seconds = (
            active_settings.extraction_timeout_seconds
            if timeout_seconds is None
            else timeout_seconds
        )
        if self.process_timeout_seconds <= 0:
            raise ValueError("timeout_seconds 必须大于 0")
        self.tool_manager = tool_manager or ToolManager()

    def extract(
        self, plan: ExtractionPlan, password: str | None = None,
        cancelled: Callable[[], bool] | None = None,
        *,
        members: list[str] | None = None,
        on_progress: Callable[[int, str], None] | None = None,
    ) -> ExtractionResult:
        """Execute the plan, optionally selecting literal 7-Zip member names.

        A selected directory includes its descendants, as in 7-Zip itself.
        Progress callbacks run on the calling thread.
        """
        archive = plan.archive_path.expanduser().resolve()
        output = plan.output_path.expanduser().resolve() if plan.output_path else None
        if cancelled is not None and cancelled():
            return CancelledExtraction(output_path=output, tool_used=ToolName.SEVEN_ZIP)
        if members is not None and (
            not members or any(not _valid_member_path(member) for member in members)
        ):
            return ExtractionResult(
                success=False,
                message="7-Zip 成员清单为空或包含不安全路径",
                output_path=output,
                status=ExtractionStatus.FAILED,
            )
        detected_format = plan.detected_format.upper()

        if not plan.can_execute:
            return ExtractionResult(
                success=False,
                message="执行计划不可用",
                output_path=output,
                error=plan.message,
                status=ExtractionStatus.FAILED,
            )

        if plan.selected_tool is not ToolName.SEVEN_ZIP:
            return ExtractionResult(
                success=False,
                message="执行计划未选择 7-Zip",
                output_path=output,
                error=str(plan.selected_tool),
                status=ExtractionStatus.FAILED,
            )

        if detected_format not in self.SUPPORTED_FORMATS:
            return ExtractionResult(
                success=False,
                message="不支持的压缩格式",
                output_path=output,
                error=f"仅支持 ZIP、RAR 和 7Z: {detected_format}",
                status=ExtractionStatus.FAILED,
            )

        if plan.requires_password and password is None:
            return ExtractionResult(
                success=False,
                message="压缩包需要密码",
                output_path=output,
                error="计划标记为需要密码",
                status=ExtractionStatus.PASSWORD_REQUIRED,
            )

        if not archive.is_file():
            return ExtractionResult(
                success=False,
                message="压缩文件不存在",
                output_path=output,
                error=str(archive),
                status=ExtractionStatus.FAILED,
            )

        if output is None:
            return ExtractionResult(
                success=False,
                message="未设置输出目录",
                error="ExtractionPlan.output_path 不能为空",
                status=ExtractionStatus.FAILED,
            )

        if output.exists():
            return ExtractionResult(
                success=False,
                message="输出目录已存在，不会覆盖",
                output_path=output,
                error=str(output),
                status=ExtractionStatus.FAILED,
            )

        self.tool_manager.check_tool(ToolName.SEVEN_ZIP)
        tool_info = self.tool_manager.get_tool_status(ToolName.SEVEN_ZIP)
        if (
            not tool_info.available
            or not tool_info.verified
            or tool_info.path is None
        ):
            return ExtractionResult(
                success=False,
                message="未找到 7-Zip",
                output_path=output,
                error="请通过 ToolManager 配置有效的 7-Zip 路径",
                status=ExtractionStatus.TOOL_NOT_FOUND,
            )

        listfile = None
        try:
            # exist_ok=False 防止并发情况下意外使用已存在目录。
            output.mkdir(parents=True, exist_ok=False)
            register_created_directory(output)
            command = [
                str(tool_info.path),
                "x",
            ]
            type_flag = self._seven_zip_type_flag(
                archive, detected_format, is_multi_volume=plan.is_multi_volume
            )
            if type_flag is not None:
                command.append(type_flag)
            command.extend(
                [
                    str(archive),
                    f"-o{output}",
                    "-aos",  # 双重保护：不覆盖同名文件。
                    "-y",
                    "-sns-",
                ]
            )
            if password is not None or on_progress is not None:
                # Keep passwords on stdin and out of the process command line.
                command.append("-sccUTF-8")
            if members is not None:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", newline="\n",
                    prefix="gam-7z-members-", suffix=".txt", delete=False,
                ) as selection:
                    listfile = Path(selection.name)
                    # Listfile entries in quotes preserve edge whitespace.
                    selection.writelines(f'"{member}"\n' for member in members)
                command.extend(("-spd", "-ssc", "-scsUTF-8", f"@{listfile}"))
            input_text = f"{password}\n" if password is not None else None
            if on_progress is None:
                completed = run_extraction_command(
                    command, timeout=self.process_timeout_seconds,
                    cancelled=cancelled, input_text=input_text,
                )
            else:
                command.append("-bsp1")

                def report_progress(percent: int, line: str) -> None:
                    if password:
                        line = line.replace(password, "[REDACTED]")
                    on_progress(percent, line)

                completed = _run_with_progress(
                    command, timeout=self.process_timeout_seconds,
                    cancelled=cancelled, input_text=input_text,
                    on_progress=report_progress,
                )
        except subprocess.TimeoutExpired:
            return ExtractionResult(
                success=False,
                message="7-Zip 执行超时",
                output_path=output,
                error=f"超过 {self.process_timeout_seconds} 秒",
                tool_used=ToolName.SEVEN_ZIP,
                status=ExtractionStatus.FAILED,
                error_reason_code="timeout",
            )
        except FileNotFoundError as exc:
            return ExtractionResult(
                success=False,
                message="7-Zip 工具不存在",
                output_path=output,
                error=str(exc),
                status=ExtractionStatus.TOOL_NOT_FOUND,
            )
        except OSError as exc:
            return ExtractionResult(
                success=False,
                message="无法启动 7-Zip",
                output_path=output,
                error=str(exc),
                tool_used=ToolName.SEVEN_ZIP,
                status=ExtractionStatus.FAILED,
                error_reason_code=classify_outcome(error=exc).reason_code,
            )
        finally:
            if listfile is not None:
                listfile.unlink(missing_ok=True)

        if completed is None:
            return CancelledExtraction(output_path=output, tool_used=ToolName.SEVEN_ZIP)
        if completed.returncode == 0:
            return ExtractionResult(
                success=True,
                message="解压成功",
                output_path=output,
                tool_used=ToolName.SEVEN_ZIP,
                status=ExtractionStatus.SUCCESS,
            )

        error_message = "\n".join(
            part
            for part in (completed.stderr.strip(), completed.stdout.strip())
            if part
        )
        status = self._classify_error(error_message)
        if status is ExtractionStatus.WRONG_PASSWORD and password is None:
            status = ExtractionStatus.PASSWORD_REQUIRED

        if status is ExtractionStatus.PASSWORD_REQUIRED:
            message = "压缩包需要密码"
        elif status is ExtractionStatus.WRONG_PASSWORD:
            message = "密码错误"
        elif "unsupported method" in error_message.casefold():
            message = "当前 7-Zip 不支持该压缩算法（Linux 请安装官方 7zz 或 7zip-rar）"
        else:
            message = "7-Zip 解压失败"

        classification = classify_7zip_failure(
            completed.returncode, completed.stderr, completed.stdout, code=status.value,
        )
        if password:
            error_message = error_message.replace(password, "[REDACTED]")
        return ExtractionResult(
            success=False,
            message=message,
            output_path=output,
            error=error_message or f"7-Zip 退出代码: {completed.returncode}",
            tool_used=ToolName.SEVEN_ZIP,
            status=status,
            error_reason_code=classification.reason_code,
        )

    @staticmethod
    def _seven_zip_type_flag(
        archive: Path, detected_format: str, *, is_multi_volume: bool = False
    ) -> str | None:
        """Pass explicit -t<format> for disguised extensions (e.g. .mp4 -> 7Z/RAR/ZIP)."""
        if is_multi_volume:
            return None
        expected = f".{detected_format.lower()}"
        if archive.suffix.casefold() == expected:
            return None
        if detected_format == "ZIP":
            return "-tzip"
        if detected_format == "7Z":
            return "-t7z"
        if detected_format == "RAR":
            try:
                with archive.open("rb") as source:
                    if source.read(8) == b"Rar!\x1a\x07\x01\x00":
                        return "-trar5"
            except OSError:
                pass
            return "-trar"
        return None

    @staticmethod
    def _classify_error(error_message: str) -> ExtractionStatus:
        """根据 7-Zip 的明确错误文字分类，不尝试任何密码。"""
        normalized = seven_zip_diagnostics(error_message).casefold()
        wrong_password_markers = (
            "wrong password",
            "incorrect password",
            "密码错误",
            "密码不正确",
        )
        password_required_markers = (
            "password is required",
            "password required",
            "enter password",
            "encrypted archive",
            "需要密码",
            "输入密码",
        )

        if any(marker in normalized for marker in wrong_password_markers):
            return ExtractionStatus.WRONG_PASSWORD
        if any(marker in normalized for marker in password_required_markers):
            return ExtractionStatus.PASSWORD_REQUIRED
        return ExtractionStatus.FAILED
