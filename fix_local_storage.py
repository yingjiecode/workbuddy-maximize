#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy 思考强度/上下文 深度修复  v3
作者：英介

为什么需要它：
  WorkBuddy 的“每个模型当前档位”有三份数据：
    1. 模型清单缓存 wb-product-config.json 里的 defaultEffort / defaultLength（默认值）
    2. 历史对话数据库 sessions 表（每个对话自己的值）
    3. 浏览器本地存储 localStorage 里的“上次选过的档位”
       - cb-effort:by-model:<账号>   {"kimi-k3.1-pro":"high", ...}
       - cb-newtask:model:<账号>     {"id":"kimi-k3.1-pro","reasoningEffort":"high"}
  程序读取优先级是 3 > 1，所以只改 1、2 时，凡是“曾经手动选过”的模型都会
  继续显示旧档位，看起来就是“有些生效、有些没生效”。

  第 3 份数据存在 leveldb 里，不能直接改文件（会损坏）。
  本脚本的做法：临时用调试模式启动 WorkBuddy，让程序自己去改这份数据，
  改完立刻生效，不需要再重启。

用法：
  1. 完全退出 WorkBuddy（托盘右键退出，任务管理器里确认没有）
  2. 运行：python fix_local_storage.py
  3. 脚本会自己把 WorkBuddy 打开并修好，改完窗口会刷新
"""

import json
import re
import socket
import struct
import base64
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from workbuddy_maximize import (  # noqa: E402
    VERSION as APP_VERSION,
    check_workbuddy_running,
    fallback_uid,
    find_model_list,
    handle_running,
    recent_uid,
    targets_from_models,
    thinking_targets,
    workbuddy_exe,
)

# 只在这里算一次（找 exe 要扫注册表和几个盘，别每次都用都扫一遍）。
# 函数本体放在核心层：界面也要用它判断「这台电脑到底装没装 WorkBuddy」。
EXE = workbuddy_exe()
PORTS = [9222, 9333, 9444]


# ---------------------------------------------------------------- WebSocket
def ws_connect(url: str, timeout: float = 15.0):
    m = re.match(r"ws://([^:/]+):(\d+)(/.*)", url)
    if not m:
        raise RuntimeError(f"无法解析调试地址：{url}")
    host, port, path = m.group(1), int(m.group(2)), m.group(3)
    s = socket.create_connection((host, port), timeout=timeout)
    s.settimeout(timeout)
    key = base64.b64encode(os.urandom(16)).decode()
    req = (
        f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
        "Upgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
    )
    s.sendall(req.encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = s.recv(4096)
        if not chunk:
            raise RuntimeError("调试端口握手失败：连接被关闭")
        buf += chunk
    head, rest = buf.split(b"\r\n\r\n", 1)
    if b"101" not in head.split(b"\r\n")[0]:
        raise RuntimeError("调试端口拒绝连接：" + head.decode("utf-8", "replace")[:200])
    return s, [rest]


def ws_send(sock, text: str) -> None:
    data = text.encode("utf-8")
    n = len(data)
    frame = bytearray([0x81])
    if n < 126:
        frame.append(0x80 | n)
    elif n < 65536:
        frame.append(0x80 | 126)
        frame += struct.pack(">H", n)
    else:
        frame.append(0x80 | 127)
        frame += struct.pack(">Q", n)
    mask = os.urandom(4)
    frame += mask
    frame += bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    sock.sendall(bytes(frame))


def _recv_exact(sock, n, buf):
    while len(buf[0]) < n:
        chunk = sock.recv(65536)
        if not chunk:
            raise RuntimeError("调试连接已断开")
        buf[0] += chunk
    out, buf[0] = buf[0][:n], buf[0][n:]
    return out


def ws_recv(sock, buf):
    payload = b""
    while True:
        h = _recv_exact(sock, 2, buf)
        fin = h[0] & 0x80
        opcode = h[0] & 0x0F
        masked = h[1] & 0x80
        ln = h[1] & 0x7F
        if ln == 126:
            ln = struct.unpack(">H", _recv_exact(sock, 2, buf))[0]
        elif ln == 127:
            ln = struct.unpack(">Q", _recv_exact(sock, 8, buf))[0]
        # 64 位长度字段没上限：帧头被截断/错位时会读出一个天文数字，
        # 然后 _recv_exact 一直读到超时。正常返回的 JSON 也就几百 KB，
        # 超过 64MB 一律当成连接坏了。
        if ln > 64 * 1024 * 1024:
            raise RuntimeError(f"调试连接返回了异常大的数据帧（{ln} 字节）")
        mask = _recv_exact(sock, 4, buf) if masked else None
        data = _recv_exact(sock, ln, buf)
        if mask:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        if opcode == 0x8:
            raise RuntimeError("调试连接被页面关闭")
        if opcode in (0x9, 0xA):
            # 0x9 是 ping、0xA 是 pong，都不是数据帧：跳过。
            # 以前只跳 ping，pong 帧会被拼进 payload 里一起 json.loads，
            # 解析失败后只能靠 evaluate 的 20 秒循环硬等。
            continue
        payload += data
        if fin:
            return payload


# ---------------------------------------------------------------- CDP
# 调试端口永远在本机，请求绝不能走系统代理：开着 VPN / 公司代理客户端时，
# urllib 会读注册表里的 ProxyServer，把 http://127.0.0.1:9222/json/version 发给
# 代理服务器 —— 端口明明起来了，却一直判定成「不是 WorkBuddy」，
# 于是白等 90/150 秒后报「调试端口没起来 / 没找到可操作的页面」。
# 显式给一个空代理的 opener，把这条路彻底关掉。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_json(url: str, timeout: float = 3.0):
    with _OPENER.open(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def debug_env(port: int) -> dict:
    """构造启动环境：WorkBuddy 只认这个环境变量来开 CDP。

    主程序里的原话是：
        const n = process.env.WORKBUDDY_REMOTE_DEBUGGING_PORT;
        if (n && /^\\d+$/.test(n)) app.commandLine.appendSwitch('remote-debugging-port', n)
    也就是说命令行传 --remote-debugging-port 它根本不看，
    必须用环境变量。这也是之前端口一直起不来、localStorage 写不进去的真正原因。
    """
    env = dict(os.environ)
    env["WORKBUDDY_REMOTE_DEBUGGING_PORT"] = str(port)
    return env


def _port_open(p: int, timeout: float = 0.3) -> bool:
    """先做一次 TCP 探测，比等 HTTP 超时快得多。

    find_port 现在要查两个 HTTP 接口，端口全关时每次调用最慢能拖到 9 秒，
    而它是在「等端口起来」的循环里被反复调用的。
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        return s.connect_ex(("127.0.0.1", p)) == 0
    finally:
        s.close()


