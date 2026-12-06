"""Modern PySide6 (Qt6) Fluent desktop interface for GameArchiveManager."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent, QDropEvent
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

# Allow running ``python gui/qt_app.py`` directly.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from application.app_service import GameArchiveService
from application.runtime_paths import default_config_path
from gui import qt_theme, settings_panel
from gui.qt_dialogs import (
    ContentSelectionDialog,
    PasswordLibraryDialog,
    PasswordPromptDialog,
    SettingsDialog,
)
from password.session_store import PasswordStoreError, SessionPasswordStore
from recovery.manual import ManualPasswordAction, ManualPasswordRequest, ManualPasswordResponse


STRINGS: dict[str, dict[str, str]] = {
    "zh_CN": {
        "brand_subtitle": "本地安全解压 · 支持伪装 MP4 / 多层嵌套 / 分卷校验",
        "library": "密码库",
        "settings": "设置",
        "lang": "中/EN",
        "auto": "自动",
        "light": "浅色",
        "dark": "深色",
        "input_title": "资源输入",
        "drop_title": "拖拽压缩包、伪装 MP4 或文件夹到这里",
        "drop_hint": "ZIP · RAR · 7Z · LZ4 · 分卷 · 内嵌媒体包",
        "path_placeholder": "或粘贴本地路径 / 点击下方按钮选择…",
        "browse_archive": "选择压缩包",
        "browse_folder": "选择文件夹",
        "clear": "清除",
        "selected_empty": "尚未选择资源",
        "kind_folder": "文件夹",
        "kind_archive": "压缩包",
        "kind_file": "文件",
        "start": "开始智能解压",
        "cancel": "取消当前任务",
        "cancelling": "正在取消…",
        "status_title": "处理进度",
        "status_ready": "就绪 — 选择或拖入资源后点击开始",
        "status_preparing": "正在分析文件头与扫描结构…",
        "status_running": "正在{phase}{suffix}",
        "status_done": "任务已完成，文件已安全交付",
        "status_partial": "部分完成 — 请展开下方诊断明细查看",
        "status_failed": "未完成（{stage}）：{reason}",
        "status_cancelled": "任务已取消，源文件未受任何修改",
        "stage_prepare": "准备任务",
        "stage_extract": "解压归档",
        "stage_scan": "扫描内容",
        "stage_validate": "验证结果",
        "stage_deliver": "整理交付",
        "state_wait": "等待",
        "state_active": "进行中",
        "state_done": "已完成",
        "state_failed": "未完成",
        "open_output": "打开输出目录",
        "toggle_details_show": "展开运行明细 ▾",
        "toggle_details_hide": "收起运行明细 ▴",
        "select_first_title": "请先选择资源",
        "select_first_body": "请先拖入或选择一个压缩包 / 文件夹再开始解压。",
        "footer_note": "本地处理 · 绝不修改源文件 · 完整 CRC/SHA-256 校验 · 密码不写日志",
        "result_summary_ok": "成功 {ok} 个 · 失败 {fail} 个 · 交付状态：{delivery}",
    },
    "en": {
        "brand_subtitle": "Local safe extractor · Disguised MP4 / Nested / Split archives",
        "library": "Passwords",
        "settings": "Settings",
        "lang": "中/EN",
        "auto": "Auto",
        "light": "Light",
        "dark": "Dark",
        "input_title": "Resource Input",
        "drop_title": "Drop an archive, disguised MP4, or folder here",
        "drop_hint": "Supports ZIP · RAR · 7Z · LZ4 · Split volumes · Embedded media archives",
        "path_placeholder": "Or paste a local path / pick using the buttons below…",
        "browse_archive": "Choose Archive",
        "browse_folder": "Choose Folder",
        "clear": "Clear",
        "selected_empty": "No resource selected",
        "kind_folder": "Folder",
        "kind_archive": "Archive",
        "kind_file": "File",
        "start": "Start Smart Extraction",
        "cancel": "Cancel Task",
        "cancelling": "Cancelling…",
        "status_title": "Progress",
        "status_ready": "Ready — drop or select a resource to begin",
        "status_preparing": "Analyzing headers and scanning structure…",
        "status_running": "Processing {phase}{suffix}",
        "status_done": "Task completed — files safely delivered",
        "status_partial": "Partially completed — expand details below",
        "status_failed": "Failed ({stage}): {reason}",
        "status_cancelled": "Task cancelled. Source files are untouched.",
        "stage_prepare": "Prepare",
        "stage_extract": "Extract",
        "stage_scan": "Scan",
        "stage_validate": "Validate",
        "stage_deliver": "Deliver",
        "state_wait": "Waiting",
        "state_active": "Running",
        "state_done": "Done",
        "state_failed": "Failed",
        "open_output": "Open Output Folder",
        "toggle_details_show": "Show Run Details ▾",
        "toggle_details_hide": "Hide Run Details ▴",
        "select_first_title": "No resource selected",
        "select_first_body": "Please drop or select an archive or folder before starting.",
        "footer_note": "Local only · Source files preserved · Full CRC/SHA-256 checks · No password logs",
        "result_summary_ok": "Succeeded: {ok} · Failed: {fail} · Delivery: {delivery}",
    },
}

PHASE_KEYS = ("prepare", "extract", "scan", "validate", "deliver")


def _format_size(num_bytes: int) -> str:
    units = ("B", "KB", "MB", "GB", "TB")
    size = float(num_bytes)
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{num_bytes} B"


def _open_directory(path: Path) -> None:
    target = path if path.is_dir() else path.parent
    if not target.exists():
        return
    if sys.platform == "win32":
        os.startfile(str(target))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])


class DropZoneWidget(QFrame):
    """Interactive drag-and-drop card that accepts local files or folders."""

    pathDropped = Signal(str)
    clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("DropZone")
        self.setAcceptDrops(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumHeight(112)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setProperty("dragActive", False)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(4)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.icon_label = QLabel("📦")
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon_label.setStyleSheet("font-size: 22px;")
        layout.addWidget(self.icon_label)

        self.title_label = QLabel()
        self.title_label.setObjectName("DropTitle")
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title_label.setWordWrap(True)
        self.title_label.setMinimumWidth(0)
        self.title_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )
        layout.addWidget(self.title_label)

        self.hint_label = QLabel()
        self.hint_label.setObjectName("DropHint")
        self.hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint_label.setWordWrap(True)
        self.hint_label.setMinimumWidth(0)
        self.hint_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )
        layout.addWidget(self.hint_label)

    def _set_drag_active(self, active: bool) -> None:
        if self.property("dragActive") != active:
            self.setProperty("dragActive", active)
            self.style().unpolish(self)
            self.style().polish(self)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.isLocalFile():
                    event.acceptProposedAction()
                    self._set_drag_active(True)
                    return
        event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self._set_drag_active(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        self._set_drag_active(False)
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.isLocalFile():
                    local_path = url.toLocalFile()
                    if local_path:
                        self.pathDropped.emit(local_path)
                        event.acceptProposedAction()
                        return
        event.ignore()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class PhaseStepRow(QFrame):
    """Single stage row inside the 5-step extraction pipeline card."""

    def __init__(self, index: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.index = index
        self.setObjectName("PhaseRow")
        self.setProperty("phaseState", "wait")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 9, 12, 9)
        layout.setSpacing(10)

        self.badge = QLabel(f"{index + 1:02d}")
        self.badge.setObjectName("StepBadge")
        self.badge.setFixedSize(24, 24)
        self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.badge.setProperty("phaseState", "wait")
        layout.addWidget(self.badge)

        self.title_label = QLabel()
        self.title_label.setStyleSheet("font-weight: 600;")
        layout.addWidget(self.title_label, 1)

        self.state_label = QLabel()
        self.state_label.setObjectName("MutedText")
        layout.addWidget(self.state_label)

    def set_visual_state(self, state: str, state_text: str) -> None:
        marker = {
            "wait": f"{self.index + 1:02d}",
            "active": "●",
            "done": "✓",
            "failed": "!",
        }.get(state, f"{self.index + 1:02d}")
        self.badge.setText(marker)
        self.state_label.setText(state_text)
        for widget in (self, self.badge):
            if widget.property("phaseState") != state:
                widget.setProperty("phaseState", state)
                widget.style().unpolish(widget)
                widget.style().polish(widget)


class _WorkerBridge(QObject):
    """Thread-safe Qt signal bridge between background extraction and UI thread."""

    progress = Signal(str, str)  # phase_key, archive_name
    logLine = Signal(str)
    passwordRequested = Signal(object, object, object)  # request, event, box
    contentSelectionRequested = Signal(object, object, object)  # units, event, box
    finished = Signal(object)  # TaskReport
    crashed = Signal(str)


class GameArchiveMainWindow(QMainWindow):
    """Main desktop window with drag-and-drop, 5-stage progress, and diagnostics drawer."""

    def __init__(self, config_path: Path | None = None) -> None:
        super().__init__()
        self.config_path = config_path or default_config_path()
        loaded = settings_panel.load_form_values(self.config_path)
        self.theme_mode = str(loaded.get("theme_mode", "auto"))
        if self.theme_mode not in {"auto", "light", "dark"}:
            self.theme_mode = "auto"
        self.language = str(loaded.get("ui_language", "zh_CN"))
        if self.language not in STRINGS:
            self.language = "zh_CN"

        self._running = False
        self._cancel_event = threading.Event()
        self._active_phase: str | None = None
        self._last_output_path: Path | None = None
        self._verified_session_passwords: list[str] = []
        self._details_visible = False

        self.bridge = _WorkerBridge()
        self.bridge.progress.connect(self._on_progress)
        self.bridge.logLine.connect(self._append_log)
        self.bridge.passwordRequested.connect(self._on_password_requested)
        self.bridge.contentSelectionRequested.connect(self._on_content_selection_requested)
        self.bridge.finished.connect(self._on_task_finished)
        self.bridge.crashed.connect(self._on_task_crashed)

        self.setWindowTitle("GameArchiveManager")
        self.resize(780, 520)
        self.setMinimumSize(640, 460)

        self._build_ui()
        self.apply_theme()
        self.apply_language()

    def _t(self, key: str, **kwargs) -> str:
        text = STRINGS.get(self.language, STRINGS["zh_CN"]).get(key, key)
        return text.format(**kwargs) if kwargs else text

    def _build_ui(self) -> None:
        central = QWidget()
        central.setMinimumWidth(0)
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 12, 16, 10)
        root.setSpacing(10)

        # --- Top Header Bar ---
        header = QHBoxLayout()
        header.setSpacing(8)

        logo = QLabel("GA")
        logo.setObjectName("LogoBadge")
        logo.setFixedSize(34, 34)
        logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header.addWidget(logo)

        brand_col = QVBoxLayout()
        brand_col.setSpacing(0)
        brand_title = QLabel("GameArchiveManager")
        brand_title.setObjectName("BrandTitle")
        brand_title.setMinimumWidth(0)
        self.brand_subtitle = QLabel()
        self.brand_subtitle.setObjectName("BrandSubtitle")
        self.brand_subtitle.setMinimumWidth(0)
        self.brand_subtitle.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        brand_col.addWidget(brand_title)
        brand_col.addWidget(self.brand_subtitle)
        header.addLayout(brand_col, 1)

        self.library_btn = QPushButton()
        self.library_btn.setObjectName("GhostButton")
        self.library_btn.clicked.connect(self.open_password_library)
        header.addWidget(self.library_btn)

        self.settings_btn = QPushButton()
        self.settings_btn.setObjectName("GhostButton")
        self.settings_btn.clicked.connect(self.open_settings)
        header.addWidget(self.settings_btn)

        self.lang_btn = QPushButton()
        self.lang_btn.setObjectName("GhostButton")
        self.lang_btn.clicked.connect(self.toggle_language)
        header.addWidget(self.lang_btn)

        seg_frame = QFrame()
        seg_frame.setObjectName("SegmentGroup")
        seg_layout = QHBoxLayout(seg_frame)
        seg_layout.setContentsMargins(2, 2, 2, 2)
        seg_layout.setSpacing(2)
        self.theme_buttons: dict[str, QPushButton] = {}
        for mode_key in ("auto", "light", "dark"):
            btn = QPushButton()
            btn.setObjectName("SegmentButton")
            btn.clicked.connect(lambda _=False, m=mode_key: self.set_theme_mode(m))
            seg_layout.addWidget(btn)
            self.theme_buttons[mode_key] = btn
        header.addWidget(seg_frame)
        root.addLayout(header)

        # --- Main Two-Column Content ---
        content = QHBoxLayout()
        content.setSpacing(12)

        # Left Card: Input & DropZone
        left_card = QFrame()
        left_card.setObjectName("Card")
        left_card.setMinimumWidth(0)
        left_layout = QVBoxLayout(left_card)
        left_layout.setContentsMargins(14, 12, 14, 14)
        left_layout.setSpacing(9)

        self.input_title = QLabel()
        self.input_title.setObjectName("SectionTitle")
        left_layout.addWidget(self.input_title)

        self.drop_zone = DropZoneWidget()
        self.drop_zone.pathDropped.connect(self.set_selected_path)
        self.drop_zone.clicked.connect(self.browse_archive)
        left_layout.addWidget(self.drop_zone, 1)

        path_row = QHBoxLayout()
        path_row.setSpacing(6)
        self.path_edit = QLineEdit()
        self.path_edit.setMinimumWidth(0)
        self.path_edit.textChanged.connect(self._update_preview)
        path_row.addWidget(self.path_edit, 1)
        self.clear_btn = QPushButton()
        self.clear_btn.clicked.connect(lambda: self.path_edit.clear())
        path_row.addWidget(self.clear_btn)
        left_layout.addLayout(path_row)

        # Preview pill card
        preview_card = QFrame()
        preview_card.setObjectName("SubCard")
        preview_card.setMinimumWidth(0)
        preview_layout = QHBoxLayout(preview_card)
        preview_layout.setContentsMargins(10, 8, 10, 8)
        preview_layout.setSpacing(6)
        self.preview_name = QLabel()
        self.preview_name.setStyleSheet("font-weight: 600;")
        self.preview_name.setWordWrap(False)
        self.preview_name.setMinimumWidth(0)
        self.preview_name.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.preview_badge = QLabel()
        self.preview_badge.setObjectName("PillBadge")
        self.preview_badge.hide()
        self.empty_pwd_badge = QLabel()
        self.empty_pwd_badge.setObjectName("PillBadge")
        self.empty_pwd_badge.hide()
        preview_layout.addWidget(self.preview_name, 1)
        preview_layout.addWidget(self.empty_pwd_badge)
        preview_layout.addWidget(self.preview_badge)
        left_layout.addWidget(preview_card)

        browse_row = QHBoxLayout()
        browse_row.setSpacing(8)
        self.browse_archive_btn = QPushButton()
        self.browse_archive_btn.setMinimumWidth(0)
        self.browse_archive_btn.clicked.connect(self.browse_archive)
        self.browse_folder_btn = QPushButton()
        self.browse_folder_btn.setMinimumWidth(0)
        self.browse_folder_btn.clicked.connect(self.browse_folder)
        browse_row.addWidget(self.browse_archive_btn, 1)
        browse_row.addWidget(self.browse_folder_btn, 1)
        left_layout.addLayout(browse_row)

        self.action_btn = QPushButton()
        self.action_btn.setObjectName("PrimaryButton")
        self.action_btn.setMinimumHeight(40)
        self.action_btn.clicked.connect(self._on_primary_action)
        left_layout.addWidget(self.action_btn)

        # Right Card: Progress & Delivery
        right_card = QFrame()
        right_card.setObjectName("Card")
        right_card.setMinimumWidth(0)
        right_layout = QVBoxLayout(right_card)
        right_layout.setContentsMargins(14, 12, 14, 14)
        right_layout.setSpacing(8)

        right_header = QHBoxLayout()
        self.status_title = QLabel()
        self.status_title.setObjectName("SectionTitle")
        right_header.addWidget(self.status_title)
        right_header.addStretch(1)
        self.details_toggle_btn = QPushButton()
        self.details_toggle_btn.setObjectName("GhostButton")
        self.details_toggle_btn.clicked.connect(self._toggle_details)
        right_header.addWidget(self.details_toggle_btn)
        right_layout.addLayout(right_header)

        self.status_banner = QFrame()
        self.status_banner.setObjectName("StatusBanner")
        self.status_banner.setProperty("state", "idle")
        banner_l = QHBoxLayout(self.status_banner)
        banner_l.setContentsMargins(12, 10, 12, 10)
        banner_l.setSpacing(8)
        self.status_label = QLabel()
        self.status_label.setStyleSheet("font-weight: 600;")
        self.status_label.setWordWrap(True)
        banner_l.addWidget(self.status_label, 1)
        right_layout.addWidget(self.status_banner)

        self.phase_rows: dict[str, PhaseStepRow] = {}
        for idx, key in enumerate(PHASE_KEYS):
            row = PhaseStepRow(idx)
            right_layout.addWidget(row)
            self.phase_rows[key] = row

        # Delivery result bar (hidden until task finishes)
        self.result_card = QFrame()
        self.result_card.setObjectName("ResultCard")
        self.result_card.setProperty("failed", False)
        res_l = QHBoxLayout(self.result_card)
        res_l.setContentsMargins(12, 10, 12, 10)
        res_l.setSpacing(10)
        self.result_summary_label = QLabel()
        self.result_summary_label.setWordWrap(True)
        self.result_summary_label.setStyleSheet("font-weight: 600;")
        res_l.addWidget(self.result_summary_label, 1)
        self.open_output_btn = QPushButton()
        self.open_output_btn.setObjectName("SuccessButton")
        self.open_output_btn.clicked.connect(self._open_last_output)
        res_l.addWidget(self.open_output_btn)
        self.result_card.hide()
        right_layout.addWidget(self.result_card)

        # Collapsible diagnostics log viewer
        self.log_viewer = QPlainTextEdit()
        self.log_viewer.setObjectName("LogViewer")
        self.log_viewer.setReadOnly(True)
        self.log_viewer.setMaximumHeight(130)
        self.log_viewer.hide()
        right_layout.addWidget(self.log_viewer)

        right_layout.addStretch(1)

        content.addWidget(left_card, 11)
        content.addWidget(right_card, 10)
        root.addLayout(content, 1)

        # --- Footer ---
        self.footer_label = QLabel()
        self.footer_label.setObjectName("MutedText")
        self.footer_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.footer_label.setMinimumWidth(0)
        self.footer_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        root.addWidget(self.footer_label)

    # --- Theme & Language ---

    def apply_theme(self) -> None:
        qss = qt_theme.build_stylesheet(self.theme_mode)
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(qss)
        else:
            self.setStyleSheet(qss)
        for key, btn in self.theme_buttons.items():
            active = key == self.theme_mode
            btn.setProperty("active", active)
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def apply_language(self) -> None:
        self.brand_subtitle.setText(self._t("brand_subtitle"))
        self.library_btn.setText(self._t("library"))
        self.settings_btn.setText(self._t("settings"))
        self.lang_btn.setText(self._t("lang"))
        for key, btn in self.theme_buttons.items():
            btn.setText(self._t(key))
        self.input_title.setText(self._t("input_title"))
        self.drop_zone.title_label.setText(self._t("drop_title"))
        self.drop_zone.hint_label.setText(self._t("drop_hint"))
        self.path_edit.setPlaceholderText(self._t("path_placeholder"))
        self.browse_archive_btn.setText(self._t("browse_archive"))
        self.browse_folder_btn.setText(self._t("browse_folder"))
        self.clear_btn.setText(self._t("clear"))
        self.status_title.setText(self._t("status_title"))
        self.open_output_btn.setText(self._t("open_output"))
        self.footer_label.setText(self._t("footer_note"))
        self._refresh_details_toggle_text()
        self._refresh_action_button()
        for key, row in self.phase_rows.items():
            row.title_label.setText(self._t(f"stage_{key}"))
        if not self._running and self._active_phase is None:
            self._set_banner("idle", self._t("status_ready"))
            self._render_phases()
        self._update_preview()

    def set_theme_mode(self, mode: str) -> None:
        if mode not in {"auto", "light", "dark"}:
            return
        self.theme_mode = mode
        self.apply_theme()
        self._persist_ui_pref("theme_mode", mode)

    def toggle_language(self) -> None:
        self.language = "en" if self.language == "zh_CN" else "zh_CN"
        self.apply_language()
        self._persist_ui_pref("ui_language", self.language)

    def _persist_ui_pref(self, key: str, value: str) -> None:
        try:
            current = settings_panel.load_form_values(self.config_path)
            current[key] = value
            settings_panel.save_form_values(self.config_path, current)
        except Exception:
            pass

    # --- Input & Preview ---

    def set_selected_path(self, path_text: str) -> None:
        self.path_edit.setText(path_text.strip().strip('"'))

    def browse_archive(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            self._t("browse_archive"),
            "",
            "Archives & Media (*.zip *.rar *.7z *.lz4 *.001 *.mp4 *.mkv *.jpg *.png);;All Files (*)",
        )
        if chosen:
            self.set_selected_path(chosen)

    def browse_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, self._t("browse_folder"))
        if chosen:
            self.set_selected_path(chosen)

    @staticmethod
    def _count_empty_folder_passwords(path: Path) -> int:
        """Fast read-only count of immediate empty non-symlink folders (never reads names)."""
        target_dir = path if path.is_dir() else path.parent
        if not target_dir.is_dir():
            return 0
        count = 0
        try:
            for entry in target_dir.iterdir():
                if entry.is_symlink() or not entry.is_dir():
                    continue
                if hasattr(entry, "is_junction") and entry.is_junction():
                    continue
                try:
                    if next(entry.iterdir(), None) is None:
                        count += 1
                except OSError:
                    continue
        except OSError:
            return 0
        return count

    def _update_preview(self) -> None:
        raw = self.path_edit.text().strip().strip('"')
        if not raw:
            self.preview_name.setText(self._t("selected_empty"))
            self.preview_badge.hide()
            self.empty_pwd_badge.hide()
            return
        path = Path(raw).expanduser()
        self.preview_name.setText(path.name or raw)
        if path.is_dir():
            badge = self._t("kind_folder")
        elif path.is_file():
            ext = path.suffix.upper().lstrip(".")
            size_txt = _format_size(path.stat().st_size)
            badge = f"{ext or self._t('kind_file')} · {size_txt}"
        else:
            ext = path.suffix.upper().lstrip(".")
            badge = f"{self._t('kind_archive')} · {ext}" if ext else self._t("kind_file")
        self.preview_badge.setText(badge)
        self.preview_badge.show()

        empty_pwd_count = self._count_empty_folder_passwords(path)
        if empty_pwd_count > 0:
            self.empty_pwd_badge.setText(
                f"🔑 {empty_pwd_count} folder pwd"
                if self.language == "en"
                else f"🔑 空目录密码×{empty_pwd_count}"
            )
            self.empty_pwd_badge.show()
        else:
            self.empty_pwd_badge.hide()

    # --- Status & Phases ---

    def _set_banner(self, state: str, text: str) -> None:
        self.status_label.setText(text)
        if self.status_banner.property("state") != state:
            self.status_banner.setProperty("state", state)
            self.status_banner.style().unpolish(self.status_banner)
            self.status_banner.style().polish(self.status_banner)

    def _render_phases(self, *, done: bool = False, failed: bool = False) -> None:
        active_idx = PHASE_KEYS.index(self._active_phase) if self._active_phase in PHASE_KEYS else -1
        for idx, key in enumerate(PHASE_KEYS):
            row = self.phase_rows[key]
            if done:
                state = "done"
            elif failed and idx == active_idx:
                state = "failed"
            elif active_idx >= 0 and idx < active_idx:
                state = "done"
            elif idx == active_idx:
                state = "active"
            else:
                state = "wait"
            row.set_visual_state(state, self._t(f"state_{state}"))

    def _refresh_action_button(self) -> None:
        if self._running:
            self.action_btn.setObjectName("DangerButton")
            self.action_btn.setText(
                self._t("cancelling") if self._cancel_event.is_set() else self._t("cancel")
            )
        else:
            self.action_btn.setObjectName("PrimaryButton")
            self.action_btn.setText(self._t("start"))
        self.action_btn.style().unpolish(self.action_btn)
        self.action_btn.style().polish(self.action_btn)

    def _refresh_details_toggle_text(self) -> None:
        self.details_toggle_btn.setText(
            self._t("toggle_details_hide")
            if self._details_visible
            else self._t("toggle_details_show")
        )

    def _toggle_details(self) -> None:
        self._details_visible = not self._details_visible
        self.log_viewer.setVisible(self._details_visible)
        self._refresh_details_toggle_text()

    def _append_log(self, line: str) -> None:
        self.log_viewer.appendPlainText(line)

    # --- Task Execution ---

    def _on_primary_action(self) -> None:
        if self._running:
            self._cancel_event.set()
            self._refresh_action_button()
            self._append_log("[INFO] Cancellation requested by user.")
            return
        self.start_task()

    def start_task(self) -> None:
        raw = self.path_edit.text().strip().strip('"')
        if not raw:
            QMessageBox.information(
                self, self._t("select_first_title"), self._t("select_first_body")
            )
            return

        self._running = True
        self._cancel_event.clear()
        self._active_phase = "prepare"
        self._last_output_path = None
        self.result_card.hide()
        self.log_viewer.clear()
        self._append_log(f"[START] {raw}")
        self._set_banner("running", self._t("status_preparing"))
        self._render_phases()
        self._refresh_action_button()
        self._set_inputs_enabled(False)

        worker = threading.Thread(target=self._run_worker, args=(raw,), daemon=True)
        worker.start()

    def _set_inputs_enabled(self, enabled: bool) -> None:
        self.path_edit.setEnabled(enabled)
        self.browse_archive_btn.setEnabled(enabled)
        self.browse_folder_btn.setEnabled(enabled)
        self.clear_btn.setEnabled(enabled)
        self.drop_zone.setAcceptDrops(enabled)

    def _run_worker(self, raw_path: str) -> None:
        try:
            service = GameArchiveService(config_path=self.config_path)
            if service.session_password_store is not None:
                for pwd in self._verified_session_passwords:
                    service.session_password_store.add_verified(pwd, persist=False)

            report = service.execute_task(
                raw_path,
                progress_callback=self._handle_service_progress,
                manual_password_callback=self._handle_manual_password,
                content_selection_callback=self._handle_content_selection,
                cancelled=self._cancel_event.is_set,
            )

            if service.session_password_store is not None:
                self._verified_session_passwords = (
                    service.session_password_store.verified_passwords()
                )
            self.bridge.finished.emit(report)
        except Exception as error:
            self.bridge.crashed.emit(f"{type(error).__name__}: {error}")

    def _handle_service_progress(self, event) -> None:
        raw_phase = str(getattr(event, "phase", "") or "").upper()
        if "EXTRACT" in raw_phase:
            key = "extract"
        elif "SCAN" in raw_phase:
            key = "scan"
        elif "VALID" in raw_phase:
            key = "validate"
        elif "DELIVER" in raw_phase or "ORGANIZ" in raw_phase:
            key = "deliver"
        else:
            key = "prepare"
        archive_path = getattr(event, "current_archive", None)
        name = Path(archive_path).name if archive_path else ""
        self.bridge.progress.emit(key, name)
        self.bridge.logLine.emit(f"[{key.upper()}] {name or raw_phase}")

    def _handle_manual_password(self, request: ManualPasswordRequest) -> ManualPasswordResponse:
        if self._cancel_event.is_set():
            return ManualPasswordResponse(action=ManualPasswordAction.CANCEL_TASK)
        done_event = threading.Event()
        box: list[ManualPasswordResponse] = []
        self.bridge.passwordRequested.emit(request, done_event, box)
        done_event.wait()
        return box[0] if box else ManualPasswordResponse(action=ManualPasswordAction.SKIP_ARCHIVE)

    def _handle_content_selection(self, units: list) -> list[int]:
        if self._cancel_event.is_set():
            return []
        done_event = threading.Event()
        box: list[list[int]] = []
        self.bridge.contentSelectionRequested.emit(units, done_event, box)
        done_event.wait()
        return box[0] if box else []

    def _on_progress(self, phase_key: str, name: str) -> None:
        self._active_phase = phase_key
        suffix = f" · {name}" if name else ""
        self._set_banner(
            "running",
            self._t("status_running", phase=self._t(f"stage_{phase_key}"), suffix=suffix),
        )
        self._render_phases()

    def _on_password_requested(self, request, done_event: threading.Event, box: list) -> None:
        dialog = PasswordPromptDialog(request, language=self.language, parent=self)
        dialog.exec()
        box.append(dialog.response())
        done_event.set()

    def _on_content_selection_requested(
        self, units: list, done_event: threading.Event, box: list
    ) -> None:
        dialog = ContentSelectionDialog(units, language=self.language, parent=self)
        if dialog.exec():
            box.append(dialog.selected_indices)
        else:
            box.append([])
        done_event.set()

    def _on_task_finished(self, report) -> None:
        self._running = False
        self._set_inputs_enabled(True)
        self._refresh_action_button()

        status = str(getattr(report, "task_status", "") or "")
        failed = int(getattr(report, "failed_count", 0) or 0)
        succeeded = int(getattr(report, "success_count", 0) or 0)
        delivery = str(getattr(report, "delivery_status", "") or "")
        outputs = list(getattr(report, "output_paths", []) or [])
        if outputs:
            self._last_output_path = Path(outputs[0])

        for err in getattr(report, "errors", []) or []:
            self._append_log(f"[ERROR] {err}")
        for out in outputs:
            self._append_log(f"[OUTPUT] {out}")
        self._append_log(
            f"[DONE] status={status} ok={succeeded} failed={failed} delivery={delivery}"
        )
        if summary := getattr(report, "summary", ""):
            self._append_log(summary)

        is_cancelled = status == "CANCELLED"
        is_failed = failed > 0 or status == "FAILED"
        if is_cancelled:
            self._set_banner("idle", self._t("status_cancelled"))
            self._render_phases(failed=True)
        elif not is_failed:
            self._set_banner("done", self._t("status_done"))
            self._render_phases(done=True)
        else:
            detail = next(iter(getattr(report, "failure_details", []) or []), None)
            stage = (
                getattr(detail, "stage", "")
                or getattr(report, "failure_stage", "")
                or "EXTRACTION"
            )
            reason = (
                getattr(detail, "reason", "")
                or getattr(report, "error_message", "")
                or self._t("status_partial")
            )
            self._set_banner("error", self._t("status_failed", stage=stage, reason=reason))
            self._render_phases(failed=True)

        self.result_summary_label.setText(
            self._t("result_summary_ok", ok=succeeded, fail=failed, delivery=delivery or "—")
        )
        self.result_card.setProperty("failed", is_failed)
        self.result_card.style().unpolish(self.result_card)
        self.result_card.style().polish(self.result_card)
        self.open_output_btn.setVisible(self._last_output_path is not None)
        self.result_card.show()

    def _on_task_crashed(self, error_text: str) -> None:
        self._running = False
        self._set_inputs_enabled(True)
        self._refresh_action_button()
        self._append_log(f"[CRASH] {error_text}")
        self._set_banner("error", self._t("status_failed", stage="RUNTIME", reason=error_text))
        self._render_phases(failed=True)

    def _open_last_output(self) -> None:
        if self._last_output_path is not None:
            _open_directory(self._last_output_path)

    # --- Dialogs ---

    def open_password_library(self) -> None:
        try:
            store = SessionPasswordStore()
        except PasswordStoreError as error:
            QMessageBox.critical(
                self,
                "Password Library Error" if self.language == "en" else "密码库不可用",
                str(error),
            )
            return
        dialog = PasswordLibraryDialog(store, language=self.language, parent=self)
        dialog.exec()

    def open_settings(self) -> None:
        dialog = SettingsDialog(
            self.config_path,
            language=self.language,
            on_open_library=self.open_password_library,
            parent=self,
        )
        if dialog.exec() and hasattr(dialog, "saved_values"):
            new_theme = str(dialog.saved_values.get("theme_mode", self.theme_mode))
            new_lang = str(dialog.saved_values.get("ui_language", self.language))
            self.theme_mode = new_theme
            self.language = new_lang
            self.apply_theme()
            self.apply_language()


def main() -> int:
    """Launch the modern PySide6 desktop application."""
    app = QApplication.instance() or QApplication(sys.argv)
    window = GameArchiveMainWindow()
    if len(sys.argv) > 1 and sys.argv[1].strip():
        window.set_selected_path(sys.argv[1])
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
