"""连接 Pipeline、Coordinator 和 ArchiveFinder 的递归执行器。"""

from copy import copy
from dataclasses import replace
from pathlib import Path
import stat
from typing import Callable

from analyzer.stego_detector import StegoRestoreError
from analyzer.volume_detector import VolumeConflictError
from config.settings import Settings
from coordinator.extraction_coordinator import ExtractionCoordinator
from coordinator.models import CoordinatorResult
from execution.output_paths import OutputPathGenerator
from extractor.dispatcher import (
    IncompleteStagedArchive,
    native_archive_progress,
    prepared_archive,
    stego_password_candidates,
)
from password.models import PasswordCandidate, PasswordSource
from password.scoring import PasswordScorer
from password.statistics import register_candidates, trial_passwords, unique_candidates
from pipeline.extraction_pipeline import ExtractionPipeline
from pipeline.models import (
    ArchiveExecutionRecord,
    ArchiveTaskItem,
    ArchiveTaskStatus,
    PipelinePhase,
    PipelineResult,
    PipelineProgress,
    SkippedArchiveRecord,
)
from rules.platform_filter import PlatformFilter
from scanner.archive_finder import ArchiveFinder, ArchiveScanMode
from security.extraction_safety import ExtractionSafetyChecker
from password.session_store import SessionPasswordStore
from recovery.manual import ManualPasswordCallback
from task.task_analyzer import active_archive_scope, expand_folder_password_candidates


class _StagedOutputStrategy:
    def __init__(self, strategy, original: Path) -> None:
        self.strategy = strategy
        self.original = original

    def create_plan(self, archive_info, content_info):
        plan = self.strategy.create_plan(archive_info, content_info)
        if plan.output_path is not None:
            return replace(plan, output_path=OutputPathGenerator.for_archive(self.original))
        return plan


