"""
Приём заявок (ТЗ 1–3) и ответы пользователям после закрытия приёма.

На любое сообщение пользователя в ЛС бот отвечает приветствием (со ссылкой на
правила гиперссылкой в тексте и кнопкой «Участвовать!»). По «Участвовать!»
проверяется фаза акции (МСК): не началась → сообщение + «Попробовать снова»;
активна → приём одного фото; завершена → сообщение. Принятое фото сохраняется,
участник фиксируется в БД (одна заявка на человека), затем — благодарность.

Диалог приёма фото — FSM в памяти: user_id -> {channel, deadline}. Кнопки приходят
по HTTP /button (dispatch), сообщения/фото — по websocket.
"""

import asyncio
import secrets
import time

import db
import dispatch
import interactive
import stage
import storage
import texts
from common import (
    driver,
    run_in_thread,
    post_message,
    get_mm_user_by_username,
    build_fullname,
)
from config import (
    ALLOWED_PHOTO_EXT,
    MAX_PHOTO_BYTES,
    MAX_PHOTO_MB,
    PHOTO_WAIT_TIMEOUT_MIN,
    PROMO_START,
    log,
)
from promo import to_moscow

# user_id -> {"channel": channel_id, "deadline": monotonic|None}: от кого ждём фото.
PENDING_PHOTO: dict[str, dict] = {}
# user_id, чьё фото прямо сейчас обрабатывается (защита от двойной отправки подряд).
_PROCESSING: set[str] = set()

_CANCEL_WORDS = {"отмена", "cancel", "стоп", "cancel."}
# Как часто подметаем протухшие ожидания фото (сек).
_SWEEP_INTERVAL = 30


def _touch(user_id: str, channel_id: str):
    """Ставит/продлевает ожидание фото для пользователя (сбрасывает таймер)."""
    deadline = time.monotonic() + PHOTO_WAIT_TIMEOUT_MIN * 60 if PHOTO_WAIT_TIMEOUT_MIN > 0 else None
    PENDING_PHOTO[user_id] = {"channel": channel_id, "deadline": deadline}


def register_actions():
    dispatch.register("participate", _on_participate)
    dispatch.register("rules", _on_rules)


# ---------------------------------------------------------------------------
# Приём сообщений (websocket)
# ---------------------------------------------------------------------------

async def handle_dm(post, username, user_id, message, channel_id):
    """Маршрутизация личного сообщения пользователя."""
    # Приём закрыт — на любое сообщение один ответ, начатый диалог снимаем.
    closed = closed_text()
    if closed:
        PENDING_PHOTO.pop(user_id, None)
        await post_message(channel_id, closed)
        return
    # Идёт приём фото — трактуем сообщение как фото / отмену / повтор.
    if user_id in PENDING_PHOTO:
        await _handle_photo_step(post, username, user_id, message, channel_id)
        return
    # Иначе на любое сообщение — приветствие с кнопками.
    await _send_welcome(channel_id)


def closed_text() -> str | None:
    """Ответ пользователю, когда заявки уже не принимаются. None — приём не закрыт."""
    now = stage.current()
    if now == stage.ENDED:
        return texts.PROMO_ENDED
    if now == stage.ANNOUNCED:
        return texts.AFTER_ANSWER
    return None


async def _send_welcome(channel_id):
    # Две кнопки: «Участвовать!» и «Правила участия».
    actions = [
        interactive.make_action(texts.BTN_PARTICIPATE, {"action": "participate"}, style="good"),
        interactive.make_action(texts.BTN_RULES, {"action": "rules"}),
    ]
    await interactive.post_with_actions(channel_id, texts.WELCOME, actions)


# ---------------------------------------------------------------------------
# Кнопки
# ---------------------------------------------------------------------------

async def _on_rules(payload):
    """«Правила участия»: постим анонс и отвечаем в его ТРЕДЕ полным текстом правил.
    Исходное приветствие не трогаем — кнопки остаются на месте (return {})."""
    channel_id = payload.get("channel_id")
    root_id = await interactive.post_and_get_id(channel_id, texts.RULES_THREAD_INTRO)
    if root_id:
        await interactive.post_and_get_id(channel_id, texts.RULES_FULL, root_id=root_id)
    else:
        # Не удалось узнать id корневого сообщения — пришлём правила обычным сообщением.
        await post_message(channel_id, texts.RULES_FULL)
    return {}


