"""
ИИ-проверка одного фото: лимитер частоты -> провайдер (vision) -> разбор вердикта.

Провайдер отвечает СТРОГО одной строкой (см. texts.VISION_SYSTEM_PROMPT):
  СООТВЕТСТВУЕТ
  НЕ СООТВЕТСТВУЕТ: <причина>

verify_photo() — async-обёртка (сам HTTP-вызов синхронный, уводится в поток).
В тестах подменяется на детерминированную заглушку (шлюз недоступен из песочницы).
"""

import asyncio

from ai_provider import AIProviderError, get_provider
from ratelimit import get_limiter
from texts import VISION_SYSTEM_PROMPT


def _parse(raw: str) -> tuple[bool, str]:
    """(passed, reason). Бросает ValueError, если вердикт неразборчив."""
    if not raw or not raw.strip():
        raise ValueError("пустой вердикт")
    up = raw.strip().upper()
    # ВАЖНО: «СООТВЕТСТВУЕТ» — подстрока «НЕ СООТВЕТСТВУЕТ», проверяем отрицание первым.
    if "НЕ СООТВЕТСТВУЕТ" in up or up.startswith("НЕТ"):
        reason = raw.split(":", 1)[1].strip() if ":" in raw else "не соответствует требованиям"
        return False, reason
    if "СООТВЕТСТВУЕТ" in up or up.startswith("ДА"):
        return True, ""
    raise ValueError(f"неразборчивый вердикт ИИ: {raw[:120]!r}")


def verify_photo_sync(content: bytes, mime: str) -> tuple[bool, str, str]:
    """(passed, raw_verdict, reason). Может бросить AIProviderError/ValueError."""
    get_limiter().acquire()
    raw = get_provider().analyze_image(VISION_SYSTEM_PROMPT, content, mime)
    passed, reason = _parse(raw)
    return passed, raw, reason


async def verify_photo(content: bytes, mime: str) -> tuple[bool, str, str]:
    return await asyncio.to_thread(verify_photo_sync, content, mime)


__all__ = ["verify_photo", "verify_photo_sync", "AIProviderError"]
