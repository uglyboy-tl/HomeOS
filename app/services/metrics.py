"""NAS 指标：按 Beszel system id 取最新 1 分钟采样，压成页面要的几个数。

只读账号登录一次，token 留在进程内；401 说明过期，重登一次。"""

import logging
import re
from datetime import UTC, datetime

import httpx

from .. import config
from ..lib import health

log = logging.getLogger("homeos.metrics")

_TOKEN = {"value": ""}
_SYSTEM_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_SYSTEMS = "/api/collections/systems/records"
_STATS = "/api/collections/system_stats/records"
_LATEST = {"perPage": 1, "sort": "-created"}
STALE_AFTER = 180  # 3 个采样周期没更新就当陈旧


class BeszelError(RuntimeError):
    pass


class UnknownSystem(RuntimeError):
    pass


class NoSample(RuntimeError):
    pass


def _client() -> httpx.Client:
    return httpx.Client(base_url=config.BESZEL_URL, timeout=config.BESZEL_TIMEOUT)


def _login(c: httpx.Client) -> str:
    r = c.post(
        "/api/collections/users/auth-with-password",
        json={"identity": config.BESZEL_USER, "password": config.BESZEL_PASSWORD},
    )
    if r.status_code != 200:
        raise BeszelError(f"Beszel 登录失败（{r.status_code}）")
    return r.json()["token"]


def _get(c: httpx.Client, path: str, params: dict | None = None) -> dict:
    if not _TOKEN["value"]:
        _TOKEN["value"] = _login(c)
    r = c.get(path, params=params, headers={"Authorization": f"Bearer {_TOKEN['value']}"})
    if r.status_code == 401:
        _TOKEN["value"] = _login(c)
        r = c.get(path, params=params, headers={"Authorization": f"Bearer {_TOKEN['value']}"})
    if r.status_code != 200:
        raise BeszelError(f"Beszel 返回 {r.status_code}")
    return r.json()


def _items(payload: object, what: str) -> list:
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise BeszelError(f"Beszel {what} 返回格式不对")
    return items


def systems() -> list[dict]:
    """Beszel 里注册的机器目录（id/name）。"""
    try:
        with _client() as c:
            payload = _get(c, _SYSTEMS, {"perPage": 200, "sort": "name"})
    except httpx.HTTPError as e:
        raise BeszelError(f"Beszel 连不上：{type(e).__name__}") from e
    items = _items(payload, "机器目录")
    return [{"id": item["id"], "name": item.get("name") or item["id"]} for item in items]


def catalog() -> dict:
    """机器目录 + 当前默认机器 id。"""
    return {
        "default_system_id": config.BESZEL_DEFAULT_SYSTEM_ID.strip() or None,
        "systems": systems(),
    }


def _target(system_id: str | None) -> tuple[str, bool]:
    explicit = (system_id or "").strip()
    target = explicit or config.BESZEL_DEFAULT_SYSTEM_ID.strip()
    if not target:
        raise config.NotConfigured(
            "没指定机器：传 ?system=<id>，或在 config/homeos.yaml 配 beszel.default_system_id"
        )
    if not _SYSTEM_ID.fullmatch(target):
        if explicit:
            raise UnknownSystem(f"机器 id 格式不对：{target!r}")
        raise config.NotConfigured(f"beszel.default_system_id 格式不对：{target!r}")
    return target, bool(explicit)


def _resolve(c: httpx.Client, target: str, explicit: bool) -> dict:
    payload = _get(c, _SYSTEMS, {"filter": f"id='{target}'", "perPage": 1})
    found = _items(payload, "机器目录")
    if found:
        return found[0]
    if explicit:
        raise UnknownSystem(f"没有这台机器：{target}")
    raise config.NotConfigured(f"beszel.default_system_id 指向不存在的机器：{target}")


def _age_seconds(created: object) -> int | None:
    if not isinstance(created, str) or not created:
        return None
    try:
        at = datetime.fromisoformat(created.replace("Z", "+00:00"))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return max(0, int(datetime.now(UTC).timestamp() - at.timestamp()))


def _network(stats: dict) -> dict:
    """每项是 [发出速率, 接收速率, 累计…]；多网卡时取当前流量最大的那张。"""
    first: tuple[str, int | float, int | float] | None = None
    best: tuple[str, int | float, int | float] | None = None
    ni = stats.get("ni") or {}
    if not isinstance(ni, dict):
        return {"iface": "", "rx": 0, "tx": 0}
    for iface, pair in ni.items():
        if not isinstance(pair, (list, tuple)) or len(pair) < 2:
            continue
        tx, rx = pair[0], pair[1]
        if not isinstance(tx, (int, float)) or not isinstance(rx, (int, float)):
            continue
        candidate = (str(iface), tx, rx)
        if first is None:
            first = candidate
        if best is None or tx + rx > best[1] + best[2]:
            best = candidate
    iface, tx, rx = best or first or ("", 0, 0)
    return {"iface": iface, "rx": rx, "tx": tx}


def _shape(target: str, system: dict, sample: dict) -> dict:
    stats = sample["stats"]
    created = sample.get("created")
    age = _age_seconds(created)
    return {
        "system": {"id": target, "name": system.get("name") or target},
        "sampled_at": created,
        "age": age,
        "stale": age is None or age > STALE_AFTER,
        "cpu": stats.get("cpu"),
        "cores": len(stats.get("cpus") or []),
        "load": stats.get("la") or [],
        "mem": {"pct": stats.get("mp"), "used": stats.get("mu"), "total": stats.get("m")},
        "temp": (stats.get("t") or {}).get("cpu_thermal"),
        "disk": {"pct": stats.get("dp"), "used": stats.get("du"), "total": stats.get("d")},
        "net": _network(stats),
        "uptime": (system.get("info") or {}).get("u"),
    }


def snapshot(system_id: str | None = None) -> dict:
    target, explicit = _target(system_id)
    try:
        with _client() as c:
            system = _resolve(c, target, explicit)
            params = {**_LATEST, "filter": f"type='1m' && system='{target}'"}
            payload = _get(c, _STATS, params)
    except httpx.HTTPError as e:
        raise BeszelError(f"Beszel 连不上：{type(e).__name__}") from e
    latest = _items(payload, "采样")
    if not latest:
        raise NoSample(f"机器 {system.get('name') or target} 还没有 1m 采样")
    return _shape(target, system, latest[0])


def check_config() -> None:
    config.require("beszel.url", "beszel.user", "beszel.password")


def probe() -> None:
    """探一次完整读取：登录 + 列机器；不依赖默认机器。"""
    systems()


health.register("metrics", check=check_config, probe=probe)
