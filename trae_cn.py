# -*- coding: utf-8 -*-
"""TRAE CN 档位读写核心（供统一界面调用）。

TRAE 基于 VS Code，模型偏好存在：
    %APPDATA%\\Trae CN\\User\\globalStorage\\state.vscdb
数据库只有一张 ItemTable（key/value），与档位相关的是三个键：
    <uid>:AI.agent.model.model_list_map                              服务端模型目录（只读）
    <uid>:AI.agent.model.reasoning_effort_level_by_agent_model_v2    每模型思考强度
    <uid>:AI.agent.model.max_mode_by_agent_model                     每模型 Max 开关（1M 上下文）

作者：英介
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

MODEL_SUFFIX = ":AI.agent.model.model_list_map"
EFFORT_SUFFIX = ":AI.agent.model.reasoning_effort_level_by_agent_model_v2"
MAX_SUFFIX = ":AI.agent.model.max_mode_by_agent_model"

MODEL_LIKE = "%AI.agent.model.model_list_map"
EFFORT_LIKE = "%AI.agent.model.reasoning_effort_level_by_agent_model_v2"
MAX_LIKE = "%AI.agent.model.max_mode_by_agent_model"

CREATE_NO_WINDOW = 0x08000000
_TRAE_IMAGES = ("Trae CN.exe", "Trae.exe")
_BACKUP_NAME = re.compile(r"^\d{8}-\d{6}(?:-\d+)?$")
_MAX_BACKUPS = 20


# ---------------------------------------------------------------- 环境
def find_db() -> Path | None:
    appdata = Path(os.environ.get("APPDATA", ""))
    candidates = [
        appdata / "Trae CN" / "User" / "globalStorage" / "state.vscdb",
        appdata / "Trae" / "User" / "globalStorage" / "state.vscdb",
    ]
    for path in candidates:
        if path.exists():
            return path
    return None


def _tasklist_has(image: str) -> bool:
    # 界面每 4 秒轮询一次运行状态（还会在几个按钮回调里再查一遍），而这些都在
    # 主线程上：tasklist 每次要 80ms 左右、还会被杀软扫一遍，高负载机器上能卡住
    # 界面几秒。进程快照是内存里的链表，1ms 内出结果 —— 能用快照就不起子进程。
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


def _images_for_db(db_path: Path | None):
    if db_path:
        text = str(db_path).lower()
        return ("Trae CN.exe",) if "trae cn" in text else ("Trae.exe",)
    return _TRAE_IMAGES


def is_running(db_path: Path | None = None) -> bool:
    return any(_tasklist_has(image) for image in _images_for_db(db_path))


def kill_all(wait: float = 5.0, db_path: Path | None = None) -> int:
    """结束 TRAE 主进程（含子进程），返回是否成功结束。

    指定 db_path 时只结束对应产品（Trae CN 或 Trae），避免误杀另一个。
    """
    if not is_running(db_path):
        return 0

    images = _images_for_db(db_path)

    for image in images:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/IM", image],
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


# ---------------------------------------------------------------- 档位
def effort_rank(level) -> int:
    text = str(level or "").strip().lower()
    return {
        "none": 0, "off": 0,
        "low": 1, "light": 1,
        "medium": 2,
        "high": 3,
        "extra_high": 4, "extra-high": 4, "xhigh": 4,
        "max": 5,
        "ultra": 6,
    }.get(text, -1)


def pick_highest(options) -> str | None:
    best = None
    best_rank = -1
    for option in options or []:
        if not isinstance(option, str) or not option.strip():
            continue
        rank = effort_rank(option)
        if rank >= best_rank:
            best_rank = rank
            best = option
    return best


def fmt_tokens(value) -> str:
    try:
        return f"{int(value):,}"
    except Exception:
        return "-"


# ---------------------------------------------------------------- 读取
def _as_text(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _query_rows(db_path: Path):
    sql = (
        "SELECT key, value FROM ItemTable WHERE key LIKE ? OR key LIKE ? OR key LIKE ?"
    )
    args = (MODEL_LIKE, EFFORT_LIKE, MAX_LIKE)
    last_error: Exception | None = None

    # 先直接只读打开；TRAE 运行时通常也能读
    try:
        conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=4)
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        last_error = exc

    # 退路：复制一份快照再读
    tmp_dir = Path(tempfile.mkdtemp(prefix="trae-max-"))
    dst = tmp_dir / db_path.name
    try:
        for suffix in ("", "-wal", "-shm"):
            src = Path(str(db_path) + suffix)
            if src.exists():
                shutil.copyfile(src, Path(str(dst) + suffix))
        conn = sqlite3.connect(f"{dst.as_uri()}?mode=ro", uri=True, timeout=4)
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        reason = exc
        if isinstance(last_error, sqlite3.DatabaseError) and "not a database" in str(last_error):
            reason = last_error
        raise RuntimeError(
            f"读取 TRAE 配置数据库失败：{reason}。请确认 TRAE 已退出，且 state.vscdb 没有损坏。"
        ) from exc
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _js_text(value) -> str:
    """按 JS 模板字符串的规则转文本：1.0 -> "1"，None -> ""。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _parse_models(json_text: str) -> list[dict]:
    models: list[dict] = []
    try:
        data = json.loads(json_text)
    except Exception:
        return models
    if not isinstance(data, dict):
        return models

    for group, items in data.items():
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                continue

            effort_cfg = item.get("reasoning_effort_config")
            if not isinstance(effort_cfg, dict):
                effort_cfg = {}
            options = [x for x in (effort_cfg.get("options") or []) if isinstance(x, str) and x.strip()]
            supports_thinking = bool(effort_cfg.get("support_thinking"))

            context = item.get("context_window_tokens")
            if not isinstance(context, dict):
                context = {}

            config_source = _js_text(item.get("config_source"))

            provider = item.get("provider")
            provider_key = provider if isinstance(provider, str) and provider else "-"

            # 原生键：<组>_<config_source>_<provider 或 -> _<模型名>[_<custom_model_id>]
            custom_raw = item.get("custom_model_id")
            custom_suffix = ""
            if custom_raw not in (None, "", 0):
                custom_suffix = "_" + _js_text(custom_raw)

            def _num(v):
                try:
                    return int(v)
                except Exception:
                    return None

            ctx_dev = _num(context.get("dev"))
            ctx_max = _num(context.get("max"))
            # 原生判断是 max_mode || is_dollar_max
            supports_max = bool(item.get("max_mode")) or bool(item.get("is_dollar_max"))
            effective_ctx = ctx_max if supports_max and ctx_max and (ctx_dev is None or ctx_max > ctx_dev) else None

            target = pick_highest(options) if supports_thinking and options else None

            models.append({
                "group": group,
                "name": name,
                "display_name": item.get("display_name") if isinstance(item.get("display_name"), str) else "",
                "key": f"{group}_{config_source}_{provider_key}_{name}{custom_suffix}",
                "config_source": config_source,
                "provider": provider if isinstance(provider, str) else "",
                "custom_model_id": custom_raw,
                "default_effort": effort_cfg.get("default_level") if isinstance(effort_cfg.get("default_level"), str) else None,
                "target_effort": target,
                "effective_ctx": effective_ctx,
                "ctx_dev": ctx_dev,
                "ctx_max": ctx_max,
            })
    return models


