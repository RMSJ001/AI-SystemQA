"""配置中心：加载 settings.yaml，解析 ${ENV} 占位符，提供全局访问。"""
import os
import re
from pathlib import Path

import yaml

_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "settings.yaml"
_ENV_PATH = _CONFIG_PATH.parents[1] / ".env"
_raw: dict = {}


def _load_dotenv():
    """零依赖加载项目根目录 .env（已存在的环境变量优先，不会被覆盖）。

    密钥一律走 ${ENV} 占位符 / 插件配置，不在 settings.yaml 落明文；
    这里让 .env 真正生效，避免必须手动 export。
    """
    if not _ENV_PATH.is_file():
        return
    for line in _ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def _resolve_env(value):
    if isinstance(value, str):
        # 设置了 env 则替换；未设置时保留 ${NAME} 占位符（便于上层识别"未配置"且不泄露明文）
        return re.sub(r"\$\{([^}]+)\}", lambda m: os.getenv(m.group(1)) or m.group(0), value)
    if isinstance(value, dict):
        return {k: _resolve_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_env(v) for v in value]
    return value


def load_config(path=None) -> dict:
    _load_dotenv()
    p = Path(path) if path else _CONFIG_PATH
    data = yaml_safe_load(p)
    data = _resolve_env(data)
    _raw.clear()
    _raw.update(data)
    return _raw


def yaml_safe_load(p: Path) -> dict:
    import yaml
    return yaml.safe_load(p.read_text(encoding="utf-8")) or {}


def get_config() -> dict:
    if not _raw:
        load_config()
    return _raw


# ===== 模型供应商持久化（仅重写 models 区块，保留其它区块注释） =====
def read_raw_models() -> dict:
    """读取未解析的 models 区块（保留 ${ENV} 占位符）。"""
    data = yaml.safe_load(_CONFIG_PATH.read_text(encoding="utf-8")) or {}
    m = data.get("models") or {}
    return {"active": m.get("active"), "providers": m.get("providers") or []}


def _replace_block(text: str, key: str, block_dict: dict) -> str:
    """重写 settings.yaml 中某个顶层区块（保留其它区块与注释）。"""
    dumped = yaml.safe_dump(
        {key: block_dict},
        allow_unicode=True, sort_keys=False,
    ).strip()
    lines = text.splitlines()
    start = None
    pat = re.compile(r"^" + re.escape(key) + r":\s*$")
    for i, ln in enumerate(lines):
        if pat.match(ln):
            start = i
            break
    if start is None:
        return text.rstrip() + "\n\n" + dumped + "\n"
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if lines[j].strip() and not lines[j][0].isspace():
            end = j
            break
    return "\n".join(lines[:start] + dumped.splitlines() + lines[end:]) + "\n"


def write_raw_models(providers: list, active: str):
    text = _CONFIG_PATH.read_text(encoding="utf-8")
    new_text = _replace_block(text, "models", {"active": active, "providers": providers})
    _CONFIG_PATH.write_text(new_text, encoding="utf-8")
    load_config()  # 重新解析，刷新 _raw


# ===== Obsidian 配置持久化（仅重写 obsidian 区块，保留其它区块注释） =====
def read_raw_obsidian() -> dict:
    """读取未解析的 obsidian 区块（保留 ${ENV} 占位符）。"""
    data = yaml.safe_load(_CONFIG_PATH.read_text(encoding="utf-8")) or {}
    return data.get("obsidian") or {}


def write_obsidian_config(cfg: dict):
    text = _CONFIG_PATH.read_text(encoding="utf-8")
    new_text = _replace_block(text, "obsidian", cfg)
    _CONFIG_PATH.write_text(new_text, encoding="utf-8")
    load_config()  # 重新解析，刷新 _raw


