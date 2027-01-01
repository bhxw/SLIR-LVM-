"""零第三方依赖的 .env 解析、API Key 读取与密钥脱敏工具。

安全铁律（本文件是唯一实现点，所有模块必须复用它）：
1. API Key 只从环境变量或 ``trustlogic/.env`` 读取，绝不硬编码、绝不落盘到日志/数据库/指标。
2. 任何写日志、异常消息、metrics JSON 的字符串都必须先过 :func:`redact`。
3. ``.env`` 解析不覆盖已存在的环境变量（进程环境优先）。

支持的 ``.env`` 语法：``KEY=VALUE`` / ``export KEY=VALUE`` / ``KEY="VALUE"`` /
``KEY='VALUE'`` / ``#`` 整行注释 / 行尾 ``#`` 注释（引号内不截断）。
"""
from __future__ import annotations

import os
import re
from pathlib import Path

# 环境变量里出现这些名字的，一律视为敏感值并参与脱敏。
SENSITIVE_ENV_NAMES = (
    "DEEPSEEK_API_KEY",
    "DASHSCOPE_API_KEY",
    "TRUSTLOGIC_HMAC_KEY_HEX",
    "OPENAI_API_KEY",
    "ALIYUN_API_KEY",
    "ASR_API_KEY",
    "TTS_API_KEY",
)

# 常见 key 形态的兜底正则（即使环境变量被清空也能遮蔽误贴进文本的 key）。
_GENERIC_KEY_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"(?i)(authorization\s*:\s*bearer\s+)[A-Za-z0-9._\-~+/=]{8,}"),
    re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._\-~+/=]{12,}"),
    re.compile(r"(?i)(api[_-]?key\s*[=:]\s*)[\"']?[A-Za-z0-9._\-~+/=]{8,}[\"']?"),
)

REDACT_TOKEN = "***"


def project_root() -> Path:
    """``trustlogic/`` 目录（``cloud/`` 的上一级）。"""
    return Path(__file__).resolve().parents[1]


def dotenv_candidates() -> list[Path]:
    """按优先级返回可能存在的 ``.env`` 路径。"""
    root = project_root()
    return [
        Path(os.environ.get("TRUSTLOGIC_ENV_FILE", "")).expanduser() if os.environ.get("TRUSTLOGIC_ENV_FILE") else None,
        root / ".env",
        root / ".env.local",
        Path.cwd() / ".env",
        root.parent / ".env",
    ] if os.environ.get("TRUSTLOGIC_ENV_FILE") else [
        root / ".env",
        root / ".env.local",
        Path.cwd() / ".env",
        root.parent / ".env",
    ]


def parse_dotenv(text: str) -> dict[str, str]:
    """把 ``.env`` 文本解析成 dict（纯函数，便于单测）。"""
    out: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        value = value.strip()
        if value[:1] in ('"', "'"):
            quote = value[0]
            end = value.find(quote, 1)
            value = value[1:end] if end > 0 else value[1:]
        else:
            # 未加引号时允许行尾注释
            hash_pos = value.find(" #")
            if hash_pos >= 0:
                value = value[:hash_pos]
            value = value.strip()
        out[key] = value
    return out


_LOADED_ONCE: dict[str, object] = {}


def load_dotenv(path: str | os.PathLike | None = None, *, override: bool = False) -> dict[str, str]:
    """把 ``.env`` 载入 ``os.environ``（默认不覆盖已存在变量），返回实际生效的键值。"""
    cache_key = str(path)
    if path is None and "auto" in _LOADED_ONCE:
        return dict(_LOADED_ONCE["auto"])  # type: ignore[arg-type]
    paths = [Path(path)] if path is not None else [p for p in dotenv_candidates() if p is not None]
    applied: dict[str, str] = {}
    for candidate in paths:
        try:
            if not candidate.is_file():
                continue
            text = candidate.read_text(encoding="utf-8-sig")
        except OSError:
            continue
        for key, value in parse_dotenv(text).items():
            if override or key not in os.environ:
                if value == "":
                    continue
                os.environ[key] = value
                applied[key] = value
        if applied:
            break
    if path is None:
        _LOADED_ONCE["auto"] = dict(applied)
    _ = cache_key
    return applied


