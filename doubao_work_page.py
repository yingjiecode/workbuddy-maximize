# -*- coding: utf-8 -*-
"""统一界面里的豆包工作页签。

和 WorkBuddy、TRAE CN 页共用同一个窗口、同一套主题；切到这个页签时才会读取豆包工作配置。
"""

from __future__ import annotations

import html
import time
from pathlib import Path

from PySide6.QtCore import Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

import doubao_work as dw
import ui_theme as ui
import workbuddy_maximize as core


class _ScanWorker(QThread):
    done = Signal(object)
    failed = Signal(str)

    def run(self):
        try:
            self.done.emit(dw.scan())
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class _ApplyWorker(QThread):
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, scan_result, base_dir, log_fn):
        super().__init__()
        self.scan_result = scan_result
        self.base_dir = Path(base_dir)
        self.log_fn = log_fn

    def run(self):
        try:
            res = dw.apply(self.scan_result, self.base_dir, self.log_fn)
            try:
                import doubao_watch

                info = doubao_watch.install_shortcuts(self.base_dir, self.log_fn)
                res["shortcut_info"] = info
            except Exception as exc:  # noqa: BLE001
                self.log_fn("warn", f"更新豆包工作快捷方式失败：{exc}")
                res["shortcut_info"] = {"ok": False, "reason": str(exc), "changed": 0}
            try:
                import doubao_watch

                res["autostart_info"] = doubao_watch.install_autostart(self.base_dir, self.log_fn)
            except Exception as exc:  # noqa: BLE001
                self.log_fn("warn", f"更新豆包工作开机自启失败：{exc}")
                res["autostart_info"] = {"ok": False, "reason": str(exc), "changed": 0}
            self.done.emit(res)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class _KillWorker(QThread):
    done = Signal(bool)
    failed = Signal(str)

    def __init__(self, db_path):
        super().__init__()
        self.db_path = db_path

    def run(self):
        try:
            dw.kill_all(db_path=self.db_path)
            self.done.emit(dw.is_running(self.db_path))
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class MiniStat(QFrame):
    def __init__(self, label, value="—", hint="", parent=None):
        super().__init__(parent)
        self.setObjectName("Stat")
        box = QVBoxLayout(self)
        box.setContentsMargins(16, 12, 16, 12)
        box.setSpacing(3)
        self.lbl_value = QLabel(str(value))
        self.lbl_value.setObjectName("StatValue")
        self.lbl_label = QLabel(label)
        self.lbl_label.setObjectName("StatLabel")
        self.lbl_hint = QLabel(hint)
        self.lbl_hint.setObjectName("Caption")
        box.addWidget(self.lbl_value)
        box.addWidget(self.lbl_label)
        box.addWidget(self.lbl_hint)

    def set(self, value, hint=None):
        self.lbl_value.setText(str(value))
        if hint is not None:
            self.lbl_hint.setText(hint)


