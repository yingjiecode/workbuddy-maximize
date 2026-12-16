#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy 参数拉满工具 —— 统一入口
作者：英介

双击运行 → 打开图形界面（Windows 原生窗口）。
也支持带参数调用（给批处理或高级用户用）：
  思考强度拉满-上下文拉满.exe --check      只检测
  思考强度拉满-上下文拉满.exe --models     只改模型默认值
  思考强度拉满-上下文拉满.exe --sessions   只改已有对话
  思考强度拉满-上下文拉满.exe --deep       深度修复（本地存储里的档位记录）
  思考强度拉满-上下文拉满.exe --kill       检测到 WorkBuddy 在跑就强制退出再处理
"""

import os
import sys
from pathlib import Path


def attach_console():
    """打包成无控制台的窗口程序后，带参数运行时把输出接回调用它的控制台。

    关键：调用者把输出重定向到文件或管道（`xxx.exe --check > out.txt`、`| findstr`）时
    绝对不能抢 —— 以前无条件改写成 CONOUT$，结果全写进控制台、文件里 0 字节，
    用批处理接结果的人会以为工具没跑。
    """
    if not getattr(sys, "frozen", False):
        return
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        k32.GetStdHandle.restype = ctypes.c_void_p
        handle = k32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        ftype = k32.GetFileType(ctypes.c_void_p(handle)) if handle else 0
        if ftype in (1, 3):  # FILE_TYPE_DISK / FILE_TYPE_PIPE：有人在接结果
            if sys.stdout is None and handle:
                # 打包成窗口程序后 Python 没给 sys.stdout，但 OS 层的句柄
                # （重定向的文件 / 管道）是活的，从它接一条流出来，
                # 否则 `exe --check > out.txt` 永远是 0 字节。
                try:
                    import msvcrt

                    fd = msvcrt.open_osfhandle(int(handle), os.O_WRONLY)
                    stream = open(fd, "w", encoding="utf-8", errors="replace",
                                  buffering=1, closefd=False)
                    sys.stdout = stream
                    sys.stderr = stream
                except Exception:
                    pass
            return
        if sys.stdout is not None and not _STDOUT_WAS_NONE:
            return  # 已经有能用的流（从 cmd 启动时控制台句柄是继承来的）
        if k32.AttachConsole(-1):
            sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
            sys.stderr = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
    except Exception:
        pass


# 打包成无控制台程序后，这两个流可能是 None —— 任何 print 都会抛
# AttributeError，表现为「双击没反应」。先接一个黑洞进去，后面就安全了。
_STDOUT_WAS_NONE = sys.stdout is None
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

# 打包/重定向时控制台编码可能不是 UTF-8，先兜住，避免中文报错
for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# 让同目录模块可导入（源码运行时）
sys.path.insert(0, str(Path(__file__).resolve().parent))

import workbuddy_maximize as core  # noqa: E402
import fix_local_storage as deepfix  # noqa: E402

MENU = """
============================================================
   WorkBuddy 参数拉满工具        by 英介
============================================================
  把每个模型的上下文窗口、思考强度默认值拉到最高档。

  [1] 一键拉满（推荐）
      改配置默认值 + 历史对话 + 自动化任务
      WorkBuddy 没退的话，会问你要不要强制退出

  [2] 只检测
      看看还有哪些模型没拉满，不改任何文件

  [3] 深度修复
      个别模型还是旧档位时用（你曾手动选过档位的那种）
      会自己以调试模式打开 WorkBuddy

  [0] 退出
