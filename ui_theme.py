# -*- coding: utf-8 -*-
"""界面配色与样式表 —— 白天（浅色）/ 夜间（深色）双主题。

默认白天模式。用法：
    import ui_theme as ui
    ui.set_theme("light")        # 或 "dark"
    app.setStyleSheet(ui.qss())
    ui.c("fg")                   # 取当前主题的颜色

作者：英介
"""

# ---------------------------------------------------------------- 两套配色
LIGHT = {
    "bg": "#F4F6FA",         # 窗口底色
    "card": "#FFFFFF",       # 卡片
    "card2": "#EEF1F7",      # 按钮 / 输入框底色
    "line": "#E3E8F0",       # 边框
    "line2": "#D5DCE7",
    "fg": "#1D2330",         # 主文字
    "fg2": "#5B6678",        # 次要文字
    "fg3": "#8C96A8",        # 更弱
    "strong": "#0F131B",     # 大标题 / 数字
    "accent": "#6C5CE7",
    "accent2": "#3B8CF0",
    "ok": "#0E9F6E",
    "warn": "#C77700",
    "err": "#DC2626",
    "log_bg": "#FAFBFD",
    "log_fg": "#39445A",
    "head": "#F7F9FC",       # 表头
    "row_line": "#EDF0F6",
    "sel": "#E8EDFB",
    "hover": "#E9EDF6",
    "press": "#DFE5F1",
    "scroll": "#C9D1DE",
    "scroll_hover": "#AFBACB",
    "warn_bg": "rgba(199, 119, 0, 0.08)",
    "warn_bd": "rgba(199, 119, 0, 0.28)",
    "warn_fg": "#9A5C00",
    "primary_fg": "#FFFFFF",
    "shadow": "rgba(20, 30, 60, 0.06)",
}

DARK = {
    "bg": "#0E1116",
    "card": "#161A21",
    "card2": "#1B2029",
    "line": "#232A34",
    "line2": "#2B333F",
    "fg": "#E6EAF2",
    "fg2": "#8B94A7",
    "fg3": "#5F6878",
    "strong": "#FFFFFF",
    "accent": "#6C5CE7",
    "accent2": "#4A9EFF",
    "ok": "#34D399",
    "warn": "#FBBF24",
    "err": "#F87171",
    "log_bg": "#0A0D12",
    "log_fg": "#B9C2D4",
    "head": "#13171E",
    "row_line": "#1C222B",
    "sel": "#1E2635",
    "hover": "#222834",
    "press": "#1A1F28",
    "scroll": "#2E3644",
    "scroll_hover": "#3D4759",
    "warn_bg": "rgba(251, 191, 36, 0.10)",
    "warn_bd": "rgba(251, 191, 36, 0.32)",
    "warn_fg": "#F7D071",
    "primary_fg": "#FFFFFF",
    "shadow": "rgba(0, 0, 0, 0.30)",
}

THEMES = {"light": LIGHT, "dark": DARK}
DEFAULT_THEME = "light"   # 默认白天模式

_current = DEFAULT_THEME


def set_theme(name: str) -> str:
    """切换主题，返回实际生效的名字。"""
    global _current
    _current = name if name in THEMES else DEFAULT_THEME
    return _current


def current_theme() -> str:
    return _current


def is_dark() -> bool:
    return _current == "dark"


def c(key: str) -> str:
    """取当前主题的颜色。"""
    return THEMES[_current].get(key, "#000000")