def _is_workbuddy_port(port: int) -> bool:
    """这个调试端口后面到底是不是 WorkBuddy。

    9222 是 Chromium 系的公共调试端口，用户只要开着带 --remote-debugging-port
    的 Chrome / Edge / 某些国产客户端，它也会在这个端口上应答。
    以前只判断「HTTP 能连通」，就会把浏览器的 localStorage 当成 WorkBuddy 的写，
    写完还报成功 —— 用户看到「已完成」但实际一点没变。
    """
    try:
        info = http_json(f"http://127.0.0.1:{port}/json/version", timeout=1.5)
    except Exception:
        return False
    blob = json.dumps(info, ensure_ascii=False)
    if "WorkBuddy" in blob:
        return True
    try:
        pages = http_json(f"http://127.0.0.1:{port}/json/list", timeout=1.5)
    except Exception:
        return False
    for t in pages or []:
        text = (t.get("url") or "") + (t.get("title") or "")
        if "WorkBuddy" in text or "app.asar" in text:
            return True
    return False


def find_port() -> int | None:
    for p in PORTS:
        if _port_open(p) and _is_workbuddy_port(p):
            return p
    return None


def pick_free_port() -> int | None:
    """挑一个没被占用的端口再交给 WorkBuddy。

    原来写死 9222：如果本机装了别的东西（Chrome 调试、某些国产客户端）
    已经占着 9222，WorkBuddy 起不来调试端口，用户只会看到「端口没起来」，
    完全不知道是被别的软件占着。
    """
    for p in PORTS:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", p))
            return p
        except OSError:
            continue
        finally:
            s.close()
    return None


