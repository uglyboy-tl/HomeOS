"""存活检查：`/api/ready` 是唯一不认证的接口（容器 healthcheck 用）。"""

from fastapi import APIRouter

router = APIRouter(tags=["health"])


@router.get("/api/ready")
def ready():
    """健康检查：进程活着就 200，不认证。"""
    return {"ok": True}
