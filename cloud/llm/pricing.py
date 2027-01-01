"""模型价格表与成本估算（USD / CNY），价格来自 ``cloud/model_prices.json`` 可编辑文件。

* 默认按 DeepSeek **高峰时段** 价格估算（最保守）；
* ``cache_hit_tok`` 支持缓存命中价；
* 汇率 ``USD_CNY_RATE`` 是估算常量，可用 ``.env`` 的 ``TRUSTLOGIC_USD_CNY_RATE`` 或价格文件覆盖。
"""
from __future__ import annotations

import json
from pathlib import Path

from cloud.env_utils import env_float, get_env

_CLOUD_DIR = Path(__file__).resolve().parents[1]
_PRICE_FILE = _CLOUD_DIR / "model_prices.json"
_LOCAL_OVERRIDE = _CLOUD_DIR / "model_prices.local.json"

USD_CNY_RATE = 7.2

_CACHE: dict[str, object] = {}


def _deep_merge(base: dict, extra: dict) -> None:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value


def load_prices(path: str | Path | None = None, *, use_cache: bool = True) -> dict:
    """读取价格表；``model_prices.local.json`` 与 ``TRUSTLOGIC_MODEL_PRICES_JSON`` 可覆盖。"""
    cache_key = f"prices:{path}"
    if use_cache and cache_key in _CACHE:
        return _CACHE[cache_key]  # type: ignore[return-value]
    target = Path(path) if path else _PRICE_FILE
    data: dict = {}
    for candidate in (target, _LOCAL_OVERRIDE):
        try:
            if not candidate.is_file():
                continue
            override = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        _deep_merge(data, override)
    env_path = get_env("TRUSTLOGIC_MODEL_PRICES_JSON")
    if env_path:
        try:
            _deep_merge(data, json.loads(Path(env_path).read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            pass
    if use_cache:
        _CACHE[cache_key] = data
    return data


def usd_cny_rate() -> float:
    """估算汇率（USD→CNY），``.env`` 的 ``TRUSTLOGIC_USD_CNY_RATE`` 可改。"""
    configured = env_float("TRUSTLOGIC_USD_CNY_RATE", 0.0)
    if configured > 0:
        return configured
    prices = load_prices()
    meta = prices.get("_meta", {}) if isinstance(prices, dict) else {}
    try:
        rate = float(meta.get("usd_cny_rate", USD_CNY_RATE))
    except (TypeError, ValueError):
        rate = USD_CNY_RATE
    return rate if rate > 0 else USD_CNY_RATE


def model_price(model: str, *, off_peak: bool = False) -> dict:
    """返回某模型的有效单价 dict（含 alias 解析与未知模型 fallback）。"""
    prices = load_prices()
    models = prices.get("models", {}) if isinstance(prices, dict) else {}
    entry = models.get(model) if isinstance(models, dict) else None
    seen: set[str] = set()
    while isinstance(entry, dict) and entry.get("alias_of") and entry["alias_of"] not in seen:
        seen.add(entry["alias_of"])
        nxt = models.get(entry["alias_of"])
        if not isinstance(nxt, dict):
            break
        merged = dict(nxt)
        merged.update({k: v for k, v in entry.items() if k != "alias_of"})
        entry = merged
    if not isinstance(entry, dict) or "input_cache_miss" not in entry:
        fallback = prices.get("fallback", {}) if isinstance(prices, dict) else {}
        entry = {
            "input_cache_miss": fallback.get("input_cache_miss", 0.30),
            "input_cache_hit": fallback.get("input_cache_hit", 0.01),
            "output": fallback.get("output", 1.20),
            "unknown": True,
        }
    if off_peak and isinstance(entry.get("off_peak"), dict):
        effective = dict(entry)
        effective.update(entry["off_peak"])
        return effective
    return entry


def estimate_cost_usd(model: str, tok_in: int, tok_out: int, cache_hit_tok: int = 0,
                      *, off_peak: bool = False) -> float:
    """估算一次调用的美元成本（USD / 1M tokens）。``cache_hit_tok`` 为命中缓存的输入 token 数。"""
    price = model_price(model or "", off_peak=off_peak)
    tok_in = max(0, int(tok_in or 0))
    tok_out = max(0, int(tok_out or 0))
    cache_hit_tok = max(0, min(int(cache_hit_tok or 0), tok_in))
    miss_tok = tok_in - cache_hit_tok
    miss_rate = float(price.get("input_cache_miss", 0.0) or 0.0)
    hit_rate = float(price.get("input_cache_hit", miss_rate) or 0.0)
    out_rate = float(price.get("output", 0.0) or 0.0)
    return round((miss_tok * miss_rate + cache_hit_tok * hit_rate + tok_out * out_rate) / 1_000_000.0, 8)


def estimate_cost_cny(model: str, tok_in: int, tok_out: int, cache_hit_tok: int = 0,
                      *, off_peak: bool = False) -> float:
    return round(estimate_cost_usd(model, tok_in, tok_out, cache_hit_tok, off_peak=off_peak) * usd_cny_rate(), 8)


def cost_bundle(model: str, tok_in: int, tok_out: int, cache_hit_tok: int = 0) -> dict:
    """给流水线记录用的成本字典（双币种 + 所用单价与汇率，便于论文审计）。"""
    price = model_price(model or "")
    usd = estimate_cost_usd(model, tok_in, tok_out, cache_hit_tok)
    return {
        "model": model,
        "cost_usd": round(usd, 8),
        "cost_cny": round(usd * usd_cny_rate(), 8),
        "usd_cny_rate": usd_cny_rate(),
        "unit_prices_usd_per_1m": {
            "input_cache_miss": float(price.get("input_cache_miss", 0.0) or 0.0),
            "input_cache_hit": float(price.get("input_cache_hit", 0.0) or 0.0),
            "output": float(price.get("output", 0.0) or 0.0),
        },
        "cache_hit_tokens": int(cache_hit_tok or 0),
    }


def price_table() -> dict:
    """价格表副本（供前端展示；不含任何密钥）。"""
    return load_prices(use_cache=False)
