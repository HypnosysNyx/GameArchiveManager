"""Validate the exact carved start using installed 7-Zip and full extraction."""

import re
import stat

from application.error_classification import classify_7zip_failure, classify_outcome
from cleanup.runtime_tracker import register_created_directory
from extractor.embedded_work import EmbeddedIncomplete
from extractor.extractor_models import ExtractionResult, ExtractionStageDiagnostic, ExtractionStatus
from extractor.seven_zip import SevenZipExtractor
from security.archive_content_inspector import ArchiveContentInspector, _parse_capacity_listing
from tools.models import ToolName


class EmbeddedValidator:
    # Only these fixed codes may cross the tool-output diagnostic boundary.
    VALIDATION_STAGES = frozenset({"LISTING", "DATA_EXTRACTION"})
    FAILURE_CODES = frozenset({
        "TOOL_NONZERO", "ARCHIVE_START_REJECTED", "UNSAFE_CONTENT",
        "OUTPUT_MANIFEST_MISMATCH",
    })

    def __init__(self, coordinator, work):
        self.coordinator = coordinator
        self.work = work

    def __call__(self, plan, password=None):
        manager = self.coordinator.content_inspector.tool_manager
        if manager is None:
            raise EmbeddedIncomplete("TOOL_UNAVAILABLE")
        tool = manager.get_tool_status(ToolName.SEVEN_ZIP)
        if not tool.available or not tool.verified or tool.path is None:
            raise EmbeddedIncomplete("TOOL_UNAVAILABLE")
        # s0 disables archive-start searching. Forcing the parser also prevents
        # a RAR decoy from being accepted as a different later container.
        parser = plan.detected_format.lower()
        if parser == "rar":
            with plan.archive_path.open("rb") as source:
                if source.read(8) == b"Rar!\x1a\x07\x01\x00":
                    parser = "rar5"
        options = [f"-t{parser}:s0", "-sccUTF-8"]
        code, text = self.work.run([str(tool.path), "l", "-slt", *options,
                                    str(plan.archive_path)], plan.archive_path.parent, password)
        if code:
            return self._failure(text, password, "LISTING", exit_code=code)
        text = text.replace("\r\r\n", "\n").replace("\r\n", "\n")
        archive_header, separator, entries = text.partition("----------")
        if not separator or any(line.strip().startswith("Offset = ") and
                                line.strip() != "Offset = 0"
                                for line in archive_header.splitlines()):
            return self._failure("archive start rejected", password, "LISTING", "ARCHIVE_START_REJECTED")
        physical = re.search(r"(?m)^Physical Size = (\d+)\s*$", archive_header)
        if physical is None or not 0 < int(physical[1]) <= plan.archive_path.stat().st_size:
            raise EmbeddedIncomplete("ARCHIVE_RANGE_UNCONFIRMED")
        # Restrict the full data pass to the tool-confirmed range at offset 0.
        # Only the task-owned carve is truncated, never the original host.
        with plan.archive_path.open("r+b") as carved:
            carved.truncate(int(physical[1]))
        entries = re.sub(r"(?m)^Warnings: \d+\s*$", "", entries)
        listed_files = [
            (member.path.replace("\\", "/").rstrip("/"), member.size_bytes)
            for member in _parse_capacity_listing(text) if not member.is_dir
        ]
        expected_files = dict(listed_files)
        if len(expected_files) != len(listed_files):
            return self._failure("ambiguous archive files", password, "LISTING",
                                 "OUTPUT_MANIFEST_MISMATCH")
        inspector = ArchiveContentInspector()
        content = inspector._parse_seven_zip_listing(entries.lstrip("\r\n"))
        info = self.coordinator.analyzer.analyze(plan.archive_path)
        safety = self.coordinator.strategy.safety_checker.check(info, content)
        if not safety.safe:
            return self._failure("unsafe archive content", password, "LISTING", "UNSAFE_CONTENT")
        self.work.check(plan.archive_path.parent, content.estimated_size)
        plan.output_path.mkdir(exist_ok=False)
        register_created_directory(plan.output_path)

        def monitor():
            safety = self.coordinator.extraction_safety_checker.check(plan.output_path)
            if not safety.safe:
                raise EmbeddedIncomplete("OUTPUT_QUOTA_REACHED")

        code, text = self.work.run([str(tool.path), "x", *options,
            str(plan.archive_path), f"-o{plan.output_path}", "-aos", "-y", "-sns-"],
            plan.archive_path.parent, password, monitor)
        if code:
            return self._failure(text, password, "DATA_EXTRACTION", exit_code=code)
        monitor()
        actual_files = {}
        for path in plan.output_path.rglob("*"):
            self.work.check()
            metadata = path.lstat()
            if stat.S_ISDIR(metadata.st_mode):
                continue
            if not stat.S_ISREG(metadata.st_mode):
                return self._failure("extracted entry is not a regular file", password,
                                     "DATA_EXTRACTION", "OUTPUT_MANIFEST_MISMATCH")
            actual_files[path.relative_to(plan.output_path).as_posix()] = metadata.st_size
        if actual_files != expected_files:
            return self._failure("extracted files differ from listing", password,
                                 "DATA_EXTRACTION", "OUTPUT_MANIFEST_MISMATCH")
        # x exit 0 verifies data/CRC; the manifest rejects unlisted files.
        return ExtractionResult(True, "embedded data validation succeeded",
            plan.output_path, tool_used=ToolName.SEVEN_ZIP, status=ExtractionStatus.SUCCESS,
            stage_diagnostics=[ExtractionStageDiagnostic("DATA_EXTRACTION",
                tool=ToolName.SEVEN_ZIP, status=ExtractionStatus.SUCCESS,
                normalized_reason="SUCCESS")])

    @staticmethod
    def _failure(text, password, stage, code="TOOL_NONZERO", exit_code=None):
        status = SevenZipExtractor._classify_error(text)
        if password is None and status is ExtractionStatus.WRONG_PASSWORD:
            status = ExtractionStatus.PASSWORD_REQUIRED
        reason_code = code if status is ExtractionStatus.FAILED else status.value
        if code == "OUTPUT_MANIFEST_MISMATCH":
            reason_code = "corrupt_archive"
        outcome = (
            classify_7zip_failure(exit_code, text, code=reason_code) if exit_code is not None
            else classify_outcome(code=reason_code, message=text)
        )
        return ExtractionResult(False, "embedded validation rejected candidate",
            tool_used=ToolName.SEVEN_ZIP, status=status,
            error_reason_code=outcome.reason_code,
            stage_diagnostics=[ExtractionStageDiagnostic(stage,
                tool=ToolName.SEVEN_ZIP, status=status,
                error_type=code, normalized_reason=status.value)])