def get_env(name: str, default: str | None = None) -> str | None:
    """读环境变量，顺手按需加载 ``.env``（只加载一次）。"""
    value = os.environ.get(name)
    if value:
        return value
    if "auto" not in _LOADED_ONCE:
        load_dotenv()
    value = os.environ.get(name)
    return value if value else default


def require_env(name: str) -> str:
    """取必需环境变量，缺失时抛 :class:`MissingApiKeyError`（消息里只有变量名，没有值）。"""
    value = get_env(name)
    if not value:
        raise MissingApiKeyError(name)
    return value


class MissingApiKeyError(RuntimeError):
    """缺少必需的环境变量（消息只包含变量名）。"""

    def __init__(self, name: str):
        self.name = name
        super().__init__(
            f"缺少环境变量 {name}：请把它写入 trustlogic/.env（KEY=VALUE），或先导出到环境变量。"
        )


def get_api_key(provider: str) -> str | None:
    """按 provider 名取 key：deepseek→DEEPSEEK_API_KEY，dashscope/qwen→DASHSCOPE_API_KEY。"""
    p = (provider or "").strip().lower()
    if p in ("deepseek", "ds"):
        return get_env("DEEPSEEK_API_KEY")
    if p in ("dashscope", "qwen", "bailian", "aliyun"):
        return get_env("DASHSCOPE_API_KEY")
    return get_env(f"{p.upper()}_API_KEY")


def key_env_name(provider: str) -> str:
    p = (provider or "").strip().lower()
    if p in ("deepseek", "ds"):
        return "DEEPSEEK_API_KEY"
    if p in ("dashscope", "qwen", "bailian", "aliyun"):
        return "DASHSCOPE_API_KEY"
    return f"{p.upper()}_API_KEY"


def _secrets() -> list[str]:
    """当前可见的敏感值列表（含 .env 加载后的值），按长度降序避免前缀替换。"""
    load_dotenv()
    found: list[str] = []
    for name in SENSITIVE_ENV_NAMES:
        value = os.environ.get(name)
        if value and len(value) >= 4:
            found.append(value)
            # HMAC key 可能是 hex，日志里出现大写/小写都该遮蔽
            if name.endswith("_HEX"):
                found.append(value.lower())
                found.append(value.upper())
    for name, value in os.environ.items():
        if any(tok in name.upper() for tok in ("API_KEY", "TOKEN", "SECRET")) and value and len(value) >= 8:
            found.append(value)
    # 去重、长值优先，避免短值先替换破坏长值匹配
    return sorted(set(found), key=len, reverse=True)


def redact(text: object) -> str:
    """把文本里的 API Key / Authorization 头替换成 ``***``（幂等、可用于任意对象）。"""
    if text is None:
        return ""
    s = text if isinstance(text, str) else str(text)
    if not s:
        return s
    for secret in _secrets():
        if secret and secret in s:
            s = s.replace(secret, REDACT_TOKEN)
    for pattern in _GENERIC_KEY_PATTERNS:
        s = pattern.sub(lambda m: (m.group(1) if m.lastindex and m.lastindex >= 1 else "") + REDACT_TOKEN, s)
    return s


def redact_obj(obj: object) -> object:
    """递归脱敏 dict/list/str（用于事件、job 结果、metrics 落盘前）。"""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, bytes):
        return f"<{len(obj)} bytes>"
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v) for v in obj]
    return obj


def mask_key(key: str | None) -> str:
    """把 key 变成 ``sk-****abcd`` 形式用于界面提示（绝不返回可用于认证的完整值）。"""
    if not key:
        return ""
    if len(key) <= 8:
        return REDACT_TOKEN
    return f"{key[:3]}{REDACT_TOKEN}{key[-4:]}"


def env_bool(name: str, default: bool = False) -> bool:
    value = get_env(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def env_float(name: str, default: float) -> float:
    value = get_env(name)
    try:
        return float(value) if value else default
    except (TypeError, ValueError):
        return default


def env_int(name: str, default: int) -> int:
    value = get_env(name)
    try:
        return int(value) if value else default
    except (TypeError, ValueError):
        return default
