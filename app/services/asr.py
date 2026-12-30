"""Azure 一次性语音识别（REST 短音频）：整段 WAV 上传，只回最终文本。

限制 60 秒内、16kHz 单声道 16bit；音频只在内存里过一遍，不落盘。"""

import io
import wave

import httpx

from .. import config
from ..lib import health

MAX_SECONDS = 60
SAMPLE_RATE = 16000
MAX_BYTES = MAX_SECONDS * SAMPLE_RATE * 2  # 16bit 单声道裸 PCM
MAX_WAV_BYTES = MAX_BYTES + 64 * 1024  # WAV 头与非音频块留余量


class AsrError(RuntimeError):
    """识别不可用或失败（上游报错、协议不符预期）。"""


class TooLong(ValueError):
    """音频超过 60 秒上限。"""


def _url() -> str:
    return f"https://{config.ASR_HOST}/speech/recognition/conversation/cognitiveservices/v1"


def _check_wav(audio: bytes) -> None:
    if len(audio) > MAX_WAV_BYTES:
        raise TooLong("音频太长了（最多 60 秒）")
    try:
        with wave.open(io.BytesIO(audio), "rb") as wav:
            if (
                wav.getcomptype() != "NONE"
                or wav.getnchannels() != 1
                or wav.getsampwidth() != 2
                or wav.getframerate() != SAMPLE_RATE
            ):
                raise ValueError("音频要是 16kHz 单声道 16bit 的 WAV")
            frames = wav.getnframes()
            if frames > MAX_BYTES // 2:
                raise TooLong("音频太长了（最多 60 秒）")
            if len(wav.readframes(frames)) != frames * 2:
                raise ValueError("音频数据不完整")
    except (wave.Error, EOFError) as e:
        raise ValueError("音频要是 16kHz 单声道 16bit 的 WAV") from e


def recognize(audio: bytes) -> str:
    """把一段 WAV 识别成文本；没识别出内容返回空串。"""
    if not audio:
        raise ValueError("音频是空的")
    _check_wav(audio)
    try:
        resp = httpx.post(
            _url(),
            params={"language": config.ASR_LANG, "format": "simple"},
            headers={
                "Ocp-Apim-Subscription-Key": config.ASR_KEY,
                "Content-Type": "audio/wav; codecs=audio/pcm; samplerate=16000",
                "Accept": "application/json",
            },
            content=audio,
            timeout=config.ASR_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
    except httpx.HTTPError as e:
        raise AsrError(f"识别服务失败：{e}") from e
    except ValueError as e:  # 响应不是 JSON
        raise AsrError("识别服务返回了看不懂的内容") from e
    if not isinstance(data, dict):
        raise AsrError("识别服务返回了看不懂的内容")
    if data.get("RecognitionStatus") != "Success":
        return ""
    return (data.get("DisplayText") or "").strip()


def check_config() -> None:
    config.require("azure_asr.endpoint", "azure_asr.api_key")


# 探测要真发一段音频（按秒计费），只查静态配置
health.register("asr", check=check_config)
