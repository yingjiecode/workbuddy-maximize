# -*- coding: utf-8 -*-
"""豆包工作（DoubaoWork）思考强度 / 上下文拉满核心（供统一界面调用）。

豆包工作（Electron / Chromium 内核）把模型菜单和深度思考开关保存在本机
IndexedDB（LevelDB）里：

    %LOCALAPPDATA%\\DoubaoWork\\User Data\\Default\\IndexedDB\\
        chrome_doubaowork-chat_0.indexeddb.leveldb

和档位相关的只有两条数据记录：
    samantha-web-mode-model-menu-store   模型菜单（含各模型的思考强度、上下文档位与默认值）
    samantha-web-deep-thinking-store     深度思考开关

实现上用纯 Python 读写 LevelDB：
  · 只读取 .ldb / .log，解出最新值；不碰索引、存在记录和元数据。
  · 写入时要求豆包工作完全退出；先把整个 LevelDB 目录备份到 backup/doubao-时间戳，
    再向当前最新的 .log 追加一条 WriteBatch（只覆盖这两条数据记录，版本号前缀
    保持不变），写后重读校验，失败自动用备份还原。

作者：英介
"""

from __future__ import annotations

import json
import os
import re
import shutil
import struct
import subprocess
import time
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000
_PROC_IMAGE = "DoubaoWork.exe"

MENU_STORE = "samantha-web-mode-model-menu-store"
DEEP_STORE = "samantha-web-deep-thinking-store"

_BACKUP_PREFIX = "doubao-"
_BACKUP_NAME = re.compile(r"^doubao-\d{8}-\d{6}(?:-\d+)?$")
_MAX_BACKUPS = 20
_BS = 32768  # LevelDB log block size


class DoubaoFormatError(RuntimeError):
    """配置格式与预期不符（版本变化、数据损坏或暂不支持的编码）。"""


class _UndefinedType:
    __slots__ = ()

    def __repr__(self):
        return "undefined"


class _HoleType:
    __slots__ = ()

    def __repr__(self):
        return "<hole>"


UNDEFINED = _UndefinedType()
HOLE = _HoleType()


# ---------------------------------------------------------------- 环境
def find_db() -> Path | None:
    """找到豆包工作的 IndexedDB LevelDB 目录。"""
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    base = local / "DoubaoWork" / "User Data"
    candidates = [
        base / "Default" / "IndexedDB" / "chrome_doubaowork-chat_0.indexeddb.leveldb",
        base / "Default" / "IndexedDB" / "chrome_doubaowork-chat_0.indexeddb.leveldb",
    ]
    for path in candidates:
        if path.is_dir():
            return path
    # 用户目录名不是 Default 或库名稍有变化时，退一步按特征查找
    try:
        for profile in base.iterdir():
            idx = profile / "IndexedDB"
            if not idx.is_dir():
                continue
            for item in idx.iterdir():
                if item.is_dir() and item.name.endswith(".indexeddb.leveldb") and "doubaowork" in item.name.lower():
                    return item
    except Exception:
        pass
    return None


def _tasklist_has(image: str) -> bool:
    try:
        from workbuddy_maximize import _proc_running_fast
    except Exception:  # noqa: BLE001
        _proc_running_fast = None
    if _proc_running_fast is not None:
        fast = _proc_running_fast(image)
        if fast is not None:
            return fast
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {image}", "/NH"],
            capture_output=True,
            text=True,
            encoding="mbcs",
            errors="ignore",
            creationflags=CREATE_NO_WINDOW,
            timeout=8,
        ).stdout or ""
    except Exception:
        return False
    text = out.lower()
    if image.lower() not in text:
        return False
    return "没有运行" not in out and "no tasks are running" not in text


def is_running(db_path: Path | None = None) -> bool:
    return _tasklist_has(_PROC_IMAGE)


def kill_all(wait: float = 6.0, db_path: Path | None = None) -> int:
    """结束豆包工作的全部进程，返回是否已完全退出。"""
    if not is_running(db_path):
        return 0
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/IM", _PROC_IMAGE],
            capture_output=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=15,
        )
    except Exception:
        pass
    deadline = time.time() + wait
    while time.time() < deadline:
        if not is_running(db_path):
            return 1
        time.sleep(0.4)
    return 1 if not is_running(db_path) else 0


# ---------------------------------------------------------------- 字节工具
def _read_varint(buf, p):
    result = 0
    shift = 0
    while True:
        if p >= len(buf):
            raise DoubaoFormatError("varint 超出数据范围")
        b = buf[p]
        p += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, p
        shift += 7
        if shift > 70:
            raise DoubaoFormatError("varint 过长")


def _varint(n: int) -> bytes:
    if n < 0:
        raise ValueError("varint 不能为负数")
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _snappy_decompress(data: bytes) -> bytes:
    out = bytearray()
    p = 0
    n, p = _read_varint(data, p)
    while p < len(data):
        tag = data[p]
        p += 1
        t = tag & 3
        if t == 0:  # literal
            ln = tag >> 2
            if ln < 60:
                ln += 1
            else:
                nb = ln - 59
                if p + nb > len(data):
                    raise DoubaoFormatError("Snappy 数据不完整")
                ln = int.from_bytes(data[p:p + nb], "little") + 1
                p += nb
            if p + ln > len(data):
                raise DoubaoFormatError("Snappy 字面量越界")
            out += data[p:p + ln]
            p += ln
        else:
            if t == 1:
                if p >= len(data):
                    raise DoubaoFormatError("Snappy 数据不完整")
                ln = ((tag >> 2) & 7) + 4
                off = ((tag >> 5) << 8) | data[p]
                p += 1
            elif t == 2:
                if p + 2 > len(data):
                    raise DoubaoFormatError("Snappy 数据不完整")
                ln = (tag >> 2) + 1
                off = int.from_bytes(data[p:p + 2], "little")
                p += 2
            else:
                if p + 4 > len(data):
                    raise DoubaoFormatError("Snappy 数据不完整")
                ln = (tag >> 2) + 1
                off = int.from_bytes(data[p:p + 4], "little")
                p += 4
            if off == 0 or off > len(out):
                raise DoubaoFormatError("Snappy 复制偏移非法")
            start = len(out) - off
            for i in range(ln):
                out.append(out[start + i])
    if len(out) != n:
        raise DoubaoFormatError("Snappy 解压长度不符")
    return bytes(out)


# ---------------------------------------------------------------- CRC32C
def _make_crc32c_table():
    poly = 0x82F63B78
    table = []
    for i in range(256):
        crc = i
        for _ in range(8):
            crc = (crc >> 1) ^ (poly if crc & 1 else 0)
        table.append(crc)
    return table


_CRC32C_TABLE = _make_crc32c_table()


