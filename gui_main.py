# -*- coding: utf-8 -*-
"""
WorkBuddy 参数拉满工具 · 图形界面版
作者：英介

Windows 原生窗口（Qt），不依赖浏览器。功能：
  · 一键拉满 —— 把所有模型的上下文窗口 / 思考强度默认值抬到各自最高档，
                并写入 WorkBuddy 本地存储（最后一层，不会被配置重拉覆盖）
  · 只检测   —— 只读，不改任何文件
  · 深度修复 —— 单独补写本地存储（一键拉满已自动包含，一般不用点）
"""

import html
import os
import subprocess
import sys
import time
from pathlib import Path

# 打包成 --windowed 后可执行文件没有控制台，stdout 为 None，任何 print 都会崩
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

APP_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
sys.path.insert(0, str(APP_DIR))

import workbuddy_maximize as core  # noqa: E402
import fix_local_storage as deep  # noqa: E402

from PySide6.QtCore import Qt, QThread, QTimer, Signal  # noqa: E402
from PySide6.QtGui import (  # noqa: E402
    QColor,
    QFont,
    QIcon,
    QLinearGradient,
    QPainter,
    QPen,
    QPixmap,
    QBrush,
)
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractItemView,
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

import ui_theme as ui  # noqa: E402
from doubao_work_page import DoubaoWorkPage  # noqa: E402
from trae_cn_page import TraePage  # noqa: E402

VERSION = core.VERSION  # 版本号只有 workbuddy_maximize.py 里那一个来源
TITLE = "思考强度拉满 · 上下文拉满"

SETTINGS_FILE = core.APP_DIR / "settings.json"


def load_settings() -> dict:
    """读界面设置（主题之类）。读坏了就当没有，绝不能让程序起不来。"""
    try:
        import json

        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    # 文件被手工改成了 [] 或 "abc" 这种合法 JSON 时，后面 old.update() 会炸，
    # 表现是「主题切了但下次打开又变回去」。这里直接当没设置。
    return data if isinstance(data, dict) else {}


def save_settings(data: dict):
    """原子写设置文件：写一半断电不会留下坏 JSON。"""
    try:
        old = load_settings()
        old.update(data)
        core.save_json(SETTINGS_FILE, old)
    except Exception:
        pass


# ============================================================ 数据层
def recent_uid():
    """最近聊过的账号 —— 用来决定默认显示哪个账号。

    逻辑只在核心层写一份（会跳过已删除的对话），界面直接复用：
    以前这里另写了一套、不过滤删除标记，界面上「最近」那个标记
    可能落在一个早就删掉的旧账号上。
    """
    return core.recent_uid() or None


def account_entries():
    """本机所有账号配置目录，最近聊过的账号排最前面。

    注意这里的数量是**磁盘上的目录数**，不等于「你现在有几个账号」：
    在 WorkBuddy 里删账号只从列表移除，这套配置目录会留在本机。
    所以顺带把每个账号最后一次对话的时间带上（悬停能看到），
    用户自己就能认出哪几个是以前登录留下的。
    """
    out = []
    hot = recent_uid()
    try:
        lact = core.uid_last_active()
    except Exception:
        lact = {}
    for d in core.account_dirs():
        d = Path(d)
        wb = d / "wb-product-config.json"
        try:
            mt = wb.stat().st_mtime if wb.exists() else 0
        except OSError:
            mt = 0  # 权限不足 / 文件正被写，别让整个列表刷不出来
        uid = core.uid_of(d)
        out.append({
            "uid": uid,
            "scoped": d.name,
            "dir": d,
            "mtime": mt,
            "hot": 1 if uid == hot else 0,
            "last": lact.get(uid, 0),
        })
    out.sort(key=lambda x: (x["hot"], x["mtime"]), reverse=True)
    return out


def model_rows(dirpath: Path):
    """该账号下每个可控模型的当前档位 / 目标档位。

    这里必须跟核心层的 report() 一样能扛住畸形清单：模型条目是服务端下发的，
    正常都是对象，但缓存被手改过、版本错位、写了一半断电时，会出现 null /
    数字 / 字符串混在数组里。以前这里直接 m.get() 会抛 AttributeError，
    而 Scanner 把异常吞成空表 —— 用户看到的是「这个账号下的模型都没有可调
    档位」，真正的原因一个字都看不到，命令行那边却好好的。
    """
    models = core.models_of(dirpath)
    prefs = core.prefs_of(dirpath)
    rows = []
    for m in models:
        if not isinstance(m, dict):
            continue
        mid = m.get("id")
        if not isinstance(mid, str) or not mid:
            continue
        cw = m.get("contextWindow")
        if not isinstance(cw, dict):
            cw = {}
        # 档位表统一从核心层取：那边已经把 true/false、0、非数组都排掉了
        sup = core.lengths_of(m)
        reason = m.get("reasoning")
        if not isinstance(reason, dict):
            reason = {}
        eff_sup = reason.get("supportedEfforts") or []
        if not isinstance(eff_sup, list):
            eff_sup = []
        has_eff = "effort" in reason or "defaultEffort" in reason
        if len(sup) < 2 and not eff_sup and not has_eff:
            continue

        target_ctx = None
        if len(sup) >= 2:
            target_ctx = max(sup)
            if mid.startswith("hy4") and target_ctx > core.HY4_CEILING:
                target_ctx = core.HY4_CEILING

        pref = prefs.get(mid)
        cur_ctx = (pref if isinstance(pref, int) and not isinstance(pref, bool)
                   else cw.get("defaultLength"))
        if isinstance(cur_ctx, int) and not isinstance(cur_ctx, bool) \
                and mid.startswith("hy4") and cur_ctx > core.HY4_CEILING:
            cur_ctx = core.HY4_CEILING

        target_eff = core.target_effort(reason)
        cur_eff = reason.get("defaultEffort") or reason.get("effort")

        ok = True
        if target_ctx and cur_ctx != target_ctx:
            ok = False
        if target_eff and cur_eff != target_eff:
            ok = False

        rows.append({
            "id": mid,
            "cur_ctx": cur_ctx,
            "target_ctx": target_ctx,
            "cur_eff": cur_eff,
            "target_eff": target_eff,
            "eff_sup": eff_sup,
            "no_table": not eff_sup,
            "think_off": core.thinking_default_off(m),
            "ok": ok,
        })
    # 待提升的排前面，其中目标档位高的再靠前 —— 让人一眼看到能到「极致」的有哪些
    rank = {"max": 0, "xhigh": 1, "high": 2, "medium": 3, "low": 4, "minimal": 5}
    rows.sort(key=lambda r: (r["ok"], rank.get(r["target_eff"], 9), r["id"]))
    return rows


def session_stats():
    """历史对话的档位统计。

    判断逻辑放在核心层，界面和命令行「检测」共用同一份，避免两边算法跑偏：
    以前一边按各模型自己的上限算、一边一律按 max 算，同一份数据会报出两种结论。
    """
    return core.session_stats()


def fmt_num(n):
    return f"{n:,}" if isinstance(n, int) else "—"