class ExtractionPipelineRunner:
    """有限递归处理一个初始压缩包，不删除或清理任何文件。"""

    def __init__(
        self,
        coordinator: ExtractionCoordinator | None = None,
        archive_finder: ArchiveFinder | None = None,
        settings: Settings | None = None,
        platform_filter: PlatformFilter | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.coordinator = coordinator or ExtractionCoordinator(
            extraction_safety_checker=ExtractionSafetyChecker(self.settings),
            settings=self.settings,
        )
        self.archive_finder = archive_finder or ArchiveFinder()
        self.platform_filter = platform_filter or PlatformFilter(self.settings)

    def run(
        self,
        initial_archive: str | Path,
        password_candidates: list[PasswordCandidate] | None = None,
        max_depth: int | None = None,
        max_tasks: int | None = None,
        max_password_attempts: int | None = None,
        progress_callback: Callable[[PipelineProgress], None] | None = None,
        manual_password_callback: ManualPasswordCallback | None = None,
        session_password_store: SessionPasswordStore | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> PipelineResult:
        """从一个初始压缩包开始执行受限的递归解压流程。"""
        max_depth = (
            self.settings.max_recursive_depth if max_depth is None else max_depth
        )
        max_tasks = (
            self.settings.max_archive_tasks if max_tasks is None else max_tasks
        )
        max_password_attempts = (
            self.settings.max_password_attempts
            if max_password_attempts is None
            else max_password_attempts
        )

        if not 0 <= max_password_attempts <= 100:
            raise ValueError("max_password_attempts 必须在 0 到 100 之间")

        pipeline = ExtractionPipeline(
            max_depth=max_depth,
            max_tasks=max_tasks,
            settings=self.settings,
        )
        candidates = password_candidates.copy() if password_candidates else []
        scope = active_archive_scope.get()
        if scope is not None:
            candidates = [*scope.additional_candidates, *candidates]
        if not self.settings.auto_empty_folder_passwords:
            candidates = [
                candidate for candidate in candidates
                if candidate.source is not PasswordSource.FOLDER_NAME
            ]
        stego_candidates = [
            PasswordCandidate(password=password, source=PasswordSource.STEGO)
            for password in stego_password_candidates(self.settings.stego_passwords)
        ]
        candidates.extend(stego_candidates)
        register_candidates(PasswordScorer().sort_candidates(candidates))
        if scope is not None:
            scope.remember(candidates)
        platform_content_root = Path(initial_archive).expanduser().resolve().parent
        initial_root = scope.root if scope is not None else platform_content_root
        archive_scopes = {}
        excluded_directories = set()
        if scope is not None and scope.analysis is not None:
            archive_scopes.update(
                (archive.file_path, (initial_root, archive.volume_files))
                for archive in scope.analysis.archive_results
            )
            excluded_directories = {
                boundary.path for boundary in scope.analysis.initial_scan_boundaries
                if not boundary.should_descend
            }
        execution_records: list[ArchiveExecutionRecord] = []
        skipped_archives: list[SkippedArchiveRecord] = []
        container_role_decisions = []
        initial_item = pipeline.add_task(
            initial_archive,
            depth=0,
            parent_archive=None,
            is_initial=True,
        )
        archive_count = 1 if initial_item is not None else 0
        self._emit_progress(
            progress_callback,
            pipeline,
            archive_count,
            PipelinePhase.EXTRACTING,
            initial_archive,
        )

        while True:
            item = pipeline.get_next_task()
            if item is None:
                break
            self._emit_progress(
                progress_callback,
                pipeline,
                archive_count,
                PipelinePhase.EXTRACTING,
                item.archive_path,
            )

            try:
                process_arguments = {
                    "archive_path": item.archive_path,
                    "password_candidates": candidates,
                    "max_password_attempts": max_password_attempts,
                }
                if manual_password_callback is not None:
                    process_arguments["manual_password_callback"] = (
                        manual_password_callback
                    )
                if session_password_store is not None:
                    process_arguments["session_password_store"] = (
                        session_password_store
                    )
                if cancelled is not None:
                    process_arguments["cancelled"] = cancelled
                root, known_volumes = archive_scopes.get(
                    item.archive_path, (initial_root, None)
                )
                coordinator_result = self._process_prepared_archive(
                    item.archive_path, root, known_volumes, process_arguments,
                    stego_candidates, max_password_attempts,
                    excluded_directories if item.depth == 0 else None,
                )
            except (OSError, ValueError) as error:
                pipeline.steps.append(
                    f"协调任务异常: {item.archive_path} - {error}"
                )
                pipeline.mark_failed(item)
                execution_records.append(self._create_record(item, None))
                self._emit_progress(
                    progress_callback, pipeline, archive_count,
                    PipelinePhase.COMPLETED, item.archive_path
                )
                continue

            for step in coordinator_result.steps:
                pipeline.steps.append(f"[{item.archive_path.name}] {step}")

            if not coordinator_result.success:
                pipeline.steps.append(
                    f"协调任务失败: {item.archive_path} - "
                    f"{coordinator_result.error_message}"
                )
                pipeline.mark_failed(item)
                execution_records.append(
                    self._create_record(item, coordinator_result)
                )
                self._emit_progress(
                    progress_callback, pipeline, archive_count,
                    PipelinePhase.COMPLETED, item.archive_path
                )
                if coordinator_result.control_action == "CANCEL_TASK":
                    pipeline.steps.append("用户取消整个任务")
                    break
                continue

            extraction_result = coordinator_result.extraction_result
            output_path = (
                extraction_result.output_path if extraction_result else None
            )
            if output_path is None:
                pipeline.steps.append(
                    f"成功结果缺少输出目录: {item.archive_path}"
                )
                pipeline.mark_failed(item)
                execution_records.append(
                    self._create_record(item, coordinator_result)
                )
                self._emit_progress(
                    progress_callback, pipeline, archive_count,
                    PipelinePhase.COMPLETED, item.archive_path
                )
                continue

            pipeline.set_task_status(item, ArchiveTaskStatus.SCANNING)
            self._emit_progress(
                progress_callback,
                pipeline,
                archive_count,
                PipelinePhase.SCANNING,
                item.archive_path,
            )
            try:
                discovered_archives = self.archive_finder.find(
                    output_path,
                    scan_mode=ArchiveScanMode.PIPELINE_SCAN,
                )
                container_role_decisions.extend(
                    self.archive_finder.last_container_role_decisions
                )
            except OSError as error:
                pipeline.steps.append(
                    f"扫描输出目录失败: {output_path} - {error}"
                )
                pipeline.mark_failed(item)
                execution_records.append(
                    self._create_record(item, coordinator_result)
                )
                self._emit_progress(
                    progress_callback, pipeline, archive_count,
                    PipelinePhase.COMPLETED, item.archive_path
                )
                continue

            pipeline.set_task_status(item, ArchiveTaskStatus.VALIDATING)
            self._emit_progress(
                progress_callback,
                pipeline,
                archive_count,
                PipelinePhase.VALIDATING,
                item.archive_path,
            )
            pipeline.steps.append(
                f"发现新压缩包: {len(discovered_archives)} 个，"
                f"来源: {item.archive_path}"
            )
            if discovered_archives and self.settings.auto_empty_folder_passwords:
                new_folder_candidates = self._collect_extracted_empty_folder_passwords(
                    output_path,
                    discovered_archives,
                    existing=candidates,
                )
                if new_folder_candidates:
                    candidates.extend(new_folder_candidates)
                    register_candidates(new_folder_candidates)
                    if scope is not None:
                        scope.remember(new_folder_candidates)
                    pipeline.steps.append(
                        f"从解压目录发现空文件夹密码候选: {len(new_folder_candidates)} 个"
                    )
            for archive_info in discovered_archives:
                filter_result = self.platform_filter.check(
                    archive_info.file_path,
                    settings=self.settings,
                    root_path=platform_content_root,
                )
                if filter_result.skipped:
                    skipped_archives.append(
                        SkippedArchiveRecord(
                            archive_path=archive_info.file_path,
                            depth=item.depth + 1,
                            parent_archive=item.archive_path,
                            reason=filter_result.reason,
                        )
                    )
                    pipeline.steps.append(
                        f"平台规则跳过: {archive_info.file_path} - "
                        f"{filter_result.reason}"
                    )
                    continue

                added_item = pipeline.add_task(
                    archive_path=archive_info.file_path,
                    depth=item.depth + 1,
                    parent_archive=item.archive_path,
                    is_embedded_archive=archive_info.is_embedded_archive,
                )
                if added_item is not None:
                    archive_scopes[added_item.archive_path] = (
                        output_path.resolve(), archive_info.volume_files
                    )
                    archive_count += 1

            pipeline.mark_processed(item)
            execution_records.append(
                self._create_record(item, coordinator_result)
            )
            self._emit_progress(
                progress_callback, pipeline, archive_count,
                PipelinePhase.COMPLETED, item.archive_path
            )

        result = pipeline.get_result()
        result.execution_records = execution_records
        result.skipped_archives = skipped_archives
        result.container_role_decisions = container_role_decisions
        result.cancelled = any(
            record.coordinator_result is not None
            and record.coordinator_result.control_action == "CANCEL_TASK"
            for record in execution_records
        ) or (cancelled is not None and cancelled())
        if result.cancelled:
            result.success = False
        return result

    def _process_prepared_archive(
        self, original: Path, root: Path, known_volumes: list[Path] | None,
        arguments: dict, stego_candidates: list[PasswordCandidate], max_attempts: int,
        excluded_directories: set[Path] | None,
    ) -> CoordinatorResult:
        candidates = arguments["password_candidates"]
        restoration_passwords = trial_passwords(
            unique_candidates([*stego_candidates, *candidates])[:max_attempts],
        )
        scope = active_archive_scope.get()
        progress = scope.tool_progress if scope is not None else None
        token = native_archive_progress.set(
            (lambda percent, _line: progress(original, percent)) if progress is not None else None
        )
        try:
            with prepared_archive(
                original, root, restoration_passwords, known_volumes=known_volumes,
                excluded_directories=excluded_directories,
            ) as entry:
                if entry == original:
                    return self.coordinator.process(**arguments)
                coordinator = copy(self.coordinator)
                coordinator.strategy = _StagedOutputStrategy(coordinator.strategy, original)
                result = coordinator.process(**{**arguments, "archive_path": entry})
                return replace(result, archive_path=original)
        except IncompleteStagedArchive as error:
            return CoordinatorResult(
                success=False, archive_path=original, error_type="MISSING_VOLUME",
                failure_stage="VOLUME_DETECTION", error_message=str(error),
                missing_files=error.missing_files, user_message=str(error),
            )
        except (StegoRestoreError, VolumeConflictError) as error:
            error_type = "STEGO_RESTORE_FAILED" if isinstance(error, StegoRestoreError) else "AMBIGUOUS_VOLUME"
            return CoordinatorResult(
                success=False, archive_path=original, error_type=error_type,
                failure_stage="ARCHIVE_PREPARATION", error_message=str(error),
            )
        finally:
            native_archive_progress.reset(token)

    @staticmethod
    def _emit_progress(
        callback: Callable[[PipelineProgress], None] | None,
        pipeline: ExtractionPipeline,
        archive_count: int,
        phase: PipelinePhase,
        current_archive: str | Path | None,
    ) -> None:
        if callback is None:
            return
        callback(
            PipelineProgress(
                archive_count=archive_count,
                completed_count=len(pipeline.processed_archives),
                failed_count=len(pipeline.failed_archives),
                phase=phase,
                current_archive=(
                    Path(current_archive).expanduser().resolve()
                    if current_archive is not None
                    else None
                ),
            )
        )

    @staticmethod
    def _collect_extracted_empty_folder_passwords(
        output_path: Path,
        discovered_archives: list,
        *,
        existing: list[PasswordCandidate],
    ) -> list[PasswordCandidate]:
        """Collect true empty non-symlink directories beside newly extracted archives."""
        seen_passwords = {
            candidate.password for candidate in existing if candidate.password
        }
        search_dirs: list[Path] = []
        seen_dirs: set[Path] = set()
        for candidate_dir in [
            output_path,
            *(archive.file_path.parent for archive in discovered_archives),
        ]:
            resolved_dir = candidate_dir.expanduser().resolve()
            if resolved_dir not in seen_dirs and resolved_dir.is_dir():
                seen_dirs.add(resolved_dir)
                search_dirs.append(resolved_dir)

        collected: list[PasswordCandidate] = []
        for directory in search_dirs:
            try:
                children = sorted(
                    directory.iterdir(),
                    key=lambda path: (path.name.casefold(), path.name),
                )
            except OSError:
                continue
            for child in children:
                try:
                    metadata = child.lstat()
                    if not stat.S_ISDIR(metadata.st_mode):
                        continue
                    if getattr(metadata, "st_file_attributes", 0) & getattr(
                        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
                    ):
                        continue
                    if any(child.iterdir()):
                        continue
                except OSError:
                    continue
                collected.append(
                    PasswordCandidate(
                        password=child.name,
                        source=PasswordSource.FOLDER_NAME,
                        source_path=child.resolve(),
                    )
                )
        return [
            candidate for candidate in expand_folder_password_candidates(collected)
            if candidate.password not in seen_passwords
        ]

    @staticmethod
    def _create_record(
        item: ArchiveTaskItem,
        coordinator_result: CoordinatorResult | None,
    ) -> ArchiveExecutionRecord:
        """从最终任务状态和协调结果创建不可缺失的记录。"""
        extraction_result = (
            coordinator_result.extraction_result if coordinator_result else None
        )
        output_path = extraction_result.output_path if extraction_result else None
        return ArchiveExecutionRecord(
            archive_path=item.archive_path,
            depth=item.depth,
            parent_archive=item.parent_archive,
            status=item.status,
            coordinator_result=coordinator_result,
            output_path=output_path,
        )
