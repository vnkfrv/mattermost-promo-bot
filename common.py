"""
Слой Mattermost: клиент driver (с SSL-патчем под корп-сервер), проверка
соединения и утилиты — отправка сообщений, ЛС-каналы, поиск пользователей.

Синхронные вызовы mattermostdriver оборачиваем в run_in_thread, чтобы не
блокировать общий event loop.
"""

import asyncio
import sys

from mattermostdriver import Driver

import ssl_patch

ssl_patch.sslapply()

import urllib3

urllib3.disable_warnings()

from config import URL, BOT_TOKEN, MM_SCHEME, MM_PORT, MM_REQUEST_TIMEOUT_SEC, log

# ID самого бота — заполняется в main после driver.login().
BOT_ID: str | None = None

try:
    driver = Driver(
        {
            "url": URL,
            "token": BOT_TOKEN,
            "scheme": MM_SCHEME,
            "port": MM_PORT,
            "verify": False,
            "request_timeout": MM_REQUEST_TIMEOUT_SEC,
        }
    )
except Exception as e:
    log.critical("Не удалось инициализировать клиент Mattermost: %s", e)
    sys.exit(1)


async def run_in_thread(func, *args, **kwargs):
    """Выполняет синхронный вызов driver в пуле потоков."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: func(*args, **kwargs))


def set_bot_id(bot_id: str):
    global BOT_ID
    BOT_ID = bot_id


def validate_connection():
    """Проверяет токен и соединение сразу после driver.login()."""
    try:
        me = driver.users.get_user("me")
        if not me or not me.get("id"):
            log.critical("Токен принят, но данные бота не получены. Проверьте права токена.")
            sys.exit(1)
        log.info("Подключение к Mattermost как @%s (id=%s)", me.get("username"), me.get("id"))
        return me
    except Exception as e:
        _explain_connection_error(e)
        sys.exit(1)


def _explain_connection_error(e: Exception):
    err = str(e).lower()
    if "401" in err or "unauthorized" in err:
        log.critical("Ошибка авторизации (401): BOT_TOKEN недействителен или устарел.")
    elif "403" in err or "forbidden" in err:
        log.critical("Доступ запрещён (403): у бота нет прав на операцию.")
    elif "connection" in err or "refused" in err or "timeout" in err:
        log.critical("Не удалось соединиться с Mattermost (%s). Проверьте URL.", URL)
    elif "ssl" in err or "certificate" in err:
        log.critical("Ошибка SSL при подключении к Mattermost: %s", e)
    else:
        log.critical("Ошибка подключения к Mattermost: %s", e)


# ---------------------------------------------------------------------------
# Пользователи
# ---------------------------------------------------------------------------

def get_mm_user_by_username(username: str):
    """Возвращает профиль пользователя MM по username или None, если не найден."""
    try:
        return driver.users.get_user_by_username(username)
    except Exception:
        return None


def build_fullname(mm_user, fallback: str = "") -> str:
    """Собирает ФИО из профиля MM: first+last -> nickname -> username -> fallback."""
    if not mm_user:
        return fallback
    first = (mm_user.get("first_name") or "").strip()
    last = (mm_user.get("last_name") or "").strip()
    full = f"{first} {last}".strip()
    if full:
        return full
    return mm_user.get("nickname") or mm_user.get("username") or fallback


# ---------------------------------------------------------------------------
# Сообщения / каналы
# ---------------------------------------------------------------------------

def get_dm_channel_id(user_id: str) -> str:
    """ID личного канала бот<->пользователь (синхронно; звать через run_in_thread)."""
    channel = driver.channels.create_direct_message_channel([BOT_ID, user_id])
    return channel["id"]


async def post_message(channel_id: str, text: str, root_id: str | None = None):
    """Отправляет сообщение в канал (опц. как ответ в ветку root_id)."""
    if not text:
        return
    options = {"channel_id": channel_id, "message": text}
    if root_id:
        options["root_id"] = root_id
    try:
        await run_in_thread(driver.posts.create_post, options=options)
    except Exception as e:
        log.exception("Не удалось отправить сообщение в канал %s: %s", channel_id, e)


async def is_direct_channel(channel_id: str) -> bool:
    """True, если канал — личка (тип 'D')."""
    try:
        channel = await run_in_thread(driver.channels.get_channel, channel_id)
        return channel.get("type") == "D"
    except Exception as e:
        log.warning("Не удалось определить тип канала %s: %s", channel_id, e)
        return False
