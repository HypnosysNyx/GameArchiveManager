"""Safely copy successful extraction outputs into one task output directory."""

import errno
import hashlib
import re
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Iterator

from execution.output_paths import OutputPathGenerator
from organizer.final_content_resolver import FinalContentRootResolver
from organizer.delivery_units import DeliveryUnit, DeliveryUnitResolver
from organizer.duplicate_content import (
    DuplicateContentDetector,
    DuplicateContentRecord,
)
from organizer.models import (
    ExtractionOutputSource,
    FinalContentCandidate,
    OrganizedOutputRoot,
)
from security.extraction_safety import ExtractionSafetyChecker
from security.path_resolution import resolve_path


class OutputOrganizer:
    """Create user-facing final outputs without deleting extraction results."""

    OUTPUT_DIRECTORY_NAME = "GameArchive_Output"
    DEFAULT_COPY_RESERVE_BYTES = 64 * 1024 * 1024

    def __init__(
        self,
        resolver: FinalContentRootResolver | None = None,
        duplicate_detector: DuplicateContentDetector | None = None,
        delivery_unit_resolver: DeliveryUnitResolver | None = None,
        *,
        copy_reserve_bytes: int = DEFAULT_COPY_RESERVE_BYTES,
        delivery_directory: Path | None = None,
        verify_file_hashes: bool = True,
        reserved_delivery_names: frozenset[str] = frozenset(),
        flatten_nested_dirs: bool = True,
    ) -> None:
        if copy_reserve_bytes < 0:
            raise ValueError("copy_reserve_bytes must be non-negative")
        self.resolver = resolver or FinalContentRootResolver()
        self.duplicate_detector = duplicate_detector or DuplicateContentDetector()
        self.delivery_unit_resolver = delivery_unit_resolver or DeliveryUnitResolver()
        self.copy_reserve_bytes = copy_reserve_bytes
        self.delivery_directory = delivery_directory
        self.verify_file_hashes = verify_file_hashes
        self.reserved_delivery_names = reserved_delivery_names
        self.flatten_nested_dirs = flatten_nested_dirs
        self.last_duplicate_records: list[DuplicateContentRecord] = []
        self.last_delivery_units: list[DeliveryUnit] = []

    def organize(
        self,
        task_path: str | Path,
        output_paths: list[Path],
    ) -> list[Path]:
        """Compatibility wrapper for callers that only have physical paths."""
        sources = [
            ExtractionOutputSource(physical_output_path=Path(output_path))
            for output_path in output_paths
        ]
        return [
            item.final_output_path
            for item in self.organize_with_details(task_path, sources)
        ]

    def organize_with_details(
        self,
        task_path: str | Path,
        outputs: list[ExtractionOutputSource],
        runtime_owned_paths: list[Path] | None = None,
    ) -> list[OrganizedOutputRoot]:
        """Compatibility API returning only organized roots."""
        organized, _ = self.resolve_and_organize(
            task_path, outputs, runtime_owned_paths
        )
        return organized

    def resolve_and_organize(
        self,
        task_path: str | Path,
        outputs: list[ExtractionOutputSource],
        runtime_owned_paths: list[Path] | None = None,
        selection_callback=None,
    ) -> tuple[list[OrganizedOutputRoot], list[FinalContentCandidate]]:
        """Resolve all candidates, copy selections, and verify each copy."""
        task_root = resolve_path(Path(task_path).expanduser())
        delivery_parent = self.delivery_directory or (
            task_root.parent if task_root.is_file() else task_root
        )
        owned_set = {
            resolve_path(Path(path).expanduser())
            for path in (runtime_owned_paths or [])
        }
        if self.flatten_nested_dirs:
            candidates = self.resolver.resolve(outputs, runtime_owned_paths)
        else:
            candidates = self.resolver.resolve(
                outputs, runtime_owned_paths, flatten_nested_dirs=False,
            )
        candidates, self.last_delivery_units = self.delivery_unit_resolver.resolve(
            candidates
        )
        if selection_callback is not None:
            selectable = [
                item
                for item in self.last_delivery_units
                if item.selection_status == "NEEDS_USER_SELECTION"
            ]
            if selectable:
                selected_indexes = {
                    index
                    for index in selection_callback(selectable)
                    if 0 <= index < len(selectable)
                }
                for index, unit in enumerate(selectable):
                    selected = index in selected_indexes
                    unit.selection_status = (
                        "SELECTED" if selected else "SUPPRESSED"
                    )
                    unit.selection_reason = (
                        "USER_SELECTED_DELIVERY_UNIT"
                        if selected
                        else "USER_REJECTED_DELIVERY_UNIT"
                    )
                    for candidate in candidates:
                        if candidate.content_root == unit.terminal_content_root:
                            candidate.is_final_content = selected
                            candidate.selection_status = unit.selection_status
                            candidate.selection_reason = unit.selection_reason
                            break
        self.delivery_unit_resolver.include_ancestor_content(
            candidates, self.last_delivery_units, owned_set
        )
        # Size matches alone cannot justify discarding a result.
        self.last_duplicate_records = (
            self.duplicate_detector.detect(candidates) if self.verify_file_hashes else []
        )
        selected = [item for item in candidates if item.is_final_content]
        if not selected:
            return [], candidates

        delivery_parent.mkdir(parents=True, exist_ok=True)
        occupied = {path.name.casefold() for path in delivery_parent.iterdir()}
        occupied.update(self.reserved_delivery_names)
        basenames = [self._destination_name(candidate) for candidate in selected]
        delivery_plan = []
        for index, candidate in enumerate(selected):
            source = candidate.content_root
            if not source.exists():
                raise FileNotFoundError(
                    f"Final content root does not exist: {source}"
                )

            base_name = basenames[index]
            if self.delivery_directory is not None:
                compact = self._compact_root(candidate, owned_set=owned_set)
                reserved = occupied | {
                    name.casefold() for other, name in enumerate(basenames) if other != index
                }
                if compact != source and compact.name.casefold() not in reserved:
                    candidate = replace(candidate, content_root=compact)
                    source, base_name = compact, compact.name
            resolved_source = resolve_path(source)
            is_runtime_owned = (
                resolved_source in owned_set
                or any(parent in owned_set for parent in resolved_source.parents)
            )
            # Only treat an output as already in place when it sits directly
            # under the task root with its clean final name and is NOT run-owned temp.
            already_in_place = (
                resolved_source.parent == delivery_parent
                and resolved_source.name == base_name
                and not is_runtime_owned
                and not candidate.excluded_owned_outputs
            )
            destination = delivery_parent / base_name
            if not already_in_place and self.delivery_directory is not None:
                suffix = 2
                while destination.name.casefold() in occupied:
                    destination = delivery_parent / f"{base_name}_{suffix}"
                    suffix += 1
                occupied.add(destination.name.casefold())
            delivery_plan.append((selected[index], candidate, destination, already_in_place))

        copies = [candidate for _, candidate, _, in_place in delivery_plan if not in_place]
        if len(copies) > 1:
            copy_bytes = sum(
                self._copy_size(
                    candidate.content_root,
                    {resolve_path(path) for path in candidate.excluded_owned_outputs},
                )
                for candidate in copies
            )
            self._check_copy_space(delivery_parent, copy_bytes)

        organized: list[OrganizedOutputRoot] = []
        for original, candidate, destination, already_in_place in delivery_plan:
            if already_in_place:
                destination = candidate.content_root
            else:
                if self.delivery_directory is None:
                    destination = self._available_destination(delivery_parent, destination.name)
                self._copy_candidate(candidate, destination)
                self._verify_copy(candidate, destination)
            original.final_output_path = destination
            organized.append(
                OrganizedOutputRoot(
                    archive_path=candidate.source_archive,
                    physical_pipeline_output_path=candidate.physical_root,
                    logical_output_root=candidate.logical_root,
                    final_content_root=candidate.content_root,
                    final_output_path=destination,
                    selection_reason=candidate.selection_reason,
                )
            )

        return organized, candidates

    def _compact_root(
        self, candidate: FinalContentCandidate, *, owned_set: set[Path] | None = None,
    ) -> Path:
        """Select payload under a sole archive wrapper or repeated directory name."""
        root = candidate.content_root
        stem = self.resolver._archive_stem(candidate.source_archive).casefold()
        archive_wrapper = root == candidate.physical_root or root.name.casefold() == stem
        if not self.flatten_nested_dirs:
            if root != candidate.physical_root or not owned_set:
                return root
            if resolve_path(root) not in owned_set:
                return root
        excluded = set(candidate.excluded_owned_outputs)
        while root.is_dir():
            children = list(root.iterdir())
            if len(children) != 1:
                break
            child = children[0]
            if (child in excluded or ExtractionSafetyChecker._is_link_or_reparse_point(child)
                    or not child.is_dir()
                    or not (archive_wrapper or child.name.casefold() == root.name.casefold())):
                break
            root = child
            if not self.flatten_nested_dirs:
                return root
            archive_wrapper = root.name.casefold() == stem
        return root

    def _destination_name(self, candidate: FinalContentCandidate) -> str:
        if candidate.content_root != candidate.physical_root:
            return candidate.content_root.name or "output"

        name = self.resolver._archive_stem(candidate.source_archive) or (
            candidate.content_root.name
            if candidate.content_root.is_dir()
            else candidate.content_root.stem
        )
        name = re.sub(
            r"_password_attempt_\d+$", "", name, flags=re.IGNORECASE
        )
        name = re.sub(
            r"_(?:embedded_)?extracted$", "", name, flags=re.IGNORECASE
        )
        return name or "output"

    def _copy_candidate(
        self, candidate: FinalContentCandidate, destination: Path
    ) -> None:
        source = candidate.content_root
        excluded = {resolve_path(path) for path in candidate.excluded_owned_outputs}
        self._check_copy_space(destination.parent, self._copy_size(source, excluded))

        if source.is_dir():
            def ignore(directory: str, names: list[str]) -> list[str]:
                current = Path(directory)
                return [
                    name
                    for name in names
                    if resolve_path(current / name) in excluded
                ]

            shutil.copytree(source, destination, ignore=ignore)
        else:
            destination.mkdir(parents=False, exist_ok=False)
            shutil.copy2(source, destination / source.name)

    @classmethod
    def _copy_size(cls, source: Path, excluded: set[Path]) -> int:
        return sum(path.stat().st_size for path in cls._iter_files(source, excluded))

    def _check_copy_space(self, destination_parent: Path, copy_bytes: int) -> None:
        required_bytes = copy_bytes + self.copy_reserve_bytes
        free_bytes = shutil.disk_usage(destination_parent).free
        if free_bytes < required_bytes:
            raise OSError(
                errno.ENOSPC,
                f"磁盘空间不足：可用 {free_bytes} 字节，"
                f"需要 {required_bytes} 字节（含预留 {self.copy_reserve_bytes} 字节）",
                destination_parent,
            )

    def _verify_copy(
        self, candidate: FinalContentCandidate, destination: Path
    ) -> None:
        source_manifest = self._manifest(
            candidate.content_root,
            set(candidate.excluded_owned_outputs),
        )
        destination_manifest = self._manifest(destination, set())
        if source_manifest != destination_manifest:
            raise OSError("Final output verification failed")

    def _manifest(
        self, root: Path, excluded: set[Path]
    ) -> dict[str, tuple[int, str] | int]:
        excluded = {resolve_path(path) for path in excluded}
        fingerprint = self._file_fingerprint if self.verify_file_hashes else self._file_size
        if root.is_file():
            return {root.name: fingerprint(root)}
        return {
            path.relative_to(root).as_posix(): fingerprint(path)
            for path in OutputOrganizer._iter_files(root, excluded)
        }

    @staticmethod
    def _file_size(path: Path) -> int:
        return path.stat().st_size

    @staticmethod
    def _iter_files(root: Path, excluded: set[Path]) -> Iterator[Path]:
        if root.is_file():
            yield root
            return
        stack = [root]
        while stack:
            current = stack.pop()
            for child in current.iterdir():
                resolved = resolve_path(child)
                if resolved in excluded:
                    continue
                if child.is_dir():
                    stack.append(child)
                elif child.is_file():
                    yield child

    @staticmethod
    def _file_fingerprint(path: Path) -> tuple[int, str]:
        size = path.stat().st_size
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
        return size, digest.hexdigest()

    @staticmethod
    def _available_destination(final_root: Path, base_name: str) -> Path:
        """Return a non-existing directory name without overwriting old outputs."""
        return OutputPathGenerator.next_available(final_root / base_name)
