"""Versioned, noninteractive archive delivery for external callers."""

import argparse
import contextlib
import ctypes
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import warnings
from dataclasses import replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

from application.error_classification import classify_outcome
from cleanup.staging import link_input, remove_owned_tree
from password.models import PasswordCandidate, PasswordSource
from password.statistics import PasswordStats, active_password_stats, register_candidates
from security.path_resolution import resolve_path


class MachineError(Exception):
    """A failure with a public machine-readable code."""


class SensitiveResult(MachineError):
    """A candidate appears in a result that must stay private."""


def require_secret_free(data, secrets):
    patterns = [
        re.escape(secret) if len(secret) >= 4 else rf"(?<!\w){re.escape(secret)}(?!\w)"
        for secret in sorted(secrets, key=len, reverse=True) if secret
    ]
    if not patterns:
        return
    matcher = re.compile("|".join(patterns))
    envelope_tokens = {"status", "code", "error_class", "error_reason_code", "error_type"}

    def contains_secret(item, *, envelope=False):
        if isinstance(item, os.PathLike):
            item = os.fspath(item)
        if isinstance(item, str):
            return matcher.search(item) is not None
        if isinstance(item, dict):
            for key, value in item.items():
                if isinstance(value, str):
                    if envelope and key in envelope_tokens and value.isidentifier():
                        continue
                    if key in {"sha256", "members_sha256"} and re.fullmatch(r"[0-9a-fA-F]{64}", value):
                        continue
                # Numeric and boolean metadata (including stats and options)
                # do not match; dynamic strings under those objects still do.
                if contains_secret(value):
                    return True
            return False
        if isinstance(item, (list, tuple)):
            return any(contains_secret(value) for value in item)
        return False

    if contains_secret(data, envelope=True):
        raise SensitiveResult("sensitive_result")


def failure(code, *, outcome=None, **details):
    outcome = outcome or classify_outcome(code=code)
    return dict(schema_version=1, status="failed", code=code, files=[], file_count=0, total_bytes=0,
                **outcome.fields(), **details)


def exception_failure(error):
    if isinstance(error, MachineError):
        outcome = (
            classify_outcome(error=error.__cause__)
            if str(error) == "unsafe_input" and isinstance(error.__cause__, OSError)
            else classify_outcome(code=str(error))
        )
        return failure(str(error), outcome=outcome)
    return failure("gam_error", outcome=classify_outcome(error=error), error_type=type(error).__name__)


def terminal_event(data, last_percent=0):
    completed = data["status"] == "success"
    return {
        "ts": datetime.now(timezone.utc).isoformat(), "event": "finished",
        "stage": "COMPLETED" if completed else "FAILED",
        "percent": 100 if completed else last_percent, "archive": None,
        "status": "completed" if completed else "failed",
        "message": "Request finished" if completed else "Request failed",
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
    """Publish a complete result atomically without replacing a concurrent writer."""
    write_result(path, data, previous=None)


def sidecar_stat(path, code):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if is_link(info) or not stat.S_ISREG(info.st_mode):
        raise MachineError(code)
    return info


def protect_sidecar(path, protected, code):
    info = sidecar_stat(path, code)
    for other in protected:
        if path == other or (info is not None and other.exists() and path.samefile(other)):
            raise MachineError(code)
    return info


def check_sidecar_identity(path, previous):
    if previous is None:
        if os.path.lexists(path):
            raise FileExistsError(path)
        return
    current = sidecar_stat(path, "output_conflict")
    if (current is None or not os.path.samestat(previous, current)
            or previous.st_mtime_ns != current.st_mtime_ns or previous.st_size != current.st_size):
        raise MachineError("output_conflict")


def publish_sidecar(temporary, path, previous):
    if previous is not None:
        check_sidecar_identity(path, previous)
        os.replace(temporary, path)
    elif os.name == "nt":
        os.rename(temporary, path)
    else:
        os.link(temporary, path)


def write_result(path, data, previous, *, before_publish=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".gam-")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        if before_publish is not None:
            check_sidecar_identity(path, previous)
            before_publish()
        publish_sidecar(temporary, path, previous)
    finally:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)

    # Once the result is visible, a directory sync failure cannot reverse it.
    if os.name != "nt" and hasattr(os, "O_DIRECTORY"):
        with contextlib.suppress(OSError):
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)