# ============================================================ 后台任务
class Job(QThread):
    sig_log = Signal(str, str)
    sig_step = Signal(int, int)
    sig_done = Signal(bool, str)

    def __init__(self, kind: str, uid: str | None = None):
        super().__init__()
        self.kind = kind
        # 当前选中的账号 uid。必须由窗口传进来：Job 是 QThread，拿不到窗口的
        # cur_entry，以前 _deep_write 里直接读 self.cur_entry → AttributeError。
        self.uid = uid or ""
        self._stop = False

    def log(self, text, level="info"):
        self.sig_log.emit(level, text)

    def run(self):
        try:
            core.WARNINGS.clear()  # 只报这一轮的
            if self.kind == "maximize":
                self.do_maximize()
            elif self.kind == "check":
                self.do_check()
            elif self.kind == "deep":
                self.do_deep()
        except Exception as exc:  # noqa: BLE001
            self.log(f"执行出错：{exc}", "err")
            self.sig_done.emit(False, str(exc))

    # ---------------- 一键拉满
    def do_maximize(self):
        models, src = core.find_model_list()
        if not models:
            self.log("找不到模型清单：" + core.missing_reason(), "err")
            self.sig_done.emit(False, "找不到模型清单")
            return

        targets = core.targets_from_models(models, ignore_input_cap=True)
        ctx_n = sum(1 for v in targets.values() if v[0])
        eff_n = sum(1 for v in targets.values() if v[1])
        dirs = core.account_dirs()
        running = core.check_workbuddy_running()
        total = 4 if running else 5

        self.log(f"读取模型清单：{len(models)} 个模型（{Path(src).name}）")
        self.log(f"可调上下文 {ctx_n} 个 · 可调思考强度 {eff_n} 个 · 本机账号目录 {len(dirs)} 个")
        think = core.thinking_targets(models)
        if think:
            self.log(
                f"其中 {len(think)} 个模型思考开关默认关闭：{'、'.join(sorted(think))}",
                "warn",
            )
            self.log("        这类模型不打开关就不会思考，强度调到最高也没用", "warn")
        self.sig_step.emit(1, total)

        if running:
            self.log("WorkBuddy 正在运行：软件退出时会用内存里的旧配置覆盖，本地存储那层也写不进去", "warn")

        core.begin_backup_session()
        gone = core.prune_backups()
        if gone:
            # 删备份这事必须说出来，否则「上次那份备份哪去了」永远没人答得上来
            self.log(
                f"备份只保留最近 20 次，已清理 {len(gone)} 份更早的（{gone[0]} 等）", "info"
            )
        self.log(f"步骤 1/{total}  写入每个模型的上下文偏好")
        # 用 set 记「哪些账号目录真的被改过」：两步各自返回的是「本步改了几个目录」，
        # 同一个目录两步都改是常事。以前直接 n1+n2 当成账号数，本机 6 个账号
        # 会显示成「已更新 12 个账号目录」—— 数出来的东西和事实不符。
        changed_dirs = set()

        def cb(name_dir, hit):
            if hit:
                changed_dirs.add(str(name_dir))

        n1 = core.write_context_prefs(targets, on_account=cb)
        if n1:
            self.log(f"        {n1} 个账号目录已更新", "ok")
        else:
            self.log("        没有需要改的（都已是最高档）", "info")
        self.sig_step.emit(2, total)

        self.log(f"步骤 2/{total}  写入模型默认档（上下文 + 思考强度）")
        n2 = core.write_product_cache(targets, on_account=cb)
        if n2:
            self.log(f"        {n2} 个账号目录已更新", "ok")
        else:
            self.log("        没有需要改的（都已是最高档）", "info")
        self.sig_step.emit(3, total)

        self.log(f"步骤 3/{total}  历史对话 + 定时任务按各自模型上限校正")
        n3, skip3, err3 = core.write_sessions(targets)
        if err3:
            self.log(f"        历史对话没改成：{err3}", "err")
        elif n3:
            extra = f"；{skip3} 条模型不在清单里（auto/自定义），保持原样" if skip3 else ""
            self.log(f"        {n3} 条对话已更新{extra}", "ok")
        else:
            # 「0 条对话已更新」看着像没跑成功，说清楚是本来就不用改
            self.log("        历史对话：没有需要改的（都已在各自最高档）", "info")

        n4, skip4, err4 = core.write_automations(targets, think)
        if err4:
            self.log(f"        定时任务没改成：{err4}", "err")
        elif n4 or skip4:
            extra = f"；{skip4} 个用的是 auto 之类，没动" if skip4 else ""
            self.log(f"        {n4} 个定时任务已更新{extra}", "ok" if n4 else "info")
        else:
            self.log("        定时任务：没有需要改的（都在各自最高档）", "info")
        self.sig_step.emit(4, total)

        # 一句诚实的总结：账号目录按「真被改过的目录」去重计数，对话按条数。
        # 什么都不用改时不再说「已更新 0 个」，直接说本来就是满的。
        n_acc = len(changed_dirs)
        if n_acc or n3:
            summary = f"账号目录 {n_acc} 个、对话 {n3} 条"
        else:
            summary = "本来就都是最高档，没有需要改的"

        if running:
            self.log("步骤 4/4  文件层已写完（本地存储那层没写）", "warn")
            self.log("WorkBuddy 正在运行时写不进本地存储，退出时还会用旧配置覆盖", "warn")
            self.log("请完全退出 WorkBuddy（托盘右键 → 退出）后再点一次「一键拉满」，会自动补上这一层", "info")
            self.sig_done.emit(True, f"文件层：{summary}；本地存储待补")
            return

        self.log("步骤 4/5  写入本地存储（思考强度最高优先级，配置重拉也压不掉）")
        self.sig_step.emit(4, 5)
        efforts = {m: e for m, (c, e) in targets.items() if e}
        contexts = {m: c for m, (c, e) in targets.items() if c}
        ok = self._deep_write(efforts, contexts, think)
        self.sig_step.emit(5, 5)

        self.log("步骤 5/5  完成，备份在 backup 目录", "ok")
        if ok:
            self.log("WorkBuddy 已自动打开，这次是真持久：配置重拉、重启、换号都不会掉档", "ok")
            # 这一层是靠调试端口让程序自己写 localStorage 的，端口会一直开着。
            # 不提醒的话，本机任何程序都能通过它操作 WorkBuddy，属于该说清楚的事。
            self.log(
                "注意：这次是用调试端口启动的，那个端口还开着。"
                "用完关掉 WorkBuddy 再正常打开一次，端口就关了（档位不会掉）",
                "warn",
            )
            self.sig_done.emit(True, f"文件层：{summary}；本地存储已写入")
        else:
            self.log("文件层已完成，但本地存储这一层没写成功（详见上面的错误）", "warn")
            self.sig_done.emit(True, f"文件层：{summary}；本地存储失败")

    # ---------------- 只检测
    def do_check(self):
        models, src = core.find_model_list()
        if not models:
            self.log("找不到模型清单：" + core.missing_reason(), "err")
            self.sig_done.emit(False, "找不到模型清单")
            return

        global_targets = core.targets_from_models(models, ignore_input_cap=True)
        self.log(f"开始检测（不会修改任何文件）· 模型 {len(models)} 个")
        self.sig_step.emit(1, 2)

        bad_total = 0
        for i, d in enumerate(core.account_dirs(), 1):
            # 直接复用界面上那张表算出来的结果（model_rows 已经扛住了畸形清单）。
            # 这里以前另写了一套一模一样的判断，结果两处一起漏了同样的坑：
            # `contextWindow` 是数组/字符串时 `.get` 直接抛异常，
            # 「只检测」整个失败并弹「执行出错」，而命令行 --check 好端端的；
            # `supportedLengths` 里混进 true 时还会算出一个「目标 1」的假项。
            rows = model_rows(d)
            if not rows:
                continue
            bad_items = []
            for r in rows:
                if r["ok"]:
                    continue
                if r["target_ctx"] and r["cur_ctx"] != r["target_ctx"]:
                    bad_items.append(
                        f"{r['id']} 上下文 {fmt_num(r['cur_ctx'])}→{fmt_num(r['target_ctx'])}"
                    )
                if r["target_eff"] and r["cur_eff"] != r["target_eff"]:
                    bad_items.append(
                        f"{r['id']} 强度 {r['cur_eff'] or '—'}→{r['target_eff']}"
                    )
            if bad_items:
                # 同一账号可能有多个 scoped 目录，带上短标识才分得清是哪一套
                uid = core.uid_of(d)[:8]
                label = f"{uid}/{d.name[:8]}"
                bad_total += len(bad_items)
                self.log(f"账号 {label}：{len(bad_items)} 项未拉满 —— "
                         + "，".join(bad_items[:3]), "warn")
        self.sig_step.emit(2, 2)

        # 配置读不出来的账号压根没进上面的循环，单独说一句 ——
        # 否则「全部账号、全部模型都已是各自最高档」会把它们一起打包票。
        bad_cfg = core.unreadable_accounts()
        if bad_cfg:
            self.log(
                f"另有 {len(bad_cfg)} 个账号的配置读不出来（已跳过，没算进上面的结果）："
                + "、".join(p.parent.name[:8] for p in bad_cfg[:3]),
                "warn",
            )

        # 历史对话也要报一句。以前只在卡片上显示，日志最后还写「全部…都已是
        # 各自最高档」，可历史对话里可能还有 low 的 —— 和命令行那次是同一个毛病。
        st = core.session_stats(global_targets)
        # 删掉的对话一直留在库里，必须说明白，不然「怎么就 3 条」会被当成漏统计
        del_note = f"；另有 {st['deleted']} 条已删除的对话不计入" if st["deleted"] else ""
        if st["error"]:
            self.log(
                f"历史对话：没读出来（{st['error']}）—— "
                f"{st.get('error_hint') or '关掉 WorkBuddy 再检测一次'}",
                "warn",
            )
        elif st["total"]:
            if st["low"]:
                self.log(
                    f"历史对话：{st['low']} 条未拉满（共 {st['total']} 条）{del_note}", "warn"
                )
                bad_total += st["low"]
            else:
                extra = (
                    f"；其中 {st['unknown']} 条模型不在清单里（auto 之类），保持原样"
                    if st["unknown"]
                    else ""
                )
                self.log(
                    f"历史对话：{st['total']} 条，能判断的都已最高档{extra}{del_note}", "ok"
                )
        elif st["deleted"]:
            self.log(f"历史对话：没有未删除的对话{del_note}")
        else:
            self.log("历史对话：还没有，先聊一次再看")

        bad_a, unk_a = core.report_automations(global_targets, core.thinking_targets(models))
        if bad_a:
            self.log(f"定时任务：{bad_a} 条未拉满（用的是能调档的具体模型）", "warn")
        elif unk_a:
            self.log(f"定时任务：可判断的都已是最高档（另有 {unk_a} 条用的是 auto，判断不了）")

        if bad_total == 0:
            if bad_cfg:
                self.log(
                    f"能检查的都已是各自最高档（另有 {len(bad_cfg)} 个账号配置读不出来，没检查到）",
                    "warn",
                )
                self.sig_done.emit(True, f"{len(bad_cfg)} 个账号配置读不出来")
            else:
                self.log("全部账号、全部模型都已是各自最高档", "ok")
                self.sig_done.emit(True, "全部已拉满")
        else:
            self.log(f"合计 {bad_total} 项未拉满，建议点「一键拉满」", "warn")
            self.sig_done.emit(True, f"{bad_total} 项未拉满")

    # ---------------- 深度修复
    def _deep_write(self, efforts: dict, contexts: dict, think: dict | None = None) -> bool:
        """把档位写进 WorkBuddy 的浏览器本地存储（读取优先级最高的一层）。

        调用前必须确认 WorkBuddy 已完全退出；本函数会以调试模式把它拉起来，
        让程序自己去写 localStorage，写完刷新窗口。返回是否成功。
        """
        port = deep.find_port()
        if port is None and core.check_workbuddy_running():
            # WorkBuddy 开着又没有调试端口：再启动一次只会激活已有窗口，
            # 端口永远起不来，白等 90 秒。直接说清楚怎么修。
            self.log("WorkBuddy 还开着，本地存储这一层写不进去（这是思考强度唯一稳得住的地方）", "err")
            self.log("先托盘右键退出 WorkBuddy，再点一次「一键拉满」", "warn")
            return False
        if port is None:
            exe = core.workbuddy_exe() or deep.EXE
            if exe is None or not Path(exe).exists():
                self.log("找不到 WorkBuddy 主程序（WorkBuddy.exe）", "err")
                return False
            port_to_use = deep.pick_free_port()
            if port_to_use is None:
                self.log("9222 / 9333 / 9444 都被别的程序占用了，换个端口都开不出来", "err")
                return False
            self.log(f"以调试模式启动 WorkBuddy：{exe}（端口 {port_to_use}）")
            subprocess.Popen(
                [str(exe)],
                close_fds=True,
                env=deep.debug_env(port_to_use),
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
            deadline = time.time() + 90
            while time.time() < deadline and port is None:
                if self._stop:
                    return False
                time.sleep(1.5)
                port = deep.find_port()
            if port is None:
                self.log("调试端口没起来，可能被杀毒软件拦截", "err")
                return False
        else:
            self.log(f"检测到已有调试端口 {port}")

        self.log("等待界面加载 ……")
        page = None
        deadline = time.time() + 90
        while time.time() < deadline:
            if self._stop:
                return False
            try:
                page = deep.pick_page(port)
            except Exception:
                page = None
            if page:
                break
            time.sleep(2)
        if not page:
            self.log("没有找到可操作的页面窗口", "err")
            return False
        self.log(f"目标页面：{(page.get('url') or '')[:70]}")

        # 账号后缀决定写哪套键：没有对话记录时 recent_uid() 是空的，
        # 这时写出来的键没有后缀，WorkBuddy 一个字都不读。退回「当前选中的账号」
        # 或「磁盘上最近改过的账号」，别让全新用户第一次点就白写一遍。
        # 必须在连 WebSocket **之前**算完：以前写在连上之后，中间一旦抛异常
        # （比如读不存在的 self.cur_entry），ws 已经连上却没人关 ——
        # 调试端口和句柄一起泄漏，界面还只显示一句「执行出错」。
        ns = core.recent_uid() or self.uid or core.fallback_uid()
        if not ns:
            self.log("取不到账号 ID（键名后缀），本地存储这一层可能写不进去", "warn")

        ws, buf = deep.ws_connect(page["webSocketDebuggerUrl"])
        text = ""
        try:
            deep.evaluate(ws, buf, "1+1", 900)
            result = deep.evaluate(
                ws, buf, deep.build_js(efforts, contexts, think, ns), 901
            )
            text = str(result or "")
            self.log("写入结果：")
            for line in text.splitlines()[:20]:
                level = "ok" if line.startswith("VERIFY-OK") else (
                    "err" if line.startswith("VERIFY-FAIL") else "info")
                self.log(f"        {line}", level)
            try:
                deep.evaluate(ws, buf, "setTimeout(()=>location.reload(),300),'reloading'", 902)
            except Exception:
                pass
        finally:
            try:
                ws.close()
            except Exception:
                pass
        if "VERIFY-FAIL" in text:
            self.log("本地存储写进去又丢了（回读对不上），请把「运行日志.txt」发我", "err")
            return False
        if "VERIFY-OK" not in text:
            # 页面什么都没回（脚本被拦、页面提前刷新、evaluate 拿到空值）时，
            # 以前这里按「没出现 VERIFY-FAIL」直接算成功，界面照样打「这次是真持久」，
            # 用户下次打开发现档位没变 —— 属于最坑的那种假成功。
            self.log(
                "页面没有返回校验结果（既没有 VERIFY-OK 也没有 VERIFY-FAIL），"
                "无法确认写进去了；请再点一次「深度修复」，还这样就重启 WorkBuddy 后再试",
                "err",
            )
            return False
        return True

    def do_deep(self):
        if core.check_workbuddy_running():
            self.log("WorkBuddy 正在运行，请先完全退出（托盘右键退出）再点深度修复", "err")
            self.sig_done.emit(False, "请先退出 WorkBuddy")
            return

        models, src = core.find_model_list()
        if not models:
            self.log("找不到模型清单：" + core.missing_reason(), "err")
            self.sig_done.emit(False, "找不到模型清单")
            return
        targets = core.targets_from_models(models, ignore_input_cap=True)
        efforts = {m: e for m, (c, e) in targets.items() if e}
        contexts = {m: c for m, (c, e) in targets.items() if c}
        think = core.thinking_targets(models)
        self.log(f"可写思考强度 {len(efforts)} 个、上下文 {len(contexts)} 个")
        if think:
            self.log(f"思考开关默认关闭、一并打开 {len(think)} 个：{'、'.join(sorted(think))}", "warn")
        self.sig_step.emit(1, 2)

        ok = self._deep_write(efforts, contexts, think)
        self.sig_step.emit(2, 2)
        if ok:
            self.log("完成，窗口已刷新", "ok")
            self.sig_done.emit(True, "深度修复完成")
        else:
            self.sig_done.emit(False, "写入本地存储失败")


class Poller(QThread):
    """常驻轮询 WorkBuddy 是否在运行（tasklist 比较慢，不能放主线程）。"""

    sig = Signal(bool)

    def __init__(self):
        super().__init__()
        self._stop = False

    def run(self):
        while not self._stop:
            try:
                self.sig.emit(core.check_workbuddy_running())
            except Exception:
                pass
            for _ in range(40):  # 约 4 秒
                if self._stop:
                    return
                self.msleep(100)

    def stop(self):
        self._stop = True


class Scanner(QThread):
    """刷新统计与模型表。"""

    sig = Signal(dict)

    def __init__(self, dirpath):
        super().__init__()
        self.dirpath = Path(dirpath) if dirpath else None

    def run(self):
        # 统计和表格都要各自兜住：以前 session_stats() 裸着调，它一抛异常
        # 线程就静默结束、sig 永远不发 —— 表格停在上一份数据，界面上一句报错都没有。
        try:
            sessions = session_stats()
        except Exception as exc:  # noqa: BLE001
            sessions = {
                "total": 0, "low": 0, "unknown": 0, "deleted": 0,
                "error": "统计失败",
                "error_hint": f"{type(exc).__name__}：{exc}"[:160],
            }
        data = {"rows": [], "sessions": sessions}
        if self.dirpath and self.dirpath.exists():
            try:
                data["rows"] = model_rows(self.dirpath)
            except Exception:
                data["rows"] = []
        self.sig.emit(data)


# ============================================================ 自绘控件
def draw_logo(size=40) -> QPixmap:
    dpr = 3
    pm = QPixmap(size * dpr, size * dpr)
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    g = QLinearGradient(0, 0, size, size)
    g.setColorAt(0, QColor(ui.c("accent")))
    g.setColorAt(1, QColor(ui.c("accent2")))
    p.setBrush(QBrush(g))
    p.setPen(Qt.NoPen)
    p.drawRoundedRect(0, 0, size, size, size * 0.27, size * 0.27)

    pen = QPen(QColor("#FFFFFF"))
    pen.setWidthF(size * 0.085)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)
    cx = size / 2
    p.drawLine(int(cx), int(size * 0.72), int(cx), int(size * 0.30))
    p.drawLine(int(cx), int(size * 0.30), int(size * 0.33), int(size * 0.50))
    p.drawLine(int(cx), int(size * 0.30), int(size * 0.67), int(size * 0.50))
    p.end()
    return pm


