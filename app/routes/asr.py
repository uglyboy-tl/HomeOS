"""一次性语音识别：POST 整段 WAV，返回最终文本。"""

import asyncio
import logging

from fastapi import APIRouter, Request

from ..lib import health
from ..lib.errors import ApiError
from ..services import asr

NEEDS = ("asr",)
router = APIRouter(tags=["asr"], dependencies=health.deps("asr"))
log = logging.getLogger("homeos.asr")


async def _read_audio(request: Request) -> bytes:
    """边读边计数：超大 body 及早拒绝，别让它先整段进内存。"""
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > asr.MAX_WAV_BYTES:
            raise ApiError(413, "bad_input", "音频太长了（最多 60 秒）")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post(
    "/api/asr",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"audio/wav": {"schema": {"type": "string", "format": "binary"}}},
        }
    },
)
async def api_asr(request: Request) -> dict:
    """整段 WAV（16kHz 单声道 16bit，≤60 秒）→ `{"text"}`；没识别出内容时 `text` 为空串。"""
    audio = await _read_audio(request)
    try:
        text = await asyncio.to_thread(asr.recognize, audio)
    except asr.TooLong as e:
        raise ApiError(413, "bad_input", str(e)) from e
    except ValueError as e:
        raise ApiError(400, "bad_input", str(e)) from e
    except asr.AsrError as e:
        log.warning("语音识别失败：%s", e)
        raise health.failing("asr", e) from e
    health.note("asr", True)
    log.info("asr %d bytes -> %d chars", len(audio), len(text))
    return {"text": text}
