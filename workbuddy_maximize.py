#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy 模型默认值拉满工具  v2
作者：英介

作用：
  把 WorkBuddy 里【所有模型】的默认设置拉到最高档，而不是只改某个对话：
    1) 上下文窗口默认档 -> 该模型支持的最大值（如 100 万 / 96 万）
    2) 思考强度默认档   -> 该模型支持的最高档（max / xhigh / high）
  同时把历史对话里已经存在的会话也一并拉满。

写入位置（都是软件自己的配置，不改程序文件）：
  A. .../.workbuddy/storage/user-*/scoped/*/model-context-window.json
     —— 软件记录的“每个模型上次选的上下文窗口”，新建对话时优先用它
  B. .../.workbuddy/storage/user-*/scoped/*/wb-product-config.json
     —— 模型清单缓存，里面有每个模型的默认上下文/默认思考强度
  C. .../.workbuddy/workbuddy.db
     —— 已有对话的上下文窗口与思考强度

用法：
  python workbuddy_maximize.py             # 全部处理（默认）
  python workbuddy_maximize.py --models    # 只改模型默认值
  python workbuddy_maximize.py --sessions  # 只改已有对话
  python workbuddy_maximize.py --kill      # 检测到 WorkBuddy 在跑就直接强制退出再处理
  python workbuddy_maximize.py --check     # 只检测，不改任何文件

WorkBuddy 还在运行时，交互式运行会问你要不要强制退出；
非交互（管道 / 被脚本调用）一律不杀，只提醒。

注意：运行完重新打开软件生效。
"""

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

# 版本号只在这里写一次：命令行横幅和图形界面都读它，
# 免得改了一处忘了另一处（以前命令行一直显示「v4」，界面显示 4.4.9）。
VERSION = "5.0.0"

WB_DIR = Path.home() / ".workbuddy"
DB = WB_DIR / "workbuddy.db"
STORAGE = WB_DIR / "storage"
CACHE = WB_DIR / "cache"

# 打包成 exe 后 __file__ 指向临时解压目录（退出即删），备份必须落在 exe 旁边
if getattr(sys, "frozen", False):
    _APP_HOME = Path(sys.executable).resolve().parent
else:
    _APP_HOME = Path(__file__).resolve().parent


def _writable_dir(primary: Path) -> Path:
    """程序和备份要写的目录。

    装在 C:\\Program Files 下时普通用户没有写权限，直接往那写会抛异常、
    还可能在半路留下坏文件。先测一下能不能写，不行就退到用户目录。
    """
    try:
        probe = primary / ".wbmax_write_test"
        probe.write_text("1", encoding="utf-8")
        probe.unlink()
        return primary
    except Exception:
        alt = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "WorkBuddyMaximizeTool"
        try:
            alt.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        return alt


APP_DIR = _writable_dir(_APP_HOME)
BACKUP_ROOT = APP_DIR / "backup"

EFFORT_ORDER = ["minimal", "low", "medium", "high", "xhigh", "max"]

# 各写入函数遇到「读不懂 / 写不进」时的告警，统一由界面或命令行读出来。
# 以前这些情况全被 except 吞掉，用户只看到「更新了 0 个账号」，完全不知道哪出错。
WARNINGS: list[str] = []

# 每跑一次生成一个时间戳目录，备份按它分组。
# 注意：这只是个默认值，真正开始干活前要调 begin_backup_session() 重算一次 ——
# 见那个函数的说明。
DATETIME_STAMP = datetime.now().strftime("%Y%m%d-%H%M%S")


def begin_backup_session() -> str:
    """每轮开头换一个新的备份目录名，返回它。

    为什么不能只在 import 时算一次：界面开着不关的时候，第二次点「一键拉满」
    会沿用同一个目录名，把第一次（**改动前**）的配置文件备份直接覆盖掉 ——
    偏偏那一份才是最该留的。数据库备份有「已备过就跳过」的判断，配置备份没有，
    于是同一轮里 DB 是旧的、配置是新的，回滚的时候两头对不上。

    重名就往后顺延一秒，保持 YYYYMMDD-HHMMSS 这个格式不变
    （清理旧备份靠它认目录）。
    """
    global DATETIME_STAMP
    t = datetime.now()
    stamp = t.strftime("%Y%m%d-%H%M%S")
    for _ in range(120):
        try:
            # 抢目录必须是原子的：以前是「先 exists() 看一眼、再用」，两个进程同时
            # 跑的时候会双双看到「没有」，于是写进同一个备份目录 —— 一个备的是
            # **改动前**的配置，另一个备的是改动后的，后写的把前者盖掉，
            # 用户以为能回到改之前，其实拷回去还是改完的状态。
            # mkdir(exist_ok=False) 只有一个进程能成功，输的那个往后顺延一秒重来。
            (BACKUP_ROOT / stamp).mkdir(parents=True, exist_ok=False)
            break
        except FileExistsError:
            t += timedelta(seconds=1)
            stamp = t.strftime("%Y%m%d-%H%M%S")
        except OSError:
            # 备份根目录压根建不出来（没权限 / 磁盘满）。别在这里抛异常把整轮打断，
            # 留给真正要写备份的那一步去报「这次没改，因为存不下来」。
            break
    DATETIME_STAMP = stamp
    return stamp


def warn(text: str) -> None:
    WARNINGS.append(text)


def _write_fail_text(path: Path, exc: Exception) -> str:
    """把写入异常翻译成用户能照着做的提示。

    「[WinError 5] 拒绝访问」这种话对普通用户等于没说 —— 绝大多数情况
    就是文件被设成了只读（杀毒软件、同步盘、手动设属性都会导致），
    照着点两下就能解决。
    """
    name = type(exc).__name__
    if isinstance(exc, PermissionError):
        return (
            f"{path} 写不进去（只读或被占用）。"
            "如果是只读：右键这个文件 → 属性 → 取消勾选「只读」→ 确定，再点一次拉满；"
            "如果是被占用：先完全退出 WorkBuddy"
        )
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == 28:  # ENOSPC
        return f"{path} 写不进去：磁盘满了，清出一点空间再试"
    return f"{path} 写入失败（{name}）：{exc}"


# ---------------------------------------------------------------- 工具函数
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def _hidden_flags() -> dict:
    """让 tasklist 之类控制台程序不再弹黑框（打包成 --windowed 后尤其明显）。"""
    if os.name != "nt":
        return {}
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return {"startupinfo": info, "creationflags": _NO_WINDOW}


def _proc_running_fast(name: str = "WorkBuddy.exe"):
    """用系统进程快照判断进程是否在跑，返回 True/False；做不到就返回 None。

    为什么不用 tasklist：调一次 tasklist 要 80 毫秒左右，界面每 4 秒轮询一次，
    等于给这台 i3 + 8G 的机器挂了个常年在跑的小任务（还顺带被杀软扫一遍）。
    进程快照是内存里的链表，1 毫秒内出结果，也不新开进程。
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        TH32CS_SNAPPROCESS = 0x00000002
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.Process32FirstW.restype = wintypes.BOOL
        k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32NextW.restype = wintypes.BOOL
        k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]

        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            return None
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            target = name.lower()
            while ok:
                if (entry.szExeFile or "").lower() == target:
                    return True
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
            return False
        finally:
            k32.CloseHandle(snap)
    except Exception:
        return None


def check_workbuddy_running() -> bool:
    """WorkBuddy 主进程是否在跑。先用快照，快照不成再退回 tasklist。"""
    fast = _proc_running_fast()
    if fast is not None:
        return fast
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq WorkBuddy.exe"],
            capture_output=True, timeout=15, **_hidden_flags(),
        )
        return b"WorkBuddy.exe" in out.stdout
    except Exception:
        return False


def _skip_drive(drive: str) -> bool:
    """这个盘符要不要跳过（网络盘 / 空盘符）。

    为什么要问一句：对**断开的网络盘**调 Path.exists() 会一直等到 SMB 超时，
    实测能卡十几秒。而这段兜底扫描是界面「刷新账号」时在主线程跑的 ——
    没装 WorkBuddy 的人一开界面，窗口就假死，还不知道为什么。
    GetDriveTypeW 是本机调用，不碰网络，瞬间返回。

    DRIVE_NO_ROOT_DIR=1（没有这个盘） DRIVE_REMOTE=4（网络盘）。
    装在网络盘上的 WorkBuddy 走注册表那条路照样能找到，这里跳过不影响。
    """
    try:
        import ctypes

        kind = ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(drive + "\\"))
        return kind in (1, 4)
    except Exception:
        return False  # 判断不了就照旧探一下，别把功能关掉


def find_workbuddy_exe():
    """找 WorkBuddy 主程序。不同人安装位置不一样，不能写死。

    放在核心层是为了让「没装 WorkBuddy 的电脑」也能被准确识别：
    界面和命令行都要能区分「没装」和「装了但没登录」，
    否则全新机器上只会显示一句「WorkBuddy 未运行 · 可以开始」，
    点下去才报「找不到模型清单」—— 用户根本不知道是缺了哪一步。
    """
    env = os.environ.get("WORKBUDDY_EXE")
    if env and Path(env).exists():
        return Path(env)

    candidates = [
        Path(r"C:\Program Files\WorkBuddy\WorkBuddy.exe"),
        Path(r"C:\Program Files (x86)\WorkBuddy\WorkBuddy.exe"),
    ]
    # 环境变量为空时 Path("") 会变成当前目录，拼出来正好能 exists()，
    # 那是假的 —— 必须确认变量本身有值
    for var, tail in (
        ("LOCALAPPDATA", "Programs/WorkBuddy/WorkBuddy.exe"),
        ("LOCALAPPDATA", "WorkBuddy/WorkBuddy.exe"),
        ("PROGRAMFILES", "WorkBuddy/WorkBuddy.exe"),
        ("PROGRAMFILES(X86)", "WorkBuddy/WorkBuddy.exe"),
    ):
        base = os.environ.get(var)
        if base:
            candidates.append(Path(base) / tail)
    for p in candidates:
        if p.exists():
            return p

    # 注册表里的安装位置（覆盖装在 D 盘等自定义路径的情况）
    try:
        import winreg

        keys = [
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        ]
        for root, sub in keys:
            try:
                with winreg.OpenKey(root, sub) as k:
                    for i in range(winreg.QueryInfoKey(k)[0]):
                        try:
                            name = winreg.EnumKey(k, i)
                            if "workbuddy" not in name.lower():
                                continue
                            with winreg.OpenKey(k, name) as sk:
                                loc = winreg.QueryValueEx(sk, "InstallLocation")[0]
                                exe = Path(loc) / "WorkBuddy.exe"
                                if exe.exists():
                                    return exe
                        except OSError:
                            continue
            except OSError:
                continue
    except Exception:
        pass

    # 最后兜底：扫常见盘符下的安装目录
    for drive in ("C:", "D:", "E:"):
        if _skip_drive(drive):
            continue
        for sub in ("Program Files", "Program Files (x86)", "Programs", "Apps"):
            exe = Path(f"{drive}\\{sub}\\WorkBuddy\\WorkBuddy.exe")
            if exe.exists():
                return exe
    return None


_EXE_CACHE = None


def workbuddy_exe(refresh: bool = False):
    """本机 WorkBuddy 主程序路径；找不到返回 None。

    结果缓存起来：找它要扫注册表和几个盘，而界面每 4 秒判断一次状态，
    每次都真扫太浪费（i3 + 8G 的机器上能感觉到）。传 refresh=True 强制重找，
    界面在刷新账号列表时会调用一次 —— 这样「先开工具、后装 WorkBuddy」
    也能立刻反映出来。
    """
    global _EXE_CACHE
    if refresh or _EXE_CACHE is None:
        _EXE_CACHE = find_workbuddy_exe()
    return _EXE_CACHE


def missing_reason() -> str:
    """本机为什么拿不到模型清单 —— 直接给用户下一步该做什么。

    全新电脑上最容易被误解的一句就是「找不到模型清单」：用户不知道是
    WorkBuddy 没装、没登录，还是装了但配置没拉下来。三种情况分开说。
    """
    if account_dirs():
        return ("找到了账号目录，但里面还没有模型清单："
                "先正常打开一次 WorkBuddy（登录并进入主界面），让它把模型列表拉下来")
    if workbuddy_exe():
        if check_workbuddy_running():
            # 已经开着只是没登录：说「先打开它」会让人以为自己看错了
            return ("WorkBuddy 正在运行，但还没登录过：在它自己的界面里登录一次，"
                    "配置建好后再回来运行本工具")
        return ("WorkBuddy 装了，但还没登录过：先打开它登录一次"
                "（它会自动建好配置文件），再回来运行本工具")
    return ("这台电脑上没找到 WorkBuddy：请先安装 WorkBuddy 并登录一次，"
            "再回来运行本工具")


def kill_workbuddy(wait: float = 2.0) -> bool:
    """强制结束 WorkBuddy（只在用户明确点了「强制退出」时调用）。

    返回是否真的退干净了。会连子进程一起结束（/T），
    正在生成中的回答、没发送的输入会丢失，这是强杀固有的代价。
    """
    if not check_workbuddy_running():
        return True
    try:
        # 注意：这里绝不能加 /T。
        # /T 会连子进程树一起杀，而本工具若是由 WorkBuddy 拉起来的
        # （比如用户从对话里点开），它就是 WorkBuddy 的后代进程 ——
        # 加了 /T 会把自己一起杀掉，后面的本地存储就写不进去了。
        # Electron 的渲染进程全都叫 WorkBuddy.exe，/IM 已经能全杀干净。
        subprocess.run(
            ["taskkill", "/F", "/IM", "WorkBuddy.exe"],
            capture_output=True, timeout=25, **_hidden_flags(),
        )
    except Exception:
        return False
    # 给它一点时间释放 leveldb 锁，再确认一次
    deadline = time.time() + max(wait, 0.5)
    while time.time() < deadline:
        if not check_workbuddy_running():
            return True
        time.sleep(0.4)
    return not check_workbuddy_running()


TASK_NAME = "WorkBuddy_MaxFix_Once"


def _xml_escape(text: str) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _fix_command(delay: int) -> tuple[str, str, str]:
    """计划任务要执行的命令行：打包版走自身 --auto-fix，源码版走 pythonw auto_fix.py。"""
    if getattr(sys, "frozen", False):
        return str(Path(sys.executable).resolve()), f"--auto-fix {delay}", str(APP_DIR)
    pyw = Path(sys.executable)
    if pyw.name.lower() in ("python.exe", "python3.exe"):
        cand = pyw.with_name("pythonw.exe")
        if cand.exists():
            pyw = cand
    # 注意：这里不能在 f-string 的双引号里再写双引号（3.12 之前是语法错误，
    # 用 3.10 / 3.11 从源码跑的用户会直接打不开）。先取出来再拼。
    # 脚本必须在源码目录（_APP_HOME）而不是 APP_DIR：APP_DIR 在源码目录不可写时
    # 会退到 %LOCALAPPDATA%\WorkBuddyMaximizeTool，那里没有 auto_fix.py，
    # 也没有同目录的 workbuddy_maximize 可供 import —— 计划任务会静默失败。
    # 工作目录仍用 APP_DIR：日志和备份要落在能写的地方。
    script = _APP_HOME / "auto_fix.py"
    return str(pyw.resolve()), f'"{script}" {delay}', str(APP_DIR)


def detach_fix(delay: int = 5) -> tuple[bool, str]:
    """把「结束 WorkBuddy → 带调试端口重开 → 写本地存储」交给 Windows 计划任务。

    为什么不能直接 subprocess：本工具多半是从 WorkBuddy 里打开的，Windows 把
    它放进 WorkBuddy 的 Job 对象，taskkill 结束 WorkBuddy 时会被连坐杀掉，
    后面的本地存储根本轮不到执行（v4.4.4 之前就是这么失败的）。
    计划任务的父进程是 Task Scheduler 服务，不在这棵树里，能活下来。
    """
    if os.name != "nt":
        return False, "只有 Windows 支持这个方式"

    import tempfile

    cmd, args, wd = _fix_command(delay)
    xml = (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        "    <Description>WorkBuddy 参数拉满：写入浏览器本地存储（用完自删）</Description>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers />\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>true</Enabled>\n"
        "    <Hidden>false</Hidden>\n"
        "    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n"
        "    <WakeToRun>false</WakeToRun>\n"
        "    <ExecutionTimeLimit>PT20M</ExecutionTimeLimit>\n"
        "    <Priority>7</Priority>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{_xml_escape(cmd)}</Command>\n"
        f"      <Arguments>{_xml_escape(args)}</Arguments>\n"
        f"      <WorkingDirectory>{_xml_escape(wd)}</WorkingDirectory>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )

    tmp = Path(tempfile.gettempdir()) / f"wbmaxfix_{os.getpid()}.xml"
    try:
        tmp.write_text(xml, encoding="utf-16")
    except Exception as exc:  # noqa: BLE001
        return False, f"生成任务定义失败：{exc}"

    def _err(prefix: str, proc) -> str:
        raw = proc.stderr or proc.stdout or b""
        return f"{prefix}：{raw.decode('mbcs', 'replace').strip()[:180] or '未知错误'}"

    try:
        subprocess.run(
            ["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
            capture_output=True, timeout=20, **_hidden_flags(),
        )
        made = subprocess.run(
            ["schtasks", "/Create", "/TN", TASK_NAME, "/XML", str(tmp), "/F"],
            capture_output=True, timeout=40, **_hidden_flags(),
        )
        if made.returncode != 0:
            return False, _err("注册计划任务失败", made)
        ran = subprocess.run(
            ["schtasks", "/Run", "/TN", TASK_NAME],
            capture_output=True, timeout=40, **_hidden_flags(),
        )
        if ran.returncode != 0:
            return False, _err("启动计划任务失败", ran)
        return True, f"已交给系统计划任务，{delay} 秒后动手"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        try:
            tmp.unlink()
        except Exception:
            pass


def clear_fix_task() -> None:
    """清掉上次遗留的计划任务（正常跑完会自删，这里兜个底）。"""
    if os.name != "nt":
        return
    try:
        subprocess.run(
            ["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
            capture_output=True, timeout=20, **_hidden_flags(),
        )
    except Exception:
        pass


def backup(path: Path) -> None:
    """备份到工具目录 backup/<时间戳>/ 下，保留相对结构。

    两个坑：
    1) 不在 .workbuddy 下的路径（自定义位置 / 测试环境）以前一律退化成「只用文件名」，
       不同账号的 wb-product-config.json 会撞到同一个备份文件上，互相覆盖。
       现在补一段短哈希区分。
    2) shutil.copy2 会把「只读」属性一起复制过去。源文件是只读的时候，
       备份出来的也是只读 —— 同一个路径第二次备份会 Permission denied，
       将来还原时「复制回去」同样会被拒。所以复制完把只读位清掉。
    3) 复制先落到 `.part` 再改名。磁盘满 / 设备被拔掉时 copy2 会半途失败，
       以前那份**半截文件直接用备份的名字躺在那里**，用户回滚时拿到的就是坏的。
       现在只有完整复制成功才会出现正式名字。
    """
    stamp = DATETIME_STAMP
    try:
        rel = path.relative_to(WB_DIR)
    except ValueError:
        import hashlib

        digest = hashlib.md5(str(path).encode("utf-8", "replace")).hexdigest()[:8]
        rel = Path("_其他位置") / digest / path.name
    dest = BACKUP_ROOT / stamp / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(f"{dest.name}.{os.getpid()}.part")
    try:
        shutil.copy2(path, part)
        try:
            os.chmod(part, stat.S_IWRITE | stat.S_IREAD)
        except Exception:
            pass
        os.replace(part, dest)
    except Exception:
        try:
            if part.exists():
                part.unlink()
        except Exception:
            pass
        raise


def _is_stamp_name(name: str) -> bool:
    """备份目录名是不是我们自己生成的那种（20261109-130000）。"""
    return (
        len(name) == 15
        and name[8] == "-"
        and name[:8].isascii()
        and name[:8].isdigit()
        and name[9:].isascii()
        and name[9:].isdigit()
    )


def prune_backups(keep: int = 20) -> list:
    """只留最近几次备份，返回被删掉的目录名。

    两条硬约束：
    1) **只动名字是时间戳的目录**。用户完全可能自己往 backup 里塞一个
       「改之前的原始配置」文件夹，这里 rmtree 一下就是灾难。
    2) **删了要报出来**。以前是静默删（且只留 8 份、文档里没写），
       用户想回滚到上周那一版，发现没了也不知道是什么时候没的。

    还有一条：**这一轮自己的备份永远不删**。目录名按时间戳排序，要是电脑
    时钟被往回调过（主板电池没电、时间同步把偏快的时间纠正回来），
    新的目录名反而最小，会被当成「最旧的一份」当场删掉 ——
    用户以为有备份，其实已经没了。
    """
    removed = []
    try:
        if not BACKUP_ROOT.is_dir():
            return removed
        dirs = sorted(
            (d for d in BACKUP_ROOT.iterdir() if d.is_dir() and _is_stamp_name(d.name)),
            key=lambda d: d.name,
        )
        # 空目录不算一份备份，顺手清掉。现在开工前就把这一轮的目录建出来
        # （抢目录必须原子，见 begin_backup_session），半路被中止 —— WorkBuddy
        # 没退干净、用户点了取消 —— 就会留下一个空的。要是让这些空目录占着
        # 「只保留 20 次」的名额，攒够 20 个之后，真正能回滚的旧备份会被当成
        # 「更早的一份」整批删掉：备份看着在，其实早就没内容了。
        live = []
        for d in dirs:
            try:
                empty = not any(d.iterdir())
            except OSError:
                empty = False
            if not empty:
                live.append(d)
            elif d.name != DATETIME_STAMP:
                shutil.rmtree(d, ignore_errors=True)
                removed.append(d.name)
        for d in live[:-keep]:
            if d.name == DATETIME_STAMP:
                continue  # 正在写的这一轮，绝不删
            shutil.rmtree(d, ignore_errors=True)
            removed.append(d.name)
    except Exception:
        pass
    return removed


def load_json(path: Path):
    """读 JSON。

    用 utf-8-sig 而不是 utf-8：文件开头如果残留 BOM（有些编辑器、旧工具、
    或从别的系统拷过来时会带），utf-8 读出来的第一个字符是 U+FEFF，
    json.loads 会直接报 "Unexpected UTF-8 BOM" —— 一份完全正常的配置
    就被判成"损坏"并整份跳过。utf-8-sig 有 BOM 就去掉、没有就照常读。
    """
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None


def prefs_of(dirpath: Path) -> dict:
    """读某个账号的「每模型上下文偏好」。

    配置文件被手动改坏、或被写成 JSON 数组时，load_json 返回的不是 dict，
    直接 .get 会抛 AttributeError 把整个检测打断。这里统一兜住。
    """
    data = load_json(Path(dirpath) / "model-context-window.json")
    if not isinstance(data, dict):
        return {}
    by = data.get("by-model")
    return by if isinstance(by, dict) else {}


def save_json(path: Path, data) -> None:
    """原子写：先写临时文件再替换。

    直接 write_text 的写法如果碰上断电、蓝屏、或 WorkBuddy 正好在读，
    会留下一个被截断的 JSON —— 那套配置就废了，用户下次连软件都打不开。

    临时文件名必须带进程号：两个本工具同时跑（双击了两次 `一键拉满.bat`，
    或者计划任务和手动正好撞上）以前会抢同一个 `.wbmax.tmp`，
    先写的那份被后写的覆盖，`os.replace` 还会抛
    「另一个程序正在使用此文件」—— 结果是一份写入凭空丢了，日志里只剩一句看不懂的错。
    实测三进程并发：修之前 3 个里有 2 个直接失败。

    替换失败再重试两次：Windows 上别的进程（就是 WorkBuddy）短暂打开着目标文件时，
    替换会瞬时失败，等一下通常就好了 —— 比直接报「写不进去」有用。
    """
    text = json.dumps(data, ensure_ascii=False, indent=2)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.wbmax.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    last = None
    for attempt in range(3):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:  # Windows：目标文件正被别人开着
            last = exc
            time.sleep(0.06 * (attempt + 1))
    try:
        tmp.unlink()  # 写失败就把临时文件收掉，别在配置目录里留垃圾
    except Exception:
        pass
    raise last


def db_uri(path: Path, mode: str = "ro") -> str:
    """把数据库路径拼成 sqlite 能安全解析的 URI。

    不能直接 f"file:{path}?mode=ro"：URI 里的 ? 是参数分隔符、# 是锚点、
    % 是转义符。Windows 用户名允许 # 和 %，一旦路径里有 #，
    f"file:C:/Users/a#b/.workbuddy/workbuddy.db?mode=ro" 会被截成
    "file:C:/Users/a"，sqlite 转头去打开另一个文件 —— 不报错，直接读到错的数据。
    实测确认过：路径带 # 时原写法报「no such table: t」，新写法正常。
    """
    p = str(path).replace("\\", "/")
    if not p.startswith("/"):
        p = "/" + p          # C:/... -> /C:/...，配合 file: 前缀就是绝对路径
    from urllib.parse import quote
    return f"file:{quote(p, safe='/:')}?mode={mode}"


def db_err_text(exc: Exception) -> str:
    """把 sqlite 的英文报错翻成人话，附上该怎么办。

    实测几种最常见的：
      · `database is locked`  —— WorkBuddy 开着占着库
      · `attempt to write a readonly database` —— 文件被设成只读（或杀软锁死）
      · `file is not a database` / `database disk image is malformed`
        —— 断电、蓝屏、盘满之后文件被截断，库已经坏了
    以前最后一种直接原样甩英文，用户盯着「file is not a database」完全不知道该做什么，
    而这时候最该做的是**别再点第二次**、先把备份里的库拷回去。
    """
    name = type(exc).__name__
    low = str(exc).lower()
    if "locked" in low or "busy" in low:
        return f"{name}: {exc}（数据库被占用：WorkBuddy 还开着，完全退出后再点一次）"
    if "readonly" in low or "read-only" in low:
        return (
            f"{name}: {exc}（数据库是只读的：右键 workbuddy.db → 属性 → "
            "取消勾选「只读」→ 确定，再点一次；杀毒软件锁住的话重启电脑再试）"
        )
    if "disk" in low and ("full" in low or "i/o" in low):
        return (
            f"{name}: {exc}（磁盘写不进去了：先清出一点空间 —— "
            "本工具的 backup 文件夹里留着历史副本，可以删掉旧的那几份 —— 再点一次）"
        )
    if ("not a database" in low or "malformed" in low or "corrupt" in low
            or "encrypted" in low):
        return (
            f"{name}: {exc}（workbuddy.db 这个文件已经损坏了，WorkBuddy 自己多半也打不开。"
            "别删它：先原样改名成 workbuddy.db.bad 留个证据，"
            f"再从 {BACKUP_ROOT} 里找一份 workbuddy.db 拷回原处"
            "（那是本工具每次动手前自动存的），拷好再点一次）"
        )
    if "unable to open" in low or "cannot open" in low:
        return (
            f"{name}: {exc}（打不开数据库文件：确认 .workbuddy 目录没被搬走、"
            "文件名没被改过，磁盘也还有空间）"
        )
    return f"{name}: {exc}"


def _newest_prev_db() -> Path | None:
    """上一轮的数据库备份（不带本轮），没有就返回 None。"""
    try:
        for d in sorted(BACKUP_ROOT.iterdir(), key=lambda x: x.name, reverse=True):
            if d.is_dir() and _is_stamp_name(d.name) and d.name != DATETIME_STAMP:
                cand = d / "workbuddy.db"
                if cand.exists():
                    return cand
    except Exception:
        pass
    return None


def _same_bytes(a: Path, b: Path) -> bool:
    """两个文件内容是否完全一致（先比大小，再比 md5，省得每次都读 2MB）。"""
    try:
        if a.stat().st_size != b.stat().st_size:
            return False
        import hashlib

        return hashlib.md5(a.read_bytes()).digest() == hashlib.md5(b.read_bytes()).digest()
    except Exception:
        return False


_BK_ERR = ""


def _db_readable(path: Path) -> tuple[bool, str]:
    """备份出来的副本能不能打开（用来识别「备了个废文件」）。

    实测：源库是个坏文件时，sqlite 的 backup 接口不报错，照样生成一个副本 ——
    再往后写才抛 `file is not a database`。中间这段时间里，工具会以为自己
    「已经备份好了」。所以复制完必须回头打开看一眼。
    """
    try:
        con = sqlite3.connect(db_uri(path), uri=True, timeout=5)
        try:
            con.execute("PRAGMA schema_version").fetchone()
        finally:
            con.close()
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}：{exc}"


def backup_db() -> bool:
    """整库备份历史对话数据库。

    不能直接 copy 文件：数据库是 WAL 模式，刚写入的数据还在 -wal 里，
    光复制 .db 会丢最新记录、甚至拿到一个不一致的快照。
    用 sqlite 自带的 backup 接口才能拿到一致副本。

    返回 False 表示**这一次没留下可用的副本**（磁盘满、备份目录没权限、
    库被占着读不出），失败原因记在 _BK_ERR 里给上层说明用。
    """
    global _BK_ERR
    _BK_ERR = ""
    if not DB.exists():
        _BK_ERR = "找不到 workbuddy.db"
        return False
    dest = BACKUP_ROOT / DATETIME_STAMP / "workbuddy.db"
    if dest.exists():
        return True  # 同一轮已经备过，不重复写
    # 先写到 .part 再改名：中途失败时不会留下一个半截的 workbuddy.db，
    # 否则下一次调用看到 dest.exists() 就直接返回 True，等于拿坏备份当好的用。
    # 临时名必须带 pid：两个本工具同时跑（双击了两次 .bat、计划任务和手动撞上）时，
    # 以前两边往同一个 workbuddy.db.part 里写，一边刚把它改名成正式备份，另一边的
    # sqlite 还攥着这个文件的句柄继续往里灌 —— 最后留下的是一份谁都看不出来、
    # 却可能打不开的混合快照。pid 分开之后各写各的，os.replace 本身原子，
    # 谁后落谁生效，两份都是完整副本。
    tmp = dest.with_name(f"workbuddy.db.{os.getpid()}.part")
    try:
        # 先确认源库本身打得开：源库是坏文件时，backup 接口会「成功」复制出一个
        # 空库 —— 后面所有判断都会以为备份没问题。实测过。
        ok_src, why_src = _db_readable(DB)
        if not ok_src:
            _BK_ERR = f"原库读不出来（{why_src}）"
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        if tmp.exists():
            tmp.unlink()
        src = sqlite3.connect(db_uri(DB), uri=True, timeout=15)
        try:
            dst = sqlite3.connect(str(tmp))
            try:
                with dst:
                    src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        # 和上一份备份一模一样就别存了：连点几次「一键拉满」而数据没变时，
        # 每次都生成一个只有数据库副本的目录，20 次之后就把真正有价值的
        # 旧备份（改之前的配置）挤出保留范围了。
        prev = _newest_prev_db()
        if prev is not None and _same_bytes(tmp, prev):
            try:
                tmp.unlink()
                dest.parent.rmdir()  # 这一轮没产生任何备份，别留空目录
            except Exception:
                pass
            return True
        # 改名这一步也可能被占用挡回来：杀毒软件正在扫刚写出来的临时文件、
        # 同步盘正在索引、或者另一个实例正好打开 dest 检查它能不能读。
        # 都是几十毫秒就过去的事，重试几次就好 —— 直接失败会让上层以为
        # 「这次没备份成功」而整轮不改，白让用户多点一次。
        last = None
        for attempt in range(4):
            try:
                os.replace(tmp, dest)
                last = None
                break
            except OSError as exc:  # Windows 上是 PermissionError [WinError 5/32]
                last = exc
                if attempt < 3:
                    time.sleep(0.08 * (attempt + 1))
        if last is not None:
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass
            # 换不过去，但目录里已经有一份打得开的副本（另一个实例刚放好的）：
            # 这一轮就算备成了，别再让上层以为没有可用备份。
            ok2, _why2 = _db_readable(dest)
            if not ok2:
                raise last
        ok, why = _db_readable(dest)
        if not ok:
            # 副本打不开 = 备了个废文件。删掉，别让下一次「dest.exists()」把坏副本当好备份，
            # 也别让用户以为有这个可以回滚。
            try:
                dest.unlink()
                dest.parent.rmdir()
            except Exception:
                pass
            _BK_ERR = f"备份出来的副本打不开（{why}），原库多半已经损坏"
            return False
        # 刚才那次「打开看一眼」会在副本旁边留下 -shm / -wal（sqlite 的副产物）。
        # 备份目录里应该只有一份干净的 workbuddy.db —— 多出来的文件会让
        # 「把 workbuddy.db 拷回去」这句还原说明变得含糊，也可能把旧日志一起带走。
        # 只清备份目录这份，源库旁边的 -wal 绝对不能碰（那里面可能有还没落盘的对话）。
        for suffix in ("-shm", "-wal"):
            try:
                (Path(str(dest) + suffix)).unlink()
            except Exception:
                pass
        return True
    except Exception as exc:  # noqa: BLE001
        # 备份失败必须留下原因：上层据此告诉用户「这次没改，是因为连副本都存不下来」
        _BK_ERR = f"{type(exc).__name__}：{exc}"[:160]
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass
        return False


def backup_missing_text(what: str) -> str:
    """备份没做成时给用户的话。参数是「哪一项没改」。

    两种原因要说成两件事：磁盘满/没权限，和库本身坏了 —— 后者再怎么清空间
    也没用，得先把备份里的库拷回去。
    """
    why = _BK_ERR or "未知原因"
    low = why.lower()
    if ("not a database" in low or "malformed" in low or "corrupt" in low
            or "encrypted" in low):
        return (
            f"没能先备份 {DB.name}（{why}）—— 这个数据库文件本身已经损坏了，"
            f"WorkBuddy 自己多半也打不开。为了别把仅剩的数据再弄坏，这次没有改{what}。"
            "先把它原样改名成 workbuddy.db.bad 留个证据，"
            f"再从 {BACKUP_ROOT} 里找一份 workbuddy.db 拷回原处，然后重新点一次。"
        )
    return (f"没能先备份 {DB.name}（{why}），为了还能回滚，这次没有改{what}。"
            "多半是磁盘满了或备份目录没写权限 —— 清点空间或把工具放到有权限的目录，"
            "再点一次。")


def recent_uid() -> str:
    """最近活跃账号的 uid —— 也就是 localStorage 键名后面的那串。

    localStorage 里一条 cb-* 键都没有的全新机器上，前端推断不出账号后缀，
    必须由 Python 侧把当前账号告诉它，否则写出来的键程序不认。

    优先看「没被删除」的对话：本机 186 条会话里 179 条是删掉的，按
    updated_at 直接取最新，很可能取到某条早就删掉的旧账号对话，于是
    键名后缀被写成那个旧账号 —— 界面默认选中的账号也跟着歪。
    实在没有未删除的，才退回看全部（至少比空着强）。
    """
    if not DB.exists():
        return ""
    try:
        con = sqlite3.connect(db_uri(DB), uri=True, timeout=5)
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(sessions)")}
            base = ("SELECT user_id FROM sessions WHERE user_id IS NOT NULL "
                    "AND user_id <> ''")
            sqls = []
            if "deleted_at" in cols:
                sqls.append(base + " AND (deleted_at IS NULL OR deleted_at = 0)"
                            " ORDER BY updated_at DESC LIMIT 1")
            sqls.append(base + " ORDER BY updated_at DESC LIMIT 1")
            for sql in sqls:
                try:
                    row = con.execute(sql).fetchone()
                except Exception:
                    row = None
                if row and row[0]:
                    return row[0]
            return ""
        finally:
            con.close()
    except Exception:
        return ""


def max_effort(efforts) -> str | None:
    """档位表里最高的那个（只认字符串档位）。

    传入的不是列表时直接放弃：`"supportedEfforts": 5` 这种脏数据以前会让
    `e in 5` 抛 TypeError，把检测整段打断。
    """
    if not isinstance(efforts, list):
        return None
    names = [e for e in efforts if isinstance(e, str)]
    if not names:
        return None
    for e in reversed(EFFORT_ORDER):
        if e in names:
            return e
    return names[-1]


def uid_last_active() -> dict:
    """每个账号最后一次对话的时间：{uid: 毫秒时间戳}。

    为什么要它：磁盘上的账号目录数并不等于「你现在有几个账号」——
    在 WorkBuddy 里把账号删掉，只从账号列表里移除，本机那套配置目录会留着。
    于是「5 个账号」会让用户觉得工具在瞎报，可它数的确实是目录。
    把每个目录最后有对话的日期摆出来，用户一眼就能认出哪几个是自己的、
    哪几个是以前登录留下的（本机就是 12 个目录、13 个 uid）。

    读不到（没库、没这列、被占用）就返回空字典，界面那边自然什么都不显示 ——
    这只是个辅助说明，不能因为它没读到就把检测打断。
    """
    out = {}
    if not DB.exists():
        return out
    try:
        con = sqlite3.connect(db_uri(DB), uri=True, timeout=5)
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(sessions)")}
            if "user_id" not in cols:
                return out
            # 已删除的对话也算「这个账号还在用的证据」—— 删掉对话不等于删掉账号
            ts_col = ("last_activity_at" if "last_activity_at" in cols
                      else ("updated_at" if "updated_at" in cols else None))
            if ts_col is None:
                return out
            for uid, ts in con.execute(
                f"SELECT user_id, max({ts_col}) FROM sessions "
                "WHERE user_id IS NOT NULL AND user_id <> '' GROUP BY user_id"
            ):
                if isinstance(uid, str) and isinstance(ts, (int, float)):
                    out[uid] = int(ts)
        finally:
            con.close()
    except Exception:
        pass
    return out


def fmt_day(ms) -> str:
    """毫秒时间戳 → 2026-11-09；拿不到就空串。"""
    if not isinstance(ms, (int, float)) or ms <= 0:
        return ""
    try:
        return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d")
    except Exception:
        return ""


def thinking_default_off(model) -> bool:
    """该模型的「思考」是不是默认关闭、必须手动开。

    前端 resolveSelectionThinking() 的判定：
        isThinking = onlyReasoning === true || canDisableThinking === false || 用户存过的偏好
    所以 onlyReasoning 为 false 且 canDisableThinking 不为 false 的模型，
    没存过偏好时 thinking 就是关的（deepseek-v4-pro / v4-flash / glm-4.6 属于这类）。
    这类模型就算把强度拉到 max，思考没开也等于没生效。
    """
    if not isinstance(model, dict):
        return False
    if model.get("supportsReasoning") is not True:
        return False
    if model.get("onlyReasoning") is True:
        return False
    r = model.get("reasoning")
    if not isinstance(r, dict):
        r = {}
    if model.get("canDisableThinking") is False or r.get("canDisableThinking") is False:
        return False
    return True


def thinking_targets(models) -> dict:
    """需要把「思考」写成开启的模型：{模型id: True}。"""
    out = {}
    for m in models:
        if not isinstance(m, dict):
            continue
        mid = m.get("id")
        if isinstance(mid, str) and mid and thinking_default_off(m):
            out[mid] = True
    return out


def target_effort(reasoning) -> str | None:
    """该模型能到的最高思考档。

    服务端下发的清单里有两种写法：
      1) supportedEfforts + defaultEffort —— 新模型，档位表齐全，取表里最高
      2) 只有 effort（或 defaultEffort）—— 内置三档（快速/均衡/极致）等老模型，
         没有档位表；前端 getSupportedThinkingLevels 在没有 thinkingLevelMap 时
         只认到 high（xhigh / max 必须有显式映射才算支持），所以上限取 high
    """
    if not isinstance(reasoning, dict):
        return None
    sup = reasoning.get("supportedEfforts")
    if isinstance(sup, list) and sup:
        # 表里有东西就以表为准；表里全是垃圾（数字/对象）时 max_effort 给 None，
        # 那就**什么都别定** —— 这时候猜一个 high 出来，反而会把用户本来
        # 好好的 max 改成 high（fuzz 里确实出现过「强度 max→high」）。
        return max_effort(sup)
    if "effort" in reasoning or "defaultEffort" in reasoning:
        return "high"
    return None


# ---------------------------------------------------------------- 模型清单
def find_model_list():
    """从最新的产品配置缓存里取模型清单。返回 (models, 来源文件)。"""
    candidates = []
    for p in STORAGE.glob("user-*/scoped/*/wb-product-config.json"):
        models = models_of(p.parent)
        if models:
            try:
                candidates.append((p.stat().st_mtime, models, p))
            except OSError:
                continue
    for p in CACHE.glob("acc-product-config-v3-*.json"):
        d = load_json(p)
        models = d.get("models") if isinstance(d, dict) else None
        if isinstance(models, list) and models:
            # 跟 models_of 一样先滤掉非对象条目，别把垃圾带进打分和下游
            models = [m for m in models if isinstance(m, dict)]
            if not models:
                continue
            try:
                candidates.append((p.stat().st_mtime, models, p))
            except OSError:
                continue
    if not candidates:
        return None, None
    # 优先用“模型最全”的那份（有些账号的缓存是精简版）
    def score(item):
        models = item[1]
        # 这里的 models 来自两条路：models_of（已滤过）和 cache 里的原始数组。
        # 后者没滤，一条 null 就能让排序抛 AttributeError，把整次检测打断；
        # contextWindow 被写成数组时，`(cw or {}).get(...)` 同样会炸 ——
        # 用 lengths_of 一把兜住，判断「有几档」只留一处实现。
        adjustable = sum(1 for m in models if len(lengths_of(m)) >= 2)
        return (adjustable, len(models), item[0])

    candidates.sort(key=score, reverse=True)
    return candidates[0][1], candidates[0][2]


HY4_CEILING = 960000  # hy4 系列真实上限，别设超标值


def targets_from_models(models, ignore_input_cap=False):
    """返回 {模型id: (目标上下文, 目标思考强度)}，只收录可调档位的模型。

    ignore_input_cap=True 时不再受 maxInputTokens 限制 —— 内置三档
    （快速/均衡/极致）和部分 hy4 的历史配置里 maxInputTokens 写成 300000，
    会把 96 万/100 万的档位挡掉，这类要一并抬上去。
    """
    result = {}
    for m in models:
        if not isinstance(m, dict):
            continue
        mid = m.get("id")
        if not isinstance(mid, str) or not mid:
            continue
        cw = m.get("contextWindow")
        if not isinstance(cw, dict):
            cw = {}
        # 档位表统一由 lengths_of 取（它已经排掉 bool 和 0）
        supported = lengths_of(m)
        max_in = m.get("maxInputTokens")
        usable = [
            n for n in supported
            if ignore_input_cap or not isinstance(max_in, int) or n <= max_in
        ]
        ctx = max(usable) if len(usable) >= 2 else None
        if ctx and mid.startswith("hy4") and ctx > HY4_CEILING:
            ctx = HY4_CEILING

        r = m.get("reasoning") or {}
        effort = target_effort(r)

        if ctx or effort:
            result[mid] = (ctx, effort)
    return result


# ---------------------------------------------------------------- 三处写入
def account_dirs():
    """本机所有账号的配置目录（每个账号一套，换号就是换目录）。"""
    return [p for p in STORAGE.glob("user-*/scoped/*") if p.is_dir()]


def uid_of(dirpath: Path) -> str:
    """从配置目录反推账号 uid：.../user-<uid>[-personal]/scoped/<scoped>。

    目录名有几种写法：`user-<uid>` / `user-<uid>-personal` / 以后可能还有
    `-team` 之类。uid 本身是定长 UUID（8-4-4-4-12），所以只取开头那 36 个字符，
    后面挂什么后缀都不影响。

    以前是直接 `replace("user-", "")`，把 `-personal` 一起留在了里面 ——
    于是和数据库里取出来的 uid 永远对不上：界面上「最近」那个标记从来没显示过，
    默认选中哪个账号也就变成了「谁的文件最新」，而不是「最近聊过哪个」。
    """
    name = Path(dirpath).parent.parent.name
    if name.startswith("user-"):
        name = name[5:]
    if (len(name) >= 36 and name[8] == "-" and name[13] == "-"
            and name[18] == "-" and name[23] == "-"):
        return name[:36]
    return name


def fallback_uid() -> str:
    """`recent_uid()` 拿不到时的兜底：磁盘上最近改过的那个账号目录的 uid。

    什么情况下会拿不到：刚登录、一条对话都没有 —— 数据库里没有 user_id 可查。
    而「写本地存储」这一步必须知道键名后缀是哪个账号，否则写出来的
    `cb-effort:by-model`（后缀空）程序根本不读，开关和强度等于没写。
    这不是理论问题：全新用户第一次点「一键拉满」正好就是这个状态。
    """
    best, best_m = "", -1.0
    try:
        for d in account_dirs():
            try:
                m = (d / "wb-product-config.json").stat().st_mtime
            except OSError:
                m = 0.0
            if m > best_m:
                best, best_m = uid_of(d), m
    except Exception:
        pass
    return best


def models_of(dirpath: Path):
    """该账号配置里的模型清单（只保留对象条目）。

    服务端缓存被手改过、或版本错位时，数组里会混进 null / 数字 / 字符串。
    以前原样返回，find_model_list 给候选打分时一句 `m.get(...)` 就把整个
    「找清单」打断：命令行报「找不到模型清单」，界面还让用户去装 WorkBuddy ——
    可清单明明在，只是里面有一条垃圾。在这里统一滤掉，下游谁都不用再防一遍。
    """
    d = load_json(dirpath / "wb-product-config.json")
    if not isinstance(d, dict):
        return []
    snap = d.get("product-config-snapshot")
    data = snap.get("data") if isinstance(snap, dict) else None
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return []
    return [m for m in models if isinstance(m, dict)]


def lengths_of(model) -> list:
    """该模型可选的上下文档位（已排掉 true/false 和 0 这类脏数据）。

    一处统一的理由：`contextWindow` 这个字段正常是对象，但缓存被手改过、
    版本错位、写了一半断电时会变成数组或字符串。以前「给候选打分」那里
    直接 `(m.get("contextWindow") or {}).get(...)`，碰上数组就抛
    `'list' object has no attribute 'get'` —— 整个工具起不来，命令行直接traceback。
    所以判断「有没有档位」的活儿只在这里做一次。
    """
    if not isinstance(model, dict):
        return []
    cw = model.get("contextWindow")
    if not isinstance(cw, dict):
        return []
    raw = cw.get("supportedLengths")
    # 这个字段被写成单个数字/字符串时（`"supportedLengths": 5`），
    # `for n in 5` 会抛「'int' object is not iterable」—— fuzz 实测过。
    if not isinstance(raw, list):
        return []
    return [n for n in raw
            if isinstance(n, int) and not isinstance(n, bool) and n > 0]


def account_targets(dirpath: Path, global_targets):
    """该账号自己的模型清单算出的目标值；缺的用全局清单兜底。

    每个账号下发的模型清单可能不同（精简版/新版），所以必须按账号各算一遍，
    否则该账号独有的模型会一直停在默认 30 万。
    """
    local = targets_from_models(models_of(dirpath), ignore_input_cap=True)
    merged = dict(global_targets)
    for mid, (ctx, effort) in local.items():
        g_ctx, g_eff = merged.get(mid, (None, None))
        # 必须逐项兜底，不能整条覆盖：本地清单是精简版时，某个模型可能只给得出
        # 思考强度、给不出上下文档位（supportedLengths 缺失或只有一档），
        # 这时 local 里是 (None, "high")，update() 会把全局的上下文目标一起抹成 None ——
        # 该账号的上下文就永远停在默认档，而日志照样报「更新 N 个账号」。
        merged[mid] = (ctx if ctx else g_ctx, effort if effort else g_eff)
    return merged


def write_context_prefs(global_targets, on_account=None) -> int:
    """给每个账号的每个可调档位模型写一条上下文偏好（新建对话优先用它）。"""
    changed = 0
    for d in account_dirs():
        p = d / "model-context-window.json"
        targets = account_targets(d, global_targets)
        data = load_json(p)
        if p.exists() and data is None:
            # 文件存在但读不出来（被手改坏、硬盘写到一半断电）。
            # 覆盖等于把用户其余的偏好全抹掉，宁可不动 —— 上下文还有
            # wb-product-config.json 里的 defaultLength 兜底，效果不会丢。
            warn(f"{p} 内容已损坏无法解析，本次跳过没动它（建议手动改名后重跑）")
            if on_account:
                on_account(d, False)
            continue
        if not isinstance(data, dict):
            data = {}
        by_model = data.get("by-model")
        if not isinstance(by_model, dict):
            by_model = {}
        before = dict(by_model)
        for mid, (ctx, _) in targets.items():
            if ctx:
                by_model[mid] = ctx
        # hy4 系列上限 96 万，历史残留的超标值压回去
        for mid, val in list(by_model.items()):
            if isinstance(mid, str) and mid.startswith("hy4") and isinstance(val, int) \
                    and val > HY4_CEILING:
                by_model[mid] = HY4_CEILING
        hit = by_model != before
        if hit:
            # 单个账号写不进去（只读、被占用）不该把其它 33 个账号一起拖垮
            try:
                if p.exists():
                    backup(p)
                save_json(p, {**data, "by-model": by_model})
                changed += 1
            except Exception as exc:  # noqa: BLE001
                hit = False
                warn(_write_fail_text(p, exc))
        if on_account:
            on_account(d, hit)
    return changed


def write_product_cache(global_targets, on_account=None) -> int:
    """改模型默认档。注意这是服务端下发的快照缓存，软件重启可能被重新拉取覆盖。

    必须在 data 里原地改：models_of() 每次都会重新解析一份 JSON，
    改那份副本再 save 回去等于什么都没写 —— 之前就是这样，日志每次都报
    「更新 21 个账号」，但文件内容一个字都没变，这也是「重启后档位还是 high」
    一直治不好的原因之一。
    """
    changed = 0
    for d in account_dirs():
        p = d / "wb-product-config.json"
        data = load_json(p)
        if not isinstance(data, dict):
            if p.exists() and data is None:
                warn(f"{p} 内容已损坏无法解析，本次跳过没动它")
            continue
        snap = data.get("product-config-snapshot")
        inner = snap.get("data") if isinstance(snap, dict) else None
        models = inner.get("models") if isinstance(inner, dict) else None
        if not isinstance(models, list):
            continue  # 结构不认识就别乱写，宁可不动
        targets = account_targets(d, global_targets)
        touched = False
        for m in models:
            if not isinstance(m, dict):
                continue
            # id 是对象/数组时 `targets.get(id)` 会抛 unhashable，
            # 把整个「一键拉满」拖死（fuzz 实测：300 轮里 4 轮）。
            mid = m.get("id")
            if not isinstance(mid, str) or not mid:
                continue
            t = targets.get(mid)
            if not t:
                continue
            ctx, effort = t
            if ctx:
                # 服务端下发的字段偶尔是 null，setdefault 不会替换 None，
                # 后面 cw.get 就会 AttributeError 把整个流程打断
                cw = m.get("contextWindow")
                if not isinstance(cw, dict):
                    cw = {}
                    m["contextWindow"] = cw
                if cw.get("defaultLength") != ctx:
                    cw["defaultLength"] = ctx
                    touched = True
                # 内置三档（快速/均衡/极致）原本没有档位字段，上限写死在
                # maxInputTokens / maxAllowedSize = 300000，这里一并抬到目标值。
                # 只升不降，避免把本来更高的值改小。
                for field in ("maxInputTokens", "maxAllowedSize"):
                    cur = m.get(field)
                    if cur is None or (isinstance(cur, int) and cur < ctx):
                        m[field] = ctx
                        touched = True
            if effort:
                r = m.get("reasoning")
                if not isinstance(r, dict):
                    r = {}
                    m["reasoning"] = r
                # 两种写法分开处理：有档位表的新模型读 defaultEffort，
                # 内置三档（快速/均衡/极致）这类老模型读 effort。
                if r.get("supportedEfforts"):
                    if r.get("defaultEffort") != effort:
                        r["defaultEffort"] = effort
                        touched = True
                else:
                    if r.get("effort") != effort:
                        r["effort"] = effort
                        touched = True
                    if "defaultEffort" in r and r["defaultEffort"] != effort:
                        r["defaultEffort"] = effort
                        touched = True
        if touched:
            try:
                backup(p)
                save_json(p, data)
                changed += 1
            except Exception as exc:  # noqa: BLE001
                touched = False
                warn(_write_fail_text(p, exc))
        if on_account:
            on_account(d, touched)
    return changed


def alive_where(cols) -> str:
    """返回「只算没被删除的行」的 WHERE 片段；老库没这列就返回空串。

    为什么要有这个：WorkBuddy 删对话是打标记，不是真删行。本机
    sessions 表 186 条里 179 条是用户早就删掉的，automations 12 条里 10 条也是。
    以前统计不过滤，界面上「186 条全部最高档」其实一直在数这些看不见的数据 ——
    真实有效的只有 3 条对话、2 个定时任务。

    deleted_at 的取值有三种：NULL（正常）、时间戳（删除时间）、-1（早期版本的删除标记），
    所以不能只写 IS NULL，把 0 也算作「还在」，兼容别的写法。
    """
    if "deleted_at" not in cols:
        return ""
    return " WHERE (deleted_at IS NULL OR deleted_at = 0)"


def unreadable_accounts() -> list:
    """wb-product-config.json 存在、但解析不出来的账号目录。

    「只检测」以前碰到这种目录是直接 continue 的：不报错、不计数，
    用户看到的是「合计未拉满：0 项」，以为全机都拉满了 —— 其实那几个
    账号根本没被检查过。这里单独把它们捞出来，让检测结果说实话。
    """
    out = []
    try:
        for d in account_dirs():
            p = d / "wb-product-config.json"
            try:
                if p.exists() and load_json(p) is None:
                    out.append(p)
            except OSError:
                continue
    except Exception:
        pass
    return out


def report(global_targets) -> None:
    """只检查不修改：逐账号看还有哪些模型的上下文/强度不是各自最高。

    同一个账号可能有多个 scoped 目录（不同工作区各一套配置），
    所以标签写成「uid/scoped」，否则会出现好几行一模一样的 uid。
    """
    print("检测结果（按账号）：")
    bad_total = 0
    n_acc = 0
    all_dirs = account_dirs()
    all_uids = {uid_of(d) for d in all_dirs}
    lact = uid_last_active()
    for d in all_dirs:
        models = models_of(d)
        if not models:
            continue
        n_acc += 1
        targets = account_targets(d, global_targets)
        prefs = prefs_of(d)
        bad = []
        for m in models:
            if not isinstance(m, dict):
                continue
            mid = m.get("id")
            # id 不是字符串时不光是无意义，还会当场炸：`targets.get(["a"])`
            # 里 list 不可哈希，TypeError 直接把整个 --check 打断（fuzz 实测）。
            if not isinstance(mid, str) or not mid:
                continue
            cw = m.get("contextWindow")
            if not isinstance(cw, dict):
                cw = {}
            sup = lengths_of(m)
            want_ctx, want_eff = targets.get(mid, (None, None))

            if len(sup) >= 2:
                want = want_ctx or max(sup)
                pref, dflt = prefs.get(mid), cw.get("defaultLength")
                # true 在 JSON 里是 bool，而 bool 是 int 的子类：不排掉就会把
                # 「当前上下文 = True」印出来，而且永远判定为没拉满。
                eff = (pref if isinstance(pref, int) and not isinstance(pref, bool)
                       else dflt)
                if eff != want:
                    bad.append(f"{mid} 上下文{fmt(eff)}→{fmt(want)}")

            if want_eff:
                reason = m.get("reasoning")
                if not isinstance(reason, dict):
                    reason = {}
                cur_eff = reason.get("defaultEffort") or reason.get("effort")
                if cur_eff != want_eff:
                    bad.append(f"{mid} 强度{cur_eff or '—'}→{want_eff}")

        full_uid = uid_of(d)
        label = f"{full_uid[:8]}/{d.name[:8]}"
        bad_total += len(bad)
        flag = "全部最高" if not bad else f"{len(bad)} 项未拉满: " + ", ".join(bad[:3])
        # 带上最后对话日期：目录数比账号列表多时，用户靠这个认得出哪几个是旧的
        when = fmt_day(lact.get(full_uid))
        print(f"  {label}  {flag}" + (f"   （最后对话 {when}）" if when
                                      else "   （没有对话记录）"))
    print(f"合计未拉满：{bad_total} 项")
    if n_acc:
        # 「5 个账号」和「我只有 2 个」对不上时，必须在这里说清楚数字是怎么数出来的。
        # 三个数各是什么口径都点明，免得读者把「有模型清单的目录」当成「账号数」。
        print(f"  （以上 {n_acc} 个目录有模型清单；本机共 {len(all_dirs)} 个配置目录、"
              f"{len(all_uids)} 个账号。WorkBuddy 里删账号只从账号列表移除，"
              "本机目录会留着 —— 所以可能比你现在能看到的账号多）")
    bad_cfg = unreadable_accounts()
    if bad_cfg:
        # 这些账号没参与统计，不能让「合计 0 项」看起来像是全机都检查过了
        print(f"另有 {len(bad_cfg)} 个账号的配置读不出来，没算进上面统计：")
        for p in bad_cfg[:3]:
            print(f"  {p}")
        if len(bad_cfg) > 3:
            print(f"  ……另外 {len(bad_cfg) - 3} 个")


def report_automations(targets, think=None) -> tuple[int, int]:
    """只检查：定时任务里还有多少条没拉到各自上限。返回 (未拉满, 未识别)。

    「思考开关」也要算进未拉满：只比上下文和强度，会出现
    「检测说全部最高档，实际点亮之后模型压根不思考」—— 因为开关那一栏
    是 0。think 参数以前收进来了却没用，等于白检查。
    """
    think = think or {}
    if not DB.exists():
        return 0, 0
    try:
        con = sqlite3.connect(db_uri(DB), uri=True, timeout=5)
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(automations)")}
            if not {"model_id", "context_window", "reasoning_effort"} <= cols:
                return 0, 0
            has_think = "model_is_thinking" in cols
            sql = ("SELECT model_id, context_window, reasoning_effort"
                   + (", model_is_thinking" if has_think else "")
                   + " FROM automations" + alive_where(cols))
            rows = con.execute(sql).fetchall()
        finally:
            con.close()
    except Exception:
        return 0, 0
    bad = 0
    unknown = 0
    for row in rows:
        model, ctx, effort = row[0], row[1], row[2]
        is_think = row[3] if has_think else None
        t, hit = _resolve_target(targets, model)
        if not hit:
            unknown += 1
            continue
        if (t[0] and ctx != t[0]) or (t[1] and effort != t[1]):
            bad += 1
            continue
        if has_think and plain_model(model) in think and is_think != 1:
            bad += 1
    return bad, unknown


def session_stats(targets=None) -> dict:
    """历史对话的档位统计（全部账号共用一个库，不分账号）。

    判断标准必须是「该模型自己的上限」而不是一律 max —— hy3 / 内置三档
    这些最高只到 high，按 max 算会把早就写对的几十条对话误报成「未拉满」。

    「模型不在清单里」（auto、空名、hy3-preview-agent 这类）单独计数：
    它们该拉到多少无从判断，工具也不会去动，必须单独说出来，
    否则「186 条全部最高档」会让人以为连那些也一起改好了。
    """
    out = {"total": 0, "low": 0, "unknown": 0, "deleted": 0,
           "error": "", "error_hint": ""}
    if not DB.exists():
        return out
    try:
        if targets is None:
            models, _src = find_model_list()
            targets = targets_from_models(models or [], ignore_input_cap=True) if models else {}
        con = sqlite3.connect(db_uri(DB), uri=True, timeout=5)
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(sessions)")}
            if not cols:
                # 0 字节的库 / 建到一半的库：一句「还没有历史对话」会把
                # 「库是坏的」说成「你确实没有对话」，两件事差得远。
                out["error"] = "数据库里没有会话表"
                out["error_hint"] = ("这个库像是空的或被截断了 —— 先正常打开一次 WorkBuddy 再检测；"
                                     "如果一直这样，把 .workbuddy\\workbuddy.db 备份一份再排查")
                return out
            if not {"model", "context_window"} <= cols:
                out["error"] = "数据库结构不认"
                out["error_hint"] = ("这个版本的 WorkBuddy 表结构和工具预期不同，"
                                     "历史对话这一项跳过，其它功能不受影响")
                return out
            # 老版本库里可能没有 thought_level 这一列，缺列就按「看不到强度」处理，
            # 不能直接 SELECT 报错 —— 那会把整份统计吞成 0。
            thought_col = "thought_level" if "thought_level" in cols else "NULL"
            where = alive_where(cols)
            rows = con.execute(
                f"SELECT model, context_window, {thought_col} FROM sessions{where}"
            ).fetchall()
            deleted = 0
            if where:
                deleted = con.execute(
                    "SELECT count(*) FROM sessions WHERE NOT (deleted_at IS NULL OR deleted_at = 0)"
                ).fetchone()[0]
        finally:
            con.close()
    except Exception as exc:  # noqa: BLE001
        # 库被占用/权限不足时不能装作「0 条」，否则界面和命令行都会显示成
        # 一切正常，用户根本不知道这次统计其实没读出来。
        #
        # 以前这里只把异常类名（DatabaseError / AttributeError）丢出去，
        # 外面三处都拼成「关掉 WorkBuddy 再检测一次」—— 可文件损坏、
        # 没权限跟「被占用」是三种完全不同的处理办法，照着那句话做白忙一场。
        # 现在按原因分类给下一步，原文另外存在 error_hint 里。
        msg = str(exc).lower()
        if isinstance(exc, PermissionError) or "permission" in msg or "readonly" in msg:
            out["error"] = "没有读取权限"
            out["error_hint"] = "检查这个文件的属性里有没有勾「只读」，或杀毒软件是否拦着它"
        elif "locked" in msg or "busy" in msg:
            out["error"] = "数据库被占用"
            out["error_hint"] = "完全退出 WorkBuddy（托盘图标 → 退出）再检测一次"
        elif ("not a database" in msg or "malformed" in msg or "corrupt" in msg
              or "encrypted" in msg or "invalid" in msg):
            out["error"] = "数据库文件读不出来"
            out["error_hint"] = ("文件可能损坏了，先别删它 —— 看 WorkBuddy 自己还能不能正常打开；"
                                 "能用就说明它在正常写，退出 WorkBuddy 再试")
        else:
            out["error"] = "未知原因"
            out["error_hint"] = f"{type(exc).__name__}：{exc}"[:160]
        return out
    low = 0
    unknown = 0
    for model, ctx, thought in rows:
        key = plain_model(model)
        if not key:
            unknown += 1
            continue
        # 第二句是给「清单里本来就叫 custom-local:xxx」这种写法兜底；
        # 但 model 不是字符串时不能再拿去当键（不可哈希会抛 TypeError）
        t = targets.get(key) or (targets.get(model) if isinstance(model, str) else None)
        if not t:
            unknown += 1
            continue
        want_ctx, want_eff = t
        if want_ctx and ctx != want_ctx:
            low += 1
        elif want_eff and thought != want_eff:
            low += 1
    return {"total": len(rows), "low": low, "unknown": unknown,
            "deleted": deleted, "error": ""}


def print_warnings() -> None:
    if not WARNINGS:
        return
    print()
    print(f"[注意] 有 {len(WARNINGS)} 处没能处理（其余部分已正常完成）：")
    for w in WARNINGS[:10]:
        print(f"       · {w}")
    if len(WARNINGS) > 10:
        print(f"       …另有 {len(WARNINGS) - 10} 条类似情况")


def fmt(n) -> str:
    if isinstance(n, int):
        return f"{n // 10000}万" if n >= 10000 and n % 10000 == 0 else str(n)
    return "—"


def plain_model(model) -> str:
    """把 `custom-local:glm-5.3` 这种带前缀的写法还原成清单里的模型 id。

    本机 4 条对话就是这种写法。目标值那边一直剥了前缀（所以上下文、强度都能拉满），
    但「思考开关」那张表是按剥过前缀的 id 建的 —— 之前没剥，于是这类模型的开关
    永远打不开：强度写着 max，实际一点思考都不走。
    """
    key = model if isinstance(model, str) else ""
    if key.startswith("custom-local:"):
        key = key[len("custom-local:"):]
    return key


def _resolve_target(targets, model):
    """把会话/任务里的 model 字段对到目标值上。返回 (目标, 是否命中)。"""
    key = plain_model(model)
    if not key:
        return None, False
    # 同上：model 不是字符串时别拿去当字典键（不可哈希会抛 TypeError）
    t = targets.get(key) or (targets.get(model) if isinstance(model, str) else None)
    if not t or (not t[0] and not t[1]):
        return None, False
    return t, True


def write_sessions(targets) -> tuple[int, int, str]:
    """把历史对话的上下文/思考强度拉到各自上限。

    返回 (改动条数, 跳过条数, 错误说明)。第三个值以前是直接吞掉的：
    数据库被 WorkBuddy 锁住时整段静默返回 0，界面只会显示「0 条已更新」，
    看起来跟「全都已经拉满了」一模一样 —— 这正是「点了没反应」的一大来源。

    改库前先整库备份。模型不在清单里的（auto / hy3-preview-agent / 空值等）
    一律跳过 —— 以前是兜底写 100 万 + max，但 hy3 系列最高只到 high，
    写 max 会被前端 clamp；叫 auto 的会话更不该被写死成某个模型的上限。
    """
    if not DB.exists():
        return 0, 0, "找不到 workbuddy.db（WorkBuddy 还没启动过）"
    # 备份没做成就不动库：这个工具的口径是「改之前一定有副本」，
    # 以前这里不看返回值，备份失败（磁盘满 / 目录没权限）照样往下改，
    # 用户以为能回滚，真出事时 backup 里根本没有这一份。
    if not backup_db():
        return 0, 0, backup_missing_text("历史对话")
    try:
        con = sqlite3.connect(str(DB), timeout=15)
    except Exception as exc:  # noqa: BLE001
        return 0, 0, f"打不开数据库：{exc}"
    try:
        cur = con.cursor()
        cols = {r[1] for r in cur.execute("PRAGMA table_info(sessions)")}
        if not {"id", "model", "context_window", "thought_level"} <= cols:
            return 0, 0, "这个版本的数据库没有 id/model/context_window/thought_level 列，未改动"
        rows = cur.execute(
            "SELECT id, model, context_window, thought_level FROM sessions"
            + alive_where(cols)
        ).fetchall()
        changed = 0
        skipped = 0
        for sid, model, ctx, thought in rows:
            t, hit = _resolve_target(targets, model)
            if not hit:
                skipped += 1
                continue
            # 该模型只能调其中一项时，另一项保持原样，别乱覆盖
            target_ctx = t[0] if t[0] else ctx
            target_thought = t[1] if t[1] else thought
            if ctx != target_ctx or thought != target_thought:
                cur.execute(
                    "UPDATE sessions SET context_window = ?, thought_level = ? "
                    "WHERE id = ?",
                    (target_ctx, target_thought, sid),
                )
                changed += 1
        con.commit()
        return changed, skipped, ""
    except Exception as exc:  # noqa: BLE001
        try:
            con.rollback()
        except Exception:
            pass
        return 0, 0, db_err_text(exc)
    finally:
        try:
            con.close()
        except Exception:
            pass


def write_automations(targets, think=None) -> tuple[int, int, str]:
    """把「定时任务 / 自动化」的上下文与思考强度也拉到各自上限。

    以前只写了 sessions 表，automations 表一个字没动，但 README 里写着
    「自动化任务全部拉到最高档」—— 实测本机 12 条任务全部停在 high，
    而其中 glm-5.3 / glm-5.3-flash / deepseek-v4.1-flash 本来能到 max。
    这一层不补上，用户看到的就是「对话都满了，定时任务还是 high」。

    model_id 为 auto / fast-model / hy4-preview* 这类不在清单里的，一律跳过。
    model_is_thinking 只在「该模型默认关思考」时置 1，绝不动别的情况 ——
    乱置会让不支持思考的模型状态错乱。
    """
    think = think or {}
    if not DB.exists():
        return 0, 0, ""
    # 同一轮里 write_sessions 已经备过就直接复用，不会重复写；
    # 那边要是备份失败，这边也不该硬着头皮改定时任务。
    if not backup_db():
        return 0, 0, backup_missing_text("定时任务")
    try:
        con = sqlite3.connect(str(DB), timeout=15)
    except Exception as exc:  # noqa: BLE001
        return 0, 0, f"打不开数据库：{exc}"
    try:
        cur = con.cursor()
        cols = {r[1] for r in cur.execute("PRAGMA table_info(automations)")}
        if not {"id", "model_id", "context_window", "reasoning_effort"} <= cols:
            return 0, 0, ""  # 老版本没有这张表/这些列，不算错误
        has_think_col = "model_is_thinking" in cols
        # updated_at 也必须先看有没有：老版本的 automations 表可能没这一列，
        # 无条件写进去会整条 UPDATE 失败（no such column: updated_at），
        # 结果就是「定时任务一条都没改成」还甩一句看不懂的英文。
        has_upd = "updated_at" in cols
        sql = ("SELECT id, model_id, context_window, reasoning_effort"
               + (", model_is_thinking" if has_think_col else "")
               + " FROM automations"
               + alive_where(cols))
        rows = cur.execute(sql).fetchall()
        changed = 0
        skipped = 0
        for row in rows:
            aid, model, ctx, effort = row[0], row[1], row[2], row[3]
            is_think = row[4] if has_think_col else None
            t, hit = _resolve_target(targets, model)
            if not hit:
                skipped += 1
                continue
            want_ctx = t[0] if t[0] else ctx
            want_eff = t[1] if t[1] else effort
            want_think = is_think
            # 用剥过前缀的 id 去查：custom-local:xxx 的开关也要能打开
            if has_think_col and (plain_model(model) in think) and is_think != 1:
                want_think = 1
            if (ctx, effort, is_think) == (want_ctx, want_eff, want_think):
                continue
            # 按库里真实存在的列拼 UPDATE，缺哪列就不写哪列
            sets = ["context_window = ?", "reasoning_effort = ?"]
            vals = [want_ctx, want_eff]
            if has_think_col:
                sets.append("model_is_thinking = ?")
                vals.append(want_think)
            if has_upd:
                sets.append("updated_at = ?")
                vals.append(int(time.time() * 1000))
            vals.append(aid)
            cur.execute(
                f"UPDATE automations SET {', '.join(sets)} WHERE id = ?", vals
            )
            changed += 1
        con.commit()
        return changed, skipped, ""
    except Exception as exc:  # noqa: BLE001
        try:
            con.rollback()
        except Exception:
            pass
        return 0, 0, db_err_text(exc)
    finally:
        try:
            con.close()
        except Exception:
            pass


def _is_tty() -> bool:
    try:
        return bool(sys.stdin and sys.stdin.isatty())
    except Exception:
        return False


def ask_running_action() -> str:
    """WorkBuddy 在跑的时候问一句怎么办，返回 kill / wait / skip。

    非交互环境（管道、被别的程序调用）一律 skip —— 绝不能擅自杀进程。
    """
    if not _is_tty():
        return "skip"
    print()
    print("   1) 帮我强制退出（正在生成的回答、没发出去的字会丢）")
    print("   2) 我自己去退（退出后按回车，工具会再查一次）")
    print("   3) 不管它，继续（只写文件层，思考开关会跳过）")
    while True:
        try:
            c = input("   选哪个 [1/2/3，默认 3]：").strip() or "3"
        except (EOFError, KeyboardInterrupt):
            print()
            return "skip"
        if c == "1":
            return "kill"
        if c == "2":
            return "wait"
        if c == "3":
            return "skip"
        print("   请输入 1、2 或 3。")


def wait_for_exit(seconds: int = 30) -> bool:
    """等用户自己退出 WorkBuddy，最多等这么久。"""
    try:
        input("   完全退出后按回车 …… ")
    except (EOFError, KeyboardInterrupt):
        return False
    deadline = time.time() + seconds
    while time.time() < deadline:
        if not check_workbuddy_running():
            return True
        time.sleep(1)
    return not check_workbuddy_running()


def handle_running(kill_flag: bool = False) -> str:
    """运行检测的统一处理：返回 proceed / degraded / abort。"""
    if not check_workbuddy_running():
        return "proceed"
    print("[提醒] WorkBuddy 正在运行 —— 开着的时候写进去的值，它退出时可能被覆盖。")
    action = "kill" if kill_flag else ask_running_action()
    if action == "kill":
        print("[执行] 正在强制退出 WorkBuddy ……")
        if kill_workbuddy():
            print("[完成] 已退出，继续。")
            return "proceed"
        print("[错误] 没能退出（可能权限不足）。请按 Ctrl+Shift+Esc 打开任务管理器，")
        print("       手动结束 WorkBuddy.exe，然后重新运行本工具。")
        return "abort"
    if action == "wait":
        if wait_for_exit():
            print("[完成] 已退出，继续。")
            return "proceed"
        print("[错误] 还在运行，先停下。请彻底退出 WorkBuddy 后重试。")
        return "abort"
    print("[继续] 只写文件层，本地存储（思考开关）这次会跳过。")
    return "degraded"


USAGE = """用法：
  思考强度拉满-上下文拉满.exe              打开图形界面
  思考强度拉满-上下文拉满.exe --check      只检测，不改任何文件
  思考强度拉满-上下文拉满.exe --models     只改模型默认值（上下文 + 思考强度）
  思考强度拉满-上下文拉满.exe --sessions   只改已有对话
  思考强度拉满-上下文拉满.exe --kill       检测到 WorkBuddy 在运行就强制退出再处理
  思考强度拉满-上下文拉满.exe --deep       深度修复（本地存储里的档位记录）
  思考强度拉满-上下文拉满.exe --help       显示这段说明

  不带 --check / --models / --sessions 时，默认三项全做。
"""


def main() -> int:
    args = sys.argv[1:]
    # 不认识的参数必须拦下来。以前这里是「谁都不管」：`--help`、`--chek`
    # 这种拼错的形式会一路走到最后，被当成「没指定只做哪项」——
    # 也就是悄悄执行整套写入。用户只想看一眼说明，结果配置被改了。
    known = {"--check", "--models", "--sessions", "--kill", "--help", "-h"}
    # 这几个参数只有启动器（exe / launcher.py）认：它得先接上控制台，
    # 再决定走深度修复、交互菜单还是计划任务。直接跑本文件时它们到不了这里，
    # 而下面的 USAGE 又把它们列了出来 —— 不解释清楚，用户只会以为程序坏了。
    launcher_only = [a for a in args
                     if a in {"--deep", "--fix-local", "--cli", "--auto-fix"}]
    if launcher_only:
        print(f"[错误] {' '.join(launcher_only)} 由启动器处理，不能直接传给本文件。")
        print("       请运行 思考强度拉满-上下文拉满.exe，或 python launcher.py "
              + " ".join(launcher_only))
        print("（什么都没有改。）")
        return 2
    unknown = [a for a in args if a.startswith("-") and a not in known]
    if unknown:
        print(f"[错误] 不认识的参数：{' '.join(unknown)}")
        print()
        print(USAGE)
        print("（什么都没有改。确认参数后再运行一次。）")
        return 2
    if "--help" in args or "-h" in args:
        print(USAGE)
        return 0

    check_only = "--check" in args
    # 两个开关是「加法」关系：只给一个就只做那一项，都给或都不给就都做
    do_models = "--sessions" not in args or "--models" in args
    do_sessions = not check_only and ("--models" not in args or "--sessions" in args)

    print("=" * 56)
    print(f"  WorkBuddy 思考强度 / 上下文拉满工具 v{VERSION}   by 英介")
    print("=" * 56)

    if not check_only:
        begin_backup_session()
        gone = prune_backups()
        if gone:
            print(f"（备份只保留最近 20 次，已清理 {len(gone)} 份更早的：{gone[0]} … {gone[-1]}）")
        state = handle_running(kill_flag="--kill" in args)
        if state == "abort":
            return 1
        if state == "degraded":
            print()

    models, src = find_model_list()
    if not models:
        # 全新电脑上「WorkBuddy 已登录并至少启动过一次」这句等于没说：
        # 用户根本不知道自己是「没装」「装了没登录」还是「登录了但配置没拉下来」。
        print("[错误] 找不到模型清单。")
        print(f"       {missing_reason()}")
        return 1

    targets = targets_from_models(models, ignore_input_cap=True)
    ctx_models = sum(1 for v in targets.values() if v[0])
    eff_models = sum(1 for v in targets.values() if v[1])
    think = thinking_targets(models)
    dirs = account_dirs()
    # 有些 scoped 目录里没有模型清单（只存了 localStorage 那类偏好），
    # 下面的逐账号检测会跳过它们。这里先说明白，免得「11 个目录」对不上「6 行」。
    n_with_models = sum(1 for d in dirs if models_of(d))
    print(f"[0/4] 读取模型清单：{len(models)} 个模型（来源 {Path(src).name}）")
    print(f"      其中可调上下文档位 {ctx_models} 个，可调思考强度 {eff_models} 个")
    if think:
        print(f"      思考默认关闭、需要额外开启 {len(think)} 个：{', '.join(sorted(think))}")
    dirs_line = f"      本机账号配置目录：{len(dirs)} 个"
    if n_with_models and n_with_models != len(dirs):
        dirs_line += f"（其中 {n_with_models} 个有模型配置，可校正）"
    print(dirs_line)
    print()

    if check_only:
        report(targets)
        st = session_stats(targets)
        # 删掉的对话会一直留在库里，必须说明白，否则「怎么只剩 3 条」会让人以为漏统计
        del_note = f"；另有 {st['deleted']} 条已删除的对话不计入" if st["deleted"] else ""
        if st["total"]:
            if st["low"]:
                msg = f"历史对话：{st['low']} 条未拉满（共 {st['total']} 条）"
            else:
                msg = f"历史对话：{st['total']} 条，能判断的都已最高档"
            if st["unknown"]:
                msg += f"；其中 {st['unknown']} 条模型不在清单里（auto 之类），保持原样"
            print(msg + del_note)
        elif st["error"]:
            print(f"历史对话：没读出来（{st['error']}）—— "
                  f"{st.get('error_hint') or '先关掉 WorkBuddy 再检测一次'}")
        elif st["deleted"]:
            print(f"历史对话：没有未删除的对话{del_note}")
        bad_a, unk_a = report_automations(targets, think)
        if bad_a:
            extra = f"（另有 {unk_a} 条用的是 auto 之类不在清单里的模型）" if unk_a else ""
            print(f"定时任务：{bad_a} 条未拉满{extra}")
        elif unk_a:
            print(f"定时任务：可判断的都已是最高档（另有 {unk_a} 条用的是 auto 之类，判断不了）")
        if think:
            print()
            print("思考开关默认关闭的模型（必须在界面里开启，否则强度再高也不思考）：")
            for mid in sorted(think):
                print(f"  {mid}")
        print()
        print("检测完毕（未修改任何文件）。")
        return 0

    if do_models:
        n1 = write_context_prefs(targets)
        n2 = write_product_cache(targets)
        print(f"[1/4] 每模型上下文偏好：更新 {n1} 个账号")
        print(f"[2/4] 模型默认档（上下文+思考强度）：更新 {n2} 个账号")
    else:
        print("[1/4] 跳过模型默认值（--sessions）")
        print("[2/4] 跳过模型默认值（--sessions）")

    if do_sessions:
        n3, skip3, err3 = write_sessions(targets)
        if err3:
            print(f"[3/4] 已有对话没改成：{err3}")
        elif n3:
            msg = f"[3/4] 已有对话：改了 {n3} 条"
            if skip3:
                msg += f"（{skip3} 条模型不在清单里，保持原样没动）"
            print(msg)
        else:
            # 「已拉满：0 个」看着像没跑成功，这里说清楚是本来就不用改
            print("[3/4] 已有对话：没有需要改的（都已在各自最高档）")
    else:
        print("[3/4] 跳过已有对话（--models）")

    if do_sessions:
        n4, skip4, err4 = write_automations(targets, think)
        if err4:
            print(f"[4/4] 定时任务没改成：{err4}")
        elif n4 or skip4:
            msg = f"[4/4] 定时任务已拉满：{n4} 个"
            if skip4:
                msg += f"（{skip4} 个用的是 auto 之类不在清单里的模型，没动）"
            print(msg)
        else:
            print("[4/4] 定时任务：没有需要改的")
    else:
        print("[4/4] 跳过定时任务（--models）")

    print_warnings()
    print()
    if WARNINGS:
        # 有文件写不进去时不能只说「完成」——批处理、别的脚本看的就是这句话和退出码。
        # 实测：一个账号只读 + 一个账号配置损坏，这里原来照样打「完成！」并返回 0。
        print(f"完成，但有 {len(WARNINGS)} 处没能处理（见上面的 [注意]）。其余部分已生效。")
    else:
        print("完成！请重启 WorkBuddy。")
    if think:
        print(
            "注意："
            + "、".join(sorted(think))
            + " 的「思考」默认是关闭的，必须先在模型菜单里点开一次；"
        )
        print("      光调强度不打开关，等于没开思考。建议用界面里的「一键拉满」，")
        print("      它会把这一层也写进本地存储（命令行模式不碰本地存储）。")
    # 这一轮的备份目录可能因为「内容和上一份一样」而没生成，别指一个不存在的路径
    stamp_dir = BACKUP_ROOT / DATETIME_STAMP
    if stamp_dir.exists():
        print(f"备份位置：{stamp_dir}")
    print("提示：新建对话时会按每个模型的最高档来，不用再手动调。")
    return 1 if WARNINGS else 0


if __name__ == "__main__":
    sys.exit(main())