class Logo(QLabel):
    def __init__(self, size=40, parent=None):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self.setPixmap(draw_logo(size))


class StatCard(QFrame):
    def __init__(self, label, value="—", hint="", color=None, parent=None):
        super().__init__(parent)
        self.setObjectName("Stat")
        self.setFixedHeight(88)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(2)

        self.lbl_value = QLabel(value)
        self.lbl_value.setObjectName("StatValue")
        if color:
            self.lbl_value.setStyleSheet(f"color:{color};")
        self.lbl_label = QLabel(label)
        self.lbl_label.setObjectName("StatLabel")
        self.lbl_hint = QLabel(hint)
        self.lbl_hint.setObjectName("Caption")

        top = QHBoxLayout()
        top.setSpacing(6)
        top.addWidget(self.lbl_value)
        top.addStretch()
        lay.addLayout(top)
        lay.addWidget(self.lbl_label)
        lay.addWidget(self.lbl_hint)

    def set(self, value, hint=None, color=None):
        self.lbl_value.setText(value)
        if hint is not None:
            self.lbl_hint.setText(hint)
        if color:
            self.lbl_value.setStyleSheet(f"color:{color};")


class LogoLine(QFrame):
    """标题栏左侧渐变装饰线。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(1)


class ChevronCombo(QComboBox):
    """带自己画的小箭头的下拉框。

    QSS 里 `::down-arrow` 想用 border 拼一个三角形（网页上那套写法），
    Qt 不支持 —— 结果账号下拉框右侧光秃秃的，看不出是个下拉菜单。
    这里直接在控件上画一个，颜色跟着主题走，浅色/夜间都看得清。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.PointingHandCursor)

    def paintEvent(self, event):
        super().paintEvent(event)
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.Antialiasing, True)
            pen = QPen(QColor(ui.c("fg2")))
            pen.setWidth(2)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            p.setPen(pen)
            cx = self.width() - 15
            cy = self.height() / 2
            p.drawLine(int(cx - 4), int(cy - 2), int(cx), int(cy + 2))
            p.drawLine(int(cx), int(cy + 2), int(cx + 4), int(cy - 2))
        finally:
            p.end()


