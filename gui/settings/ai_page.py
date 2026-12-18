"""AI assistant settings page."""
from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from core import ai_assistant, settings

from .styles import apply_pill_tonal
from .widgets import MD3Card, MD3Switch
from .workers import AITestConnectionWorker


def _create_ai_page(self) -> QWidget:
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setContentsMargins(0, 4, 0, 0)
    layout.setSpacing(12)

    card_connection = MD3Card(bg="#FFFFFF", border="#E1E8F5", radius=18)
    connection_layout = QVBoxLayout(card_connection)
    connection_layout.setContentsMargins(18, 14, 18, 14)
    connection_layout.setSpacing(10)

    enabled_row = QHBoxLayout()
    enabled_text = QVBoxLayout()
    enabled_title = QLabel("启用 AI 助手")
    enabled_title.setStyleSheet("font-size: 14px; font-weight: 600; color: #1B1F24;")
    enabled_desc = QLabel("使用 OpenAI 兼容接口提供歌词智能辅助")
    enabled_desc.setStyleSheet("font-size: 11px; color: #6E7781;")
    enabled_text.addWidget(enabled_title)
    enabled_text.addWidget(enabled_desc)
    enabled_row.addLayout(enabled_text, 1)
    self._switch_ai_enabled = MD3Switch()
    self._switch_ai_enabled.setChecked(settings.get_ai_enabled())
    self._switch_ai_enabled.toggled.connect(lambda _: self._update_ai_controls_enabled())
    enabled_row.addWidget(self._switch_ai_enabled)
    connection_layout.addLayout(enabled_row)

    connection_layout.addWidget(QLabel("接口地址", styleSheet="font-size: 12px; font-weight: 600; color: #1B1F24;"))
    self._edit_ai_base_url = QLineEdit()
    self._edit_ai_base_url.setPlaceholderText("https://api.openai.com/v1 或 http://localhost:11434/v1")
    self._edit_ai_base_url.setText(settings.get_ai_base_url())
    connection_layout.addWidget(self._edit_ai_base_url)

    connection_layout.addWidget(QLabel("API Key", styleSheet="font-size: 12px; font-weight: 600; color: #1B1F24;"))
    key_row = QHBoxLayout()
    self._edit_ai_api_key = QLineEdit()
    self._edit_ai_api_key.setEchoMode(QLineEdit.EchoMode.Password)
    self._edit_ai_api_key.setText(settings.get_ai_api_key())
    self._edit_ai_api_key.setPlaceholderText("本地服务可留空")
    key_row.addWidget(self._edit_ai_api_key, 1)
    self._btn_ai_key_visibility = QPushButton("显示")
    apply_pill_tonal(self._btn_ai_key_visibility)
    self._btn_ai_key_visibility.setCursor(Qt.CursorShape.PointingHandCursor)
    self._btn_ai_key_visibility.clicked.connect(self._toggle_ai_key_visibility)
    key_row.addWidget(self._btn_ai_key_visibility)
    connection_layout.addLayout(key_row)

    connection_layout.addWidget(QLabel("模型名称", styleSheet="font-size: 12px; font-weight: 600; color: #1B1F24;"))
    self._edit_ai_model = QLineEdit()
    self._edit_ai_model.setPlaceholderText("gpt-4o-mini 或 qwen2.5:7b")
    self._edit_ai_model.setText(settings.get_ai_model())
    connection_layout.addWidget(self._edit_ai_model)

    timeout_row = QHBoxLayout()
    timeout_row.addWidget(QLabel("请求超时", styleSheet="font-size: 12px; color: #1B1F24;"))
    self._spin_ai_timeout = QSpinBox()
    self._spin_ai_timeout.setRange(3, 60)
    self._spin_ai_timeout.setSuffix(" 秒")
    self._spin_ai_timeout.setValue(settings.get_ai_timeout_sec())
    timeout_row.addWidget(self._spin_ai_timeout)
    timeout_row.addStretch()
    connection_layout.addLayout(timeout_row)

    test_row = QHBoxLayout()
    self._btn_ai_test = QPushButton("测试连接")
    apply_pill_tonal(self._btn_ai_test)
    self._btn_ai_test.setCursor(Qt.CursorShape.PointingHandCursor)
    self._btn_ai_test.clicked.connect(self._on_ai_test_clicked)
    test_row.addWidget(self._btn_ai_test)
    self._lbl_ai_test_status = QLabel("")
    self._lbl_ai_test_status.setWordWrap(True)
    self._lbl_ai_test_status.setStyleSheet("font-size: 11px; color: #6E7781;")
    test_row.addWidget(self._lbl_ai_test_status, 1)
    connection_layout.addLayout(test_row)
    layout.addWidget(card_connection)

    card_features = MD3Card(bg="#FFFFFF", border="#E1E8F5", radius=18)
    features_layout = QVBoxLayout(card_features)
    features_layout.setContentsMargins(18, 14, 18, 14)
    features_layout.setSpacing(12)
    features_layout.addWidget(QLabel("智能功能开关", styleSheet="font-size: 14px; font-weight: 600; color: #1B1F24;"))

    feature_rows = [
        ("_switch_ai_match_version", "自动智能匹配版本", "首次自动拉取歌词时由 AI 选择最匹配版本并缓存。", settings.get_ai_auto_match_version()),
        ("_switch_ai_select_trans", "自动智能挑选翻译文风", "网易云和 QQ 音乐均有译文时，按偏好文风选择并缓存。", settings.get_ai_auto_select_translation()),
        ("_switch_ai_fallback_trans", "无译文时启用 AI 翻译", "外语歌曲在网易云和 QQ 音乐均无译文时由 AI 兜底翻译。", settings.get_ai_fallback_translate()),
    ]
    for attr, title, description, checked in feature_rows:
        row = QHBoxLayout()
        text_column = QVBoxLayout()
        text_column.setSpacing(2)
        title_label = QLabel(title)
        title_label.setStyleSheet("font-size: 13px; font-weight: 600; color: #1B1F24;")
        description_label = QLabel(description)
        description_label.setWordWrap(True)
        description_label.setStyleSheet("font-size: 11px; color: #6E7781;")
        text_column.addWidget(title_label)
        text_column.addWidget(description_label)
        row.addLayout(text_column, 1)
        switch = MD3Switch()
        switch.setChecked(checked)
        setattr(self, attr, switch)
        row.addWidget(switch)
        features_layout.addLayout(row)
    layout.addWidget(card_features)

    card_style = MD3Card(bg="#FFFFFF", border="#E1E8F5", radius=18)
    style_layout = QVBoxLayout(card_style)
    style_layout.setContentsMargins(18, 14, 18, 14)
    style_layout.setSpacing(10)
    style_layout.addWidget(QLabel("翻译文风偏好", styleSheet="font-size: 14px; font-weight: 600; color: #1B1F24;"))
    style_layout.addWidget(QLabel("选择 AI 翻译的基调，也可补充具体要求。", styleSheet="font-size: 11px; color: #6E7781;"))
    self._combo_ai_style_preset = QComboBox()
    for key, (display_name, _description) in ai_assistant.TRANSLATION_STYLE_PRESETS.items():
        self._combo_ai_style_preset.addItem(display_name, key)
    preset_index = self._combo_ai_style_preset.findData(settings.get_ai_translation_style_preset())
    if preset_index >= 0:
        self._combo_ai_style_preset.setCurrentIndex(preset_index)
    style_layout.addWidget(self._combo_ai_style_preset)
    self._edit_ai_style_custom = QLineEdit()
    self._edit_ai_style_custom.setPlaceholderText("例如：保留日文敬语、简练口语化")
    self._edit_ai_style_custom.setText(settings.get_ai_translation_style_custom())
    style_layout.addWidget(self._edit_ai_style_custom)
    layout.addWidget(card_style)

    layout.addStretch()
    self._update_ai_controls_enabled()
    return page


