"""用量接口：按 provider 取额度窗口或账户余额。"""

import logging

from fastapi import APIRouter

from ..lib import health
from ..lib.errors import ApiError
from ..services import usage

log = logging.getLogger("homeos.usage")

NEEDS = ("usage",)
router = APIRouter(tags=["agent"], dependencies=health.deps("usage"))


@router.get("/api/agent/usage")
def api_usage(provider: str = "") -> dict:
    """按 provider 取用量：不传优先 opencode-go；kind 是 quota 或 balance。"""
    try:
        out = usage.fetch(provider)
    except usage.UnknownProvider as e:
        raise ApiError(400, "bad_input", str(e)) from e
    except usage.UsageError as e:
        log.warning("用量查询失败：%s", e)
        raise health.failing("usage", e) from e
    health.note("usage", True)
    return out
