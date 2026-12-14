"""
Ответы участников на запросы данных. Сами запросы создаёт админ — см. data_request.py.

Под запросом кнопка «Ответить»: после неё следующее сообщение человека — ответ. Если он
написал, не нажав кнопку, бот переспрашивает, ответ ли это, — присылать второй раз не нужно.
Пока приём открыт, ответ можно заменить, хранится последний. Ожидание ответа — в БД
(deliveries.asked_at), поэтому перезапуск бота диалог не рвёт.
"""

import re

import admin
import collector
import db
import dispatch
import interactive
import storage
import texts
from common import driver, post_message, run_in_thread
from config import MAX_PHOTO_MB, log

_CANCEL_WORDS = {"отмена", "cancel", "стоп"}
# Сколько ждём сообщение после «Ответить». Позже бот переспросит, ответ ли это.
_WAIT_HOURS = 24
# Длиннее не принимаем: ответы читают в таблице.
_MAX_TEXT = 4000
# Ответы на запрос стольким людям и меньше бот сразу пересылает админу.
_FORWARD_LIMIT = 10


def register_actions():
    dispatch.register("answer", _on_answer)
    dispatch.register("answer_this", _on_answer_this)
    dispatch.register("answer_no", _on_answer_no)


def attachment(run) -> dict:
    """Подсказка и кнопка под сообщением с запросом."""
    return {"text": texts.ANSWER_HINT[run["answer_type"]], "actions": [_answer_button(run["id"])]}


def _answer_button(run_id: int, label: str = texts.BTN_ANSWER) -> dict:
    return interactive.make_action(label, {"action": "answer", "run_id": run_id}, style="good")


async def is_answering(user_id: str) -> bool:
    return await db.is_answering(user_id, _WAIT_HOURS)


async def handle(post, user_id: str, message: str, channel_id: str) -> bool:
    """Сообщение участника. False — оно не относится к запросам данных."""
    claimed = await db.claim_answer(user_id, _WAIT_HOURS)
    if claimed:
        text, actions = await _accept(claimed["run_id"], claimed["answer_type"], post, user_id, message)
        await _say(channel_id, text, actions)
        return True
    request = await db.unanswered_request(user_id)
    if request is None:
        return False
    await interactive.post_with_actions(
        channel_id, texts.IS_THIS_ANSWER.format(request=_title(request["message"])),
        [
            interactive.make_action(texts.BTN_THIS_IS_ANSWER, {
                "action": "answer_this", "run_id": request["id"], "post_id": post["id"]}, style="good"),
            interactive.make_action(texts.BTN_NOT_ANSWER, {"action": "answer_no"}),
        ],
    )
    return True


async def _say(channel_id: str, text: str, actions: list):
    if actions:
        await interactive.post_with_actions(channel_id, text, actions)
    else:
        await post_message(channel_id, text)


def _title(message: str) -> str:
    """Начало текста запроса одной строкой, без разметки."""
    line = " ".join(re.sub(r"[*_`#>~|\[\]]", "", message).split())
    return line if len(line) <= 60 else line[:60].rstrip() + "…"


# ---------------------------------------------------------------------------
# Кнопки участника
# ---------------------------------------------------------------------------

async def _on_answer(payload):
    run = await db.begin_answer(payload["user_id"], payload["context"]["run_id"])
    if run is None:
        text = texts.ANSWERS_CLOSED
    else:
        text = texts.SEND_ANSWER[run["answer_type"]]
        if run["answered_at"]:
            text = texts.ANSWER_AGAIN + text
    await post_message(payload["channel_id"], text)
    return {}


async def _on_answer_this(payload):
    """«Да, это ответ»: берём сообщение, которое человек уже прислал."""
    ctx, user_id = payload["context"], payload["user_id"]
    post = await run_in_thread(driver.posts.get_post, ctx["post_id"])
    if post.get("user_id") != user_id:
        return {"ephemeral_text": texts.ANSWERS_CLOSED}
    run = await db.begin_answer(user_id, ctx["run_id"])
    if run is None or not await db.claim_answer(user_id, _WAIT_HOURS):
        return interactive.update_message(texts.ANSWERS_CLOSED)
    # Подсказку бот показывает, только пока ответа нет. Если ответ уже есть, он пришёл позже —
    # старая кнопка его не заменит. Время не сравниваем: у Tag и у базы разные часы.
    if run["answered_at"]:
        return interactive.update_message(texts.ANSWER_ALREADY_NEWER, [_answer_button(run["run_id"], texts.BTN_ANSWER_CHANGE)])
    text, actions = await _accept(run["run_id"], run["answer_type"], post, user_id, post.get("message") or "")
    return interactive.update_message(text, actions)