@contextlib.contextmanager
def progress_stream(path, previous):
    # Install a fresh file instead of truncating an inode which could be
    # shared by another name. Reopen after the rename for Windows sharing.
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".gam-progress-")
    temporary = Path(name)
    try:
        info = os.fstat(fd)
        os.close(fd)
        publish_sidecar(temporary, path, previous)
    finally:
        temporary.unlink(missing_ok=True)
    stream = path.open("r+", encoding="utf-8")
    try:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise MachineError("unsafe_progress_path")
        yield stream
    finally:
        with contextlib.suppress(OSError):
            stream.close()


def delivery_path(value, output):
    path = checked_path(value, "unsafe_output")
    if not path.is_absolute() or path == output or not path.is_relative_to(output):
        raise MachineError("unsafe_output")
    if path != resolve_path(path, strict=True):
        raise MachineError("unsafe_output")
    for part in path.parents:
        if part == output:
            break
        if is_link(part.lstat()):
            raise MachineError("unsafe_output")
    return path


def manifest_for(files, output, *, fast_verify=False):
    manifest = []
    for value in files:
        path = delivery_path(value, output)
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode):
            raise MachineError("unsafe_output")
        entry = dict(path=value, size=metadata.st_size)
        if not fast_verify:
            entry["sha256"] = digest(path)
        manifest.append(entry)
    return manifest


def recover(result, request, output, inputs, *, fast_verify=False, validate_result=None):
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
    if validate_result is not None:
        validate_result(saved)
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
        if manifest != manifest_for(files, output, fast_verify=fast_verify):
            raise MachineError("output_changed")
    except (MachineError, OSError, RuntimeError, ValueError) as error:
        raise MachineError("output_changed") from error
    output_paths = saved.get("output_paths", [str(output)])
    if (not isinstance(output_paths, list) or not output_paths
            or not all(isinstance(root, str) and Path(root).is_relative_to(output)
                       and all(part != ".." for part in Path(root).parts) for root in output_paths)):
        raise MachineError("output_changed")
    return {**saved, **classify_outcome(success=True).fields(),
            "output_paths": output_paths,
            **delivery_totals(manifest, fast_verify), "output_path": str(output), "result_path": str(result)}


def delivery_totals(manifest, fast_verify):
    return {
        "file_count": len(manifest),
        "total_bytes": sum(entry["size"] for entry in manifest),
        "fast_verify": fast_verify,
        "file_hashes_skipped": len(manifest) if fast_verify else 0,
    }


def stdout_summary(data):
    summary = {key: value for key, value in data.items() if key in {
        "schema_version", "status", "code", "error_class", "error_reason_code", "retryable",
        "error_type", "failure_types", "password_stats", "source_retained", "file_count",
        "total_bytes", "fast_verify", "file_hashes_skipped", "output_path", "result_path",
    }}
    if "output_paths" in data:
        summary["output_path_count"] = len(data["output_paths"])
        summary["output_paths"] = data["output_paths"][:16]
    if "capacity" in data:
        capacity = data["capacity"]
        summary["capacity"] = {key: value for key, value in capacity.items()
                               if key not in {"members", "suggested_batches"}}
        summary["capacity"]["batch_count"] = len(capacity["suggested_batches"])
    return summary


def machine_settings(args, output):
    from application.runtime_paths import default_config_path
    from config.config_loader import ConfigLoader
    from config.settings import Settings
    from extractor.dispatcher import stego_password_candidates

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        config = ConfigLoader(default_config_path()).load()
    seven_zip = os.environ.get("SEVEN_ZIP")
    existing = existing_parent(output)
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


def password_lines(raw):
    """Split only LF and CRLF without changing password characters."""
    lines = raw.split("\n")
    lines = [line.removesuffix("\r") for line in lines[:-1]] + lines[-1:]
    if any("\x00" in line or "\r" in line for line in lines):
        raise MachineError("invalid_password_line")
    return [line for line in lines if line != ""]


def cli_password_candidates(args):
    candidates = []
    password_file = None
    if args.password_file is not None:
        password_file = Path(args.password_file).expanduser()
        try:
            if not stat.S_ISREG(password_file.stat().st_mode):
                raise MachineError("password_file_unreadable")
            with password_file.open(encoding="utf-8-sig", newline="") as stream:
                values = password_lines(stream.read())
        except FileNotFoundError:
            raise MachineError("password_file_not_found") from None
        except OSError:
            raise MachineError("password_file_unreadable") from None
        except UnicodeError:
            raise MachineError("password_file_invalid_encoding") from None
        candidates.extend(PasswordCandidate(value, PasswordSource.CLI_FILE) for value in values)
    if args.password_env is not None:
        raw = os.environ.get(args.password_env)
        if raw is None:
            raise MachineError("password_env_unset")
        values = password_lines(raw)
        if not values:
            raise MachineError("password_env_empty")
        candidates.extend(PasswordCandidate(value, PasswordSource.CLI_ENV) for value in values)
    return candidates, password_file


