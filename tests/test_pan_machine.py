"""Exercise the public machine CLI with a real 7-Zip archive."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from pan_machine import write_new_result


ROOT = Path(__file__).resolve().parents[1]
SEVEN_ZIP = next((str(path) for path in (
    Path("/usr/bin/7z"), Path.home() / ".local/bin/7zz",
) if path.is_file()), None) or shutil.which("7z") or shutil.which("7zz")


@unittest.skipUnless(SEVEN_ZIP, "Real 7-Zip is required")
class PanMachineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "archive.7z"
        self.output = self.root / "交付"
        self.result = self.root / "result.json"
        self.payload = b"real 7-Zip machine interface\n"
        self.outside = self.root / "payload.txt"
        self.outside.write_bytes(self.payload)
        subprocess.run([SEVEN_ZIP, "a", "-t7z", str(self.source), self.outside.name],
                       cwd=self.root, capture_output=True, check=True, timeout=30)

    def run_cli(self, *, source=None, result=None):
        process = subprocess.run(
            [sys.executable, "-B", str(ROOT / "main.py"), "--machine-json",
             "--input", str(source or self.source), "--output", str(self.output),
             "--result", str(result or self.result)],
            cwd=self.root, env={**os.environ, "SEVEN_ZIP": SEVEN_ZIP},
            text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(process.stderr, "")
        self.assertEqual(len(process.stdout.splitlines()), 1, process.stdout)
        return process.returncode, json.loads(process.stdout)

    def delivery(self):
        code, data = self.run_cli()
        self.assertEqual(code, 0, data)
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["code"], "verified_extraction")
        self.assertTrue(data["source_retained"])
        self.assertEqual(json.loads(self.result.read_text(encoding="utf-8")), data)
        return data

    def test_execute_and_recover_same_request_without_rewriting(self):
        before = hashlib.sha256(self.source.read_bytes()).hexdigest()
        data = self.delivery()
        self.assertEqual(len(data["files"]), 1)
        delivered = Path(data["files"][0])
        self.assertTrue(delivered.is_relative_to(self.output))
        self.assertEqual(delivered.read_bytes(), self.payload)
        self.assertEqual(data["manifest"], [{"path": str(delivered),
                                             "sha256": hashlib.sha256(self.payload).hexdigest(),
                                             "size": len(self.payload)}])
        original_stat = self.result.stat()
        self.assertEqual(self.run_cli(), (0, data))
        self.assertEqual(self.result.stat().st_mtime_ns, original_stat.st_mtime_ns)
        self.assertEqual(self.result.stat().st_ino, original_stat.st_ino)
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), before)

    def test_result_pointing_to_source_is_rejected_without_writing(self):
        before = hashlib.sha256(self.source.read_bytes()).hexdigest()
        code, data = self.run_cli(result=self.source)
        self.assertEqual((code, data["code"]), (20, "unsafe_result_path"))
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), before)
        self.assertFalse(self.output.exists())

    def test_result_inside_input_directory_or_delivery_root_is_rejected(self):
        inputs = self.root / "inputs"
        inputs.mkdir()
        shutil.copy2(self.source, inputs / self.source.name)
        for result in (inputs, inputs / "result.json", self.output, self.output / "result.json"):
            with self.subTest(result=result):
                code, data = self.run_cli(source=inputs, result=result)
                self.assertEqual((code, data["code"]), (20, "unsafe_result_path"))
        self.assertFalse(self.output.exists())
        self.assertEqual(list(inputs.iterdir()), [inputs / self.source.name])

    def test_flat_input_directory_delivers_and_recovers(self):
        inputs = self.root / "inputs"
        inputs.mkdir()
        shutil.copy2(self.source, inputs / self.source.name)
        code, data = self.run_cli(source=inputs)
        self.assertEqual((code, data["code"]), (0, "verified_extraction"))
        self.assertEqual(Path(data["files"][0]).read_bytes(), self.payload)
        self.assertEqual(self.run_cli(source=inputs), (0, data))

    @unittest.skipIf(os.name == "nt", "Creating Win32 symlinks can require administrator privileges")
    def test_result_paths_through_linked_directories_are_rejected(self):
        inputs = self.root / "inputs"
        inputs.mkdir()
        shutil.copy2(self.source, inputs / self.source.name)
        alias = self.root / "alias"
        alias.symlink_to(inputs, target_is_directory=True)
        code, data = self.run_cli(source=inputs, result=alias / "unwritten.json")
        self.assertEqual((code, data["code"]), (20, "unsafe_result_path"))
        self.assertFalse((inputs / "unwritten.json").exists())
        self.assertFalse(self.output.exists())

    def test_result_hardlinked_to_source_is_rejected(self):
        os.link(self.source, self.result)
        before = self.source.read_bytes()
        code, data = self.run_cli()
        self.assertEqual((code, data["code"]), (20, "unsafe_result_path"))
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(self.result.read_bytes(), before)
        self.assertFalse(self.output.exists())

    def test_existing_foreign_file_is_never_replaced(self):
        for existing in (b"unrelated data", b'{"schema_version": 1, "status": "success"}'):
            with self.subTest(existing=existing):
                self.result.write_bytes(existing)
                code, data = self.run_cli()
                self.assertEqual((code, data["code"]), (10, "result_exists_review_required"))
                self.assertEqual(self.result.read_bytes(), existing)
        self.assertFalse(self.output.exists())

    def test_recovery_rejects_altered_manifest_or_delivery(self):
        data = self.delivery()
        external = [{**data["manifest"][0], "path": str(self.outside)}]
        for changed in (
            {**data, "manifest": external},
            {**data, "manifest": external, "files": [str(self.outside)]},
            {**data, "manifest": data["manifest"] * 2, "files": data["files"] * 2},
        ):
            with self.subTest(changed=changed):
                self.result.write_text(json.dumps(changed), encoding="utf-8")
                code, error = self.run_cli()
                self.assertEqual((code, error["code"]), (10, "output_changed"))
                self.assertEqual(json.loads(self.result.read_text(encoding="utf-8")), changed)
        self.result.write_text(json.dumps(data), encoding="utf-8")
        Path(data["files"][0]).write_bytes(b"x" * len(self.payload))
        code, error = self.run_cli()
        self.assertEqual((code, error["code"]), (10, "output_changed"))
        self.assertEqual(json.loads(self.result.read_text(encoding="utf-8")), data)


class ResultPublicationTests(unittest.TestCase):
    def test_publication_preserves_a_file_created_after_validation(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "result.json"
            path.write_bytes(b"another writer won")
            with self.assertRaises(FileExistsError):
                write_new_result(path, {"status": "success"})
            self.assertEqual(path.read_bytes(), b"another writer won")
            self.assertEqual(list(Path(temp).iterdir()), [path])

    @unittest.skipIf(os.name == "nt", "Win32 publication is exercised by the CLI tests")
    def test_result_does_not_require_posix_descriptor_features_on_windows_branch(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "result.json"
            # Keep native Path semantics while exercising the Win32 branch.
            with patch("pan_machine.os") as windows_os:
                windows_os.name = "nt"
                windows_os.fdopen = os.fdopen
                windows_os.fsync = os.fsync
                windows_os.rename = os.rename
                del windows_os.O_DIRECTORY
                del windows_os.fchmod
                write_new_result(path, {"status": "success"})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"status": "success"})


if __name__ == "__main__":
    unittest.main()
