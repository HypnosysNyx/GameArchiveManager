"""Discover split archives and stage numbered volumes for external extractors."""

import os
import re
import shutil
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath

from analyzer.stego_detector import PNG_SIGNATURE, detect_stego_container
from cleanup.staging import link_input, remove_owned_tree


@dataclass
class VolumeSet:
    entry_path: Path
    archive_format: str
    group_id: str
    volume_files: list[Path] = field(default_factory=list)
    missing_files: list[Path] = field(default_factory=list)
    normalized_base: str = ""
    duplicate_indices: dict[int, list[Path]] = field(default_factory=dict)


class VolumeConflictError(ValueError):
    """Several files claim the same index in a numbered volume set."""

    def __init__(self, volume_set: VolumeSet) -> None:
        self.volume_set = volume_set
        indices = ", ".join(f"{index:03d}" for index in sorted(volume_set.duplicate_indices))
        super().__init__(f"Ambiguous split volume indices: {indices}")


class SplitArchiveDetector:
    """Describe volume sets, using a task root for cross-directory numbered sets."""

    NUMBERED_PATTERN = re.compile(
        r"^(?P<base>.+\.(?P<format>7z|zip|rar))\.(?P<index>\d{3})$",
        re.IGNORECASE,
    )
    POST_INDEX_PATTERN = re.compile(
        r"^(?P<base>.+\.(?P<format>7z|zip|rar))\.(?P<index>001)\.[^./\\]+$",
        re.IGNORECASE,
    )
    DISGUISED_NUMBERED_PATTERN = re.compile(
        r"^(?P<base>.+\.(?P<ext>mp4|mkv|avi|mov|webm|ts|flv|jpg|jpeg|png|gif|webp|bmp|bin|dat))\.(?P<index>\d{3})$",
        re.IGNORECASE,
    )
    VOLUME_HEADER_SIGNATURES = {
        "ZIP": (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"),
        "RAR": (b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00"),
        "7Z": (b"7z\xbc\xaf\x27\x1c",),
    }
    PART_RAR_PATTERN = re.compile(
        r"^(?P<base>.+)\.part(?P<index>\d+)\.rar$",
        re.IGNORECASE,
    )
    OLD_RAR_PATTERN = re.compile(
        r"^(?P<base>.+)\.r(?P<index>\d{2})$",
        re.IGNORECASE,
    )

    def detect(
        self, file_path: str | Path, *, task_root: str | Path | None = None
    ) -> VolumeSet | None:
        path = Path(file_path).expanduser().resolve()
        name = path.name

        numbered = self.numbered_match(name)
        if numbered and int(numbered.group("index")) > 0:
            if task_root is None:
                files = self._siblings(path)
                root = None
            else:
                root = Path(task_root).expanduser().resolve()
                if root not in path.parents:
                    raise ValueError("Split volume must be within the task root")
                files = self._walk_files(root)
            groups = self.index_numbered(files, task_root=root)
            volume_set = groups.get(path)
            if volume_set is not None:
                return volume_set
            if self.NUMBERED_PATTERN.fullmatch(name):
                # Analysis can start at the expected path of a missing .001.
                base = numbered.group("base").casefold()
                for group in groups.values():
                    if group.normalized_base.casefold() == base:
                        return group
                return self._numbered_set(numbered, {}, path.parent)
            return None

        disguised = self.DISGUISED_NUMBERED_PATTERN.match(name)
        if disguised:
            return self._disguised_numbered_set(path, disguised)

        part_rar = self.PART_RAR_PATTERN.match(name)
        if part_rar:
            return self._part_rar_set(path, part_rar)

        old_rar = self.OLD_RAR_PATTERN.match(name)
        if old_rar:
            return self._old_rar_set(path, old_rar.group("base"))

        if path.suffix.casefold() == ".rar":
            base = path.name[:-4]
            if any(
                self.OLD_RAR_PATTERN.match(candidate.name)
                and self.OLD_RAR_PATTERN.match(candidate.name).group("base").casefold()
                == base.casefold()
                for candidate in self._siblings(path)
            ):
                return self._old_rar_set(path, base)
        return None

    @classmethod
    def numbered_match(cls, name: str) -> re.Match | None:
        return cls.NUMBERED_PATTERN.fullmatch(name) or cls.POST_INDEX_PATTERN.fullmatch(name)

    def index_numbered(
        self,
        files: Iterable[Path],
        *,
        task_root: Path | None = None,
        restored_first: Path | None = None,
    ) -> dict[Path, VolumeSet]:
        """Index only the visible numbered files in the caller's scan scope."""
        grouped: dict[str, dict[int, list[tuple[Path, Path]]]] = {}
        seen = set()
        for path in files:
            match = self.numbered_match(path.name)
            if match is None or path in seen:
                continue
            seen.add(path)
            index = int(match.group("index"))
            if index < 1:
                continue
            try:
                source = path.resolve(strict=True)
                if not source.is_file():
                    continue
            except (OSError, RuntimeError):
                continue
            if task_root is not None and task_root not in source.parents and path != restored_first:
                continue
            if self.POST_INDEX_PATTERN.fullmatch(path.name):
                expected = match.group("format").upper()
                if self._probe_header_format(source) not in (expected, "STEGO"):
                    continue
            indexed = grouped.setdefault(match.group("base").casefold(), {})
            indexed.setdefault(index, []).append((path, source))

        result = {}
        for indexed in grouped.values():
            sample = indexed[min(indexed)][0][0]
            match = self.numbered_match(sample.name)
            assert match is not None
            volume_set = self._numbered_set(match, indexed, sample.parent)
            for claims in indexed.values():
                for path, _ in claims:
                    result[path] = volume_set
        return result

    def detect_restored(self, restored_first: str | Path, task_root: str | Path) -> VolumeSet:
        """Use a verified, restored .001 to locate its followers under task_root."""
        path = Path(restored_first).expanduser().resolve()
        match = self.NUMBERED_PATTERN.fullmatch(path.name)
        if (
            match is None or match.group("index") != "001"
            or self._probe_header_format(path, allow_png=False) != match.group("format").upper()
        ):
            raise ValueError("Expected a restored numbered first archive volume")
        root = Path(task_root).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise NotADirectoryError(root)
        base = match.group("base").casefold()
        matching = (
            candidate for candidate in self._walk_files(root)
            if (numbered := self.numbered_match(candidate.name)) is not None
            and numbered.group("base").casefold() == base
        )
        return self.index_numbered(
            [path, *matching], task_root=root, restored_first=path
        )[path]

    @staticmethod
    def _walk_files(root: Path) -> Iterable[Path]:
        for current, directories, files in os.walk(root):
            directory = Path(current)
            directories.sort()
            for name in sorted(files):
                yield directory / name

    def _disguised_numbered_set(self, path: Path, match: re.Match) -> VolumeSet | None:
        """Recognize disguised numbered split volumes (e.g., .mp4.001) only when
        volume 001 begins with a verified archive header signature."""
        base = match.group("base")
        indexed: dict[int, Path] = {}
        for candidate in self._siblings(path):
            candidate_match = self.DISGUISED_NUMBERED_PATTERN.match(candidate.name)
            if (
                candidate_match
                and candidate_match.group("base").casefold() == base.casefold()
            ):
                indexed[int(candidate_match.group("index"))] = candidate.resolve()

        first_volume = indexed.get(1)
        if first_volume is None or not first_volume.is_file():
            return None
        detected_format = self._probe_header_format(first_volume)
        if detected_format is None:
            return None

        missing = self._numbered_gaps(
            indexed,
            lambda index: (path.parent / f"{base}.{index:03d}").resolve(),
            first_index=1,
        )
        if max(indexed, default=0) == 1:
            missing.append((path.parent / f"{base}.002").resolve())
        return VolumeSet(
            entry_path=first_volume,
            archive_format=detected_format,
            group_id=str(first_volume).casefold(),
            volume_files=[indexed[index] for index in sorted(indexed)],
            missing_files=missing,
        )

    @classmethod
    def _probe_header_format(cls, file_path: Path, *, allow_png: bool = True) -> str | None:
        try:
            with file_path.open("rb") as source:
                header = source.read(8)
        except OSError:
            return None
        for fmt, signatures in cls.VOLUME_HEADER_SIGNATURES.items():
            if any(header.startswith(sig) for sig in signatures):
                return fmt
        if allow_png and header == PNG_SIGNATURE:
            detection = detect_stego_container(file_path)
            if detection is not None:
                return "STEGO" if detection.encrypted else detection.archive_format
        return None

    def _numbered_set(
        self,
        match: re.Match,
        indexed: dict[int, list[tuple[Path, Path]]],
        directory: Path,
    ) -> VolumeSet:
        base = match.group("base")
        archive_format = match.group("format").upper()
        first = indexed.get(1)
        entry_path = first[0][1] if first else directory / f"{base}.001"
        missing = self._numbered_gaps(
            indexed,
            lambda index: directory / f"{base}.{index:03d}",
            first_index=1,
        )
        # A .001 name explicitly declares a split set. Require at least the
        # next volume so a lone first part never reaches an Extractor.
        if max(indexed, default=0) == 1:
            missing.append(directory / f"{base}.002")
        return VolumeSet(
            entry_path=entry_path,
            archive_format=archive_format,
            group_id=str(entry_path).casefold(),
            volume_files=[source for index in sorted(indexed) for _, source in indexed[index]],
            missing_files=missing,
            normalized_base=base,
            duplicate_indices={
                index: [path for path, _ in claims]
                for index, claims in indexed.items() if len(claims) > 1
            },
        )

    def _part_rar_set(self, path: Path, match: re.Match) -> VolumeSet:
        base = match.group("base")
        indexed: dict[int, Path] = {}
        widths: list[int] = []
        for candidate in self._siblings(path):
            candidate_match = self.PART_RAR_PATTERN.match(candidate.name)
            if (
                candidate_match
                and candidate_match.group("base").casefold() == base.casefold()
            ):
                index_text = candidate_match.group("index")
                indexed[int(index_text)] = candidate.resolve()
                widths.append(len(index_text))

        width = max(widths or [len(match.group("index"))])
        name_for = lambda index: (
            path.parent / f"{base}.part{index:0{width}d}.rar"
        ).resolve()
        entry_path = indexed.get(1, name_for(1))
        missing = self._numbered_gaps(indexed, name_for, first_index=1)
        # A .part1 / .part01 name explicitly declares a split set. Require at
        # least the next volume so a lone first part never reaches an Extractor.
        if max(indexed, default=0) == 1:
            next_part = name_for(2)
            if next_part not in missing:
                missing.append(next_part)
        return VolumeSet(
            entry_path=entry_path,
            archive_format="RAR",
            group_id=str(entry_path).casefold(),
            volume_files=[indexed[index] for index in sorted(indexed)],
            missing_files=missing,
        )

    def _old_rar_set(self, path: Path, base: str) -> VolumeSet:
        indexed: dict[int, Path] = {}
        first_path = (path.parent / f"{base}.rar").resolve()
        if first_path.is_file():
            indexed[0] = first_path
        for candidate in self._siblings(path):
            candidate_match = self.OLD_RAR_PATTERN.match(candidate.name)
            if (
                candidate_match
                and candidate_match.group("base").casefold() == base.casefold()
            ):
                indexed[int(candidate_match.group("index")) + 1] = candidate.resolve()

        def name_for(index: int) -> Path:
            if index == 0:
                return first_path
            return (path.parent / f"{base}.r{index - 1:02d}").resolve()

        missing = self._numbered_gaps(indexed, name_for, first_index=0)
        return VolumeSet(
            entry_path=first_path,
            archive_format="RAR",
            group_id=str(first_path).casefold(),
            volume_files=[indexed[index] for index in sorted(indexed)],
            missing_files=missing,
        )

    @staticmethod
    def _numbered_gaps(indexed, name_for, first_index: int) -> list[Path]:
        if not indexed:
            return [name_for(first_index)]
        return [
            name_for(index)
            for index in range(first_index, max(indexed) + 1)
            if index not in indexed
        ]

    @staticmethod
    def _siblings(path: Path) -> list[Path]:
        try:
            return [item for item in path.parent.iterdir() if item.is_file()]
        except OSError:
            return []


class VolumeStagingArea:
    """Own the temporary directory used to assemble a numbered archive."""

    def __init__(self, parent: str | Path | None = None) -> None:
        directory = Path(parent).expanduser().resolve() if parent is not None else None
        self.path = Path(tempfile.mkdtemp(prefix="gam-volumes-", dir=directory)).resolve()
        self._closed = False

    def __enter__(self) -> "VolumeStagingArea":
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.cleanup()

    def stage(self, volume_set: VolumeSet, *, restored_first: str | Path | None = None,
              resolve_entry: bool = False) -> Path:
        """Place complete .001–.00N beside one another and return the .001 path."""
        if self._closed:
            raise RuntimeError("Volume staging area is closed")
        if volume_set.duplicate_indices:
            raise VolumeConflictError(volume_set)
        if volume_set.missing_files or len(volume_set.volume_files) < 2:
            raise ValueError("Cannot stage an incomplete split archive")
        base = volume_set.normalized_base
        if (
            PureWindowsPath(base).name != base or Path(base).name != base
            or not SplitArchiveDetector.NUMBERED_PATTERN.fullmatch(f"{base}.001")
        ):
            raise ValueError("Expected a numbered archive basename for staging")

        first_name = f"{base}.001"
        sources = volume_set.volume_files.copy()
        if restored_first is not None:
            original = Path(restored_first).expanduser()
            if original.name.casefold() != first_name.casefold():
                raise ValueError("Restored filename does not match the split volume set")
            sources[0] = original.resolve(strict=True)
        if SplitArchiveDetector._probe_header_format(sources[0], allow_png=False) != volume_set.archive_format:
            raise ValueError("A first volume with the expected raw archive header is required")

        created = []
        try:
            for index, source in enumerate(sources, start=1):
                target = self.path / f"{base}.{index:03d}"
                source = source.resolve(strict=True)
                if not source.is_file():
                    raise ValueError("Split volume source must be a regular file")
                if source == target:
                    # Restoration may already have placed the first volume here.
                    continue
                # An analyzer that resolves the entry needs a hard link or
                # copy for that file so it keeps the normalized siblings.
                if index != 1 or not resolve_entry:
                    try:
                        os.symlink(source, target)
                    except (OSError, NotImplementedError):
                        pass
                    else:
                        created.append(target)
                        continue
                attributes = getattr(source.stat(), "st_file_attributes", 0)
                if not link_input(source, target, attributes):
                    with source.open("rb") as src, target.open("xb") as dst:
                        created.append(target)
                        shutil.copyfileobj(src, dst)
                else:
                    created.append(target)
        except BaseException:
            for target in created:
                target.unlink(missing_ok=True)
            raise
        return self.path / first_name

    def cleanup(self) -> None:
        if not self._closed:
            remove_owned_tree(self.path)
            self._closed = True