def stage_inputs(inputs, request, work, links):
    for path, entry in zip(inputs, request["files"]):
        metadata = path.lstat()
        if is_link(metadata) or not stat.S_ISREG(metadata.st_mode):
            raise MachineError("input_changed")
        staged = work / entry["name"]
        staged.parent.mkdir(parents=True, exist_ok=True)
        if link_input(path, staged, getattr(metadata, "st_file_attributes", 0)):
            links[staged] = entry["sha256"]
        else:
            if shutil.disk_usage(work).free < metadata.st_size + 64 * 1024**2:
                raise MachineError("insufficient_disk")
            with path.open("rb") as source, staged.open("xb") as destination:
                shutil.copyfileobj(source, destination)
        if is_link(staged.lstat()) or digest(staged) != entry["sha256"]:
            raise MachineError("input_changed")


def existing_parent(path):
    parent = path.parent
    while not parent.exists():
        parent = parent.parent
    return parent


@contextlib.contextmanager
def extraction_workspace(output, *, on_progress=None):
    parent = existing_parent(output)
    root = Path(tempfile.mkdtemp(prefix=".gam-work-", dir=parent))
    links = {}
    try:
        yield root, links
    finally:
        # A locked scratch file cannot change the extraction outcome.
        try:
            remove_owned_tree(root)
        except OSError:
            if on_progress is not None:
                with contextlib.suppress(OSError):
                    on_progress({
                        "ts": datetime.now(timezone.utc).isoformat(), "event": "warning",
                        "stage": "CLEANUP", "percent": None, "archive": None,
                        "message": "Private workspace cleanup incomplete",
                    })


def rename_delivery(publish, output):
    if os.path.lexists(output):
        raise FileExistsError(output)
    if sys.platform == "linux":
        renameat2 = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
        if renameat2 is not None:
            renameat2.argtypes = [
                ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint,
            ]
            renameat2.restype = ctypes.c_int
            at_fdcwd, rename_noreplace = -100, 1
            if renameat2(at_fdcwd, os.fsencode(publish), at_fdcwd,
                         os.fsencode(output), rename_noreplace) == 0:
                return
            error = ctypes.get_errno()
            if error not in {errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP}:
                raise OSError(error, os.strerror(error), output)
    if os.path.lexists(output):
        raise FileExistsError(output)
    publish.rename(output)


def publish_delivery(publish, output, rollback):
    parents = []
    parent = output.parent
    while not parent.exists():
        parents.append(parent)
        parent = parent.parent
    for parent in reversed(parents):
        try:
            parent.mkdir()
        except FileExistsError:
            continue
        rollback.callback(remove_empty_directory, parent)
    try:
        rename_delivery(publish, output)
    except OSError as error:
        if isinstance(error, FileExistsError) or error.errno == errno.ENOTEMPTY:
            raise MachineError("output_exists_review_required") from error
        raise


def remove_empty_directory(path):
    try:
        path.rmdir()
    except OSError:
        pass


