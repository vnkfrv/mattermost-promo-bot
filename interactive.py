"""
Хелперы интерактивных сообщений Mattermost: кнопки-вложения (attachments),
сообщения с кнопками и загрузка локальных файлов (фото, ZIP, CSV) в канал.
"""

import asyncio
import hashlib
import json
import os
import time

import requests

import common
from common import driver, run_in_thread, get_dm_channel_id, post_message
from config import BOT_PUBLIC_URL, BUTTON_SECRET, log

# Сколько файлов прикладываем к одному сообщению (Mattermost принимает до 10).
_FILES_PER_POST = 5


def _button_url() -> str:
    base = (BOT_PUBLIC_URL or "").strip().rstrip("/")
    if not base:
        log.warning(
            "BOT_PUBLIC_URL не задан — кнопки Mattermost работать не будут. "
            "Укажите полный адрес, доступный с MM-сервера."
        )
    elif not base.startswith(("http://", "https://")):
        log.warning("BOT_PUBLIC_URL=%r без схемы — подставляю http://", base)
        base = "http://" + base
    return f"{base}/button"


def make_action(name: str, context: dict, style: str | None = None) -> dict:
    """Кнопка для attachment. context обязан содержать ключ 'action' (см. dispatch)."""
    ctx = dict(context)
    # Постоянный id: при перерисовке поста он не меняется, и нажатие из клиента, который ещё
    # не получил правку, не падает с «Action integration error». Только латиница и цифры.
    action_id = "b" + hashlib.sha1(json.dumps(ctx, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
    if BUTTON_SECRET:
        ctx["_secret"] = BUTTON_SECRET
    action = {"id": action_id, "type": "button", "name": name,
              "integration": {"url": _button_url(), "context": ctx}}
    if style:
        action["style"] = style
    return action


def _attachment(text: str, actions=None, title: str | None = None) -> dict:
    att = {}
    if title:
        att["title"] = title
    if text:
        att["text"] = text
    if actions:
        att["actions"] = actions
    return att


def update_message(message: str, actions=None) -> dict:
    """Ответ кнопки: новый текст вместо сообщения, по умолчанию без кнопок."""
    return {"update": {"message": message,
                       "props": {"attachments": [{"actions": actions}] if actions else []}}}


async def post_with_actions(channel_id, text, actions, root_id=None, file_ids=None):
    options = {
        "channel_id": channel_id,
        "props": {"attachments": [_attachment(text, actions)]},
    }
    if root_id:
        options["root_id"] = root_id
    if file_ids:
        options["file_ids"] = file_ids
    await run_in_thread(driver.posts.create_post, options=options)


async def post_and_get_id(channel_id, text, root_id=None) -> str | None:
    """Создаёт сообщение и возвращает его id — нужно, чтобы ответить в его треде.
    None при сбое (тогда вызывающий может пойти по запасному пути)."""
    if not text:
        return None
    options = {"channel_id": channel_id, "message": text}
    if root_id:
        options["root_id"] = root_id
    try:
        post = await run_in_thread(driver.posts.create_post, options=options)
        return post.get("id") if isinstance(post, dict) else None
    except Exception as e:
        log.warning("Не удалось создать сообщение в канал %s: %s", channel_id, e)
        return None


async def dm_text(user_id, text):
    channel_id = await run_in_thread(get_dm_channel_id, user_id)
    await post_message(channel_id, text)


async def dm_text_strict(user_id, text, attachment: dict | None = None) -> tuple[str, str]:
    """Как dm_text, но бросает при любом сбое и возвращает (channel_id, post_id).

    Нужно рассылке: «доставлено» ставим только при реальной отправке, а id поста
    храним, чтобы сообщение можно было потом удалить или поправить."""
    channel_id = await run_in_thread(get_dm_channel_id, user_id)
    options = {"channel_id": channel_id, "message": text}
    if attachment:
        options["props"] = {"attachments": [attachment]}
    started_ms = int(time.time() * 1000)
    try:
        post = await run_in_thread(driver.posts.create_post, options=options)
    except Exception as e:
        # Ответ мог потеряться по дороге, хотя сервер сообщение создал. Повтор прислал бы
        # человеку второе такое же, поэтому сначала ищем своё.
        post_id = await _created_despite_error(e, channel_id, text, started_ms) if _maybe_created(e) else None
        if post_id is None:
            raise
        log.warning("Сообщение в канал %s создано, хотя ответ сервера потерян (%s)", channel_id, e)
        return channel_id, post_id
    return channel_id, post["id"]


# Сколько ждать, прежде чем искать сообщение после ошибки, и запас на расхождение часов, мс.
LOST_RESPONSE_CHECK_SEC = 1.5
_CLOCK_SKEW_MS = 5000


def _maybe_created(exc) -> bool:
    """Могло ли сообщение появиться, несмотря на ошибку: обрыв, таймаут или сбой сервера.
    Отказ с кодом 4xx значит, что сервер его не создал."""
    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return True
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status is not None and status >= 500


async def _created_despite_error(exc, channel_id: str, text: str, started_ms: int) -> str | None:
    """id своего сообщения с этим текстом, созданного после started_ms, или None."""
    await asyncio.sleep(LOST_RESPONSE_CHECK_SEC)
    since = started_ms - _CLOCK_SKEW_MS
    try:
        found = await run_in_thread(driver.posts.get_posts_for_channel, channel_id, params={"since": since})
    except Exception:  # noqa: BLE001 — не смогли проверить: считаем, что не создано
        return None
    posts = (found or {}).get("posts") or {}
    for post in posts.values():
        if (post.get("user_id") == common.BOT_ID and post.get("message") == text
                and not post.get("delete_at") and (post.get("create_at") or 0) >= since):
            return post["id"]
    return None


async def post_media(channel_id, text, file_ids=None):
    options = {"channel_id": channel_id, "message": text}
    if file_ids:
        options["file_ids"] = file_ids
    await run_in_thread(driver.posts.create_post, options=options)


async def upload_local_file(channel_id, path):
    """Загружает локальный файл в канал MM, возвращает file_id (или None)."""
    if not path or not os.path.exists(path):
        return None

    def _upload():
        with open(path, "rb") as f:
            resp = driver.files.upload_file(
                channel_id=channel_id,
                files={"files": (os.path.basename(path), f)},
            )
        infos = resp.get("file_infos") or []
        return infos[0]["id"] if infos else None

    try:
        return await run_in_thread(_upload)
    except Exception as e:
        log.warning("Не удалось загрузить файл %s в канал %s: %s", path, channel_id, e)
        return None


async def upload_with_retry(channel_id, path, attempts: int = 3):
    """Как upload_local_file, но с повторами. None, если не вышло."""
    for i in range(1, attempts + 1):
        fid = await upload_local_file(channel_id, path)
        if fid:
            return fid
        if i < attempts:
            await asyncio.sleep(2 * i)
    log.error("Не удалось загрузить файл в MM после %d попыток: %s", attempts, path)
    return None


async def post_files(channel_id, paths: list[str], caption: str) -> int:
    """Загружает файлы и отправляет их сообщениями, сколько влезает в каждое.

    caption — подпись с {idx} и {total}. Возвращает, сколько файлов не загрузилось."""
    ids = [fid for fid in [await upload_with_retry(channel_id, p) for p in paths] if fid]
    chunks = [ids[i:i + _FILES_PER_POST] for i in range(0, len(ids), _FILES_PER_POST)]
    for n, chunk in enumerate(chunks, 1):
        await post_media(channel_id, caption.format(idx=n, total=len(chunks)), file_ids=chunk)
    return len(paths) - len(ids)
