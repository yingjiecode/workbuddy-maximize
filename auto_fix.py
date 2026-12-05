#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全自动修复：关掉 WorkBuddy → 带 CDP 端口重新拉起 → 写本地存储 → 校验

为什么要单独一个脚本：
  写 localStorage 必须先让 WorkBuddy 退出，而本脚本如果挂在 WorkBuddy 的
  进程树下，退出时会被一起带走。所以由计划任务（父进程是 svchost）来跑。

关键：WorkBuddy 只认环境变量 WORKBUDDY_REMOTE_DEBUGGING_PORT 来开 CDP 端口，
      命令行参数 --remote-debugging-port 它完全无视。

用法：python auto_fix.py [延迟秒数]
"""

import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

if getattr(sys, "frozen", False):
    BASE = Path(sys.executable).resolve().parent  # 打包后 __file__ 在临时解压目录
else:
    BASE = Path(__file__).resolve().parent


def _log_path() -> Path:
    """日志目录：程序目录可写就写那儿，装 Program Files 时退到用户目录。"""
    base = BASE
    try:
        probe = base / ".wtest"
        probe.write_text("1", encoding="utf-8")
        probe.unlink()
    except Exception:
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "WorkBuddyMaximizeTool"
        try:
            base.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
    return base / "运行日志.txt"


LOG_PATH = _log_path()


def _hide_console() -> None:
    """计划任务用 python.exe 跑时会出现黑框，启动即隐藏（没有 pythonw 的机器）。

    必须先确认这个控制台是「我们自己新建的」（只有本进程挂着）。从 cmd 或
    终端里手动跑时，控制台是用户窗口的，一藏就把人家的窗口弄没了 —— 而且
    藏掉以后连输出都看不见，正好又变成「跑了但没反应」。
    """
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        hwnd = k32.GetConsoleWindow()
        if not hwnd:
            return
        buf = (ctypes.c_uint * 8)()
        n = k32.GetConsoleProcessList(buf, 8)
        if n == 1:  # 只有自己 → 这个黑框是自己的，可以藏
            ctypes.windll.user32.ShowWindow(hwnd, 0)
    except Exception:
        pass


_hide_console()


def log(text: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {text}"
    try:
        # 超过 2MB 就轮换一份：计划任务这条路没人管日志大小，
        # 每次跑都追加，攒上一年能把用户 C 盘塞满。界面那边（trae_cn.write_log）
        # 早就有同样的轮换，这里补上。
        try:
            if LOG_PATH.exists() and LOG_PATH.stat().st_size > 2 * 1024 * 1024:
                old = LOG_PATH.with_name("运行日志.old.txt")
                if old.exists():
                    old.unlink()
                LOG_PATH.replace(old)
        except Exception:
            pass
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    # 以前只写文件、不打屏幕：手动在命令行跑 `--auto-fix 0 --dry-run` 自检时
    # 窗口里什么都不显示，重定向进文件也是 0 字节，看起来就像根本没执行。
    # 计划任务跑的时候标准输出是空设备，这一句不会有任何副作用。
    try:
        if sys.stdout is not None:
            print(text, flush=True)
    except Exception:
        pass


def hidden_flags():
    if sys.platform != "win32":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    return {"startupinfo": si, "creationflags": 0x08000000}


def workbuddy_alive() -> bool:
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq WorkBuddy.exe"],
            capture_output=True, timeout=20, **hidden_flags(),
        )
        return b"WorkBuddy.exe" in out.stdout
    except Exception:
        return False


def main() -> int:
    try:
        delay = int(sys.argv[1]) if len(sys.argv) > 1 else 15
    except (ValueError, IndexError):
        delay = 15
    if "--dry-run" in sys.argv:
        delay = 0  # 自检不该真的等十几秒
    log("=" * 50)
    log(f"auto_fix 启动，{delay} 秒后开始")
    if delay > 0:
        time.sleep(delay)

    sys.path.insert(0, str(BASE))
    import workbuddy_maximize as core
    import fix_local_storage as deep

    models, src = core.find_model_list()
    if not models:
        # 计划任务是「用户不在电脑前」跑的，日志里只写「找不到模型清单」
        # 等于什么都没说：下次打开工具还得从头猜是自己没装、没登录，还是配置没拉下来。
        log("失败：找不到模型清单 —— " + core.missing_reason())
        return 1
    targets = core.targets_from_models(models, ignore_input_cap=True)
    efforts = {m: e for m, (c, e) in targets.items() if e}
    contexts = {m: c for m, (c, e) in targets.items() if c}
    think = core.thinking_targets(models)
    log(f"模型 {len(models)} 个 → 思考强度 {len(efforts)}、上下文 {len(contexts)}、需开思考 {len(think)}")
    if think:
        log(f"需开思考的模型：{', '.join(sorted(think))}")

    if "--dry-run" in sys.argv:
        # 自检用：只算目标、不杀进程、不写文件。发布前用它验证整条链路能跑通。
        log("试运行模式：不结束进程、不写任何文件")
        sample = sorted(efforts.items())[:5]
        for mid, eff in sample:
            log(f"    {mid} -> {eff} / 上下文 {contexts.get(mid, '-')}")
        log("试运行结束，一切正常")
        log("=" * 50)
        return 0

    # 1) 结束 WorkBuddy（不带 /T，否则会连带杀掉本脚本）
    log("步骤 1/5  结束 WorkBuddy")
    for _ in range(2):
        if not workbuddy_alive():
            break
        subprocess.run(
            ["taskkill", "/F", "/IM", "WorkBuddy.exe"],
            capture_output=True, timeout=30, **hidden_flags(),
        )
        time.sleep(2.5)
    deadline = time.time() + 20
    while time.time() < deadline and workbuddy_alive():
        time.sleep(1)
    if workbuddy_alive():
        log("失败：WorkBuddy 没退干净")
        return 1
    log("已退出")

    # 1.5) 文件层：趁 WorkBuddy 关着写，否则退出时会被内存里的旧配置覆盖
    log("步骤 1.5/5  写入配置文件层（模型默认值 / 历史对话）")
    core.begin_backup_session()  # 换一个新的备份目录，别和别的轮次撞上
    # 界面那条路（gui_main）每次都顺手清旧备份，这条路以前没有：
    # 计划任务每跑一次就多一个备份目录，永远不清理，和「只保留最近 20 次」
    # 的说明对不上，攒久了还会把用户的磁盘占满。
    gone = core.prune_backups()
    if gone:
        log(f"    备份只保留最近 20 次，已清理 {len(gone)} 份更早的（{gone[0]} 等）")
    try:
        n1 = core.write_context_prefs(targets)
        n2 = core.write_product_cache(targets)
        n3, skip3, err3 = core.write_sessions(targets)
        n4, skip4, err4 = core.write_automations(targets, think)
        if err3:
            log(f"    历史对话没改成：{err3}")
        if err4:
            log(f"    定时任务没改成：{err4}")
        extra = f"（{skip3} 条模型不在清单里，未动）" if skip3 else ""
        log(f"    上下文 {n1} 个、模型默认 {n2} 个、历史对话 {n3} 条、"
            f"定时任务 {n4} 个已更新{extra}")
    except Exception as exc:  # noqa: BLE001
        log(f"    文件层写入失败（不影响本地存储这一层）：{exc}")
    for w in list(getattr(core, "WARNINGS", []) or [])[:10]:
        log(f"    注意：{w}")

    # 2) 带调试端口拉起（只能用环境变量）
    exe = core.workbuddy_exe()
    if exe is None or not Path(exe).exists():
        log(f"失败：找不到 WorkBuddy.exe（{exe}）")
        return 1
    port_to_use = deep.pick_free_port()
    if port_to_use is None:
        log("失败：9222 / 9333 / 9444 都被别的程序占用，换不出端口")
        subprocess.Popen([str(exe)], close_fds=True)
        return 1
    log(f"步骤 2/5  以调试模式启动 WorkBuddy（端口 {port_to_use}）")
    subprocess.Popen(
        [str(exe)],
        close_fds=True,
        env=deep.debug_env(port_to_use),
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )

    port = None
    deadline = time.time() + 150
    while time.time() < deadline and port is None:
        time.sleep(2)
        port = deep.find_port()
    if port is None:
        log("失败：调试端口 150 秒内没起来")
        subprocess.Popen([str(exe)], close_fds=True)
        return 1
    log(f"端口就绪：{port}")

    # 3) 等页面
    log("步骤 3/5  等待界面加载")
    page = None
    deadline = time.time() + 120
    while time.time() < deadline and not page:
        time.sleep(2)
        try:
            page = deep.pick_page(port)
        except Exception:
            page = None
    if not page:
        log("失败：找不到可操作的页面")
        return 1
    log(f"目标页面：{(page.get('url') or '')[:90]}")

    # 4) 写入
    log("步骤 4/5  写入本地存储")
    text = ""
    ns = core.recent_uid() or core.fallback_uid()
    # 必须带 fallback_uid：刚登录、一条对话都没有时 recent_uid() 是空的，
    # 而界面那条路有「当前选中账号 + 磁盘最近账号」两级兜底，这条计划任务的路
    # 以前只有 recent_uid() —— 同一个用户，从界面点能写上，走计划任务就写不上。
    log(f"    账号命名空间：{ns[:8] if ns else '（未取到，交给页面自行推断）'}")
    ws, buf = deep.ws_connect(page["webSocketDebuggerUrl"])
    try:
        deep.evaluate(ws, buf, "1+1", 900)
        result = deep.evaluate(
            ws, buf, deep.build_js(efforts, contexts, think, ns), 901
        )
        text = str(result or "")
        for line in text.splitlines():
            log(f"    {line}")
        try:
            deep.evaluate(ws, buf, "setTimeout(()=>location.reload(),400),'ok'", 902)
        except Exception:
            pass
    finally:
        try:
            ws.close()
        except Exception:
            pass

    # 5) 收尾
    ok = "VERIFY-FAIL" not in text and "VERIFY-OK" in text
    log("步骤 5/5  " + ("成功：本地存储已确认写入" if ok else "校验没通过，见上面的 VERIFY 行"))
    log(f"提醒：WorkBuddy 现在带着调试端口 {port} 在跑，用完关掉它再正常打开一次，端口就关了"
        "（已经写进本地存储的档位不会掉）")
    log("=" * 50)
    return 0 if ok else 1


def clear_task() -> None:
    """跑完把计划任务删掉，不在系统里留垃圾。

    任务名从核心层取（core.TASK_NAME），不再写死：两边各写一份字符串，
    改了一处忘了另一处，就变成「任务注册的是一个名字、删的是另一个名字」。
    """
    if sys.platform != "win32":
        return
    name = "WorkBuddy_MaxFix_Once"
    try:
        sys.path.insert(0, str(BASE))
        import workbuddy_maximize as core

        name = core.TASK_NAME
    except Exception:
        pass
    try:
        subprocess.run(
            ["schtasks", "/Delete", "/TN", name, "/F"],
            capture_output=True, timeout=20, **hidden_flags(),
        )
    except Exception:
        pass


if __name__ == "__main__":
    code = 2
    try:
        code = main()
    except Exception:
        log("异常：" + traceback.format_exc().replace("\n", " | "))
        code = 2
    finally:
        # 试运行只是发布前自检，不能把用户真正排着的计划任务删掉
        if "--dry-run" not in sys.argv:
            clear_task()
    sys.exit(code)
