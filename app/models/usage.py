"""Token 用量统计：按天 / 按供应商累计，落盘 `data/token_usage.json`。

只做两件事：
  1. `record()` —— 每次模型调用记一笔（优先取接口返回的真实 usage，缺了才估算）；
  2. `snapshot()` —— 汇总今日 / 近 N 天 / 累计 + 按供应商 / 按天序列，供「系统概览」展示。

落盘用「临时文件 + 替换」，避免进程被杀时留下半截 JSON；文件按天剪枝（默认保留 90 天）。
估算规则只在供应商不返回 usage 时使用：中日韩字符按 1 token，其余按 4 字符 ≈ 1 token。
"""
import json
import math
import os
import tempfile
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

from app import paths

DATA_PATH = paths.resolve("data/token_usage.json", env="3B_USAGE_PATH")
KEEP_DAYS = 90

_LOCK = threading.Lock()


def _blank():
    return {"prompt": 0, "completion": 0, "calls": 0}


def estimate_tokens(text: str) -> int:
    """粗糙但稳定的估算：CJK 一字 ≈ 1 token，其它 4 字符 ≈ 1 token。"""
    s = str(text or "")
    if not s:
        return 0
    ascii_chars = sum(1 for ch in s if ord(ch) < 128)
    return int(math.ceil((len(s) - ascii_chars) + ascii_chars / 4))


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {"days": {}}
    if not isinstance(data, dict) or not isinstance(data.get("days"), dict):
        return {"days": {}}
    return data


def _save(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".token_usage.", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)          # 原子替换，进程被杀也不会留半截 JSON
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def record(provider: str = "", model: str = "", prompt_tokens: int = 0,
           completion_tokens: int = 0, estimated: bool = False,
           path: Path = None) -> dict:
    """记一笔调用。返回该天的最新累计（方便调用方直接看）。"""
    p = Path(path) if path else DATA_PATH
    day = date.today().isoformat()
    key = str(provider or "unknown")
    pt, ct = max(int(prompt_tokens or 0), 0), max(int(completion_tokens or 0), 0)

    with _LOCK:
        data = _load(p)
        days = data.setdefault("days", {})
        d = days.setdefault(day, {**_blank(), "providers": {}})
        d.setdefault("providers", {})
        d["prompt"] += pt
        d["completion"] += ct
        d["calls"] += 1
        if estimated:
            d["estimated"] = int(d.get("estimated") or 0) + 1
        pr = d["providers"].setdefault(key, {**_blank(), "model": ""})
        pr["prompt"] += pt
        pr["completion"] += ct
        pr["calls"] += 1
        if model:
            pr["model"] = str(model)

        # 只留最近 KEEP_DAYS 天，防止文件无限长大
        cutoff = (date.today() - timedelta(days=KEEP_DAYS)).isoformat()
        for k in [k for k in days if k < cutoff]:
            days.pop(k, None)

        _save(p, data)
        return dict(d)


def _sum(rows) -> dict:
    out = _blank()
    for r in rows:
        out["prompt"] += int(r.get("prompt") or 0)
        out["completion"] += int(r.get("completion") or 0)
        out["calls"] += int(r.get("calls") or 0)
    out["total"] = out["prompt"] + out["completion"]
    return out


def snapshot(days: int = 7, path: Path = None) -> dict:
    """汇总：today / week / total / providers / series（按天，最旧→最新）。"""
    p = Path(path) if path else DATA_PATH
    data = _load(p)
    all_days = data.get("days") or {}
    n = max(1, min(int(days or 7), 30))
    today = date.today()
    window = [(today - timedelta(days=i)).isoformat() for i in range(n - 1, -1, -1)]

    series = []
    for d in window:
        row = all_days.get(d) or {}
        s = _sum([row]) if row else _sum([])
        series.append({"date": d, **s})

    providers = {}
    for row in all_days.values():
        for name, pr in (row.get("providers") or {}).items():
            agg = providers.setdefault(name, {**_blank(), "provider": name, "model": "",
                                              "total": 0, "estimated": 0, "last": ""})
            agg["prompt"] += int(pr.get("prompt") or 0)
            agg["completion"] += int(pr.get("completion") or 0)
            agg["calls"] += int(pr.get("calls") or 0)
            agg["total"] = agg["prompt"] + agg["completion"]
            if pr.get("model"):
                agg["model"] = pr["model"]

    for d, row in all_days.items():
        for name, pr in (row.get("providers") or {}).items():
            if name in providers and d > (providers[name]["last"] or ""):
                providers[name]["last"] = d

    return {
        "today": _sum([all_days.get(today.isoformat())] if all_days.get(today.isoformat()) else []),
        "week": _sum([all_days.get(d) for d in window if all_days.get(d)]),
        "total": _sum(all_days.values()),
        "providers": sorted(providers.values(), key=lambda x: -x["total"]),
        "series": series,
        "days": n,
        "estimated_week": sum(int((all_days.get(d) or {}).get("estimated") or 0) for d in window),
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