def pick_page(port: int):
    targets = http_json(f"http://127.0.0.1:{port}/json/list")
    pages = [
        t for t in targets
        if t.get("type") == "page" and t.get("webSocketDebuggerUrl")
        and (
            "WorkBuddy" in (t.get("url") or "")
            or "app.asar" in (t.get("url") or "")
            or "WorkBuddy" in (t.get("title") or "")
        )
    ]
    if not pages:
        # 兜底：万一标题和 URL 都被裁掉了，退回按 file:// 优先，但绝不选
        # edge:// / chrome:// / http(s):// 这类明显是浏览器的页面
        pages = [
            t for t in targets
            if t.get("type") == "page" and t.get("webSocketDebuggerUrl")
            and (t.get("url") or "").startswith("file://")
        ]
    if not pages:
        return None
    pages.sort(key=lambda t: 0 if "file://" in (t.get("url") or "") else 1)
    return pages[0]


def evaluate(ws_sock, buf, expr: str, msg_id: int = 1):
    ws_send(ws_sock, json.dumps({
        "id": msg_id,
        "method": "Runtime.evaluate",
        "params": {"expression": expr, "returnByValue": True, "awaitPromise": True},
    }))
    deadline = time.time() + 20
    while time.time() < deadline:
        raw = ws_recv(ws_sock, buf)
        try:
            msg = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            continue
        if msg.get("id") != msg_id:
            continue
        if "error" in msg:
            raise RuntimeError(str(msg["error"]))
        res = msg.get("result", {})
        if res.get("exceptionDetails"):
            raise RuntimeError(json.dumps(res["exceptionDetails"], ensure_ascii=False)[:400])
        return res.get("result", {}).get("value")
    raise RuntimeError("等待页面返回超时")


