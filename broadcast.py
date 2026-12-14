"""
Рассылки победителям: разговор с админом. Сама доставка — в delivery.py.

  выигрыш        — запускает кнопка «Утвердить» под отчётом (см. selection.py), один раз;
  дополнительное — команды `broadcast` (текст NEW_MESSAGE) и `write_message` (свой текст).

Любую рассылку можно остановить, затем удалить уже разосланное, заменить в нём текст или
продолжить — в том числе после того, как она закончилась. Всё, что увидят победители,
админ сначала видит сам и подтверждает кнопкой с числом получателей.

Запрос данных — тоже рассылка, только с кнопкой «Ответить»: см. data_request.py и answers.py.
"""

import functools

import admin
import db
import delivery
import dispatch
import interactive
import texts
from common import post_message
from config import BROADCAST_DELAY_MS, log

# Сколько последних рассылок показывает status.
_STATUS_RUNS = 10
# С какой длительности предупреждаем, что рассылка займёт много времени, мин.
_LONG_RUN = 10


def register_actions():
    for action, handler in {
        "run_start": _on_start, "run_dismiss": _on_dismiss, "run_stop": _on_stop,
        "run_continue": _on_continue, "run_resend": _on_resend,
        "run_ask_delete": _on_ask_delete, "run_delete": _on_delete,
        "run_ask_edit": _on_ask_edit, "run_edit": _on_edit,
    }.items():
        dispatch.register(action, admin_only(handler))


def admin_only(handler):
    async def wrapped(payload):
        if not admin.is_admin_click(payload):
            return {"ephemeral_text": texts.NOT_ALLOWED}
        return await handler(payload, payload.get("context") or {})
    return wrapped


# ---------------------------------------------------------------------------
# Запуск и перезапуск бота
# ---------------------------------------------------------------------------

def launch_win(run_id: int):
    """Рассылка выигрыша: в БД её уже начал db.begin_win_run."""
    delivery.launch(run_id, "send", _report)


async def is_busy() -> bool:
    """Выполняется рассылка. Доставка может закончиться чуть позже, чем запись в БД."""
    return delivery.busy() or await db.running_run() is not None


async def begin(run, op: str, message: str | None = None, new_reminder: bool = False) -> str | None:
    """Запускает операцию над уже начатой рассылкой. Возвращает причину отказа или None."""
    if op == "remind" and run["kind"] != "request":
        return texts.RUN_STALE
    if run["kind"] == "request" and op in ("send", "remind") and not run["accepting"]:
        return texts.REQUEST_CLOSED_FOR_SEND.format(run=run["id"])
    if delivery.busy() or await db.start_op(run["id"], op, message, new_reminder) != "ok":
        return texts.BROADCAST_IN_PROGRESS
    delivery.launch(run["id"], op, _report)
    return None


async def resume():
    """Старт бота: что делать с рассылкой, которую прервал перезапуск.

    Утверждённый выигрыш досылаем, замену текста, удаление и напоминание доводим до конца.
    Дополнительное сообщение и запрос без ведома админа не продолжаем: он мог перезапустить
    бота, чтобы их остановить."""
    run = await db.running_run()
    if run is None:
        return
    if run["kind"] == "win" or run["op"] != "send":
        log.info("Продолжаю рассылку №%d (%s) после перезапуска", run["id"], run["op"])
        delivery.launch(run["id"], run["op"], _report)
        return
    await db.finish_run(run["id"], "interrupted")
    s = await db.run_stats(run["id"])
    await admin.notify(texts.RUN_INTERRUPTED.format(run=run["id"], sent=s["sent"], total=s["total"]),
                       _actions(run, s))


# ---------------------------------------------------------------------------
# Итоги и кнопки под ними
# ---------------------------------------------------------------------------

def button(label: str, action: str, run_id: int, style: str | None = None, **extra) -> dict:
    return interactive.make_action(label, {"action": action, "run_id": run_id, **extra}, style=style)


def stop_actions(run_id: int, op: str = "send") -> list:
    return [button(texts.BTN_RUN_STOP[op], "run_stop", run_id, "danger")]