def execute(source, inputs, request, output, args, settings, members, on_progress, candidates,
            workspace=None, links=None, validate_result=None):
    from application.app_service import GameArchiveService
    from history.storage import HistoryStorage
    from organizer.output_organizer import OutputOrganizer

    class WorkspaceService(GameArchiveService):
        def _cleanup_successful_run(self, *args, **kwargs):
            # The machine workspace owns all intermediates and cleans them together.
            return []

    options = dict(progress_jsonl_callback=on_progress, additional_password_candidates=candidates)
    root = source if source.is_dir() else source.parent
    if args.dry_run:
        archive = single_archive(source)
        service = GameArchiveService(settings=settings)
        capacity = service.dry_run_capacity(
            archive, output, task_root=root, batch_max_bytes=args.batch_max_bytes, **options,
            validate_report=validate_result,
        )
        return dict(schema_version=1, status="success", code="dry_run_capacity",
                    files=[], source_retained=True, capacity=capacity.to_dict(),
                    **classify_outcome(success=True).fields())

    work = workspace / "input"
    publish = workspace / "delivery"
    work.mkdir()
    stage_inputs(inputs, request, work, links)
    staged_source = work if source.is_dir() else work / source.name
    if members is not None:
        service = GameArchiveService(settings=settings)
        result = service.extract_member_subset(
            single_archive(staged_source), publish, members, task_root=work,
            use_ffprobe=args.verify_ffprobe, **options,
        )
        if not result.success:
            return failure("member_extraction_failed", failure_types=[result.status.value],
                           outcome=classify_outcome(code=result.error_reason_code))
        verification = result.wrapped_media_verification
        if verification is not None:
            verification = replace(verification, target_dir=str(output))
        files = {str(path) for path in publish.rglob("*") if path.is_file()}
        return verified_delivery(files, [verification] if verification is not None else None)

    service = WorkspaceService(
        settings=settings, history_storage=HistoryStorage(publish / "history.json"),
        log_directory=publish / "logs",
        output_organizer=OutputOrganizer(delivery_directory=publish,
                                         flatten_nested_dirs=args.flatten_nested_dirs,
                                         verify_file_hashes=not args.fast_verify,
                                         reserved_delivery_names=frozenset({
                                             ".gam-owned", "history.json", "history.json.lock", "logs",
                                         })),
    )
    report = service.execute_task(
        staged_source,
        process_all_inputs=True,
        content_selection_callback=lambda units: list(range(len(units))),
        use_ffprobe=args.verify_ffprobe,
        validate_report=validate_result,
        **options,
    )
    if report.failed_count or report.success_count < 1 or report.delivery_status != "DELIVERED":
        codes = sorted({detail.error_type for detail in report.failure_details})
        return failure("extraction_or_delivery_failed", failure_types=codes,
                       outcome=classify_outcome(code=report.error_reason_code))

    files = set()
    roots = []
    for value in report.output_paths:
        root = delivery_path(value, publish)
        roots.append(str(output / root.relative_to(publish)))
        for path in (root,) if root.is_file() else root.rglob("*"):
            if path.is_file():
                files.add(str(path))
    verification = getattr(report, "wrapped_media_verification", None)
    if verification is not None:
        verification = [
            replace(item, target_dir=str(output / Path(item.target_dir).relative_to(publish)))
            for item in verification
        ]
    return {**verified_delivery(files, verification), "output_paths": roots}


def single_archive(source):
    if source.is_file():
        return source
    from scanner.archive_finder import ArchiveFinder, ArchiveScanMode

    archives = ArchiveFinder().find(source, scan_mode=ArchiveScanMode.INITIAL_SCAN)
    if len(archives) != 1:
        raise MachineError("single_archive_required")
    return archives[0].file_path


def verified_delivery(files, verification):
    if not files:
        raise MachineError("empty_delivery")
    data = dict(schema_version=1, status="success", code="verified_extraction",
                files=sorted(files), source_retained=True, **classify_outcome(success=True).fields())
    if verification is not None:
        data["wrapped_media_verification"] = [report.to_dict() for report in verification]
    return data


@contextlib.contextmanager
def hide_password_environment(password_env):
    removed = {}
    try:
        for name in {password_env, "GAM_STEGO_PASSWORDS"} - {None}:
            value = os.environ.pop(name, None)
            if value is not None:
                removed[name] = value
        yield
    finally:
        os.environ.update(removed)


def run(args):
    source, output, result, inputs = request_paths(args)
    supplementary = [Path(path).expanduser().resolve()
                     for path in (args.password_file, args.members_file) if path is not None]
    result_before = (
        protect_sidecar(result, [*inputs, *supplementary], "unsafe_result_path")
        if result is not None else None
    )
    progress = contextlib.nullcontext(None)
    if args.progress_jsonl == "-":
        progress = contextlib.nullcontext(sys.stderr)
    elif args.progress_jsonl:
        progress_path = checked_path(args.progress_jsonl, "unsafe_progress_path").resolve()
        if (progress_path in (source, result) or progress_path.is_relative_to(output)
                or output.is_relative_to(progress_path)
                or (source.is_dir() and progress_path.is_relative_to(source))):
            raise MachineError("unsafe_progress_path")
        protected = [*inputs, *supplementary]
        if result is not None:
            protected.append(result)
        previous = protect_sidecar(progress_path, protected, "unsafe_progress_path")
        progress = progress_stream(progress_path, previous)

    with progress as stream:
        last_percent = 0
        progress_failed = False

        def on_progress(event):
            nonlocal last_percent, progress_failed
            # Service completion precedes manifest verification and result persistence.
            if event["event"] != "finished" and not progress_failed:
                percent = event["percent"]
                if percent is not None and 0 <= percent < 100:
                    last_percent = percent
                try:
                    write_event(stream, event)
                except OSError:
                    # Do not let a failed diagnostic sink change the delivery outcome.
                    progress_failed = True

        try:
            candidates, password_file = cli_password_candidates(args)
            settings = machine_settings(args, output)
            with hide_password_environment(args.password_env):
                data = run_request(
                    args, source, output, result, result_before, inputs,
                    on_progress if stream is not None else None, candidates, password_file, settings,
                )
        except (Exception, KeyboardInterrupt) as error:
            data = exception_failure(error)
        if stream is not None and not progress_failed:
            with contextlib.suppress(OSError):
                write_event(stream, terminal_event(data, last_percent))
        return data


