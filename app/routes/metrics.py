"""硬件指标接口：按机器读 Beszel 指标（服务层见 services/metrics.py）。"""

import logging
from collections.abc import Callable

from fastapi import APIRouter

from ..lib import health
from ..lib.errors import ApiError
from ..services import metrics

NEEDS = ("metrics",)
router = APIRouter(tags=["metrics"], dependencies=health.deps("metrics"))
log = logging.getLogger("homeos.metrics")


def _call(fn: Callable[..., dict], *args: object) -> dict:
    """领域错误 → HTTP；顺手把这次调用的结果回写进可用性缓存。"""
    try:
        out = fn(*args)
    except metrics.UnknownSystem as e:
        log.warning("请求无效：%s", e)
        raise ApiError(400, "unknown_system", str(e)) from e
    except metrics.NoSample as e:
        log.warning("采样缺失：%s", e)
        raise ApiError(503, "unavailable", str(e)) from e
    except metrics.BeszelError as e:
        raise health.failing("metrics", e) from e
    health.note("metrics", True)
    return out


@router.get("/api/metrics")
def api_metrics(system: str | None = None) -> dict:
    """某台机器的指标（cpu/负载/内存/温度/磁盘/网络/uptime）。

    `system` 是机器目录里的 id，不传用默认机器；带 sampled_at/age/stale；不可用 503。"""
    return _call(metrics.snapshot, system)


@router.get("/api/metrics/systems")
def api_metric_systems() -> dict:
    """Beszel 机器目录（id/name）与当前默认机器 id；`/api/metrics?system=` 传这里的 id。"""
    return _call(metrics.catalog)
