"""LLM provider 用量：opencode-go 给额度窗口，deepseek 给余额，key 读对应环境变量。"""

import math
import time

import httpx

from .. import config
from ..lib import health

DEFAULT_PROVIDER = "opencode-go"
# provider → 取 key 的环境变量名，同时是 config 上的属性名
ENV_KEYS = {"opencode-go": "OPENCODE_GO_API_KEY", "deepseek": "DEEPSEEK_API_KEY"}
WINDOWS = ("rolling", "weekly", "monthly")
OPENCODE_USAGE_URL = "https://opencode.ai/zen/go/v1/usage"
DEEPSEEK_BALANCE_URL = "https://api.deepseek.com/user/balance"


class UsageError(RuntimeError):
    """上游没给到预期的数据：连不上、非 200、响应缺字段。"""


class UnknownProvider(ValueError):
    """不认识这个 provider，或它没有实现用量来源。"""


def _key(name: str) -> str:
    env = ENV_KEYS[name]
    value = (getattr(config, env) or "").strip()
    if not value:
        raise config.NotConfigured(f"{name} 的用量需要环境变量 {env}")
    return value


def _get(provider: str, url: str, key: str, extra: dict | None = None) -> dict:
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json", **(extra or {})}
    try:
        resp = httpx.get(url, headers=headers, timeout=config.USAGE_TIMEOUT)
    except httpx.HTTPError as e:
        raise UsageError(f"{provider} 连不上：{type(e).__name__}") from e
    if resp.status_code != 200:
        raise UsageError(f"{provider} 返回 {resp.status_code}")
    try:
        body = resp.json()
    except ValueError as e:
        raise UsageError(f"{provider} 返回的不是 JSON") from e
    if not isinstance(body, dict):
        raise UsageError(f"{provider} 响应不是对象")
    return body


def _opencode_go(name: str, key: str) -> dict:
    extra = {"x-opencode-org-id": config.OPENCODE_ORG_ID} if config.OPENCODE_ORG_ID else {}
    usage = _get(name, OPENCODE_USAGE_URL, key, extra).get("usage")
    if not isinstance(usage, dict):
        raise UsageError(f"{name} 响应里没有 usage")
    windows = {}
    for window in WINDOWS:
        item = usage.get(window)
        if not isinstance(item, dict):
            continue
        percent = item.get("percent")
        if isinstance(percent, bool) or not isinstance(percent, (int, float)):
            raise UsageError(f"{name} 的 {window}.percent 不是数字")
        if not math.isfinite(percent):
            raise UsageError(f"{name} 的 {window}.percent 不是有限数")
        windows[window] = {
            "percent": percent,
            "status": str(item.get("status") or ""),
            "resets_at": str(item.get("resetsAt") or ""),
        }
    if not windows:
        raise UsageError(f"{name} 响应里没有已知的用量窗口")
    return {"kind": "quota", "quota": {"windows": windows}}


def _text(value) -> str:
    """上游金额可能是字符串也可能是数字：0 也要保留成 "0"，不能当假值丢掉。"""
    return "" if value is None else str(value)


def _deepseek(name: str, key: str) -> dict:
    body = _get(name, DEEPSEEK_BALANCE_URL, key)
    infos = body.get("balance_infos")
    if not isinstance(infos, list):
        raise UsageError(f"{name} 响应里没有 balance_infos")
    items = [
        {
            "currency": _text(info.get("currency")),
            "total": _text(info.get("total_balance")),
            "granted": _text(info.get("granted_balance")),
            "topped_up": _text(info.get("topped_up_balance")),
        }
        for info in infos
        if isinstance(info, dict)
    ]
    if not items:
        raise UsageError(f"{name} 的 balance_infos 里没有余额项")
    balance = {"available": bool(body.get("is_available")), "items": items}
    return {"kind": "balance", "balance": balance}


FETCHERS = {"opencode-go": _opencode_go, "deepseek": _deepseek}


def _has_key(name: str) -> bool:
    return bool((getattr(config, ENV_KEYS[name]) or "").strip())


def _default_provider() -> str:
    """默认 opencode-go；它的 key 没配但另一个配了，就用那个。"""
    if _has_key(DEFAULT_PROVIDER):
        return DEFAULT_PROVIDER
    return next((name for name in ENV_KEYS if _has_key(name)), DEFAULT_PROVIDER)


def fetch(provider: str | None = None) -> dict:
    """取一个 provider 的用量：未知/没有用量来源抛 UnknownProvider，缺 key 抛 NotConfigured。"""
    name = (provider or "").strip() or _default_provider()
    if name not in FETCHERS:
        known = "、".join(FETCHERS)
        raise UnknownProvider(f"{name} 没有用量来源；可用：{known}")
    key = _key(name)
    return {"provider": name, "checked_at": int(time.time()), **FETCHERS[name](name, key)}


def check_config() -> None:
    """静态：至少一个已实现 provider 的 key 环境变量配了。"""
    if any(_has_key(name) for name in ENV_KEYS):
        return
    envs = " 或 ".join(ENV_KEYS.values())
    raise config.NotConfigured(f"没有可查用量的 provider：需要 {envs}")


health.register("usage", check=check_config, cooldown=0)
