"""情绪值账本 · 触发词自动刷新（挂在 emotion_ledger 能力包内）。

把「双击 查看情绪值.bat」变成「群里发一个触发词」：

    群消息命中触发词 → 门禁放行 → 机器人真实回复(send=True)
      → bot.replied → 账本能力包先记 SQLite、并由 ledger_doc.py 实时写主目录
      → 本模块后台跑一次查看器脚本（等价于 bat 里的
        runtime\\console\\python.exe view_emotion.py，但不弹窗、不开记事本）
      → 幂等重写同一份 <主目录>\情绪值账本.md

注意：账本文档的**主写入点**是 handler.py 的 _sync_vault()（每笔有效账后同步写），
本模块只是额外的手动/触发词刷新入口，两者用同一个渲染器，内容完全一致。

边界：
  * 平台核心零改动；本文件与 report_triggers.yaml 放在能力包目录里，
    删掉整个 emotion_ledger/ 即完全停用；
  * 只读 SQLite、只写那一份账本文档，不产生凭证、不记账、不改机器人回复内容；
  * 查看器脚本缺失 / 跑挂了只记日志，绝不影响回复与记账主链路；
  * 控制台「生成回复预览」是 send=False，不会走到这里。
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from pathlib import Path

try:
    from app.core.logging import logger
except Exception:  # 独立跑诊断脚本时也能用
    import logging
    logger = logging.getLogger("botcap.emotion_report")

CAP_DIR = Path(__file__).resolve().parent
CFG_FILE = CAP_DIR / "report_triggers.yaml"
DEFAULT_TRIGGERS = ["/status", "报数", "刷新报告", "更新报告",
                    "生成报告", "/report", "查报告", "查积分"]

_LOCK = threading.Lock()
_LAST_RUN = 0.0


def _root() -> Path:
    """包根：view_emotion.py / view_emotion.path / runtime/ 都在这里。"""
    try:
        from app import paths
        return Path(paths.ROOT)
    except Exception:  # 脱离平台单独跑时按目录结构回推
        return CAP_DIR.parents[2]


def _config() -> dict:
    """每次事件都重读：改触发词 / 开关不需要重启控制台。"""
    cfg = {
        "enabled": True,
        "triggers": list(DEFAULT_TRIGGERS),
        "debounce_seconds": 3.0,
        "refresh_after_entry": False,
        "timeout_seconds": 30,
        "vault_override": "",
        "report_override": "",
    }
    try:
        import yaml
        raw = yaml.safe_load(CFG_FILE.read_text(encoding="utf-8")) or {}
        if isinstance(raw, dict):
            for k in cfg:
                if k in raw and raw[k] is not None:
                    cfg[k] = raw[k]
    except Exception as e:
        logger.warning(f"情绪值报告：触发词配置不可用，使用默认值：{e}")
    cfg["triggers"] = [str(t).strip() for t in (cfg.get("triggers") or [])
                       if str(t).strip()]
    try:
        cfg["debounce_seconds"] = max(0.0, float(cfg["debounce_seconds"]))
        cfg["timeout_seconds"] = max(1.0, float(cfg["timeout_seconds"]))
    except (TypeError, ValueError):
        cfg["debounce_seconds"], cfg["timeout_seconds"] = 3.0, 30.0
    return cfg


def _message_text(ctx: dict) -> str:
    """用户原始消息（content 是拼接文本，parts 是逐条消息，两处都看）。"""
    chunks = [str(ctx.get("content") or "")]
    for p in ctx.get("parts") or []:
        if isinstance(p, dict):
            chunks.append(str(p.get("text") or ""))
    return "\n".join(chunks)


def _hit(text: str, triggers: list[str]) -> str:
    """去空白 + 忽略大小写后做包含匹配；返回第一个命中的词。"""
    norm = re.sub(r"\s+", "", str(text or "")).casefold()
    if not norm:
        return ""
    for t in triggers:
        tok = re.sub(r"\s+", "", str(t)).casefold()
        if tok and tok in norm:
            return t
    return ""


def _vault_path(root: Path, cfg: dict) -> str:
    """账本主目录：配置显式值 ＞ 包根 view_emotion.path ＞ 查看器自身回退。"""
    explicit = str(cfg.get("vault_override") or "").strip()
    if explicit:
        return explicit
    hint = root / "view_emotion.path"
    try:
        if hint.is_file():
            for ln in hint.read_text(encoding="utf-8",
                                     errors="ignore").splitlines():
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    return ln
    except OSError:
        pass
    return ""


def _run_viewer(root: Path, cfg: dict) -> tuple[bool, str]:
    """跑一次查看器脚本；等价于 bat 里的 python.exe view_emotion.py。"""
    py = root / "runtime" / "console" / "python.exe"
    script = root / "view_emotion.py"
    if not py.is_file():
        return False, f"内嵌 Python 不存在：{py}"
    if not script.is_file():
        return False, f"查看器脚本不存在：{script}"

    env = os.environ.copy()
    vault = _vault_path(root, cfg)
    if vault:
        env["3B_VAULT_PATH"] = vault
    else:
        # 不继承外部可能指向包内 vault 的值，交给查看器读 view_emotion.path，
        # 避免把账本文档写错目录。
        env.pop("3B_VAULT_PATH", None)
    report = str(cfg.get("report_override") or "").strip()
    if report:
        env["3B_EMOTION_REPORT"] = report
    else:
        env.pop("3B_EMOTION_REPORT", None)
    env["PYTHONIOENCODING"] = "utf-8"

    kw: dict = {}
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        kw["startupinfo"] = si
        kw["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        r = subprocess.run(
            [str(py), str(script)], cwd=str(root), env=env,
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=cfg["timeout_seconds"], **kw)
    except Exception as e:  # noqa: BLE001 - 查看器失败不拖垮业务
        return False, f"{type(e).__name__}: {e}"
    msg = (r.stdout or "").strip().replace("\n", " | ")[:300]
    if r.returncode != 0:
        err = (r.stderr or "").strip().replace("\n", " | ")[:200]
        return False, f"exit={r.returncode} {msg} {err}"
    return True, msg


def maybe_refresh(ctx: dict, *, entry_recorded: bool = False,
                  wait: bool = False, runner=None) -> bool:
    """命中触发词（或开启 refresh_after_entry 且本轮有新账）时刷新报告。

    返回是否「安排了一次刷新」；实际执行在后台 daemon 线程，不阻塞 bot.replied。
    ``wait=True`` / ``runner=`` 仅供离线测试同步验证。
    """
    cfg = _config()
    if not cfg.get("enabled"):
        return False

    hit = _hit(_message_text(ctx), cfg["triggers"])
    if hit:
        reason = f"触发词「{hit}」"
    elif cfg.get("refresh_after_entry") and entry_recorded:
        reason = "本轮产生新账目（refresh_after_entry）"
    else:
        return False

    global _LAST_RUN
    with _LOCK:
        now = time.time()
        if now - _LAST_RUN < cfg["debounce_seconds"]:
            return False
        _LAST_RUN = now

    root = _root()

    def job():
        try:
            ok, msg = (runner or _run_viewer)(root, cfg)
        except Exception as e:  # noqa: BLE001
            ok, msg = False, f"{type(e).__name__}: {e}"
        if ok:
            logger.info(f"情绪值账本：{reason} → 已刷新。{msg}")
        else:
            logger.warning(f"情绪值账本：{reason} → 刷新失败：{msg}")

    if wait:
        job()
    else:
        threading.Thread(target=job, name="emotion-report", daemon=True).start()
    return True