async def _on_answer_no(_payload):
    reply = collector.closed_text()
    return interactive.update_message(texts.ANSWER_LATER + (f"\n\n{reply}" if reply else ""))


# ---------------------------------------------------------------------------
# Приём ответа
# ---------------------------------------------------------------------------

async def _accept(run_id: int, answer_type: str, post, user_id: str, message: str) -> tuple[str, list]:
    """Проверяет и сохраняет ответ. Возвращает, что сказать человеку: текст и кнопки."""
    text = message.strip()
    if text.lower() in _CANCEL_WORDS and not post.get("file_ids"):
        return texts.ANSWER_CANCELLED, [_answer_button(run_id)]
    problem, photo = None, ""
    if answer_type == "photo":
        saved, reason = await collector.receive_photo(post, f"request{run_id}_{user_id}")
        if reason:
            problem = (texts.PHOTO_TOO_BIG.format(limit=MAX_PHOTO_MB) if reason == "too_big"
                       else texts.ANSWER_NEED_PHOTO)
        else:
            photo = saved["path"]
    elif not text:
        problem = texts.ANSWER_NEED_TEXT
    if len(text) > _MAX_TEXT:
        problem = texts.ANSWER_TOO_LONG.format(limit=_MAX_TEXT)
    if problem:
        # Ждём следующую попытку. None — приём закрыли, пока человек отвечал.
        return (problem if await db.begin_answer(user_id, run_id) else texts.ANSWERS_CLOSED), []

    try:
        version = await db.save_answer(user_id, run_id, text, photo)
    except Exception as e:  # noqa: BLE001 — сбой базы: человек должен знать, что ответ не принят
        log.exception("Ответ на запрос №%d не сохранён (user_id=%s): %s", run_id, user_id, e)
        return texts.ANSWER_SAVE_ERROR, [_answer_button(run_id)]
    if version is None:
        return texts.ANSWERS_CLOSED, []
    log.info("Ответ на запрос №%d принят (user_id=%s, вариант %d)", run_id, user_id, version)
    await _forward(run_id, user_id, text, photo, version)
    return (texts.ANSWER_SAVED if version == 1 else texts.ANSWER_REPLACED,
            [_answer_button(run_id, texts.BTN_ANSWER_CHANGE)])


async def _forward(run_id: int, user_id: str, text: str, photo: str, version: int):
    """Запрос нескольким людям: ответ сразу приходит админу. Сбой не мешает принять ответ."""
    try:
        run = await db.get_run(run_id)
        if run["audience"] != "users" or (await db.run_stats(run_id))["total"] > _FORWARD_LIMIT:
            return
        channel_id = await admin.channel()
        if channel_id is None:
            return
        who = (await db.find_participants([], [user_id]))[0]["username"]
        template = texts.ANSWER_FORWARDED if version == 1 else texts.ANSWER_FORWARDED_AGAIN
        quote = "\n".join("> " + line for line in _harmless(text).splitlines())
        file_id = await interactive.upload_local_file(channel_id, storage.abs_path(photo)) if photo else None
        await interactive.post_media(channel_id, f"{template.format(username=who, run=run_id)}\n{quote}".strip(),
                                     [file_id] if file_id else None)
    except Exception as e:  # noqa: BLE001
        log.warning("Не удалось переслать админу ответ на запрос №%d: %s", run_id, e)


def _harmless(text: str) -> str:
    """Чужой текст в сообщении админу: без картинок по ссылке (они выдали бы его адрес
    автору) и без массовых упоминаний."""
    return re.sub(r"@(all|channel|here)\b", "@​\\1", text.replace("![", "!\\["), flags=re.IGNORECASE)
