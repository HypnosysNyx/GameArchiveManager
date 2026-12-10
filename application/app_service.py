"""Application service for execution, reporting, cleanup, and history."""

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, fields, is_dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from itertools import chain
import errno
import inspect
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import tempfile
from time import perf_counter
from typing import Callable

from analyzer.archive_analyzer import ArchiveAnalyzer
from application.error_classification import (
    OutcomeError, classify_7zip_failure, classify_outcome, combine_failures,
)
from application.progress import BatchProgressEvent
from application.runtime_paths import (
    default_config_path,
    default_history_file,
    default_log_directory,
)
from cleanup.cleanup_manager import CleanupManager
from cleanup.models import ResidualInternalDirectory
from cleanup.runtime_tracker import (
    TaskRunDirectoryTracker,
    activate_directory_tracker,
)
from config.config_loader import ConfigLoader
from config.settings import Settings
from coordinator.extraction_coordinator import ExtractionCoordinator
from execution.strategy import ExecutionStrategy
from extractor.dispatcher import ExtractorDispatcher, prepared_archive, stego_password_candidates
from extractor.extractor_models import ExtractionResult, ExtractionStatus
from extractor.lz4 import Lz4Extractor
from extractor.seven_zip import CancelledExtraction, SevenZipExtractor, run_extraction_command
from extractor.winrar import WinRarExtractor
from history.models import TaskHistoryRecord
from history.storage import HistoryStorage
from logging_system.logger import GameLogger
from organizer.output_organizer import OutputOrganizer
from organizer.models import ExtractionOutputSource
from password.models import PasswordCandidate, PasswordSource
from password.session_store import SessionPasswordStore
from password.statistics import register_candidates, trial_passwords, unique_candidates
from pipeline.models import PipelineProgress
from report.models import BatchTaskReport, FailureDetail, TaskReport
from report.task_report import ReportGenerator
from security.archive_content_inspector import (
    ArchiveContentInspector,
    DryRunCapacityReport,
    _parse_capacity_listing,
    inspect_dry_run_capacity,
)
from security.archive_safety import ArchiveSafetyChecker
from security.extraction_safety import ExtractionSafetyChecker
from security.models import ArchiveContentInfo
from security.post_extract_verifier import (
    PostExtractVerificationReport, verify_no_wrapped_media as inspect_wrapped_media,
)
from task.models import Task, TaskStatus
from task.task_analyzer import (
    TaskAnalyzer, TaskArchiveScope, activate_archive_scope, active_archive_scope,
)
from task.input_relationship import InputArchiveRelationshipResolver
from task.task_executor import TaskExecutionResult, TaskExecutor
from tools.tool_manager import ToolManager
from tools.models import ToolName
from recovery.manual import ManualPasswordCallback
from version import APP_NAME, APP_VERSION, BUILD_TYPE


@dataclass
class MemberExtractionResult(ExtractionResult):
    wrapped_media_verification: PostExtractVerificationReport | None = None
    error_class: str = "ok"
    retryable: bool = False


@dataclass
class VerifiedTaskReport(TaskReport):
    wrapped_media_verification: list[PostExtractVerificationReport] | None = None


def _redact(value, secrets: set[str]):
    """Copy report data with sensitive free text and paths masked."""
    if not secrets:
        return value
    patterns = [
        re.escape(secret) if len(secret) >= 4 else rf"(?<!\w){re.escape(secret)}(?!\w)"
        for secret in sorted(secrets, key=len, reverse=True) if secret
    ]
    if not patterns:
        return value
    pattern = re.compile("|".join(patterns))

    def redact(item):
        if isinstance(item, Enum):
            return item
        if isinstance(item, Path):
            return Path(pattern.sub("[REDACTED]", str(item)))
        if isinstance(item, str):
            return pattern.sub("[REDACTED]", item)
        if isinstance(item, (list, tuple)):
            return type(item)(redact(entry) for entry in item)
        if isinstance(item, dict):
            return {key: redact(entry) for key, entry in item.items()}
        if is_dataclass(item):
            return replace(item, **{
                field.name: (
                    getattr(item, field.name)
                    if field.name in {"error_class", "error_reason_code"}
                    else redact(getattr(item, field.name))
                )
                for field in fields(item) if field.init
            })
        return item

    return redact(value)


@contextmanager
def _progress_sink(path, callback, secrets: set[str]):
    output = (
        nullcontext(sys.stderr) if path == "-"
        else Path(path).expanduser().open("x", encoding="utf-8") if path is not None
        else nullcontext(None)
    )
    with output as stream:
        last_percent = 0

        def emit(event, stage, percent, archive, message, outcome=None):
            nonlocal last_percent
            if stream is None and callback is None:
                return
            if event != "finished" and 0 <= percent < 100:
                last_percent = percent
            status = {}
            if event == "finished":
                succeeded = outcome.exit_code == 0
                status["status"] = "completed" if succeeded else "failed"
                if not succeeded:
                    stage, percent = "FAILED", last_percent
            payload = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "event": event, "stage": stage, "percent": percent,
                "archive": _redact(str(archive), secrets) if archive is not None else None,
                "message": _redact(message, secrets),
                **status,
            }
            if outcome is not None:
                payload.update(outcome.fields())
            if stream is not None:
                stream.write(json.dumps(payload) + "\n")
                stream.flush()
            if callback is not None:
                callback(payload)
        yield emit


