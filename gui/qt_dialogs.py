"""Modern Qt6 dialogs for passwords, password library, settings, and root selection."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from gui import settings_panel
from password.session_store import PasswordStoreError, SessionPasswordStore
from recovery.manual import ManualPasswordAction, ManualPasswordRequest, ManualPasswordResponse


class PasswordPromptDialog(QDialog):
    """Modal password prompt supporting reveal toggle, skip, and cancel."""

    def __init__(
        self,
        request: ManualPasswordRequest,
        *,
        language: str = "zh_CN",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.language = language
        self._action = ManualPasswordAction.SKIP_ARCHIVE
        self._password = ""
        is_en = language == "en"

        self.setWindowTitle("Password required" if is_en else "需要解压密码")
        self.setModal(True)
        self.setMinimumWidth(440)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 18)
        layout.setSpacing(12)

        title = QLabel(
            f"Archive requires password: {request.archive_path.name}"
            if is_en
            else f"压缩包需要密码：{request.archive_path.name}"
        )
        title.setObjectName("SectionTitle")
        title.setWordWrap(True)
        layout.addWidget(title)

        detail_text = (
            f"Format: {request.archive_format or 'UNKNOWN'} · Status: {request.status.value} · "
            f"Auto attempts: {request.automatic_attempt_count}, Manual: {request.manual_attempt_count}"
            if is_en
            else f"格式：{request.archive_format or '未知'} · 状态：{request.status.value} · "
            f"自动尝试：{request.automatic_attempt_count} 次，手动：{request.manual_attempt_count} 次"
        )
        detail = QLabel(detail_text)
        detail.setObjectName("MutedText")
        detail.setWordWrap(True)
        layout.addWidget(detail)

        input_row = QHBoxLayout()
        input_row.setSpacing(8)
        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setPlaceholderText(
            "Enter password (never written to logs)" if is_en else "请输入密码（不会写入任何日志）"
        )
        self.password_edit.returnPressed.connect(self._submit)
        input_row.addWidget(self.password_edit, 1)

        self.reveal_btn = QPushButton("Show" if is_en else "显示")
        self.reveal_btn.setCheckable(True)
        self.reveal_btn.toggled.connect(self._toggle_reveal)
        input_row.addWidget(self.reveal_btn)
        layout.addLayout(input_row)

        hint = QLabel(
            "Tip: passwords are used in memory only and never printed in logs or reports."
            if is_en
            else "安全提示：密码仅在内存中使用，绝不写入日志、报告或历史记录。"
        )
        hint.setObjectName("MutedText")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        cancel_btn = QPushButton("Cancel task" if is_en else "取消整个任务")
        cancel_btn.clicked.connect(self._cancel_task)
        skip_btn = QPushButton("Skip archive" if is_en else "跳过此包")
        skip_btn.clicked.connect(self._skip)
        ok_btn = QPushButton("Unlock" if is_en else "确认解锁")
        ok_btn.setObjectName("PrimaryButton")
        ok_btn.setDefault(True)
        ok_btn.clicked.connect(self._submit)

        btn_row.addWidget(cancel_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(skip_btn)
        btn_row.addWidget(ok_btn)
        layout.addLayout(btn_row)

    def _toggle_reveal(self, checked: bool) -> None:
        self.password_edit.setEchoMode(
            QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
        )
        if self.language == "en":
            self.reveal_btn.setText("Hide" if checked else "Show")
        else:
            self.reveal_btn.setText("隐藏" if checked else "显示")

    def _submit(self) -> None:
        self._password = self.password_edit.text()
        self._action = ManualPasswordAction.INPUT_PASSWORD
        self.accept()

    def _skip(self) -> None:
        self._action = ManualPasswordAction.SKIP_ARCHIVE
        self.reject()

    def _cancel_task(self) -> None:
        self._action = ManualPasswordAction.CANCEL_TASK
        self.reject()

    def response(self) -> ManualPasswordResponse:
        return ManualPasswordResponse(action=self._action, password=self._password)


class PasswordLibraryDialog(QDialog):
    """Encrypted local password library manager with masked display and clipboard auto-clear."""

    MASK = "••••••••"

    def __init__(
        self,
        store: SessionPasswordStore,
        *,
        language: str = "zh_CN",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.store = store
        self.language = language
        self._is_en = language == "en"
        self._entries: list[str] = []
        self._revealed_index: int | None = None
        self._copied_secret: str | None = None

        self.setWindowTitle("Password Library" if self._is_en else "本机密码库")
        self.setMinimumSize(560, 440)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        header = QLabel("Local Encrypted Password Library" if self._is_en else "本机加密密码库")
        header.setObjectName("SectionTitle")
        layout.addWidget(header)

        subtitle = QLabel(
            "Stored locally using OS encryption (DPAPI / Secret Service). Never uploaded or logged."
            if self._is_en
            else "使用本机系统加密存储（Windows DPAPI / Linux Secret Service），不上传、不写日志。"
        )
        subtitle.setObjectName("MutedText")
        subtitle.setWordWrap(True)
        layout.addWidget(subtitle)

        # Add bar
        add_row = QHBoxLayout()
        add_row.setSpacing(8)
        self.new_entry_edit = QLineEdit()
        self.new_entry_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.new_entry_edit.setPlaceholderText(
            "Add a new password…" if self._is_en else "输入要保存的新密码…"
        )
        self.new_entry_edit.returnPressed.connect(self._add_password)
        add_row.addWidget(self.new_entry_edit, 1)

        add_btn = QPushButton("Add" if self._is_en else "添加")
        add_btn.setObjectName("PrimaryButton")
        add_btn.clicked.connect(self._add_password)
        add_row.addWidget(add_btn)
        layout.addLayout(add_row)

        # Search bar
        self.search_edit = QLineEdit()
        self.search_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.search_edit.setPlaceholderText(
            "Filter saved passwords (masked)…" if self._is_en else "筛选已保存密码（默认遮罩）…"
        )
        self.search_edit.textChanged.connect(self._refresh_list)
        layout.addWidget(self.search_edit)

        self.list_widget = QListWidget()
        self.list_widget.currentRowChanged.connect(self._on_selection_changed)
        layout.addWidget(self.list_widget, 1)

        self.status_label = QLabel("")
        self.status_label.setObjectName("MutedText")
        layout.addWidget(self.status_label)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.reveal_btn = QPushButton("Show / Hide" if self._is_en else "显示 / 隐藏")
        self.reveal_btn.clicked.connect(self._toggle_selected_reveal)
        self.copy_btn = QPushButton("Copy (20s clear)" if self._is_en else "复制（20秒自动清除）")
        self.copy_btn.clicked.connect(self._copy_selected)
        self.delete_btn = QPushButton("Delete" if self._is_en else "删除")
        self.delete_btn.clicked.connect(self._delete_selected)
        close_btn = QPushButton("Close" if self._is_en else "关闭")
        close_btn.clicked.connect(self.accept)

        actions.addWidget(self.reveal_btn)
        actions.addWidget(self.copy_btn)
        actions.addWidget(self.delete_btn)
        actions.addStretch(1)
        actions.addWidget(close_btn)
        layout.addLayout(actions)

        self._reload_from_store()

    def _reload_from_store(self) -> None:
        try:
            self._entries = list(self.store.saved_passwords())
        except PasswordStoreError as error:
            QMessageBox.critical(
                self,
                "Password Library Error" if self._is_en else "密码库读取失败",
                str(error),
            )
            self._entries = []
        self._revealed_index = None
        self._refresh_list()

    def _visible_indices(self) -> list[int]:
        query = self.search_edit.text()
        if not query:
            return list(range(len(self._entries)))
        return [i for i, pwd in enumerate(self._entries) if query in pwd]

    def _refresh_list(self) -> None:
        self.list_widget.clear()
        for idx in self._visible_indices():
            text = (
                self._entries[idx]
                if idx == self._revealed_index
                else f"#{idx + 1:02d}   {self.MASK}  ({len(self._entries[idx])} chars)"
            )
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, idx)
            self.list_widget.addItem(item)
        count = len(self._entries)
        self.status_label.setText(
            f"{count} saved password(s)" if self._is_en else f"共保存 {count} 条密码"
        )
        self._on_selection_changed(self.list_widget.currentRow())

    def _selected_real_index(self) -> int | None:
        item = self.list_widget.currentItem()
        if item is None:
            return None
        return item.data(Qt.ItemDataRole.UserRole)

    def _on_selection_changed(self, _row: int) -> None:
        has_sel = self._selected_real_index() is not None
        self.reveal_btn.setEnabled(has_sel)
        self.copy_btn.setEnabled(has_sel)
        self.delete_btn.setEnabled(has_sel)

    def _add_password(self) -> None:
        pwd = self.new_entry_edit.text()
        if not pwd:
            return
        if pwd in self._entries:
            self.status_label.setText(
                "Password already exists." if self._is_en else "该密码已存在于库中。"
            )
            return
        updated = self._entries + [pwd]
        try:
            self.store.replace_saved(updated)
        except PasswordStoreError as error:
            QMessageBox.critical(self, "Error", str(error))
            return
        self.new_entry_edit.clear()
        self._entries = updated
        self._revealed_index = None
        self._refresh_list()

    def _toggle_selected_reveal(self) -> None:
        idx = self._selected_real_index()
        if idx is None:
            return
        self._revealed_index = None if self._revealed_index == idx else idx
        self._refresh_list()

    def _copy_selected(self) -> None:
        idx = self._selected_real_index()
        if idx is None:
            return
        secret = self._entries[idx]
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(secret)
            self._copied_secret = secret
            QTimer.singleShot(20_000, self._clear_clipboard_if_unchanged)
            self.status_label.setText(
                "Copied. Clipboard will clear in 20s."
                if self._is_en
                else "已复制到剪贴板，20 秒后自动清除。"
            )

    def _clear_clipboard_if_unchanged(self) -> None:
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None and self._copied_secret and clipboard.text() == self._copied_secret:
            clipboard.clear()
        self._copied_secret = None

    def _delete_selected(self) -> None:
        idx = self._selected_real_index()
        if idx is None:
            return
        updated = [p for i, p in enumerate(self._entries) if i != idx]
        try:
            self.store.replace_saved(updated)
        except PasswordStoreError as error:
            QMessageBox.critical(self, "Error", str(error))
            return
        self._entries = updated
        self._revealed_index = None
        self._refresh_list()


class SettingsDialog(QDialog):
    """Grouped modern settings dialog backed by existing settings_panel helpers."""

    def __init__(
        self,
        config_path: Path,
        *,
        language: str = "zh_CN",
        on_open_library: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.config_path = config_path
        self.language = language
        self._is_en = language == "en"
        self._on_open_library = on_open_library

        resolved_path, self.values, self.load_status = settings_panel.load_form_state(config_path)

        self.setWindowTitle("Settings" if self._is_en else "设置")
        self.setMinimumSize(600, 560)

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(18, 18, 18, 16)
        root_layout.setSpacing(12)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(2, 2, 6, 2)
        body_layout.setSpacing(12)

        # Config path banner
        cfg_card = self._make_card(body_layout)
        cfg_title = QLabel(settings_panel.text(language, "config_path"))
        cfg_title.setObjectName("MutedText")
        cfg_card.addWidget(cfg_title)
        cfg_val = QLabel(str(resolved_path))
        cfg_val.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        cfg_val.setWordWrap(True)
        cfg_card.addWidget(cfg_val)
        if self.load_status in {"missing", "invalid"}:
            warn_key = "config_missing" if self.load_status == "missing" else "config_invalid"
            warn = QLabel(settings_panel.text(language, warn_key))
            warn.setObjectName("MutedText")
            warn.setWordWrap(True)
            cfg_card.addWidget(warn)

        # 1. Appearance & Language
        app_card = self._make_card(body_layout, settings_panel.text(language, "appearance"))
        app_form = QFormLayout()
        app_form.setSpacing(10)
        self.theme_combo = QComboBox()
        for key in ("auto", "light", "dark"):
            self.theme_combo.addItem(settings_panel.text(language, key), key)
        idx = self.theme_combo.findData(self.values.get("theme_mode", "auto"))
        if idx >= 0:
            self.theme_combo.setCurrentIndex(idx)
        app_form.addRow(settings_panel.text(language, "mode"), self.theme_combo)

        self.lang_combo = QComboBox()
        for key in ("zh_CN", "en"):
            self.lang_combo.addItem(settings_panel.text(language, key), key)
        idx = self.lang_combo.findData(self.values.get("ui_language", "zh_CN"))
        if idx >= 0:
            self.lang_combo.setCurrentIndex(idx)
        app_form.addRow(settings_panel.text(language, "language"), self.lang_combo)
        app_card.addLayout(app_form)

        # 2. Scan scope
        scope_card = self._make_card(body_layout, settings_panel.text(language, "scan_scope"))
        self.bool_checks: dict[str, QCheckBox] = {}
        for field in settings_panel.SCAN_FIELDS:
            cb = QCheckBox(settings_panel.field_label(language, field))
            cb.setChecked(bool(self.values.get(field, False)))
            scope_card.addWidget(cb)
            self.bool_checks[field] = cb

        # 3. Password library
        pwd_card = self._make_card(body_layout, settings_panel.text(language, "password_library"))
        for field in settings_panel.PASSWORD_FIELDS:
            cb = QCheckBox(settings_panel.field_label(language, field))
            cb.setChecked(bool(self.values.get(field, False)))
            pwd_card.addWidget(cb)
            self.bool_checks[field] = cb
        if self._on_open_library is not None:
            lib_btn = QPushButton(settings_panel.text(language, "password_manage"))
            lib_btn.clicked.connect(self._on_open_library)
            pwd_card.addWidget(lib_btn, alignment=Qt.AlignmentFlag.AlignLeft)

        # 4. External tools
        tool_card = self._make_card(body_layout, settings_panel.text(language, "tools"))
        tool_form = QFormLayout()
        tool_form.setSpacing(8)
        self.path_edits: dict[str, QLineEdit] = {}
        for field in settings_panel.PATH_FIELDS:
            row_w = QWidget()
            row_l = QHBoxLayout(row_w)
            row_l.setContentsMargins(0, 0, 0, 0)
            row_l.setSpacing(6)
            edit = QLineEdit(str(self.values.get(field, "") or ""))
            btn = QPushButton(settings_panel.text(language, "browse"))
            btn.clicked.connect(lambda _=False, e=edit: self._browse_tool(e))
            row_l.addWidget(edit, 1)
            row_l.addWidget(btn)
            tool_form.addRow(settings_panel.field_label(language, field), row_w)
            self.path_edits[field] = edit
        tool_card.addLayout(tool_form)

        # 5. Processing limits
        lim_card = self._make_card(body_layout, settings_panel.text(language, "limits"))
        lim_form = QFormLayout()
        lim_form.setSpacing(8)
        self.number_spins: dict[str, QSpinBox] = {}
        bounds = {
            "max_recursive_depth": (0, 200),
            "max_archive_tasks": (1, 100_000),
            "max_initial_archive_tasks": (1, 100_000),
            "max_embedded_candidates": (1, 500),
            "max_password_attempts": (0, 100),
            "extraction_timeout_seconds": (10, 86_400),
            "max_archive_size_mb": (1, 1_000_000),
        }
        for field in settings_panel.NUMBER_FIELDS:
            spin = QSpinBox()
            lo, hi = bounds.get(field, (0, 1_000_000))
            spin.setRange(lo, hi)
            try:
                spin.setValue(int(self.values.get(field, lo)))
            except (TypeError, ValueError):
                spin.setValue(lo)
            lim_form.addRow(settings_panel.field_label(language, field), spin)
            self.number_spins[field] = spin
        lim_card.addLayout(lim_form)

        body_layout.addStretch(1)
        scroll.setWidget(body)
        root_layout.addWidget(scroll, 1)

        footer = QHBoxLayout()
        footer.setSpacing(10)
        cancel_btn = QPushButton("Cancel" if self._is_en else "取消")
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("Save Settings" if self._is_en else "保存设置")
        save_btn.setObjectName("PrimaryButton")
        save_btn.clicked.connect(self._save)
        footer.addStretch(1)
        footer.addWidget(cancel_btn)
        footer.addWidget(save_btn)
        root_layout.addLayout(footer)

    @staticmethod
    def _make_card(parent_layout: QVBoxLayout, title: str | None = None) -> QVBoxLayout:
        card = QFrame()
        card.setObjectName("Card")
        inner = QVBoxLayout(card)
        inner.setContentsMargins(16, 14, 16, 14)
        inner.setSpacing(10)
        if title:
            lbl = QLabel(title)
            lbl.setObjectName("SectionTitle")
            inner.addWidget(lbl)
        parent_layout.addWidget(card)
        return inner

    def _browse_tool(self, target: QLineEdit) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "Select tool executable" if self._is_en else "选择工具可执行文件",
        )
        if chosen:
            target.setText(chosen)

    def _save(self) -> None:
        payload: dict[str, object] = {
            "theme_mode": self.theme_combo.currentData(),
            "ui_language": self.lang_combo.currentData(),
        }
        for field, cb in self.bool_checks.items():
            payload[field] = cb.isChecked()
        for field, edit in self.path_edits.items():
            payload[field] = edit.text().strip()
        for field, spin in self.number_spins.items():
            payload[field] = spin.value()

        try:
            warning = settings_panel.save_form_values(self.config_path, payload)
        except (OSError, UnicodeError):
            warning = settings_panel.text(self.language, "save_unsaved")
        if warning:
            QMessageBox.critical(
                self,
                settings_panel.text(self.language, "save_unsaved"),
                warning,
            )
            return
        self.saved_values = payload
        self.accept()


class ContentSelectionDialog(QDialog):
    """Allow users to choose which extracted game roots to deliver when ambiguous."""

    def __init__(
        self,
        units: list,
        *,
        language: str = "zh_CN",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._units = units
        self._is_en = language == "en"
        self.selected_indices: list[int] = []

        self.setWindowTitle(
            "Select content to deliver" if self._is_en else "选择要交付的内容目录"
        )
        self.setMinimumSize(520, 360)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        title = QLabel(
            "Multiple candidate roots were extracted. Choose which ones to deliver:"
            if self._is_en
            else "检测到多个候选内容目录，请勾选需要整理交付的项目："
        )
        title.setWordWrap(True)
        title.setObjectName("SectionTitle")
        layout.addWidget(title)

        self.list_widget = QListWidget()
        for idx, unit in enumerate(units):
            root_path = getattr(unit, "content_root", None) or getattr(unit, "path", str(unit))
            label = f"{Path(root_path).name}   —   {root_path}"
            item = QListWidgetItem(label)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            item.setData(Qt.ItemDataRole.UserRole, idx)
            self.list_widget.addItem(item)
        layout.addWidget(self.list_widget, 1)

        btn_row = QHBoxLayout()
        skip_btn = QPushButton("Skip delivery" if self._is_en else "暂不交付")
        skip_btn.clicked.connect(self.reject)
        ok_btn = QPushButton("Deliver selected" if self._is_en else "交付选中项")
        ok_btn.setObjectName("PrimaryButton")
        ok_btn.clicked.connect(self._confirm)
        btn_row.addStretch(1)
        btn_row.addWidget(skip_btn)
        btn_row.addWidget(ok_btn)
        layout.addLayout(btn_row)

    def _confirm(self) -> None:
        chosen: list[int] = []
        for row in range(self.list_widget.count()):
            item = self.list_widget.item(row)
            if item.checkState() == Qt.CheckState.Checked:
                chosen.append(int(item.data(Qt.ItemDataRole.UserRole)))
        self.selected_indices = chosen
        self.accept()
