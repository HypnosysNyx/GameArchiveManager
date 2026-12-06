"""Offscreen Qt6 GUI verification tests for the PySide6 Fluent desktop app."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtWidgets import QApplication
    from gui import qt_theme
    from gui.qt_app import GameArchiveMainWindow
    from gui.qt_dialogs import ContentSelectionDialog, PasswordPromptDialog, SettingsDialog
    from extractor.extractor_models import ExtractionStatus
    from recovery.manual import ManualPasswordAction, ManualPasswordRequest

    HAS_PYSIDE6 = True
except ImportError:
    HAS_PYSIDE6 = False


@unittest.skipUnless(HAS_PYSIDE6, "PySide6 is required for Qt6 GUI tests")
class QtGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_theme_tokens_and_stylesheet_for_light_and_dark(self) -> None:
        for mode in ("light", "dark", "auto"):
            qss = qt_theme.build_stylesheet(mode)
            self.assertIn("QFrame#DropZone", qss)
            self.assertIn("QPushButton#PrimaryButton", qss)

    def test_main_window_builds_switches_theme_language_and_preview(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            sample = Path(tmp) / "sample_disguised.mp4"
            sample.write_bytes(b"0" * 2048)

            win = GameArchiveMainWindow(config_path=cfg)
            win.show()
            self.app.processEvents()

            self.assertEqual(win.windowTitle(), "GameArchiveManager")
            self.assertTrue(win.drop_zone.acceptDrops())

            win.set_selected_path(str(sample))
            self.app.processEvents()
            self.assertEqual(win.preview_name.text(), "sample_disguised.mp4")
            self.assertIn("MP4", win.preview_badge.text())

            win.set_theme_mode("dark")
            self.assertEqual(win.theme_mode, "dark")
            win.toggle_language()
            self.assertEqual(win.language, "en")
            self.assertEqual(win.action_btn.text(), "Start Smart Extraction")

            # Toggle collapsible diagnostics drawer
            self.assertFalse(win.log_viewer.isVisible())
            win._toggle_details()
            self.app.processEvents()
            self.assertTrue(win.log_viewer.isVisible())

            win.close()

    def test_password_prompt_and_settings_dialog_construct_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            req = ManualPasswordRequest(
                archive_path=Path(tmp) / "movie.mp4",
                archive_format="RAR",
                status=ExtractionStatus.PASSWORD_REQUIRED,
                automatic_attempt_count=1,
                manual_attempt_count=0,
                composite_stage="EMBEDDED_VALIDATION",
            )
            prompt = PasswordPromptDialog(req, language="zh_CN")
            prompt.password_edit.setText("demo-secret")
            prompt._submit()
            resp = prompt.response()
            self.assertEqual(resp.action, ManualPasswordAction.INPUT_PASSWORD)
            self.assertEqual(resp.password, "demo-secret")

            settings_dlg = SettingsDialog(cfg, language="zh_CN")
            settings_dlg.number_spins["extraction_timeout_seconds"].setValue(600)
            settings_dlg._save()
            self.assertTrue(cfg.exists())

            class _FakeUnit:
                def __init__(self, p: Path) -> None:
                    self.content_root = p

            sel = ContentSelectionDialog([_FakeUnit(Path(tmp) / "GameA"), _FakeUnit(Path(tmp) / "GameB")])
            sel._confirm()
            self.assertEqual(sel.selected_indices, [0, 1])


if __name__ == "__main__":
    unittest.main()
