"""应用装配：路由、异常处理、安全头、lifespan。没有业务逻辑。"""

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI

from . import config
from .lib import errors, headers, health, logs, shutdown
from .lib.security import local_or_token
from .routes import agent, asr, info, metrics, mijia, mpd, notify, pages, ready, speech, usage
from .services import agent as agent_service

log = logging.getLogger("homeos")

TAGS = [
    {"name": "info", "description": "描述与诊断：只报事实，不执行能力"},
    {"name": "mijia", "description": "设备值与开关"},
    {"name": "speech", "description": "让音箱念一句"},
    {"name": "asr", "description": "语音识别（整段音频）"},
    {"name": "mpd", "description": "播放控制与曲库"},
    {"name": "notify", "description": "推一条 Gotify 通知"},
    {"name": "metrics", "description": "机器指标（Beszel）"},
    {"name": "agent", "description": "助手的一次性补全与会话"},
    {"name": "health", "description": "存活检查"},
]

# 认证边界：API 一组挂 local_or_token（容器内只读免令牌，其余要令牌）；页面自己种 cookie
# 每个模块自己的 NEEDS 声明它依赖哪些能力：配置不成立就整组不挂（404），不是请求时才 503
API_MODULES = (info, mijia, speech, mpd, notify, metrics, asr, agent, usage)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    shutdown.stop_event.clear()
    await agent_service.runtime.startup()  # 只做静态校验与 pi 探测，毫秒级
    # 米家登录要 1 秒、Beszel/Gotify 要网络：探测放后台，别拦服务启动
    probes = asyncio.create_task(health.startup())
    try:
        yield
    finally:
        probes.cancel()  # 先让 SSE 生成器退出，再关 pi 进程
        with contextlib.suppress(asyncio.CancelledError):
            await probes
        shutdown.stop_event.set()
        await agent_service.runtime.aclose()


def _install_handlers(app: FastAPI) -> None:
    errors.install(app)  # 统一 {"error": {code, message}}
    agent.install_error_handlers(app)  # 未知模式 / 忙 / 崩溃等 agent 自己的错误码


def _record_disabled(app: FastAPI, module) -> dict[str, str]:
    """模块依赖的能力逐个看，不可用的都记进 app.state.disabled（页面与 /info 共用）。"""
    added = {}
    for name in module.NEEDS:
        missing = health.reason(name)
        if missing:
            app.state.disabled[name] = missing
            added[name] = missing
    return added


def _install_routers(app: FastAPI) -> None:
    api = APIRouter(dependencies=[Depends(local_or_token)])
    for module in API_MODULES:
        added = _record_disabled(app, module)
        if added:
            # 只看配置在不在：改好配置重启就有了，不必让每个请求各碰一次 503
            log.warning("不挂 %s 的接口：%s", module.router.tags, added)
            continue
        api.include_router(module.router)
    app.include_router(ready.router)
    app.include_router(api)
    app.include_router(pages.router)  # 兜底：/{name} 是宽匹配，必须在最后

    # 容器自己的进程（含 agent）读得到接口说明，外部仍要令牌
    @app.get("/api/openapi.json", dependencies=[Depends(local_or_token)], include_in_schema=False)
    def api_openapi(path: str = "") -> dict:
        """接口清单：只含 /api/ 下的路径；给 `path` 就只回那一段，不给会回整份 2.3 万字符。"""
        spec = app.openapi()
        paths = {name: ops for name, ops in spec["paths"].items() if name.startswith("/api/")}
        if path:
            if path not in paths:
                raise errors.ApiError(404, "not_found", f"没有这个接口：{path}")
            paths = {path: paths[path]}
        return {**spec, "paths": paths}


def create_app() -> FastAPI:
    logs.setup()
    app = FastAPI(
        title="homeos",
        docs_url="/_docs" if config.DEV else None,
        openapi_url="/_openapi.json" if config.DEV else None,
        redoc_url=None,
        lifespan=lifespan,
        openapi_tags=TAGS,
    )
    # 能力名 → 原因：只有装配时被丢弃的，运行期失败留在 capabilities；页面与 /info 都读它
    app.state.disabled = {}
    app.add_middleware(headers.SecurityHeaders)
    _install_handlers(app)
    _install_routers(app)
    if not config.TOKEN:
        log.warning(
            "未配置 server.token：%s",
            "接口放行（DEV）" if config.DEV else "接口需令牌（生产）",
        )
    return app


app = create_app()
