"""
Администратор: кто он и как ему написать.

ADMIN_USERNAME из .env нужен один раз — найти пользователя. Дальше админ узнаётся
только по id: логин в Mattermost можно сменить или занять, id — нет.
"""

import interactive
from common import get_dm_channel_id, get_mm_user_by_username, run_in_thread
from config import ADMIN_USERNAME, log

ADMIN_ID: str | None = None

# Что сделать со следующим сообщением админа, если это не команда: async (текст, канал).
# Ставят диалоги «пришлите текст», снимает commands.handle.
next_text = None


async def resolve() -> str | None:
    """Находит id админа по логину. Если не вышло — повторим при его первом сообщении."""
    global ADMIN_ID
    if ADMIN_ID is None and ADMIN_USERNAME:
        user = await run_in_thread(get_mm_user_by_username, ADMIN_USERNAME)
        if user:
            ADMIN_ID = user["id"]
            log.info("Админ: @%s (id=%s)", ADMIN_USERNAME, ADMIN_ID)
        else:
            log.warning("Админ @%s не найден в Mattermost — проверьте ADMIN_USERNAME", ADMIN_USERNAME)
    return ADMIN_ID


async def is_admin(user_id: str, username: str) -> bool:
    if ADMIN_ID is None and ADMIN_USERNAME and username.lower() == ADMIN_USERNAME:
        await resolve()
    return ADMIN_ID is not None and user_id == ADMIN_ID


def is_admin_click(payload: dict) -> bool:
    return ADMIN_ID is not None and payload.get("user_id") == ADMIN_ID


async def channel() -> str | None:
    """Личный канал с админом или None, если админ не найден."""
    if await resolve() is None:
        return None
    return await run_in_thread(get_dm_channel_id, ADMIN_ID)


async def notify(text: str, actions: list | None = None):
    """Уведомление админу. Сбой отправки не должен ломать отбор — только лог."""
    if await resolve() is None:
        log.info("[уведомление админу пропущено: админ не найден] %s", text)
        return
    try:
        if actions:
            await interactive.post_with_actions(await channel(), text, actions)
        else:
            await interactive.dm_text(ADMIN_ID, text)
    except Exception as e:
        log.warning("Не удалось уведомить админа: %s", e)