# ---------------------------------------------------------------- 主流程
def build_js(efforts: dict, contexts: dict, think: dict | None = None,
             ns: str = "") -> str:
    """生成在页面里执行的脚本。

    ns = 账号命名空间（localStorage 键名后缀，等于账号 uid）。
    必须在 Python 侧兜底传进来：全新安装的机器上 localStorage 里一条 cb-* 键
    都没有（用户还没手动调过任何档位），JS 端推断不出 uid，自建出来的
    `cb-effort:by-model` 这种没有账号后缀的键 WorkBuddy 根本不读，
    写了等于没写，而旧的校验逻辑还会误报 OK。
    """
    return r"""
(() => {
  const EFF = __EFF__;
  const CTX = __CTX__;
  const THINK = __THINK__;
  const NS_FALLBACK = __NS__;
  const out = [];
  const collect = () => { const a = []; for (let i = 0; i < localStorage.length; i++) a.push(localStorage.key(i)); return a; };
  const keys0 = collect();

  // 账号命名空间：**优先用 Python 传进来的当前账号**，推不出来才从已有键猜。
  // 以前顺序是反的（先猜、猜不到才用 NS_FALLBACK），在多账号机器上会出事：
  // localStorage 是所有账号共用的，只要里面还留着旧账号的键，猜出来的 ns 就是
  // 旧账号，于是当前账号的键压根不会被建 —— 改的是别人，报的是成功。
  let ns = NS_FALLBACK || '';
  if (!ns) {
    const prefixes = ['cb-newtask:model:', 'cb-effort:by-model:', 'cb-thinking-pref:by-model:'];
    for (const p of prefixes) {
      const hit = keys0.find(k => k && k.startsWith(p) && k.length > p.length);
      if (hit) { ns = hit.slice(p.length); break; }
    }
  }

  const effKey = 'cb-effort:by-model:' + ns;
  const thKey = 'cb-thinking-pref:by-model:' + ns;

  // 1) 每个模型的历史思考强度
  let effKeys = keys0.filter(k => k && k.startsWith('cb-effort:by-model'));
  // 当前账号的键必须进写入集合，哪怕它现在还不存在。
  // 只写「已存在的键」正是那个假成功的根源：当前账号从没手动调过档位时
  // 它没有自己的键，于是整段循环跟它无关，VERIFY 却照样 OK。
  if (ns && effKeys.indexOf(effKey) < 0) effKeys.push(effKey);
  // 拿不到账号 ID 时别再自建 `cb-effort:by-model:`（后缀为空）这种键：
  // 程序不读，纯属往用户的 localStorage 里扔垃圾。直接走下面的 VERIFY-FAIL。
  if (effKeys.length === 0 && ns) effKeys = [effKey];
  for (const k of effKeys) {
    let cur = {};
    try { cur = JSON.parse(localStorage.getItem(k) || '{}') || {}; } catch (e) { cur = {}; }
    for (const mid in EFF) cur[mid] = EFF[mid];
    localStorage.setItem(k, JSON.stringify(cur));
    out.push('effort ' + k + ' -> ' + Object.keys(cur).length + ' 个模型');
  }

  // 2) 新建对话时默认的模型选择（档位 + 上下文 + 思考开关一起带上）
  for (const k of keys0.filter(k => k && k.startsWith('cb-newtask:model'))) {
    let cur = null;
    try { cur = JSON.parse(localStorage.getItem(k) || 'null'); } catch (e) { cur = null; }
    if (!cur || !cur.id) continue;
    // custom-local:xxx 这种写法要剥掉前缀再查表（核心层 plain_model 同款处理）。
    // 不剥的话 EFF[cur.id] 永远是 undefined，这类对话的档位一项都不会被改。
    const pid = cur.id.indexOf('custom-local:') === 0 ? cur.id.slice(13) : cur.id;
    let hit = false;
    if (EFF[pid] && cur.reasoningEffort !== EFF[pid]) {
      cur.reasoningEffort = EFF[pid];
      hit = true;
    }
    if (CTX[pid] && cur.contextWindow !== CTX[pid]) {
      cur.contextWindow = CTX[pid];
      hit = true;
    }
    if (THINK[pid] && cur.isThinking !== true) {
      cur.isThinking = true;
      hit = true;
    }
    if (hit) {
      localStorage.setItem(k, JSON.stringify(cur));
      out.push('newtask ' + cur.id + ' -> ' + (EFF[pid] || '') + (THINK[pid] ? ' +思考开' : ''));
    }
  }

  // 3) 思考开关（true = 启用思考）
  //    关键：这个键可能一条都没有（从没手动开过），必须自己建出来，
  //    否则 onlyReasoning=false 的模型永远停在「思考关闭」，强度调到 max 也不思考。
  let thKeys = keys0.filter(k => k && k.startsWith('cb-thinking-pref:by-model'));
  if (ns && thKeys.indexOf(thKey) < 0) thKeys.push(thKey);  // 同 effort：当前账号不能漏
  if (thKeys.length === 0 && ns) thKeys = [thKey];
  for (const k of thKeys) {
    let cur = {};
    try { cur = JSON.parse(localStorage.getItem(k) || '{}') || {}; } catch (e) { cur = {}; }
    let n = 0;
    for (const mid in THINK) { if (cur[mid] !== true) { cur[mid] = true; n++; } }
    if (n) { localStorage.setItem(k, JSON.stringify(cur)); out.push('think-on ' + k + ' +' + n); }
  }
  // 同一份偏好在旧版本里还叫过这些名字，存在就一起开
  for (const k of keys0.filter(k => k && k.startsWith('cb-thinking-pref') && !k.startsWith('cb-thinking-pref:by-model'))) {
    let cur = {};
    try { cur = JSON.parse(localStorage.getItem(k) || '{}') || {}; } catch (e) { cur = {}; }
    let n = 0;
    for (const mid in THINK) { if (cur[mid] !== true) { cur[mid] = true; n++; } }
    if (n) { localStorage.setItem(k, JSON.stringify(cur)); out.push('think-on ' + k + ' +' + n); }
  }

  // 4) 关闭“经济模式”（有则置为 true = 最大模式）
  if (localStorage.getItem('cb-max-mode-enabled') !== 'true') {
    localStorage.setItem('cb-max-mode-enabled', 'true');
    out.push('max-mode -> true');
  }

  // 5) 回读校验：确认真的落盘了，别只报「写了」实际没写进去
  //    注意：这里必须重新 collect()，否则刚自建出来的键不在 keys0 里，
  //    校验循环一次都不跑，会输出「VERIFY-OK … 0 项」，属于假成功。
  const keys1 = collect();
  const usedEff = keys1.filter(k => k && k.startsWith('cb-effort:by-model'));
  const usedTh = keys1.filter(k => k && k.startsWith('cb-thinking-pref:by-model'));
  const verify = [];
  let okCount = 0, badCount = 0;
  for (const k of usedEff) {
    let cur = {};
    try { cur = JSON.parse(localStorage.getItem(k) || '{}') || {}; } catch (e) { cur = {}; }
    for (const mid in EFF) {
      if (cur[mid] === EFF[mid]) okCount++; else badCount++;
    }
    verify.push(k + ' 里 ' + Object.keys(cur).length + ' 个模型');
  }
  let thOk = 0, thBad = 0;
  for (const k of usedTh) {
    let cur = {};
    try { cur = JSON.parse(localStorage.getItem(k) || '{}') || {}; } catch (e) { cur = {}; }
    for (const mid in THINK) {
      if (cur[mid] === true) thOk++; else thBad++;
    }
  }
  if (!ns) verify.push('VERIFY-FAIL 没取到账号ID（键名后缀为空），写进去的键程序不认，请重启一次 WorkBuddy 再试');
  // 硬校验：当前账号自己的那个键必须真的写对。
  // 以前只统计「所有已存在键里有几项对得上」—— 当前账号的键压根没建时，
  // 统计照样全对，于是「改的是旧账号、报的是完成」能一路通过。
  if (ns && Object.keys(EFF).length) {
    let mine = {};
    try { mine = JSON.parse(localStorage.getItem(effKey) || '{}') || {}; } catch (e) { mine = {}; }
    let miss = 0;
    for (const mid in EFF) { if (mine[mid] !== EFF[mid]) miss++; }
    if (miss) verify.push('VERIFY-FAIL 当前账号（' + ns.slice(0, 8) + '）的档位键有 ' + miss + ' 项没写进去');
  }
  if (!Object.keys(EFF).length) {
    // 一个可写强度都没有时，下面的循环一次都不跑，okCount 会是 0，
    // 旧逻辑会输出「VERIFY-OK 思考强度 0 项已确认」—— 0 项也报 OK，等于自欺。
    verify.push('VERIFY-FAIL 没有可写的思考强度（模型清单里没有档位信息）');
  }
  else if (!usedEff.length) verify.push('VERIFY-FAIL 没找到任何 cb-effort 键（账号后缀推断失败）');
  else if (badCount === 0) verify.push('VERIFY-OK 思考强度 ' + okCount + ' 项已确认（' + usedEff.length + ' 个账号键）');
  else verify.push('VERIFY-FAIL 思考强度里有 ' + badCount + ' 项没写进去');
  if (THINK && Object.keys(THINK).length) {
    if (!usedTh.length) verify.push('VERIFY-FAIL 没找到 cb-thinking-pref 键（开关没写成）');
    else if (thBad === 0) verify.push('VERIFY-OK 思考开关 ' + thOk + ' 项已确认打开');
    else verify.push('VERIFY-FAIL 思考开关有 ' + thBad + ' 项仍是关的');
  }
  return out.concat(verify).join('\n') || 'no-change';
})()
""".replace("__EFF__", json.dumps(efforts, ensure_ascii=False)).replace(
        "__CTX__", json.dumps(contexts, ensure_ascii=False)
    ).replace("__THINK__", json.dumps(think or {}, ensure_ascii=False)).replace(
        "__NS__", json.dumps(ns or "", ensure_ascii=False)
    )


