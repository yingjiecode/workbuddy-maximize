# -*- coding: utf-8 -*-
"""豆包工作「长期拉满」启动器与运行时注入。

豆包工作的模型菜单是每次打开应用时向服务端重新拉取的（本地 IndexedDB 里的
``samantha-web-mode-model-menu-store`` 只是断网兜底缓存，24 小时内有效但正常
联网时会被服务端菜单覆盖）。所以只改本地缓存，重开一次就会被刷回默认 300K /
高/中。这里采用不改程序文件的做法：

1. 把「豆包工作」的桌面 / 开始菜单快捷方式改成调用本工具（带 --doubao-launch）；
2. 用户双击「豆包工作」时，本工具在后台以本地调试端口启动豆包工作；
3. 通过本地调试协议给聊天页面注入一段脚本，在页面收到
   ``/alice/slot/mode_model/menu``（以及 brief_list）的 XHR 响应时，
   把每个模型的思考强度默认档、上下文默认档、switchMemoryV2 默认偏好改为最高；
4. 页面把修改后的菜单当作服务端下发结果使用并写入缓存；工具随豆包工作退出而退出。

只修改用户自己的快捷方式（原文件有备份），不修改豆包工作安装目录里的任何文件。
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import doubao_work as dw

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ---------------------------------------------------------------- 路径
def doubao_app_dir() -> Path | None:
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    candidates = [
        local / "DoubaoWork" / "Application" / "app",
        local / "DoubaoWork" / "Application",
    ]
    for path in candidates:
        exe = path / "DoubaoWork.exe"
        if exe.is_file():
            return path
    return None


def doubao_exe() -> str:
    app = doubao_app_dir()
    if app is None:
        raise FileNotFoundError("没有找到 DoubaoWork.exe，请先安装豆包工作客户端。")
    return str(app / "DoubaoWork.exe")


def prefs_path() -> Path | None:
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    p1 = local / "DoubaoWork" / "User Data" / "Default" / "Preferences"
    if p1.is_file():
        return p1
    base = local / "DoubaoWork" / "User Data"
    try:
        for profile in base.iterdir():
            p = profile / "Preferences"
            if p.is_file():
                return p
    except Exception:
        pass
    return None


# ---------------------------------------------------------------- WebSocket / CDP
def _ws_connect(url: str, timeout: float = 8.0):
    import re

    m = re.match(r"ws://([^:/]+):(\d+)(/.*)", url)
    if not m:
        raise RuntimeError(f"无法解析调试地址：{url}")
    host, port, path = m.group(1), int(m.group(2)), m.group(3)
    sock = socket.create_connection((host, port), timeout=timeout)
    sock.settimeout(timeout)
    key = base64.b64encode(os.urandom(16)).decode()
    req = (
        f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
        "Upgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
    )
    sock.sendall(req.encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            sock.close()
            raise RuntimeError("调试端口握手失败：连接被关闭")
        buf += chunk
    head, rest = buf.split(b"\r\n\r\n", 1)
    if b"101" not in head.split(b"\r\n")[0]:
        sock.close()
        raise RuntimeError("调试端口拒绝连接")
    return sock, [rest]


def _ws_send(sock, text: str) -> None:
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


def _ws_recv(sock, buf):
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
        if ln > 64 * 1024 * 1024:
            raise RuntimeError("调试帧过大")
        mask = _recv_exact(sock, 4, buf) if masked else None
        data = _recv_exact(sock, ln, buf)
        if mask:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        if opcode == 0x8:
            raise RuntimeError("调试连接已关闭")
        if opcode in (0x9, 0xA):
            continue
        payload += data
        if fin:
            return payload


def _http_json(url: str, timeout: float = 1.5):
    with _OPENER.open(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


class _Cdp:
    def __init__(self, ws_url: str):
        self.sock, self.buf = _ws_connect(ws_url)
        self._id = 0

    def send(self, method: str, params: dict | None = None, wait: float = 5.0):
        self._id += 1
        mid = self._id
        _ws_send(self.sock, json.dumps({
            "id": mid, "method": method, "params": params or {},
        }))
        deadline = time.time() + wait
        old_timeout = self.sock.gettimeout()
        self.sock.settimeout(max(0.2, min(1.0, max(0.2, deadline - time.time()))))
        try:
            while time.time() < deadline:
                try:
                    raw = _ws_recv(self.sock, self.buf)
                except socket.timeout:
                    continue
                except Exception:
                    return None
                try:
                    msg = json.loads(raw.decode("utf-8", "replace"))
                except Exception:
                    continue
                if msg.get("id") == mid:
                    if "error" in msg:
                        raise RuntimeError(str(msg["error"]))
                    return msg.get("result")
            return None
        finally:
            try:
                self.sock.settimeout(old_timeout)
            except Exception:
                pass

    def start_drain(self):
        def _drain():
            try:
                self.sock.settimeout(None)
                while True:
                    _ws_recv(self.sock, self.buf)
            except Exception:
                pass

        t = threading.Thread(target=_drain, daemon=True)
        t.start()

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


# ---------------------------------------------------------------- 注入脚本
# 注意：这里只用 ES5 写法，兼容页面和调试注入；对 XHR 实例覆盖 responseText /
# response 的 getter，保证应用在 readystatechange 里读到的就是改过的菜单 JSON。
INJECT_JS = r"""
(function () {
  'use strict';
  if (window.__dwMaxHooked) return;
  window.__dwMaxHooked = true;
  window.__dwMaxStats = { responses: 0, models: 0, effort: 0, ctx: 0, mem: 0, other: 0, lastUrl: '' };

  function maxEffort(opts) {
    var best = null, bn = -1;
    if (!opts || !opts.length) return null;
    for (var i = 0; i < opts.length; i++) {
      var o = opts[i];
      if (!o || typeof o !== 'object') continue;
      var nm = String(o.name == null ? '' : o.name);
      if (nm.indexOf('自动') >= 0 || /auto/i.test(nm)) continue;
      var n = Number(o.level);
      if (!isFinite(n)) continue;
      if (n > bn) { bn = n; best = o.level; }
    }
    return best;
  }

  function ctxRank(k) {
    var m = /^\s*(\d+(?:\.\d+)?)\s*([kmg]?)\s*$/i.exec(String(k == null ? '' : k));
    if (!m) return null;
    var mult = { '': 1, k: 1000, m: 1000000, g: 1000000000 };
    return parseFloat(m[1]) * mult[(m[2] || '').toLowerCase()];
  }

  function maxCtx(opts) {
    var best = null, br = null;
    if (!opts || !opts.length) return null;
    for (var i = 0; i < opts.length; i++) {
      var o = opts[i];
      if (!o || typeof o !== 'object') continue;
      var k = o.key;
      if (k === undefined || k === null || !String(k).trim()) continue;
      var r = ctxRank(k);
      if (r === null) continue;
      if (br === null || r > br) { br = r; best = k; }
    }
    return best;
  }

  function patchMenuObject(root) {
    var stats = { models: 0, effort: 0, ctx: 0, mem: 0, other: 0 };
    var maxMap = {};
    var seenModels = {};

    function collect(o) {
      if (!o || typeof o !== 'object') return;
      if (Object.prototype.toString.call(o) === '[object Array]') {
        for (var i = 0; i < o.length; i++) collect(o[i]);
        return;
      }
      if (o.model_item_key !== undefined && o.reasoning_effort_config && typeof o.reasoning_effort_config === 'object') {
        var lv = maxEffort(o.reasoning_effort_config.option_list);
        if (lv !== null) {
          maxMap[String(o.model_item_key)] = lv;
          seenModels[String(o.model_item_key)] = 1;
        }
      }
      for (var k in o) {
        if (Object.prototype.hasOwnProperty.call(o, k)) collect(o[k]);
      }
    }
    collect(root);
    var modelCount = 0;
    for (var mk in seenModels) if (Object.prototype.hasOwnProperty.call(seenModels, mk)) modelCount++;
    stats.models = modelCount;

    function patchDefaultEffort(o) {
      if (!o || typeof o !== 'object') return;
      if (o.model && typeof o.model === 'object' && typeof o.reasoning_effort === 'number') {
        var key = o.model.model_item_key !== undefined ? String(o.model.model_item_key) :
                  (o.model.item_id !== undefined ? String(o.model.item_id) : '');
        var target = Object.prototype.hasOwnProperty.call(maxMap, key) ? maxMap[key] : 7;
        if (o.reasoning_effort !== target) { o.reasoning_effort = target; stats.effort++; }
      }
    }

    // 有些模型（如 MiniMax M4、Step 5）官方支持 1M，但服务端菜单只下发
    // 256K/300K，前端又要求所选档位必须在 option_list 里。这里直接补齐 1M 档。
    function patchContextConfig(cc) {
      if (!cc || typeof cc !== 'object') return;
      var lists = [];
      if (Object.prototype.toString.call(cc.option_list) === '[object Array]') lists.push(cc.option_list);
      if (Object.prototype.toString.call(cc.optionList) === '[object Array]') lists.push(cc.optionList);
      if (!lists.length) return;
      var target = null;
      for (var li = 0; li < lists.length; li++) {
        var opts = lists[li];
        var has1m = false;
        for (var i = 0; i < opts.length; i++) {
          var ok = opts[i] && opts[i].key;
          if (ok !== undefined && ok !== null && String(ok).trim().toLowerCase() === '1m') {
            has1m = true; break;
          }
        }
        if (!has1m) {
          opts.push({ key: '1m', name: '1M' });
          stats.ctx++;
        }
        var t = maxCtx(opts);
        if (t !== null && (target === null || ctxRank(t) > ctxRank(target))) target = t;
      }
      if (target === null) return;
      if (Object.prototype.hasOwnProperty.call(cc, 'default_key') || cc.defaultKey === undefined) {
        if (cc.default_key !== target) { cc.default_key = target; stats.ctx++; }
      }
      if (cc.defaultKey !== undefined && cc.defaultKey !== target) {
        cc.defaultKey = target; stats.ctx++;
      }
    }

    function walk(o) {
      if (!o || typeof o !== 'object') return;
      if (Object.prototype.toString.call(o) === '[object Array]') {
        for (var i = 0; i < o.length; i++) walk(o[i]);
        return;
      }
      if (o.reasoning_effort_config && typeof o.reasoning_effort_config === 'object') {
        var mx = maxEffort(o.reasoning_effort_config.option_list);
        if (mx !== null && o.reasoning_effort_config.default_level !== mx) {
          o.reasoning_effort_config.default_level = mx;
          stats.effort++;
        }
      }
      if (o.context_length_config && typeof o.context_length_config === 'object') {
        patchContextConfig(o.context_length_config);
      }
      if (o.contextLengthConfig && typeof o.contextLengthConfig === 'object') {
        patchContextConfig(o.contextLengthConfig);
      }
      patchDefaultEffort(o);
      if (o.tag_disable_memory === true) { o.tag_disable_memory = false; stats.other++; }
      if (o.switch_memory_strategy !== undefined && o.switch_memory_strategy !== 0) {
        o.switch_memory_strategy = 0; stats.other++;
      }
      if (o.menu_conf_v2 && typeof o.menu_conf_v2 === 'object' &&
          (!o.switch_memory_v2 || typeof o.switch_memory_v2 !== 'object')) {
        o.switch_memory_v2 = { default_reasoning_effort: 7, default_context_length: '1m', selection_mode: 'model' };
        stats.mem += 3;
      }
      if (o.menuConfV2 && typeof o.menuConfV2 === 'object' &&
          (!o.switchMemoryV2 || typeof o.switchMemoryV2 !== 'object')) {
        o.switchMemoryV2 = { default_reasoning_effort: 7, default_context_length: '1m', selection_mode: 'model' };
        stats.mem += 3;
      }
      for (var k in o) {
        if (!Object.prototype.hasOwnProperty.call(o, k)) continue;
        var key = String(k);
        if ((key === 'switch_memory_v2' || key === 'switchMemoryV2') && o[k] && typeof o[k] === 'object') {
          var sm = o[k];
          if (sm.default_reasoning_effort !== 7) { sm.default_reasoning_effort = 7; stats.mem++; }
          if (sm.default_context_length !== '1m') { sm.default_context_length = '1m'; stats.mem++; }
          if (sm.selection_mode !== 'model') { sm.selection_mode = 'model'; stats.mem++; }
        }
        walk(o[k]);
      }
    }
    walk(root);
    return stats;
  }

  function patchResponseText(raw) {
    if (typeof raw !== 'string' || raw.length < 20) return raw;
    if (raw.indexOf('reasoning_effort_config') < 0 &&
        raw.indexOf('context_length_config') < 0 &&
        raw.indexOf('switch_memory_v2') < 0 &&
        raw.indexOf('switchMemoryV2') < 0 &&
        raw.indexOf('menu_conf_v2') < 0 &&
        raw.indexOf('tag_disable_memory') < 0) return raw;
    var obj;
    try { obj = JSON.parse(raw); } catch (e) { return raw; }
    var st;
    try { st = patchMenuObject(obj); } catch (e) { return raw; }
    if (!st || (st.effort + st.ctx + st.mem + st.other) === 0) return raw;
    window.__dwMaxStats.responses++;
    window.__dwMaxStats.models = Math.max(window.__dwMaxStats.models, st.models);
    window.__dwMaxStats.effort += st.effort;
    window.__dwMaxStats.ctx += st.ctx;
    window.__dwMaxStats.mem += st.mem;
    window.__dwMaxStats.other += st.other;
    try { return JSON.stringify(obj); } catch (e) { return raw; }
  }

  function isTargetUrl(u) {
    u = String(u || '');
    return u.indexOf('/alice/slot/mode_model/menu') >= 0 ||
           u.indexOf('/alice/slot/action_bar_v3/brief_list') >= 0 ||
           u.indexOf('/alice/dispatch/setting') >= 0 ||
           u.indexOf('/alice/user/config/pull') >= 0;
  }

  try {
    var proto = XMLHttpRequest.prototype;
    var origOpen = proto.open;
    var origSend = proto.send;
    var textDesc = Object.getOwnPropertyDescriptor(proto, 'responseText');
    var respDesc = Object.getOwnPropertyDescriptor(proto, 'response');
    function installOverrides(xhr) {
      if (xhr.__dwMaxDefined) return;
      xhr.__dwMaxDefined = true;
      try {
        Object.defineProperty(xhr, 'responseText', {
          configurable: true,
          get: function () {
            var raw;
            try { raw = textDesc.get.call(this); } catch (e) { return ''; }
            if (!isTargetUrl(this.__dwMaxUrl) || this.readyState !== 4) return raw;
            if (this.__dwMaxRaw === raw && this.__dwMaxPatched !== undefined) return this.__dwMaxPatched;
            var patched = patchResponseText(raw);
            this.__dwMaxRaw = raw;
            this.__dwMaxPatched = patched;
            window.__dwMaxStats.lastUrl = String(this.__dwMaxUrl).slice(0, 180);
            return patched;
          }
        });
      } catch (e) {}
      try {
        Object.defineProperty(xhr, 'response', {
          configurable: true,
          get: function () {
            var rt = this.responseType;
            if (!isTargetUrl(this.__dwMaxUrl) || this.readyState !== 4) {
              return respDesc && respDesc.get ? respDesc.get.call(this) : undefined;
            }
            if (rt === 'json') {
              var val;
              try { val = respDesc.get.call(this); } catch (e) { return val; }
              if (val && typeof val === 'object') {
                try {
                  var stt = patchMenuObject(val);
                  if (stt && (stt.effort + stt.ctx + stt.mem + stt.other) > 0) {
                    window.__dwMaxStats.responses++;
                    window.__dwMaxStats.effort += stt.effort;
                    window.__dwMaxStats.ctx += stt.ctx;
                    window.__dwMaxStats.mem += stt.mem;
                    window.__dwMaxStats.other += stt.other;
                  }
                } catch (e) {}
              }
              return val;
            }
            if (rt === 'text' || rt === '' || rt === undefined) {
              var raw;
              try { raw = textDesc.get.call(this); } catch (e) { return ''; }
              if (this.__dwMaxRaw === raw && this.__dwMaxPatched !== undefined) return this.__dwMaxPatched;
              var p = patchResponseText(raw);
              this.__dwMaxRaw = raw; this.__dwMaxPatched = p;
              return p;
            }
            return respDesc && respDesc.get ? respDesc.get.call(this) : undefined;
          }
        });
      } catch (e) {}
    }
    proto.open = function (method, url) {
      this.__dwMaxUrl = String(url || '');
      var r = origOpen.apply(this, arguments);
      try { installOverrides(this); } catch (e) {}
      return r;
    };
  } catch (e) {}

  try {
    if (typeof window.fetch === 'function') {
      var origFetch = window.fetch;
      window.fetch = function (input, init) {
        var u = typeof input === 'string' ? input : (input && input.url) || '';
        var p = origFetch.apply(this, arguments);
        if (!isTargetUrl(u)) return p;
        return p.then(function (resp) {
          try {
            return resp.clone().text().then(function (raw) {
              var patched = patchResponseText(raw);
              if (patched === raw) return resp;
              var headers = new Headers(resp.headers);
              headers.delete('content-length');
              headers.delete('content-encoding');
              return new Response(patched, { status: resp.status, statusText: resp.statusText, headers: headers });
            }).catch(function () { return resp; });
          } catch (e) { return resp; }
        });
      };
    }
  } catch (e) {}
  window.__dwMaxPatchText = patchResponseText;
  window.__dwMaxPatchObj = patchMenuObject;
})();
"""


# ---------------------------------------------------------------- 工具自身启动
def tool_exe() -> str | None:
    """返回当前工具的 exe 路径（源码运行时返回 None，不安装快捷方式）。"""
    if getattr(sys, "frozen", False):
        return str(Path(sys.executable).resolve())
    return None


def _run_ps(script: str) -> str:
    """执行一段 PowerShell 脚本，设置 UTF-8 输出。"""
    full = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
        "$ErrorActionPreference='Stop';" + script
    )
    encoded = base64.b64encode(full.encode("utf-16-le")).decode()
    out = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True,
        creationflags=CREATE_NO_WINDOW,
        timeout=20,
    )
    return (out.stdout or b"").decode("utf-8", "replace").strip()


def _shortcut_dirs() -> list[Path]:
    home = Path.home()
    dirs = [
        home / "Desktop",
        Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop",
        home / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        home / "AppData" / "Roaming" / "Microsoft" / "Internet Explorer" / "Quick Launch" / "User Pinned" / "TaskBar",
        home / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup",
    ]
    return [d for d in dirs if d.is_dir()]


def _is_doubao_shortcut(item: dict) -> bool:
    """判断快捷方式是不是「豆包工作」的（首次接管前指向 DoubaoWork.exe；
    接管后指向本工具的 exe 并带 --doubao-launch；升级到新目录时也要能认出旧版接管过的快捷方式）。"""
    target = str(item.get("target") or "").lower()
    args = str(item.get("args") or "")
    name = Path(str(item.get("path") or "")).stem
    if target.endswith("doubaowork.exe"):
        return True
    if "--doubao-launch" in args and target.endswith(".exe"):
        return True
    if "豆包" in name and target.endswith(".exe"):
        return True
    return False


def _list_doubao_shortcuts() -> list[dict]:
    """找出所有「豆包工作」的 .lnk（返回路径、目标、图标等）。"""
    paths = []
    for d in _shortcut_dirs():
        try:
            for p in d.rglob("*.lnk"):
                paths.append(str(p))
        except Exception:
            pass
    if not paths:
        return []
    ps = r"""