def _parse_str_map(json_text: str) -> dict:
    """解析「模型 -> 档位」映射。

    只按 key 过滤，**不按 value 的类型过滤**：这张表会被原样写回数据库
    （apply() 里 dict() 拷贝后 INSERT OR REPLACE）。以前把非字符串的值全滤掉，
    于是别的模型那些「值不是字符串」的条目在这次写入后凭空消失 ——
    我们没碰它，却顺手把用户别的模型的档位删了。
    """
    try:
        data = json.loads(json_text)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str)}


def _parse_bool_map(json_text: str) -> dict:
    """解析「模型 -> Max 开关」映射；同样只滤 key，原值一律保留（见上）。"""
    try:
        data = json.loads(json_text)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str)}


def scan(db_path: Path | None = None) -> dict:
    """只读扫描，返回表格行、统计和原始偏好（给 apply 用）。"""
    db_path = db_path or find_db()
    if not db_path or not Path(db_path).exists():
        raise FileNotFoundError("没有找到 TRAE 的 state.vscdb，请先安装并登录 TRAE CN。")

    rows_raw = _query_rows(Path(db_path))
    texts = {}
    for key, value in rows_raw:
        texts[str(key)] = _as_text(value)

    profiles = []
    rows = []
    warnings: list[str] = []
    saw_model_key = False

    for key, text in texts.items():
        if not key.endswith(MODEL_SUFFIX):
            continue
        saw_model_key = True
        uid = key[: -len(MODEL_SUFFIX)]
        models = _parse_models(text)
        if not models:
            warnings.append(f"账号 {uid[:8]} 的模型清单无法解析或为空，已跳过")
            continue

        effort_key = uid + EFFORT_SUFFIX
        max_key = uid + MAX_SUFFIX
        effort_map = _parse_str_map(texts.get(effort_key, "{}"))
        max_map = _parse_bool_map(texts.get(max_key, "{}"))

        profiles.append({
            "uid": uid,
            "effort_key": effort_key,
            "max_key": max_key,
            "effort_map": effort_map,
            "max_map": max_map,
            "models": models,
        })

        for model in models:
            storage_key = model["key"]
            target = model["target_effort"]
            current = effort_map.get(storage_key) or model["default_effort"]
            effort_maxed = target is None or (current is not None and effort_rank(current) >= effort_rank(target))

            target_ctx = model["effective_ctx"]
            max_on = bool(max_map.get(storage_key))
            ctx_maxed = target_ctx is None or max_on

            actionable = target is not None or target_ctx is not None

            if target_ctx is None:
                ctx_text = fmt_tokens(model["ctx_dev"]) if model["ctx_dev"] else "-"
            elif max_on:
                ctx_text = fmt_tokens(target_ctx)
            else:
                dev_text = fmt_tokens(model["ctx_dev"]) if model["ctx_dev"] else "-"
                ctx_text = f"{dev_text} → {fmt_tokens(target_ctx)}"

            if target is None:
                effort_text = "-"
            elif effort_maxed:
                effort_text = current or "未设置"
            else:
                effort_text = f"{current or '未设置'} → {target}"

            display = model["display_name"] or model["name"]
            rows.append({
                "model": f"{display} ({model['name']})" if display != model["name"] else model["name"],
                "name": model["name"],
                "group": model["group"],
                "context": ctx_text,
                "effort": effort_text,
                "status": "不可调" if not actionable else ("已最高" if effort_maxed and ctx_maxed else "待提升"),
                "fully": bool(actionable and effort_maxed and ctx_maxed),
                "actionable": actionable,
                "has_ctx": target_ctx is not None,
            })

    profiles.sort(key=lambda p: p["uid"])

    if not saw_model_key:
        warnings.append("没有找到模型清单（model_list_map），可能是 TRAE 版本变化或还没有登录")

    actionable = [r for r in rows if r["actionable"]]
    by_name: dict[str, list[dict]] = {}
    for row in actionable:
        by_name.setdefault(row["name"].lower(), []).append(row)

    return {
        "db": str(db_path),
        "profiles": profiles,
        "rows": rows,
        "accounts": len(profiles),
        "controllable": len(by_name),
        "maxed": sum(1 for items in by_name.values() if all(x["fully"] for x in items)),
        "context_models": len({r["name"].lower() for r in actionable if r["has_ctx"]}),
        "warnings": warnings,
    }