def run_request(args, source, output, result, result_before, inputs, on_progress,
                candidates, password_file, settings):
    from application.app_service import _redact
    from password.scoring import PasswordScorer
    from password.session_store import SessionPasswordStore
    from task.models import Task
    from task.task_analyzer import TaskAnalyzer

    if password_file is not None:
        inputs = [path for path in inputs if not path.samefile(password_file)]
        if not inputs or (not source.is_dir() and source not in inputs):
            raise MachineError("empty_input")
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
    if settings.auto_empty_folder_passwords:
        candidates.extend(analyzer.analyze(Task(task_path=source)).password_candidates
                          if source.is_dir() else analyzer.explicit_sibling_passwords(source))
    saved = SessionPasswordStore(defer_load=True).candidates(include_saved=settings.auto_try_password)
    stego = [PasswordCandidate(value, PasswordSource.STEGO) for value in settings.stego_passwords]
    initial_candidates = PasswordScorer().sort_candidates([*candidates, *saved, *stego])
    register_candidates(initial_candidates)
    secrets = {candidate.password for candidate in initial_candidates}
    request_paths_to_publish = [str(source), str(output), *(path.relative_to(root).as_posix() for path in inputs)]
    if result is not None:
        request_paths_to_publish.append(str(result))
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
    if args.fast_verify:
        options["fast_verify"] = True
    if not args.flatten_nested_dirs:
        options["flatten_nested_dirs"] = False
    if options:
        request["options"] = options
    stats = active_password_stats.get() or PasswordStats()

    def validate_result(data):
        require_secret_free(data, secrets | stats.known_passwords())

    if result_before is not None and not args.dry_run and os.path.lexists(output):
        data = recover(result, request, output, inputs, fast_verify=args.fast_verify,
                       validate_result=validate_result)
        data.setdefault("password_stats", stats.counts())
        validate_result(data)
        return data

    with contextlib.ExitStack() as workspace_scope, contextlib.ExitStack() as parents:
        pending_delivery = None
        try:
            with open(os.devnull, "w") as sink, \
                    contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                arguments = (source, inputs, request, output, args, settings, members, on_progress, candidates)
                if args.dry_run:
                    data = execute(*arguments, validate_result=validate_result)
                else:
                    if os.path.lexists(output):
                        raise MachineError("output_exists_review_required")
                    workspace, links = workspace_scope.enter_context(
                        extraction_workspace(output, on_progress=on_progress),
                    )
                    data = execute(*arguments, workspace=workspace, links=links, validate_result=validate_result)
                    if any(digest(path) != expected for path, expected in links.items()):
                        raise MachineError("input_changed")
                    if data["status"] == "success":
                        publish = workspace / "delivery"
                        manifest = manifest_for(data["files"], publish, fast_verify=args.fast_verify)
                        for entry in manifest:
                            entry["path"] = str(output / Path(entry["path"]).relative_to(publish))
                        data["files"] = [entry["path"] for entry in manifest]
                        data["manifest"] = manifest
                        remove_owned_tree(workspace / "input")
                        with (publish / ".gam-owned").open("x", encoding="utf-8") as marker:
                            marker.write("v1\n")
                        pending_delivery = partial(publish_delivery, publish, output, parents)
        except SensitiveResult:
            raise
        except (Exception, KeyboardInterrupt) as error:
            data = exception_failure(error)
        data.update(delivery_totals(data.get("manifest", []), args.fast_verify))
        data["output_path"] = str(output)
        if data["status"] == "success" and not args.dry_run:
            data.setdefault("output_paths", [str(output)])
        data["password_stats"] = stats.counts()
        data["request"] = request
        if result is not None:
            data["result_path"] = str(result)
        validate_result(data)

        # Fully prepare the result while the directory is private. If the
        # last result rename loses a race, preserve the complete public tree.
        if result is not None:
            try:
                write_result(result, data, result_before, before_publish=pending_delivery)
            except FileExistsError as error:
                raise MachineError("result_exists_review_required") from error
        elif pending_delivery is not None:
            pending_delivery()
        parents.pop_all()
        return data