# ===== 消息合并（bot.batch）：静默窗口 / 双上限，控制台可调、适配器心跳热同步 =====
BATCH_DEFAULTS = {"silence": 7.0, "max_wait": 12.0, "max_items": 12}
_BATCH_BOUNDS = {"silence": (0.5, 60.0), "max_wait": (1.0, 120.0), "max_items": (1, 50)}


def clamp_batch(raw: dict | None) -> dict:
    """夹逼到合理区间；非数字显式报错（不静默变默认值），缺项取默认。

    `max_wait` 不得小于 `silence`：封顶比静默还短等于静默窗口永远用不上。
    """
    out = dict(BATCH_DEFAULTS)
    for key, (lo, hi) in _BATCH_BOUNDS.items():
        if not raw or raw.get(key) in (None, ""):
            continue
        try:
            v = float(raw[key])
        except (TypeError, ValueError):
            raise ValueError(f"batch.{key} 必须是数字")
        if v != v:                     # NaN
            raise ValueError(f"batch.{key} 必须是数字")
        v = hi if v > hi else (lo if v < lo else v)
        out[key] = int(v) if key == "max_items" else round(v, 1)
    if out["max_wait"] < out["silence"]:
        out["max_wait"] = out["silence"]
    return out


def get_batch_config() -> dict:
    """当前生效的合并参数（settings.yaml 缺省时给默认 7 / 12 / 12）。"""
    bot = get_config().get("bot") or {}
    return clamp_batch(bot.get("batch") or {})


def _dump_batch_block(batch: dict, with_comment: bool = True) -> list:
    head = [
        "  # 消息合并：控制台「总控台 › 机器人运行状态」可调；",
        "  #   适配器每 5 秒随心跳拉一次，改完不用重启机器人即生效。",
    ] if with_comment else []
    return head + [
        "  batch:",
        f"    silence: {batch['silence']}          # 秒；静默窗口，每条新消息重置计时",
        f"    max_wait: {batch['max_wait']}         # 秒；一批从第一条起算的硬上限",
        f"    max_items: {batch['max_items']}          # 条；一批最多合并多少条",
    ]


def save_batch_config(values: dict, path=None) -> dict:
    """写回 bot.batch（只重写这一小段，保留 settings.yaml 其它注释）。"""
    p = Path(path) if path else _CONFIG_PATH
    batch = clamp_batch(values)        # 校验失败在这里抛 ValueError
    lines = p.read_text(encoding="utf-8").splitlines()

    start = None
    for i, ln in enumerate(lines):
        if re.match(r"^bot:\s*$", ln):
            start = i
            break
    if start is None:                  # 没有 bot 段：补一个
        lines += ["", "bot:"]
        start = len(lines) - 1

    end = len(lines)
    for j in range(start + 1, len(lines)):
        if lines[j].strip() and not lines[j][0].isspace():
            end = j
            break

    bstart = None
    for j in range(start + 1, end):
        if re.match(r"^  batch:\s*$", lines[j]):
            bstart = j
            break

    block = _dump_batch_block(batch)
    if bstart is None:                 # 没有 batch 段：塞到 bot 段末尾（保持 2 空格缩进）
        while end > start + 1 and not lines[end - 1].strip():
            end -= 1
        lines[end:end] = block
    else:                              # 已有：只替换 batch 段本身，注释行原样保留
        bend = bstart + 1
        while bend < end:
            ln = lines[bend]
            if ln.startswith("    "):
                bend += 1
                continue
            if not ln.strip() and bend + 1 < end and lines[bend + 1].startswith("    "):
                bend += 1
                continue
            break
        lines[bstart:bend] = _dump_batch_block(batch, with_comment=False)

    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if p == _CONFIG_PATH:
        load_config()                  # 刷新 _raw，GET 立即拿到新值
    return batch


class _Accessor:
    def __init__(self, d):
        self._d = d

    def __getattr__(self, k):
        v = self._d.get(k)
        if isinstance(v, dict):
            return _Accessor(v)
        return v

    def __getitem__(self, k):
        return self._d.get(k)


def cfg():
    return _Accessor(get_config())