class GameArchiveService:
    """Provide the shared entry point used by CLI, GUI, and future APIs."""

    def __init__(
        self,
        settings: Settings | None = None,
        task_executor: TaskExecutor | None = None,
        report_generator: ReportGenerator | None = None,
        history_storage: HistoryStorage | None = None,
        output_organizer: OutputOrganizer | None = None,
        log_directory: str | Path | None = None,
        config_path: str | Path | None = None,
    ) -> None:
        active_config_path = (
            Path(config_path).expanduser()
            if config_path is not None
            else default_config_path()
        )
        if settings is not None:
            self.settings = settings
            self.config_warnings: list[str] = []
        else:
            config_loader = ConfigLoader(active_config_path)
            self.settings = config_loader.load()
            self.config_warnings = config_loader.warnings.copy()
        self.history_storage = history_storage or HistoryStorage(
            default_history_file()
        )
        self.session_password_store = SessionPasswordStore(
            persist_verified=self.settings.save_passwords,
            defer_load=not (self.settings.save_passwords or self.settings.auto_try_password),
        )
        self.tool_manager = self._create_tool_manager()
        self.task_executor = task_executor or self._create_task_executor(
            self.tool_manager
        )
        if (
            task_executor is not None
            and hasattr(task_executor, "session_password_store")
            and task_executor.session_password_store is None
        ):
            task_executor.session_password_store = self.session_password_store
        self.report_generator = report_generator or ReportGenerator()
        self.output_organizer = output_organizer or OutputOrganizer()
        self.content_selection_callback = None
        self.password_recovery_callback: ManualPasswordCallback | None = None
        self.log_directory = (
            Path(log_directory).expanduser()
            if log_directory is not None
            else default_log_directory()
        )

    def execute_task(
        self,
        task_path: str | Path,
        progress_callback: Callable[[PipelineProgress], None] | None = None,
        process_all_inputs: bool = False,
        content_selection_callback=None,
        manual_password_callback: ManualPasswordCallback | None = None,
        cancelled: Callable[[], bool] | None = None,
        *,
        progress_jsonl_path: str | Path | None = None,
        progress_jsonl_callback: Callable[[dict], None] | None = None,
        verify_no_wrapped_media: bool | None = None,
        use_ffprobe: bool = False,
        additional_password_candidates: list[PasswordCandidate] | None = None,
        validate_report: Callable[[dict], None] | None = None,
    ) -> TaskReport:
        """Run the ordinary recursive workflow with optional JSONL and final verification."""
        requested = Path(task_path).expanduser().resolve()
        scope = TaskArchiveScope(
            requested.parent if requested.is_file() else requested,
            additional_candidates=additional_password_candidates or [],
            secrets=set(stego_password_candidates(getattr(self.settings, "stego_passwords", ()))),
        )
        scope.remember(scope.additional_candidates)
        store = getattr(self, "session_password_store", None)
        if store is not None:
            scope.remember(store.candidates(include_saved=self.settings.auto_try_password))
        verify = (getattr(self.settings, "verify_no_wrapped_media", False)
                  if verify_no_wrapped_media is None else verify_no_wrapped_media)
        with activate_archive_scope(scope), _progress_sink(
            progress_jsonl_path, progress_jsonl_callback, scope.secrets,
        ) as emit:
            if progress_jsonl_path is not None or progress_jsonl_callback is not None:
                scope.tool_progress = lambda archive, percent: emit(
                    "progress", "EXTRACTION", percent, archive, "7-Zip extraction progress",
                )

            def pipeline_progress(update):
                percent = (100 * update.completed_count // update.archive_count
                           if update.archive_count else 0)
                emit("progress", update.phase.value, percent, update.current_archive, "Pipeline progress")
                if progress_callback is not None:
                    progress_callback(_redact(update, scope.secrets))

            emit("started", "ANALYSIS", 0, None, "Task started")
            report = self._execute_task(
                task_path, pipeline_progress if (
                    progress_callback is not None or progress_jsonl_path is not None
                    or progress_jsonl_callback is not None
                ) else None, process_all_inputs, content_selection_callback,
                manual_password_callback, cancelled, verify or use_ffprobe, use_ffprobe,
                validate_report=validate_report,
            )
            outcome = self._task_outcome(report)
            report = replace(report, **outcome.fields())
            emit("finished", "COMPLETED", 100, requested,
                 "Task finished" if outcome.exit_code == 0 else "Task failed", outcome)
            return report

    @staticmethod
    def _task_outcome(report: TaskReport):
        if report.task_status == TaskStatus.CANCELLED.value:
            return classify_outcome(code="cancelled")
        if report.failed_count:
            return combine_failures(
                classify_outcome(
                    code=detail.error_reason_code or detail.error_type, message=detail.reason,
                )
                for detail in report.failure_details
            )
        if not report.success_count:
            return classify_outcome(code="unknown_archive")
        return classify_outcome(success=report.delivery_status != "DELIVERY_FAILED")

    def _execute_task(
        self, task_path, progress_callback, process_all_inputs, content_selection_callback,
        manual_password_callback, cancelled, verify_wrapped_media, use_ffprobe,
        validate_report: Callable[[dict], None] | None = None,
    ) -> TaskReport:
        """Execute one task and apply run-owned temporary-directory rules."""
        store = getattr(self, "session_password_store", None)
        if store is not None:
            if self.settings.save_passwords or self.settings.auto_try_password:
                store.passwords()
            store.persist_verified = self.settings.save_passwords

        requested_path = Path(task_path).expanduser()
        if requested_path.is_file():
            task = Task(
                task_path=requested_path.parent,
                explicit_archive_path=requested_path,
                process_all_inputs=process_all_inputs,
            )
        else:
            task = Task(
                task_path=requested_path,
                process_all_inputs=process_all_inputs,
            )
        task.settings.ignore_android_az = (
            self.settings.ignore_android
            or self.settings.ignore_AZ
            or getattr(self.settings, "ignore_pc", False)
        )
        task.settings.delete_archives = self.settings.delete_archives
        task.settings.delete_empty_folders = self.settings.delete_empty_folders
        tracker = TaskRunDirectoryTracker(task.task_path)
        started_at = perf_counter()
        failure_stage = "APPLICATION"
        scope = active_archive_scope.get()
        secrets = scope.secrets

        with GameLogger(task.task_id, self.log_directory) as game_logger:
            game_logger.info(
                f"Application: {APP_NAME}; version: {APP_VERSION}; "
                f"build: {BUILD_TYPE}"
            )
            game_logger.task_started(_redact(task.task_path, secrets))
            game_logger.info(f"Task 创建: {task.task_id}")
            try:
                def capture_pipeline_progress(update: PipelineProgress) -> None:
                    nonlocal failure_stage
                    failure_stage = update.phase.value
                    if progress_callback is not None:
                        progress_callback(update)

                arguments = {
                    "max_password_attempts": self.settings.max_password_attempts,
                }
                if progress_callback is not None or self._accepts_progress_callback(
                    self.task_executor.execute
                ):
                    arguments["progress_callback"] = capture_pipeline_progress
                active_password_callback = (
                    manual_password_callback or self.password_recovery_callback
                )
                if active_password_callback is not None:
                    def capture_manual_response(request):
                        response = active_password_callback(_redact(request, secrets))
                        if response.password:
                            secrets.add(response.password)
                        return response

                    arguments["manual_password_callback"] = capture_manual_response
                if cancelled is not None:
                    arguments["cancelled"] = cancelled
                game_logger.info("执行开始")
                failure_stage = "ANALYSIS"
                with activate_directory_tracker(tracker):
                    execution_result = self.task_executor.execute(
                        task, **arguments
                    )
                execution_time = perf_counter() - started_at
                game_logger.info(f"执行完成: {task.status.value}")

                failure_stage = "REPORTING"
                report = self.report_generator.generate(
                    execution_result, execution_time=execution_time
                )
                output_sources = (
                    [] if execution_result.cancelled
                    else self._extraction_output_sources(execution_result, tracker)
                )
                failure_stage = "DELIVERY"
                output_roots, final_candidates = (
                    self.output_organizer.resolve_and_organize(
                        task.task_path,
                        output_sources,
                        tracker.owned_directories(),
                        selection_callback=(
                            content_selection_callback
                            or self.content_selection_callback
                        ),
                    )
                )
                report.output_roots = output_roots
                report.final_content_candidates = final_candidates
                report.duplicate_contents = (
                    self.output_organizer.last_duplicate_records.copy()
                )
                report.delivery_units = self.output_organizer.last_delivery_units.copy()
                report.output_paths = [
                    output.final_output_path for output in output_roots
                ]
                unresolved_content_paths = self._unresolved_content_paths(
                    report.final_content_candidates,
                    report.delivery_units,
                )
                needs_selection = bool(unresolved_content_paths)
                if execution_result.success and needs_selection:
                    task.status = TaskStatus.COMPLETED_NEEDS_SELECTION
                    report.delivery_status = "NEEDS_USER_SELECTION"
                    report.summary += " 解压成功，仍有最终内容尚未选择和交付。"
                elif execution_result.success and not report.output_paths:
                    if output_sources:
                        task.status = TaskStatus.DELIVERY_FAILED
                        report.delivery_status = "DELIVERY_FAILED"
                        report.summary += " 解压成功，但最终内容交付失败。"
                elif report.output_paths:
                    report.delivery_status = "DELIVERED"
                report.task_status = task.status.value
                game_logger.info("报告生成")
                for output_path in report.output_paths:
                    game_logger.info(_redact(f"最终输出路径: {output_path}", secrets))
                for detail in report.failure_details:
                    game_logger.error(_redact(
                        "Execution failure: "
                        f"stage={detail.stage}; status={detail.extraction_status}; "
                        f"type={detail.error_type}; tool="
                        f"{detail.final_tool.value if detail.final_tool else 'NONE'}; "
                        f"reason={detail.normalized_reason or detail.reason}", secrets
                    ))

                if execution_result.success and report.failed_count == 0:
                    if task.status is TaskStatus.DELIVERY_FAILED:
                        residuals = self._orphaned_directories(
                            tracker, "ORPHANED_TEMP: DELIVERY_FAILED"
                        )
                    else:
                        failure_stage = "CLEANUP"
                        residuals = self._cleanup_successful_run(
                            task.task_path,
                            tracker,
                            execution_result,
                            game_logger,
                            preserve_content_paths=unresolved_content_paths,
                            protected_output_paths=report.output_paths,
                        )
                else:
                    reason = "TASK_CANCELLED" if execution_result.cancelled else "TASK_FAILED"
                    residuals = self._orphaned_directories(
                        tracker, f"ORPHANED_TEMP: {reason}"
                    )
                report.residual_internal_directories = residuals
                self._append_residual_summary(report)
                if verify_wrapped_media:
                    report = VerifiedTaskReport(
                        **vars(report),
                        wrapped_media_verification=[
                            inspect_wrapped_media(path, use_ffprobe=use_ffprobe)
                            for path in report.output_paths
                        ],
                    )
            except (Exception, KeyboardInterrupt) as error:
                task.status = TaskStatus.FAILED
                normalized_stage = failure_stage.upper()
                if isinstance(error, KeyboardInterrupt):
                    failure_reason = (
                        f"任务在 {failure_stage} 阶段被中断，内部目录已安全保留。"
                    )
                elif (
                    failure_stage == "DELIVERY"
                    and isinstance(error, OSError)
                    and error.errno == errno.ENOSPC
                ):
                    failure_reason = "磁盘空间不足，无法交付内容，内部目录已安全保留。"
                elif any(
                    marker in normalized_stage
                    for marker in ("VERIFY", "VALIDAT", "CHECK")
                ):
                    failure_reason = (
                        f"{failure_stage} 阶段校验失败: {type(error).__name__}。"
                    )
                elif "EXTRACT" in normalized_stage:
                    failure_reason = (
                        f"{failure_stage} 阶段解压工具失败: {type(error).__name__}。"
                    )
                elif any(
                    marker in normalized_stage
                    for marker in ("SCAN", "ANALYS")
                ):
                    failure_reason = (
                        f"{failure_stage} 阶段扫描失败: {type(error).__name__}。"
                    )
                else:
                    failure_reason = (
                        f"{failure_stage} 阶段失败: {type(error).__name__}。"
                    )
                residuals = self._orphaned_directories(
                    tracker, f"ORPHANED_TEMP: {type(error).__name__}"
                )
                report = TaskReport(
                    task_path=task.task_path,
                    total_archives=1,
                    success_count=0,
                    failed_count=1,
                    skipped_count=0,
                    password_attempt_count=0,
                    execution_time=perf_counter() - started_at,
                    failure_details=[
                        FailureDetail(
                            file_path=task.task_path,
                            stage=failure_stage,
                            tool=None,
                            error_type=type(error).__name__,
                            reason=failure_reason,
                            error_reason_code=classify_outcome(error=error).reason_code,
                        )
                    ],
                    residual_internal_directories=residuals,
                    summary=failure_reason,
                )
                self._append_residual_summary(report)
                game_logger.error(
                    "Task exception: "
                    f"stage={failure_stage}; type={type(error).__name__}; "
                    f"reason={failure_reason}"
                )

            if validate_report is not None:
                validate_report({"output_paths": report.output_paths})
            report = _redact(report, secrets)
            try:
                self._save_history(task, report, datetime.now().astimezone())
            except (Exception, KeyboardInterrupt) as error:
                warning = f"历史保存失败（{type(error).__name__}）。"
                game_logger.warning(warning)
                report.summary += f" {warning}"
            else:
                game_logger.info("历史保存成功")
            return report

    @staticmethod
    def _accepts_progress_callback(execute: Callable) -> bool:
        """Keep compatibility with legacy executors that accept no callback."""
        callback = getattr(execute, "side_effect", None) or execute
        parameters = inspect.signature(callback).parameters.values()
        return any(
            parameter.name == "progress_callback"
            or parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        )

    def _archive_passwords(
        self, archive: Path, password: str | None,
        additional_candidates: list[PasswordCandidate] | None,
    ) -> tuple[list[PasswordCandidate], list[PasswordCandidate], set[str]]:
        stego = [
            PasswordCandidate(value, PasswordSource.STEGO)
            for value in stego_password_candidates(self.settings.stego_passwords)
        ]
        saved = self.session_password_store.candidates(
            include_saved=self.settings.auto_try_password
        )
        folders = TaskAnalyzer(settings=self.settings).explicit_sibling_passwords(archive)
        additional = [
            entry for entry in additional_candidates or ()
            if self.settings.auto_empty_folder_passwords or entry.source is not PasswordSource.FOLDER_NAME
        ]
        explicit = []
        if password is not None:
            explicit.append(PasswordCandidate(password, PasswordSource.USER_INPUT))
        ordinary = unique_candidates([*explicit, *additional, *stego, *saved, *folders])
        restoration = unique_candidates([*explicit, *stego, *additional, *saved, *folders])
        register_candidates(ordinary)
        limit = self.settings.max_password_attempts + len(explicit)
        return ordinary[:limit], restoration[:limit], {entry.password for entry in ordinary}

    def _seven_zip_path(self) -> Path:
        tool = self.tool_manager.get_tool_status(ToolName.SEVEN_ZIP)
        if not tool.available or not tool.verified or tool.path is None:
            raise OutcomeError("7-Zip is unavailable", classify_outcome(code="tool_missing"))
        return tool.path

    def dry_run_capacity(
        self, archive_path, target_dir, batch_max_bytes=None, password=None, *,
        task_root=None, progress_jsonl_path=None, progress_jsonl_callback=None,
        additional_password_candidates: list[PasswordCandidate] | None = None,
        validate_report: Callable[[dict], None] | None = None,
    ) -> DryRunCapacityReport:
        """Inspect one archive without creating the output directory or extracting it."""
        if batch_max_bytes is not None and (
            type(batch_max_bytes) is not int or batch_max_bytes <= 0
        ):
            raise ValueError("batch_max_bytes must be a positive integer")
        archive = Path(archive_path).expanduser().resolve(strict=True)
        root = Path(task_root) if task_root is not None else archive.parent
        passwords, restoration, secrets = self._archive_passwords(archive, password, additional_password_candidates)
        with _progress_sink(progress_jsonl_path, progress_jsonl_callback, secrets) as emit:
            emit("started", "INSPECTION", 0, archive, "Capacity inspection started")
            try:
                seven_zip = self._seven_zip_path()
                with prepared_archive(archive, root, trial_passwords(restoration)) as entry:
                    info = ArchiveAnalyzer().analyze(entry, scan_embedded=False)
                    if info.missing_volume_files:
                        raise OutcomeError("Missing split volume", classify_outcome(code="missing_volume"))
                    for candidate in chain((None,), trial_passwords(passwords)):
                        try:
                            report = inspect_dry_run_capacity(
                                entry, target_dir, batch_max_bytes=batch_max_bytes,
                                password=candidate, seven_zip_bin=seven_zip,
                            )
                            break
                        except OutcomeError as error:
                            if (info.real_format == "UNKNOWN"
                                    and error.classification.reason_code == "corrupt_archive"):
                                raise OutcomeError("Unrecognized archive",
                                                   classify_outcome(code="unknown_archive")) from None
                            if error.classification.reason_code != "password_exhausted":
                                raise
                    else:
                        raise OutcomeError("No valid archive password", classify_outcome(code="password_exhausted"))
                report = replace(report, archive_path=str(archive))
                if validate_report is not None:
                    validate_report(report.to_dict())
            except (Exception, KeyboardInterrupt) as error:
                emit("finished", "INSPECTION", 100, archive, "Capacity inspection failed",
                     classify_outcome(error=error))
                raise
            emit("finished", "INSPECTION", 100, archive, "Capacity inspection finished",
                 classify_outcome(success=True))
            return _redact(report, secrets)

    def extract_member_subset(
        self, archive_path, target_dir, members, password=None, *, task_root=None,
        progress_jsonl_path=None, progress_jsonl_callback=None,
        verify_no_wrapped_media: bool | None = None, cancelled: Callable[[], bool] | None = None,
        use_ffprobe: bool = False,
        additional_password_candidates: list[PasswordCandidate] | None = None,
    ) -> MemberExtractionResult:
        """Extract literal member paths into a new target. A directory selects its descendants."""
        archive = Path(archive_path).expanduser().resolve(strict=True)
        root = Path(task_root) if task_root is not None else archive.parent
        target = Path(target_dir).expanduser().absolute()
        if target != target.resolve() or os.path.lexists(target) or archive.is_relative_to(target):
            raise ValueError("Member extraction needs a new target without symlinks")
        if isinstance(members, (str, bytes)):
            raise ValueError("Provide an iterable of member paths")
        members = list(dict.fromkeys(members))
        if not members or any(not isinstance(member, str) for member in members):
            raise ValueError("Provide one or more member paths")
        passwords, restoration, secrets = self._archive_passwords(archive, password, additional_password_candidates)
        verify = (self.settings.verify_no_wrapped_media
                  if verify_no_wrapped_media is None else verify_no_wrapped_media)
        with _progress_sink(progress_jsonl_path, progress_jsonl_callback, secrets) as emit:
            emit("started", "INSPECTION", 0, archive, "Member inspection started")
            try:
                with prepared_archive(archive, root, trial_passwords(restoration)) as entry:
                    result = self._extract_selected(
                        entry, target, members, passwords, cancelled, emit, archive,
                    )
                verification = (
                    inspect_wrapped_media(target, use_ffprobe=use_ffprobe)
                    if result.success and (verify or use_ffprobe) else None
                )
            except (Exception, KeyboardInterrupt) as error:
                emit("finished", "COMPLETED", 100, archive, "Member extraction failed",
                     classify_outcome(error=error))
                raise
            outcome = classify_outcome(
                result.success, code=result.error_reason_code or result.status.value,
                message=result.message,
            )
            emit("finished", "COMPLETED", 100, archive,
                 "Member extraction finished" if result.success else "Member extraction failed", outcome)
            return _redact(MemberExtractionResult(
                **{**vars(result), **outcome.fields()}, wrapped_media_verification=verification,
            ), secrets)

    def _extract_selected(self, entry, target, members, passwords, cancelled, emit, archive):
        seven_zip = self._seven_zip_path()
        archive_info = ArchiveAnalyzer().analyze(entry, scan_embedded=False)
        if archive_info.missing_volume_files:
            raise OutcomeError("Missing split volume", classify_outcome(code="missing_volume"))
        if archive_info.real_format not in SevenZipExtractor.SUPPORTED_FORMATS:
            code = "unknown_archive" if archive_info.real_format == "UNKNOWN" else "unsupported_format"
            raise OutcomeError("Member extraction requires ZIP, RAR or 7z", classify_outcome(code=code))
        safety = ArchiveSafetyChecker(self.settings)
        input_check = safety.check(archive_info)
        if not input_check.safe:
            raise OutcomeError("Archive failed the input safety checks", classify_outcome(
                message="\n".join(input_check.reasons),
            ))
        dispatcher = ExtractorDispatcher(tool_manager=self.tool_manager, settings=self.settings)
        candidates = chain((None,), trial_passwords(passwords))
        last_result = ExtractionResult(
            success=False, status=ExtractionStatus.PASSWORD_REQUIRED,
            message="Archive listing requires a valid password",
        )
        for candidate in candidates:
            command = [str(seven_zip), "l", "-slt", "-sccUTF-8"]
            type_flag = SevenZipExtractor._seven_zip_type_flag(
                entry, archive_info.real_format, is_multi_volume=archive_info.is_multi_volume,
            )
            if type_flag:
                command.append(type_flag)
            if candidate is None:
                command.append("-p-")
            command.extend(("--", str(entry)))
            try:
                listing = run_extraction_command(
                    command, timeout=min(30, self.settings.extraction_timeout_seconds),
                    cancelled=cancelled, input_text=None if candidate is None else candidate + "\n",
                    encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.TimeoutExpired) as error:
                raise OutcomeError("Could not list archive members", classify_outcome(error=error)) from None
            if listing is None:
                return CancelledExtraction()
            if listing.returncode:
                outcome = classify_7zip_failure(listing.returncode, listing.stderr, listing.stdout)
                if outcome.reason_code == "password_exhausted":
                    continue
                raise OutcomeError("Could not list archive members", outcome)
            break
        else:
            return last_result

        entries = _parse_capacity_listing(listing.stdout)
        member_listing = listing.stdout.split("\n----------\n", 1)[1]
        inspected = ArchiveContentInspector()._parse_seven_zip_listing(member_listing)
        by_path = {item.path.replace("\\", "/").rstrip("/"): item for item in entries}
        selected = [name.replace("\\", "/").rstrip("/") for name in members]
        if len(by_path) != len(entries) or any(name not in by_path for name in selected):
            raise OutcomeError("Requested member path is missing or ambiguous",
                               classify_outcome(code="invalid_request"))
        directories = tuple(name + "/" for name in selected if by_path[name].is_dir)
        expected_directories = {
            name for name, item in by_path.items()
            if item.is_dir and (name in selected or name.startswith(directories))
        }
        expected = {
            name: item.size_bytes for name, item in by_path.items()
            if not item.is_dir and (name in selected or name.startswith(directories))
        }
        expected_directories.update(
            parent.as_posix() for name in {*expected, *expected_directories}
            for parent in PurePosixPath(name).parents if parent.parts
        )
        content = ArchiveContentInfo(
            file_count=len(expected), estimated_size=sum(expected.values()), warnings=inspected.warnings,
        )
        member_check = safety.check(archive_info, content)
        if not member_check.safe:
            raise OutcomeError("Archive members failed the path or quota safety checks",
                               classify_outcome(message="\n".join(member_check.reasons)))

        plan = ExecutionStrategy(settings=self.settings).create_plan(archive_info, content)
        target.parent.mkdir(parents=True, exist_ok=True)
        output_check = ExtractionSafetyChecker(self.settings)
        for attempt_password in chain((candidate,), candidates):
            with tempfile.TemporaryDirectory(dir=target.parent, prefix=".gam-members-") as temporary:
                output = Path(temporary) / "extracted"
                result = dispatcher.extract(
                    replace(plan, output_path=output), password=attempt_password,
                    cancelled=cancelled, members=members,
                    on_progress=lambda percent, _line: emit(
                        "progress", "EXTRACTION", percent, archive, "Extracting selected members",
                    ),
                )
                if not result.success:
                    outcome = classify_outcome(
                        code=result.error_reason_code or result.status.value,
                        message=f"{result.message}\n{result.error}",
                    )
                    last_result = replace(result, output_path=None, error="", error_reason_code=outcome.reason_code)
                    if result.status in {ExtractionStatus.PASSWORD_REQUIRED, ExtractionStatus.WRONG_PASSWORD}:
                        continue
                    return last_result
                output_safety = output_check.check(output)
                if not output_safety.safe:
                    raise OutcomeError("Selected output failed the filesystem safety checks",
                                       classify_outcome(message="\n".join(output_safety.reasons)))
                actual = {}
                actual_directories = set()
                for path in output.rglob("*"):
                    metadata = path.lstat()
                    name = path.relative_to(output).as_posix()
                    if stat.S_ISREG(metadata.st_mode):
                        actual[name] = metadata.st_size
                    elif stat.S_ISDIR(metadata.st_mode):
                        actual_directories.add(name)
                    else:
                        raise OutcomeError("Selected output contains a non-regular member",
                                           classify_outcome(code="unsafe_member"))
                if actual != expected or actual_directories != expected_directories:
                    raise OutcomeError("Selected output did not match the archive listing",
                                       classify_outcome(code="corrupt_archive"))
                target.mkdir(mode=0o700)
                moved = []
                try:
                    for path in output.iterdir():
                        path.rename(target / path.name)
                        moved.append(path)
                except OSError:
                    for path in moved:
                        (target / path.name).rename(path)
                    target.rmdir()
                    raise
                return replace(result, output_path=target)
        return last_result

    @staticmethod
    def _extraction_output_sources(
        execution_result: TaskExecutionResult,
        tracker: TaskRunDirectoryTracker,
    ) -> list[ExtractionOutputSource]:
        """Keep archive/output metadata that the plain report path list loses."""
        sources: list[ExtractionOutputSource] = []
        seen: set[Path] = set()

        for pipeline_result in execution_result.pipeline_results:
            for record in pipeline_result.execution_records:
                coordinator_result = record.coordinator_result
                extraction_result = (
                    coordinator_result.extraction_result
                    if coordinator_result is not None
                    else None
                )
                if (
                    coordinator_result is None
                    or not coordinator_result.success
                    or extraction_result is None
                    or extraction_result.output_path is None
                ):
                    continue
                physical = Path(extraction_result.output_path).resolve()
                if physical in seen:
                    continue
                seen.add(physical)
                sources.append(
                    ExtractionOutputSource(
                        physical_output_path=physical,
                        archive_path=record.archive_path,
                        depth=record.depth,
                        parent_archive=record.parent_archive,
                        status=record.status.value,
                        runtime_owned=tracker.owns(physical),
                    )
                )

        # Preserve compatibility with task executors and tests that return
        # coordinator results without Pipeline execution records.
        for coordinator_result in execution_result.coordinator_results:
            extraction_result = coordinator_result.extraction_result
            if (
                not coordinator_result.success
                or extraction_result is None
                or extraction_result.output_path is None
            ):
                continue
            physical = Path(extraction_result.output_path).resolve()
            if physical in seen:
                continue
            seen.add(physical)
            sources.append(
                ExtractionOutputSource(
                    physical_output_path=physical,
                    archive_path=coordinator_result.archive_path,
                    runtime_owned=tracker.owns(physical),
                )
            )
        return sources

    def _cleanup_successful_run(
        self,
        task_path: Path,
        tracker: TaskRunDirectoryTracker,
        execution_result,
        game_logger: GameLogger,
        preserve_content_paths: list[Path] | None = None,
        protected_output_paths: list[Path] | None = None,
    ) -> list[ResidualInternalDirectory]:
        owned_paths = tracker.top_level_directories()
        if not owned_paths:
            return []
        preserve_content_paths = [
            Path(path).expanduser().resolve()
            for path in (preserve_content_paths or [])
        ]
        preserved_owned_paths = {
            owned
            for owned in owned_paths
            if any(
                content == owned or owned in content.parents
                for content in preserve_content_paths
            )
        }
        cleanup_paths = [
            path for path in owned_paths if path not in preserved_owned_paths
        ]
        input_archives: list[Path] = []
        analysis = execution_result.analysis_result
        if analysis is not None:
            for archive_info in analysis.archive_results:
                input_archives.append(archive_info.file_path)
                input_archives.extend(archive_info.volume_files)
        final_root = Path(task_path).expanduser().resolve() / "GameArchive_Output"
        protected = [final_root]
        for output_path in protected_output_paths or []:
            resolved_out = Path(output_path).expanduser().resolve()
            if resolved_out not in protected:
                protected.append(resolved_out)
        manager = CleanupManager(
            task_output_directory=task_path,
            task_root=task_path,
            input_archives=input_archives,
            protected_paths=protected,
        )
        candidates = manager.authorize_owned(
            cleanup_paths, reason="RUN_TEMP_COMPLETED"
        )
        authorized = {candidate.path for candidate in candidates}
        residuals = [
            self._residual(tracker.residual_payload(path), "ORPHANED_TEMP: DELIVERY_PENDING")
            for path in preserved_owned_paths
            if path.exists()
        ]
        residuals.extend(
            self._residual(tracker.residual_payload(path), "ORPHANED_TEMP: SAFETY_VALIDATION_REJECTED")
            for path in cleanup_paths
            if path not in authorized and path.exists()
        )
        for candidate in candidates:
            try:
                manager.delete(candidate.path)
                scope = active_archive_scope.get()
                message = f"Run-owned temporary directory cleaned: {candidate.path}"
                game_logger.info(_redact(message, scope.secrets) if scope is not None else message)
            except (OSError, ValueError) as error:
                residuals.append(
                    self._residual(
                        tracker.residual_payload(candidate.path),
                        f"ORPHANED_TEMP: CLEANUP_{type(error).__name__}",
                    )
                )
        return residuals

    @staticmethod
    def _unresolved_content_paths(
        candidates,
        delivery_units,
    ) -> list[Path]:
        """Return unique user-content roots still waiting for a decision."""
        pending_statuses = {
            "CANDIDATE",
            "NEEDS_USER_SELECTION",
            "AMBIGUOUS",
            "WAITING_USER_DECISION",
        }
        unit_roots = {
            Path(unit.terminal_content_root).expanduser().resolve()
            for unit in delivery_units
            if unit.terminal_content_root is not None
            and unit.selection_status in pending_statuses
        }
        candidate_roots = {
            Path(candidate.content_root).expanduser().resolve()
            for candidate in candidates
            if candidate.has_meaningful_parent_content
            and candidate.selection_status in pending_statuses
        }
        return sorted(
            unit_roots | candidate_roots,
            key=lambda path: str(path).casefold(),
        )

    @staticmethod
    def _orphaned_directories(
        tracker: TaskRunDirectoryTracker,
        reason: str,
    ) -> list[ResidualInternalDirectory]:
        return [
            GameArchiveService._residual(tracker.residual_payload(path), reason)
            for path in tracker.top_level_directories()
        ]

    @staticmethod
    def _residual(path: Path, reason: str) -> ResidualInternalDirectory:
        try:
            created_time = datetime.fromtimestamp(
                path.stat().st_ctime
            ).astimezone()
        except OSError:
            created_time = None
        return ResidualInternalDirectory(
            path=path,
            status="ORPHANED_TEMP",
            reason=reason,
            created_time=created_time,
        )

    @staticmethod
    def _append_residual_summary(report: TaskReport) -> None:
        if report.residual_internal_directories:
            report.summary += (
                " 保留内部目录 "
                f"{len(report.residual_internal_directories)} 个，"
                "状态 ORPHANED_TEMP。"
            )

    def _save_history(
        self,
        task: Task,
        report: TaskReport,
        completed_time: datetime,
    ) -> None:
        self.history_storage.save(
            TaskHistoryRecord(
                task_id=task.task_id,
                task_path=report.task_path or task.task_path,
                status=task.status,
                created_time=task.created_time,
                completed_time=completed_time,
                success=(
                    task.status is TaskStatus.COMPLETED and report.failed_count == 0
                ),
                summary=report.summary,
                app_version=report.app_version,
                build_type=report.build_type,
                output_paths=report.output_paths.copy(),
                final_content_candidates=(
                    report.final_content_candidates.copy()
                ),
                delivery_units=report.delivery_units.copy(),
                failure_details=report.failure_details.copy(),
                delivery_status=report.delivery_status,
                initial_scan_visited_directory_count=(
                    report.initial_scan_visited_directory_count
                ),
                initial_scan_boundaries=report.initial_scan_boundaries.copy(),
                initial_archive_candidates=(
                    report.initial_archive_candidates.copy()
                ),
                input_relationships=report.input_relationships.copy(),
                suppressed_redundant_inputs=(
                    report.suppressed_redundant_inputs.copy()
                ),
                duplicate_contents=report.duplicate_contents.copy(),
                residual_internal_directories=(
                    report.residual_internal_directories.copy()
                ),
                manual_password_attempt_count=(
                    report.manual_password_attempt_count
                ),
                manual_password_used=report.manual_password_used,
                password_recovery_result=report.password_recovery_result,
                container_role_decisions=(
                    report.container_role_decisions.copy()
                ),
            )
        )

    def execute_tasks(
        self,
        task_paths: list[str | Path],
        progress_callback: Callable[[BatchProgressEvent], None] | None = None,
        content_selection_callback=None,
    ) -> BatchTaskReport:
        """Execute multiple independent task roots in input order."""
        task_reports: list[TaskReport] = []
        total_tasks = len(task_paths)
        for current_task, task_path in enumerate(task_paths, start=1):
            normalized_path = Path(task_path).expanduser()
            self._emit_batch_progress(
                progress_callback,
                BatchProgressEvent(
                    "TASK_STARTED",
                    current_task,
                    total_tasks,
                    normalized_path,
                    "RUNNING",
                ),
            )

            def pipeline_progress(update: PipelineProgress) -> None:
                self._emit_batch_progress(
                    progress_callback,
                    BatchProgressEvent(
                        event_type="PIPELINE_PROGRESS",
                        current_task=current_task,
                        total_tasks=total_tasks,
                        task_path=normalized_path,
                        status="RUNNING",
                        archive_count=update.archive_count,
                        completed_count=update.completed_count,
                        failed_count=update.failed_count,
                        phase=update.phase.value,
                        current_archive=update.current_archive,
                    ),
                )

            try:
                arguments = {
                    "progress_callback": (
                        pipeline_progress if progress_callback is not None else None
                    )
                }
                if content_selection_callback is not None:
                    arguments["content_selection_callback"] = content_selection_callback
                task_report = self.execute_task(normalized_path, **arguments)
            except Exception as error:
                task_report = TaskReport(
                    task_path=normalized_path,
                    total_archives=1,
                    success_count=0,
                    failed_count=1,
                    skipped_count=0,
                    password_attempt_count=0,
                    execution_time=None,
                    failure_details=[
                        FailureDetail(
                            normalized_path,
                            "APPLICATION",
                            None,
                            type(error).__name__,
                            "任务执行发生异常",
                        )
                    ],
                    summary=f"任务执行失败: {type(error).__name__}",
                    **classify_outcome(error=error).fields(),
                )
            task_reports.append(task_report)
            status = task_report.task_status or (
                "FAILED" if task_report.failed_count else "COMPLETED"
            )
            self._emit_batch_progress(
                progress_callback,
                BatchProgressEvent(
                    "TASK_FINISHED",
                    current_task,
                    total_tasks,
                    normalized_path,
                    status,
                ),
            )
        return self.report_generator.generate_batch(task_reports)

    @staticmethod
    def _emit_batch_progress(
        callback: Callable[[BatchProgressEvent], None] | None,
        event: BatchProgressEvent,
    ) -> None:
        if callback is not None:
            callback(event)

    def _create_tool_manager(self) -> ToolManager:
        return ToolManager(settings=self.settings)

    def _create_task_executor(self, tool_manager: ToolManager) -> TaskExecutor:
        seven_zip_extractor = SevenZipExtractor(
            tool_manager=tool_manager, settings=self.settings
        )
        lz4_extractor = Lz4Extractor(
            tool_manager=tool_manager, settings=self.settings
        )
        winrar_extractor = WinRarExtractor(
            tool_manager=tool_manager, settings=self.settings
        )
        dispatcher = ExtractorDispatcher(
            seven_zip_extractor=seven_zip_extractor,
            lz4_extractor=lz4_extractor,
            winrar_extractor=winrar_extractor,
            tool_manager=tool_manager,
            settings=self.settings,
        )
        coordinator = ExtractionCoordinator(
            strategy=ExecutionStrategy(settings=self.settings),
            dispatcher=dispatcher,
            extraction_safety_checker=ExtractionSafetyChecker(self.settings),
            settings=self.settings,
        )
        relationship_resolver = InputArchiveRelationshipResolver(
            settings=self.settings,
            tool_manager=tool_manager,
        )
        return TaskExecutor(
            task_analyzer=TaskAnalyzer(
                history_storage=self.history_storage,
                settings=self.settings,
            ),
            coordinator=coordinator,
            input_relationship_resolver=relationship_resolver,
            session_password_store=self.session_password_store,
            settings=self.settings,
        )
