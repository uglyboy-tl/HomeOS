"""用量：provider 选择、opencode-go 额度窗口、deepseek 余额、错误分支。"""

import httpx
import pytest
from fastapi.testclient import TestClient

from app import config
from app.main import create_app
from app.services import usage


class _Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


@pytest.fixture
def upstream(monkeypatch):
    """按顺序回包；每项是 _Resp 或要抛的异常。返回 (calls, install)。"""
    calls = []

    def install(*script):
        script = list(script)

        def fake_get(url, headers=None, timeout=None):
            calls.append({"url": url, "headers": headers, "timeout": timeout})
            item = script.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        monkeypatch.setattr(usage.httpx, "get", fake_get)
        return calls

    return install


OPENCODE_BODY = {
    "usage": {
        "rolling": {"percent": 43.2, "status": "ok", "resetsAt": "2026-12-17T04:00:00Z"},
        "weekly": {"percent": 12.0, "status": "ok", "resetsAt": "2026-12-20T00:00:00Z"},
        "monthly": {"percent": 68.5, "status": "rate-limited", "resetsAt": "2027-01-01T00:00:00Z"},
        "unknown": {"percent": 1, "status": "ok"},
    }
}

DEEPSEEK_BODY = {
    "is_available": True,
    "balance_infos": [
        {
            "currency": "CNY",
            "total_balance": "110.00",
            "granted_balance": "10.00",
            "topped_up_balance": "100.00",
        }
    ],
}


def test_opencode_quota_windows(upstream):
    calls = upstream(_Resp(200, OPENCODE_BODY))
    got = usage.fetch("opencode-go")
    assert got["provider"] == "opencode-go"
    assert got["kind"] == "quota"
    assert isinstance(got["checked_at"], int)
    assert got["quota"]["windows"] == {
        "rolling": {"percent": 43.2, "status": "ok", "resets_at": "2026-12-17T04:00:00Z"},
        "weekly": {"percent": 12.0, "status": "ok", "resets_at": "2026-12-20T00:00:00Z"},
        "monthly": {"percent": 68.5, "status": "rate-limited", "resets_at": "2027-01-01T00:00:00Z"},
    }
    assert calls[0]["url"] == "https://opencode.ai/zen/go/v1/usage"
    assert calls[0]["headers"]["Authorization"] == "Bearer test-opencode-go-api-key"


def test_opencode_org_header_only_when_set(upstream, monkeypatch):
    monkeypatch.setattr(config, "OPENCODE_ORG_ID", "org-1")
    calls = upstream(_Resp(200, OPENCODE_BODY))
    usage.fetch("opencode-go")
    assert calls[0]["headers"]["x-opencode-org-id"] == "org-1"


def test_deepseek_balance(upstream):
    calls = upstream(_Resp(200, DEEPSEEK_BODY))
    got = usage.fetch("deepseek")
    assert got["kind"] == "balance"
    assert got["balance"] == {
        "available": True,
        "items": [
            {"currency": "CNY", "total": "110.00", "granted": "10.00", "topped_up": "100.00"}
        ],
    }
    # 余额在 origin 下，不在 /v1 里
    assert calls[0]["url"] == "https://api.deepseek.com/user/balance"
    assert calls[0]["headers"]["Authorization"] == "Bearer test-deepseek-api-key"


def test_default_provider_is_opencode_go(upstream):
    upstream(_Resp(200, OPENCODE_BODY), _Resp(200, OPENCODE_BODY))
    assert usage.fetch()["provider"] == "opencode-go"
    assert usage.fetch("")["provider"] == "opencode-go"


def test_default_falls_back_to_the_configured_provider(upstream, monkeypatch):
    monkeypatch.setattr(config, "OPENCODE_GO_API_KEY", "")
    upstream(_Resp(200, DEEPSEEK_BODY))
    assert usage.fetch()["provider"] == "deepseek"