def main() -> int:
    print("=" * 60)
    print(f"  WorkBuddy 思考强度深度修复 v{APP_VERSION}   by 英介")
    print("=" * 60)

    models, src = find_model_list()
    if not models:
        print("[错误] 找不到模型清单，请先正常启动一次 WorkBuddy。")
        return 1
    targets = targets_from_models(models, ignore_input_cap=True)
    efforts = {m: e for m, (c, e) in targets.items() if e}
    contexts = {m: c for m, (c, e) in targets.items() if c}
    think = thinking_targets(models)
    print(f"[1/4] 模型清单：{len(models)} 个（{Path(src).name}）")
    print(f"      可设思考强度 {len(efforts)} 个，可设上下文 {len(contexts)} 个")
    if think:
        print(f"      思考默认关闭、需要开启 {len(think)} 个：{', '.join(sorted(think))}")
    print()

    if check_workbuddy_running():
        state = handle_running(kill_flag="--kill" in sys.argv[1:])
        if state == "abort":
            return 1
        if state == "degraded" and find_port() is None:
            # 开着又没有调试端口：再 Popen 一个实例只会激活已有窗口，
            # 端口永远起不来，白等 90 秒才报错。这里直接说清楚。
            print("[错误] WorkBuddy 还开着，而且没有调试端口。")
            print("       这一层必须由程序自己去写，开着的时候写不进去。")
            print("       请托盘图标右键 → 退出（只关窗口不算），再运行一次。")
            return 1

    port = find_port()
    if port is None:
        print("[2/4] 以调试模式启动 WorkBuddy ……")
        if EXE is None or not EXE.exists():
            print("[错误] 找不到 WorkBuddy 主程序（WorkBuddy.exe）。")
            print("       请用环境变量指定路径后重试，例如：")
            print(r'       set WORKBUDDY_EXE=D:\Apps\WorkBuddy\WorkBuddy.exe')
            return 1
        port_to_use = pick_free_port()
        if port_to_use is None:
            print("[错误] 9222 / 9333 / 9444 三个调试端口都被别的程序占用了。")
            print("       请关掉占用端口的程序（常见是开了调试模式的浏览器）后重试。")
            return 1
        subprocess.Popen(
            [str(EXE)],
            close_fds=True,
            env=debug_env(port_to_use),
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        deadline = time.time() + 90
        while time.time() < deadline and port is None:
            time.sleep(1.5)
            port = find_port()
        if port is None:
            print("[错误] 调试端口没起来。可能被杀毒软件拦截，或软件不允许多实例。")
            print("       请手动打开 WorkBuddy 后，把界面截图发给我。")
            return 1
    else:
        print(f"[2/4] 检测到已有调试端口 {port}")

    print("[3/4] 等待界面加载 ……")
    page = None
    deadline = time.time() + 90
    while time.time() < deadline:
        try:
            page = pick_page(port)
        except Exception:
            page = None
        if page:
            break
        time.sleep(2)
    if not page:
        print("[错误] 没找到可操作的页面窗口。")
        return 1
    print(f"      目标页面：{(page.get('url') or '')[:80]}")

    ws, buf = ws_connect(page["webSocketDebuggerUrl"])
    text = ""
    try:
        evaluate(ws, buf, "1+1", 900)  # 连通性自检
        result = evaluate(
            # recent_uid() 在「一条对话都没有」时是空的（刚登录的新用户），
            # 后缀为空写出来的键程序不读 —— 这里同样要有兜底
            ws, buf, build_js(efforts, contexts, think,
                              recent_uid() or fallback_uid()), 901
        )
        text = str(result or "")
        print("[4/4] 写入结果：")
        for line in text.splitlines():
            print("      " + line)
        try:
            evaluate(ws, buf, "setTimeout(()=>location.reload(),300),'reloading'", 902)
        except Exception:
            pass
    finally:
        try:
            ws.close()
        except Exception:
            pass

    print()
    # 以前这里不看校验结果，一律打印「完成！」并返回 0 —— 明明 VERIFY-FAIL
    # 写着「没写进去」，屏幕上还是「完成」，用户下一次打开发现档位没变，
    # 只会觉得这工具在骗人。现在按校验结果给结论。
    if "VERIFY-FAIL" in text:
        print("没完全成功：上面带 VERIFY-FAIL 的那几行就是没写进去的部分。")
        print("最常见的原因是 WorkBuddy 当时还开着，内存里的旧值又盖回去了。")
        print("请托盘图标右键 → 退出（只关窗口不算），再跑一次；还不行就把这段输出发我。")
        return 1
    if "VERIFY-OK" not in text:
        # 页面一个字都没回（脚本被拦、窗口提前刷新、evaluate 拿到空值）：
        # 以前这种情况因为「没有 VERIFY-FAIL」而算成功，属于假成功。
        print("没有拿到校验结果，无法确认是否写进去了。")
        print("请把这整段输出发我；也可以先重启 WorkBuddy 再跑一次。")
        return 1
    print("完成！窗口已经刷新，现在打开任意模型菜单，思考强度应显示该模型的最高档。")
    print("以后如果又变回低档，再运行一次本脚本即可（会自己打开软件）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
