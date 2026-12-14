"""
Движок рассылок: отправляет, правит, удаляет сообщение у каждого получателя или напоминает
тем, кто не ответил на запрос данных.

Операция (op) и её статус — в broadcast_runs, итог по каждому человеку — в deliveries,
поэтому любую можно остановить, продолжить и повторить для тех, у кого не вышло.
Одновременно выполняется не больше одной. Разговор с админом — в broadcast.py.
"""

import asyncio

from mattermostdriver.exceptions import (
    InvalidOrMissingParameters, NotEnoughPermissions, ResourceNotFound,
)

import admin
import answers
import db
import interactive
import texts
from common import driver, run_in_thread
from config import BROADCAST_DELAY_MS, MAX_BROADCAST_ATTEMPTS, log

# Пауза, если ВЕСЬ батч упал (вероятно, MM или сеть недоступны), и при 429 без Retry-After.
_BACKOFF = 30
_BATCH = 100
# Сколько батчей подряд терпим рейт-лимит без единого успеха, прежде чем прерваться.
_MAX_THROTTLE_STREAK = 10
# Сколько ждём текущее сообщение при остановке бота. Docker даёт на всё 10 секунд.
_STOP_TIMEOUT = 7
# Правка и удаление: сообщения уже нет, нет прав или вышел срок правки — повтор не поможет.
_HOPELESS = (InvalidOrMissingParameters, NotEnoughPermissions, ResourceNotFound)

_task: asyncio.Task | None = None
_halt = asyncio.Event()
_shutdown = False


def busy() -> bool:
    return _task is not None and not _task.done()


def launch(run_id: int, op: str, on_finish):
    """Запускает операцию фоном. В БД рассылка уже должна быть в статусе running.

    on_finish(run_id, op, outcome) — итог для админа: done | stopped | throttled | failed."""
    global _task, _halt, _shutdown
    _halt, _shutdown = asyncio.Event(), False
    _task = asyncio.create_task(_work(run_id, op, on_finish))


def halt():
    """Остановиться, закончив с текущим получателем.

    Обрывать задачу нельзя: сообщение уйдёт, а его номер потеряется — ни удалить его
    потом, ни понять, что человек его уже получил."""
    _halt.set()


async def stop():
    """Остановка бота. Операция остаётся в статусе running — её подхватит broadcast.resume()."""
    global _shutdown
    if not busy():
        return
    _shutdown = True
    halt()
    await asyncio.wait({_task}, timeout=_STOP_TIMEOUT)
    _task.cancel()
    await asyncio.gather(_task, return_exceptions=True)


async def _pause(seconds: float):
    """Пауза, которую прерывает остановка."""
    if seconds > 0:
        try:
            await asyncio.wait_for(_halt.wait(), seconds)
        except asyncio.TimeoutError:
            pass


async def _work(run_id: int, op: str, on_finish):
    try:
        run = await db.get_run(run_id)
        outcome = await _process(run, op)
        if outcome == "stopped" and _shutdown:
            return
        if outcome == "done" and op == "send" and run["kind"] == "win":
            await db.advance_phase("broadcasting", "done")
    except Exception as e:  # noqa: BLE001 — фоновая задача: сбой в лог и админу
        log.exception("Сбой рассылки №%d (%s): %s", run_id, op, e)
        outcome = "failed"
    try:
        await db.finish_run(run_id, "done" if outcome == "done" else "interrupted")
        await on_finish(run_id, op, outcome)
    except Exception as e:  # noqa: BLE001
        log.exception("Не удалось подвести итог рассылки №%d: %s", run_id, e)
        await admin.notify(texts.BROADCAST_FAILED.format(run=run_id))


async def _process(run, op: str) -> str:
    """Проходит всех, для кого операция ещё не выполнена. done | stopped | throttled."""
    run_id = run["id"]
    streak = 0
    while True:
        batch = await db.get_batch(run_id, op, _BATCH, MAX_BROADCAST_ATTEMPTS)
        if not batch:
            return "done"
        failed = succeeded = 0
        throttled = False
        for row in batch:
            if _halt.is_set():
                return "stopped"
            try:
                result = await _call(run, op, row)
            except Exception as e:  # noqa: BLE001
                wait = _rate_limited_delay(e)
                if wait is not None:
                    # Рейт-лимит — не вина получателя: попытку не тратим, ждём и берём
                    # оставшихся заново.
                    log.warning("Рейт-лимит MM при рассылке — пауза %.0fс", wait)
                    await _pause(wait)
                    throttled = True
                    break
                log.warning("Рассылка №%d (%s): @%s — ошибка: %s", run_id, op, row["username"], e)
                if op != "send" and isinstance(e, _HOPELESS):
                    await db.mark_error(run_id, row["participant_id"], str(e), MAX_BROADCAST_ATTEMPTS)
                else:
                    failed += 1
                    await db.mark_error(run_id, row["participant_id"], str(e))
            else:
                await _mark(run_id, op, row["participant_id"], result)
                succeeded += 1
            await _pause(BROADCAST_DELAY_MS / 1000.0)
        if throttled:
            # Любой успех сбрасывает счётчик: прогресс есть — ждём дальше.
            streak = 0 if succeeded else streak + 1
            if streak > _MAX_THROTTLE_STREAK:
                log.error("Рейт-лимит MM не отступает — прерываю рассылку №%d", run_id)
                return "throttled"
            continue
        streak = 0
        if failed == len(batch):
            log.warning("Весь батч рассылки с ошибками — пауза %dс", _BACKOFF)
            await _pause(_BACKOFF)


def reminder_text(run) -> str:
    return texts.REMIND_HEAD + run["message"]


async def _call(run, op: str, row):
    """Запросы в Mattermost для одного получателя. Для новых сообщений — (channel_id, post_id)."""
    if op in ("send", "remind"):
        text = run["message"] if op == "send" else reminder_text(run)
        attachment = answers.attachment(run) if run["kind"] == "request" else None
        return await interactive.dm_text_strict(row["user_id"], text, attachment)
    if op == "edit":
        await run_in_thread(driver.posts.patch_post, row["post_id"], options={"message": run["message"]})
        for post_id in row["remind_ids"]:
            await run_in_thread(driver.posts.patch_post, post_id, options={"message": reminder_text(run)})
        return None
    for post_id in (row["post_id"], *row["remind_ids"]):
        try:
            await run_in_thread(driver.posts.delete_post, post_id)
        except ResourceNotFound:
            log.info("Рассылка №%d: сообщения @%s уже нет", run["id"], row["username"])
    return None


async def _mark(run_id: int, op: str, pid: int, result):
    if op == "send":
        await db.mark_sent(run_id, pid, *result)
    elif op == "remind":
        await db.mark_reminded(run_id, pid, result[1])
    elif op == "edit":
        await db.mark_edited(run_id, pid)
    else:
        await db.mark_deleted(run_id, pid)


def _rate_limited_delay(exc) -> float | None:
    """Пауза в секундах, если это рейт-лимит MM (429), иначе None.

    mattermostdriver не всегда даёт доступ к .response, поэтому смотрим и текст."""
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None)
    text = str(exc).lower()
    if status == 429 or "too many requests" in text or "rate limit" in text:
        try:
            ra = float(resp.headers.get("Retry-After", "")) if resp is not None else 0.0
            if ra > 0:
                return min(ra, 300.0)
        except (TypeError, ValueError, AttributeError):
            pass
        return float(_BACKOFF)
    return None
