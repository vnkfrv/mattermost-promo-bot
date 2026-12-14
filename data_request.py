"""
Запросы данных: админ просит участников прислать текст или фото.

Получатели — победители, все участники или выбранные люди. Запрос — это рассылка с кнопкой
«Ответить»: отправку, остановку, удаление и замену текста делают broadcast.py и delivery.py,
ответы принимает answers.py. Здесь — создание запроса и работа с ответами: сколько пришло,
выгрузка в CSV и ZIP, кто не ответил, напоминание, закрыть и открыть приём.
"""

import asyncio
import functools
import os
import re
import tempfile

import admin
import broadcast
import db
import delivery
import dispatch
import interactive
import report
import stage
import texts
from broadcast import button, confirm
from common import get_mm_user_by_username, post_message, run_in_thread
from config import REPORTS_DIR, log
from promo import to_moscow

# Выгрузки готовим по одной: архивы большие.
_export_lock = asyncio.Lock()
_exports: set[asyncio.Task] = set()


def register_actions():
    for action, handler in {
        "run_answers": _on_card, "run_accepting": _on_accepting, "run_export": _on_export,
        "run_silent": _on_silent, "run_ask_remind": _on_ask_remind, "run_remind": _on_remind,
    }.items():
        dispatch.register(action, broadcast.admin_only(handler))


# ---------------------------------------------------------------------------
# Новый запрос
# ---------------------------------------------------------------------------

async def ask_winners(channel_id: str):
    """Команда request_winners."""
    if db.cached_phase() != "done":
        await post_message(channel_id, texts.REQUEST_WINNERS_EARLY)
        return
    await _ask_text(channel_id, "winners", await db.count_audience("winners"))


async def ask_all(channel_id: str):
    """Команда request_all."""
    if stage.current() in (stage.NOT_STARTED, stage.ACTIVE):
        await post_message(channel_id, texts.REQUEST_ALL_EARLY)
        return
    await _ask_text(channel_id, "all", await db.count_audience("all"))


async def ask_users(channel_id: str, logins: str):
    """Команда request_user ЛОГИН [ЛОГИН …]. Получателем может быть только участник."""
    wanted = list(dict.fromkeys(x for x in (w.strip("@.").lower() for w in re.split(r"[\s,;]+", logins)) if x))
    if not wanted:
        await post_message(channel_id, texts.REQUEST_USER_USAGE)
        return
    rows = await db.find_participants(wanted, [])
    missing = set(wanted) - {r["username"].lower() for r in rows}
    if missing:
        # Логин могли сменить после подачи заявки: ищем человека по id.
        by_id = {}
        for login in missing:
            user = await run_in_thread(get_mm_user_by_username, login)
            if user:
                by_id[user["id"]] = login
        for row in await db.find_participants([], list(by_id)):
            missing.discard(by_id[row["user_id"]])
            rows.append(row)
    ids = sorted({r["id"] for r in rows})
    if missing:
        await post_message(channel_id, texts.REQUEST_USERS_MISSING.format(
            logins=", ".join("@" + x for x in sorted(missing)), found=len(ids)))
    if ids:
        await _ask_text(channel_id, "users", len(ids), ids)


async def _ask_text(channel_id: str, audience: str, total: int, ids: list[int] | None = None):
    if await broadcast.is_busy():
        await post_message(channel_id, texts.BROADCAST_IN_PROGRESS)
    elif not total:
        await post_message(channel_id, texts.REQUEST_NOBODY)
    else:
        admin.next_text = functools.partial(_preview, audience, ids)
        await post_message(channel_id, texts.REQUEST_PROMPT[audience].format(total=total) + texts.REQUEST_PROMPT_TEXT)


async def _preview(audience: str, ids: list[int] | None, text: str, channel_id: str):
    total = len(ids) if ids else await db.count_audience(audience)
    run_id = await db.create_draft(text, "request", audience, ids)
    question = texts.REQUEST_PREVIEW.format(total=total) + broadcast.long_run_note(total)
    await confirm(channel_id, text, question, [
        button(texts.BTN_REQUEST_TEXT.format(total=total), "run_start", run_id, "good", answer="text"),
        button(texts.BTN_REQUEST_PHOTO.format(total=total), "run_start", run_id, "good", answer="photo"),
        button(texts.BTN_RUN_CANCEL, "run_dismiss", run_id),
    ])


# ---------------------------------------------------------------------------
# Карточка запроса
# ---------------------------------------------------------------------------

async def show(channel_id: str, run_id: int | None = None):
    """Команда answers [номер]."""
    run = await db.get_run(run_id) if run_id is not None else await db.last_request()
    if run is None or run["kind"] != "request" or run["started_at"] is None:
        await post_message(channel_id, texts.REQUEST_NONE if run_id is None
                           else texts.REQUEST_UNKNOWN.format(run=run_id))
        return
    await interactive.post_with_actions(channel_id, *await _card(run))


async def _card(run) -> tuple[str, list]:
    """Текст карточки и кнопки под ней."""
    s, run_id = await db.run_stats(run["id"]), run["id"]
    text = texts.REQUEST_CARD.format(
        run=run_id, audience=texts.AUDIENCE[run["audience"]], answer=texts.ANSWER_TYPE[run["answer_type"]],
        state=texts.ACCEPTING[run["accepting"]], answered=s["answered"], silent=s["silent"])
    if s["total"] > s["sent"]:
        text += texts.REQUEST_CARD_UNSENT.format(unsent=s["total"] - s["sent"])
    actions = []
    if s["answered"]:
        actions.append(button(texts.BTN_EXPORT.format(count=s["answered"]), "run_export", run_id, "good"))
    if s["silent"]:
        actions.append(button(texts.BTN_SILENT.format(count=s["silent"]), "run_silent", run_id))
        if run["accepting"]:
            actions.append(button(texts.BTN_REMIND.format(count=s["silent"]), "run_ask_remind", run_id))
    actions.append(button(texts.BTN_CLOSE if run["accepting"] else texts.BTN_REOPEN, "run_accepting", run_id,
                          "danger" if run["accepting"] else None, accepting=not run["accepting"]))
    return text, actions


