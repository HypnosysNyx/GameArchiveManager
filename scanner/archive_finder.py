"""Find verified archives while keeping initial and pipeline scans distinct."""

import errno
import os
import stat
from enum import Enum
from pathlib import Path

from analyzer.archive_analyzer import ArchiveAnalyzer
from analyzer.models import ArchiveInfo
from analyzer.volume_detector import SplitArchiveDetector, VolumeConflictError, VolumeSet
from rules.container_policy import (
    ContainerRoleDecision,
    ContainerRolePolicy,
)
from scanner.initial_scan_boundary import (
    InitialArchiveCandidate,
    InitialScanBoundaryResolver,
    InitialScanClassification,
    InitialScanDiagnostics,
    InitialScanSpaceResolver,
)
from scanner.scanner import Scanner


_AnalysisFingerprint = tuple[
    tuple[int, ...], tuple[tuple[str, str, tuple[int, ...]], ...]
]


class ArchiveScanMode(str, Enum):
    """Control whether generated output and game-content boundaries apply."""

    INITIAL_SCAN = "INITIAL_SCAN"
    PIPELINE_SCAN = "PIPELINE_SCAN"


class ArchiveFinder:
    """Read files recursively and return only analyzer-confirmed archives."""

    SUPPORTED_EXTENSIONS = {".zip", ".rar", ".7z", ".lz4"}
    SUPPORTED_FORMATS = {"ZIP", "RAR", "7Z", "LZ4", "STEGO"}
    MIN_CONFIDENCE = 1.0

    def __init__(
        self,
        analyzer: ArchiveAnalyzer | None = None,
        initial_boundary_resolver: InitialScanBoundaryResolver | None = None,
        container_role_policy: ContainerRolePolicy | None = None,
    ) -> None:
        self.analyzer = analyzer or ArchiveAnalyzer()
        self.initial_boundary_resolver = (
            initial_boundary_resolver or InitialScanBoundaryResolver()
        )
        self.container_role_policy = container_role_policy or ContainerRolePolicy()
        self.last_scan_diagnostics = InitialScanDiagnostics()
        self.last_container_role_decisions: list[ContainerRoleDecision] = []
        self.last_volume_conflicts: list[VolumeSet] = []
        self.last_deferred_volume_sets: list[VolumeSet] = []
        self._analysis_cache: dict[Path, tuple[_AnalysisFingerprint, ArchiveInfo]] = {}

    def find(
        self,
        folder_path: str | Path,
        scan_mode: ArchiveScanMode = ArchiveScanMode.PIPELINE_SCAN,
        exclude_generated_outputs: bool | None = None,
        initial_space_resolver: InitialScanSpaceResolver | None = None,
    ) -> list[ArchiveInfo]:
        """Find archives; only INITIAL_SCAN applies game-root pruning."""
        if exclude_generated_outputs is not None:
            scan_mode = (
                ArchiveScanMode.INITIAL_SCAN
                if exclude_generated_outputs
                else ArchiveScanMode.PIPELINE_SCAN
            )
        if not isinstance(scan_mode, ArchiveScanMode):
            scan_mode = ArchiveScanMode(scan_mode)

        root = Path(folder_path).expanduser().resolve()
        self.last_scan_diagnostics = InitialScanDiagnostics()
        self.last_container_role_decisions = []
        self.last_volume_conflicts = []
        self.last_deferred_volume_sets = []
        if not root.exists():
            raise FileNotFoundError(f"扫描目录不存在: {root}")
        if root.is_file():
            return self._find_explicit_file(root, scan_mode)
        if not root.is_dir():
            raise NotADirectoryError(f"扫描路径不是目录: {root}")

        scan_space = initial_space_resolver or InitialScanSpaceResolver(root)

        scan_files: list[Path] = []
        walk_entries: list[
            tuple[Path, tuple[str, ...], tuple[str, ...], tuple[int, ...]]
        ] = []
        for current_path, directory_names, file_names in os.walk(root):
            current = Path(current_path)
            try:
                directory_fingerprint = Scanner._stat_fingerprint(current.stat())
            except OSError:
                directory_fingerprint = ()
            walk_entries.append(
                (
                    current,
                    tuple(directory_names),
                    tuple(file_names),
                    directory_fingerprint,
                )
            )
            if scan_mode is ArchiveScanMode.INITIAL_SCAN:
                self.last_scan_diagnostics.visited_directory_count += 1
                allowed_directories: list[str] = []
                for name in directory_names:
                    space_boundary = scan_space.resolve(current / name)
                    if space_boundary is None:
                        allowed_directories.append(name)
                    else:
                        self.last_scan_diagnostics.boundaries.append(
                            space_boundary
                        )
                directory_names[:] = allowed_directories
                boundary = self.initial_boundary_resolver.resolve(current)
                if (
                    boundary.classification
                    is not InitialScanClassification.NORMAL_DIRECTORY
                ):
                    self.last_scan_diagnostics.boundaries.append(boundary)
                if not boundary.should_descend:
                    directory_names[:] = []
                    boundary.descended = False
                    continue

            directory_names.sort()
            file_names.sort()
            scan_files.extend(current / name for name in file_names)

        archives = self._find_in_scope(root, scan_files, scan_mode)
        seen_files = set(scan_files)
        self._analysis_cache = {
            path: cached
            for path, cached in self._analysis_cache.items()
            if path in seen_files
        }
        pruned_directories = {
            boundary.path
            for boundary in self.last_scan_diagnostics.boundaries
            if not boundary.should_descend
        }
        Scanner._remember_walk(root, pruned_directories, walk_entries)
        return archives

    def _find_in_scope(
        self, root: Path, files: list[Path], scan_mode: ArchiveScanMode
    ) -> list[ArchiveInfo]:
        detector = SplitArchiveDetector()
        numbered = detector.index_numbered(files, task_root=root)
        indexed_groups: set[str] = set()
        confirmed: list[tuple[ArchiveInfo, VolumeSet | None]] = []
        for path in files:
            volume_set = numbered.get(path)
            try:
                if volume_set is not None:
                    if volume_set.group_id in indexed_groups:
                        continue
                    indexed_groups.add(volume_set.group_id)
                    archive = self.analyzer.analyze(path, volume_set=volume_set)
                else:
                    if detector.numbered_match(path.name):
                        try:
                            if not path.resolve().is_relative_to(root):
                                continue
                        except RuntimeError:  # A symlink loop on older Python versions.
                            continue
                    archive = self._analyze(path)
            except VolumeConflictError as error:
                self.last_volume_conflicts.append(error.volume_set)
                continue
            except OSError:
                continue
            if self._is_confirmed_archive(archive):
                confirmed.append((archive, volume_set))

        # An unnumbered encrypted PNG cannot expose its authenticated basename
        # until restoration. Keep its possible followers pending in this scope.
        has_locked_stego = any(
            archive.real_format == "STEGO" and not archive.is_multi_volume
            for archive, _ in confirmed
        )
        archives = []
        seen_volume_groups: set[str] = set()
        for archive, volume_set in confirmed:
            if has_locked_stego and volume_set and volume_set.entry_path not in volume_set.volume_files:
                self.last_deferred_volume_sets.append(volume_set)
                continue
            decision = self.container_role_policy.classify(
                archive, scan_mode=scan_mode, explicit_input=False
            )
            self.last_container_role_decisions.append(decision)
            if not decision.should_auto_extract:
                continue
            if archive.volume_group:
                if archive.volume_group in seen_volume_groups:
                    continue
                seen_volume_groups.add(archive.volume_group)
            archives.append(archive)
            if scan_mode is ArchiveScanMode.INITIAL_SCAN:
                self.last_scan_diagnostics.archive_candidates.append(
                    InitialArchiveCandidate(
                        path=archive.file_path,
                        reason=f"DISCOVERED_REAL_FORMAT_{archive.real_format}",
                        explicit=False,
                    )
                )
        return archives

    def _find_explicit_file(
        self, path: Path, scan_mode: ArchiveScanMode
    ) -> list[ArchiveInfo]:
        if scan_mode is not ArchiveScanMode.INITIAL_SCAN:
            raise NotADirectoryError(f"扫描路径不是目录: {path}")
        try:
            archive_info = self._analyze(path)
        except VolumeConflictError as error:
            self.last_volume_conflicts.append(error.volume_set)
            return []
        if not self._is_confirmed_archive(archive_info):
            return []
        decision = self.container_role_policy.classify(
            archive_info,
            scan_mode=scan_mode,
            explicit_input=True,
        )
        self.last_container_role_decisions.append(decision)
        if not decision.should_auto_extract:
            return []
        self.last_scan_diagnostics.archive_candidates.append(
            InitialArchiveCandidate(
                path=archive_info.file_path,
                reason=f"EXPLICIT_REAL_FORMAT_{archive_info.real_format}",
                explicit=True,
            )
        )
        return [archive_info]

    def _analyze(self, path: Path) -> ArchiveInfo:
        """Reuse analysis while the file and its possible volume set are unchanged."""
        fingerprint = self._analysis_fingerprint(path)
        cached = self._analysis_cache.get(path)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]

        archive_info = self.analyzer.analyze(path)
        after_fingerprint = self._analysis_fingerprint(path)
        if after_fingerprint == fingerprint:
            self._analysis_cache[path] = (fingerprint, archive_info)
        else:
            self._analysis_cache.pop(path, None)
        return archive_info

    @staticmethod
    def _analysis_fingerprint(path: Path) -> _AnalysisFingerprint:
        file_stat = path.lstat()
        if stat.S_ISLNK(file_stat.st_mode):
            file_stat = path.stat()
            path = path.resolve()
        file_fingerprint = Scanner._stat_fingerprint(file_stat)

        detector = SplitArchiveDetector
        patterns = (
            detector.numbered_match,
            detector.DISGUISED_NUMBERED_PATTERN.match,
            detector.PART_RAR_PATTERN.match,
            detector.OLD_RAR_PATTERN.match,
        )
        old_rar = False
        for match_name in patterns:
            if match := match_name(path.name):
                base = match.group("base").casefold()
                old_rar = match.re is detector.OLD_RAR_PATTERN
                break
        else:
            if path.suffix.casefold() != ".rar":
                return file_fingerprint, ()
            # A standalone .rar can become the first volume when .r00 appears.
            match_name = detector.OLD_RAR_PATTERN.match
            old_rar = True
            base = path.stem.casefold()

        siblings = []
        with os.scandir(path.parent) as entries:
            for entry in entries:
                match = match_name(entry.name)
                same_group = (
                    match is not None and match.group("base").casefold() == base
                )
                old_rar_entry = (
                    old_rar
                    and entry.name.casefold() == f"{base}.rar"
                )
                if entry.name == path.name or not (same_group or old_rar_entry):
                    continue
                try:
                    sibling_stat = entry.stat()
                    if not stat.S_ISREG(sibling_stat.st_mode):
                        continue
                    link_target = (
                        os.path.realpath(entry.path, strict=True)
                        if entry.is_symlink()
                        else ""
                    )
                except OSError as error:
                    if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                        continue
                    raise
                siblings.append(
                    (entry.name, link_target, Scanner._stat_fingerprint(sibling_stat))
                )
        return file_fingerprint, tuple(sorted(siblings))

    @classmethod
    def _is_confirmed_archive(cls, archive_info: ArchiveInfo) -> bool:
        """Accept supported formats only at the analyzer's full confidence."""
        header_archive = (
            archive_info.real_format in cls.SUPPORTED_FORMATS
            and archive_info.confidence >= cls.MIN_CONFIDENCE
        )
        embedded_archive = (
            archive_info.is_embedded_archive
            and archive_info.embedded_offset is not None
            and archive_info.embedded_offset > 0
            and archive_info.embedded_container_format in cls.SUPPORTED_FORMATS
        )
        return header_archive or embedded_archive