def _not_started_text() -> str:
    # Даты обязательны и проверены при старте; пользователю показываем МСК (UTC+3).
    return texts.PROMO_NOT_STARTED.format(start=to_moscow(PROMO_START).strftime("%d.%m.%Y %H:%M"))


async def _on_participate(payload):
    """«Поучаствовать!» — проверка фазы акции и запуск приёма фото."""
    user_id = payload.get("user_id")
    channel_id = payload.get("channel_id")

    closed = closed_text()
    if closed:
        return _update(closed)
    if stage.current() == stage.NOT_STARTED:
        # Акция ещё не началась — кнопки «Попробовать снова» + «Правила участия».
        return _update_not_started(_not_started_text())

    # Активна: одна заявка на человека.
    if await db.has_participated(user_id):
        return _update(texts.ALREADY_PARTICIPATED)

    # Входим в режим ожидания фото; клик обновляем в запрос фото (кнопки убираем).
    _touch(user_id, channel_id)
    return _update(texts.PHOTO_REQUEST)


def _update(message: str) -> dict:
    """Ответ кнопки: заменить исходное сообщение текстом и убрать кнопки."""
    return {"update": {"message": message, "props": {"attachments": []}}}


def _update_not_started(message: str) -> dict:
    """Ответ кнопки «акция не началась»: текст + кнопки «Попробовать снова» и «Правила участия»."""
    actions = [
        interactive.make_action(texts.BTN_TRY_AGAIN, {"action": "participate"}, style="good"),
        interactive.make_action(texts.BTN_RULES, {"action": "rules"}),
    ]
    return {"update": {"message": message, "props": {"attachments": [{"actions": actions}]}}}


# ---------------------------------------------------------------------------
# Приём фото
# ---------------------------------------------------------------------------

async def _handle_photo_step(post, username, user_id, message, channel_id):
    # Защита от двойной ОДНОВРЕМЕННОЙ отправки: пока обрабатываем фото этого
    # пользователя, повторные его сообщения игнорируем (иначе гонка «перезапись файла +
    # THANKS/ALREADY»). UNIQUE в БД и так не даст двойной заявки — это про аккуратность.
    if user_id in _PROCESSING:
        return
    _PROCESSING.add(user_id)
    try:
        await _do_photo_step(post, username, user_id, message, channel_id)
    finally:
        _PROCESSING.discard(user_id)


async def _do_photo_step(post, username, user_id, message, channel_id):
    # Любая активность продлевает ожидание (таймаут считается от бездействия).
    _touch(user_id, channel_id)
    text = (message or "").strip()
    if text.lower() in _CANCEL_WORDS:
        PENDING_PHOTO.pop(user_id, None)
        await post_message(channel_id, texts.CANCELLED)
        return

    # Своё имя файла у каждой попытки: принятое фото заявки уже ничем не перезаписать.
    saved, problem = await receive_photo(post, f"{user_id}_{secrets.token_hex(4)}")
    if problem:
        await post_message(channel_id, texts.PHOTO_TOO_BIG.format(limit=MAX_PHOTO_MB)
                           if problem == "too_big" else texts.PHOTO_RETRY)
        return

    full_name = await _fetch_full_name(username)
    try:
        # Пока фото обрабатывалось, приём мог закончиться.
        result = "closed" if closed_text() else await db.add_participant(
            user_id, username, full_name, saved["path"],
            saved["width"], saved["height"], saved["size"], saved["mime"],
        )
    except Exception as e:
        # Транзиентная ошибка БД: НЕ теряем участника — оставляем в FSM, чтобы он
        # прислал фото ещё раз (заявка не потеряна, повтор безопасен по UNIQUE).
        log.exception("Не удалось сохранить заявку @%s: %s", username, e)
        storage.remove(saved["path"])
        await post_message(channel_id, texts.PHOTO_SAVE_ERROR)
        return
    PENDING_PHOTO.pop(user_id, None)
    if result != "ok":
        storage.remove(saved["path"])
    await post_message(channel_id, {"ok": texts.THANKS, "exists": texts.ALREADY_PARTICIPATED}.get(
        result, closed_text() or texts.PROMO_ENDED))