def qss() -> str:
    """按当前主题生成样式表。"""
    p = THEMES[_current]
    return f"""
* {{
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    outline: none;
}}

QWidget#Root {{
    background: {p['bg']};
}}

/* ---------- 顶部分页（WorkBuddy / TRAE CN） ---------- */
QTabWidget#MainTabs::pane {{
    border: none;
    background: {p['bg']};
}}
QTabBar::tab {{
    background: {p['card2']};
    color: {p['fg3']};
    border: 1px solid {p['line']};
    border-bottom: none;
    border-top-left-radius: 9px;
    border-top-right-radius: 9px;
    padding: 7px 22px;
    margin-right: 4px;
    font-size: 12px;
    font-weight: 600;
}}
QTabBar::tab:selected {{
    background: {p['card']};
    color: {p['strong']};
}}
QTabBar::tab:hover:!selected {{
    background: {p['hover']};
    color: {p['fg2']};
}}

/* ---------- 卡片 ---------- */
QFrame#Card {{
    background: {p['card']};
    border: 1px solid {p['line']};
    border-radius: 12px;
}}

QFrame#Stat {{
    background: {p['card']};
    border: 1px solid {p['line']};
    border-radius: 12px;
}}

/* ---------- 生效说明 ---------- */
QFrame#InfoPanel {{
    background: {p['card']};
    border: 1px solid {p['line']};
    border-radius: 12px;
}}
QLabel#InfoHead {{
    font-size: 12px;
    font-weight: 700;
    color: {p['strong']};
}}
QLabel#InfoSub {{
    font-size: 11px;
    color: {p['fg3']};
}}
QLabel#InfoTagOk {{
    font-size: 12px;
    font-weight: 600;
    color: {p['ok']};
}}
QLabel#InfoTagWarn {{
    font-size: 12px;
    font-weight: 600;
    color: {p['warn_fg']};
}}
QLabel#InfoText {{
    font-size: 11px;
    color: {p['fg2']};
}}
QPushButton#InfoToggle {{
    background: transparent;
    border: 1px solid {p['line2']};
    border-radius: 6px;
    padding: 2px 4px;
    font-size: 11px;
    font-weight: 500;
    color: {p['fg2']};
}}
QPushButton#InfoToggle:hover {{
    background: {p['hover']};
    border-color: {p['fg3']};
}}

/* ---------- 弹窗（深色主题下不给底色就会白底浅字，看不见） ---------- */
QMessageBox {{
    background: {p['card']};
}}
QMessageBox QLabel {{
    color: {p['fg']};
    background: transparent;
}}
QMessageBox QLabel#qt_msgbox_label {{
    color: {p['strong']};
    font-size: 13px;
}}
QMessageBox QLabel#qt_msgbox_informativelabel {{
    color: {p['fg']};
    font-size: 12px;
}}
QMessageBox QPushButton {{
    min-width: 92px;
    padding: 6px 14px;
}}

/* ---------- 文字 ---------- */
QLabel {{
    color: {p['fg']};
    background: transparent;
}}
QLabel#H1 {{
    font-size: 19px;
    font-weight: 700;
    color: {p['strong']};
}}
QLabel#Sub {{
    font-size: 12px;
    color: {p['fg2']};
}}
QLabel#Caption {{
    font-size: 11px;
    color: {p['fg3']};
    letter-spacing: 1px;
}}
QLabel#StatValue {{
    font-size: 24px;
    font-weight: 700;
    color: {p['strong']};
}}
QLabel#StatLabel {{
    font-size: 12px;
    color: {p['fg2']};
}}
QLabel#SectionTitle {{
    font-size: 13px;
    font-weight: 600;
    color: {p['fg']};
}}

/* ---------- 按钮 ---------- */
QPushButton {{
    border: none;
    border-radius: 8px;
    padding: 9px 18px;
    font-size: 13px;
    font-weight: 600;
    color: {p['fg']};
    background: {p['card2']};
}}
QPushButton:hover {{
    background: {p['hover']};
}}
QPushButton:pressed {{
    background: {p['press']};
}}
QPushButton:disabled {{
    color: {p['fg3']};
    background: {p['card2']};
}}

QPushButton#Primary {{
    color: {p['primary_fg']};
    padding: 11px 26px;
    font-size: 14px;
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                                stop:0 {p['accent']}, stop:1 {p['accent2']});
}}
QPushButton#Primary:hover {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                                stop:0 #7B6BF0, stop:1 #5FAAFF);
}}
QPushButton#Primary:pressed {{
    background: #5A4BD0;
}}
QPushButton#Primary:disabled {{
    /* 以前这里是写死的浅灰底 + 近白字（#A9B0C4 / #E8ECF6），对比度只有 1.3:1。
       任务一跑起来按钮就会禁用几十秒，那段时间「一键拉满」这几个字几乎看不见，
       深色主题下更糟。改成跟主题走的常规禁用样式。 */
    color: {p['fg3']};
    background: {p['card2']};
    border: 1px solid {p['line']};
}}

QPushButton#Ghost {{
    background: transparent;
    border: 1px solid {p['line2']};
    color: {p['fg']};
    font-weight: 500;
}}
QPushButton#Ghost:hover {{
    background: {p['hover']};
    border-color: {p['fg3']};
}}

/* ---------- 下拉框 ---------- */
QComboBox {{
    background: {p['card2']};
    border: 1px solid {p['line2']};
    border-radius: 7px;
    /* 右边留 26px 给小箭头（箭头由 ChevronCombo 自己画，见 gui_main.py），
       不然长账号名会压到箭头底下 */
    padding: 6px 26px 6px 12px;
    color: {p['fg']};
    font-size: 12px;
    min-width: 150px;
}}
QComboBox:hover {{
    border-color: {p['fg3']};
}}
QComboBox::drop-down {{
    border: none;
    width: 22px;
}}
QComboBox::down-arrow {{
    /* Qt 不支持用 border 拼三角形（网页那套写法在这里无效），
       留着 image:none 只是为了压掉 Qt 自带的那个深色小三角，
       真正的箭头是 ChevronCombo.paintEvent 画的，好跟着主题换颜色。 */
    image: none;
    width: 0;
    height: 0;
}}
QComboBox QAbstractItemView {{
    background: {p['card']};
    border: 1px solid {p['line2']};
    border-radius: 8px;
    color: {p['fg']};
    selection-background-color: {p['sel']};
    selection-color: {p['fg']};
    padding: 4px;
    outline: none;
}}

/* ---------- 表格 ---------- */
QTableWidget {{
    background: transparent;
    border: none;
    gridline-color: transparent;
    color: {p['fg']};
    font-size: 12px;
}}
QTableWidget::item {{
    border-bottom: 1px solid {p['row_line']};
    padding: 7px 6px;
}}
QTableWidget::item:selected {{
    background: {p['sel']};
    color: {p['fg']};
}}
QHeaderView {{
    background: transparent;
    border: none;
}}
QHeaderView::section {{
    background: {p['head']};
    color: {p['fg2']};
    border: none;
    border-bottom: 1px solid {p['line']};
    padding: 8px 6px;
    font-size: 11px;
    font-weight: 600;
}}
QTableCornerButton::section {{
    background: transparent;
    border: none;
}}

/* ---------- 日志 ---------- */
QTextEdit#Log {{
    background: {p['log_bg']};
    border: 1px solid {p['line']};
    border-radius: 10px;
    color: {p['log_fg']};
    font-family: "Cascadia Mono", "Consolas", monospace;
    font-size: 12px;
    padding: 10px;
    selection-background-color: {p['sel']};
}}

/* ---------- 进度条 ---------- */
QProgressBar {{
    background: {p['card2']};
    border: none;
    border-radius: 3px;
    height: 6px;
    text-align: center;
    color: transparent;
}}
QProgressBar::chunk {{
    border-radius: 3px;
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                                stop:0 {p['accent']}, stop:1 {p['accent2']});
}}

/* ---------- 滚动条 ---------- */
QScrollBar:vertical {{
    background: transparent;
    width: 8px;
    margin: 2px;
}}
QScrollBar::handle:vertical {{
    background: {p['scroll']};
    border-radius: 4px;
    min-height: 24px;
}}
QScrollBar::handle:vertical:hover {{
    background: {p['scroll_hover']};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0;
}}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: transparent;
}}
QScrollBar:horizontal {{
    background: transparent;
    height: 8px;
}}
QScrollBar::handle:horizontal {{
    background: {p['scroll']};
    border-radius: 4px;
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
    width: 0;
}}

/* ---------- 提示条 ---------- */
QFrame#WarnBar {{
    background: {p['warn_bg']};
    border: 1px solid {p['warn_bd']};
    border-radius: 9px;
}}
QFrame#WarnBar QLabel {{
    color: {p['warn_fg']};
    font-size: 12px;
}}

/* ---------- 工具提示 ---------- */
QToolTip {{
    background: {p['card']};
    color: {p['fg']};
    border: 1px solid {p['line2']};
    padding: 5px 8px;
}}
"""


# 兼容旧代码：模块级常量（对应默认主题）
QSS = qss()
BG = c("bg")
CARD = c("card")
LINE = c("line")
FG = c("fg")
FG2 = c("fg2")
FG3 = c("fg3")
ACCENT = c("accent")
ACCENT2 = c("accent2")
OK = c("ok")
WARN = c("warn")
ERR = c("err")