def test_non_finite_percent_is_rejected(upstream):
    body = {"usage": {"rolling": {"percent": float("nan"), "status": "ok"}}}
    upstream(_Resp(200, body))
    with pytest.raises(usage.UsageError, match="不是有限数"):
        usage.fetch("opencode-go")


def test_empty_balance_infos_is_rejected(upstream):
    upstream(_Resp(200, {"is_available": True, "balance_infos": []}))
    with pytest.raises(usage.UsageError, match="没有余额项"):
        usage.fetch("deepseek")


def test_numeric_zero_balance_is_kept(upstream):
    body = {
        "is_available": True,
        "balance_infos": [
            {"currency": "CNY", "total_balance": 0, "granted_balance": 0.0, "topped_up_balance": 0}
        ],
    }
    upstream(_Resp(200, body))
    item = usage.fetch("deepseek")["balance"]["items"][0]
    assert item == {"currency": "CNY", "total": "0", "granted": "0.0", "topped_up": "0"}


def test_one_provider_failing_does_not_block_the_other(client, upstream):
    import httpx

    upstream(httpx.ConnectError("boom"))
    r = client.get("/api/agent/usage", params={"provider": "deepseek"})
    assert r.status_code == 503
    upstream(_Resp(200, OPENCODE_BODY))
    r = client.get("/api/agent/usage", params={"provider": "opencode-go"})
    assert r.status_code == 200


def test_agnes_has_no_usage_source():
    with pytest.raises(usage.UnknownProvider, match="没有用量来源"):
        usage.fetch("agnes")


def test_missing_key_names_the_env_var(monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "")
    with pytest.raises(config.NotConfigured, match="DEEPSEEK_API_KEY"):
        usage.fetch("deepseek")


def test_upstream_failures_are_usage_errors(upstream):
    upstream(httpx.ConnectError("boom"))
    with pytest.raises(usage.UsageError, match="连不上"):
        usage.fetch("opencode-go")
    upstream(_Resp(500, {}))
    with pytest.raises(usage.UsageError, match="返回 500"):
        usage.fetch("opencode-go")
    upstream(_Resp(200, {"usage": {}}))
    with pytest.raises(usage.UsageError, match="没有已知的用量窗口"):
        usage.fetch("opencode-go")


def test_route_returns_quota_and_marks_capability(client, upstream):
    upstream(_Resp(200, OPENCODE_BODY))
    r = client.get("/api/agent/usage", params={"provider": "opencode-go"})
    assert r.status_code == 200
    assert r.json()["quota"]["windows"]["rolling"]["percent"] == 43.2
    assert client.get("/api/info").json()["capabilities"]["usage"]["code"] == "ok"


def test_route_unknown_provider_is_400(client):
    r = client.get("/api/agent/usage", params={"provider": "agnes"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "bad_input"
    assert "opencode-go" in r.json()["error"]["message"]


def test_route_missing_key_is_503_not_configured(client, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "")
    r = client.get("/api/agent/usage", params={"provider": "deepseek"})
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "not_configured"
    assert "DEEPSEEK_API_KEY" in r.json()["error"]["message"]


def test_route_upstream_down_is_503_unavailable(client, upstream):
    upstream(httpx.ConnectError("boom"))
    r = client.get("/api/agent/usage", params={"provider": "opencode-go"})
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "unavailable"
    status = client.get("/api/info").json()["capabilities"]["usage"]
    assert status["ok"] is False


def test_usage_capability_can_be_disabled(monkeypatch):
    """一个用量查询的环境变量都没有：路由整组不挂，/api/info 说明原因。"""
    for name in ("OPENCODE_GO_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.setattr(config, name, "")
    other = create_app()
    assert "/api/agent/usage" not in other.openapi()["paths"]
    body = TestClient(other).get("/api/info").json()
    assert "OPENCODE_GO_API_KEY" in body["disabled"]["usage"]
