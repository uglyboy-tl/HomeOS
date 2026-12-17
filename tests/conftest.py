"""测试共同环境：本机开发默认值、假 pi、临时配置目录。

外部服务默认给一套"已配置"的假值，否则路由上的 `config.require()` 会先把请求挡成 503；
要测"没配置"的用例自己把它们置空。
"""

import contextlib
import os
import shutil
import socket
import tempfile
import warnings
from pathlib import Path

import pytest

# 这条警告在 import starlette.testclient 时就发，早于 pytest 装 ini 里的 filterwarnings
warnings.filterwarnings(
    "ignore",
    message="Using `httpx` with `starlette.testclient` is deprecated",
    category=UserWarning,
)

# 装配期要按配置决定挂不挂路由（health.reason），所以这套"全配齐"的配置
# 必须在 import app.main 之前就位；之后的用例只能关运行期（503），关不掉路由。
AGENTS_YAML = """
- id: chat
  label: 聊天
  hint: 聊天模式
  thinking: "off"
  tools: []
  prompt: 你只说话。
- id: design
  label: 改页面
  hint: 改页面模式
  thinking: low
  tools: [read, write]
  prompt: 你改页面。
"""

MIJIA_YAML = 'rooms:\n  客厅:\n    灯: {did: "1001", prop: "on"}\ntts: {did: "9001"}\n'

# 这一份就是唯一来源：装配期与用例都读它，别再抄一份到 monkeypatch 里
SERVICES_YAML = """
gotify: {url: "http://gotify", token: "gtfy-test"}
beszel: {url: "http://beszel", user: "user@test", password: "pw"}
mpd: {host: "127.0.0.1", port: 6600}
azure_asr: {endpoint: "asr.example", api_key: "asr-key", lang: "zh-CN"}
"""


# provider 与真实配置同构：usage 能力要看 opencode-go / deepseek 的 key 解析得出来
PI_MODELS_JSON = """{
  "providers": {
    "opencode-go": {
      "baseUrl": "https://opencode.ai/zen/go/v1",
      "api": "openai-completions",
      "apiKey": "${OPENCODE_GO_API_KEY}",
      "models": [{"id": "deepseek-v4.1-flash", "name": "deepseek-v4.1-flash"}]
    },
    "deepseek": {
      "baseUrl": "https://api.deepseek.com",
      "api": "openai-completions",
      "apiKey": "${DEEPSEEK_API_KEY}",
      "models": [{"id": "deepseek-flash", "name": "DeepSeek V4.1 Flash"}]
    },
    "agnes": {
      "baseUrl": "https://api.agnes-ai.cn/v1",
      "api": "openai-completions",
      "apiKey": "${AGNES_API_KEY}",
      "models": [{"id": "agnes-3.0-flash", "name": "Agnes 3.0 Flash"}]
    }
  }
}
"""


def write_agent_config(root: Path) -> None:
    """一套能过静态检查的 config/（模式表 + pi 的两个 json）。"""
    root.mkdir(parents=True, exist_ok=True)
    (root / "agents.yaml").write_text(AGENTS_YAML, encoding="utf-8")
    (root / "APPEND_SYSTEM.md").write_text("公共前缀。", encoding="utf-8")
    (root / "pi-settings.json").write_text(
        '{"defaultProvider": "fake", "defaultModel": "fake-1", "defaultThinkingLevel": "off"}',
        encoding="utf-8",
    )
    (root / "pi-models.json").write_text(PI_MODELS_JSON, encoding="utf-8")


def write_fake_pi(root: Path) -> Path:
    fake = root / "fake_pi"
    shutil.copy(Path(__file__).parent / "fakes" / "fake_pi.py", fake)
    fake.chmod(0o755)
    return fake


# 能力是 import 期装配的（health.reason）：所以"全配齐"必须先于 import app.main，
# 否则整套路由被当成没配好而永远不挂。之后的用例只能关运行期（503），关不掉路由。
_BOOT = Path(tempfile.mkdtemp(prefix="homeos-boot-"))
write_agent_config(_BOOT)
(_BOOT / "mijia.yaml").write_text(MIJIA_YAML, encoding="utf-8")
(_BOOT / "homeos.yaml").write_text(SERVICES_YAML, encoding="utf-8")
os.environ["HOMEOS_CONFIG_DIR"] = str(_BOOT)
os.environ["HOMEOS_PI_BIN"] = str(write_fake_pi(_BOOT))
os.environ.pop("HOMEOS_PI_EXTENSIONS", None)
# usage 能力在装配期就要解析出 key：测试用自己的值，不碰真实密钥
for _env in ("OPENCODE_GO_API_KEY", "DEEPSEEK_API_KEY", "AGNES_API_KEY"):
    os.environ[_env] = "test-" + _env.lower().replace("_", "-")

from fastapi.testclient import TestClient  # noqa: E402

from app import config  # noqa: E402
from app.main import app  # noqa: E402
from tests.fakes.clock import Clock  # noqa: E402

LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", ""}


@pytest.fixture(autouse=True)
def _dev_defaults(monkeypatch):
    monkeypatch.setattr(config, "DEV", True)
    monkeypatch.setattr(config, "TOKEN", "")
    monkeypatch.setattr(config, "SPEECH_QUIET", None)  # 跟着钟点走，不锁住会让用例结果随时间变
    # 各服务地址由 SERVICES_YAML 在 import 期读进 config；用例要"没配"自己 patch 空


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch, tmp_path):
    """进程内共享的状态（健康缓存、会话、米家缓存）每个用例前清干净。"""
    from app.lib import health
    from app.services import mijia
    from app.services.agent import modes
    from app.services.agent.runtime import reset_cache

    health.reset()
    reset_cache()
    modes.reset_cache()
    monkeypatch.setattr(mijia, "_api", None)
    monkeypatch.setattr(mijia, "_dirty", False)
    monkeypatch.setattr(mijia, "_disk", {})
    monkeypatch.setattr(mijia, "_devices", {})
    monkeypatch.setattr(mijia, "_table_cache", None)
    monkeypatch.setattr(mijia, "CACHE_FILE", tmp_path / "mijia" / "state.json")
    monkeypatch.setattr(config, "M3U_DIR", tmp_path / "playlists")


