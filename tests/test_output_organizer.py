"""Regression tests for controlled final-content-root selection."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from organizer.models import ExtractionOutputSource
from organizer.output_organizer import OutputOrganizer


class OutputOrganizerRootTests(unittest.TestCase):
    def _organize(
        self, task_root: Path, physical: Path, archive: Path
    ):
        return OutputOrganizer().organize_with_details(
            task_root,
            [ExtractionOutputSource(physical, archive)],
        )[0]

    def test_embedded_and_archive_stem_wrappers_are_removed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            task = Path(temp_dir)
            physical = task / "PC14191_embedded_extracted_password_attempt_1"
            logical = physical / "PC14191"
            content = logical / "【PC】Hail Dicktator"
            content.mkdir(parents=True)
            (content / "game.exe").write_bytes(b"game")

            result = self._organize(
                task, physical, task / "PC14191_embedded.rar"
            )

            self.assertEqual(result.physical_pipeline_output_path, physical.resolve())
            self.assertEqual(result.logical_output_root, logical.resolve())
            self.assertEqual(result.final_content_root, content.resolve())
            self.assertEqual(
                result.final_output_path,
                (task / "【PC】Hail Dicktator").resolve(),
            )
            self.assertFalse((task / "GameArchive_Output").exists())
            self.assertTrue((result.final_output_path / "game.exe").is_file())

    def test_normal_archive_removes_only_recorded_output_wrapper(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            task = Path(temp_dir)
            physical = task / "archive_extracted"
            content = physical / "game_folder"
            content.mkdir(parents=True)
            (content / "game.exe").write_bytes(b"game")

            result = self._organize(task, physical, task / "archive.zip")

            self.assertEqual(result.final_content_root, content.resolve())
            self.assertEqual(
                result.final_output_path,
                (task / "game_folder").resolve(),
            )
            self.assertFalse((task / "GameArchive_Output").exists())

    def test_user_game_data_structure_is_not_recursively_flattened(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            task = Path(temp_dir)
            physical = task / "game_extracted"
            game = physical / "Game"
            data = game / "Data"
            data.mkdir(parents=True)
            (data / "asset.bin").write_bytes(b"asset")

            result = self._organize(task, physical, task / "game.zip")

            self.assertEqual(result.final_content_root, game.resolve())
            self.assertTrue(
                (result.final_output_path / "Data" / "asset.bin").is_file()
            )
            self.assertFalse(
                (task / "Data").exists()
            )
            self.assertFalse((task / "GameArchive_Output").exists())

    def test_multiple_top_level_entries_are_kept_together(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            task = Path(temp_dir)
            physical = task / "game_extracted"
            (physical / "Data").mkdir(parents=True)
            (physical / "game.exe").write_bytes(b"game")
            (physical / "README.txt").write_text("read me", encoding="utf-8")

            result = self._organize(task, physical, task / "game.zip")

            self.assertEqual(result.final_content_root, physical.resolve())
            self.assertEqual(result.final_output_path.name, "game")
            self.assertTrue((result.final_output_path / "game.exe").is_file())
            self.assertTrue((result.final_output_path / "Data").is_dir())
            self.assertTrue((result.final_output_path / "README.txt").is_file())

    def test_same_size_copy_tampering_fails_delivery_verification(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            task = Path(temp_dir)
            physical = task / "archive_extracted"
            physical.mkdir()
            payload = physical / "note.txt"
            payload.write_bytes(b"original")
            organizer = OutputOrganizer()
            copy_candidate = organizer._copy_candidate

            def corrupt_copy(candidate, destination):
                copy_candidate(candidate, destination)
                (destination / payload.name).write_bytes(b"tampered")

            with patch.object(organizer, "_copy_candidate", side_effect=corrupt_copy):
                with self.assertRaisesRegex(OSError, "^Final output verification failed$"):
                    organizer.organize_with_details(
                        task, [ExtractionOutputSource(physical, task / "archive.zip")]
                    )

            self.assertEqual(payload.read_bytes(), b"original")

    def test_repeat_run_uses_unique_final_content_name(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            task = Path(temp_dir)
            physical = task / "PC14191_embedded_extracted"
            content = physical / "PC14191" / "【PC】Hail Dicktator"
            content.mkdir(parents=True)
            (content / "game.exe").write_bytes(b"game")
            source = ExtractionOutputSource(
                physical, task / "PC14191_embedded.rar"
            )
            organizer = OutputOrganizer()

            first = organizer.organize_with_details(task, [source])[0]
            second = organizer.organize_with_details(task, [source])[0]

            self.assertEqual(first.final_output_path.name, "【PC】Hail Dicktator")
            self.assertEqual(second.final_output_path.name, "【PC】Hail Dicktator_2")
            for result in (first, second):
                final_text = str(result.final_output_path).casefold()
                self.assertNotIn("_embedded_extracted", final_text)
                self.assertNotIn("password_attempt", final_text)


if __name__ == "__main__":
    unittest.main()
