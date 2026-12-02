"""播报能力：把机器文本变成念得出来的句子，再交给具体设备。

现在只有米家音箱；加本地 TTS 或别的牌子只在这个文件里加分支，路径与调用方不用动。"""

import logging
import re
from datetime import datetime

from .. import config
from ..lib import health
from . import mijia

log = logging.getLogger("homeos.speech")

SAY_MAX = 200  # 一次播报的文本上限（实测 280 字也接受，留余量）
QUIET = "quiet_hours"  # 落在 config.SPEECH_QUIET 窗口内：不发言，只把文本回给调用方

_MARKDOWN = re.compile(
    r"```[\s\S]*?```|`([^`]*)`|\*\*?([^*]*)\*\*?|^#+\s*|\[([^\]]*)\]\([^)]*\)", re.M
)


def clean(text: str) -> str:
    """去掉代码块、行内标记、链接地址：音箱会把符号一个一个念出来。"""
    plain = _MARKDOWN.sub(lambda m: m.group(1) or m.group(3) or m.group(2) or " ", text or "")
    return re.sub(r"\s+", " ", plain).strip()


def is_quiet(now: datetime | None = None) -> bool:
    """当前时刻在 `speech.quiet` 窗口内；窗口跨零点时拆成两段。"""
    window = config.SPEECH_QUIET
    if not window:
        return False
    start, end = window
    current = (now or datetime.now()).time()
    return start <= current < end if start < end else (current >= start or current < end)


def say(text: str, device: str = "") -> dict:
    """念一句；`device` 为空就用配置里的默认喇叭。静音时段返回 `skipped`。"""
    said = clean(text)[:SAY_MAX]
    if not said:
        raise ValueError("没有可念的内容")
    if is_quiet():
        log.info("静音时段，跳过播报：%s", said[:40])
        return {"text": said, "did": "", "skipped": QUIET}
    return mijia.speak(said, device)


def check_config() -> None:
    """静态：表里有 tts.did 才算有播报能力（没配就不挂 /api/speech）。"""
    mijia.check_tts()


health.register("speech", check=check_config)