async def receive_photo(post, key: str) -> tuple[dict | None, str | None]:
    """Скачивает, проверяет и сохраняет единственное фото из сообщения под именем key.

    Возвращает (сохранённое фото, None) или (None, причина): too_big | not_photo."""
    file_ids = post.get("file_ids") or []
    # Ровно одно вложение. Текст/стикер (0 файлов) или несколько файлов — ошибка.
    if len(file_ids) != 1:
        return None, "not_photo"
    try:
        meta = await run_in_thread(driver.files.get_file_metadata, file_ids[0])
    except Exception as e:
        log.warning("Не удалось получить метаданные файла %s: %s", file_ids[0], e)
        return None, "not_photo"
    ext = (meta.get("extension") or "").lower().lstrip(".")
    mime = (meta.get("mime_type") or "").lower()
    if ext not in ALLOWED_PHOTO_EXT and not mime.startswith("image/"):
        return None, "not_photo"
    if (meta.get("size") or 0) > MAX_PHOTO_BYTES:
        return None, "too_big"
    content = await _download(file_ids[0])
    if content is None:
        return None, "not_photo"
    if len(content) > MAX_PHOTO_BYTES:
        return None, "too_big"
    # None — не распозналось как изображение (например, переименованный файл). Сжатие —
    # в отдельном потоке: иначе на время обработки фото бот не отвечает никому.
    saved = await run_in_thread(storage.save_photo, key, content)
    return ({**saved, "mime": mime}, None) if saved else (None, "not_photo")


async def _download(file_id) -> bytes | None:
    try:
        resp = await run_in_thread(driver.files.get_file, file_id)
    except Exception as e:
        log.warning("Не удалось скачать файл %s: %s", file_id, e)
        return None
    if isinstance(resp, (bytes, bytearray)):
        return bytes(resp)
    if hasattr(resp, "content"):
        return resp.content
    log.warning("Неожиданный тип ответа при скачивании файла %s", file_id)
    return None


async def _fetch_full_name(username: str) -> str:
    try:
        mm = await run_in_thread(get_mm_user_by_username, username)
        return build_fullname(mm, username)
    except Exception:
        return username


# ---------------------------------------------------------------------------
# Таймаут ожидания фото: снимаем «зависших» и предлагаем вернуться кнопкой
# ---------------------------------------------------------------------------

async def _sweep_once():
    now = time.monotonic()
    expired = [
        (uid, d.get("channel"))
        for uid, d in list(PENDING_PHOTO.items())
        if d.get("deadline") is not None and d["deadline"] <= now
    ]
    for uid, channel_id in expired:
        PENDING_PHOTO.pop(uid, None)
        # Приём закрылся, пока ждали фото: звать «продолжить» уже некуда.
        if not channel_id or closed_text():
            continue
        actions = [interactive.make_action(texts.BTN_CONTINUE, {"action": "participate"}, style="good")]
        try:
            await interactive.post_with_actions(channel_id, texts.TIME_OUT, actions)
        except Exception as e:
            log.warning("Не удалось отправить TIME_OUT (%s): %s", uid, e)


async def sweep_pending():
    """Фоновая задача: периодически снимает протухшие ожидания фото и уведомляет."""
    if PHOTO_WAIT_TIMEOUT_MIN <= 0:
        log.info("Таймаут ожидания фото отключён (PHOTO_WAIT_TIMEOUT_MIN=0)")
        return
    log.info("Таймаут ожидания фото: %d мин", PHOTO_WAIT_TIMEOUT_MIN)
    while True:
        await asyncio.sleep(_SWEEP_INTERVAL)
        try:
            await _sweep_once()
        except Exception as e:  # noqa: BLE001 — свипер не должен падать
            log.warning("Ошибка sweep_pending: %s", e)
