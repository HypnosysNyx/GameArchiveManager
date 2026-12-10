"""Machine CLI regressions against native 7-Zip and isolated workspaces."""

import base64
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import pan_machine
from application.app_service import GameArchiveService
from password.models import PasswordCandidate, PasswordSource
from tests.test_v04_battle_hardening_e2e import seal
from tools.models import ToolName
from tools.tool_manager import ToolManager


ROOT = Path(__file__).resolve().parents[1]
SEVEN_ZIP = os.getenv("SEVEN_ZIP") or shutil.which("7zz") or shutil.which("7z") or shutil.which("7za")
PAYLOAD = b"GAM v0.4.1 archive regression fixture\n"
RAR_PASSWORD = "SyntheticRarFixture049"
FILE_PASSWORD = "  fixture file ;,:= with spaces 密码  "
ENV_PASSWORD = "fixture env ;,:= without splitting"
WRONG_PASSWORD = "fixture wrong candidate G7"
VARIABLE = "GAM_TEST_ARCHIVE_PASSWORDS"
# RAR 7.11, data-only AES encryption, stored M4172.jpg. The archive is
# deliberately named .png and 7-Zip creates a zero-byte member before failing.
ENCRYPTED_RAR = base64.b64decode(
    "UmFyIRoHAQAzkrXlCgEFBgAFAQGAgACzXynwWAIDPLAABKYAgIMCxd1ly4AAAQlNNDE3Mi5q"
    "cGcwAQADD6hUZtT7Bh/mNXYP4+zKCgLjNZ9apnL6Wf+DoiC111U+lC5QBWH65vjylbyECgMT"
    "3S8aa4GloQWQYTFDSiUx3WrRn4etSdamg3u0zA1WqUEUygpZlBbo1Dc8cSn2bFEM1a56gwKo"
    "LsMdd1ZRAwUEAA=="
)


