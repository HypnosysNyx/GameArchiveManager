"""Own one fresh output tree per real tool invocation."""
import os
import stat
import tempfile
from dataclasses import replace
from pathlib import Path

from cleanup.runtime_tracker import register_attempt_payload, register_created_directory
from cleanup.staging import remove_owned_tree
from extractor.extractor_models import ExtractionResult, ExtractionStatus
from security.path_resolution import resolve_path


class AttemptWorkspace:
    def __init__(self, warn):
        self.warn = warn
        self.roots = {}

    @staticmethod
    def _directory_identity(path):
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise OSError("Attempt path is not an ordinary directory")
        return info.st_dev, info.st_ino

    def scratch(self, parent, prefix=".gam-attempt-"):
        parent = resolve_path(Path(parent), strict=True)
        root = Path(tempfile.mkdtemp(dir=parent, prefix=prefix))
        self.roots[root] = self._directory_identity(root)
        register_created_directory(root)
        return root

    def discard(self, root):
        if root not in self.roots:
            return
        try:
            if self._directory_identity(root) != self.roots[root]:
                self.warn("内部暂存目录身份已变更，未清理")
                del self.roots[root]
                return
            remove_owned_tree(root)
        except FileNotFoundError:
            if os.path.lexists(root):
                self.warn("内部暂存目录清理未完成")
                return
        except OSError:
            self.warn("内部暂存目录清理未完成")
            return
        self.roots.pop(root, None)

    def discard_output(self, output):
        if output is not None:
            self.discard(Path(output).parent)

    def run(self, extract, plan, **options):
        if plan.output_path is None:
            return extract(plan, **options)
        if os.path.lexists(plan.output_path):
            return ExtractionResult(
                success=False, message="输出目录已存在，不会覆盖",
                status=ExtractionStatus.FAILED,
            )
        root = self.scratch(plan.output_path.parent)
        output = root / plan.output_path.name
        usable = False
        try:
            result = extract(replace(plan, output_path=output), **options)
            if not result.success or result.status is not ExtractionStatus.SUCCESS:
                return replace(result, output_path=None)
            try:
                if (result.output_path is None
                        or Path(result.output_path).absolute() != output
                        or self._directory_identity(root) != self.roots[root]):
                    raise OSError("Invalid attempt result path")
                try:
                    self._directory_identity(output)
                except FileNotFoundError:
                    if os.path.lexists(output):
                        raise
                    # Injected adapters may return a successful status without
                    # materializing the agreed path. There is nothing to keep.
                    return replace(result, output_path=output)
            except OSError:
                return replace(
                    result, success=False, output_path=None,
                    status=ExtractionStatus.FAILED, message="解压结果不属于本次尝试",
                )
            register_created_directory(output)
            usable = True
            return replace(result, output_path=output)
        finally:
            if not usable:
                self.discard(root)

    def keep(self, output):
        # A composite winner can be inside its successful outer-stage scratch.
        # Leave those owned ancestors for task cleanup; deliver only the winner.
        output = Path(output)
        for root in tuple(self.roots):
            if root in output.parents:
                register_attempt_payload(root, output)
                self.roots.pop(root)

    def close(self):
        for root in reversed(tuple(self.roots)):
            self.discard(root)
