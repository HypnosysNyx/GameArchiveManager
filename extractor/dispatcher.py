"""根据 ExtractionPlan 选择对应的外部工具执行器。"""

from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import shutil
from typing import Callable, Iterable, Protocol

from analyzer.stego_detector import detect_stego_container, restore_stego_volume
from analyzer.volume_detector import SplitArchiveDetector, VolumeConflictError, VolumeStagingArea
from config.settings import Settings
from execution.models import ExtractionPlan
from extractor.extractor_models import ExtractionResult, ExtractionStatus
from extractor.lz4 import Lz4Extractor
from extractor.seven_zip import CancelledExtraction, SevenZipExtractor
from extractor.winrar import WinRarExtractor
from tools.models import ToolName
from tools.tool_manager import ToolManager


native_archive_progress: ContextVar[Callable[[int, str], None] | None] = ContextVar(
    "gam_native_archive_progress", default=None,
)


class IncompleteStagedArchive(ValueError):
    """A staged archive needs one or more missing numbered volumes."""

    def __init__(self, missing_files: list[Path]) -> None:
        self.missing_files = missing_files
        super().__init__("缺少分卷文件")


def stego_password_candidates(configured: Iterable[str]) -> list[str]:
    """Add GAM_STEGO_PASSWORDS as a JSON array or one password per line."""
    raw = os.environ.get("GAM_STEGO_PASSWORDS", "")
    if raw.lstrip().startswith("["):
        try:
            values = json.loads(raw)
        except ValueError:
            raise ValueError("Invalid GAM_STEGO_PASSWORDS JSON array") from None
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            raise ValueError("GAM_STEGO_PASSWORDS must contain only strings")
    else:
        values = raw.splitlines()
    return list(dict.fromkeys(value for value in (*configured, *values) if value))


@contextmanager
def prepared_archive(
    archive_path: Path, root: Path, passwords: Iterable[str], *,
    known_volumes: list[Path] | None = None,
    excluded_directories: set[Path] | None = None,
):
    """Open a logical archive path for analysis and extraction within one scope."""
    archive_path = archive_path.expanduser().resolve()
    root = root.expanduser().resolve()
    if root not in archive_path.parents:
        raise ValueError("Archive must be within the task root")
    detector = SplitArchiveDetector()
    volume_set = None
    if detector.numbered_match(archive_path.name):
        if known_volumes and archive_path in known_volumes:
            volume_set = detector.index_numbered(known_volumes, task_root=root).get(archive_path)
        else:
            volume_set = detector.detect(
                archive_path, task_root=root if root != archive_path.parent else None,
            )
        if volume_set and volume_set.duplicate_indices:
            raise VolumeConflictError(volume_set)
        if volume_set and volume_set.entry_path.is_file():
            archive_path = volume_set.entry_path
    stego = detect_stego_container(archive_path, include_invalid=True)
    if stego is None and (volume_set is None or not volume_set.normalized_base):
        yield archive_path
        return
    if stego is None and volume_set.missing_files:
        raise IncompleteStagedArchive(volume_set.missing_files)
    if stego is None and all(
        source == archive_path.parent / f"{volume_set.normalized_base}.{index:03d}"
        for index, source in enumerate(volume_set.volume_files, 1)
    ):
        yield archive_path
        return

    with VolumeStagingArea() as area:
        if stego is not None:
            restored = restore_stego_volume(archive_path, area.path, passwords)
            restored_number = detector.numbered_match(restored.filename)
            if restored_number is None:
                if volume_set is not None:
                    raise ValueError("Restored archive does not match its numbered source")
                yield restored.restored_path
                return
            if volume_set is None:
                if excluded_directories:
                    files = [restored.restored_path]
                    base = restored_number.group("base").casefold()
                    for current, directories, names in os.walk(root):
                        parent = Path(current)
                        directories[:] = [
                            name for name in directories if parent / name not in excluded_directories
                        ]
                        files.extend(
                            parent / name for name in names
                            if (match := detector.numbered_match(name)) is not None
                            and match.group("base").casefold() == base
                        )
                    volume_set = detector.index_numbered(
                        files, task_root=root, restored_first=restored.restored_path,
                    )[restored.restored_path]
                else:
                    volume_set = detector.detect_restored(restored.restored_path, root)
            if volume_set.duplicate_indices:
                raise VolumeConflictError(volume_set)
            if volume_set.missing_files:
                raise IncompleteStagedArchive([
                    archive_path.parent / missing.name for missing in volume_set.missing_files
                ])
            first = area.stage(volume_set, restored_first=restored.restored_path)
        else:
            first = area.stage(volume_set)

        # The analyzer and 7-Zip adapter resolve their entry paths. Keep the
        # first file at its normalized path so resolution preserves its siblings.
        if first.is_symlink():
            source = first.resolve(strict=True)
            first.unlink()
            try:
                os.link(source, first)
            except OSError:
                with source.open("rb") as volume, first.open("xb") as staged:
                    shutil.copyfileobj(volume, staged)
        yield first