def main(argv=None):
    class MachineArgumentParser(argparse.ArgumentParser):
        def error(self, _message):
            raise MachineError("invalid_request")

    parser = MachineArgumentParser(
        description=__doc__, allow_abbrev=False,
        epilog=("Ordinary archives try file passwords first, then environment passwords, then "
                "automatic candidates. Exact duplicates are tried once per archive. "
                "STEGO authentication prioritizes STEGO passwords."),
    )
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--result", help="Write complete result JSON, replacing an existing regular file safely")
    parser.add_argument("--dry-run", action="store_true", help="List capacity without extracting")
    parser.add_argument("--members-file", help="UTF-8 file with one literal member path per line")
    parser.add_argument("--batch-max-bytes", type=int, help="Byte budget per dry-run batch")
    parser.add_argument("--progress-jsonl", help="Write a fresh progress file, or use '-' for stderr")
    parser.add_argument("--fast-verify", "--skip-file-hashes", action="store_true",
                        help="Verify delivered paths, counts and sizes without per-file SHA-256")
    parser.add_argument("--flatten-nested-dirs", action=argparse.BooleanOptionalAction,
                        default=True,
                        help=("Collapse repeated single-child directory names in full deliveries "
                              "(default); --no-flatten-nested-dirs preserves archive nesting. "
                              "GAM staging wrappers are removed in either mode."))
    parser.add_argument("--verify-no-wrapped-media", action="store_true",
                        help="Inspect the delivered output for archives disguised as media")
    parser.add_argument("--verify-ffprobe", action="store_true",
                        help="Inspect delivered media and probe videos with ffprobe when installed")
    parser.add_argument("--auto-empty-folder-passwords", action=argparse.BooleanOptionalAction,
                        default=None, help="Use empty directory names as password candidates")
    parser.add_argument("--stego-password", action="append", default=[], metavar="PASSWORD",
                        help="Repeatable. GAM_STEGO_PASSWORDS accepts a JSON string array or one password per line.")
    parser.add_argument("--password-file", metavar="PATH",
                        help="Read UTF-8 passwords (optional BOM), one per LF/CRLF line. "
                             "Empty lines are skipped and spaces are preserved.")
    parser.add_argument("--password-env", metavar="ENV_VAR",
                        help="Read passwords from this environment variable. Only LF/CRLF separate passwords. "
                             "Supply the variable name here.")
    try:
        args = parser.parse_args(argv)
        if (not args.dry_run and not args.result or args.dry_run and args.members_file
                or args.batch_max_bytes is not None and (
                    not args.dry_run or args.batch_max_bytes <= 0
                )):
            parser.error("Invalid argument combination")
    except MachineError as error:
        outcome = classify_outcome(code=str(error))
        print(json.dumps(stdout_summary(failure(
            str(error), outcome=outcome, password_stats=PasswordStats().counts(),
        ))))
        return outcome.exit_code
    previous_umask = os.umask(0o077) if os.name != "nt" else None
    stats = PasswordStats()
    token = active_password_stats.set(stats)
    try:
        data = run(args)
    except (Exception, KeyboardInterrupt) as error:
        data = exception_failure(error)
        if args.progress_jsonl == "-":
            with contextlib.suppress(OSError):
                write_event(sys.stderr, terminal_event(data))
    finally:
        active_password_stats.reset(token)
        if previous_umask is not None:
            os.umask(previous_umask)
    data.setdefault("password_stats", stats.counts())
    data.setdefault("fast_verify", args.fast_verify)
    data.setdefault("file_hashes_skipped", 0)
    print(json.dumps(stdout_summary(data), separators=(",", ":")))
    return classify_outcome(
        success=data["status"] == "success", code=data["error_reason_code"],
    ).exit_code


if __name__ == "__main__":
    raise SystemExit(main())