async def _on_card(payload, ctx):
    await show(payload["channel_id"], ctx["run_id"])
    return {}


async def _on_accepting(_payload, ctx):
    """«Закрыть приём» и «Открыть приём снова»."""
    running = await db.running_run()
    if running and running["id"] == ctx["run_id"] and running["op"] in ("send", "remind"):
        return {"ephemeral_text": texts.BROADCAST_IN_PROGRESS}      # иначе разойдётся закрытый запрос
    await db.set_accepting(ctx["run_id"], ctx["accepting"])
    log.info("Приём ответов на запрос №%d: %s", ctx["run_id"], "открыт" if ctx["accepting"] else "закрыт")
    return interactive.update_message(*await _card(await db.get_run(ctx["run_id"])))


# ---------------------------------------------------------------------------
# Напоминание
# ---------------------------------------------------------------------------

async def _on_ask_remind(payload, ctx):
    channel_id, run = payload["channel_id"], await db.get_run(ctx["run_id"])
    silent = (await db.run_stats(run["id"]))["silent"]
    if not silent:
        await post_message(channel_id, texts.ALL_ANSWERED.format(run=run["id"]))
        return {}
    await confirm(channel_id, delivery.reminder_text(run), texts.REMIND_CONFIRM.format(run=run["id"], silent=silent), [
        button(texts.BTN_REMIND_YES.format(count=silent), "run_remind", run["id"], "good"),
        button(texts.BTN_RUN_CANCEL, "run_dismiss", run["id"]),
    ])
    return {}


async def _on_remind(_payload, ctx):
    run = await db.get_run(ctx["run_id"])
    if not (await db.run_stats(run["id"]))["silent"]:
        return interactive.update_message(texts.ALL_ANSWERED.format(run=run["id"]))
    return await broadcast.begin_by_click(run, "remind", new_reminder=True)


# ---------------------------------------------------------------------------
# Выгрузки
# ---------------------------------------------------------------------------

async def _on_export(payload, ctx):
    return _export(_send_answers, payload["channel_id"], ctx["run_id"])


async def _on_silent(payload, ctx):
    return _export(_send_silent, payload["channel_id"], ctx["run_id"])


def _export(send, channel_id: str, run_id: int) -> dict:
    """Готовит файлы фоном: на нажатие кнопки надо ответить сразу, а архивы — это минуты."""
    async def work():
        try:
            async with _export_lock:
                os.makedirs(REPORTS_DIR, exist_ok=True)
                # В файлах личные данные: после отправки на диске их не оставляем.
                with tempfile.TemporaryDirectory(dir=REPORTS_DIR) as folder:
                    await send(channel_id, run_id, folder)
        except Exception as e:  # noqa: BLE001 — фоновая задача: сбой в лог и админу
            log.exception("Выгрузка по запросу №%d не удалась: %s", run_id, e)
            await post_message(channel_id, texts.EXPORT_FAILED.format(run=run_id))
    task = asyncio.create_task(work())
    _exports.add(task)
    task.add_done_callback(_exports.discard)
    return {"ephemeral_text": texts.EXPORT_STARTED}


async def _send_answers(channel_id: str, run_id: int, folder: str):
    rows = await db.list_answers(run_id)
    suffix = f"_{run_id}"
    table = [(r["username"], r["full_name"], r["text"],
              report.photo_name(r["username"], suffix) if r["photo_path"] else "",
              to_moscow(r["answered_at"]).strftime("%d.%m.%Y %H:%M"), r["versions"]) for r in rows]
    path = report.write_csv(os.path.join(folder, f"request_{run_id}_answers.csv"), texts.ANSWERS_HEADER, table, ";")
    lost = await interactive.post_files(channel_id, [path], texts.EXPORT_ANSWERS.format(run=run_id, count=len(rows)))
    photos = [(report.photo_name(r["username"], suffix), r["photo_path"]) for r in rows if r["photo_path"]]
    if photos:
        parts, missing = await run_in_thread(report.pack_photos, os.path.join(folder, f"request_{run_id}_photos"), photos)
        lost += await interactive.post_files(channel_id, parts, texts.EXPORT_PHOTOS.replace("{run}", str(run_id)))
        if missing:
            await post_message(channel_id, texts.EXPORT_MISSING.format(missing=missing))
    if lost:
        await post_message(channel_id, texts.EXPORT_FAILED.format(run=run_id))


async def _send_silent(channel_id: str, run_id: int, folder: str):
    rows = await db.list_silent(run_id)
    if not rows:
        await post_message(channel_id, texts.ALL_ANSWERED.format(run=run_id))
        return
    path = report.write_csv(os.path.join(folder, f"request_{run_id}_no_answer.csv"), texts.SILENT_HEADER,
                            [(r["username"], r["full_name"]) for r in rows], ";")
    if await interactive.post_files(channel_id, [path], texts.EXPORT_SILENT.format(run=run_id, count=len(rows))):
        await post_message(channel_id, texts.EXPORT_FAILED.format(run=run_id))
