"""Machine CLI regressions against native 7-Zip and isolated workspaces."""

import base64
from contextlib import ExitStack, redirect_stderr, redirect_stdout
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
from zipfile import ZipFile

import pan_machine
from application.app_service import GameArchiveService
from config.settings import Settings
from execution.models import ExtractionPlan
from extractor.attempt_workspace import AttemptWorkspace
from extractor.embedded_validator import EmbeddedValidator
from extractor.embedded_work import EmbeddedWork
from extractor.extractor_models import ExtractionResult, ExtractionStatus
from extractor.seven_zip import SevenZipExtractor
from history.storage import HistoryStorage
from organizer.models import ExtractionOutputSource
from organizer.output_organizer import OutputOrganizer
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

    def cli(self, source, label, *flags, expected=0, env=None, progress="-", persist=True, secrets=(),
            entrypoint="main.py"):
        process = subprocess.run(
            [sys.executable, "-B", str(ROOT / entrypoint),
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
        self.assertNotIn("files", data)
        self.assertNotIn("manifest", data)
        if persist:
            full = json.loads((self.root / f"{label}.json").read_text(encoding="utf-8"))
            self.assertEqual(data, pan_machine.stdout_summary(full))
            data = full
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

    def test_review_late_result_conflict_preserves_public_directory_and_foreign_file(self):
        archive = self.make_archive("demo.7z")
        result = self.root / "collision.json"
        output = self.root / "collision"
        foreign = output / "foreign.txt"
        publish_sidecar = pan_machine.publish_sidecar

        def compete(temporary, path, previous):
            if path == result:
                self.assertTrue((output / ".gam-owned").is_file())
                foreign.write_bytes(b"written by another process")
                path.write_bytes(b"another process's result")
            publish_sidecar(temporary, path, previous)

        with patch("pan_machine.publish_sidecar", side_effect=compete):
            rc, data, events = self.in_process(self.command(archive, "collision"))
        self.assertEqual(10, rc)
        self.assertEqual("result_exists_review_required", data["code"])
        self.assertEqual("FAILED", events[-1]["stage"])
        self.assertEqual(b"written by another process", foreign.read_bytes())
        self.assertEqual(PAYLOAD, (output / "demo" / "payload.txt").read_bytes())
        self.assertEqual(b"another process's result", result.read_bytes())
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
        data = json.loads((self.root / "stego.json").read_text(encoding="utf-8"))
        self.assertEqual(json.loads(stdout.getvalue()), pan_machine.stdout_summary(data))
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

    def make_tree_archive(self, name, top, files, *, password=None):
        build = self.root / "build" / name
        for relative, content in files.items():
            target = build / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        archive = self.source / name
        flags = [f"-p{password}"] if password else []
        subprocess.run([self.seven_zip, "a", "-t7z", "-mx=0", *flags, str(archive), top],
                       cwd=build, check=True, capture_output=True, timeout=30)
        return archive

    def test_password_retry_delivers_one_compact_chinese_game_tree(self):
        game = "【PC】Leviathan"
        wrapper = f"M4172/{game}/{game.upper()}/{game}"
        expected = {f"{game}/Leviathan.exe": PAYLOAD, f"{game}/assets/level.dat": b"one level"}
        archive = self.make_tree_archive(
            "M4172.7z", "M4172",
            {f"{wrapper}/{relative.split('/', 1)[1]}": value for relative, value in expected.items()},
            password=ENV_PASSWORD,
        )
        original = archive.read_bytes()
        data = self.cli(archive, "game", "--password-env", VARIABLE,
                        env=dict(self.env, **{VARIABLE: f"{WRONG_PASSWORD}\n{ENV_PASSWORD}"}),
                        secrets=(WRONG_PASSWORD, ENV_PASSWORD))
        self.assert_stats(data, cli_env=(2, 2))
        output = self.root / "game"
        self.assertEqual([str(output / game)], data["output_paths"])
        self.assertEqual(expected, {
            path.relative_to(output).as_posix(): path.read_bytes()
            for filename in data["files"] for path in [Path(filename)]
        })
        disk_files = {path.relative_to(output).as_posix() for path in output.rglob("*") if path.is_file()}
        self.assertEqual(set(expected), {
            name for name in disk_files
            if not name.startswith("logs/") and name not in {".gam-owned", "history.json", "history.json.lock"}
        })
        self.assertFalse((output / "input").exists())
        self.assertFalse(list(output.rglob("*_password_attempt_*")))
        self.assertEqual(original, archive.read_bytes())

    def test_compaction_preserves_siblings_and_case_insensitive_collisions(self):
        self.make_tree_archive("outer.7z", "outer", {"outer/Game/Game/start.exe": b"one"})
        self.make_tree_archive("other.7z", "gAmE", {"gAmE/other.exe": b"two"})
        self.make_tree_archive("mixed.7z", "Project", {
            "Project/Project/main.exe": b"three",
            "Project/README.txt": b"four",
        })
        data = self.cli(self.source, "collisions")
        output = self.root / "collisions"
        files = map(Path, data["files"])
        self.assertEqual({
            "outer/Game/Game/start.exe": b"one",
            "gAmE/other.exe": b"two",
            "Project/Project/main.exe": b"three",
            "Project/README.txt": b"four",
        }, {path.relative_to(output).as_posix(): path.read_bytes() for path in files})

    def test_nested_encrypted_archive_attempts_preserve_only_outer_and_inner_user_files(self):
        inner = self.make_tree_archive(
            "inner.7z", "Game", {"Game/Game/play.exe": PAYLOAD}, password=ENV_PASSWORD,
        )
        outer = self.source / "outer.zip"
        with ZipFile(outer, "w") as bundle:
            bundle.write(inner, "Container/inner.7z")
            bundle.writestr("Container/installation.txt", b"keep the outer instructions")
        data = self.cli(outer, "nested", "--password-env", VARIABLE,
                        env=dict(self.env, **{VARIABLE: f"{WRONG_PASSWORD}\n{ENV_PASSWORD}"}),
                        secrets=(WRONG_PASSWORD, ENV_PASSWORD))
        output = self.root / "nested"
        contents = {Path(filename).name: Path(filename).read_bytes() for filename in data["files"]}
        self.assertEqual({"installation.txt": b"keep the outer instructions", "play.exe": PAYLOAD}, contents)
        self.assertEqual(2, data["file_count"])
        self.assertEqual(2, len(data["files"]))
        self.assert_stats(data, cli_env=(2, 2))
        self.assertFalse(list(output.rglob("*_password_attempt_*")))
        self.assertFalse(list(output.rglob("inner.7z")))

    def test_fast_recovery_validates_file_sizes_with_existing_result(self):
        archive = self.make_archive("quick.7z")
        data = self.cli(archive, "recover", "--fast-verify")
        original_result = (self.root / "recover.json").read_bytes()
        repeat = self.cli(archive, "recover", "--skip-file-hashes")
        self.assertEqual(data, repeat)
        delivered, = map(Path, data["files"])
        delivered.write_bytes(PAYLOAD + b"changed size")
        process = subprocess.run([sys.executable, "-B", str(ROOT / "main.py"),
                                  *self.command(archive, "recover", "--fast-verify")],
                                 cwd=self.root, env=self.env, capture_output=True, text=True, timeout=40)
        self.assertEqual(10, process.returncode)
        self.assertEqual("output_changed", json.loads(process.stdout)["code"])
        self.assertEqual(original_result, (self.root / "recover.json").read_bytes())

    def test_repeated_wrappers_shorten_a_member_path_that_exceeds_260_characters(self):
        game = "【PC】" + "LongGameName" * 4
        member = "/".join(["carrier", *([game] * 5), "start.exe"])
        self.assertGreater(len(str(self.root / member)), 260)
        archive = self.make_tree_archive("carrier.7z", "carrier", {member: PAYLOAD})
        data = self.cli(archive, "short", "--fast-verify")
        self.assertEqual([str(self.root / "short" / game / "start.exe")], data["files"])
        self.assertLess(len(data["files"][0]), 260)

    def test_large_delivery_stdout_is_bounded_and_fast_mode_skips_file_reads_for_hashing(self):
        files = {f"Game/content/{index:04d}.dat": f"file {index}\n".encode() for index in range(340)}
        archive = self.make_tree_archive("large.7z", "Game", files)
        for label, flags in (("strong", ()), ("quick", ("--skip-file-hashes",))):
            with self.subTest(label=label):
                stdout, stderr = StringIO(), StringIO()
                fast = bool(flags)
                input_digest = pan_machine.digest
                digested_outputs = []

                def trace_digest(path):
                    if path.suffix == ".dat":
                        digested_outputs.append(path)
                    return input_digest(path)

                with (
                    patch.dict(os.environ, self.env, clear=True),
                    patch("pan_machine.digest", side_effect=trace_digest),
                    patch.object(OutputOrganizer, "_file_fingerprint", side_effect=(
                        AssertionError("Fast verification hashed an output")
                        if fast else OutputOrganizer._file_fingerprint
                    )),
                    redirect_stdout(stdout), redirect_stderr(stderr),
                ):
                    rc = pan_machine.main(self.command(archive, label, *flags))
                self.assertEqual(0, rc, stdout.getvalue())
                summary = json.loads(stdout.getvalue())
                full = json.loads((self.root / f"{label}.json").read_text(encoding="utf-8"))
                self.assertLess(len(stdout.getvalue().encode("utf-8")), 2048)
                self.assertNotIn("files", summary)
                self.assertNotIn("manifest", summary)
                self.assertNotIn("sha256", stdout.getvalue())
                self.assertEqual((340, sum(map(len, files.values()))),
                                 (summary["file_count"], summary["total_bytes"]))
                self.assertEqual(fast, summary["fast_verify"])
                self.assertEqual(340 if fast else 0, summary["file_hashes_skipped"])
                self.assertEqual(0 if fast else 340, len(digested_outputs))
                self.assertEqual(340, len(full["manifest"]))
                self.assertTrue(all(("sha256" in item) == (not fast) for item in full["manifest"]))
                self.assertEqual(str(self.root / f"{label}.json"), summary["result_path"])

    def test_result_and_progress_replace_regular_files_but_preserve_nonempty_output(self):
        archive = self.make_archive("protected.7z", ENV_PASSWORD)
        result, progress = self.root / "rerun.json", self.root / "rerun.jsonl"
        result.write_text("earlier result", encoding="utf-8")
        progress.write_text("earlier progress\n", encoding="utf-8")
        env = dict(self.env, **{VARIABLE: ENV_PASSWORD})
        output = self.root / "rerun"
        output.mkdir()
        existing = output / "keep.txt"
        existing.write_bytes(b"already here")
        command = [sys.executable, "-B", str(ROOT / "main.py"),
                   *self.command(archive, "rerun", "--password-env", VARIABLE, progress=str(progress))]
        blocked = subprocess.run(command, cwd=self.root, env=env, capture_output=True, text=True, timeout=40)
        self.assertEqual(10, blocked.returncode, blocked.stdout)
        self.assertEqual("earlier result", result.read_text(encoding="utf-8"))
        self.assertEqual(b"already here", existing.read_bytes())
        self.assertEqual([existing], list(output.iterdir()))
        output.rename(self.root / "preserved")
        success = self.cli(archive, "rerun", "--password-env", VARIABLE, "--fast-verify",
                           env=env, progress=str(progress), secrets=(ENV_PASSWORD,))
        self.assertTrue(success["fast_verify"])
        self.assertEqual(1, success["file_hashes_skipped"])
        self.assertNotIn("earlier progress", progress.read_text(encoding="utf-8"))
        self.assertEqual(b"already here", (self.root / "preserved" / "keep.txt").read_bytes())

    def test_progress_alias_of_source_or_result_is_rejected_without_overwrite(self):
        archive = self.make_archive("source.7z")
        original = archive.read_bytes()
        link = self.root / "linked.jsonl"
        os.link(archive, link)
        result = self.root / "alias.json"
        result.write_text("keep result", encoding="utf-8")
        for progress in (link, result):
            with self.subTest(path=progress.name):
                process = subprocess.run(
                    [sys.executable, "-B", str(ROOT / "main.py"),
                     *self.command(archive, "alias", progress=str(progress))],
                    cwd=self.root, env=self.env, capture_output=True, text=True, timeout=40,
                )
                self.assertEqual(20, process.returncode)
                self.assertEqual("unsafe_progress_path", json.loads(process.stdout)["code"])
        self.assertEqual("keep result", result.read_text(encoding="utf-8"))
        self.assertEqual(original, archive.read_bytes())
        self.assertEqual(original, link.read_bytes())

    def in_process(self, flags, env=None):
        stdout, stderr = StringIO(), StringIO()
        with (
            patch.dict(os.environ, self.env if env is None else env, clear=True),
            redirect_stdout(stdout), redirect_stderr(stderr),
        ):
            rc = pan_machine.main(flags)
        return rc, json.loads(stdout.getvalue()), [json.loads(line) for line in stderr.getvalue().splitlines()]

    def test_review_destination_appearing_after_check_is_never_replaced(self):
        if sys.platform != "linux" and os.name != "nt":
            self.skipTest("Exclusive directory rename is exercised on Linux and Windows")
        publish = self.root / "publish"
        publish.mkdir()
        (publish / "marker").touch()
        output = self.root / "late-output"
        lexists = os.path.lexists

        def appear(path):
            if Path(path) == output and not lexists(path):
                output.mkdir()
                return False
            return lexists(path)

        with ExitStack() as rollback, patch("pan_machine.os.path.lexists", side_effect=appear):
            with self.assertRaisesRegex(pan_machine.MachineError, "output_exists_review_required"):
                pan_machine.publish_delivery(publish, output, rollback)
        self.assertEqual([], list(output.iterdir()))
        self.assertTrue((publish / "marker").is_file())

    def test_review_dry_run_refuses_a_secret_in_the_raw_member_list(self):
        secret = "synthetic-confidential-member"
        archive = self.source / "capacity.zip"
        with ZipFile(archive, "w") as bundle:
            bundle.writestr(f"prefix-{secret}-suffix.txt", PAYLOAD)
        self.cli(archive, "sensitive", "--dry-run", "--password-env", VARIABLE, expected=20,
                 env=dict(self.env, **{VARIABLE: secret}), persist=False, secrets=(secret,))

    def test_review_password_file_ignores_schema_collisions_but_checks_dynamic_paths(self):
        passwords = self.root / "candidates.dat"
        passwords.write_text("123\nok\nstatus\nsuccess\nverified_extraction\n", encoding="utf-8")
        archive = self.make_archive("ordinary.7z", "123")
        data = self.cli(archive, "short-values", "--password-file", str(passwords))
        self.assertEqual("verified_extraction", data["code"])
        self.assert_delivery(data, self.root / "short-values")

        pan_machine.require_secret_free(
            {"status": "success", "code": "verified_extraction",
             "error_class": "ok", "manifest": [{"path": "payload.txt", "sha256": "123" + "a" * 61}],
             "request": {"options": {"members_sha256": "123" + "b" * 61, "fast_verify": True}}},
            {"status", "success", "verified_extraction", "ok", "a", "123", ""},
        )
        with self.assertRaisesRegex(pan_machine.SensitiveResult, "sensitive_result"):
            pan_machine.require_secret_free({"request": {"options": {"root": "123/file.txt"}}}, {"123"})

        exposed = self.source / "layout.zip"
        with ZipFile(exposed, "w") as bundle:
            bundle.writestr("ok/file.txt", PAYLOAD)
        for label, flags in (("blocked-inspection", ("--dry-run",)), ("blocked-delivery", ())):
            with self.subTest(flags=flags):
                refused = self.cli(exposed, label, "--password-file", str(passwords), *flags,
                                   expected=20, persist=False)
                self.assertEqual("sensitive_result", refused["code"])
                self.assertFalse((self.root / label).exists())

    def test_review_full_result_screening_runs_before_any_delivery_is_published(self):
        archive = self.make_archive("ordinary.7z")
        secret = "synthetic-hidden-finding"
        execute = pan_machine.execute

        def inject_finding(*args, **kwargs):
            data = execute(*args, **kwargs)
            data["wrapped_media_verification"] = [{"findings": [{"path": f"prefix-{secret}.mp4"}]}]
            return data

        with patch("pan_machine.execute", side_effect=inject_finding):
            rc, data, events = self.in_process(
                self.command(archive, "hidden-finding", "--password-env", VARIABLE),
                env=dict(self.env, **{VARIABLE: secret}),
            )
        self.assertEqual(20, rc)
        self.assertEqual("sensitive_result", data["code"])
        self.assertEqual("FAILED", events[-1]["stage"])
        self.assertFalse(secret in json.dumps([data, events]), "Credential escaped")
        self.assertFalse((self.root / "hidden-finding.json").exists())
        self.assertFalse((self.root / "hidden-finding").exists())

    def test_review_recovery_refuses_secret_in_saved_paths_and_extra_fields(self):
        archive = self.make_archive("demo.7z")
        secret = "synthetic-hidden-recovery"
        for label, location in (("path", "manifest"), ("hidden", "extra"), ("status", "nested-status")):
            with self.subTest(location=location):
                data = self.cli(archive, label)
                if location == "manifest":
                    old = Path(data["files"][0])
                    new = old.with_name(f"{secret}-member.txt")
                    old.rename(new)
                    data["files"][0] = str(new)
                    data["manifest"][0]["path"] = str(new)
                elif location == "nested-status":
                    data["extra"] = [{"status": f"prefix-{secret}-suffix"}]
                else:
                    data["extra"] = {"nested": [f"prefix-{secret}-suffix"]}
                result = self.root / f"{label}.json"
                result.write_text(json.dumps(data), encoding="utf-8")
                old_bytes = result.read_bytes()
                process = subprocess.run(
                    [sys.executable, "-B", str(ROOT / "main.py"),
                     *self.command(archive, label, "--password-env", VARIABLE)],
                    cwd=self.root, env=dict(self.env, **{VARIABLE: secret}),
                    capture_output=True, text=True, timeout=40,
                )
                self.assertFalse(secret in process.stdout + process.stderr, "Credential escaped")
                self.assertEqual(20, process.returncode)
                self.assertEqual("sensitive_result", json.loads(process.stdout)["code"])
                self.assertEqual(old_bytes, result.read_bytes())

    def test_review_precommit_fsync_failure_never_exposes_output(self):
        archive = self.make_archive("demo.7z")
        output = self.root / "uncommitted"
        during_sync = []

        def fail_before_commit(fd):
            during_sync.append(output.exists())
            raise OSError(errno.EIO, "injected precommit fsync failure")

        # Keep 7-Zip and the service's own history fsync outside this injection.
        real_execute = pan_machine.execute
        with ExitStack() as stack:
            def arm_after_extraction(*args, **kwargs):
                data = real_execute(*args, **kwargs)
                stack.enter_context(patch("pan_machine.os.fsync", side_effect=fail_before_commit))
                return data

            stack.enter_context(patch("pan_machine.execute", side_effect=arm_after_extraction))
            rc, data, _ = self.in_process(self.command(archive, "uncommitted"))
        self.assertEqual([False], during_sync)
        self.assertEqual(10, rc)
        self.assertEqual("io_error", data["error_reason_code"])
        self.assertFalse(output.exists())
        self.assertFalse((self.root / "uncommitted.json").exists())

    @unittest.skipUnless(os.name == "posix", "Directory fsync is performed on POSIX")
    def test_review_postcommit_directory_fsync_failure_does_not_erase_delivery(self):
        archive = self.make_archive("demo.7z")
        result = self.root / "committed.json"
        calls = []
        fsync = os.fsync

        def fail_after_commit(fd):
            if result.is_file() and stat.S_ISDIR(os.fstat(fd).st_mode):
                calls.append(True)
                raise OSError(errno.EIO, "injected directory fsync failure")
            fsync(fd)

        with patch("pan_machine.os.fsync", side_effect=fail_after_commit):
            rc, data, _ = self.in_process(self.command(archive, "committed"))
        self.assertEqual([True], calls)
        self.assertEqual(0, rc)
        self.assertEqual("success", data["status"])
        full = json.loads(result.read_text(encoding="utf-8"))
        self.assertEqual(PAYLOAD, Path(full["files"][0]).read_bytes())

    def test_review_broken_terminal_stream_does_not_reverse_success_or_retry_write(self):
        archive = self.make_archive("demo.7z")
        attempts = []
        write_event = pan_machine.write_event

        def broken(stream, event):
            if event["event"] == "finished":
                attempts.append(event["status"])
                raise BrokenPipeError(errno.EPIPE, "injected terminal frame failure")
            write_event(stream, event)

        with patch("pan_machine.write_event", side_effect=broken):
            rc, data, events = self.in_process(self.command(archive, "broken-progress"))
        self.assertEqual(["completed"], attempts)
        self.assertEqual(0, rc)
        self.assertEqual("success", data["status"])
        self.assertFalse(any(event["event"] == "finished" for event in events))
        full = json.loads((self.root / "broken-progress.json").read_text(encoding="utf-8"))
        self.assertEqual(PAYLOAD, Path(full["files"][0]).read_bytes())

    def test_review_broken_intermediate_stream_does_not_abort_delivery(self):
        archive = self.make_archive("demo.7z")
        attempted = []

        def broken(stream, event):
            attempted.append(event["event"])
            raise BrokenPipeError(errno.EPIPE, "injected intermediate frame failure")

        with patch("pan_machine.write_event", side_effect=broken):
            rc, data, events = self.in_process(self.command(archive, "broken-stream"))
        self.assertEqual(0, rc)
        self.assertEqual("success", data["status"])
        self.assertEqual(1, len(attempted))
        self.assertNotEqual("finished", attempted[0])
        self.assertEqual([], events)
        full = json.loads((self.root / "broken-stream.json").read_text(encoding="utf-8"))
        self.assertEqual(PAYLOAD, Path(full["files"][0]).read_bytes())

    def test_review_external_process_environment_is_sanitized_and_restored(self):
        archive = self.make_archive("inner.7z", ENV_PASSWORD)
        stego = "synthetic separate transport credential"
        cover = self.source / "covered.png"
        cover.write_bytes(seal("inside.7z", archive.read_bytes(), password=stego))
        env = dict(self.env, **{VARIABLE: ENV_PASSWORD, "GAM_STEGO_PASSWORDS": stego})
        names = [VARIABLE, "GAM_STEGO_PASSWORDS"]
        observed = []
        restored = []
        popen = subprocess.Popen

        def observe(command, *args, **kwargs):
            if Path(command[0]).name.casefold() == Path(self.seven_zip).name.casefold():
                with popen([sys.executable, "-B", "-c",
                            "import os,sys;print(sum(k in os.environ for k in sys.argv[1:]))",
                            *names], stdout=subprocess.PIPE, env=kwargs.get("env")) as probe:
                    observed.append(probe.communicate(timeout=15)[0])
            return popen(command, *args, **kwargs)

        with patch("subprocess.Popen", side_effect=observe):
            stdout, stderr = StringIO(), StringIO()
            with patch.dict(os.environ, env, clear=True), redirect_stdout(stdout), redirect_stderr(stderr):
                rc = pan_machine.main(self.command(cover, "isolated", "--password-env", VARIABLE))
                restored.extend(os.environ.get(name) == env[name] for name in names)
        self.assertEqual(0, rc)
        self.assertTrue(observed)
        self.assertTrue(all(value.strip() == b"0" for value in observed), "Child inherited credential keys")
        self.assertEqual([True, True], restored)
        full = json.loads((self.root / "isolated.json").read_text(encoding="utf-8"))
        self.assertEqual(PAYLOAD, Path(full["files"][0]).read_bytes())

    def test_review_locked_workspace_does_not_replace_password_exhaustion(self):
        archive = self.make_archive("locked.7z", ENV_PASSWORD)
        env = dict(self.env, **{VARIABLE: WRONG_PASSWORD})
        cleanup = pan_machine.remove_owned_tree
        blocked = []

        def locked(path):
            if path.name.startswith(".gam-work-"):
                blocked.append(path)
                raise PermissionError(errno.EACCES, "injected workspace cleanup failure")
            cleanup(path)

        try:
            with patch("pan_machine.remove_owned_tree", side_effect=locked):
                rc, data, events = self.in_process(
                    self.command(archive, "locked-work", "--password-env", VARIABLE), env=env,
                )
            self.assertTrue(blocked)
            self.assertEqual(20, rc)
            self.assertEqual("password_exhausted", data["error_reason_code"])
            self.assertEqual("password_exhausted", events[-1]["error_reason_code"])
            self.assertTrue(any(event["event"] == "warning" and event["stage"] == "CLEANUP"
                                for event in events[:-1]))
        finally:
            for path in blocked:
                cleanup(path)

    def test_review_single_file_collision_verifies_copy_under_suffixed_directory(self):
        source = self.source / "movie.txt"
        source.write_bytes(PAYLOAD)
        output = self.root / "delivery"
        occupied = output / "movie"
        occupied.mkdir(parents=True)
        (occupied / "keep.txt").write_bytes(b"already present")
        organizer = OutputOrganizer(delivery_directory=output)
        roots, _ = organizer.resolve_and_organize(
            self.source, [ExtractionOutputSource(source)],
            selection_callback=lambda units: range(len(units)),
        )
        delivered, = roots
        self.assertEqual(output / "movie_2", delivered.final_output_path)
        self.assertEqual(PAYLOAD, (output / "movie_2" / "movie.txt").read_bytes())
        self.assertEqual(b"already present", (occupied / "keep.txt").read_bytes())

    @unittest.skipUnless(sys.platform == "linux", "Linux FICLONE")
    def test_review_staging_attempts_cow_before_hard_link(self):
        from cleanup.staging import link_input

        source = self.source / "clone-source"
        source.write_bytes(PAYLOAD)
        cloned = self.root / "clone"
        fallback = self.root / "link"

        def emulate_clone(destination_fd, request, source_fd):
            self.assertEqual(0x40049409, request)
            os.write(destination_fd, os.read(source_fd, len(PAYLOAD)))

        import fcntl
        with patch.object(fcntl, "ioctl", side_effect=emulate_clone) as clone:
            self.assertTrue(link_input(source, cloned, 0))
        self.assertEqual(1, clone.call_count)
        self.assertFalse(source.samefile(cloned))
        self.assertEqual(PAYLOAD, cloned.read_bytes())
        with patch.object(fcntl, "ioctl", side_effect=OSError(errno.EOPNOTSUPP, "unsupported")):
            self.assertTrue(link_input(source, fallback, 0))
        self.assertTrue(source.samefile(fallback))

    def test_layout_flag_preserves_archive_nesting_without_staging_wrappers(self):
        archive = self.make_tree_archive("layout.7z", "Game", {"Game/Game/Game/play.exe": PAYLOAD})
        for entrypoint in ("main.py", "pan_machine.py"):
            for flags in ((), ("--flatten-nested-dirs",), ("--no-flatten-nested-dirs",)):
                with self.subTest(entrypoint=entrypoint, flags=flags):
                    preserve = flags == ("--no-flatten-nested-dirs",)
                    label = f"{Path(entrypoint).stem}-{len(flags)}-{int(preserve)}"
                    data = self.cli(archive, label, *flags, entrypoint=entrypoint)
                    output = self.root / label
                    expected = "Game/Game/Game/play.exe" if preserve else "Game/play.exe"
                    self.assertEqual([str(output / expected)], data["files"])
                    self.assertEqual(PAYLOAD, (output / expected).read_bytes())
                    self.assertFalse((output / "input").exists())
                    self.assertFalse(list(output.rglob(".gam-attempt-*")))
                    layout = data["request"].get("options", {}).get("flatten_nested_dirs", True)
                    self.assertEqual(not preserve, layout)

    def test_recover_refuses_to_reuse_delivery_across_layout_modes(self):
        archive = self.make_tree_archive("layout.7z", "Game", {"Game/Game/Game/play.exe": PAYLOAD})
        for preserve in (False, True):
            with self.subTest(preserve=preserve):
                label = f"reuse-layout-{int(preserve)}"
                flags = ("--no-flatten-nested-dirs",) if preserve else ()
                original = self.cli(archive, label, *flags)
                before = (self.root / f"{label}.json").read_bytes()
                self.assertEqual(original, self.cli(archive, label, *flags, entrypoint="pan_machine.py"))
                switched = ("--flatten-nested-dirs",) if preserve else ("--no-flatten-nested-dirs",)
                rc, data, events = self.in_process(self.command(archive, label, *switched))
                self.assertEqual(10, rc)
                self.assertEqual("result_exists_review_required", data["code"])
                self.assertEqual("FAILED", events[-1]["stage"])
                self.assertEqual(before, (self.root / f"{label}.json").read_bytes())
                delivered, = map(Path, original["files"])
                self.assertEqual(PAYLOAD, delivered.read_bytes())

    def test_failed_password_zero_byte_outputs_cannot_enter_successful_delivery(self):
        archive = self.make_tree_archive("M4172.7z", "Game", {
            "Game/M4172.jpg": PAYLOAD,
            "Game/legit_empty.txt": b"",
        }, password=ENV_PASSWORD)
        source_hash = hashlib.sha256(archive.read_bytes()).digest()
        extract = SevenZipExtractor.extract
        failed_outputs = []

        def extract_with_stale_fixture(extractor, plan, password=None, **options):
            if password == ENV_PASSWORD:
                self.assertTrue(failed_outputs)
                self.assertTrue(all(not os.path.lexists(path) for path in failed_outputs))
                self.assertNotIn(plan.output_path, failed_outputs)
            result = extract(extractor, plan, password=password, **options)
            if password == WRONG_PASSWORD:
                self.assertIs(result.status, ExtractionStatus.WRONG_PASSWORD)
                failed_outputs.append(plan.output_path)
                (plan.output_path / "M4172.jpg").write_bytes(b"")
                (plan.output_path / "failed_empty.txt").touch()
            return result

        env = dict(self.env, **{VARIABLE: f"{WRONG_PASSWORD}\n{ENV_PASSWORD}"})
        with patch.object(SevenZipExtractor, "extract", extract_with_stale_fixture):
            rc, summary, events = self.in_process(
                self.command(archive, "isolated-success", "--password-env", VARIABLE), env=env,
            )
        self.assertEqual(0, rc, summary)
        self.assertEqual("COMPLETED", events[-1]["stage"])
        self.assert_stats(summary, cli_env=(2, 2))
        self.assertEqual(1, len(failed_outputs))
        output = self.root / "isolated-success"
        self.assertEqual(PAYLOAD, (output / "Game" / "M4172.jpg").read_bytes())
        self.assertEqual(b"", (output / "Game" / "legit_empty.txt").read_bytes())
        manifest = json.loads((self.root / "isolated-success.json").read_text(encoding="utf-8"))["manifest"]
        self.assertEqual({"M4172.jpg": len(PAYLOAD), "legit_empty.txt": 0},
                         {Path(file["path"]).name: file["size"] for file in manifest})
        self.assertFalse(list(output.rglob("*_password_attempt_*")))
        self.assertFalse(list(output.rglob(".gam-attempt-*")))
        self.assertFalse(list(output.rglob("failed_empty.txt")))
        self.assertFalse(list(self.root.glob(".gam-work-*")))
        self.assertEqual(source_hash, hashlib.sha256(archive.read_bytes()).digest())

    def test_attempt_workspace_rejects_existing_non_directory_and_foreign_result(self):
        plan = ExtractionPlan(self.source / "fixture.zip", "ZIP", ToolName.SEVEN_ZIP,
                              self.source / "extracted")
        foreign = self.root / "outside"
        foreign.mkdir()
        marker = foreign / "keep.txt"
        marker.write_bytes(PAYLOAD)
        attempts = AttemptWorkspace(self.fail)

        def replace_result_path(active):
            return ExtractionResult(True, "fixture", foreign, status=ExtractionStatus.SUCCESS)

        def create_file_instead_of_directory(active):
            active.output_path.touch()
            return ExtractionResult(True, "fixture", active.output_path, status=ExtractionStatus.SUCCESS)

        def create_link_instead_of_directory(active):
            active.output_path.symlink_to(foreign, target_is_directory=True)
            return ExtractionResult(True, "fixture", active.output_path, status=ExtractionStatus.SUCCESS)

        adapters = [replace_result_path, create_file_instead_of_directory]
        if os.name != "nt":
            adapters.append(create_link_instead_of_directory)
        for adapter in adapters:
            with self.subTest(adapter=adapter.__name__):
                result = attempts.run(adapter, plan)
                self.assertIs(ExtractionStatus.FAILED, result.status)
                self.assertIsNone(result.output_path)
                self.assertFalse(list(self.source.glob(".gam-attempt-*")))
        self.assertEqual(PAYLOAD, marker.read_bytes())

    def test_service_cleans_empty_attempt_wrappers_after_successful_delivery(self):
        archive = self.make_archive("direct.7z")
        with patch.dict(os.environ, self.env, clear=True):
            service = GameArchiveService(
                settings=Settings(seven_zip_path=Path(self.seven_zip)),
                history_storage=HistoryStorage(self.runtime / "direct-history.json"),
                log_directory=self.runtime / "logs",
            )
            report = service.execute_task(archive)
        self.assertFalse(report.failure_details)
        self.assertFalse(report.residual_internal_directories)
        delivered, = report.output_paths
        self.assertEqual(PAYLOAD, (Path(delivered) / "payload.txt").read_bytes())
        self.assertFalse(list(self.source.glob(".gam-attempt-*")))

    def test_embedded_validator_rejects_unlisted_file_after_native_crc_pass(self):
        archive = self.source / "carved.zip"
        with ZipFile(archive, "w") as fixture:
            fixture.writestr("payload.txt", PAYLOAD)
            fixture.writestr("legit_empty.txt", b"")
        plan = ExtractionPlan(archive, "ZIP", ToolName.SEVEN_ZIP, self.root / "validated")
        with patch.dict(os.environ, self.env, clear=True):
            service = GameArchiveService(settings=Settings(seven_zip_path=Path(self.seven_zip)))
            coordinator = service.task_executor.coordinator
            work = EmbeddedWork(disk_reserve_bytes=0)
            validator = EmbeddedValidator(coordinator, work)
            attempts = AttemptWorkspace(self.fail)
            clean = attempts.run(validator, plan)
            self.assertIs(ExtractionStatus.SUCCESS, clean.status)
            self.assertEqual(b"", (clean.output_path / "legit_empty.txt").read_bytes())
            attempts.close()

            run = work.run
            added = []

            def inject_unlisted(command, *args, **kwargs):
                code, text = run(command, *args, **kwargs)
                if command[1] == "x" and code == 0:
                    target = next(Path(arg[2:]) for arg in command if arg.startswith("-o"))
                    (target / "unlisted.txt").touch()
                    added.append(target)
                return code, text

            with patch.object(work, "run", side_effect=inject_unlisted):
                invalid = attempts.run(validator, plan)
            self.assertEqual(1, len(added))
            self.assertIs(ExtractionStatus.FAILED, invalid.status)
            self.assertIsNone(invalid.output_path)
            self.assertEqual("corrupt_archive", invalid.error_reason_code)
            self.assertEqual("OUTPUT_MANIFEST_MISMATCH", invalid.stage_diagnostics[-1].error_type)
            self.assertFalse(added[0].parent.exists())