$ws = New-Object -ComObject WScript.Shell
$arr = @()
foreach ($p in $env:DW_LNK_PATHS -split "`n") {
  if (-not $p) { continue }
  try {
    $sc = $ws.CreateShortcut($p)
    $arr += [pscustomobject]@{path=$p; target=$sc.TargetPath; args=$sc.Arguments; working=$sc.WorkingDirectory; icon=$sc.IconLocation; desc=$sc.Description}
  } catch {}
}
$arr | ConvertTo-Json -Compress -Depth 5
"""
    # 用环境变量传路径避免转义问题
    old = os.environ.get("DW_LNK_PATHS")
    os.environ["DW_LNK_PATHS"] = "\n".join(paths)
    try:
        raw = _run_ps(ps)
    finally:
        if old is None:
            os.environ.pop("DW_LNK_PATHS", None)
        else:
            os.environ["DW_LNK_PATHS"] = old
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    result = []
    for item in data or []:
        if _is_doubao_shortcut(item):
            result.append(item)
    return result


def _backup_shortcuts(shortcuts: list[dict], base_dir: Path) -> Path | None:
    if not shortcuts:
        return None
    try:
        root = Path(base_dir) / "backup" / ("shortcut-backup-" + time.strftime("%Y%m%d-%H%M%S"))
        root.mkdir(parents=True, exist_ok=True)
        for i, item in enumerate(shortcuts):
            src = Path(item["path"])
            if src.is_file():
                shutil.copy2(src, root / f"{i + 1}-{src.name}")
        manifest = root / "manifest.json"
        manifest.write_text(json.dumps(shortcuts, ensure_ascii=False, indent=2), encoding="utf-8")
        # 只保留最近 10 个快捷方式备份目录
        parent = root.parent
        dirs = sorted(
            [p for p in parent.iterdir() if p.is_dir() and p.name.startswith("shortcut-backup-") and (p / "manifest.json").exists()],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in dirs[10:]:
            shutil.rmtree(old, ignore_errors=True)
        return root
    except Exception:
        return None


def _autostart_entries() -> list[dict]:
    """读取 HKCU\\...\\Run 里豆包工作的开机自启项（不发通知、不改任何东西）。"""
    try:
        import winreg
    except Exception:
        return []
    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    result = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ) as k:
            i = 0
            while True:
                try:
                    name, value, typ = winreg.EnumValue(k, i)
                except OSError:
                    break
                i += 1
                n = str(name or "")
                v = str(value or "")
                low_n = n.lower()
                low_v = v.lower()
                if (
                    "doubaowork" in low_n
                    or "doubao work" in low_n
                    or "doubaowork.exe" in low_v
                    or "豆包工作" in n
                    or "豆包工作" in v
                ):
                    result.append({
                        "hive": "HKCU",
                        "key": key_path,
                        "name": n,
                        "value": v,
                        "type": typ,
                    })
    except OSError:
        pass
    return result


AUTOSTART_NAME_APP = "doubaowork"
AUTOSTART_NAME_OURS = "MaximizeAutoStart"
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_STARTUP_APPROVED_RUN_KEY = (
    r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
)


def _startup_approved_bytes(enabled: bool) -> bytes:
    """StartupApproved\\Run 的 12 字节值：前 4 字节 02=启用、03=禁用。"""
    if enabled:
        return struct.pack("<I", 2) + b"\x00" * 8
    filetime = int(time.time() * 10_000_000) + 116444736000000000
    return struct.pack("<I", 3) + struct.pack("<Q", filetime)


def _read_run_value(name: str):
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_READ) as k:
            value, _typ = winreg.QueryValueEx(k, name)
            return str(value)
    except FileNotFoundError:
        return None
    except OSError:
        return None


def _read_startup_approved(name: str):
    import winreg
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, _STARTUP_APPROVED_RUN_KEY, 0, winreg.KEY_READ
        ) as k:
            value, _typ = winreg.QueryValueEx(k, name)
            if isinstance(value, (bytes, bytearray)):
                return bytes(value)
            return None
    except FileNotFoundError:
        return None
    except OSError:
        return None


def _approved_matches(value, enabled: bool) -> bool:
    if not value or len(value) < 4:
        return False
    prefix = struct.unpack("<I", bytes(value[:4]))[0]
    return prefix == (2 if enabled else 3)


def _write_startup_approved(name: str, enabled: bool) -> None:
    import winreg
    data = _startup_approved_bytes(enabled)
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER, _STARTUP_APPROVED_RUN_KEY, 0, winreg.KEY_SET_VALUE
    ) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_BINARY, data)


def startup_guard_status() -> dict:
    """返回当前启动保护状态（只读，供诊断/验证使用）。"""
    ours_run = _read_run_value(AUTOSTART_NAME_OURS)
    app_run = _read_run_value(AUTOSTART_NAME_APP)
    app_approved = _read_startup_approved(AUTOSTART_NAME_APP)
    ours_approved = _read_startup_approved(AUTOSTART_NAME_OURS)
    app_disabled = _approved_matches(app_approved, False)
    ours_disabled = _approved_matches(ours_approved, False)
    return {
        "ours_name": AUTOSTART_NAME_OURS,
        "ours_run": ours_run,
        "ours_disabled": ours_disabled,
        "app_name": AUTOSTART_NAME_APP,
        "app_run": app_run,
        "app_disabled": app_disabled,
        "ok": bool(
            ours_run and "--doubao-launch" in ours_run and not ours_disabled and app_disabled
        ),
    }


def install_autostart(base_dir: Path, log=None) -> dict:
    """用系统级启动保护接管豆包工作开机自启，防止客户端自己把自启项改回原版。

    做法：
    - 写入独立自启项 MaximizeAutoStart -> "<本工具 exe>" --doubao-launch；
    - 同时把 HKCU Run 里的豆包工作自启项 doubaowork 改成同一命令（兼容旧逻辑）；
    - 在 HKCU\\...\\Explorer\\StartupApproved\\Run 里把 doubaowork 标记为禁用，
      Windows 登录时就会跳过该自启项，即使豆包工作自己把 Run 项写回原版也不会自动启动。
    """
    def emit(level, text):
        if log:
            log(level, text)

    exe = tool_exe()
    if not exe:
        return {"ok": False, "reason": "source_mode", "changed": 0, "total": 0}

    try:
        import winreg
    except Exception as exc:  # noqa: BLE001
        emit("warn", f"无法读取 Windows 开机自启配置：{exc}")
        return {"ok": False, "reason": "winreg", "changed": 0, "total": 2}

    desired = '"{}" --doubao-launch'.format(exe)
    before = {
        "desired": desired,
        "entries": [
            {
                "hive": "HKCU",
                "key": _RUN_KEY,
                "name": AUTOSTART_NAME_APP,
                "value": _read_run_value(AUTOSTART_NAME_APP),
            },
            {
                "hive": "HKCU",
                "key": _RUN_KEY,
                "name": AUTOSTART_NAME_OURS,
                "value": _read_run_value(AUTOSTART_NAME_OURS),
            },
        ],
        "startup_approved": {
            AUTOSTART_NAME_APP: (
                _read_startup_approved(AUTOSTART_NAME_APP).hex()
                if _read_startup_approved(AUTOSTART_NAME_APP) is not None
                else None
            ),
            AUTOSTART_NAME_OURS: (
                _read_startup_approved(AUTOSTART_NAME_OURS).hex()
                if _read_startup_approved(AUTOSTART_NAME_OURS) is not None
                else None
            ),
        },
    }

    ours_approved_target = _startup_approved_bytes(True)
    app_run_now = _read_run_value(AUTOSTART_NAME_APP)
    ours_run_now = _read_run_value(AUTOSTART_NAME_OURS)
    app_approved_now = _read_startup_approved(AUTOSTART_NAME_APP)
    ours_approved_now = _read_startup_approved(AUTOSTART_NAME_OURS)

    need_change = (
        (app_run_now or "").strip() != desired
        or (ours_run_now or "").strip() != desired
        or not _approved_matches(app_approved_now, False)
        or not _approved_matches(ours_approved_now, True)
    )
    backup_dir = None
    if not need_change:
        emit("info", "豆包工作启动保护已经生效：独立启动项有效、原自启项已被 Windows 禁用")
        return {
            "ok": True,
            "changed": 0,
            "total": 2,
            "guard": True,
            "backup": "",
            "app_entry_disabled": True,
            "our_entry": AUTOSTART_NAME_OURS,
        }

    try:
        parent_backup = Path(base_dir) / "backup"
        base_name = "autostart-backup-" + time.strftime("%Y%m%d-%H%M%S")
        backup_dir = parent_backup / base_name
        suffix = 2
        while backup_dir.exists():
            backup_dir = parent_backup / (base_name + "-" + str(suffix))
            suffix += 1
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "manifest.json").write_text(
            json.dumps(before, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        parent = backup_dir.parent
        old_dirs = sorted(
            [
                p for p in parent.iterdir()
                if p.is_dir() and p.name.startswith("autostart-backup-") and (p / "manifest.json").exists()
            ],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in old_dirs[10:]:
            shutil.rmtree(old, ignore_errors=True)
    except Exception as exc:  # noqa: BLE001
        emit("warn", f"备份开机自启配置失败：{exc}")

    changed = 0
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if (app_run_now or "").strip() != desired:
                winreg.SetValueEx(k, AUTOSTART_NAME_APP, 0, winreg.REG_SZ, desired)
                changed += 1
            if (ours_run_now or "").strip() != desired:
                winreg.SetValueEx(k, AUTOSTART_NAME_OURS, 0, winreg.REG_SZ, desired)
                changed += 1
        if not _approved_matches(app_approved_now, False):
            _write_startup_approved(AUTOSTART_NAME_APP, False)
            changed += 1
        if not _approved_matches(ours_approved_now, True):
            _write_startup_approved(AUTOSTART_NAME_OURS, True)
            changed += 1
    except Exception as exc:  # noqa: BLE001
        emit("warn", f"写入豆包工作启动保护失败：{exc}")

    status = startup_guard_status()
    ok = bool(status.get("ok"))
    if ok:
        emit(
            "ok",
            "已启用启动保护：写入独立启动项「{}」，并在系统里禁用豆包工作原自启项「{}」"
            "（客户端再把它改回原版也不会自动启动它）；原配置已备份在 {}".format(
                AUTOSTART_NAME_OURS, AUTOSTART_NAME_APP, str(backup_dir) if backup_dir else "备份目录"
            ),
        )
    elif changed:
        emit("warn", "已尝试写入豆包工作启动保护，但回读校验未通过，请检查启动项权限")
    return {
        "ok": ok,
        "changed": changed,
        "total": 2,
        "guard": True,
        "backup": str(backup_dir or ""),
        "app_entry_disabled": bool(status.get("app_disabled")),
        "our_entry": AUTOSTART_NAME_OURS,
        "status": status,
    }


def install_shortcuts(base_dir: Path, log=None) -> dict:
    """把豆包工作快捷方式改成经本工具启动器启动（自动保持拉满）。"""
    def emit(level, text):
        if log:
            log(level, text)

    exe = tool_exe()
    if not exe:
        return {"ok": False, "reason": "源码运行模式不修改快捷方式", "changed": 0}

    shortcuts = _list_doubao_shortcuts()
    if not shortcuts:
        emit("warn", "没有找到「豆包工作」的桌面 / 开始菜单快捷方式；可以手动把快捷方式指向本工具并加参数 --doubao-launch。")
        return {"ok": False, "reason": "no_shortcut", "changed": 0}

    to_change = []
    for item in shortcuts:
        target = str(item.get("target") or "").lower()
        args = str(item.get("args") or "")
        if target == exe.lower() and "--doubao-launch" in args:
            continue
        to_change.append(item)

    if not to_change:
        emit("info", "豆包工作快捷方式已经指向自动拉满启动器")
        return {"ok": True, "changed": 0, "total": len(shortcuts)}

    backup_dir = _backup_shortcuts(to_change, Path(base_dir))
    # 用 JSON 清单文件传给 PowerShell，避免中文路径/命令行转义问题
    payload = []
    for item in to_change:
        orig_target = str(item.get("target") or "")
        orig_icon = str(item.get("icon") or "")
        if not orig_icon or orig_icon.startswith(","):
            orig_icon = orig_target + ",0"
        payload.append({
            "path": item["path"],
            "target": exe,
            "args": "--doubao-launch",
            "working": str(Path(exe).parent),
            "icon": orig_icon,
            "desc": item.get("desc") or "豆包工作（自动拉满）",
        })
    tmp = Path(os.environ.get("TEMP", ".")) / f"dw_shortcuts_{os.getpid()}.json"
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    ps = r"""
$items = Get-Content -LiteralPath $env:DW_LNK_FILE -Raw -Encoding UTF8 | ConvertFrom-Json
$ws = New-Object -ComObject WScript.Shell
foreach ($it in $items) {
  $sc = $ws.CreateShortcut([string]$it.path)
  $sc.TargetPath = [string]$it.target
  $sc.Arguments = [string]$it.args
  $sc.WorkingDirectory = [string]$it.working
  $sc.IconLocation = [string]$it.icon
  $sc.Description = [string]$it.desc
  $sc.Save()
}
"OK"
"""
    old = os.environ.get("DW_LNK_FILE")
    os.environ["DW_LNK_FILE"] = str(tmp)
    try:
        raw = _run_ps(ps)
    except Exception as exc:
        raw = ""
        emit("warn", f"更新快捷方式失败：{exc}")
    finally:
        if old is None:
            os.environ.pop("DW_LNK_FILE", None)
        else:
            os.environ["DW_LNK_FILE"] = old
        try:
            tmp.unlink()
        except Exception:
            pass
    if "OK" not in raw:
        return {"ok": False, "reason": "ps_failed", "changed": 0}

    emit(
        "ok",
        "已更新 {} 个「豆包工作」快捷方式为自动拉满启动（以后双击即可，原快捷方式备份在 {}）".format(
            len(to_change), str(backup_dir) if backup_dir else "备份目录"
        ),
    )
    return {"ok": True, "changed": len(to_change), "total": len(shortcuts), "backup": str(backup_dir or "")}


# ---------------------------------------------------------------- 启动与监听
def _pick_free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def _is_chat_target(t: dict) -> bool:
    if t.get("type") != "page":
        return False
    u = str(t.get("url") or "")
    return "doubaowork-chat" in u and bool(t.get("webSocketDebuggerUrl"))


def _attach_target(t: dict, log_fn=None) -> _Cdp | None:
    cdp = _Cdp(t["webSocketDebuggerUrl"])
    cdp.send("Page.enable", {}, wait=3.0)
    ok = False
    for _ in range(3):
        cdp.send("Page.addScriptToEvaluateOnNewDocument", {"source": INJECT_JS}, wait=4.0)
        cdp.send("Page.reload", {"ignoreCache": False}, wait=3.0)
        time.sleep(1.2)
        try:
            res = cdp.send(
                "Runtime.evaluate",
                {"expression": "!!window.__dwMaxHooked", "returnByValue": True},
                wait=4.0,
            )
            if isinstance(res, dict) and res.get("result", {}).get("value") is True:
                ok = True
                break
        except Exception:
            pass
    if not ok:
        cdp.close()
        raise RuntimeError("页面未加载注入脚本")
    cdp.start_drain()
    if log_fn:
        log_fn("ok", "已注入豆包工作模型菜单拉满脚本，页面会始终使用最高档菜单")
    return cdp


def watch_loop(port: int, proc=None, stop_event: threading.Event | None = None, log_fn=None) -> None:
    """监听豆包工作页面，注入脚本；应用退出或 stop_event 置位时返回。"""
    sessions: dict[str, _Cdp] = {}
    first_seen: dict[str, float] = {}
    try:
        while stop_event is None or not stop_event.is_set():
            if proc is not None and proc.poll() is not None:
                break
            if proc is None and not dw.is_running():
                break
            try:
                targets = _http_json(f"http://127.0.0.1:{port}/json/list", timeout=1.2)
            except Exception:
                time.sleep(0.25)
                continue
            now = time.time()
            for t in targets or []:
                if not _is_chat_target(t):
                    continue
                tid = str(t.get("id") or "")
                if not tid or tid in sessions:
                    continue
                first_seen.setdefault(tid, now)
                # 等页面开始加载后再注入并 reload，避免打断页面初始化
                if now - first_seen[tid] < 1.2:
                    continue
                try:
                    cdp = _attach_target(t, log_fn)
                except Exception as exc:
                    if log_fn and (now - first_seen.get(tid, now)) < 3:
                        log_fn("warn", f"附加豆包工作页面失败，稍后重试：{exc}")
                    time.sleep(0.5)
                    continue
                if cdp is not None:
                    sessions[tid] = cdp
            time.sleep(0.25)
    finally:
        for s in sessions.values():
            s.close()


def launch_and_watch() -> int:
    """快捷方式入口：后台带调试端口启动豆包工作并注入拉满脚本。"""
    app_dir = doubao_app_dir()
    if app_dir is None:
        return 1
    exe = str(app_dir / "DoubaoWork.exe")
    base_dir = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent

    def log(level, text):
        try:
            dw.write_log(base_dir, level, text)
        except Exception:
            pass

    # 已经有豆包工作在运行：正常唤起即可，不重复开调试实例
    if dw.is_running():
        try:
            subprocess.Popen([exe], cwd=str(app_dir), close_fds=True)
        except Exception:
            pass
        return 0

    port = _pick_free_port()
    log("info", f"自动拉满启动器正在启动豆包工作（本地调试端口 {port}）")
    try:
        proc = subprocess.Popen(
            [exe, f"--remote-debugging-port={port}", "--no-first-run"],
            cwd=str(app_dir),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except Exception as exc:
        log("err", f"启动豆包工作失败：{exc}")
        return 1

    # 等待窗口进程退出；watch_loop 里也会监听
    watch_thread = threading.Thread(
        target=watch_loop, args=(port, proc, None, log), daemon=True
    )
    watch_thread.start()
    try:
        proc.wait()
    except Exception:
        pass
    watch_thread.join(timeout=2.0)
    log("info", "豆包工作已退出，自动拉满启动器结束")
    return 0


def spawn_launcher_from_gui() -> bool:
    """不再使用：新版由快捷方式直接调用 --doubao-launch；保留给旧流程兼容。"""
    exe = tool_exe()
    if not exe:
        return False
    try:
        flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        subprocess.Popen([exe, "--doubao-launch"], creationflags=flags, close_fds=True)
        return True
    except Exception:
        return False