============================================================
"""


def pause(msg="按回车键退出 …… "):
    try:
        input(msg)
    except (EOFError, KeyboardInterrupt):
        pass


def run_core(args):
    """调用主脚本，返回退出码。"""
    old = sys.argv
    sys.argv = ["workbuddy_maximize.py"] + args
    try:
        return core.main()
    finally:
        sys.argv = old


def run_deep():
    return deepfix.main()


def interactive():
    while True:
        print(MENU)
        try:
            choice = input("请选择 [1/2/3/0]：").strip()
        except (EOFError, KeyboardInterrupt):
            return 0

        if choice == "1":
            run_core([])
            print()
            pause()
            return 0
        if choice == "2":
            run_core(["--check"])
            print()
            pause()
            return 0
        if choice == "3":
            print()
            run_deep()
            print()
            pause()
            return 0
        if choice in ("0", "q", "Q", ""):
            return 0
        print("输入无效，请重新选择。")


def _safe_print(*args, **kwargs):
    """打包成无控制台程序后 sys.stdout 是 None，print 会直接抛 AttributeError。

    出错路径上再抛一次异常，就会变成「双击没反应」或者一个看不懂的崩溃框。
    """
    try:
        if sys.stdout is not None:
            print(*args, **kwargs)
    except Exception:
        pass


def start_gui() -> int:
    """打开图形界面；Qt 不可用时退回命令行菜单。"""
    try:
        import gui_main
    except Exception as exc:  # noqa: BLE001
        _safe_print(f"[提示] 图形界面组件不可用（{exc}），改用命令行模式。")
        # 这条兜底路径必须先接控制台：打包成窗口程序后 sys.stdout 是 devnull，
        # 菜单和 input() 全写进黑洞、input() 直接 EOFError 被吞 ——
        # 用户看到的就是「双击完全没反应」，连为什么退到命令行都不知道。
        attach_console()
        _safe_print(f"[提示] 图形界面组件不可用（{exc}），改用命令行模式。")
        return interactive()

    try:
        gui_main.main()
        return 0
    except SystemExit as exc:
        return int(exc.code or 0)


def main() -> int:
    args = sys.argv[1:]
    if not args:
        return start_gui()
    if "--doubao-launch" in args:
        # 桌面 / 开始菜单的「豆包工作」快捷方式指向这里：后台拉起豆包工作，
        # 通过本地调试端口给页面注入模型菜单拉满脚本（不改豆包工作程序文件）。
        import doubao_watch

        return doubao_watch.launch_and_watch()
    if "--auto-fix" in args:
        # 计划任务用这条路：先关 WorkBuddy、带调试端口重开、再写本地存储
        #
        # 这条分支以前没接控制台：手动在命令行跑 `--auto-fix 0 --dry-run` 自检时
        # 窗口里一个字都不出，重定向到文件也是 0 字节，看着跟没跑一样。
        # 接上之后，没有控制台（计划任务）的情况下它什么也不会做，是安全的。
        attach_console()
        idx = args.index("--auto-fix")
        delay = args[idx + 1] if len(args) > idx + 1 else "5"
        try:
            delay_n = int(delay)
        except ValueError:
            delay_n = 5
        import auto_fix

        old = sys.argv
        extra = ["--dry-run"] if "--dry-run" in args else []
        sys.argv = ["auto_fix.py", str(delay_n)] + extra
        try:
            return auto_fix.main()
        finally:
            sys.argv = old
            # 计划任务跑完要自删。以前从这条路进来不删，任务会一直留在
            # 「任务计划程序」里（名字叫 WorkBuddy_MaxFix_Once），看着像病毒。
            # 但 `--dry-run` 自检不能删：那是发布前手动验证链路用的，
            # 此时真正排着的计划任务可能正等着执行，删掉就是把用户的任务弄没了。
            if "--dry-run" not in args:
                auto_fix.clear_task()
    if "--cli" in args:
        # 和 --auto-fix 一样的坑：不接控制台就一个字符都看不见（打包成窗口程序后
        # sys.stdout 是空的），用户只会觉得「点了没反应」。
        attach_console()
        return interactive()
    if "--deep" in args or "--fix-local" in args:
        attach_console()
        return run_deep()
    attach_console()
    return run_core(args)


if __name__ == "__main__":
    try:
        code = main()
    except KeyboardInterrupt:
        code = 130
    except Exception as exc:  # 打包后看不到堆栈，给个能看懂的提示
        _safe_print(f"\n[出错了] {type(exc).__name__}: {exc}")
        import traceback

        try:
            traceback.print_exc()
        except Exception:
            pass
        if sys.stdout is not None and sys.stdout.isatty():
            pause("按回车键退出 …… ")
        code = 1
    sys.exit(code)
