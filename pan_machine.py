"""Versioned, noninteractive archive delivery for external callers."""

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import stat
import tempfile
from pathlib import Path


class MachineError(Exception):
    """A failure with a public machine-readable code."""


def failure(code, **details):
    return dict(schema_version=1, status="failed", code=code, files=[], **details)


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
    original_result = checked_path(args.result, "unsafe_result_path")
    source = original_source.resolve(strict=True)
    output = original_output.resolve()
    result = original_result.resolve()
    source_is_directory = source.is_dir()
    for src, out, res in (
        (source, output, result),
        tuple(Path(os.path.abspath(path)) for path in (original_source, original_output, original_result)),
    ):
        if (res == src or (source_is_directory and res.is_relative_to(src))
                or res.is_relative_to(out) or out.is_relative_to(res)):
            raise MachineError("unsafe_result_path")
        if src.is_relative_to(out) or (source_is_directory and out.is_relative_to(src)):
            raise MachineError("unsafe_output")

    inputs = sorted(source.iterdir()) if source_is_directory else [source]
    if not inputs:
        raise MachineError("empty_input")
    for path in inputs:
        info = path.lstat()
        if is_link(info) or not stat.S_ISREG(info.st_mode):
            raise MachineError("input_must_be_flat_files")
    return source, output, result, inputs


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
    return saved


def execute(inputs, request, output):
    from application.app_service import GameArchiveService
    from config.settings import Settings
    from history.storage import HistoryStorage

    class PreserveService(GameArchiveService):
        def _cleanup_successful_run(self, *args, **kwargs):
            return []

    try:
        output.mkdir(parents=True, mode=0o700)
    except FileExistsError as error:
        raise MachineError("output_exists_review_required") from error
    (output / ".gam-owned").write_text("v1\n", encoding="utf-8")
    work = output / "input"
    work.mkdir()
    for path, entry in zip(inputs, request["files"]):
        if shutil.disk_usage(output).free < path.stat().st_size + 64 * 1024**2:
            raise MachineError("insufficient_disk")
        staged = work / path.name
        shutil.copy2(path, staged)
        if digest(staged) != entry["sha256"]:
            raise MachineError("input_changed")

    seven_zip = os.environ.get("SEVEN_ZIP") or next(
        (path for name in ("7z", "7zz", "7za") if (path := shutil.which(name))), None
    )
    settings = Settings(
        seven_zip_path=Path(seven_zip) if seven_zip else None,
        delete_archives=False,
        delete_empty_folders=False,
        save_passwords=False,
        auto_try_password=False,
        max_password_attempts=1,
        max_recursive_depth=12,
        max_archive_tasks=100,
        max_initial_archive_tasks=100,
        max_total_extracted_size_mb=min(4096, max(64, shutil.disk_usage(output).free // (2 * 1024**2))),
    )
    service = PreserveService(
        settings=settings, history_storage=HistoryStorage(output / "history.json"),
        log_directory=output / "logs",
    )
    report = service.execute_task(
        work, process_all_inputs=True, content_selection_callback=lambda units: list(range(len(units)))
    )
    if report.failed_count or report.success_count < 1 or report.delivery_status != "DELIVERED":
        codes = sorted({detail.error_type for detail in report.failure_details})
        return failure("extraction_or_delivery_failed", failure_types=codes)

    files = set()
    for value in report.output_paths:
        root = delivery_path(value, output)
        for path in [root] if root.is_file() else root.rglob("*"):
            path = delivery_path(path, output)
            if path.is_file():
                files.add(str(path))
    if not files:
        raise MachineError("empty_delivery")
    return dict(schema_version=1, status="success", code="verified_extraction",
                files=sorted(files), source_retained=True)


def run(args):
    source, output, result, inputs = request_paths(args)
    result_exists = os.path.lexists(result)
    if result_exists and not result.is_file():
        raise MachineError("result_exists_review_required")
    request = dict(input=str(source), output=str(output), files=[
        dict(name=path.name, sha256=digest(path)) for path in inputs
    ])
    if result_exists:
        return recover(result, request, output, inputs)

    try:
        with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            data = execute(inputs, request, output)
        if data["status"] == "success":
            data["manifest"] = manifest_for(data["files"], output)
    except MachineError as error:
        data = failure(str(error))
    except Exception as error:
        data = failure("gam_error", error_type=type(error).__name__)
    data["request"] = request
    try:
        write_new_result(result, data)
    except FileExistsError as error:
        raise MachineError("result_exists_review_required") from error
    return data


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--result", required=True)
    args = parser.parse_args(argv)
    previous_umask = os.umask(0o077) if os.name != "nt" else None
    try:
        data = run(args)
    except MachineError as error:
        data = failure(str(error))
    except Exception as error:
        data = failure("gam_error", error_type=type(error).__name__)
    finally:
        if previous_umask is not None:
            os.umask(previous_umask)
    print(json.dumps(data))
    return 0 if data["status"] == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