# ============================================================ 主窗口
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{TITLE}  v{VERSION}")
        self.setWindowIcon(QIcon(draw_logo(64)))
        # 按屏幕可用区域自适应：1366×768 这类小屏上，原来写死的 830 高会把
        # 底部「一键拉满」按钮顶到屏幕外面，用户根本点不到。
        scr = QApplication.primaryScreen()
        avail = scr.availableGeometry() if scr else None
        aw = avail.width() if avail else 1220
        ah = avail.height() if avail else 830
        w = min(1220, max(900, aw - 80))
        h = min(830, max(620, ah - 80))
        self.resize(w, h)
        self.setMinimumSize(min(1060, w), min(700, h))
        self.job = None
        self.scanner = None
        self.entries = []
        self.cur_entry = None
        self._running = False
        self._force_close = False

        wb_page = QWidget()
        wb_page.setObjectName("Root")

        self.tabs = QTabWidget()
        self.tabs.setObjectName("MainTabs")
        self.tabs.setDocumentMode(True)
        self.setCentralWidget(self.tabs)

        outer = QVBoxLayout(wb_page)
        outer.setContentsMargins(22, 16, 22, 18)
        outer.setSpacing(14)

        outer.addLayout(self._build_header())

        # 运行提示条（默认隐藏）
        self.warn_bar = QFrame()
        self.warn_bar.setObjectName("WarnBar")
        self.warn_bar.setFixedHeight(38)
        wl = QHBoxLayout(self.warn_bar)
        wl.setContentsMargins(14, 0, 14, 0)
        self.warn_label = QLabel("")
        wl.addWidget(self.warn_label)
        self.warn_bar.hide()
        outer.addWidget(self.warn_bar)

        outer.addLayout(self._build_stats())
        outer.addWidget(self._build_info())
        outer.addLayout(self._build_body(), 1)
        outer.addLayout(self._build_footer())

        self.tabs.addTab(wb_page, "WorkBuddy")
        self.trae_page = TraePage(self)
        self.tabs.addTab(self.trae_page, "TRAE CN")
        self.doubao_page = DoubaoWorkPage(self)
        self.tabs.addTab(self.doubao_page, "豆包工作")
        self.tabs.currentChanged.connect(self.on_tab_changed)

        self.append_log("info", f"工具已启动 · v{VERSION}")
        self.refresh_accounts()
        self.start_poller()

    def on_tab_changed(self, index):
        if index == 1 and hasattr(self, "trae_page"):
            self.trae_page.refresh_theme()
            self.trae_page.ensure_scanned()
        elif index == 2 and hasattr(self, "doubao_page"):
            self.doubao_page.refresh_theme()
            self.doubao_page.ensure_scanned()

    # ---------------- 头部
    def _build_header(self):
        box = QHBoxLayout()
        box.setSpacing(14)
        box.addWidget(Logo(42), 0, Qt.AlignVCenter)

        text = QVBoxLayout()
        text.setSpacing(2)
        t = QLabel(TITLE)
        t.setObjectName("H1")
        s = QLabel("WorkBuddy · 把所有模型的上下文窗口与思考强度默认值拉到各自最高档")
        s.setObjectName("Sub")
        text.addWidget(t)
        text.addWidget(s)
        box.addLayout(text)
        box.addStretch()

        self.status_dot = QLabel("●")
        self.status_dot.setStyleSheet(f"color:{ui.c('fg3')};font-size:13px;")
        self.status_text = QLabel("检测中 …")
        self.status_text.setObjectName("Sub")
        box.addWidget(self.status_dot)
        box.addWidget(self.status_text)

        ver = QLabel(f"v{VERSION}")
        self.ver_badge = ver
        self._style_badge(ver)
        box.addSpacing(8)
        box.addWidget(ver)

        # 主题切换（默认白天）
        self.btn_theme = QPushButton("")
        self.btn_theme.setObjectName("Ghost")
        self.btn_theme.setFixedHeight(28)
        self.btn_theme.setStyleSheet("font-size:11px;padding:2px 10px;")
        self.btn_theme.setCursor(Qt.PointingHandCursor)
        self.btn_theme.clicked.connect(self.toggle_theme)
        box.addSpacing(8)
        box.addWidget(self.btn_theme)
        self._sync_theme_button()
        return box

    def _style_badge(self, label):
        label.setStyleSheet(
            f"color:{ui.c('fg2')};background:{ui.c('card')};"
            f"border:1px solid {ui.c('line')};"
            "border-radius:11px;padding:3px 10px;font-size:11px;"
        )

    def _sync_theme_button(self):
        """按钮上写的是"点一下会变成什么"。"""
        if ui.is_dark():
            self.btn_theme.setText("☀ 白天")
            self.btn_theme.setToolTip("切换到白天模式")
        else:
            self.btn_theme.setText("☾ 夜间")
            self.btn_theme.setToolTip("切换到夜间模式")

    def toggle_theme(self):
        ui.set_theme("light" if ui.is_dark() else "dark")
        save_settings({"theme": ui.current_theme()})
        self.apply_theme()

    def apply_theme(self):
        """切换主题后重新上色：样式表 + 内联颜色 + 表格 + 标题栏。"""
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(ui.qss())
        self._style_badge(self.ver_badge)
        self._sync_theme_button()
        self.warn_label.setStyleSheet("")
        enable_dark_title_bar(self, ui.is_dark())
        # 内联颜色（表格 / 统计卡 / 状态点）重新按新主题渲染一遍
        self.refresh_accounts()
        self.update_status()
        if hasattr(self, "trae_page"):
            self.trae_page.refresh_theme()
        if hasattr(self, "doubao_page"):
            self.doubao_page.refresh_theme()
        self.append_log("info", f"已切换到{'夜间' if ui.is_dark() else '白天'}模式")

    # ---------------- 统计卡
    def _build_stats(self):
        row = QHBoxLayout()
        row.setSpacing(12)
        self.card_accounts = StatCard("本机账号", "—", "未开始")
        self.card_models = StatCard("可控模型", "—", "可调上下文档位")
        self.card_full = StatCard("已拉满", "—", "按当前账号统计")
        self.card_sessions = StatCard("历史对话", "—", "全部账号共用 · 不含已删除")
        for c in (self.card_accounts, self.card_models, self.card_full, self.card_sessions):
            row.addWidget(c, 1)
        return row

    # ---------------- 生效说明（谁能一直有效、谁要再跑一次）
    def _build_info(self):
        panel = QFrame()
        panel.setObjectName("InfoPanel")
        v = QVBoxLayout(panel)
        v.setContentsMargins(16, 11, 16, 12)
        v.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(8)
        title = QLabel("生效说明")
        title.setObjectName("InfoHead")
        sub = QLabel("配置写在本机文件里，重启不丢；但新出现的账号和模型，得再跑一次才会覆盖到")
        sub.setObjectName("InfoSub")
        self.btn_info = QPushButton("收起")
        self.btn_info.setObjectName("InfoToggle")
        self.btn_info.setCursor(Qt.PointingHandCursor)
        self.btn_info.setFixedWidth(56)
        self.btn_info.clicked.connect(self.toggle_info)
        head.addWidget(title)
        head.addWidget(sub)
        head.addStretch()
        head.addWidget(self.btn_info)
        v.addLayout(head)

        self.info_body = QWidget()
        cols = QHBoxLayout(self.info_body)
        cols.setContentsMargins(0, 2, 0, 0)
        cols.setSpacing(24)
        cols.addLayout(self._info_column(
            "一直有效", "ok",
            ["重启电脑、关机、隔天再开",
             "断网离线使用",
             "换回原来的账号登录",
             "已经存在的历史对话"]), 1)
        cols.addLayout(self._info_column(
            "需要再点一次「一键拉满」", "warn",
            ["新登录一个没用过的账号",
             "WorkBuddy 上了新模型",
             "手动在模型菜单里调低过",
             "重置设置 / 清缓存 / 大版本更新"]), 1)
        v.addWidget(self.info_body)

        # 特例说明：有的模型思考是默认关的，光调强度没用（内容由扫描结果动态填）
        self.info_note = QLabel("")
        self.info_note.setObjectName("InfoText")
        self.info_note.setWordWrap(True)
        self.info_note.setVisible(False)
        v.addWidget(self.info_note)
        return panel

    def _info_column(self, title, kind, items):
        col = QVBoxLayout()
        col.setSpacing(5)
        t = QLabel(f"● {title}")
        t.setObjectName("InfoTagOk" if kind == "ok" else "InfoTagWarn")
        col.addWidget(t)
        for it in items:
            lb = QLabel(f"· {it}")
            lb.setObjectName("InfoText")
            col.addWidget(lb)
        col.addStretch()
        return col

    def toggle_info(self):
        show = not self.info_body.isVisible()
        self.info_body.setVisible(show)
        if hasattr(self, "info_note"):
            self.info_note.setVisible(show)
        self.btn_info.setText("收起" if show else "展开")

    # ---------------- 主体
    def _build_body(self):
        row = QHBoxLayout()
        row.setSpacing(12)

        # 左：模型清单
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
        self.account_box = ChevronCombo()
        self.account_box.setFixedHeight(30)
        self.account_box.currentIndexChanged.connect(self.on_account_changed)
        head.addWidget(self.account_box)
        lv.addLayout(head)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["模型", "上下文窗口", "思考强度", "状态"])
        # 表头默认居中，可第一列（模型名）是左对齐的，标题会飘在中间显得歪。
        # 把第一列表头也改左对齐，跟下面的模型名对齐。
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
        self.table.setColumnWidth(1, 172)
        self.table.setColumnWidth(2, 128)
        self.table.setColumnWidth(3, 86)
        self.table.verticalHeader().setDefaultSectionSize(36)
        lv.addWidget(self.table, 1)

        # 档位天花板说明（不同模型能到的最高档不一样）
        self.table_hint = QLabel("")
        self.table_hint.setObjectName("InfoText")
        self.table_hint.setWordWrap(True)
        self.table_hint.setMinimumHeight(18)
        lv.addWidget(self.table_hint)

        # 右：日志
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
        # 长时间开着不关也不会把内存吃满
        self.log_box.document().setMaximumBlockCount(3000)
        rv.addWidget(self.log_box, 1)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFixedHeight(6)
        self.progress.setTextVisible(False)
        rv.addWidget(self.progress)

        row.addWidget(left, 3)
        row.addWidget(right, 2)
        return row

    # ---------------- 底部
    def _build_footer(self):
        row = QHBoxLayout()
        row.setSpacing(10)

        self.footer_hint = QLabel("正在检测 WorkBuddy 运行状态 …")
        self.footer_hint.setObjectName("Caption")
        row.addWidget(self.footer_hint)
        row.addStretch()

        self.btn_backup = QPushButton("打开备份")
        self.btn_backup.setObjectName("Ghost")
        self.btn_backup.clicked.connect(self.open_backup)

        self.btn_check = QPushButton("只检测")
        self.btn_check.setObjectName("Ghost")
        self.btn_check.clicked.connect(lambda: self.start_job("check"))

        self.btn_deep = QPushButton("深度修复")
        self.btn_deep.setObjectName("Ghost")
        self.btn_deep.clicked.connect(self.confirm_deep)

        self.btn_max = QPushButton("一键拉满")
        self.btn_max.setObjectName("Primary")
        self.btn_max.clicked.connect(self.confirm_maximize)

        for b in (self.btn_backup, self.btn_check, self.btn_deep):
            b.setFixedHeight(40)
            b.setMinimumWidth(96)
        self.btn_max.setFixedHeight(40)
        self.btn_max.setMinimumWidth(132)

        row.addWidget(self.btn_backup)
        row.addWidget(self.btn_check)
        row.addWidget(self.btn_deep)
        row.addSpacing(6)
        row.addWidget(self.btn_max)
        return row

    # ---------------- 数据刷新
    def refresh_accounts(self):
        # 顺带重找一次 WorkBuddy.exe：「先开工具、后装 WorkBuddy」也能立刻反映过来
        try:
            core.workbuddy_exe(refresh=True)
        except Exception:
            pass
        self.entries = account_entries()
        cur = self.account_box.currentIndex()
        self.account_box.blockSignals(True)
        self.account_box.clear()
        if not self.entries:
            # 空下拉框看起来像控件坏了：一个白框，什么都没有。
            # 放一项占位，顺便告诉用户为什么是空的。
            self.account_box.addItem("（没有账号）")
        for e in self.entries:
            tag = " · 最近" if e.get("hot") else ""
            self.account_box.addItem(f"账号 {e['uid'][:8]} · {e['scoped'][:8]}{tag}")
        # 每项挂个悬停提示：这个账号最后一次对话是哪天。
        # 目录数比账号列表多时，靠它认得出哪几个是以前的登录留下的。
        for i, e in enumerate(self.entries):
            day = core.fmt_day(e.get("last"))
            tip = (f"最后对话：{day}" if day else "没有对话记录（可能是以前登录留下的目录）")
            self.account_box.setItemData(i, tip, Qt.ToolTipRole)
        self.account_box.blockSignals(False)

        n_uid = len({e["uid"] for e in self.entries})
        n_dir = len(self.entries)
        self.card_accounts.set(
            str(n_uid),
            f"{n_dir} 个配置目录",
            ui.c("ok") if self.entries else ui.c("warn"),
        )
        # 这个数字最容易被误解成「我有几个账号」，把口径直接挂在卡片上
        for w in (self.card_accounts.lbl_value, self.card_accounts.lbl_hint,
                  self.card_accounts.lbl_label):
            w.setToolTip(
                f"磁盘上有 {n_uid} 个账号、{n_dir} 个配置目录。\n"
                "在 WorkBuddy 里删掉账号只会从账号列表移除，本机这套配置目录会留着，\n"
                "所以这里可能比你现在能看到的账号多。\n"
                "旧目录照样会被校正一遍，对使用没有影响。"
            )
        if self.entries:
            idx = cur if 0 <= cur < len(self.entries) else 0
            self.account_box.setCurrentIndex(idx)
            self.cur_entry = self.entries[idx]
            self.scan_current()
        else:
            # 没有账号时别留着上一次的表格数据，也别让下拉框停在空框上。
            # 具体「为什么没有」由 update_status 按状态说清楚（没装 / 没登录）。
            self.cur_entry = None
            self.fill_table([])
            self.card_models.set("0", "个可调档位的模型")
            self.card_full.set("—", "还没有账号")
        # 两个分支都要更新状态条：用户刚登录完（目录从无变有）时走的是上面那支，
        # 以前那里不调 update_status，状态条会一直停在「还没登录过」，
        # 只有重启工具才变 —— 明明账号已经出来了，顶部还说没登录。
        self.update_status()

    def on_account_changed(self, idx):
        if 0 <= idx < len(self.entries):
            self.cur_entry = self.entries[idx]
            self.scan_current()

    def scan_current(self):
        if not self.cur_entry:
            return
        # 每次扫描带一个序号：快速切账号 / 连点主题时会有多个 Scanner 同时在跑，
        # 谁先跑完谁先回来，没有序号的话旧账号的结果会把新账号的表格覆盖掉。
        self._scan_seq = getattr(self, "_scan_seq", 0) + 1
        seq = self._scan_seq
        target = Path(self.cur_entry["dir"])
        old = getattr(self, "scanner", None)
        self.scanner = Scanner(target)
        self.scanner.sig.connect(lambda data, s=seq: self.apply_scan(data, s))
        self.scanner.start()
        # 旧的扫描线程如果还没跑完，必须留着引用 —— QThread 被回收时
        # 底层线程还在跑会直接让进程崩掉（QThread: Destroyed while running）
        if old is not None and old.isRunning():
            self._trash = [t for t in getattr(self, "_trash", []) if t.isRunning()]
            self._trash.append(old)

    def apply_scan(self, data, seq=None):
        if seq is not None and seq != getattr(self, "_scan_seq", 0):
            return  # 过期的扫描结果，直接丢
        rows = data.get("rows") or []

        # 该账号下思考默认关闭的模型（有些模型没有档位、进不了表格，
        # 但开关照样要开，所以按完整模型清单算，别只看表格行）
        think_all = []
        if self.cur_entry:
            try:
                think_all = sorted(
                    core.thinking_targets(core.models_of(self.cur_entry["dir"]))
                )
            except Exception:
                think_all = []
        self._think_all = think_all

        self.fill_table(rows)

        ok_n = sum(1 for r in rows if r["ok"])
        self.card_models.set(str(len(rows)), "个可调档位的模型")
        self.card_full.set(
            f"{ok_n}/{len(rows)}" if rows else "—",
            "全部最高档" if rows and ok_n == len(rows) else "存在未拉满项",
            ui.c("ok") if rows and ok_n == len(rows) else ui.c("warn"),
        )

        st = data.get("sessions") or {}
        total, low = st.get("total", 0), st.get("low", 0)
        unknown = st.get("unknown", 0)
        deleted = st.get("deleted", 0)
        # 删掉的对话不会真从库里消失（本机 186 条里 179 条是删掉的），
        # 卡片只显示「有效」条数，但删掉多少必须写出来，
        # 否则「怎么只剩 3 条」没法解释，看着像漏统计。
        del_hint = f" · {fmt_num(deleted)} 条已删除" if deleted else ""
        if st.get("error"):
            # 数据库被占用/损坏/无权限时，显示成 0 条 + 「全部最高档」等于在骗人。
            # 卡片只有一行位置，放结论；具体怎么处理挂 tooltip。
            self.card_sessions.set("—", f"没读出来：{st['error']}", ui.c("warn"))
            tip = st.get("error_hint") or "关掉 WorkBuddy 再试一次"
            for w in (self.card_sessions.lbl_value, self.card_sessions.lbl_hint):
                w.setToolTip(tip)
        elif total == 0 and deleted:
            self.card_sessions.set("0", "没有未删除的对话" + del_hint, ui.c("fg3"))
        elif total == 0:
            # 全新机器一条会话都没有：以前会显示「0 / 全部最高档」并标成绿色，
            # 看着像「检查过了、一切都满」，其实压根没东西可查。
            self.card_sessions.set("0", "还没有历史对话", ui.c("fg3"))
        elif low == 0:
            hint = "全部最高档" if not unknown else f"已识别全部最高 · {unknown} 条模型未识别"
            self.card_sessions.set(fmt_num(total), hint + del_hint, ui.c("ok"))
        else:
            self.card_sessions.set(fmt_num(total), f"{low} 条未拉满" + del_hint, ui.c("warn"))

        # 特例说明：思考开关默认关闭的模型，跟着扫描结果一起更新
        think_off = getattr(self, "_think_all", None) or [
            r["id"] for r in rows if r.get("think_off")
        ]
        if think_off:
            self.info_note.setText(
                f"· 特例：{' / '.join(think_off)} 的「思考」默认关闭，不打开关就不会思考"
                "（强度再高也白搭）；「一键拉满」会把开关一起写开。"
            )
            self.info_note.setVisible(self.info_body.isVisible())
        else:
            self.info_note.setVisible(False)

    def fill_table(self, rows):
        self.table.setRowCount(0)
        self.table.setRowCount(len(rows))
        for i, r in enumerate(rows):
            name = QTableWidgetItem(r["id"])
            name.setForeground(QColor(ui.c("fg")))

            tc = r["target_ctx"]
            cc = r["cur_ctx"]
            if tc:
                txt = fmt_num(tc) if cc == tc else f"{fmt_num(cc)} → {fmt_num(tc)}"
            else:
                txt = "不可调"
            it_ctx = QTableWidgetItem(txt)
            if not tc:
                it_ctx.setForeground(QColor(ui.c("fg3")))
            else:
                it_ctx.setForeground(QColor(ui.c("ok") if cc == tc else ui.c("warn")))

            te, ce = r["target_eff"], r["cur_eff"]
            sup = r.get("eff_sup") or []
            if te:
                txt_e = te if ce == te else f"{ce or '—'} → {te}"
            else:
                txt_e = "不可调"
            it_eff = QTableWidgetItem(txt_e)
            if not te:
                it_eff.setForeground(QColor(ui.c("fg3")))
            else:
                it_eff.setForeground(QColor(ui.c("ok") if ce == te else ui.c("warn")))
                if te != "max":
                    if sup:
                        tip = f"该模型只提供 {' / '.join(sup)}，没有 max 档 —— {te} 就是它的最高档"
                    else:
                        tip = (
                            "该模型在服务端清单里没有档位表（只有 effort 字段），"
                            f"前端此时最高只认到 high，已按 {te} 写入"
                        )
                    it_eff.setToolTip(tip)
                else:
                    it_eff.setToolTip("已是最高档 max")

            # 「最高」指 max；模型本身没有 max 档的，状态写「已是上限」免得看着像没拉满
            if not r["ok"]:
                st = QTableWidgetItem("待提升")
                st.setForeground(QColor(ui.c("warn")))
            elif r.get("think_off"):
                # 这类模型 onlyReasoning=false，软件里「思考」默认是关的：
                # 强度到顶也没用，必须把开关打开才会真思考
                st = QTableWidgetItem("需开思考")
                st.setForeground(QColor(ui.c("warn")))
                st.setToolTip(
                    "该模型的「思考」开关在软件里默认是关闭的（只有 onlyReasoning=true 的"
                    "模型才默认开）。强度已按上限写入，但开关不开就等于不思考。"
                    "点「一键拉满 / 深度修复」时工具会自动把开关写开；"
                    "如果模型菜单里仍显示关闭，手动点一次即可。"
                )
            elif te and te != "max":
                st = QTableWidgetItem("已是上限")
                st.setForeground(QColor(ui.c("ok")))
                if sup:
                    st.setToolTip(f"该模型最高只有 {te} 档（{' / '.join(sup)}），已按上限写入")
                else:
                    st.setToolTip(f"服务端未给档位表，按最高可用档 {te} 写入")
            else:
                st = QTableWidgetItem("最高")
                st.setForeground(QColor(ui.c("ok")))
            f = st.font()
            f.setBold(True)
            st.setFont(f)

            for col, item in enumerate((name, it_ctx, it_eff, st)):
                item.setTextAlignment(
                    Qt.AlignVCenter | (Qt.AlignLeft if col == 0 else Qt.AlignHCenter)
                )
                self.table.setItem(i, col, item)

        self.update_table_hint(rows)

    def empty_table_hint(self):
        """表格为空时的那句话 —— 得说清楚是「没装」「没登录」还是「真没档位」。"""
        if self.entries:
            # 账号目录有了、但清单还是空的：这是「刚登录完、WorkBuddy
            # 还没把模型列表拉下来」的典型样子。以前这里一律说「服务端清单里
            # 没给档位信息」，看着像服务端的问题，其实只差再打开一次软件。
            d = self.cur_entry["dir"] if self.cur_entry else None
            try:
                has_models = bool(d) and bool(core.models_of(Path(d)))
            except Exception:
                has_models = True
            if not has_models:
                # 「文件在但读不出来（半截 JSON / 被改成数组 / 干脆是个目录）」
                # 和「压根没有清单」是两件事：前者要用户去处理那个文件，
                # 后者只是软件还没拉下来。以前两种情况说同一句话。
                cfg = Path(d) / "wb-product-config.json" if d else None
                if cfg is not None and cfg.exists():
                    return ("这个账号的模型配置文件读不出来（可能是坏的 JSON）—— "
                            "工具没敢动它。先看 WorkBuddy 自己能不能正常用；"
                            "要修的话把它改名成 wb-product-config.json.bak，"
                            "再重启 WorkBuddy 让它重新拉一份")
                # 措辞要同时适用「它没开着」和「它就开着」两种情况：
                # 它开着的时候说「先打开一次」会自相矛盾。
                return ("这个账号的配置里还没有模型清单 —— 让 WorkBuddy 正常进一次主界面"
                        "（它会把模型列表拉下来），再回来点刷新")
            return "这个账号下的模型都没有可调档位（服务端清单里没给档位信息）"
        # 直接复用核心层的判断，免得这里的措辞和日志、状态条各说一套
        return "还没有可显示的模型 —— " + core.missing_reason()

    def update_table_hint(self, rows):
        """按各模型实际天花板统计，说明为什么有的显示 xhigh / high 而不是 max。"""
        caps = {}
        for r in rows:
            te = r["target_eff"]
            if te:
                caps[te] = caps.get(te, 0) + 1
        if not rows:
            # 以前这里清空文字，表格区就是一大片空白，看着像加载失败
            self.table_hint.setText(self.empty_table_hint())
            return
        if not caps:
            self.table_hint.setText("这个账号下的模型都没有可调档位（服务端清单里没给档位信息）")
            return
        order = ["max", "xhigh", "high", "medium", "low", "minimal"]
        parts = [f"{k} {caps[k]}" for k in order if k in caps]
        no_max = sum(v for k, v in caps.items() if k != "max")
        text = "档位天花板：" + " · ".join(parts)
        if no_max:
            text += f"；其中 {no_max} 个模型没有 max 档，已按各自上限写入"
        think_off = getattr(self, "_think_all", None) or [
            r["id"] for r in rows if r.get("think_off")
        ]
        if think_off:
            text += f"；{len(think_off)} 个思考默认关，需开一次"
        self.table_hint.setText(text)

    # ---------------- 运行状态轮询
    def start_poller(self):
        self.poller = Poller()
        self.poller.sig.connect(self.on_running_state)
        self.poller.start()

    def on_running_state(self, running: bool):
        self._running = bool(running)
        # 用户很可能就是开着这个工具去装 WorkBuddy、去登录的：
        # 这里只更新「在不在跑」的话，他登录完回来看到的还是「还没登录过」，
        # 只能重启工具。所以顺带比一下账号目录数 —— 变了就整体重读一遍。
        # （glob 三十来个目录，4 秒一次，开销可以忽略；exe 的重找不在这里做。）
        try:
            n = len(core.account_dirs())
        except Exception:
            n = len(self.entries)
        if n != len(self.entries):
            self.refresh_accounts()
            return
        self.update_status()

    def wb_state(self) -> str:
        """这台电脑上的 WorkBuddy 现在是什么情况。

        noinstall 压根没找到 WorkBuddy.exe
        nologin   装了但还没登录过（没有配置文件目录）
        running   登录过、而且正在运行
        ready     登录过、只是没开着 —— 可以开始

        判断顺序是「缺什么先说缺什么」：没登录的时候，就算它正开着，
        告诉用户「建议先退出」也没用 —— 他退出了照样一条数据都读不到。
        """
        if not self.entries:
            try:
                if core.workbuddy_exe():
                    return "nologin"
            except Exception:
                pass
            return "noinstall"
        if getattr(self, "_running", False):
            return "running"
        return "ready"

    def note_state(self, state):
        """状态变化时往日志里说一句（4 秒轮询一次，不能每次都刷）。

        只记「没装 / 没登录」这两种需要用户动手的情况；
        「未运行、可以开始」底部那行已经写了，不必再往日志里加一行噪音。
        """
        if state == getattr(self, "_last_state", None):
            return
        self._last_state = state
        if state in ("nologin", "noinstall"):
            self.append_log("warn", core.missing_reason())

    def update_status(self):
        """按当前状态上色并给下一步（切主题后也要重跑一次）。"""
        state = self.wb_state()
        self.note_state(state)
        running = bool(getattr(self, "_running", False))

        if state == "running":
            self.status_dot.setStyleSheet(f"color:{ui.c('warn')};font-size:13px;")
            self.status_text.setText("WorkBuddy 正在运行")
            self.warn_label.setText(
                "WorkBuddy 正在运行 —— 建议先退出。"
                "点「一键拉满」时会给你「强制退出 WorkBuddy」的选项"
            )
            self.warn_bar.show()
            self.footer_hint.setText("WorkBuddy 正在运行 · 点「一键拉满」可让它帮你强制退出")
        elif state == "ready":
            self.status_dot.setStyleSheet(f"color:{ui.c('ok')};font-size:13px;")
            self.status_text.setText("WorkBuddy 未运行")
            self.warn_bar.hide()
            self.footer_hint.setText("WorkBuddy 已完全退出 · 可以开始")
        elif state == "nologin":
            self.status_dot.setStyleSheet(f"color:{ui.c('warn')};font-size:13px;")
            self.status_text.setText(
                "WorkBuddy 还没登录过" + ("（正在运行）" if running else "")
            )
            self.warn_label.setText(
                "WorkBuddy 还没登录过 —— "
                + ("在它自己的界面里登录一次就行，工具这边不用管"
                   if running else "先打开它登录一次（会自动建好配置），再回来")
                + "；登录后配置里才有模型清单可以调"
            )
            self.warn_bar.show()
            self.footer_hint.setText("先去 WorkBuddy 登录一次，工具才读得到模型清单")
        else:
            self.status_dot.setStyleSheet(f"color:{ui.c('fg3')};font-size:13px;")
            self.status_text.setText("没找到 WorkBuddy")
            self.warn_label.setText(
                "这台电脑上没找到 WorkBuddy —— 本工具改的是 WorkBuddy 自己的配置，"
                "请先安装 WorkBuddy 并登录一次"
            )
            self.warn_bar.show()
            self.footer_hint.setText("没找到 WorkBuddy，请先安装并登录，再回来点「一键拉满」")

        # 表格为空时，表格下面那句话也是「缺哪一步」的一部分：
        # 状态从「没装」变成「没登录」时它得跟着变。以前只有重新扫描才改它，
        # 于是会出现「顶上说没找到 WorkBuddy、表格下面说还没登录」这种自相矛盾的同屏。
        if not self.entries:
            self.table_hint.setText(self.empty_table_hint())

    # ---------------- 日志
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
            f'<span style="color:{color}">{html.escape(text)}</span>'
        )
        sb = self.log_box.verticalScrollBar()
        sb.setValue(sb.maximum())
        # 同时落盘一份，出问题时能直接看是哪一步断的
        try:
            # 用 core.APP_DIR：装在 Program Files 时会自动退回用户目录
            base = core.APP_DIR
            log_path = base / "运行日志.txt"
            # 超过 2MB 就换一份旧的，避免几年后堆成几百兆
            try:
                if log_path.exists() and log_path.stat().st_size > 2 * 1024 * 1024:
                    old = base / "运行日志.old.txt"
                    if old.exists():
                        old.unlink()
                    log_path.replace(old)
            except Exception:
                pass
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {text}\n")
        except Exception:
            pass

    # ---------------- 动作
    def set_busy(self, busy: bool):
        for b in (self.btn_backup, self.btn_check, self.btn_deep, self.btn_max):
            b.setEnabled(not busy)
        self.account_box.setEnabled(not busy)

    def confirm_maximize(self):
        running = core.check_workbuddy_running()
        if running:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Warning)
            box.setWindowTitle("WorkBuddy 还在运行")
            box.setText("检测到 WorkBuddy 正在运行，关掉再拉满才能把「思考开关」那一层也写进去。")
            box.setInformativeText(
                "· 强制退出 WorkBuddy —— 交给系统后台任务：关掉 → 写入 → 自动重新打开。\n"
                "  正在生成的回答、还没发出去的字会丢，救不回来。整个过程约 40 秒。\n"
                "· 仍要继续 —— 只写配置文件和历史对话（这两层能写进去），\n"
                "  思考开关要等下次完全退出后再点一次才会补上。\n"
                "· 取消 —— 什么都不动。\n\n"
                "也可以自己退：右下角托盘图标右键 → 退出（只关窗口不算），"
                "退完再点一次「一键拉满」。"
            )
            b_kill = box.addButton("强制退出 WorkBuddy", QMessageBox.DestructiveRole)
            b_go = box.addButton("仍要继续（效果打折）", QMessageBox.ActionRole)
            b_no = box.addButton("取消", QMessageBox.RejectRole)
            box.setDefaultButton(b_no)  # 回车不会误杀，强退必须手动点
            box.exec()
            clicked = box.clickedButton()
            if clicked is b_kill:
                self.append_log(
                    "warn", "把「重启 + 写入」交给系统后台任务（本工具跟 WorkBuddy 同组，自己动手会被连坐）…"
                )
                ok, msg = core.detach_fix(5)
                if ok:
                    self.set_busy(True)  # 关窗前的 2 秒里别再点第二次
                    self.append_log("ok", msg)
                    self.append_log(
                        "info",
                        "WorkBuddy 会在约 8 秒后自己关掉再打开；本窗口跟着关闭是正常的。"
                        "约 40 秒后重开本工具，数字应该变成全满"
                        "（它这次是带着调试端口启动的，用完后关掉重开一次端口就关了）",
                    )
                    self.progress.setValue(12)
                    QTimer.singleShot(2200, self.close)
                    return
                self.append_log("err", f"后台任务没起来：{msg}")
                self.append_log("warn", "退回老办法：直接结束 WorkBuddy（这一层可能写不进去）")
                if not core.kill_workbuddy():
                    self.append_log(
                        "err",
                        "没能退出（可能权限不足）—— 请在任务管理器里手动结束 WorkBuddy.exe",
                    )
                    return
                self.append_log("ok", "WorkBuddy 已退出，继续拉满")
            elif clicked is b_go:
                self.append_log(
                    "warn", "WorkBuddy 仍在运行：只写文件层，本地存储（思考开关）这次会跳过"
                )
            else:
                self.append_log("warn", "已取消，没有改动任何文件")
                return
        self.start_job("maximize")

    def confirm_deep(self):
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle("深度修复")
        box.setText("深度修复要 WorkBuddy 完全退出才能做。")
        box.setInformativeText(
            "它做的事情：把「你曾经手动选过的档位」记录改成最高档。\n"
            "这类记录锁在软件自己的数据库里，不能直接改文件，\n"
            "所以最后会用调试模式帮你打开一次 WorkBuddy，让它自己写下来。\n\n"
            "· 强制退出 WorkBuddy —— 我帮你结束进程再开始（未保存的输入会丢）\n"
            "· 我已经退出了 —— 直接开始\n"
            "· 取消"
        )
        b_kill = box.addButton("强制退出 WorkBuddy", QMessageBox.DestructiveRole)
        b_ok = box.addButton("我已经退出了，开始", QMessageBox.AcceptRole)
        b_no = box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(b_no)
        box.exec()
        clicked = box.clickedButton()
        if clicked is b_kill:
            self.append_log("warn", "把「重启 + 写入」交给系统后台任务（避免被连坐）…")
            ok, msg = core.detach_fix(3)
            if ok:
                self.set_busy(True)
                self.append_log("ok", msg)
                self.append_log(
                    "info",
                    "WorkBuddy 会自己关掉再打开；本窗口跟着关闭属正常。约 40 秒后重开本工具即可",
                )
                self.progress.setValue(12)
                QTimer.singleShot(2200, self.close)
                return
            self.append_log("err", f"后台任务没起来：{msg}")
            self.append_log("warn", "退回老办法：直接结束 WorkBuddy")
            if not core.kill_workbuddy():
                self.append_log("err", "没能退出（可能权限不足），请手动结束 WorkBuddy.exe")
                return
            self.append_log("ok", "WorkBuddy 已退出，开始深度修复")
        elif clicked is b_ok:
            if core.check_workbuddy_running():
                self.append_log("warn", "WorkBuddy 还在运行，请先完全退出再试")
                return
        else:
            # 点「取消」，以及**直接点右上角 ×** 关掉对话框都会走到这里
            # （这时 clickedButton() 返回 None）。以前没有这个分支，关窗口会被
            # 当成「确认」直接开跑，用户以为取消了其实在改数据。
            self.append_log("info", "已取消，没有做任何改动")
            return
        self.start_job("deep")

    def start_job(self, kind):
        if self.job and self.job.isRunning():
            # 刚点完「完成」那一瞬间线程可能还没真正 return，等它一下再判断，
            # 别让用户在这几百毫秒里点按钮只换来一句「请稍等」。
            self.job.wait(1500)
        if self.job and self.job.isRunning():
            self.append_log("warn", "上一个任务还在执行，请稍等")
            return
        self.progress.setValue(5)
        self.set_busy(True)
        names = {"maximize": "一键拉满", "check": "只检测", "deep": "深度修复"}
        self.append_log("info", f"—— 开始{names[kind]} ——")

        self.job = Job(kind, uid=(self.cur_entry or {}).get("uid"))
        self.job.sig_log.connect(self.append_log)
        self.job.sig_step.connect(self.on_step)
        self.job.sig_done.connect(self.on_done)
        self.job.start()

    def on_step(self, cur, total):
        self.progress.setValue(int(cur / max(total, 1) * 100))

    def on_done(self, ok, msg):
        self.set_busy(False)
        self.progress.setValue(100 if ok else 0)
        # 有些账号的配置文件读不出来 / 写不进去，以前是被静默吞掉的
        #
        # 注意参数顺序是 (级别, 内容)。这里原来写反了成 append_log(警告内容, "warn")，
        # 结果整段警告在日志里显示成一行字面量「warn」—— 真正的原因（哪个文件只读、
        # 哪套配置损坏）一个字都看不见，等于白收集。
        for w in list(getattr(core, "WARNINGS", []) or [])[:10]:
            self.append_log("warn", w)
        if ok:
            self.append_log("ok", f"—— 完成：{msg} ——")
        else:
            self.append_log("err", f"—— 结束：{msg} ——")
        QTimer.singleShot(300, self.refresh_accounts)

    def open_backup(self):
        p = core.BACKUP_ROOT
        if not p.exists():
            self.append_log("warn", "还没有备份（第一次运行后才会生成）")
            return
        try:
            os.startfile(str(p))  # noqa: S606
        except Exception as exc:  # noqa: BLE001
            self.append_log("err", f"打开备份目录失败：{exc}")

    # ---------------- 收尾
    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        enable_dark_title_bar(self, ui.is_dark())

    def closeEvent(self, event):  # noqa: N802
        """关窗时先让后台线程停下。

        QThread 还在跑就被销毁，Qt 会直接 abort（用户看到的是「程序闪退」）。
        以前只等 1.5 秒，碰上正在等端口（每次 sleep 1.5~2 秒）就等不到。
        现在的做法：给足时间等它自己收工；实在停不下来就先不关窗口，
        用户再点一次叉才强退（所有写入都已经落盘，强退不会丢数据）。
        """
        job = getattr(self, "job", None)
        if job is not None and job.isRunning():
            job._stop = True
            if not job.wait(8000):
                if getattr(self, "_force_close", False):
                    # 第二次点叉：直接结束进程，避免 QThread 被销毁时崩溃
                    os._exit(0)
                self._force_close = True
                self.append_log(
                    "warn", "后台任务还在收尾，等它写完再关；急的话再点一次右上角的叉"
                )
                event.ignore()
                return

        # 扫描线程也得等一等。QThread 还在跑的时候被 Python 回收掉，
        # Qt 会直接 abort —— 用户看到的就是「关窗口时闪退」，还查不出原因。
        # 扫描本身只是读几个 JSON，正常几十毫秒就完，等 3 秒足够。
        for t in [getattr(self, "scanner", None)] + list(getattr(self, "_trash", None) or []):
            try:
                if t is not None and t.isRunning():
                    t.wait(3000)
            except Exception:
                pass

        # TRAE CN / 豆包工作页签里的后台线程同样不能带着跑就销毁
        try:
            for attr, title in (("trae_page", "TRAE 页签"), ("doubao_page", "豆包工作页签")):
                page = getattr(self, attr, None)
                if page is None:
                    continue
                workers = [getattr(page, worker, None) for worker in ("_scanner", "_apply_worker", "_kill_worker")]
                running = [t for t in workers if t is not None and t.isRunning()]
                if running:
                    for t in running:
                        t.wait(8000)
                    if any(t.isRunning() for t in running):
                        if getattr(self, "_force_close", False):
                            # 第二次点叉：直接结束进程，避免 QThread 被销毁时崩溃
                            os._exit(0)
                        self._force_close = True
                        self.append_log("warn", f"{title}还有后台任务在收尾，等它完成再关；急的话再点一次右上角的叉")
                        event.ignore()
                        return
        except Exception:
            pass

        # 轮询线程放到最后才停：上面任何一步决定「这次先不关」时，状态条和
        # 底部提示必须继续刷新。以前它排在最前面，被拒绝关窗后轮询已经死了，
        # 窗口留着却再也不更新状态，用户只能再点一次叉强退。
        #
        # 它平时 100ms 内就收工，但卡在 tasklist 兜底里时最长能拖 15 秒
        # （进程快照失败才会走那条路）。等不到就不能带着活线程销毁窗口，
        # 也不能干等 15 秒 —— 沿用上面的规矩：先不关，再点一次叉强退。
        try:
            poller = getattr(self, "poller", None)
            if poller is not None and poller.isRunning():
                poller.stop()
                if not poller.wait(4000):
                    if getattr(self, "_force_close", False):
                        os._exit(0)
                    self._force_close = True
                    self.append_log("warn", "状态轮询还没停下来，再点一次右上角的叉即可关闭")
                    event.ignore()
                    return
        except Exception:
            pass

        try:
            for attr in ("trae_page", "doubao_page"):
                page = getattr(self, attr, None)
                if page is not None:
                    page._timer.stop()
        except Exception:
            pass

        super().closeEvent(event)