class ExtractorAdapter(Protocol):
    """所有工具适配器共同遵循的最小接口。"""

    def extract(
        self, plan: ExtractionPlan, password: str | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> ExtractionResult:
        ...


class ExtractorDispatcher:
    """按计划中的 selected_tool 分派执行器，不执行工具下载。"""

    def __init__(
        self,
        seven_zip_extractor: ExtractorAdapter | None = None,
        lz4_extractor: ExtractorAdapter | None = None,
        winrar_extractor: ExtractorAdapter | None = None,
        tool_manager: ToolManager | None = None,
        settings: Settings | None = None,
    ) -> None:
        active_settings = settings or Settings()
        # Settings 在 Dispatcher 边界一次性注入 ToolManager，所有 Adapter
        # 共用同一份已经完成路径检测和版本验证的工具状态。
        shared_tool_manager = tool_manager or ToolManager(settings=active_settings)
        self.tool_manager = shared_tool_manager
        self._extractors: dict[ToolName, ExtractorAdapter | None] = {
            ToolName.SEVEN_ZIP: seven_zip_extractor
            or SevenZipExtractor(shared_tool_manager, settings=active_settings),
            ToolName.LZ4: lz4_extractor
            or Lz4Extractor(shared_tool_manager, settings=active_settings),
            ToolName.WINRAR: winrar_extractor
            or WinRarExtractor(shared_tool_manager, settings=active_settings),
        }

    def extract(
        self, plan: ExtractionPlan, password: str | None = None,
        cancelled: Callable[[], bool] | None = None,
        *,
        members: list[str] | None = None,
        on_progress: Callable[[int, str], None] | None = None,
    ) -> ExtractionResult:
        """选择并调用计划指定的执行器。"""
        selected_tool = plan.selected_tool
        if cancelled is not None and cancelled():
            return CancelledExtraction(output_path=plan.output_path, tool_used=selected_tool)
        if selected_tool is None:
            return ExtractionResult(
                success=False,
                message="执行计划未选择工具",
                output_path=plan.output_path,
                error=plan.message,
                status=ExtractionStatus.FAILED,
            )

        extractor = self._extractors.get(selected_tool)
        if extractor is None:
            return ExtractionResult(
                success=False,
                message=f"{selected_tool.value} 执行器尚未配置",
                output_path=plan.output_path,
                error="请配置对应的 Extractor Adapter",
                tool_used=selected_tool,
                status=ExtractionStatus.TOOL_NOT_FOUND,
            )
        options = {}
        if cancelled is not None:
            options["cancelled"] = cancelled
        if on_progress is None and isinstance(extractor, SevenZipExtractor):
            on_progress = native_archive_progress.get()
        if members is not None or on_progress is not None:
            if selected_tool is not ToolName.SEVEN_ZIP:
                return ExtractionResult(
                    success=False, message="成员筛选和流式进度需要 7-Zip",
                    status=ExtractionStatus.FAILED, tool_used=selected_tool,
                )
            if members is not None:
                options["members"] = members
            if on_progress is not None:
                options["on_progress"] = on_progress
        return extractor.extract(plan, password=password, **options)

    def register(
        self, tool_name: ToolName | str, extractor: ExtractorAdapter
    ) -> None:
        """注册或替换一个工具适配器。"""
        self._extractors[ToolName(tool_name)] = extractor
