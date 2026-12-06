"""Modern Fluent-inspired Light/Dark design tokens and Qt stylesheet."""

from __future__ import annotations

import sys

from gui import theme as base_theme


def system_prefers_dark() -> bool:
    """Detect system dark mode across Windows, macOS, and Linux."""
    if sys.platform == "win32":
        return base_theme.system_prefers_dark()
    try:
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QGuiApplication

        app = QGuiApplication.instance()
        if app is not None and hasattr(app.styleHints(), "colorScheme"):
            return app.styleHints().colorScheme() == Qt.ColorScheme.Dark
    except Exception:
        pass
    return False


def resolve_mode(choice: str, prefers_dark: bool | None = None) -> str:
    """Resolve 'auto' | 'light' | 'dark' into 'light' or 'dark'."""
    if choice == "auto":
        dark = system_prefers_dark() if prefers_dark is None else prefers_dark
        return "dark" if dark else "light"
    if choice in {"light", "dark"}:
        return choice
    return "light"


TOKENS: dict[str, dict[str, str]] = {
    "light": {
        "bg": "#F4F6FA",
        "surface": "#FFFFFF",
        "surface_alt": "#F8FAFC",
        "surface_hover": "#EFF4FF",
        "border": "#E2E8F0",
        "border_strong": "#CBD5E1",
        "fg": "#0F172A",
        "fg_secondary": "#475569",
        "fg_muted": "#64748B",
        "accent": "#2563EB",
        "accent_hover": "#1D4ED8",
        "accent_pressed": "#1E40AF",
        "accent_soft": "#DBEAFE",
        "accent_fg": "#FFFFFF",
        "ok": "#059669",
        "ok_soft": "#D1FAE5",
        "ok_fg": "#065F46",
        "danger": "#DC2626",
        "danger_hover": "#B91C1C",
        "danger_soft": "#FEE2E2",
        "danger_fg": "#991B1B",
        "warn": "#D97706",
        "warn_soft": "#FEF3C7",
        "warn_fg": "#92400E",
        "input_bg": "#FFFFFF",
        "drop_bg": "#F8FAFF",
        "drop_border": "#93C5FD",
        "drop_active_bg": "#EFF6FF",
        "drop_active_border": "#2563EB",
        "log_bg": "#0F172A",
        "log_fg": "#E2E8F0",
        "scroll_handle": "#CBD5E1",
        "scroll_hover": "#94A3B8",
    },
    "dark": {
        "bg": "#0B1120",
        "surface": "#131C2E",
        "surface_alt": "#1A253A",
        "surface_hover": "#1E2D47",
        "border": "#24324B",
        "border_strong": "#334666",
        "fg": "#F1F5F9",
        "fg_secondary": "#CBD5E1",
        "fg_muted": "#94A3B8",
        "accent": "#38BDF8",
        "accent_hover": "#0EA5E9",
        "accent_pressed": "#0284C7",
        "accent_soft": "#0C2D48",
        "accent_fg": "#082F49",
        "ok": "#34D399",
        "ok_soft": "#063729",
        "ok_fg": "#6EE7B7",
        "danger": "#F87171",
        "danger_hover": "#EF4444",
        "danger_soft": "#3B1519",
        "danger_fg": "#FCA5A5",
        "warn": "#FBBF24",
        "warn_soft": "#3B2808",
        "warn_fg": "#FDE68A",
        "input_bg": "#0F172A",
        "drop_bg": "#111C30",
        "drop_border": "#2D4A73",
        "drop_active_bg": "#152844",
        "drop_active_border": "#38BDF8",
        "log_bg": "#070B14",
        "log_fg": "#CBD5E1",
        "scroll_handle": "#334155",
        "scroll_hover": "#475569",
    },
}


def get_tokens(mode: str) -> dict[str, str]:
    resolved = resolve_mode(mode)
    return TOKENS[resolved].copy()


