"""Versioned, noninteractive archive delivery for external callers."""

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import warnings
from datetime import datetime, timezone
from pathlib import Path

from application.error_classification import classify_outcome


class MachineError(Exception):
    """A failure with a public machine-readable code."""


def failure(code, *, outcome=None, **details):
    outcome = outcome or classify_outcome(code=code)
    return dict(schema_version=1, status="failed", code=code, files=[], **outcome.fields(), **details)


def exception_failure(error):
    if isinstance(error, MachineError):
        outcome = (
            classify_outcome(error=error.__cause__)
            if str(error) == "unsafe_input" and isinstance(error.__cause__, OSError)
            else classify_outcome(code=str(error))
        )
        return failure(str(error), outcome=outcome)
    return failure("gam_error", outcome=classify_outcome(error=error), error_type=type(error).__name__)


def terminal_event(data):
    return {
        "ts": datetime.now(timezone.utc).isoformat(), "event": "finished",
        "stage": "COMPLETED", "percent": 100, "archive": None,
        "message": "Request finished" if data["status"] == "success" else "Request failed",
        **{key: data[key] for key in ("error_class", "retryable", "error_reason_code")},
    }


def write_event(stream, event):
    stream.write(json.dumps(event) + "\n")
    stream.flush()


def digest(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest()


def is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def checked_path(value, code):
    path = Path(value).expanduser()
    if os.name == "nt":
        is_reserved = getattr(os.path, "isreserved", None)
        components = path.parts[1:] if path.anchor else path.parts
        for part in components:
            reserved = is_reserved(part) if is_reserved else Path(part).is_reserved()
            trailing_alias = part not in (".", "..") and part.endswith((" ", "."))
            if reserved or trailing_alias or ":" in part:
                raise MachineError(code)
        if path.drive.startswith(("\\\\?\\", "\\\\.\\")):
            raise MachineError(code)
    try:
        if is_link(path.lstat()):
            raise MachineError(code)
    except FileNotFoundError:
        pass
    return path


def request_paths(args):
    original_source = checked_path(args.input, "unsafe_input")
    original_output = checked_path(args.output, "unsafe_output")
    original_result = checked_path(args.result, "unsafe_result_path") if args.result else None
    source = original_source.resolve(strict=True)
    output = original_output.resolve()
    result = original_result.resolve() if original_result is not None else None
    source_is_directory = source.is_dir()
    for src, out, res in (
        (source, output, result),
        tuple(Path(os.path.abspath(path)) if path is not None else None
              for path in (original_source, original_output, original_result)),
    ):
        if res is not None and (
            res == src or (source_is_directory and res.is_relative_to(src))
            or res.is_relative_to(out) or out.is_relative_to(res)
        ):
            raise MachineError("unsafe_result_path")
        if src.is_relative_to(out) or (source_is_directory and out.is_relative_to(src)):
            raise MachineError("unsafe_output")

    inputs = input_files(source)
    if not inputs:
        raise MachineError("empty_input")
    for path in inputs:
        info = path.lstat()
        if is_link(info) or not stat.S_ISREG(info.st_mode):
            raise MachineError("unsafe_input")
    return source, output, result, inputs


def input_files(source):
    from analyzer.stego_detector import detect_stego_container
    from analyzer.volume_detector import SplitArchiveDetector

    if source.is_dir():
        files = []

        def fail_walk(error):
            raise MachineError("unsafe_input") from error

        for current, directories, names in os.walk(source, onerror=fail_walk):
            for directory in directories:
                if is_link((Path(current) / directory).lstat()):
                    raise MachineError("unsafe_input")
            files.extend(Path(current) / name for name in names)
        return sorted(files)
    match = SplitArchiveDetector.numbered_match(source.name)
    stego = detect_stego_container(source)
    inputs = [source]
    if match is not None or stego is not None:
        for sibling in source.parent.iterdir():
            numbered = SplitArchiveDetector.numbered_match(sibling.name)
            if (sibling != source and numbered and (
                match is None or numbered.group("base").casefold() == match.group("base").casefold()
            )):
                inputs.append(sibling)
    return sorted(inputs)


def write_new_result(path, data):
    """Publish a complete result atomically, with no replacement on either OS."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".gam-")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "nt":
            os.rename(temporary, path)
        else:
            os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)

    if os.name != "nt" and hasattr(os, "O_DIRECTORY"):
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


def delivery_path(value, output):
    path = checked_path(value, "unsafe_output")
    if not path.is_absolute() or path == output or not path.is_relative_to(output):
        raise MachineError("unsafe_output")
    if path != path.resolve(strict=True):
        raise MachineError("unsafe_output")
    for part in path.parents:
        if part == output:
            break
        if is_link(part.lstat()):
            raise MachineError("unsafe_output")
    return path


def manifest_for(files, output):
    manifest = []
    for value in files:
        path = delivery_path(value, output)
        if not path.is_file():
            raise MachineError("unsafe_output")
        manifest.append(dict(path=value, sha256=digest(path), size=path.stat().st_size))
    return manifest


def recover(result, request, output, inputs):
    info = result.lstat()
    if is_link(info) or not stat.S_ISREG(info.st_mode):
        raise MachineError("result_exists_review_required")
    if any(result.samefile(path) for path in inputs):
        raise MachineError("unsafe_result_path")
    try:
        with result.open(encoding="utf-8") as stream:
            saved = json.load(stream)
    except (UnicodeError, ValueError, RecursionError) as error:
        raise MachineError("result_exists_review_required") from error
    if (not isinstance(saved, dict) or saved.get("schema_version") != 1
            or saved.get("request") != request or saved.get("status") != "success"
            or saved.get("code") != "verified_extraction" or saved.get("source_retained") is not True):
        raise MachineError("result_exists_review_required")

    files = saved.get("files")
    manifest = saved.get("manifest")
    if (not isinstance(files, list) or not files or not all(isinstance(path, str) for path in files)
            or not isinstance(manifest, list) or not all(isinstance(item, dict) for item in manifest)
            or files != [item.get("path") for item in manifest] or len({Path(path) for path in files}) != len(files)):
        raise MachineError("output_changed")
    try:
        marker = delivery_path(output / ".gam-owned", output)
        if not marker.is_file() or marker.read_text(encoding="utf-8") != "v1\n":
            raise MachineError("output_changed")
        if manifest != manifest_for(files, output):
            raise MachineError("output_changed")
    except (MachineError, OSError, RuntimeError, ValueError) as error:
        raise MachineError("output_changed") from error
    return {**saved, **classify_outcome(success=True).fields()}


def machine_settings(args, output):
    from application.runtime_paths import default_config_path
    from config.config_loader import ConfigLoader
    from config.settings import Settings
    from extractor.dispatcher import stego_password_candidates

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        config = ConfigLoader(default_config_path()).load()
    seven_zip = os.environ.get("SEVEN_ZIP")
    existing = output.parent
    while not existing.exists():
        existing = existing.parent
    return Settings(
        seven_zip_path=Path(seven_zip) if seven_zip else config.seven_zip_path,
        auto_try_password=config.auto_try_password,
        auto_empty_folder_passwords=(
            config.auto_empty_folder_passwords if args.auto_empty_folder_passwords is None
            else args.auto_empty_folder_passwords
        ),
        stego_passwords=stego_password_candidates([*args.stego_password, *config.stego_passwords]),
        verify_no_wrapped_media=args.verify_no_wrapped_media or config.verify_no_wrapped_media,
        max_recursive_depth=12,
        max_archive_tasks=100,
        max_initial_archive_tasks=100,
        max_total_extracted_size_mb=min(4096, max(64, shutil.disk_usage(existing).free // (2 * 1024**2))),
    )


def copy_inputs(inputs, request, work):
    for path, entry in zip(inputs, request["files"]):
        if shutil.disk_usage(work).free < path.stat().st_size + 64 * 1024**2:
            raise MachineError("insufficient_disk")
        staged = work / entry["name"]
        staged.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, staged)
        if digest(staged) != entry["sha256"]:
            raise MachineError("input_changed")


def execute(source, inputs, request, output, args, settings, members, on_progress, candidates):
    from application.app_service import GameArchiveService
    from history.storage import HistoryStorage
    from scanner.archive_finder import ArchiveFinder, ArchiveScanMode

    class PreserveService(GameArchiveService):
        def _cleanup_successful_run(self, *args, **kwargs):
            return []

    if args.dry_run or members is not None:
        root = source if source.is_dir() else source.parent
        archive = source
        if source.is_dir():
            archives = ArchiveFinder().find(source, scan_mode=ArchiveScanMode.INITIAL_SCAN)
            if len(archives) != 1:
                raise MachineError("single_archive_required")
            archive = archives[0].file_path
        service = GameArchiveService(settings=settings)
        options = dict(
            task_root=root, progress_jsonl_callback=on_progress,
            additional_password_candidates=candidates,
        )
        if args.dry_run:
            capacity = service.dry_run_capacity(
                archive, output, batch_max_bytes=args.batch_max_bytes, **options,
            )
            return dict(schema_version=1, status="success", code="dry_run_capacity",
                        files=[], source_retained=True, capacity=capacity.to_dict(),
                        **classify_outcome(success=True).fields())
        with tempfile.TemporaryDirectory(prefix="gam-source-") as directory:
            snapshot = Path(directory)
            copy_inputs(inputs, request, snapshot)
            result = service.extract_member_subset(
                snapshot / archive.relative_to(root), output, members,
                use_ffprobe=args.verify_ffprobe,
                **{**options, "task_root": snapshot},
            )
        if not result.success:
            return failure("member_extraction_failed", failure_types=[result.status.value],
                           outcome=classify_outcome(code=result.error_reason_code))
        with (output / ".gam-owned").open("x", encoding="utf-8") as marker:
            marker.write("v1\n")
        verification = result.wrapped_media_verification
        files = {str(path) for path in output.rglob("*") if path.is_file()
                 and path != output / ".gam-owned"}
        return verified_delivery(files, [verification] if verification is not None else None)

    try:
        output.mkdir(parents=True, mode=0o700)
    except FileExistsError as error:
        raise MachineError("output_exists_review_required") from error
    (output / ".gam-owned").write_text("v1\n", encoding="utf-8")
    work = output / "input"
    work.mkdir()
    copy_inputs(inputs, request, work)

    service = PreserveService(
        settings=settings, history_storage=HistoryStorage(output / "history.json"),
        log_directory=output / "logs",
    )
    report = service.execute_task(
        work if source.is_dir() else work / source.name,
        process_all_inputs=True,
        content_selection_callback=lambda units: list(range(len(units))),
        progress_jsonl_callback=on_progress,
        additional_password_candidates=candidates,
        use_ffprobe=args.verify_ffprobe,
    )
    if report.failed_count or report.success_count < 1 or report.delivery_status != "DELIVERED":
        codes = sorted({detail.error_type for detail in report.failure_details})
        return failure("extraction_or_delivery_failed", failure_types=codes,
                       outcome=classify_outcome(code=report.error_reason_code))

    files = set()
    for value in report.output_paths:
        root = delivery_path(value, output)
        for path in [root] if root.is_file() else root.rglob("*"):
            path = delivery_path(path, output)
            if path.is_file():
                files.add(str(path))
    return verified_delivery(files, getattr(report, "wrapped_media_verification", None))


def verified_delivery(files, verification):
    if not files:
        raise MachineError("empty_delivery")
    data = dict(schema_version=1, status="success", code="verified_extraction",
                files=sorted(files), source_retained=True, **classify_outcome(success=True).fields())
    if verification is not None:
        data["wrapped_media_verification"] = [report.to_dict() for report in verification]
    return data


def run(args):
    source, output, result, inputs = request_paths(args)
    progress = contextlib.nullcontext(None)
    if args.progress_jsonl == "-":
        progress = contextlib.nullcontext(sys.stderr)
    elif args.progress_jsonl:
        progress_path = checked_path(args.progress_jsonl, "unsafe_progress_path").resolve()
        if (progress_path in (source, result) or progress_path.is_relative_to(output)
                or (source.is_dir() and progress_path.is_relative_to(source))):
            raise MachineError("unsafe_progress_path")
        progress = progress_path.open("x", encoding="utf-8")

    with progress as stream:
        def on_progress(event):
            # Service completion precedes manifest verification and result persistence.
            if event["event"] != "finished":
                write_event(stream, event)

        try:
            data = run_request(
                args, source, output, result, inputs, on_progress if stream is not None else None,
            )
        except (Exception, KeyboardInterrupt) as error:
            data = exception_failure(error)
        if stream is not None and args.progress_jsonl != "-":
            write_event(stream, terminal_event(data))
        return data


def run_request(args, source, output, result, inputs, on_progress):
    from application.app_service import _redact
    from password.session_store import SessionPasswordStore
    from task.models import Task
    from task.task_analyzer import TaskAnalyzer

    result_exists = result is not None and os.path.lexists(result)
    if result_exists and not result.is_file():
        raise MachineError("result_exists_review_required")
    settings = machine_settings(args, output)
    members = None
    if args.members_file:
        selection = Path(args.members_file).read_text(encoding="utf-8-sig")
        members = [line for line in selection.splitlines() if line.strip()]
        if not members:
            raise MachineError("empty_members_file")
        if any(name.replace("\\", "/").rstrip("/").split("/")[0].casefold() == ".gam-owned"
               for name in members):
            raise MachineError("reserved_output_member")

    root = source if source.is_dir() else source.parent
    analyzer = TaskAnalyzer(settings=settings)
    candidates = []
    if settings.auto_empty_folder_passwords:
        candidates = (analyzer.analyze(Task(task_path=source)).password_candidates
                      if source.is_dir() else analyzer.explicit_sibling_passwords(source))
    secrets = {*settings.stego_passwords, *(candidate.password for candidate in candidates)}
    if settings.auto_try_password:
        secrets.update(SessionPasswordStore(defer_load=True).passwords())
    request_paths_to_publish = [str(source), str(output), *(path.relative_to(root).as_posix() for path in inputs)]
    if _redact(request_paths_to_publish, secrets) != request_paths_to_publish:
        raise MachineError("sensitive_request_path")
    request = dict(input=str(source), output=str(output), files=[
        dict(name=path.relative_to(root).as_posix(), sha256=digest(path)) for path in inputs
    ])
    options = {}
    if args.dry_run:
        options["dry_run"] = True
        if args.batch_max_bytes is not None:
            options["batch_max_bytes"] = args.batch_max_bytes
    if members is not None:
        options["members_sha256"] = hashlib.sha256(json.dumps(members).encode()).hexdigest()
    if settings.verify_no_wrapped_media:
        options["verify_no_wrapped_media"] = True
    if args.verify_ffprobe:
        options["verify_ffprobe"] = True
    if args.auto_empty_folder_passwords is not None:
        options["auto_empty_folder_passwords"] = True if args.auto_empty_folder_passwords else False
    if options:
        request["options"] = options
    if result_exists:
        if args.dry_run:
            raise MachineError("result_exists_review_required")
        return recover(result, request, output, inputs)

    try:
        with open(os.devnull, "w") as sink, \
                contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            data = execute(
                source, inputs, request, output, args, settings, members, on_progress, candidates,
            )
        if data["status"] == "success" and not args.dry_run:
            if _redact(data["files"], secrets) != data["files"]:
                raise MachineError("sensitive_delivery_path")
            data["manifest"] = manifest_for(data["files"], output)
    except (Exception, KeyboardInterrupt) as error:
        data = exception_failure(error)
    data["request"] = request
    try:
        if result is not None:
            write_new_result(result, data)
    except FileExistsError as error:
        raise MachineError("result_exists_review_required") from error
    return data


def main(argv=None):
    class MachineArgumentParser(argparse.ArgumentParser):
        def error(self, _message):
            raise MachineError("invalid_request")

    parser = MachineArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--result", help="New result JSON (optional with --dry-run)")
    parser.add_argument("--dry-run", action="store_true", help="List capacity without extracting")
    parser.add_argument("--members-file", help="UTF-8 file with one literal member path per line")
    parser.add_argument("--batch-max-bytes", type=int, help="Byte budget per dry-run batch")
    parser.add_argument("--progress-jsonl", help="Write progress to a new file, or use '-' for stderr")
    parser.add_argument("--verify-no-wrapped-media", action="store_true",
                        help="Inspect the delivered output for archives disguised as media")
    parser.add_argument("--verify-ffprobe", action="store_true",
                        help="Inspect delivered media and probe videos with ffprobe when installed")
    parser.add_argument("--auto-empty-folder-passwords", action=argparse.BooleanOptionalAction,
                        default=None, help="Use empty directory names as password candidates")
    parser.add_argument("--stego-password", action="append", default=[], metavar="PASSWORD",
                        help="Repeatable. GAM_STEGO_PASSWORDS accepts a JSON string array or one password per line.")
    try:
        args = parser.parse_args(argv)
        if (not args.dry_run and not args.result or args.dry_run and args.members_file
                or args.batch_max_bytes is not None and (
                    not args.dry_run or args.batch_max_bytes <= 0
                )):
            parser.error("Invalid argument combination")
    except MachineError as error:
        outcome = classify_outcome(code=str(error))
        print(json.dumps(failure(str(error), outcome=outcome)))
        return outcome.exit_code
    previous_umask = os.umask(0o077) if os.name != "nt" else None
    try:
        data = run(args)
    except (Exception, KeyboardInterrupt) as error:
        data = exception_failure(error)
    finally:
        if previous_umask is not None:
            os.umask(previous_umask)
    if args.progress_jsonl == "-":
        write_event(sys.stderr, terminal_event(data))
    print(json.dumps(data))
    return classify_outcome(
        success=data["status"] == "success", code=data["error_reason_code"],
    ).exit_code


if __name__ == "__main__":
    raise SystemExit(main())
