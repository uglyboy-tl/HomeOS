"""语音识别：整段 WAV 校验、Azure 请求与 HTTP 路由（不连 Azure）。"""

import io
import wave

import httpx
import pytest

from app import config
from app.services import asr


def _wav(seconds: float = 0.1, rate: int = 16000, channels: int = 1, width: int = 2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds) * channels)
    return buf.getvalue()


def _response(payload: object, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status, json=payload, request=httpx.Request("POST", "https://asr.example")
    )


def test_recognize_posts_wav_with_key_and_returns_text(monkeypatch):
    seen = {}
    audio = _wav()

    def fake_post(url, **kwargs):
        seen.update(url=url, **kwargs)
        return _response({"RecognitionStatus": "Success", "DisplayText": "把灯关掉。"})

    monkeypatch.setattr(asr.httpx, "post", fake_post)
    assert asr.recognize(audio) == "把灯关掉。"
    assert seen["url"] == (
        "https://asr.example/speech/recognition/conversation/cognitiveservices/v1"
    )
    assert seen["params"] == {"language": "zh-CN", "format": "simple"}
    assert seen["headers"]["Ocp-Apim-Subscription-Key"] == "asr-key"
    assert seen["headers"]["Content-Type"] == "audio/wav; codecs=audio/pcm; samplerate=16000"
    assert seen["content"] == audio
    assert seen["timeout"] == config.ASR_TIMEOUT


def test_no_match_returns_empty_text(monkeypatch):
    monkeypatch.setattr(
        asr.httpx, "post", lambda *_a, **_k: _response({"RecognitionStatus": "NoMatch"})
    )
    assert asr.recognize(_wav()) == ""


@pytest.mark.parametrize(
    ("audio", "message"),
    [
        (b"", "音频是空的"),
        (b"not a wav", "16kHz 单声道 16bit"),
        (_wav(channels=2), "16kHz 单声道 16bit"),
        (_wav(width=1), "16kHz 单声道 16bit"),
        (_wav(rate=8000), "16kHz 单声道 16bit"),
        (_wav(seconds=61), "最多 60 秒"),
        (_wav()[:-10], "音频数据不完整"),
        (b"x" * (asr.MAX_WAV_BYTES + 1), "最多 60 秒"),
    ],
)
def test_bad_audio_is_rejected_locally(audio, message):
    with pytest.raises(ValueError, match=message):
        asr.recognize(audio)


def test_upstream_connect_error_is_asr_error(monkeypatch):
    def boom(*_a, **_k):
        raise httpx.ConnectError("连不上")

    monkeypatch.setattr(asr.httpx, "post", boom)
    with pytest.raises(asr.AsrError, match="识别服务失败"):
        asr.recognize(_wav())


def test_upstream_http_error_is_asr_error(monkeypatch):
    monkeypatch.setattr(
        asr.httpx, "post", lambda *_a, **_k: _response({"error": "bad"}, status=500)
    )
    with pytest.raises(asr.AsrError, match="识别服务失败"):
        asr.recognize(_wav())


def test_upstream_non_json_is_asr_error(monkeypatch):
    resp = httpx.Response(200, text="oops", request=httpx.Request("POST", "https://asr.example"))
    monkeypatch.setattr(asr.httpx, "post", lambda *_a, **_k: resp)
    with pytest.raises(asr.AsrError, match="看不懂"):
        asr.recognize(_wav())


def test_upstream_non_object_json_is_asr_error(monkeypatch):
    monkeypatch.setattr(asr.httpx, "post", lambda *_a, **_k: _response(["not", "an", "object"]))
    with pytest.raises(asr.AsrError, match="看不懂"):
        asr.recognize(_wav())


def test_missing_key_is_a_config_error(monkeypatch):
    monkeypatch.setattr(config, "ASR_KEY", "")
    with pytest.raises(config.NotConfigured, match="azure_asr.api_key"):
        config.require("azure_asr.endpoint", "azure_asr.api_key")


def test_check_config_passes_when_configured():
    asr.check_config()  # conftest 的默认环境就是配好的


def test_route_returns_text(client, monkeypatch):
    monkeypatch.setattr(asr, "recognize", lambda audio: "把灯关掉。")
    resp = client.post("/api/asr", content=_wav(), headers={"Content-Type": "audio/wav"})
    assert resp.status_code == 200
    assert resp.json() == {"text": "把灯关掉。"}


def test_route_returns_empty_text_when_nothing_recognized(client, monkeypatch):
    monkeypatch.setattr(asr, "recognize", lambda audio: "")
    resp = client.post("/api/asr", content=_wav(), headers={"Content-Type": "audio/wav"})
    assert resp.status_code == 200 and resp.json() == {"text": ""}


def test_route_bad_audio_is_400(client, monkeypatch):
    def bad(_audio):
        raise ValueError("音频要是 16kHz 单声道 16bit 的 WAV")

    monkeypatch.setattr(asr, "recognize", bad)
    resp = client.post("/api/asr", content=b"junk", headers={"Content-Type": "audio/wav"})
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "bad_input"


def test_route_too_long_is_413(client, monkeypatch):
    def too_long(_audio):
        raise asr.TooLong("音频太长了（最多 60 秒）")

    monkeypatch.setattr(asr, "recognize", too_long)
    resp = client.post("/api/asr", content=_wav(), headers={"Content-Type": "audio/wav"})
    assert resp.status_code == 413
    assert resp.json()["error"]["code"] == "bad_input"


def test_route_upstream_failure_is_503(client, monkeypatch):
    def broken(_audio):
        raise asr.AsrError("云端的锅")

    monkeypatch.setattr(asr, "recognize", broken)
    resp = client.post("/api/asr", content=_wav(), headers={"Content-Type": "audio/wav"})
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "unavailable"
    assert "云端的锅" in resp.json()["error"]["message"]


def test_route_failure_cooldown_short_circuits(client, monkeypatch):
    """失败进冷却后，下一个请求直接 503，不再碰 Azure。"""
    calls = {"n": 0}

    def broken(_audio):
        calls["n"] += 1
        raise asr.AsrError("云端的锅")

    monkeypatch.setattr(asr, "recognize", broken)
    for _ in range(2):
        resp = client.post("/api/asr", content=_wav(), headers={"Content-Type": "audio/wav"})
        assert resp.status_code == 503
    assert calls["n"] == 1


def test_route_rejects_oversize_body_without_buffering_whole(client, monkeypatch):
    seen = {"called": False}

    def recognized(_audio):
        seen["called"] = True
        return "不该到这里"

    monkeypatch.setattr(asr, "MAX_WAV_BYTES", 16)
    monkeypatch.setattr(asr, "recognize", recognized)
    resp = client.post("/api/asr", content=b"x" * 17, headers={"Content-Type": "audio/wav"})
    assert resp.status_code == 413
    assert resp.json()["error"]["code"] == "bad_input"
    assert seen["called"] is False
