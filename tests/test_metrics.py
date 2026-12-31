"""硬件指标：机器选择、字段映射、token 过期重登、Beszel 不可用时的错误。"""

from datetime import UTC, datetime

import httpx
import pytest

from app import config
from app.services import metrics

# Beszel 的 `system_stats.stats` 字段长这样（缩写就是上游的名字，别“翻译”）
SAMPLE = {
    "cpu": 14.42,
    "cpus": [10, 20, 30, 40],
    "la": [0.84, 0.8, 0.74],
    "m": 7.65,
    "mu": 4.49,
    "mp": 58.77,
    "d": 97.87,
    "du": 22.42,
    "dp": 24.15,
    "t": {"cpu_thermal": 45.28},
    "ni": {"eth0": [20640, 5955, 130196064581, 123370396546]},
}
SYSTEM = {"id": "s1", "name": "nas", "info": {"u": 2675579}}


class _Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


class FakeBeszel:
    """按脚本回包；脚本项是 (status, payload)，或要抛的异常。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def _next(self, call):
        self.calls.append(call)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return _Resp(*item)

    def post(self, path, json=None):
        return self._next(("POST", path))

    def get(self, path, params=None, headers=None):
        return self._next(("GET", path, headers, params))


@pytest.fixture
def beszel(monkeypatch):
    monkeypatch.setattr(config, "BESZEL_USER", "homeos@local")
    monkeypatch.setattr(config, "BESZEL_PASSWORD", "pw")
    monkeypatch.setattr(config, "BESZEL_DEFAULT_SYSTEM_ID", "")
    metrics._TOKEN["value"] = ""
    made = {}

    def install(*script):
        made["client"] = FakeBeszel(script)
        monkeypatch.setattr(metrics.httpx, "Client", lambda **_: made["client"])
        return made["client"]

    return install


def test_maps_latest_sample_of_requested_system(beszel):
    created = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    c = beszel(
        (200, {"token": "t1"}),
        (200, {"items": [SYSTEM]}),
        (200, {"items": [{"stats": SAMPLE, "created": created}]}),
    )
    got = metrics.snapshot("s1")
    assert got.pop("age") in range(0, 5)
    assert got == {
        "system": {"id": "s1", "name": "nas"},
        "sampled_at": created,
        "stale": False,
        "cpu": 14.42,
        "cores": 4,
        "load": [0.84, 0.8, 0.74],
        "mem": {"pct": 58.77, "used": 4.49, "total": 7.65},
        "temp": 45.28,
        "disk": {"pct": 24.15, "used": 22.42, "total": 97.87},
        "net": {"iface": "eth0", "rx": 5955, "tx": 20640},
        "uptime": 2675579,
    }
    assert c.calls[1][2]["Authorization"] == "Bearer t1"
    assert c.calls[1][3]["filter"] == "id='s1'"
    assert c.calls[2][3]["filter"] == "type='1m' && system='s1'"


def test_old_or_missing_sample_is_marked_stale(beszel):
    beszel(
        (200, {"token": "t1"}),
        (200, {"items": [SYSTEM]}),
        (200, {"items": [{"stats": SAMPLE, "created": "2020-01-01T00:00:00Z"}]}),
    )
    got = metrics.snapshot("s1")
    assert got["stale"] is True and got["age"] > metrics.STALE_AFTER
    metrics._TOKEN["value"] = ""
    beszel(
        (200, {"token": "t1"}),
        (200, {"items": [SYSTEM]}),
        (200, {"items": [{"stats": SAMPLE}]}),
    )
    got = metrics.snapshot("s1")
    assert got["stale"] is True and got["age"] is None


def test_picks_busiest_network_interface(beszel):
    busy = {**SAMPLE, "ni": {"lo": [1, 2, 0, 0], "eth0": [200, 100, 0, 0]}}
    beszel(
        (200, {"token": "t1"}),
        (200, {"items": [SYSTEM]}),
        (200, {"items": [{"stats": busy, "created": datetime.now(UTC).isoformat()}]}),
    )
    assert metrics.snapshot("s1")["net"] == {"iface": "eth0", "rx": 100, "tx": 200}


def test_zero_traffic_falls_back_to_first_interface(beszel):
    idle = {**SAMPLE, "ni": {"lo": [0, 0], "eth0": [0, 0]}}
    beszel(
        (200, {"token": "t1"}),
        (200, {"items": [SYSTEM]}),
        (200, {"items": [{"stats": idle, "created": datetime.now(UTC).isoformat()}]}),
    )
    assert metrics.snapshot("s1")["net"] == {"iface": "lo", "rx": 0, "tx": 0}


def test_uses_default_system_when_param_omitted(beszel, monkeypatch):
    monkeypatch.setattr(config, "BESZEL_DEFAULT_SYSTEM_ID", "s1")
    beszel(
        (200, {"token": "t1"}),
        (200, {"items": [SYSTEM]}),
        (200, {"items": [{"stats": SAMPLE}]}),
    )
    assert metrics.snapshot()["system"]["id"] == "s1"


def test_missing_system_and_default_is_not_configured(beszel):
    beszel()  # 不该发起任何网络调用
    with pytest.raises(config.NotConfigured, match="default_system_id"):
        metrics.snapshot()


def test_unknown_explicit_system(beszel):
    beszel((200, {"token": "t1"}), (200, {"items": []}))
    with pytest.raises(metrics.UnknownSystem, match="没有这台机器"):
        metrics.snapshot("nope")


def test_invalid_system_id_is_rejected_before_filter(beszel):
    beszel()  # 不该发起任何网络调用
    with pytest.raises(metrics.UnknownSystem, match="格式不对"):
        metrics.snapshot("x' || true")


def test_missing_default_system_is_not_configured(beszel, monkeypatch):
    monkeypatch.setattr(config, "BESZEL_DEFAULT_SYSTEM_ID", "s1")
    beszel((200, {"token": "t1"}), (200, {"items": []}))
    with pytest.raises(config.NotConfigured, match="不存在的机器"):
        metrics.snapshot()


def test_no_sample_for_system_is_a_no_sample(beszel):
    beszel(
        (200, {"token": "t1"}),
        (200, {"items": [SYSTEM]}),
        (200, {"items": []}),
    )
    with pytest.raises(metrics.NoSample, match="还没有 1m 采样"):
        metrics.snapshot("s1")


def test_malformed_items_is_a_beszel_error(beszel):
    beszel((200, {"token": "t1"}), (200, {"bad": []}))
    with pytest.raises(metrics.BeszelError, match="格式不对"):
        metrics.systems()


def test_relogins_once_when_token_expired(beszel):
    c = beszel(
        (200, {"token": "t1"}),
        (401, {}),
        (200, {"token": "t2"}),
        (200, {"items": [SYSTEM]}),
        (200, {"items": [{"stats": SAMPLE}]}),
    )
    assert metrics.snapshot("s1")["cpu"] == 14.42
    assert c.calls[-1][2]["Authorization"] == "Bearer t2"


def test_systems_catalog(beszel):
    beszel((200, {"token": "t1"}), (200, {"items": [SYSTEM, {"id": "s2"}]}))
    assert metrics.systems() == [
        {"id": "s1", "name": "nas"},
        {"id": "s2", "name": "s2"},
    ]


def test_catalog_strips_whitespace_default(monkeypatch):
    monkeypatch.setattr(config, "BESZEL_DEFAULT_SYSTEM_ID", "   ")
    monkeypatch.setattr(metrics, "systems", lambda: [])
    assert metrics.catalog()["default_system_id"] is None


def test_unreachable_beszel_is_a_beszel_error(beszel):
    beszel(httpx.ConnectError("boom"))
    with pytest.raises(metrics.BeszelError, match="连不上"):
        metrics.snapshot("s1")


def test_probe_does_not_need_default_system(beszel):
    beszel((200, {"token": "t1"}), (200, {"items": [SYSTEM]}))
    metrics.probe()  # 没配 default_system_id 也能判上游可达，且不要求有 1m 采样


def test_route_needs_beszel_credentials(monkeypatch):
    """缺配置在路由依赖上就被挡掉，不用等到连 Beszel。"""
    monkeypatch.setattr(config, "BESZEL_USER", "")
    with pytest.raises(config.NotConfigured, match="beszel.user"):
        config.require("beszel.url", "beszel.user", "beszel.password")


def test_route_reports_503_when_beszel_down(monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import create_app

    def boom(*_):
        raise metrics.BeszelError("Beszel 连不上：ConnectError")

    monkeypatch.setattr(metrics, "snapshot", boom)
    r = TestClient(create_app()).get("/api/metrics")
    assert r.status_code == 503
    assert "连不上" in r.json()["error"]["message"]


def test_route_no_sample_does_not_cool_whole_capability(monkeypatch):
    from fastapi.testclient import TestClient

    from app.lib import health
    from app.main import create_app

    def missing(_system=None):
        raise metrics.NoSample("机器 nas 还没有 1m 采样")

    monkeypatch.setattr(metrics, "snapshot", missing)
    r = TestClient(create_app()).get("/api/metrics")
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "unavailable"
    assert health.get("metrics")["ok"] is True


def test_route_reports_unknown_system(monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import create_app

    def unknown(_system=None):
        raise metrics.UnknownSystem("没有这台机器：nope")

    monkeypatch.setattr(metrics, "snapshot", unknown)
    r = TestClient(create_app()).get("/api/metrics", params={"system": "nope"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "unknown_system"


def test_route_missing_default_is_503_not_configured(beszel):
    from fastapi.testclient import TestClient

    from app.main import create_app

    beszel()
    r = TestClient(create_app()).get("/api/metrics")
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "not_configured"


def test_route_lists_systems(monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.setattr(config, "BESZEL_DEFAULT_SYSTEM_ID", "s1")
    monkeypatch.setattr(metrics, "systems", lambda: [{"id": "s1", "name": "nas"}])
    r = TestClient(create_app()).get("/api/metrics/systems")
    assert r.status_code == 200
    assert r.json() == {
        "default_system_id": "s1",
        "systems": [{"id": "s1", "name": "nas"}],
    }


def test_systems_route_reports_503_when_beszel_down(monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import create_app

    def boom():
        raise metrics.BeszelError("Beszel 连不上：ConnectError")

    monkeypatch.setattr(metrics, "systems", boom)
    r = TestClient(create_app()).get("/api/metrics/systems")
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "unavailable"