def _actions(run, s) -> list:
    """Что можно сделать с остановленной или законченной рассылкой."""
    run_id, unsent = run["id"], s["total"] - s["sent"]
    out = []
    if run["op"] == "delete":
        if s["sent"]:
            out.append(button(texts.BTN_CONTINUE_DELETE.format(count=s["sent"]), "run_continue", run_id,
                               "danger", op="delete"))
    elif s["sent"]:
        out.append(button(texts.BTN_ASK_DELETE.format(count=s["sent"]), "run_ask_delete", run_id, "danger"))
    out.append(button(texts.BTN_ASK_EDIT, "run_ask_edit", run_id))
    if run["kind"] == "request" and run["op"] != "delete":
        out.append(button(texts.BTN_ANSWERS, "run_answers", run_id))
    if run["op"] == "remind" and s["to_remind"]:
        out.append(button(texts.BTN_CONTINUE_REMIND.format(count=s["to_remind"]), "run_continue", run_id, op="remind"))
    if s["stale"]:
        out.append(button(texts.BTN_CONTINUE_EDIT.format(count=s["stale"]), "run_continue", run_id, op="edit"))
    if unsent and run["op"] != "delete":
        out.append(button(texts.BTN_CONTINUE_SEND.format(count=unsent), "run_continue", run_id, "good", op="send"))
    return out


def _left(op: str, s) -> int:
    """У скольких получателей операция ещё не выполнена."""
    return {"send": s["total"] - s["sent"], "edit": s["stale"], "delete": s["sent"], "remind": s["to_remind"]}[op]


async def _report(run_id: int, op: str, outcome: str):
    """Итог операции для админа: что вышло и что можно сделать дальше."""
    run, s = await db.get_run(run_id), await db.run_stats(run_id)
    unsent = s["total"] - s["sent"]
    numbers = {"run": run_id, **s, "unsent": unsent, "fresh": s["sent"] - s["stale"]}
    log.info("Рассылка №%d (%s): %s, %s", run_id, op, outcome, numbers)
    msg = texts.RUN_TROUBLE.get(outcome, "")
    msg += texts.RUN_DONE[op] if outcome == "done" else texts.RUN_STOPPED[op]
    if outcome == "done" and _left(op, s):
        msg += texts.RUN_HAS_ERRORS[op]
    if op == "edit" and unsent:
        msg += texts.EDIT_UNSENT
    await admin.notify(msg.format(**numbers), _actions(run, s))


async def status_text() -> str:
    """Последние рассылки, новые сверху. Пусто, если их не было."""
    lines = []
    for run in await db.recent_runs(_STATUS_RUNS):
        s = await db.run_stats(run["id"])
        template = texts.STATUS_RUN_DELETED if run["op"] == "delete" else texts.STATUS_RUN
        line = template.format(run=run["id"], kind=texts.RUN_KIND[run["kind"]], sent=s["sent"],
                               total=s["total"], status=texts.RUN_STATUS[run["op"]][run["status"]])
        if s["stale"]:
            line += texts.STATUS_RUN_STALE.format(stale=s["stale"])
        if run["kind"] == "request":
            line += texts.STATUS_REQUEST.format(answered=s["answered"], state=texts.ACCEPTING[run["accepting"]])
        lines.append(line)
    return "\n".join(lines)


async def status_actions() -> list:
    """Кнопка остановки, если прямо сейчас что-то выполняется."""
    run = await db.running_run()
    return stop_actions(run["id"], run["op"]) if run else []


# ---------------------------------------------------------------------------
# Новое дополнительное сообщение: текст, предпросмотр, отправка
# ---------------------------------------------------------------------------

async def ask_new(channel_id: str):
    """Команда write_message."""
    refusal = await _cannot_send_new()
    admin.next_text = None if refusal else preview
    await post_message(channel_id, refusal or texts.WRITE_MESSAGE_PROMPT)


async def preview(text: str, channel_id: str):
    """Показывает админу сообщение как есть и спрашивает подтверждение."""
    refusal = texts.BROADCAST_EMPTY_TEXT if not text.strip() else await _cannot_send_new()
    if refusal:
        await post_message(channel_id, refusal)
        return
    total = await db.count_audience("winners")
    note = long_run_note(total)
    same = await db.same_text_run(text)
    if same:
        s = await db.run_stats(same["id"])
        if s["sent"]:
            note += texts.RUN_SAME_TEXT.format(run=same["id"], sent=s["sent"], total=s["total"])
    run_id = await db.create_draft(text)
    await confirm(channel_id, text, texts.RUN_PREVIEW.format(total=total) + note, [
        button(texts.BTN_RUN_START.format(total=total), "run_start", run_id, "good"),
        button(texts.BTN_RUN_CANCEL, "run_dismiss", run_id),
    ])