@pytest.fixture(autouse=True)
def _sandbox(monkeypatch, tmp_path):
    """不出网、不写仓库、不起真 pi：越界就断言失败，要例外自己 patch。"""
    monkeypatch.chdir(tmp_path)
    real_connect = socket.socket.connect

    def guarded(sock, address):
        if isinstance(address, tuple) and address[0] not in LOCAL_HOSTS:
            raise AssertionError(f"测试里不许连 {address}（要用例自己 patch 掉这个出口）")
        return real_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", guarded)


@pytest.fixture
def clock(monkeypatch) -> Clock:
    """把 app 里所有用时间的模块换成可控时钟。"""
    import importlib

    from app.lib import health
    from app.routes import agent as agent_routes
    from app.services import asr, mijia, mpd

    ticking = Clock()
    modules = [health, mijia, mpd, asr, agent_routes]
    modules.append(importlib.import_module("app.services.agent.runtime"))
    for module in modules:
        monkeypatch.setattr(module, "time", ticking)
    return ticking


@pytest.fixture(autouse=True)
def _session_dir(tmp_path_factory, monkeypatch):
    """会话落盘目录指到临时目录：不让测试写真正的 /data/sessions。"""
    monkeypatch.setattr(config, "PI_SESSION_DIR", tmp_path_factory.mktemp("sessions"))


@pytest.fixture(autouse=True)
def _no_side_effects(monkeypatch, tmp_path):
    """默认不外呼：真米家账号在开发机上时，跑测试会让音箱突然说话。要测就自己换掉这两个构造器。"""
    from app.services import mijia

    def denied(*_args, **_kwargs):
        raise AssertionError("测试里不连米家云（需要时 patch mijia.mijiaAPI / mijiaDevice）")

    monkeypatch.setattr(mijia, "mijiaAPI", denied)
    monkeypatch.setattr(mijia, "mijiaDevice", denied)
    auth = tmp_path / "miauth" / "auth.json"
    auth.parent.mkdir()
    auth.write_text("{}", encoding="utf-8")  # 默认"已登录"，测"没登录"自己删掉它
    monkeypatch.setattr(mijia, "AUTH_FILE", auth)


@pytest.fixture(autouse=True)
def _no_leaked_pi(monkeypatch):
    """漏掉 close() 的 RpcClient 会留下子进程和 asyncio 警告：当断言失败处理。"""
    from app.services.agent import rpc

    live: set = set()
    real_init, real_close = rpc.RpcClient.__init__, rpc.RpcClient.close

    def init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        live.add(self)

    async def close(self):
        try:
            await real_close(self)
        finally:
            live.discard(self)

    monkeypatch.setattr(rpc.RpcClient, "__init__", init)
    monkeypatch.setattr(rpc.RpcClient, "close", close)
    yield
    leaked = [client for client in live if client.alive]
    for client in leaked:
        with contextlib.suppress(Exception):  # 清理失败不该盖住真正的断言
            client.kill()
    assert not leaked, f"这些 pi 客户端没关：{[client.pid for client in leaked]}"


@pytest.fixture
def client() -> TestClient:
    """不跑 lifespan 的裸客户端：只测 HTTP 语义时用它（要生命周期就自己 with）。"""
    return TestClient(app)


@pytest.fixture(autouse=True)
def _agent_env(tmp_path, monkeypatch):
    """默认就有一套临时 config/ 与假 pi：任何用例都不会碰到真配置、起真 pi。"""
    from app.lib import shutdown
    from app.services.agent import modes

    root = tmp_path / "agent-config"
    write_agent_config(root)
    fake = write_fake_pi(tmp_path)

    # 这几份在 import 时就绑定到仓库 config/ 了：不指过来，用例会依赖开发者本地内容
    mijia = tmp_path / "mijia.yaml"
    # 带 tts：没它 speech 能力不成立，/api/speech 会整块不挂（测"没配"的用例自己删）
    mijia.write_text(MIJIA_YAML, encoding="utf-8")
    services = tmp_path / "homeos.yaml"
    services.write_text("{}\n", encoding="utf-8")

    monkeypatch.setattr(config, "CONFIG_DIR", root)
    monkeypatch.setattr(config, "MIJIA_CONFIG", mijia)
    monkeypatch.setattr(config, "SERVICES_CONFIG", services)
    monkeypatch.setattr(config, "TOKEN_FILE", tmp_path / "没有这个令牌文件")
    monkeypatch.setattr(config, "PI_BIN", str(fake))
    monkeypatch.setattr(config, "PI_EXTENSIONS", [])
    monkeypatch.setattr(config, "PI_AGENT_DIR", tmp_path / "agent")
    (tmp_path / "agent").mkdir()
    shutdown.stop_event.clear()
    modes.reset_cache()
    yield root
    modes.reset_cache()


@pytest.fixture
def repo_root() -> Path:
    """仓库根：某些用例要读真实的 config/ 文件。"""
    return Path(__file__).resolve().parents[1]


@pytest.fixture
def agent_config(_agent_env):
    return _agent_env


@pytest.fixture
def fake_pi(_agent_env) -> Path:
    return Path(config.PI_BIN)