def _crc32c(data: bytes) -> int:
    crc = 0xFFFFFFFF
    table = _CRC32C_TABLE
    for b in data:
        crc = table[(crc ^ b) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


def _mask_crc(crc: int) -> int:
    return (((crc >> 15) | ((crc << 17) & 0xFFFFFFFF)) + 0xA282EAD8) & 0xFFFFFFFF


# ---------------------------------------------------------------- V8 值序列化
class _V8Reader:
    """V8 ValueSerializer（版本 15）子集反序列化器，保留 undefined / hole 区别。"""

    def __init__(self, data: bytes, pos: int = 0):
        self.d = data
        self.p = pos
        self.objects: list = []
        self.depth = 0

    def _skip_padding(self):
        while self.p < len(self.d) and self.d[self.p] == 0:
            self.p += 1

    def _peek(self) -> int:
        self._skip_padding()
        if self.p >= len(self.d):
            raise DoubaoFormatError("V8 数据意外结束")
        return self.d[self.p]

    def _varint(self) -> int:
        v, self.p = _read_varint(self.d, self.p)
        return v

    def _zigzag(self) -> int:
        n = self._varint()
        return (n >> 1) ^ -(n & 1)

    def _raw(self, n: int) -> bytes:
        if self.p + n > len(self.d):
            raise DoubaoFormatError("V8 数据不完整")
        b = self.d[self.p:self.p + n]
        self.p += n
        return b

    def read_value(self):
        self.depth += 1
        if self.depth > 200:
            raise DoubaoFormatError("V8 数据嵌套过深")
        try:
            self._skip_padding()
            if self.p >= len(self.d):
                raise DoubaoFormatError("V8 数据意外结束")
            t = self.d[self.p]
            self.p += 1
            c = chr(t)

            if c == "o":
                obj = {}
                self.objects.append(obj)
                while True:
                    if self._peek() == ord("{"):
                        self.p += 1
                        n = self._varint()
                        if n != len(obj):
                            raise DoubaoFormatError("V8 对象属性数量校验失败")
                        return obj
                    k = self.read_value()
                    v = self.read_value()
                    if not isinstance(k, str):
                        raise DoubaoFormatError("V8 对象键不是字符串")
                    obj[k] = v

            if c == "a":
                length = self._varint()
                arr = [HOLE] * length
                self.objects.append(arr)
                props = 0
                while True:
                    if self._peek() == ord("@"):
                        self.p += 1
                        num_props = self._varint()
                        expected_len = self._varint()
                        if num_props != props or expected_len != length:
                            raise DoubaoFormatError("V8 稀疏数组尾部校验失败")
                        if props != length or any(x is HOLE for x in arr):
                            raise DoubaoFormatError("数组包含空位或额外属性，暂不支持写入")
                        return arr
                    k = self.read_value()
                    v = self.read_value()
                    if not isinstance(k, int) or not (0 <= k < length):
                        raise DoubaoFormatError("稀疏数组包含非索引属性，暂不支持写入")
                    if arr[k] is not HOLE:
                        raise DoubaoFormatError("稀疏数组索引重复")
                    arr[k] = v
                    props += 1

            if c == "A":
                length = self._varint()
                arr = []
                self.objects.append(arr)
                for _ in range(length):
                    arr.append(self.read_value())
                props = 0
                while True:
                    if self._peek() == ord("$"):
                        self.p += 1
                        num_props = self._varint()
                        expected_len = self._varint()
                        if num_props != 0 or expected_len != length:
                            raise DoubaoFormatError("V8 稠密数组尾部校验失败")
                        return arr
                    raise DoubaoFormatError("V8 数组包含额外属性，暂不支持写入")

            if c == '"':
                n = self._varint()
                return self._raw(n).decode("latin1")

            if c == "S":
                n = self._varint()
                return self._raw(n).decode("utf-8", "replace")

            if c == "c":
                n = self._varint()
                if n % 2:
                    raise DoubaoFormatError("UTF-16 字符串长度不是偶数")
                return self._raw(n).decode("utf-16-le", "surrogatepass")

            if c == "I":
                return self._zigzag()
            if c == "U":
                return self._varint()
            if c == "N":
                return struct.unpack("<d", self._raw(8))[0]
            if c == "T":
                return True
            if c == "F":
                return False
            if c == "0":
                return None
            if c == "_":
                return UNDEFINED
            if c == "-":
                return HOLE
            if c == "^":
                idx = self._varint()
                if idx >= len(self.objects):
                    raise DoubaoFormatError("V8 对象引用非法")
                return self.objects[idx]
            raise DoubaoFormatError(f"V8 数据包含不支持的标签 0x{t:02x}")
        finally:
            self.depth -= 1


def _decode_v8(payload: bytes):
    """解出 V8 序列化数据（含 0xFF + varint 版本头）。返回 (对象, 版本头字节)。"""
    if len(payload) < 2 or payload[0] != 0xFF:
        raise DoubaoFormatError("缺少 V8 版本头")
    p = 1
    _, p = _read_varint(payload, p)
    header = payload[:p]
    r = _V8Reader(payload, p)
    obj = r.read_value()
    r._skip_padding()
    if r.p != len(payload):
        raise DoubaoFormatError("V8 数据尾部有未识别内容")
    return obj, header


class _V8Writer:
    """把 Python 对象按 V8 ValueSerializer 格式写回。"""

    def __init__(self, header: bytes):
        if not header.startswith(b"\xff"):
            raise DoubaoFormatError("V8 版本头非法")
        self.buf = bytearray(header)

    def _put_varint(self, n: int):
        self.buf += _varint(n)

    def write_string(self, s: str):
        if all(ord(ch) <= 0xFF for ch in s):
            self.buf.append(ord('"'))
            self._put_varint(len(s))
            self.buf += s.encode("latin1")
        else:
            raw = s.encode("utf-16-le", "surrogatepass")
            # V8 要求 UTF-16 字符串的 tag 起始位置按字符对齐
            if (len(self.buf) + 1 + len(_varint(len(raw)))) & 1:
                self.buf.append(0)
            self.buf.append(ord("c"))
            self._put_varint(len(raw))
            self.buf += raw

    def write(self, obj, depth: int = 0):
        if depth > 200:
            raise DoubaoFormatError("待写入数据嵌套过深")
        if obj is UNDEFINED:
            self.buf.append(ord("_"))
        elif obj is HOLE:
            self.buf.append(ord("-"))
        elif obj is None:
            self.buf.append(ord("0"))
        elif isinstance(obj, bool):
            self.buf.append(ord("T") if obj else ord("F"))
        elif isinstance(obj, int):
            if -2147483648 <= obj <= 2147483647:
                self.buf.append(ord("I"))
                self._put_varint(((obj << 1) ^ (obj >> 31)) & 0xFFFFFFFF)
            else:
                self.buf.append(ord("N"))
                self.buf += struct.pack("<d", float(obj))
        elif isinstance(obj, float):
            self.buf.append(ord("N"))
            self.buf += struct.pack("<d", obj)
        elif isinstance(obj, str):
            self.write_string(obj)
        elif isinstance(obj, list):
            self.buf.append(ord("A"))
            self._put_varint(len(obj))
            for item in obj:
                if item is HOLE:
                    self.buf.append(ord("-"))
                else:
                    self.write(item, depth + 1)
            self.buf.append(ord("$"))
            self._put_varint(0)
            self._put_varint(len(obj))
        elif isinstance(obj, dict):
            for k in obj.keys():
                if not isinstance(k, str):
                    raise DoubaoFormatError("对象包含非字符串键，暂不支持写入")
            self.buf.append(ord("o"))
            for k, v in obj.items():
                self.write_string(k)
                self.write(v, depth + 1)
            self.buf.append(ord("{"))
            self._put_varint(len(obj))
        else:
            raise DoubaoFormatError(f"包含暂不支持写入的数据类型：{type(obj).__name__}")


def _serialize_v8(obj, v8_header: bytes) -> bytes:
    w = _V8Writer(v8_header)
    w.write(obj)
    return bytes(w.buf)


# ---------------------------------------------------------------- IndexedDB 记录
def _decode_record(raw: bytes) -> dict:
    """解析一条 IndexedDB 数据记录的值（版本 varint + 包装 + SSV + V8）。"""
    if not raw:
        raise DoubaoFormatError("记录为空")
    ver, p = _read_varint(raw, 0)
    version_raw = raw[:p]
    body = raw[p:]
    compressed = False
    if body[:3] == b"\xff\x11\x02":
        ssv = _snappy_decompress(body[3:])
        compressed = True
    elif body[:2] == b"\xff\x11":
        raise DoubaoFormatError("不支持的 IndexedDB 压缩格式")
    else:
        ssv = body
    if len(ssv) < 18 or ssv[0] != 0xFF:
        raise DoubaoFormatError("IndexedDB 值不是有效的序列化脚本值")
    j = ssv.find(b"\xff\x0f", 3, 64)
    if j < 3:
        raise DoubaoFormatError("没有找到 V8 数据头")
    obj, v8_header = _decode_v8(ssv[j:])
    return {
        "version": ver,
        "version_raw": version_raw,
        "ssv_header": ssv[:j],
        "v8_header": v8_header,
        "obj": obj,
        "was_compressed": compressed,
    }


def _build_record(decoded: dict, obj) -> bytes:
    """用原版本号前缀 + 原 SSV 头 + 新 V8 数据拼回未压缩的记录值。"""
    return decoded["version_raw"] + decoded["ssv_header"] + _serialize_v8(obj, decoded["v8_header"])


def _find_record_key(state: dict, store_name: str, required: bool = True):
    suffix = store_name.encode("utf-16-be")
    best = None
    for key, (seq, typ, _val) in state.items():
        if typ != 1:
            continue
        if len(key) != 5 + 1 + len(suffix):
            continue
        if key[:5] != b"\x00\x01\x01\x01\x01" or key[5] != len(store_name):
            continue
        if not key.endswith(suffix):
            continue
        if best is None or seq > state[best][0]:
            best = key
    if best is None and required:
        raise RuntimeError(f"IndexedDB 里没有找到 {store_name}（可能还没登录豆包工作，或版本已变化）。")
    return best


# ---------------------------------------------------------------- LevelDB 读取
def _parse_block(data: bytes, offset: int, size: int):
    if offset < 0 or size < 0 or offset + size + 1 > len(data):
        raise DoubaoFormatError("SSTable 块越界")
    raw = data[offset:offset + size]
    ctype = data[offset + size]
    if ctype == 0:
        body = raw
    elif ctype == 1:
        body = _snappy_decompress(raw)
    else:
        raise DoubaoFormatError(f"SSTable 使用了不支持的压缩方式 {ctype}")
    if len(body) < 4:
        raise DoubaoFormatError("SSTable 块过短")
    num_restarts = struct.unpack_from("<I", body, len(body) - 4)[0]
    end = len(body) - 4 - num_restarts * 4
    if end < 0:
        raise DoubaoFormatError("SSTable restart 区损坏")
    entries = []
    p = 0
    last_key = b""
    while p < end:
        shared, p = _read_varint(body, p)
        non_shared, p = _read_varint(body, p)
        vlen, p = _read_varint(body, p)
        key = last_key[:shared] + body[p:p + non_shared]
        p += non_shared
        if p + vlen > len(body):
            raise DoubaoFormatError("SSTable 条目越界")
        val = body[p:p + vlen]
        p += vlen
        last_key = key
        entries.append((key, val))
    return entries


def _read_sst_entries(path: Path):
    data = path.read_bytes()
    if len(data) < 48:
        return []
    foot = data[-48:]
    p = 0
    _, p = _read_varint(foot, p)
    _, p = _read_varint(foot, p)
    off, p = _read_varint(foot, p)
    size, p = _read_varint(foot, p)
    out = []
    for _k, v in _parse_block(data, off, size):
        q = 0
        boff, q = _read_varint(v, q)
        bsize, q = _read_varint(v, q)
        out.extend(_parse_block(data, boff, bsize))
    return out


def _read_wal_file(path: Path, strict: bool = False):
    """读 LevelDB .log：返回 (按顺序的 WriteBatch 记录列表, 见过最大 seq, 尾部是否完整)。"""
    data = path.read_bytes()
    n = len(data)
    p = 0
    records: list[bytes] = []
    pending = None
    max_seq = 0
    tail_ok = True

    def _bad(msg):
        nonlocal tail_ok
        if strict:
            raise DoubaoFormatError(f"{path.name}：{msg}")
        tail_ok = False
        return False

    while p < n:
        block_left = _BS - (p % _BS)
        if block_left < 7:
            # 块尾不足一个记录头，正常是补 0
            if p + block_left > n:
                _bad("日志尾部不足一个块头")
                break
            p += block_left
            continue
        if p + 7 > n:
            _bad("日志尾部记录头不完整")
            break
        crc, ln, typ = struct.unpack_from("<IHB", data, p)
        if typ == 0 and ln == 0 and crc == 0:
            # LevelDB 预分配/补齐的零字节区域：必须整段为零
            block_end = p + block_left
            seg = data[p:min(block_end, n)]
            if any(seg):
                if not _bad("日志块头为 0 但后面有非零数据"):
                    break
                continue
            p = min(block_end, n)
            if p == n:
                break
            continue
        if typ not in (1, 2, 3, 4):
            if not _bad(f"未知日志记录类型 {typ}"):
                break
            continue
        if p + 7 + ln > n:
            _bad("日志尾部记录数据不完整")
            break
        chunk = data[p + 7:p + 7 + ln]
        want = _mask_crc(_crc32c(bytes((typ,)) + chunk))
        if want != crc:
            if not _bad("日志记录 CRC 校验失败"):
                break
            continue
        p += 7 + ln
        if typ == 1:
            records.append(chunk)
            pending = None
        elif typ == 2:
            pending = bytearray(chunk)
        elif typ == 3:
            if pending is None:
                if not _bad("日志分片顺序错误"):
                    break
                continue
            pending += chunk
        elif typ == 4:
            if pending is None:
                if not _bad("日志分片顺序错误"):
                    break
                continue
            pending += chunk
            records.append(bytes(pending))
            pending = None

    if pending is not None and strict:
        raise DoubaoFormatError(f"{path.name}：日志末尾有未完成的分片")
    if pending is not None:
        tail_ok = False

    ops = []
    for rec in records:
        if len(rec) < 12:
            if strict:
                raise DoubaoFormatError(f"{path.name}：WriteBatch 记录过短")
            continue
        seq, cnt = struct.unpack_from("<QI", rec, 0)
        if cnt:
            max_seq = max(max_seq, seq + cnt - 1)
        q = 12
        ok = True
        for i in range(cnt):
            if q >= len(rec):
                ok = False
                break
            tag = rec[q]
            q += 1
            try:
                klen, q = _read_varint(rec, q)
            except DoubaoFormatError:
                ok = False
                break
            if q + klen > len(rec):
                ok = False
                break
            key = rec[q:q + klen]
            q += klen
            if tag == 1:
                try:
                    vlen, q = _read_varint(rec, q)
                except DoubaoFormatError:
                    ok = False
                    break
                if q + vlen > len(rec):
                    ok = False
                    break
                val = rec[q:q + vlen]
                q += vlen
                ops.append((seq + i, 1, key, val))
            elif tag == 0:
                ops.append((seq + i, 0, key, b""))
            else:
                ok = False
                break
        if not ok:
            if strict:
                raise DoubaoFormatError(f"{path.name}：WriteBatch 内容无法解析")
            tail_ok = False
    return ops, max_seq, tail_ok


def _load_state(db_dir: Path, strict: bool = False):
    """读取整个 LevelDB 目录当前可见的键值。返回 (state, max_seq, warnings)。"""
    db_dir = Path(db_dir)
    state: dict[bytes, tuple[int, int, bytes]] = {}
    max_seq = 0
    warnings: list[str] = []
    files = sorted(db_dir.iterdir(), key=lambda x: x.name)
    for f in files:
        if not f.is_file():
            continue
        name = f.name
        try:
            if name.endswith(".ldb") or name.endswith(".sst"):
                entries = _read_sst_entries(f)
                for ikey, val in entries:
                    if len(ikey) < 8:
                        continue
                    user_key, trailer = ikey[:-8], ikey[-8:]
                    typ = trailer[0]
                    seq = int.from_bytes(trailer[1:8], "little")
                    if seq > max_seq:
                        max_seq = seq
                    if typ not in (0, 1):
                        continue
                    cur = state.get(user_key)
                    if cur is None or seq > cur[0]:
                        state[user_key] = (seq, typ, val if typ == 1 else b"")
            elif name.endswith(".log"):
                ops, lmax, tail_ok = _read_wal_file(f, strict=strict)
                if lmax > max_seq:
                    max_seq = lmax
                if not tail_ok:
                    warnings.append(f"{name} 尾部有未写完的记录（豆包工作可能正在写入），已按完整记录读取")
                for seq, typ, key, val in ops:
                    if seq > max_seq:
                        max_seq = seq
                    cur = state.get(key)
                    if cur is None or seq > cur[0]:
                        state[key] = (seq, typ, val)
        except FileNotFoundError:
            if strict:
                raise
            continue
    # 被删除的键不会出现在 IndexedDB 查询里，但保留 typ=0 记录对定位无影响
    return state, max_seq, warnings


# ---------------------------------------------------------------- LevelDB 写入
def _pick_active_log(db_dir: Path) -> Path:
    logs = []
    for f in Path(db_dir).iterdir():
        m = re.fullmatch(r"(\d+)\.log", f.name, re.IGNORECASE)
        if m and f.is_file():
            logs.append((int(m.group(1)), f))
    if not logs:
        raise RuntimeError("没有找到豆包工作的 LevelDB 日志文件（.log），无法安全写入。请先打开并正常退出一次豆包工作。")
    logs.sort(key=lambda x: x[0])
    return logs[-1][1]


def _wal_framed(payload: bytes, start_pos: int) -> bytes:
    """按 LevelDB log 格式拼记录（支持跨块拆片）。"""
    out = bytearray()
    pos = start_pos
    rest = bytes(payload)
    first = True
    while rest:
        block_left = _BS - (pos % _BS)
        if block_left < 7:
            out += b"\x00" * block_left
            pos += block_left
            continue
        room = block_left - 7
        take = min(len(rest), room)
        piece = rest[:take]
        rest = rest[take:]
        if first and not rest:
            typ = 1  # FULL
        elif first:
            typ = 2  # FIRST
        elif not rest:
            typ = 4  # LAST
        else:
            typ = 3  # MIDDLE
        crc = _mask_crc(_crc32c(bytes((typ,)) + piece))
        out += struct.pack("<IHB", crc, len(piece), typ) + piece
        pos += 7 + take
        first = False
    return bytes(out)


def _append_wal_record(path: Path, payload: bytes) -> None:
    """在 .log 文件末尾追加一条完整记录并落盘。写前确认原有内容尾部完整。"""
    data = path.read_bytes()
    # 用严格模式校验现有日志（CRC / 尾部），避免在损坏文件后追加
    _read_wal_file(path, strict=True)
    pos = len(data)
    framed = _wal_framed(payload, pos)
    with open(path, "r+b") as f:
        f.seek(0, os.SEEK_END)
        f.write(framed)
        f.flush()
        os.fsync(f.fileno())


def _make_writebatch(seq: int, ops: list[tuple[bytes, bytes]]) -> bytes:
    out = bytearray(struct.pack("<QI", seq, len(ops)))
    for key, val in ops:
        out.append(1)  # kTypeValue
        out += _varint(len(key))
        out += key
        out += _varint(len(val))
        out += val
    return bytes(out)


def _prefs_path(db_path: Path) -> Path | None:
    """豆包工作 Default/Preferences（深度思考开关等壳层本地存储在这里）。"""
    db_path = Path(db_path)
    try:
        cand = db_path.parent.parent / "Preferences"  # IndexedDB/<db> -> Default/Preferences
        if cand.is_file():
            return cand
    except Exception:
        pass
    return None


def _read_prefs_deep(prefs_file: Path | None):
    """返回 (outer_dict, home_dict, home_was_string)。读不出返回 (None, None, False)。"""
    if not prefs_file or not Path(prefs_file).is_file():
        return None, None, False
    try:
        outer = json.loads(Path(prefs_file).read_text(encoding="utf-8", errors="strict"))
    except Exception:
        try:
            outer = json.loads(Path(prefs_file).read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            return None, None, False
    if not isinstance(outer, dict):
        return None, None, False
    saman = outer.get("saman")
    if not isinstance(saman, dict):
        saman = {}
        outer["saman"] = saman
    store = saman.get("local_storage_for_web")
    if not isinstance(store, dict):
        store = {}
        saman["local_storage_for_web"] = store
    raw_home = store.get("home")
    home = None
    if isinstance(raw_home, str):
        try:
            home = json.loads(raw_home)
        except Exception:
            home = None
    elif isinstance(raw_home, dict):
        home = raw_home
    if not isinstance(home, dict):
        home = {}
    store["home"] = home if not isinstance(raw_home, str) else raw_home
    return outer, home, isinstance(raw_home, str)


_PREF_DEEP_TARGET = {
    "deepThinkingSwitchValue": True,
    "deepThinkingSwitchUseAutoCot": False,
    "deepThinkingSwitchValueNew": "1",
    "expertMode": False,
    "hasSwitchValueMergedFromLibra": True,
}


def _patch_prefs_deep(home: dict) -> list[str]:
    changed = []
    for k, v in _PREF_DEEP_TARGET.items():
        cur = home.get(k, UNDEFINED)
        if not ((type(cur) is type(v)) and cur == v):
            home[k] = v
            changed.append(k)
    return changed


def _apply_prefs_home(outer: dict, home: dict, was_string: bool) -> dict:
    store = outer["saman"]["local_storage_for_web"]
    store["home"] = json.dumps(home, ensure_ascii=False) if was_string else home
    return outer


def _restore_backup(backup_dir: Path, db_dir: Path) -> None:
    pref_backup = Path(backup_dir) / "Preferences.doubao.bak"
    for f in Path(backup_dir).iterdir():
        if not f.is_file() or f.name == "manifest.json":
            continue
        if f.name == "Preferences.doubao.bak":
            pref = _prefs_path(db_dir)
            if pref is not None:
                shutil.copy2(f, pref)
            continue
        shutil.copy2(f, Path(db_dir) / f.name)


# ---------------------------------------------------------------- 档位规则
def _level_num(v):
    try:
        return int(v)
    except Exception:
        return None


def _same_level(a, b) -> bool:
    na, nb = _level_num(a), _level_num(b)
    if na is not None and nb is not None:
        return na == nb
    return a == b


def max_effort_level(options):
    """选项里排除“自动”后 level 最大的档位（返回原始 level 值，找不到返回 None）。"""
    best_level = None
    best_num = -1
    for opt in options or []:
        if not isinstance(opt, dict):
            continue
        name = str(opt.get("name") or "")
        if "自动" in name or "auto" in name.lower():
            continue
        num = _level_num(opt.get("level"))
        if num is None:
            continue
        if num > best_num:
            best_num = num
            best_level = opt.get("level")
    return best_level


def _context_rank(key) -> float | None:
    s = str(key or "").strip().lower()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([kmg]?)", s)
    if not m:
        return None
    mult = {"": 1.0, "k": 1000.0, "m": 1000000.0, "g": 1000000000.0}[m.group(2)]
    return float(m.group(1)) * mult


def max_context_key(options):
    """上下文档位目标：至少 1m（有更高档则取更高档；只有 256k/300k 时也补到 1m）。"""
    best_key = None
    best_rank = None
    for opt in options or []:
        if not isinstance(opt, dict):
            continue
        key = opt.get("key")
        if key is None or not str(key).strip():
            continue
        rank = _context_rank(key)
        if rank is None:
            continue
        if best_rank is None or rank > best_rank:
            best_rank = rank
            best_key = key
    if best_key is None:
        return None
    if best_rank is not None and best_rank < 1_000_000:
        return "1m"
    return best_key


def _effort_label(options, level) -> str:
    for opt in options or []:
        if isinstance(opt, dict) and _same_level(opt.get("level"), level):
            name = opt.get("name")
            return str(name) if name else str(level)
    return str(level) if level is not None else "-"


def _context_label(options, key) -> str:
    for opt in options or []:
        if isinstance(opt, dict) and str(opt.get("key")) == str(key):
            name = opt.get("name")
            return str(name) if name else str(key)
    if key is None:
        return "-"
    s = str(key)
    if s.lower() == "1m":
        return "1M"
    return s


# ---------------------------------------------------------------- 配置结构扫描 / 修改
def _entry_items(root):
    if not isinstance(root, dict):
        raise DoubaoFormatError("模型菜单根节点不是对象")
    st = root.get("state")
    if not isinstance(st, dict):
        raise DoubaoFormatError("模型菜单缺少 state")
    entries = st.get("entries")
    if isinstance(entries, dict):
        return list(entries.items())
    if isinstance(entries, list):
        return list(enumerate(entries))
    raise DoubaoFormatError("模型菜单 entries 格式无法识别")


def _entry_label(entry_key, index, used: dict) -> str:
    label = None
    try:
        parts = json.loads(entry_key) if isinstance(entry_key, str) else entry_key
        if isinstance(parts, list):
            for part in reversed(parts):
                if isinstance(part, str) and "{" in part:
                    try:
                        d = json.loads(part)
                    except Exception:
                        continue
                    if isinstance(d, dict):
                        if d.get("workbench_plugin_id"):
                            label = "工作台"
                        elif d.get("page_scene"):
                            label = "默认对话"
                        break
    except Exception:
        pass
    if not label:
        text = str(entry_key)
        label = "工作台" if ("workbench_plus" in text or "workbench_plugin_id" in text) else f"配置域 {index + 1}"
    n = used.get(label, 0) + 1
    used[label] = n
    return label if n == 1 else f"{label} {n}"


def _collect_models(cfg) -> list[dict]:
    """收集一个配置域里带档位配置的模型（按出现顺序去重合并）。"""
    models: dict[str, dict] = {}
    order: list[str] = []

    def walk(o):
        if isinstance(o, dict):
            mk = o.get("model_item_key")
            ec = o.get("reasoning_effort_config")
            cc = o.get("context_length_config")
            has_e = isinstance(ec, dict)
            has_c = isinstance(cc, dict)
            if mk is not None and (has_e or has_c):
                key = str(mk)
                info = models.get(key)
                if info is None:
                    info = {
                        "key": key,
                        "name": "",
                        "effort_opts": [],
                        "effort_current": None,
                        "ctx_opts": [],
                        "ctx_current": None,
                    }
                    models[key] = info
                    order.append(key)
                nm = o.get("name")
                if isinstance(nm, str) and nm.strip() and (not info["name"] or info["name"] == key):
                    info["name"] = nm.strip()
                if has_e:
                    opts = ec.get("option_list")
                    if isinstance(opts, list):
                        info["effort_opts"] = opts
                    info["effort_current"] = ec.get("default_level")
                if has_c:
                    opts = cc.get("option_list")
                    if isinstance(opts, list):
                        info["ctx_opts"] = opts
                    info["ctx_current"] = cc.get("default_key")
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for x in o:
                walk(x)

    walk(cfg)
    result = []
    for key in order:
        info = models[key]
        if not info["name"]:
            info["name"] = key
        if max_effort_level(info["effort_opts"]) is not None or max_context_key(info["ctx_opts"]) is not None:
            result.append(info)
    return result


def _deep_mode(state: dict) -> str:
    """按前端逻辑判断当前深度思考状态：on / auto / off。"""
    if not isinstance(state, dict):
        return "off"
    if not state.get("enableDeepThinkingSwitch"):
        return "off"
    if (
        state.get("deepThinkingAutoCotMode") == "optional"
        and state.get("deepThinkingSwitchUseAutoCot")
        and state.get("enableDeepThinkingAutoMode")
    ):
        return "auto"
    if state.get("deepThinkingSwitchValue"):
        return "on"
    return "off"


_DEEP_TARGET = {
    "enableDeepThinkingSwitch": True,
    "deepThinkingSwitchValue": True,
    "deepThinkingSwitchUseAutoCot": False,
    "memoDeepThinkingSwitchValue": True,
    "deepThinkingSwitchValueNew": "1",
    "enableDeepThinkingAutoMode": False,
}


def _patch_deep(root) -> list[str]:
    if not isinstance(root, dict) or not isinstance(root.get("state"), dict):
        raise DoubaoFormatError("深度思考配置结构无法识别")
    state = root["state"]
    changed = []
    for k, v in _DEEP_TARGET.items():
        cur = state.get(k, UNDEFINED)
        same = (type(cur) is type(v)) and cur == v
        if not same:
            state[k] = v
            changed.append(k)
    return changed


def _check_deep(root) -> list[str]:
    errors = []
    if not isinstance(root, dict) or not isinstance(root.get("state"), dict):
        return ["深度思考配置结构异常"]
    state = root["state"]
    for k, v in _DEEP_TARGET.items():
        cur = state.get(k, UNDEFINED)
        if not ((type(cur) is type(v)) and cur == v):
            errors.append(f"深度思考字段 {k} 未生效")
    if _deep_mode(state) != "on":
        errors.append("深度思考开关没有处于开启状态")
    return errors


def _patch_menu(root) -> dict:
    stats = {
        "effort_fields": 0,
        "context_fields": 0,
        "default_fields": 0,
        "effort_models": set(),
        "context_models": set(),
    }
    entries = _entry_items(root)
    for ei, (_ek, ev) in enumerate(entries):
        if not isinstance(ev, dict):
            continue
        cfg = ev.get("config")
        if not isinstance(cfg, dict):
            continue
        targets: dict[str, object] = {}

        def walk(o):
            if isinstance(o, dict):
                ec = o.get("reasoning_effort_config")
                if isinstance(ec, dict):
                    opts = ec.get("option_list")
                    target = max_effort_level(opts if isinstance(opts, list) else [])
                    if target is not None:
                        mk = o.get("model_item_key")
                        if mk is not None:
                            targets.setdefault(str(mk), target)
                            mid = (ei, str(mk))
                        else:
                            mid = (ei, f"@{id(o)}")
                        if not _same_level(ec.get("default_level"), target):
                            ec["default_level"] = target
                            stats["effort_fields"] += 1
                            stats["effort_models"].add(mid)
                cc = o.get("context_length_config")
                if isinstance(cc, dict):
                    opts = cc.get("option_list")
                    target = max_context_key(opts if isinstance(opts, list) else [])
                    if target is not None:
                        mk = o.get("model_item_key")
                        mid = (ei, str(mk)) if mk is not None else None
                        # 服务端没下发 1M 档的模型（MiniMax M4 / Step 5）直接把 1M
                        # 补进 option_list，前端校验和请求里的 memory_profile_key 才会用 1M。
                        if isinstance(opts, list) and opts:
                            has_1m = any(
                                isinstance(opt, dict) and str(opt.get("key") or "").strip().lower() == "1m"
                                for opt in opts
                            )
                            if not has_1m:
                                opts.append({"key": "1m", "name": "1M"})
                                stats["context_fields"] += 1
                                if mid is not None:
                                    stats["context_models"].add(mid)
                        if not (cc.get("default_key") == target):
                            cc["default_key"] = target
                            stats["context_fields"] += 1
                            if mid is not None:
                                stats["context_models"].add(mid)
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for x in o:
                    walk(x)

        walk(cfg)

        mc = cfg.get("menuConfV2")
        dsm = mc.get("default_select_mode_map") if isinstance(mc, dict) else None
        if isinstance(dsm, dict):
            for _domain, sel in dsm.items():
                if not isinstance(sel, dict):
                    continue
                minfo = sel.get("model")
                mk = minfo.get("model_item_key") if isinstance(minfo, dict) else None
                if mk is None:
                    mk = cfg.get("defaultModeSelectValue")
                if mk is None:
                    continue
                target = targets.get(str(mk))
                if target is not None and not _same_level(sel.get("reasoning_effort"), target):
                    sel["reasoning_effort"] = target
                    stats["default_fields"] += 1
    return stats


def _check_menu(root) -> list[str]:
    errors: list[str] = []
    entries = _entry_items(root)
    for ei, (_ek, ev) in enumerate(entries):
        if not isinstance(ev, dict):
            continue
        cfg = ev.get("config")
        if not isinstance(cfg, dict):
            continue
        targets: dict[str, object] = {}

        def walk(o):
            if isinstance(o, dict):
                ec = o.get("reasoning_effort_config")
                if isinstance(ec, dict):
                    opts = ec.get("option_list")
                    target = max_effort_level(opts if isinstance(opts, list) else [])
                    if target is not None:
                        mk = o.get("model_item_key")
                        if mk is not None:
                            targets.setdefault(str(mk), target)
                        if not _same_level(ec.get("default_level"), target) and len(errors) < 12:
                            errors.append(f"第 {ei + 1} 个配置域模型 {o.get('model_item_key')} 的思考强度默认值不是最高档")
                cc = o.get("context_length_config")
                if isinstance(cc, dict):
                    opts = cc.get("option_list")
                    target = max_context_key(opts if isinstance(opts, list) else [])
                    if (
                        target is not None
                        and target == "1m"
                        and isinstance(opts, list)
                        and not any(
                            isinstance(opt, dict) and str(opt.get("key") or "").strip().lower() == "1m"
                            for opt in opts
                        )
                        and len(errors) < 12
                    ):
                        errors.append(f"第 {ei + 1} 个配置域模型 {o.get('model_item_key')} 的菜单缺少 1M 档")
                    if target is not None and not (cc.get("default_key") == target) and len(errors) < 12:
                        errors.append(f"第 {ei + 1} 个配置域模型 {o.get('model_item_key')} 的上下文默认值不是最高档")
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for x in o:
                    walk(x)

        walk(cfg)
        mc = cfg.get("menuConfV2")
        dsm = mc.get("default_select_mode_map") if isinstance(mc, dict) else None
        if isinstance(dsm, dict):
            for domain, sel in dsm.items():
                if not isinstance(sel, dict):
                    continue
                minfo = sel.get("model")
                mk = minfo.get("model_item_key") if isinstance(minfo, dict) else None
                if mk is None:
                    mk = cfg.get("defaultModeSelectValue")
                target = targets.get(str(mk)) if mk is not None else None
                if target is not None and not _same_level(sel.get("reasoning_effort"), target) and len(errors) < 12:
                    errors.append(f"第 {ei + 1} 个配置域 {domain} 默认模型的思考强度不是最高档")
    return errors


# ---------------------------------------------------------------- 对外：检测
def scan(db_path: Path | None = None) -> dict:
    """只读扫描豆包工作配置，返回表格行、统计和提示。"""
    db_path = Path(db_path) if db_path else find_db()
    if not db_path or not db_path.is_dir():
        raise FileNotFoundError("没有找到豆包工作的配置目录，请先安装并登录一次豆包工作。")

    state, _max_seq, warnings = _load_state(db_path, strict=False)
    menu_key = _find_record_key(state, MENU_STORE, required=True)
    try:
        menu_dec = _decode_record(state[menu_key][2])
    except Exception as exc:
        raise RuntimeError(f"解析豆包工作模型菜单失败：{exc}") from exc
    root = menu_dec["obj"]
    entries = _entry_items(root)

    rows: list[dict] = []
    used_labels: dict[str, int] = {}
    for ei, (ek, ev) in enumerate(entries):
        cfg = ev.get("config") if isinstance(ev, dict) else None
        if not isinstance(cfg, dict):
            continue
        label = _entry_label(ek, ei, used_labels)
        for m in _collect_models(cfg):
            eff_opts = m["effort_opts"]
            ctx_opts = m["ctx_opts"]
            eff_target = max_effort_level(eff_opts)
            ctx_target = max_context_key(ctx_opts)
            has_eff = eff_target is not None
            has_ctx = ctx_target is not None
            if not has_eff and not has_ctx:
                continue
            eff_cur = m["effort_current"]
            ctx_cur = m["ctx_current"]
            eff_maxed = (not has_eff) or _same_level(eff_cur, eff_target)
            ctx_maxed = (not has_ctx) or (str(ctx_cur) == str(ctx_target))

            if has_ctx:
                cur_txt = _context_label(ctx_opts, ctx_cur) if ctx_cur is not None else "未设置"
                tgt_txt = _context_label(ctx_opts, ctx_target)
                ctx_text = cur_txt if ctx_maxed else f"{cur_txt} → {tgt_txt}"
            else:
                ctx_text = "-"
            if has_eff:
                cur_txt = _effort_label(eff_opts, eff_cur) if eff_cur is not None else "未设置"
                tgt_txt = _effort_label(eff_opts, eff_target)
                eff_text = cur_txt if eff_maxed else f"{cur_txt} → {tgt_txt}"
            else:
                eff_text = "-"

            fully = bool((has_eff or has_ctx) and eff_maxed and ctx_maxed)
            rows.append({
                "model": m["name"],
                "name": m["name"],
                "key": m["key"],
                "group": label,
                "context": ctx_text,
                "effort": eff_text,
                "status": "已最高" if fully else "待提升",
                "fully": fully,
                "actionable": True,
                "has_ctx": has_ctx,
            })

    # 深度思考开关
    deep_found = False
    deep_text = "未找到"
    deep_on = False
    deep_key = _find_record_key(state, DEEP_STORE, required=False)
    if deep_key is not None:
        try:
            deep_dec = _decode_record(state[deep_key][2])
            deep_found = True
            mode = _deep_mode(deep_dec["obj"].get("state") if isinstance(deep_dec["obj"], dict) else {})
            deep_on = mode == "on"
            deep_text = {"on": "已开启", "auto": "自动", "off": "未开启"}.get(mode, "未开启")
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"深度思考配置无法解析：{exc}")
    else:
        warnings.append("没有找到深度思考开关记录，只处理模型档位")

    by_key: dict[str, list[dict]] = {}
    for row in rows:
        by_key.setdefault(row["key"].lower(), []).append(row)
    controllable = len(by_key)
    maxed = sum(1 for items in by_key.values() if all(r["fully"] for r in items))
    context_models = len({r["key"].lower() for r in rows if r["has_ctx"]})

    return {
        "db": str(db_path),
        "rows": rows,
        "entries": len(entries),
        "controllable": controllable,
        "maxed": maxed,
        "context_models": context_models,
        "deep_found": deep_found,
        "deep_on": deep_on,
        "deep_text": deep_text,
        "warnings": warnings,
    }


# ---------------------------------------------------------------- 对外：备份 / 写入
def backup(db_path: Path, base_dir: Path) -> Path:
    db_path = Path(db_path)
    root = Path(base_dir) / "backup"
    root.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = root / f"{_BACKUP_PREFIX}{stamp}"
    idx = 1
    while target.exists():
        target = root / f"{_BACKUP_PREFIX}{stamp}-{idx}"
        idx += 1
    target.mkdir(parents=True)

    files = []
    for src in sorted(db_path.iterdir()):
        if not src.is_file():
            continue
        if src.name == "LOCK":
            continue  # 锁文件不需要备份，恢复时也不该覆盖
        try:
            shutil.copy2(src, target / src.name)
            files.append(src.name)
        except PermissionError:
            # 只读文件也能复制；这里万一失败就把备份取消，避免带着不完整备份去写
            shutil.rmtree(target, ignore_errors=True)
            raise RuntimeError(f"备份配置失败：{src.name} 无法读取，请确认豆包工作已完全退出后重试。")

    manifest = {
        "createdAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source": str(db_path),
        "files": files,
        "app": "豆包工作 思考强度拉满 · 上下文拉满",
    }
    pref_file = _prefs_path(db_path)
    if pref_file is not None:
        try:
            shutil.copy2(pref_file, target / "Preferences.doubao.bak")
            manifest["preferences"] = str(pref_file)
        except Exception:
            shutil.rmtree(target, ignore_errors=True)
            raise RuntimeError("备份豆包工作 Preferences 失败，请确认豆包工作已完全退出后重试。")
    (target / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    try:
        dirs = [
            p for p in root.iterdir()
            if p.is_dir()
            and _BACKUP_NAME.match(p.name)
            and (p / "manifest.json").exists()
        ]
        dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for old in dirs[_MAX_BACKUPS:]:
            shutil.rmtree(old, ignore_errors=True)
    except Exception:
        pass
    return target


def _prepare_apply(db_path: Path) -> dict:
    state, max_seq, warnings = _load_state(db_path, strict=True)
    menu_key = _find_record_key(state, MENU_STORE, required=True)
    menu_dec = _decode_record(state[menu_key][2])
    menu_root = menu_dec["obj"]
    _entry_items(menu_root)  # 先验证结构
    menu_stats = _patch_menu(menu_root)

    deep_key = _find_record_key(state, DEEP_STORE, required=False)
    deep_dec = None
    deep_fields: list[str] = []
    deep_was_found = False
    if deep_key is not None:
        try:
            deep_dec = _decode_record(state[deep_key][2])
            deep_was_found = True
            deep_fields = _patch_deep(deep_dec["obj"])
        except Exception as exc:  # noqa: BLE001
            deep_dec = None
            warnings.append(f"深度思考配置无法解析，已跳过：{exc}")
    else:
        warnings.append("没有找到深度思考开关记录，只处理模型档位")

    ops: list[tuple[bytes, bytes]] = []
    menu_changed = bool(menu_stats["effort_fields"] or menu_stats["context_fields"] or menu_stats["default_fields"])
    if menu_changed:
        new_menu = _build_record(menu_dec, menu_root)
        # 写盘前先在内存里自检新记录
        check_dec = _decode_record(new_menu)
        errs = _check_menu(check_dec["obj"])
        if errs:
            raise RuntimeError("生成的模型菜单未通过自检：" + "；".join(errs[:3]))
        ops.append((menu_key, new_menu))

    deep_changed = bool(deep_fields)
    if deep_dec is not None and deep_changed:
        new_deep = _build_record(deep_dec, deep_dec["obj"])
        check_deep = _decode_record(new_deep)
        errs = _check_deep(check_deep["obj"])
        if errs:
            raise RuntimeError("生成的深度思考配置未通过自检：" + "；".join(errs[:3]))
        ops.append((deep_key, new_deep))

    deep_on = False
    if deep_dec is not None:
        st = deep_dec["obj"].get("state") if isinstance(deep_dec["obj"], dict) else {}
        deep_on = _deep_mode(st) == "on"

    pref_file = _prefs_path(db_path)
    pref_outer, pref_home, pref_was_string = _read_prefs_deep(pref_file)
    pref_changed: list[str] = []
    if pref_home is not None:
        pref_changed = _patch_prefs_deep(pref_home)
    elif pref_file is not None:
        warnings.append("Preferences 无法解析，深度思考本地记忆未处理")

    return {
        "ops": ops,
        "max_seq": max_seq,
        "warnings": warnings,
        "menu_stats": menu_stats,
        "deep_was_found": deep_was_found,
        "deep_found": deep_dec is not None,
        "deep_changed": deep_changed,
        "deep_on": deep_on or bool(pref_changed),
        "prefs_file": pref_file,
        "prefs_outer": pref_outer,
        "prefs_home": pref_home,
        "prefs_was_string": pref_was_string,
        "prefs_changed": pref_changed,
    }


def _verify_after_write(db_path: Path, check_deep: bool = True) -> None:
    state, _max_seq, _warnings = _load_state(db_path, strict=True)
    menu_key = _find_record_key(state, MENU_STORE, required=True)
    dec = _decode_record(state[menu_key][2])
    errs = _check_menu(dec["obj"])
    if errs:
        raise RuntimeError("写后校验失败：" + "；".join(errs[:3]))
    if not check_deep:
        return
    deep_key = _find_record_key(state, DEEP_STORE, required=False)
    if deep_key is not None:
        try:
            ddec = _decode_record(state[deep_key][2])
            derrs = _check_deep(ddec["obj"])
            if derrs:
                raise RuntimeError("写后校验失败：" + "；".join(derrs[:3]))
        except DoubaoFormatError as exc:
            raise RuntimeError(f"写后校验失败：深度思考配置无法解析（{exc}）") from exc


def apply(scan_result: dict, base_dir: Path, log=None, skip_running_check: bool = False) -> dict:
    """把豆包工作的模型档位与深度思考开关写到最高；写入前自动备份。"""
    db_raw = scan_result.get("db") if isinstance(scan_result, dict) else None
    db_path = Path(db_raw) if db_raw else find_db()

    def emit(level, text):
        if log:
            log(level, text)

    if db_path is None or not db_path.is_dir():
        raise RuntimeError("豆包工作配置目录不存在（可能已被删除或卸载），未写入任何内容。")
    if not skip_running_check and is_running(db_path):
        raise RuntimeError("豆包工作正在运行，必须先完全退出豆包工作才能写入配置。")

    prep = _prepare_apply(db_path)
    for w in prep.get("warnings") or []:
        emit("warn", w)

    menu_stats = prep["menu_stats"]
    prefs_changed = prep.get("prefs_changed") or []
    summary = {
        "effort_changed": len({mid for _ei, mid in menu_stats["effort_models"] if not str(mid).startswith("@")}),
        "context_changed": len({mid for _ei, mid in menu_stats["context_models"]}),
        "default_changed": menu_stats["default_fields"],
        "deep_found": prep["deep_found"],
        "deep_changed": prep["deep_changed"],
        "deep_on": prep["deep_on"],
        "prefs_changed": prefs_changed,
        "backup": "",
        "already": False,
    }

    if not prep["ops"] and not prefs_changed:
        emit("ok", "检测结果已经是最高档，不需要写入")
        summary["already"] = True
        return summary

    backup_dir = backup(db_path, Path(base_dir))
    summary["backup"] = str(backup_dir)
    emit("ok", f"已备份到 {backup_dir}")

    def _write_prefs():
        pref_file = prep.get("prefs_file")
        if not prefs_changed or pref_file is None:
            return
        outer = _apply_prefs_home(prep["prefs_outer"], prep["prefs_home"], prep["prefs_was_string"])
        text = json.dumps(outer, ensure_ascii=False, separators=(",", ":"))
        tmp = Path(str(pref_file) + ".dw_tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, pref_file)
        # 重新读取确认
        _o2, h2, _s2 = _read_prefs_deep(pref_file)
        if not isinstance(h2, dict):
            raise RuntimeError("Preferences 写后校验失败：无法重新读取")
        for k, v in _PREF_DEEP_TARGET.items():
            if not ((type(h2.get(k, UNDEFINED)) is type(v)) and h2.get(k, UNDEFINED) == v):
                raise RuntimeError(f"Preferences 写后校验失败：{k} 未生效")

    try:
        if prep["ops"]:
            log_path = _pick_active_log(db_path)
            payload = _make_writebatch(prep["max_seq"] + 1, prep["ops"])
            _append_wal_record(log_path, payload)
            _verify_after_write(db_path, check_deep=prep["deep_found"])
        if prefs_changed:
            _write_prefs()
    except Exception as exc:  # noqa: BLE001
        try:
            _restore_backup(backup_dir, db_path)
        except Exception as restore_exc:  # noqa: BLE001
            raise RuntimeError(
                f"写入失败：{exc}；自动恢复备份也失败：{restore_exc}。"
                f"请手动把 {backup_dir} 里的文件复制回 {db_path}。"
            ) from exc
        raise RuntimeError(f"写入失败：{exc}（已自动恢复写入前的备份）") from exc

    emit(
        "ok",
        "写入完成：思考强度 {e} 个模型，上下文 {c} 个模型，默认选择 {d} 项，深度思考 {deep}".format(
            e=summary["effort_changed"],
            c=summary["context_changed"],
            d=summary["default_changed"],
            deep="已开启" if summary["deep_on"] else ("未找到" if not summary["deep_found"] else "未开启"),
        ),
    )
    return summary


def write_log(base_dir: Path, level: str, text: str) -> None:
    """和主工具共用 运行日志.txt（超过 2MB 轮换）。"""
    try:
        base = Path(base_dir)
        path = base / "运行日志.txt"
        try:
            if path.exists() and path.stat().st_size > 2 * 1024 * 1024:
                old = base / "运行日志.old.txt"
                if old.exists():
                    old.unlink()
                path.replace(old)
        except Exception:
            pass
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {text}\n")
    except Exception:
        pass