# ---------------------------------------------------------------- 写入
def backup(db_path: Path, base_dir: Path) -> Path:
    root = Path(base_dir) / "backup"
    root.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = root / stamp
    idx = 1
    while target.exists():
        target = root / f"{stamp}-{idx}"
        idx += 1
    target.mkdir(parents=True)

    files = []
    for suffix in ("", "-wal", "-shm"):
        src = Path(str(db_path) + suffix)
        if src.exists():
            dst = target / src.name
            shutil.copyfile(src, dst)
            files.append(src.name)

    manifest = {
        "createdAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source": str(db_path),
        "files": files,
        "app": "TRAE CN 思考强度拉满 · 上下文拉满",
    }
    (target / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 只保留最近 20 份；只动时间戳命名且带数据库的目录，避免误删用户自己的文件夹
    try:
        dirs = [
            p for p in root.iterdir()
            if p.is_dir()
            and _BACKUP_NAME.match(p.name)
            and (p / "state.vscdb").exists()
        ]
        dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for old in dirs[_MAX_BACKUPS:]:
            shutil.rmtree(old, ignore_errors=True)
    except Exception:
        pass

    return target


def apply(scan_result: dict, base_dir: Path, log=None, skip_running_check: bool = False) -> dict:
    """把扫描结果里的目标档位写进数据库；返回改动统计。"""
    db_raw = scan_result.get("db")
    db_path = Path(db_raw) if db_raw else None
    if not skip_running_check and db_path is not None and is_running(db_path):
        raise RuntimeError("TRAE 正在运行，必须先完全退出 TRAE 才能写入配置。")

    profiles = scan_result.get("profiles") or []
    if not profiles:
        raise RuntimeError("没有找到可写的模型配置，请先重新检测。")
    has_target = any(
        model.get("target_effort") or model.get("effective_ctx")
        for profile in profiles
        for model in profile.get("models") or []
    )
    if not has_target:
        raise RuntimeError("没有可调整的模型配置（模型目录里没有可调档位）。")

    if db_path is None or not db_path.is_file():
        raise RuntimeError("TRAE 配置数据库不存在（可能已被删除或卸载），未写入任何内容。")

    backup_dir = backup(db_path, base_dir)
    if log:
        log("ok", f"已备份到 {backup_dir}")

    effort_changed = 0
    context_changed = 0
    profiles_updated = 0

    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        with conn:
            for profile in profiles:
                effort = dict(profile["effort_map"])
                max_map = dict(profile["max_map"])
                e_count = 0
                m_count = 0

                for model in profile["models"]:
                    storage_key = model["key"]
                    target = model["target_effort"]
                    if target:
                        cur = effort.get(storage_key)
                        if cur is None or effort_rank(cur) < effort_rank(target):
                            effort[storage_key] = target
                            e_count += 1
                    if model["effective_ctx"]:
                        if not max_map.get(storage_key):
                            max_map[storage_key] = True
                            m_count += 1

                if e_count:
                    conn.execute(
                        "INSERT OR REPLACE INTO ItemTable(key, value) VALUES(?, ?)",
                        (profile["effort_key"], json.dumps(effort, ensure_ascii=False, separators=(",", ":"))),
                    )
                if m_count:
                    conn.execute(
                        "INSERT OR REPLACE INTO ItemTable(key, value) VALUES(?, ?)",
                        (profile["max_key"], json.dumps(max_map, ensure_ascii=False, separators=(",", ":"))),
                    )
                if e_count or m_count:
                    profiles_updated += 1
                effort_changed += e_count
                context_changed += m_count
                if log:
                    log("info", f"账号 {profile['uid'][:8]}：思考强度 {e_count} 项，上下文 Max {m_count} 项")
    finally:
        conn.close()

    if log:
        log("ok", f"写入完成：思考强度 {effort_changed} 项，上下文 {context_changed} 项，涉及 {profiles_updated} 个账号")

    return {
        "effort_changed": effort_changed,
        "context_changed": context_changed,
        "profiles_updated": profiles_updated,
        "backup": str(backup_dir),
    }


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