def enable_dark_title_bar(win, dark=True):
    """让 Windows 标题栏跟着主题走：深色模式深色标题栏，白天模式浅色。"""
    try:
        import ctypes

        hwnd = int(win.winId())
        value = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)
            ) == 0:
                break
    except Exception:
        pass


_MUTEX_HANDLE = None


def single_instance() -> bool:
    """同一时间只允许开一个窗口。

    两个窗口同时点「一键拉满」会各自注册同名计划任务、互相覆盖，
    最后一个也跑不完。用命名互斥量把第二个挡在门外。
    """
    global _MUTEX_HANDLE
    if os.name != "nt":
        return True
    try:
        import ctypes
        from ctypes import wintypes

        # 用 use_last_error=True 的独立副本读数：ctypes 在 CreateMutexW 和
        # GetLastError 之间只要插进任何一个 Win32 调用，共享的错误码就会被冲掉，
        # 结果是「已经开着却判定为首个实例」，第二个窗口照样弹出来。
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        _MUTEX_HANDLE = k32.CreateMutexW(None, False, "Local\\WorkBuddyMaximizeTool_v4")
        return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS
    except Exception:
        return True


def activate_existing() -> bool:
    """把已经开着的那个窗口叫到前面来。

    第二个实例被互斥量挡住时，光弹一句「已经开着了，看任务栏」并不好找 ——
    窗口可能被别的程序压在下面。这里直接按标题找出来抬到最前。

    按标题「前缀」找，不是全等：互斥量是按 v4 这一代命名的、和具体小版本无关，
    所以用户从一个文件夹开 4.5.3、又从另一个文件夹开 4.5.4 时，第二个照样被挡住；
    但全等匹配只认自己这个版本号，找不到那个旧窗口，用户只收到「看任务栏」。
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        u = ctypes.windll.user32
        hits = []
        proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def cb(h, _):
            if not u.IsWindowVisible(h):
                return True
            n = u.GetWindowTextLengthW(h)
            if n:
                buf = ctypes.create_unicode_buffer(n + 1)
                u.GetWindowTextW(h, buf, n + 1)
                if buf.value.startswith(TITLE) or buf.value.startswith("WorkBuddy 思考强度拉满") or buf.value.startswith("思考强度拉满"):
                    hits.append(h)
            return True

        u.EnumWindows(proc(cb), 0)
        if not hits:
            return False
        hwnd = hits[0]
        u.ShowWindow(hwnd, 9)  # SW_RESTORE：最小化的也能还原
        u.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def main():
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setApplicationName(TITLE)
    if not single_instance():
        if not activate_existing():
            QMessageBox.information(
                None, "已经在运行", "这个工具已经开着一个窗口了，看任务栏。\n不要同时开两个，会互相打架。"
            )
        return
    ui.set_theme(load_settings().get("theme") or ui.DEFAULT_THEME)
    app.setStyleSheet(ui.qss())
    app.setFont(QFont("Microsoft YaHei UI", 9))

    # 上一轮如果中途被关掉（强退、断电），注册过的计划任务可能还留在系统里，
    # 名字叫 WorkBuddy_MaxFix_Once —— 用户在「任务计划程序」里看到会当成病毒。
    # 正常跑完会自删，这里每次启动顺手兜一次底。
    core.clear_fix_task()

    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