def long_run_note(total: int) -> str:
    minutes = total * BROADCAST_DELAY_MS // 60_000
    return texts.LONG_RUN.format(hours=minutes // 60, minutes=minutes % 60) if minutes >= _LONG_RUN else ""


async def confirm(channel_id: str, text: str, question: str, actions: list):
    """Сообщение в том виде, в каком его видят победители, и вопрос под ним."""
    await post_message(channel_id, text)
    await interactive.post_with_actions(channel_id, question, actions)


async def _cannot_send_new() -> str | None:
    """Причина, почему новую рассылку сейчас нельзя начать, или None."""
    if await is_busy():
        return texts.BROADCAST_IN_PROGRESS
    if db.cached_phase() != "done":
        return texts.EXTRA_TOO_EARLY
    if await db.count_selection("approved") == 0:
        return texts.BROADCAST_NO_WINNERS
    return None


async def _on_start(_payload, ctx):
    run_id = ctx["run_id"]
    result = "busy" if delivery.busy() else await db.start_draft(run_id, ctx.get("answer", ""))
    if result == "busy":
        return {"ephemeral_text": texts.BROADCAST_IN_PROGRESS}
    if result == "stale":
        return interactive.update_message(texts.RUN_STALE)
    delivery.launch(run_id, "send", _report)
    return await started(run_id, "send")


async def _on_dismiss(_payload, ctx):
    """«Не отправлять», «Не менять», «Не удалять»: черновик, если он был, больше не нужен."""
    await db.cancel_draft(ctx["run_id"])
    return interactive.update_message(texts.RUN_DISMISSED)


async def begin_by_click(run, op: str, message: str | None = None, new_reminder: bool = False) -> dict:
    """Запуск операции кнопкой: ответ на нажатие."""
    refusal = await begin(run, op, message, new_reminder)
    return {"ephemeral_text": refusal} if refusal else await started(run["id"], op)


async def started(run_id: int, op: str) -> dict:
    """Ответ на кнопку запуска: что началось и кнопка остановки."""
    s = await db.run_stats(run_id)
    return interactive.update_message(
        texts.RUN_STARTED[op].format(run=run_id, total=s["total"]), stop_actions(run_id, op))


# ---------------------------------------------------------------------------
# Остановить и продолжить
# ---------------------------------------------------------------------------

async def _stop_run(run) -> bool:
    if not await db.interrupt_run(run["id"]):
        return False
    log.info("Админ остановил рассылку №%d (%s)", run["id"], run["op"])
    if delivery.busy():
        delivery.halt()                 # итог пришлёт сама доставка, когда закончит с текущим
    else:
        await _report(run["id"], run["op"], "stopped")
    return True


async def _on_stop(_payload, ctx):
    run = await db.get_run(ctx["run_id"])
    if run is None or not await _stop_run(run):
        return interactive.update_message(texts.RUN_NOT_RUNNING.format(run=ctx["run_id"]))
    return interactive.update_message(texts.RUN_STOPPING.format(run=run["id"]))


async def stop_running(channel_id: str):
    """Команда cancel_broadcast."""
    run = await db.running_run()
    if run is None or not await _stop_run(run):
        await post_message(channel_id, texts.NOTHING_RUNNING)
        return
    await post_message(channel_id, texts.RUN_STOPPING.format(run=run["id"]))


async def _on_continue(_payload, ctx):
    run_id, op = ctx["run_id"], ctx["op"]
    run, s = await db.get_run(run_id), await db.run_stats(run_id)
    # Удалённое не рассылаем и разосланное не удаляем старой кнопкой: на это нужен новый вопрос.
    if not _left(op, s) or (op == "delete") != (run["op"] == "delete"):
        return interactive.update_message(texts.RUN_STALE)
    return await begin_by_click(run, op)


async def retry(channel_id: str, run_id: int | None = None):
    """Команда retry_broadcast [номер]: доделать то, что не вышло."""
    run = await _find(channel_id, run_id)
    if run is None:
        return
    s = await db.run_stats(run["id"])
    # Выигрыш, доставленный всем, запускаем ещё раз, пока фаза не закрыта: так она закроется.
    win_open = run["kind"] == "win" and db.cached_phase() == "broadcasting"
    if run["op"] == "delete":
        op = "delete" if s["sent"] else None
    elif s["sent"] < s["total"] or (win_open and not s["stale"]):
        op = "send"
    else:
        op = "edit" if s["stale"] else "remind" if s["to_remind"] else None
    if op is None and run["op"] == "delete":
        await confirm(channel_id, run["message"], texts.RESEND_PREVIEW.format(run=run["id"], total=s["total"]), [
            button(texts.BTN_RUN_START.format(total=s["total"]), "run_resend", run["id"], "good"),
            button(texts.BTN_RUN_CANCEL, "run_dismiss", run["id"]),
        ])
    elif op is None:
        await post_message(channel_id, texts.NOTHING_TO_RETRY.format(run=run["id"]))
    elif refusal := await begin(run, op):
        await post_message(channel_id, refusal)
    else:
        await interactive.post_with_actions(
            channel_id, texts.RUN_STARTED[op].format(run=run["id"], total=s["total"]), stop_actions(run["id"], op))


async def _on_resend(_payload, ctx):
    """Разослать заново то, что было удалено."""
    run, s = await db.get_run(ctx["run_id"]), await db.run_stats(ctx["run_id"])
    if run["op"] != "delete" or s["sent"]:
        return interactive.update_message(texts.RUN_STALE)
    return await begin_by_click(run, "send")


async def _find(channel_id: str, run_id: int | None):
    """Рассылка по номеру или последняя, с которой сейчас можно работать. Иначе None и ответ админу."""
    if await is_busy():
        await post_message(channel_id, texts.BROADCAST_IN_PROGRESS)
        return None
    if run_id is None:
        recent = await db.recent_runs(1)
        run = recent[0] if recent else None
    else:
        run = await db.get_run(run_id)
    if run is None or run["started_at"] is None:
        await post_message(channel_id, texts.RUN_UNKNOWN.format(run=run_id) if run_id is not None
                           else texts.BROADCAST_NOT_STARTED)
        return None
    return run


# ---------------------------------------------------------------------------
# Удалить разосланное
# ---------------------------------------------------------------------------

async def ask_delete(channel_id: str, run_id: int | None = None):
    """Команда delete_broadcast [номер] и кнопка «Удалить уже разосланное»."""
    run = await _find(channel_id, run_id)
    if run is None:
        return
    s = await db.run_stats(run["id"])
    if not s["sent"]:
        await post_message(channel_id, texts.DELETE_NOTHING.format(run=run["id"]))
        return
    await confirm(channel_id, run["message"], texts.DELETE_CONFIRM.format(run=run["id"], sent=s["sent"]), [
        button(texts.BTN_DELETE.format(count=s["sent"]), "run_delete", run["id"], "danger"),
        button(texts.BTN_DELETE_NO, "run_dismiss", run["id"]),
    ])


async def _on_ask_delete(payload, ctx):
    await ask_delete(payload["channel_id"], ctx["run_id"])
    return {}


async def _on_delete(_payload, ctx):
    run_id = ctx["run_id"]
    if not (await db.run_stats(run_id))["sent"]:
        return interactive.update_message(texts.DELETE_NOTHING.format(run=run_id))
    return await begin_by_click(await db.get_run(run_id), "delete")


# ---------------------------------------------------------------------------
# Заменить текст
# ---------------------------------------------------------------------------

async def ask_edit(channel_id: str, run_id: int | None = None):
    """Команда edit_broadcast [номер] и кнопка «Заменить текст»."""
    run = await _find(channel_id, run_id)
    if run is None:
        return
    admin.next_text = functools.partial(_preview_edit, run["id"])
    await post_message(channel_id, texts.EDIT_PROMPT.format(run=run["id"]))


async def _on_ask_edit(payload, ctx):
    await ask_edit(payload["channel_id"], ctx["run_id"])
    return {}


async def _preview_edit(run_id: int, text: str, channel_id: str):
    run = await _find(channel_id, run_id)
    if run is None:
        return
    if text == run["message"]:
        await post_message(channel_id, texts.EDIT_SAME_TEXT)
        return
    s = await db.run_stats(run_id)
    unsent = s["total"] - s["sent"]
    question = texts.EDIT_CONFIRM if s["sent"] else texts.EDIT_CONFIRM_NOBODY
    if s["sent"] and unsent:
        question += texts.EDIT_CONFIRM_UNSENT
    # Новый текст едет в самой кнопке: она заменит ровно на то, что показано над ней.
    await confirm(channel_id, text, question.format(run=run_id, sent=s["sent"], unsent=unsent), [
        button(texts.BTN_EDIT.format(count=s["sent"]) if s["sent"] else texts.BTN_ASK_EDIT,
                "run_edit", run_id, "good", text=text),
        button(texts.BTN_EDIT_NO, "run_dismiss", run_id),
    ])


async def _on_edit(_payload, ctx):
    run = await db.get_run(ctx["run_id"])
    if run["message"] == ctx["text"]:
        return interactive.update_message(texts.EDIT_SAME_TEXT)
    return await begin_by_click(run, "edit", ctx["text"])