class DoubaoWorkPage(QWidget):
    # 后台线程不能直接碰控件；日志通过信号排队回 UI 线程
    log_signal = Signal(str, str)

    def __init__(self, win, parent=None):
        super().__init__(parent)
        self.win = win
        self._scan_result = None
        self._entered = False
        self._busy = False
        self._apply_after_kill = False
        self._auto_apply = False
        self._scanner = None
        self._apply_worker = None
        self._kill_worker = None
        self._rows_all = []

        self.log_signal.connect(self.append_log)
        self._build()

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._refresh_status)
        self._timer.start(4000)
        self._refresh_status()

    # ------------------------------------------------------------ 布局
    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 18, 22, 18)
        outer.setSpacing(14)

        outer.addLayout(self._build_header())
        outer.addLayout(self._build_stats())
        outer.addLayout(self._build_toolbar())
        outer.addLayout(self._build_body(), 1)
        outer.addLayout(self._build_footer())

    def _build_header(self):
        box = QHBoxLayout()
        box.setSpacing(14)

        try:
            from gui_main import Logo

            box.addWidget(Logo(42), 0, Qt.AlignVCenter)
        except Exception:
            pass

        text = QVBoxLayout()
        text.setSpacing(2)
        title = QLabel("豆包工作 思考强度拉满 · 上下文拉满")
        title.setObjectName("H1")
        sub = QLabel("把默认模型推理强度与上下文长度（1M）拉到最高档，并开启深度思考 · 写入前需完全退出豆包工作")
        sub.setObjectName("Sub")
        text.addWidget(title)
        text.addWidget(sub)
        box.addLayout(text)
        box.addStretch()

        self.dot = QLabel("●")
        self.dot.setStyleSheet(f"color:{ui.c('fg3')};font-size:13px;")
        self.status_text = QLabel("检测中 …")
        self.status_text.setObjectName("Sub")
        box.addWidget(self.dot)
        box.addWidget(self.status_text)

        self.btn_theme = QPushButton("")
        self.btn_theme.setObjectName("Ghost")
        self.btn_theme.setFixedHeight(28)
        self.btn_theme.setStyleSheet("font-size:11px;padding:2px 10px;")
        self.btn_theme.setCursor(Qt.PointingHandCursor)
        self.btn_theme.clicked.connect(self.win.toggle_theme)
        box.addSpacing(8)
        box.addWidget(self.btn_theme)
        self._sync_theme_button()
        return box

    def _sync_theme_button(self):
        if ui.is_dark():
            self.btn_theme.setText("☀ 白天")
            self.btn_theme.setToolTip("切换到白天模式")
        else:
            self.btn_theme.setText("☾ 夜间")
            self.btn_theme.setToolTip("切换到夜间模式")

    def _build_stats(self):
        row = QHBoxLayout()
        row.setSpacing(12)
        self.card_accounts = MiniStat("配置域", "—", "未检测")
        self.card_models = MiniStat("可控模型", "—", "可调档位的模型")
        self.card_maxed = MiniStat("已拉满", "—", "按模型统计")
        self.card_context = MiniStat("深度思考", "—", "深度思考开关")
        for card in (self.card_accounts, self.card_models, self.card_maxed, self.card_context):
            row.addWidget(card, 1)
        return row

    def _build_toolbar(self):
        row = QHBoxLayout()
        row.setSpacing(10)

        label = QLabel("配置域")
        label.setObjectName("Sub")
        row.addWidget(label)

        self.group_box = QComboBox()
        self.group_box.setFixedHeight(30)
        self.group_box.setMinimumWidth(200)
        self.group_box.currentIndexChanged.connect(self._fill_table)
        row.addWidget(self.group_box)
        row.addStretch()

        self.count_label = QLabel("")
        self.count_label.setObjectName("Caption")
        row.addWidget(self.count_label)
        return row

    def _build_body(self):
        row = QHBoxLayout()
        row.setSpacing(12)

        left = QFrame()
        left.setObjectName("Card")
        lv = QVBoxLayout(left)
        lv.setContentsMargins(16, 14, 16, 12)
        lv.setSpacing(10)

        head = QHBoxLayout()
        title = QLabel("模型清单")
        title.setObjectName("SectionTitle")
        head.addWidget(title)
        head.addStretch()
        self.db_label = QLabel("")
        self.db_label.setObjectName("Caption")
        head.addWidget(self.db_label)
        lv.addLayout(head)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["模型", "配置域", "上下文", "思考强度", "状态"])
        h0 = self.table.horizontalHeaderItem(0)
        if h0 is not None:
            h0.setTextAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setFocusPolicy(Qt.NoFocus)
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setWordWrap(False)

        hdr = self.table.horizontalHeader()
        hdr.setHighlightSections(False)
        hdr.setSectionResizeMode(0, QHeaderView.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.Fixed)
        hdr.setSectionResizeMode(2, QHeaderView.Fixed)
        hdr.setSectionResizeMode(3, QHeaderView.Fixed)
        hdr.setSectionResizeMode(4, QHeaderView.Fixed)
        self.table.setColumnWidth(1, 100)
        self.table.setColumnWidth(2, 145)
        self.table.setColumnWidth(3, 145)
        self.table.setColumnWidth(4, 80)
        self.table.verticalHeader().setDefaultSectionSize(36)
        lv.addWidget(self.table, 1)

        self.table_hint = QLabel("")
        self.table_hint.setObjectName("InfoText")
        self.table_hint.setWordWrap(True)
        lv.addWidget(self.table_hint)

        right = QFrame()
        right.setObjectName("Card")
        rv = QVBoxLayout(right)
        rv.setContentsMargins(16, 14, 16, 12)
        rv.setSpacing(10)

        rhead = QHBoxLayout()
        rtitle = QLabel("运行日志")
        rtitle.setObjectName("SectionTitle")
        rhead.addWidget(rtitle)
        rhead.addStretch()
        btn_clear = QPushButton("清空")
        btn_clear.setObjectName("Ghost")
        btn_clear.setFixedHeight(28)
        btn_clear.setStyleSheet("font-size:11px;padding:2px 10px;")
        btn_clear.clicked.connect(lambda: self.log_box.clear())
        rhead.addWidget(btn_clear)
        rv.addLayout(rhead)

        self.log_box = QTextEdit()
        self.log_box.setObjectName("Log")
        self.log_box.setReadOnly(True)
        self.log_box.document().setMaximumBlockCount(3000)
        rv.addWidget(self.log_box, 1)

        row.addWidget(left, 4)
        row.addWidget(right, 2)
        return row

    def _build_footer(self):
        row = QHBoxLayout()
        row.setSpacing(10)

        self.footer_hint = QLabel("正在检测豆包工作运行状态 …")
        self.footer_hint.setObjectName("Caption")
        row.addWidget(self.footer_hint)
        row.addStretch()

        self.btn_backup = QPushButton("打开备份")
        self.btn_backup.setObjectName("Ghost")
        self.btn_backup.clicked.connect(self.open_backup)

        self.btn_kill = QPushButton("强制退出豆包工作")
        self.btn_kill.setObjectName("Ghost")
        self.btn_kill.clicked.connect(self.force_quit)

        self.btn_check = QPushButton("只检测")
        self.btn_check.setObjectName("Ghost")
        self.btn_check.clicked.connect(self.scan)

        self.btn_max = QPushButton("一键拉满")
        self.btn_max.setObjectName("Primary")
        self.btn_max.clicked.connect(self.confirm_maximize)

        for btn in (self.btn_backup, self.btn_kill, self.btn_check):
            btn.setFixedHeight(40)
            btn.setMinimumWidth(96)
        self.btn_max.setFixedHeight(40)
        self.btn_max.setMinimumWidth(132)

        row.addWidget(self.btn_backup)
        row.addWidget(self.btn_kill)
        row.addWidget(self.btn_check)
        row.addSpacing(6)
        row.addWidget(self.btn_max)
        return row

    # ------------------------------------------------------------ 生命周期
    def ensure_scanned(self):
        if not self._entered:
            self._entered = True
            self.scan()

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self.ensure_scanned()

    # ------------------------------------------------------------ 日志
    def append_log(self, level, text):
        color = {
            "info": ui.c("log_fg"),
            "ok": ui.c("ok"),
            "warn": ui.c("warn"),
            "err": ui.c("err"),
        }.get(level, ui.c("log_fg"))
        ts = time.strftime("%H:%M:%S")
        self.log_box.append(
            f'<span style="color:{ui.c("fg3")}">{ts}</span> '
            f'<span style="color:{color}">{html.escape(str(text))}</span>'
        )
        bar = self.log_box.verticalScrollBar()
        bar.setValue(bar.maximum())
        dw.write_log(core.APP_DIR, level, str(text))

    def _log_cb(self, level, text):
        self.log_signal.emit(level, text)

    # ------------------------------------------------------------ 状态
    def _refresh_status(self):
        if self._busy:
            return
        db = dw.find_db()
        has_db = db is not None
        running = dw.is_running(db)

        if not has_db:
            self.dot.setStyleSheet(f"color:{ui.c('fg3')};font-size:13px;")
            self.status_text.setText("没找到豆包工作配置")
            self.footer_hint.setText("没找到豆包工作，请先安装并登录一次")
            return

        if running:
            self.dot.setStyleSheet(f"color:{ui.c('warn')};font-size:13px;")
            self.status_text.setText("豆包工作正在运行")
            self.footer_hint.setText("豆包工作正在运行 · 点「一键拉满」可让它退出后再写入（当前对话会丢）")
        else:
            self.dot.setStyleSheet(f"color:{ui.c('ok')};font-size:13px;")
            self.status_text.setText("豆包工作未运行")
            self.footer_hint.setText("豆包工作已完全退出 · 可以开始")

    def refresh_theme(self):
        self._sync_theme_button()
        self._refresh_status()
        self._fill_table()

    # ------------------------------------------------------------ 检测
    def set_busy(self, busy: bool):
        self._busy = busy
        for btn in (self.btn_backup, self.btn_kill, self.btn_check, self.btn_max):
            btn.setEnabled(not busy)
        self.group_box.setEnabled(not busy)
        if busy:
            self.dot.setStyleSheet(f"color:{ui.c('accent')};font-size:13px;")
            self.status_text.setText("处理中 …")
        else:
            self._refresh_status()

    def scan(self):
        if self._busy:
            return
        db = dw.find_db()
        if db is None:
            self._clear_scan_state("没有找到豆包工作的配置目录，请先安装并登录豆包工作。")
            self.append_log("warn", "没有找到豆包工作的配置目录，请先安装并登录豆包工作。")
            return

        self.set_busy(True)
        self.append_log("info", f"读取配置：{db}")
        self.db_label.setText("IndexedDB · LevelDB")
        self.db_label.setToolTip(str(db))

        self._scanner = _ScanWorker()
        self._scanner.done.connect(self._on_scan_done)
        self._scanner.failed.connect(self._on_scan_failed)
        self._scanner.start()

    def _on_scan_done(self, result):
        self._scan_result = result
        self._rows_all = result["rows"]
        self._rebuild_groups()
        self._fill_table()
        self._update_stats()

        for warning in result.get("warnings") or []:
            self.append_log("warn", warning)

        summary = (
            f"检测完成：{result['entries']} 个配置域，{len(result['rows'])} 条模型配置，"
            f"{result['maxed']}/{result['controllable']} 个模型已拉满"
        )
        self.append_log("ok", summary)
        self.table_hint.setText(
            f"共 {len(result['rows'])} 条模型配置 · "
            f"支持调整上下文的模型 {result['context_models']} 个 · "
            f"深度思考：{result['deep_text']} · "
            "状态为「待提升」的点一键拉满即可"
        )
        self.set_busy(False)

        if self._auto_apply:
            self._auto_apply = False
            self.append_log("info", "重新检测完成，开始写入最高档 …")
            self._start_apply()

    def _on_scan_failed(self, message):
        self._clear_scan_state("检测失败")
        self.append_log("warn", f"检测失败：{message}")
        self.set_busy(False)
        QMessageBox.warning(self, "豆包工作拉满", f"检测失败：{message}")

    def _clear_scan_state(self, hint="—"):
        """清掉旧扫描结果，避免按过期数据写入。"""
        self._scan_result = None
        self._rows_all = []
        self._auto_apply = False
        self.table.setRowCount(0)
        self.count_label.setText("")
        self.table_hint.setText("")
        self.group_box.blockSignals(True)
        self.group_box.clear()
        self.group_box.addItem("全部配置域")
        self.group_box.blockSignals(False)
        for label in (self.card_accounts, self.card_models, self.card_maxed, self.card_context):
            label.set("—", hint)

    def _rebuild_groups(self):
        current = self.group_box.currentText()
        self.group_box.blockSignals(True)
        self.group_box.clear()
        self.group_box.addItem("全部配置域")
        groups = []
        for r in self._rows_all:
            if r["group"] not in groups:
                groups.append(r["group"])
        for group in groups:
            self.group_box.addItem(group)
        if current in [self.group_box.itemText(i) for i in range(self.group_box.count())]:
            self.group_box.setCurrentText(current)
        self.group_box.blockSignals(False)

    def _fill_table(self):
        if not self._rows_all:
            self.table.setRowCount(0)
            self.count_label.setText("")
            return

        selected = self.group_box.currentText()
        rows = self._rows_all
        if selected and selected != "全部配置域":
            rows = [r for r in rows if r["group"] == selected]

        self.count_label.setText(f"显示 {len(rows)} 条")
        self.table.setRowCount(len(rows))

        colors = {"已最高": ui.c("ok"), "待提升": ui.c("warn"), "不可调": ui.c("fg3")}
        status_colors = {key: QColor(value) for key, value in colors.items()}
        bold = QFont()
        bold.setBold(True)

        self.table.setUpdatesEnabled(False)
        try:
            for idx, row in enumerate(rows):
                values = [row["model"], row["group"], row["context"], row["effort"], row["status"]]
                for col, value in enumerate(values):
                    item = QTableWidgetItem(str(value))
                    item.setTextAlignment(Qt.AlignVCenter | Qt.AlignLeft)
                    item.setToolTip(str(value))
                    if col == 4:
                        item.setFont(bold)
                        item.setForeground(status_colors.get(row["status"], QColor(ui.c("fg"))))
                    self.table.setItem(idx, col, item)
        finally:
            self.table.setUpdatesEnabled(True)

        self._update_stats(rows)

    def _update_stats(self, visible_rows=None):
        if not self._scan_result:
            return
        result = self._scan_result
        self.card_accounts.set(str(result["entries"]), "个配置域")
        self.card_models.set(str(result["controllable"]), "个可调模型")
        self.card_maxed.set(f"{result['maxed']}/{result['controllable']}", "按模型统计")
        self.card_context.set(str(result["deep_text"]), "深度思考开关")

    # ------------------------------------------------------------ 拉满
    def confirm_maximize(self):
        if self._busy:
            return

        db = dw.find_db()
        if db is None:
            self.append_log("warn", "没有找到豆包工作的配置目录，请先安装并登录豆包工作。")
            QMessageBox.warning(
                self, "豆包工作拉满", "没有找到豆包工作的配置目录，请先安装并登录豆包工作。"
            )
            return

        if dw.is_running(db):
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Warning)
            box.setWindowTitle("豆包工作还在运行")
            box.setText("写入前需要完全退出豆包工作。")
            box.setInformativeText(
                "· 强制退出豆包工作并继续 —— 当前窗口会被直接关闭，正在进行的对话、"
                "未发送的输入会丢失。\n"
                "· 取消 —— 什么都不动。\n\n"
                "建议先保存好手头内容，自己退出豆包工作后再点一次「一键拉满」。"
            )
            b_kill = box.addButton("强制退出豆包工作并继续", QMessageBox.DestructiveRole)
            b_no = box.addButton("取消", QMessageBox.RejectRole)
            box.setDefaultButton(b_no)
            box.exec()
            if box.clickedButton() is not b_kill:
                return

            self.set_busy(True)
            self._apply_after_kill = True
            self.append_log("warn", "正在退出豆包工作 …")
            self._kill_worker = _KillWorker(db)
            self._kill_worker.done.connect(self._after_kill)
            self._kill_worker.failed.connect(self._on_kill_failed)
            self._kill_worker.start()
            return

        self._start_apply()

    def _on_kill_failed(self, message):
        self.set_busy(False)
        self._apply_after_kill = False
        self.append_log("err", f"结束豆包工作失败：{message}")

    def _after_kill(self, still_running):
        self.set_busy(False)
        if still_running:
            self._apply_after_kill = False
            self.append_log("err", "豆包工作没有完全退出，请手动退出后再试。")
            return
        if not self._apply_after_kill:
            return
        self._apply_after_kill = False
        self.append_log("ok", "豆包工作已退出，正在重新检测最新配置并写入 …")
        # 重新读一遍：豆包工作退出时可能把配置刷回磁盘
        self._scan_result = None
        self._auto_apply = True
        self.scan()

    def _start_apply(self):
        if self._busy:
            return
        if dw.is_running(dw.find_db()):
            QMessageBox.warning(self, "豆包工作拉满", "豆包工作正在运行，请先完全退出。")
            return
        if not self._scan_result:
            self.append_log("warn", "还没有检测结果，请先点「只检测」。")
            return
        if not any(row["actionable"] for row in self._scan_result.get("rows") or []):
            self.append_log("warn", "没有可调整的模型配置，未写入。")
            return

        self.set_busy(True)
        self.append_log("info", "开始写入最高档 …")
        self._apply_worker = _ApplyWorker(self._scan_result, core.APP_DIR, self._log_cb)
        self._apply_worker.done.connect(self._on_applied)
        self._apply_worker.failed.connect(self._on_apply_failed)
        self._apply_worker.start()

    def _on_applied(self, result):
        self.set_busy(False)
        sinfo = result.get("shortcut_info") or {}
        ainfo = result.get("autostart_info") or {}
        shortcut_tip = ""
        if sinfo.get("ok"):
            shortcut_tip = (
                "已把「豆包工作」快捷方式改为自动拉满启动（以后双击即可；服务端重新下发菜单也会自动压成最高档）。"
                if sinfo.get("total", 0) > 0
                else ""
            )
            if sinfo.get("changed", 0) > 0:
                self.append_log("ok", f"已更新 {sinfo.get('changed')} 个豆包工作快捷方式为自动拉满启动")
        elif sinfo.get("reason") == "no_shortcut":
            shortcut_tip = "提示：没有自动改到豆包工作快捷方式，请从本工具启动或重新点一次一键拉满。"
        autostart_tip = ""
        if ainfo.get("ok"):
            if ainfo.get("guard"):
                autostart_tip = (
                    "已启用系统级启动保护：写入独立启动项并让 Windows 禁用「豆包工作」原自启项；"
                    "即使豆包工作自己把自启项改回原版，也不会再绕过启动器（重启电脑同样自动拉满）。"
                )
            elif ainfo.get("total", 0) > 0:
                autostart_tip = "已把「豆包工作」开机自启改为自动拉满启动（重启电脑也会自动压成最高档）。"
            if ainfo.get("changed", 0) > 0:
                self.append_log("ok", f"已更新豆包工作启动保护（{ainfo.get('changed')} 项）")
        tips = [t for t in (shortcut_tip, autostart_tip) if t]
        shortcut_tip = "\n".join(tips)
        if result.get("already"):
            self.append_log("ok", "已经全部是最高档，无需重复写入")
            if shortcut_tip:
                QMessageBox.information(self, "已经拉满", "配置已经全部是最高档。\n\n" + shortcut_tip)
            else:
                QMessageBox.information(
                    self, "已经拉满", "检测结果已经全部是最高档，本次不需要写入。"
                )
            self.scan()
            return
        deep_text = "已开启" if result.get("deep_on") else (
            "未找到相关配置" if not result.get("deep_found") else "未开启"
        )
        extra = ("\n\n" + shortcut_tip) if shortcut_tip else ""
        QMessageBox.information(
            self,
            "拉满完成",
            "完成：思考强度 {e} 个模型，上下文 {c} 个模型，默认选择 {d} 项，深度思考 {deep}。\n\n"
            "备份目录：\n{b}{extra}\n\n"
            "请重新打开豆包工作，新对话会直接按最高档起步。".format(
                e=result.get("effort_changed", 0),
                c=result.get("context_changed", 0),
                d=result.get("default_changed", 0),
                deep=deep_text,
                b=result.get("backup", ""),
                extra=extra,
            ),
        )
        self.append_log("ok", "写入完成，请通过桌面/开始菜单的「豆包工作」快捷方式重新打开")
        self.scan()

    def _on_apply_failed(self, message):
        self.set_busy(False)
        self.append_log("warn", f"写入失败：{message}")
        QMessageBox.critical(
            self,
            "豆包工作拉满",
            f"写入失败：{message}\n\n本次没有改动任何配置（写入已回滚）；"
            "之前几次的备份仍然在备份目录里。",
        )

    def force_quit(self):
        if self._busy:
            return
        db = dw.find_db()
        if db is None:
            QMessageBox.information(
                self, "豆包工作拉满", "没有找到豆包工作的配置目录，无法判断该结束哪个程序。"
            )
            return
        if not dw.is_running(db):
            QMessageBox.information(self, "豆包工作拉满", "豆包工作当前没有运行。")
            return

        answer = QMessageBox.question(
            self,
            "强制退出豆包工作",
            "强制退出会丢失正在进行的对话和未发送的输入（包括当前聊天窗口）。\n\n"
            "确定要退出豆包工作吗？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return

        self.set_busy(True)
        self._apply_after_kill = False
        self._kill_worker = _KillWorker(db)
        self._kill_worker.done.connect(self._on_killed)
        self._kill_worker.failed.connect(self._on_kill_failed)
        self._kill_worker.start()

    def _on_killed(self, still_running):
        self.set_busy(False)
        if still_running:
            self.append_log("err", "豆包工作仍在运行，请手动退出。")
        else:
            self.append_log("ok", "已退出豆包工作")

    def open_backup(self):
        root = Path(core.APP_DIR) / "backup"
        try:
            root.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(root)))