def _toggle_ai_key_visibility(self):
    visible = self._edit_ai_api_key.echoMode() == QLineEdit.EchoMode.Password
    self._edit_ai_api_key.setEchoMode(
        QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password
    )
    self._btn_ai_key_visibility.setText("隐藏" if visible else "显示")


def _on_ai_test_clicked(self):
    base_url = self._edit_ai_base_url.text().strip()
    model = self._edit_ai_model.text().strip()
    if not base_url or not model:
        self._lbl_ai_test_status.setText("请填写接口地址和模型名称")
        self._lbl_ai_test_status.setStyleSheet("font-size: 11px; color: #B3261E;")
        return
    if self._ai_test_worker is not None and self._ai_test_worker.isRunning():
        return
    self._lbl_ai_test_status.setText("正在测试连接…")
    self._lbl_ai_test_status.setStyleSheet("font-size: 11px; color: #6E7781;")
    self._btn_ai_test.setEnabled(False)
    self._ai_test_worker = AITestConnectionWorker(
        base_url,
        self._edit_ai_api_key.text().strip(),
        model,
        self._spin_ai_timeout.value(),
        self,
    )
    self._ai_test_worker.test_finished.connect(self._on_ai_test_finished)
    self._ai_test_worker.start()


def _on_ai_test_finished(self, ok: bool, msg: str):
    self._lbl_ai_test_status.setText(msg)
    color = "#137333" if ok else "#B3261E"
    self._lbl_ai_test_status.setStyleSheet(f"font-size: 11px; color: {color};")
    self._btn_ai_test.setEnabled(self._switch_ai_enabled.isChecked())
    self._ai_test_worker = None


def _update_ai_controls_enabled(self):
    enabled = self._switch_ai_enabled.isChecked()
    for control in (
        self._edit_ai_base_url,
        self._edit_ai_api_key,
        self._edit_ai_model,
        self._spin_ai_timeout,
        self._btn_ai_test,
        self._switch_ai_match_version,
        self._switch_ai_select_trans,
        self._switch_ai_fallback_trans,
        self._combo_ai_style_preset,
        self._edit_ai_style_custom,
    ):
        control.setEnabled(enabled)