def build_stylesheet(mode: str) -> str:
    """Return a clean, cohesive Fluent QSS stylesheet for the resolved mode."""
    t = get_tokens(mode)
    font_family = (
        '"Segoe UI Variable", "Segoe UI", "Microsoft YaHei UI", "PingFang SC", '
        '"Noto Sans CJK SC", "Inter", sans-serif'
    )
    return f"""
    QWidget {{
        font-family: {font_family};
        font-size: 13px;
        color: {t["fg"]};
        background-color: transparent;
    }}
    QMainWindow, QDialog {{
        background-color: {t["bg"]};
    }}
    QFrame#Card {{
        background-color: {t["surface"]};
        border: 1px solid {t["border"]};
        border-radius: 14px;
    }}
    QFrame#SubCard {{
        background-color: {t["surface_alt"]};
        border: 1px solid {t["border"]};
        border-radius: 10px;
    }}
    QFrame#DropZone {{
        background-color: {t["drop_bg"]};
        border: 2px dashed {t["drop_border"]};
        border-radius: 12px;
    }}
    QFrame#DropZone[dragActive="true"] {{
        background-color: {t["drop_active_bg"]};
        border: 2px solid {t["drop_active_border"]};
    }}
    QFrame#StatusBanner {{
        background-color: {t["surface_alt"]};
        border: 1px solid {t["border"]};
        border-radius: 10px;
    }}
    QFrame#StatusBanner[state="running"] {{
        background-color: {t["accent_soft"]};
        border: 1px solid {t["accent"]};
    }}
    QFrame#StatusBanner[state="done"] {{
        background-color: {t["ok_soft"]};
        border: 1px solid {t["ok"]};
    }}
    QFrame#StatusBanner[state="error"] {{
        background-color: {t["danger_soft"]};
        border: 1px solid {t["danger"]};
    }}
    QFrame#PhaseRow {{
        background-color: {t["surface_alt"]};
        border: 1px solid {t["border"]};
        border-radius: 10px;
    }}
    QFrame#PhaseRow[phaseState="active"] {{
        background-color: {t["accent_soft"]};
        border: 1px solid {t["accent"]};
    }}
    QFrame#PhaseRow[phaseState="done"] {{
        background-color: {t["surface_alt"]};
        border: 1px solid {t["ok"]};
    }}
    QFrame#PhaseRow[phaseState="failed"] {{
        background-color: {t["danger_soft"]};
        border: 1px solid {t["danger"]};
    }}
    QFrame#ResultCard {{
        background-color: {t["ok_soft"]};
        border: 1px solid {t["ok"]};
        border-radius: 10px;
    }}
    QFrame#ResultCard[failed="true"] {{
        background-color: {t["danger_soft"]};
        border: 1px solid {t["danger"]};
    }}
    QLabel#BrandTitle {{
        font-size: 18px;
        font-weight: 700;
        color: {t["fg"]};
    }}
    QLabel#BrandSubtitle {{
        font-size: 12px;
        color: {t["fg_muted"]};
    }}
    QLabel#LogoBadge {{
        background-color: {t["accent"]};
        color: {t["accent_fg"]};
        font-size: 15px;
        font-weight: 800;
        border-radius: 10px;
    }}
    QLabel#SectionTitle {{
        font-size: 15px;
        font-weight: 700;
        color: {t["fg"]};
    }}
    QLabel#MutedText {{
        font-size: 12px;
        color: {t["fg_muted"]};
    }}
    QLabel#DropTitle {{
        font-size: 14px;
        font-weight: 600;
        color: {t["fg"]};
    }}
    QLabel#DropHint {{
        font-size: 12px;
        color: {t["fg_muted"]};
    }}
    QLabel#PillBadge {{
        background-color: {t["accent_soft"]};
        color: {t["accent"]};
        border-radius: 9px;
        padding: 2px 8px;
        font-size: 11px;
        font-weight: 600;
    }}
    QLabel#StepBadge {{
        background-color: {t["surface"]};
        color: {t["fg_muted"]};
        border: 1px solid {t["border_strong"]};
        border-radius: 12px;
        font-size: 11px;
        font-weight: 700;
    }}
    QLabel#StepBadge[phaseState="active"] {{
        background-color: {t["accent"]};
        color: {t["accent_fg"]};
        border: none;
    }}
    QLabel#StepBadge[phaseState="done"] {{
        background-color: {t["ok"]};
        color: #FFFFFF;
        border: none;
    }}
    QLabel#StepBadge[phaseState="failed"] {{
        background-color: {t["danger"]};
        color: #FFFFFF;
        border: none;
    }}
    QLineEdit, QSpinBox, QComboBox {{
        background-color: {t["input_bg"]};
        color: {t["fg"]};
        border: 1px solid {t["border_strong"]};
        border-radius: 8px;
        padding: 7px 10px;
        selection-background-color: {t["accent"]};
        selection-color: {t["accent_fg"]};
    }}
    QLineEdit:focus, QSpinBox:focus, QComboBox:focus {{
        border: 1.5px solid {t["accent"]};
    }}
    QPushButton {{
        background-color: {t["surface"]};
        color: {t["fg"]};
        border: 1px solid {t["border_strong"]};
        border-radius: 8px;
        padding: 7px 14px;
        font-weight: 600;
    }}
    QPushButton:hover {{
        background-color: {t["surface_hover"]};
        border-color: {t["accent"]};
    }}
    QPushButton:pressed {{
        background-color: {t["accent_soft"]};
    }}
    QPushButton:disabled {{
        color: {t["fg_muted"]};
        background-color: {t["surface_alt"]};
        border-color: {t["border"]};
    }}
    QPushButton#PrimaryButton {{
        background-color: {t["accent"]};
        color: {t["accent_fg"]};
        border: none;
        border-radius: 10px;
        padding: 11px 18px;
        font-size: 14px;
        font-weight: 700;
    }}
    QPushButton#PrimaryButton:hover {{
        background-color: {t["accent_hover"]};
    }}
    QPushButton#PrimaryButton:pressed {{
        background-color: {t["accent_pressed"]};
    }}
    QPushButton#PrimaryButton:disabled {{
        background-color: {t["border_strong"]};
        color: {t["fg_muted"]};
    }}
    QPushButton#DangerButton {{
        background-color: {t["danger"]};
        color: #FFFFFF;
        border: none;
        border-radius: 10px;
        padding: 11px 18px;
        font-size: 14px;
        font-weight: 700;
    }}
    QPushButton#DangerButton:hover {{
        background-color: {t["danger_hover"]};
    }}
    QPushButton#SuccessButton {{
        background-color: {t["ok"]};
        color: #FFFFFF;
        border: none;
        border-radius: 8px;
        padding: 8px 14px;
        font-weight: 700;
    }}
    QPushButton#GhostButton {{
        background-color: transparent;
        color: {t["fg_secondary"]};
        border: 1px solid transparent;
        border-radius: 8px;
        padding: 6px 10px;
        font-weight: 600;
    }}
    QPushButton#GhostButton:hover {{
        background-color: {t["surface_alt"]};
        border-color: {t["border"]};
        color: {t["fg"]};
    }}
    QPushButton#SegmentButton {{
        background-color: transparent;
        color: {t["fg_muted"]};
        border: none;
        border-radius: 6px;
        padding: 5px 10px;
        font-size: 12px;
        font-weight: 600;
    }}
    QPushButton#SegmentButton:hover {{
        color: {t["fg"]};
    }}
    QPushButton#SegmentButton[active="true"] {{
        background-color: {t["accent"]};
        color: {t["accent_fg"]};
    }}
    QFrame#SegmentGroup {{
        background-color: {t["surface"]};
        border: 1px solid {t["border"]};
        border-radius: 8px;
        padding: 2px;
    }}
    QPlainTextEdit#LogViewer {{
        background-color: {t["log_bg"]};
        color: {t["log_fg"]};
        border: 1px solid {t["border"]};
        border-radius: 8px;
        padding: 8px;
        font-family: "Cascadia Code", "JetBrains Mono", "Consolas", monospace;
        font-size: 12px;
    }}
    QListWidget {{
        background-color: {t["input_bg"]};
        color: {t["fg"]};
        border: 1px solid {t["border_strong"]};
        border-radius: 8px;
        padding: 4px;
        outline: none;
    }}
    QListWidget::item {{
        padding: 8px 10px;
        border-radius: 6px;
    }}
    QListWidget::item:selected {{
        background-color: {t["accent_soft"]};
        color: {t["fg"]};
    }}
    QCheckBox {{
        spacing: 8px;
        color: {t["fg"]};
    }}
    QScrollArea {{
        border: none;
        background: transparent;
    }}
    QScrollBar:vertical {{
        background: transparent;
        width: 8px;
        margin: 2px;
    }}
    QScrollBar::handle:vertical {{
        background: {t["scroll_handle"]};
        border-radius: 4px;
        min-height: 24px;
    }}
    QScrollBar::handle:vertical:hover {{
        background: {t["scroll_hover"]};
    }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
        height: 0px;
    }}
    """