class MachinePasswordAndCleanupTests(unittest.TestCase):
    def setUp(self):
        discovered = SEVEN_ZIP or ToolManager().get_tool_status(ToolName.SEVEN_ZIP).path
        self.assertTrue(discovered, "Install native 7-Zip to run the CLI regression suite")
        self.seven_zip = str(discovered)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        self.runtime = self.root / "state"
        self.runtime.mkdir()
        self.env = dict(os.environ, SEVEN_ZIP=self.seven_zip, LOCALAPPDATA=str(self.runtime),
                        XDG_CONFIG_HOME=str(self.runtime), XDG_STATE_HOME=str(self.runtime),
                        XDG_DATA_HOME=str(self.runtime), TMPDIR=str(self.runtime),
                        TEMP=str(self.runtime), TMP=str(self.runtime),
                        DBUS_SESSION_BUS_ADDRESS=f"unix:path={self.runtime / 'no-keyring'}")
        for variable in (VARIABLE, "GAM_STEGO_PASSWORDS"):
            self.env.pop(variable, None)

    def make_archive(self, name, password=None):
        member = self.root / "payload.txt"
        member.write_bytes(PAYLOAD)
        archive = self.source / name
        command = [self.seven_zip, "a", "-tzip" if archive.suffix == ".zip" else "-t7z"]
        if password is not None:
            if archive.suffix == ".zip":
                command.append("-mem=AES256")
            else:
                command.append("-mhe=on")
            command.append(f"-p{password}")
        subprocess.run([*command, str(archive), member.name], cwd=self.root,
                       check=True, capture_output=True, timeout=20)
        return archive

    def command(self, source, label, *flags, progress="-"):
        return ["--input", str(source), "--output", str(self.root / label),
                "--result", str(self.root / f"{label}.json"), "--progress-jsonl", progress, *flags]

    def cli(self, source, label, *flags, expected=0, env=None, progress="-", persist=True, secrets=()):
        process = subprocess.run(
            [sys.executable, "-B", str(ROOT / "main.py"),
             *self.command(source, label, *flags, progress=progress)],
            cwd=self.root, env=self.env if env is None else env,
            text=True, capture_output=True, timeout=40, check=False,
        )
        trace = process.stderr if progress == "-" else Path(progress).read_text(encoding="utf-8")
        diagnostics = [process.stdout, process.stderr, trace]
        for path in self.root.glob(f"{label}.json"):
            diagnostics.append(path.read_text(encoding="utf-8"))
        for pattern in ("*.json", "*.log"):
            diagnostics.extend(
                path.read_text(encoding="utf-8") for path in (self.root / label).rglob(pattern)
            )
        for secret in secrets:
            json_encoding = json.dumps(secret)[1:-1]
            self.assertFalse(any(secret in raw or json_encoding in raw for raw in diagnostics),
                             "A fixture password appeared in diagnostics")
        self.assertEqual(expected, process.returncode, process.stdout)
        data = json.loads(process.stdout)
        if persist:
            self.assertEqual(data, json.loads((self.root / f"{label}.json").read_text(encoding="utf-8")))
        else:
            self.assertFalse((self.root / f"{label}.json").exists())
        events = [json.loads(line) for line in trace.splitlines()]
        self.assertEqual(["finished"], [event["event"] for event in events if event["event"] == "finished"])
        terminal = events[-1]
        self.assertEqual("COMPLETED" if not expected else "FAILED", terminal["stage"])
        self.assertEqual("completed" if not expected else "failed", terminal["status"])
        if expected:
            self.assertLess(terminal["percent"], 100)
        else:
            self.assertEqual(100, terminal["percent"])
        for field in ("error_class", "error_reason_code", "retryable"):
            self.assertEqual(data[field], terminal[field])
        self.assertFalse(list(self.root.glob(".gam-work-*")))
        return data

    def assert_stats(self, data, **expected):
        self.assertEqual({
            "candidate_count": sum(candidates for candidates, _ in expected.values()),
            "attempted_count": sum(attempts for _, attempts in expected.values()),
            "by_source": {source: {"candidate_count": counts[0], "attempted_count": counts[1]}
                          for source, counts in expected.items()},
        }, data["password_stats"])

    def assert_delivery(self, data, output):
        delivered, = map(Path, data["files"])
        self.assertEqual(PAYLOAD, delivered.read_bytes())
        self.assertEqual({
            "path": str(delivered), "sha256": hashlib.sha256(PAYLOAD).hexdigest(), "size": len(PAYLOAD),
        }, data["manifest"][0])
        self.assertTrue(list(output.glob("logs/*.log")) or delivered.parent == output)

    def test_file_bom_crlf_whitespace_precedence_and_deduplication(self):
        self.make_archive("locked.7z", FILE_PASSWORD)
        password_file = self.source / "passwords.txt"
        # A line containing only spaces is a candidate. The final candidate
        # must remain untried once the third candidate succeeds.
        password_file.write_bytes(
            f"{WRONG_PASSWORD}\r\n\r\n   \r\n{FILE_PASSWORD}\r\n"
            f"{FILE_PASSWORD}\r\nfixture unused from file".encode("utf-8-sig"),
        )
        env = dict(self.env, **{VARIABLE: f"{FILE_PASSWORD}\n{ENV_PASSWORD}"})
        progress = self.root / "file.jsonl"
        data = self.cli(self.source, "file", "--password-file", str(password_file),
                        "--password-env", VARIABLE, "--no-auto-empty-folder-passwords",
                        progress=str(progress), env=env, secrets=(FILE_PASSWORD, WRONG_PASSWORD, ENV_PASSWORD))
        self.assert_stats(data, cli_file=(4, 3), cli_env=(1, 0))
        self.assertEqual(["locked.7z"], [entry["name"] for entry in data["request"]["files"]])
        self.assert_delivery(data, self.root / "file")
        self.assertFalse(any(path.name in {"locked.7z", "passwords.txt"}
                             for path in (self.root / "file").rglob("*")))

    def test_env_single_and_multiline_with_punctuation_on_encrypted_zip(self):
        archive = self.make_archive("locked.zip", ENV_PASSWORD)
        for label, raw, count in (
            ("single", ENV_PASSWORD, 1),
            ("multi", f"{WRONG_PASSWORD}\n\r\n{ENV_PASSWORD}\r\n{ENV_PASSWORD}", 2),
        ):
            with self.subTest(label=label):
                data = self.cli(archive, label, "--password-env", VARIABLE,
                                env=dict(self.env, **{VARIABLE: raw}),
                                secrets=(ENV_PASSWORD, WRONG_PASSWORD))
                self.assert_stats(data, cli_env=(count, count))
                self.assert_delivery(data, self.root / label)

    def test_candidate_is_counted_once_and_each_archive_unlock_is_counted(self):
        self.make_archive("first.zip", ENV_PASSWORD)
        self.make_archive("second.zip", ENV_PASSWORD)
        data = self.cli(self.source, "multiple", "--password-env", VARIABLE,
                        env=dict(self.env, **{VARIABLE: ENV_PASSWORD}), secrets=(ENV_PASSWORD,))
        self.assert_stats(data, cli_env=(1, 2))

    def test_invalid_password_inputs_return_safe_request_errors(self):
        archive = self.make_archive("demo.7z")
        bad = self.root / "invalid"
        bad.write_bytes(b"\xff")
        for label, expected_code, env, flags in (
            ("missing-file", "password_file_not_found", self.env,
             ("--password-file", str(self.root / "missing"))),
            ("unreadable-file", "password_file_unreadable", self.env,
             ("--password-file", str(self.source))),
            ("bad-encoding", "password_file_invalid_encoding", self.env,
             ("--password-file", str(bad))),
            ("unset-var", "password_env_unset", self.env, ("--password-env", VARIABLE)),
            ("empty-var", "password_env_empty", dict(self.env, **{VARIABLE: ""}), ("--password-env", VARIABLE)),
            ("blank-lines", "password_env_empty", dict(self.env, **{VARIABLE: "\r\n\n"}),
             ("--password-env", VARIABLE)),
        ):
            with self.subTest(label=label):
                data = self.cli(archive, label, *flags, expected=20, env=env, persist=False)
                self.assertEqual((expected_code, "invalid_request", "content_blocked"),
                                 (data["code"], data["error_reason_code"], data["error_class"]))
                self.assert_stats(data)
                self.assertFalse((self.root / label).exists())

    def test_disguised_rar_failure_cleans_workspace_and_preserves_existing_output(self):
        archive = self.source / "M4172.png"
        archive.write_bytes(ENCRYPTED_RAR)
        original = hashlib.sha256(archive.read_bytes()).hexdigest()
        existing = self.root / "existing"
        existing.mkdir()
        existing_files = {existing / "zero.txt": b"", existing / "keep.dat": b"pre-existing bytes"}
        for path, content in existing_files.items():
            path.write_bytes(content)
        env = dict(self.env, **{VARIABLE: WRONG_PASSWORD})
        conflict = self.cli(archive, "existing", "--password-env", VARIABLE, expected=10, env=env,
                            secrets=(WRONG_PASSWORD, RAR_PASSWORD))
        self.assertEqual("output_exists_review_required", conflict["code"])
        self.assertEqual(existing_files, {path: path.read_bytes() for path in existing.iterdir()})

        progress = self.root / "rar-failure.jsonl"
        data = self.cli(archive, "rar-failure", "--password-env", VARIABLE, expected=20, env=env,
                        progress=str(progress), secrets=(WRONG_PASSWORD, RAR_PASSWORD))
        self.assertEqual(("content_blocked", "password_exhausted", False),
                         (data["error_class"], data["error_reason_code"], data["retryable"]))
        self.assert_stats(data, cli_env=(1, 1))
        self.assertFalse((self.root / "rar-failure").exists())
        self.assertEqual(original, hashlib.sha256(archive.read_bytes()).hexdigest())

        unlocked = self.cli(archive, "rar-success", "--password-env", VARIABLE,
                            env=dict(self.env, **{VARIABLE: RAR_PASSWORD}), secrets=(RAR_PASSWORD,))
        self.assert_stats(unlocked, cli_env=(1, 1))
        self.assert_delivery(unlocked, self.root / "rar-success")
        self.assertEqual(original, hashlib.sha256(archive.read_bytes()).hexdigest())

    def test_cleanup_on_exception_after_copy_fallback_and_partial_writes(self):
        archive = self.source / "M4172.png"
        archive.write_bytes(ENCRYPTED_RAR)
        output = self.root / "missing-parent" / "failed"
        result = self.root / "crash.json"
        stdout, stderr = StringIO(), StringIO()

        def fail_after_writing(_service, staged, **kwargs):
            self.assertFalse(archive.samefile(staged))
            self.assertEqual(ENCRYPTED_RAR, staged.read_bytes())
            failed = staged.parent / "M4172_extracted"
            (failed / "empty_directory").mkdir(parents=True)
            (failed / "zero.jpg").touch()
            (failed / "truncated.jpg").write_bytes(b"out")
            raise OSError(errno.EIO, "synthetic extraction crash")

        with (
            patch.dict(os.environ, self.env, clear=True),
            patch("pan_machine.link_input", return_value=False),
            patch.object(GameArchiveService, "execute_task", fail_after_writing),
            redirect_stdout(stdout), redirect_stderr(stderr),
        ):
            rc = pan_machine.main(["--input", str(archive), "--output", str(output),
                                   "--result", str(result), "--progress-jsonl", "-"])
        self.assertEqual(10, rc)
        self.assertEqual("io_error", json.loads(stdout.getvalue())["error_reason_code"])
        self.assertEqual("FAILED", json.loads(stderr.getvalue().splitlines()[-1])["stage"])
        self.assertEqual(ENCRYPTED_RAR, archive.read_bytes())
        self.assertFalse(output.parent.exists())
        self.assertFalse(list(self.root.glob(".gam-work-*")))

    def test_readonly_source_survives_workspace_cleanup_with_original_attributes(self):
        archive = self.source / "M4172.png"
        archive.write_bytes(ENCRYPTED_RAR)
        archive.chmod(stat.S_IREAD)
        self.addCleanup(archive.chmod, stat.S_IREAD | stat.S_IWRITE)
        baseline = archive.stat()
        request = {"files": [{"name": archive.name, "sha256": hashlib.sha256(ENCRYPTED_RAR).hexdigest()}]}
        with pan_machine.extraction_workspace(self.root / "output") as (work, links):
            pan_machine.stage_inputs([archive], request, work, links)
            staged = work / archive.name
            self.assertEqual(ENCRYPTED_RAR, staged.read_bytes())
            if os.name == "nt":
                self.assertFalse(archive.samefile(staged))
        current = archive.stat()
        self.assertEqual((baseline.st_mode, baseline.st_nlink), (current.st_mode, current.st_nlink))
        self.assertEqual(getattr(baseline, "st_file_attributes", None),
                         getattr(current, "st_file_attributes", None))
        self.assertEqual(ENCRYPTED_RAR, archive.read_bytes())
        self.assertFalse(work.exists())

    def test_result_publication_conflict_rolls_back_owned_output(self):
        archive = self.make_archive("demo.7z")
        collision = self.root / "collision.json"
        stdout, stderr = StringIO(), StringIO()
        publish_result = pan_machine.write_new_result

        def compete(path, data):
            self.assertTrue((self.root / "collision" / ".gam-owned").is_file())
            path.write_bytes(b"another process's result")
            publish_result(path, data)

        with (
            patch.dict(os.environ, self.env, clear=True),
            patch("pan_machine.write_new_result", side_effect=compete),
            redirect_stdout(stdout), redirect_stderr(stderr),
        ):
            rc = pan_machine.main(self.command(archive, "collision"))
        self.assertEqual(10, rc)
        self.assertEqual("result_exists_review_required", json.loads(stdout.getvalue())["code"])
        self.assertEqual("FAILED", json.loads(stderr.getvalue().splitlines()[-1])["stage"])
        self.assertFalse((self.root / "collision").exists())
        self.assertEqual(b"another process's result", collision.read_bytes())
        self.assertFalse(list(self.root.glob(".gam-work-*")))

    def test_stego_and_saved_and_folder_sources_share_counts_without_exposing_passwords(self):
        archive = self.make_archive("locked.7z", ENV_PASSWORD)
        stego_password = "synthetic STEGO transport credential"
        saved_password = "synthetic saved-library credential"
        folder_password = "synthetic folder credential 92"
        cover = self.source / "cover.png"
        cover.write_bytes(seal("inner.7z", archive.read_bytes(), password=stego_password))
        (self.source / folder_password).mkdir()
        env = dict(self.env, GAM_STEGO_PASSWORDS=stego_password, **{VARIABLE: ENV_PASSWORD})
        stdout, stderr = StringIO(), StringIO()
        with (
            patch.dict(os.environ, env, clear=True),
            patch("password.session_store.SessionPasswordStore.candidates",
                  return_value=[PasswordCandidate(saved_password, PasswordSource.SAVED)]),
            redirect_stdout(stdout), redirect_stderr(stderr),
        ):
            rc = pan_machine.main(self.command(cover, "stego", "--password-env", VARIABLE))
        self.assertEqual(0, rc, stdout.getvalue())
        data = json.loads(stdout.getvalue())
        self.assert_stats(data, cli_env=(1, 1), empty_folder=(1, 0), saved=(1, 0), stego=(1, 1))
        self.assert_delivery(data, self.root / "stego")
        diagnostics = [stdout.getvalue(), stderr.getvalue(), (self.root / "stego.json").read_text()]
        diagnostics.extend(path.read_text(encoding="utf-8") for path in (self.root / "stego").rglob("*.log"))
        for password in (ENV_PASSWORD, stego_password, saved_password, folder_password):
            self.assertFalse(any(password in raw for raw in diagnostics))

    def test_dry_run_and_member_selection_accept_cli_passwords(self):
        archive = self.make_archive("locked.7z", ENV_PASSWORD)
        env = dict(self.env, **{VARIABLE: f"{WRONG_PASSWORD}\n{ENV_PASSWORD}"})
        report = self.cli(archive, "capacity", "--dry-run", "--password-env", VARIABLE,
                          "--no-auto-empty-folder-passwords", env=env,
                          secrets=(ENV_PASSWORD, WRONG_PASSWORD))
        self.assert_stats(report, cli_env=(2, 2))
        self.assertFalse((self.root / "capacity").exists())
        members = self.root / "members.txt"
        members.write_text("payload.txt\n", encoding="utf-8")
        selected = self.cli(archive, "selected", "--members-file", str(members),
                            "--password-env", VARIABLE, env=env, secrets=(ENV_PASSWORD, WRONG_PASSWORD))
        self.assert_stats(selected, cli_env=(2, 2))
        self.assert_delivery(selected, self.root / "selected")
