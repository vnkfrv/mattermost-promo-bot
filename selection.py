"""
Розыгрыш: отбор победителей, отчёт админу, замены и утверждение (ТЗ 4–6).

После PROMO_END + SELECTION_DELAY_MINUTES бот сам:
  1) случайно выбирает WINNERS_COUNT заявок;
  2) проверяет их фото через ИИ в ночном окне, вместо не прошедших добирает новых;
  3) отправляет админу отчёт: CSV, архивы с фото и кнопку «Утвердить».

Дальше решает админ: заменить кого-то (`change_USERNAME`) или нажать «Утвердить» —
только тогда победители получат сообщение (см. broadcast.py).

Фаза и результаты лежат в БД: перезапуск продолжает с того же места.
"""

import asyncio
from datetime import timedelta

import admin
import broadcast
import db
import dispatch
import interactive
import preflight
import report
import storage
import texts
import verify
from common import post_message, run_in_thread
from config import (
    AI_CONCURRENCY,
    MAX_AI_ATTEMPTS,
    PROMO_END,
    SELECTION_DELAY_MINUTES,
    WINNERS_COUNT,
    log,
)
from promo import current_phase, in_ai_window, now_utc, to_moscow

# Команда start_selection: начать отбор, не дожидаясь задержки после PROMO_END.
_manual_start = asyncio.Event()

# Шлюз ИИ недоступен: после стольких неудач подряд пишем админу и реже пробуем.
_PROVIDER_FAIL_LIMIT = 3
_PROVIDER_BACKOFF = 60
_WINDOW_SLEEP = 60
# Повтор после неожиданной ошибки (БД, сеть): пауза растёт до максимума.
_RETRY_BACKOFF = 30
_RETRY_MAX = 600
# Начало причины отказа, если фото так и не удалось проверить: это не оценка самого фото.
_CHECK_FAILED = "сбой проверки"


def register_actions():
    dispatch.register("approve", _on_approve)
    dispatch.register("replace_yes", _on_replace_yes)
    dispatch.register("replace_no", _on_replace_no)


def start_at():
    """Когда отбор начнётся сам (UTC)."""
    return PROMO_END + timedelta(minutes=SELECTION_DELAY_MINUTES)


# ---------------------------------------------------------------------------
# Ход розыгрыша
# ---------------------------------------------------------------------------

async def run():
    """Фоновая задача на всё время работы бота. Неожиданная ошибка не останавливает
    розыгрыш: шаг повторяется с сохранённой в БД фазы."""
    backoff = _RETRY_BACKOFF
    while True:
        try:
            await _run_steps()
            return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("Сбой отбора: %s", e)
            await admin.notify(texts.PIPELINE_ERROR)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, _RETRY_MAX)


async def _run_steps():
    if db.cached_phase() == "collecting":
        await _wait_start()
        await db.advance_phase("collecting", "selecting")
        await admin.notify(texts.SELECTION_STARTED.format(
            count=await db.count_participants(), target=WINNERS_COUNT))
    if db.cached_phase() == "selecting":
        await _form_pool()
        await db.advance_phase("selecting", "verifying")
    if db.cached_phase() == "verifying":
        problems = preflight.selection_problems()
        if problems:
            # Без настроек ИИ все кандидаты были бы отклонены. Ждём исправления .env:
            # он читается при старте, после перезапуска отбор продолжится отсюда.
            log.error("Отбор остановлен до исправления настроек: %s", "; ".join(problems))
            await admin.notify(texts.SELECTION_BLOCKED.format(problems="\n".join(f"• {p}" for p in problems)))
            return
        await _verify_all()
        await db.advance_phase("verifying", "report")
    if db.cached_phase() == "report":
        await _send_report()
        # Не сработает, если админ уже нажал «Утвердить», пока догружались архивы.
        await db.advance_phase("report", "report_sent")


async def _wait_start():
    """Ждёт PROMO_END + задержку или команду start_selection."""
    log.info("Отбор начнётся %s UTC", start_at().strftime("%d.%m.%Y %H:%M"))
    while not _manual_start.is_set():
        remaining = (start_at() - now_utc()).total_seconds()
        if remaining <= 0:
            return
        try:
            await asyncio.wait_for(_manual_start.wait(), timeout=min(remaining, 300))
        except asyncio.TimeoutError:
            pass


async def start_now(channel_id: str):
    """Команда start_selection."""
    if db.cached_phase() != "collecting":
        await post_message(channel_id, texts.SELECTION_ALREADY)
        return
    if current_phase() != "ended":
        # Иначе заявки, поданные позже, в розыгрыш не попали бы.
        await post_message(channel_id, texts.SELECTION_TOO_EARLY.format(
            end=to_moscow(PROMO_END).strftime("%d.%m.%Y %H:%M")))
        return
    _manual_start.set()


async def _form_pool():
    if await db.count_selection_any() > 0:
        log.info("Кандидаты уже выбраны — продолжаю")
        return
    total = await db.count_participants()
    drawn = await db.draw_candidates(min(WINNERS_COUNT, total))
    log.info("Выбрано кандидатов: %d (заявок %d, нужно победителей %d)", drawn, total, WINNERS_COUNT)


# ---------------------------------------------------------------------------
# ИИ-проверка фото
# ---------------------------------------------------------------------------

async def _verify_all():
    target = WINNERS_COUNT
    fail_streak = 0
    down_notified = False
    while True:
        approved = await db.count_selection("approved")
        await db.set_progress(approved, target)
        if approved >= target:
            break
        if await db.count_verifiable(MAX_AI_ATTEMPTS) == 0:
            break  # проверять больше некого
        if not in_ai_window():
            await admin.notify(texts.SELECTION_PROGRESS_NIGHT.format(
                pct=approved * 100 // target, done=approved, total=target))
            while not in_ai_window():
                await asyncio.sleep(_WINDOW_SLEEP)
            continue
        batch = await db.get_candidate_batch(min(AI_CONCURRENCY, target - approved), MAX_AI_ATTEMPTS)
        results = await asyncio.gather(*(_verify_one(r) for r in batch))

        # Весь батч упёрся в недоступный шлюз: ждём и не тратим попытки кандидатов.
        if all(outcome == "provider_down" for _pid, outcome, _raw, _reason in results):
            fail_streak += 1
            log.warning("ИИ-шлюз, похоже, недоступен (серия неудач %d)", fail_streak)
            if fail_streak >= _PROVIDER_FAIL_LIMIT and not down_notified:
                await admin.notify(texts.PROVIDER_DOWN.format(done=approved, total=target))
                down_notified = True
            await asyncio.sleep(_PROVIDER_BACKOFF if fail_streak >= _PROVIDER_FAIL_LIMIT else 2)
            continue
        fail_streak = 0
        down_notified = False
        for result in results:
            await _apply_result(*result)

    log.info("ИИ-проверка завершена: прошли %d из %d", approved, target)
    if 0 < approved < target:
        await admin.notify(texts.POOL_EXHAUSTED.format(count=approved, total=target))


async def _verify_one(row):
    """(participant_id, outcome, raw, reason). outcome: pass|fail|missing|provider_down|error.

    provider_down — шлюз недоступен; error — ответ получен, но не разобран."""
    pid = row["participant_id"]
    try:
        content = await run_in_thread(_read, storage.abs_path(row["photo_path"]))
    except OSError:
        return pid, "missing", "", "фото недоступно"
    try:
        # На диске всегда JPEG (см. storage.py), каким бы ни был исходный файл.
        passed, raw, reason = await verify.verify_photo(content, "image/jpeg")
    except verify.AIProviderError as e:
        return pid, "provider_down", "", str(e)
    except Exception as e:  # noqa: BLE001 — неразборчивый ответ или ошибка именно этого фото
        log.warning("Ошибка проверки фото (заявка %s): %s", pid, e)
        return pid, "error", "", str(e)
    return pid, "pass" if passed else "fail", raw, reason


def _read(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


async def _apply_result(pid, outcome, raw, reason):
    if outcome == "pass":
        await db.set_selection_state(pid, "approved", raw, "")
        return
    if outcome not in ("fail", "missing"):
        # Ответ не разобран или разовый сбой шлюза: даём ещё попытки, потом отклоняем,
        # чтобы один «проблемный» кандидат не остановил весь отбор.
        if await db.increment_attempts(pid) < MAX_AI_ATTEMPTS:
            return
        reason = f"{_CHECK_FAILED}: {reason or 'исчерпаны попытки ИИ-проверки'}"
    await db.set_selection_state(pid, "rejected", raw, reason)
    await db.draw_candidates(1)


# ---------------------------------------------------------------------------
# Отчёт админу
# ---------------------------------------------------------------------------

async def _send_report():
    rows = await db.list_approved()
    if not rows:
        log.warning("Победителей нет — отчёт не формируется")
        await admin.notify(texts.NO_WINNERS)
        return
    channel = await admin.channel()
    if channel is None:
        # Фазу не двигаем: run() повторит, когда админ найдётся (или сам напишет боту).
        raise RuntimeError("админ не найден — отчёт не отправлен, проверьте ADMIN_USERNAME")

    csv_path, zip_parts = await run_in_thread(report.build_report, rows)
    csv_id = await interactive.upload_with_retry(channel, csv_path)
    await interactive.post_with_actions(
        channel,
        texts.ADMIN_REPORT.format(count=len(rows), parts=len(zip_parts), approve=texts.BTN_APPROVE),
        [_approve_button()],
        file_ids=[csv_id] if csv_id else None,
    )

    lost = await interactive.post_files(channel, zip_parts, texts.REPORT_PHOTOS_PART)
    failed = await db.rejected_without_verdict(_CHECK_FAILED)
    if failed:
        log.warning("Не прошли из-за сбоев проверки, а не по фото: %s", ", ".join("@" + u for u in failed))
        await post_message(channel, texts.REPORT_CHECK_FAILED.format(
            count=len(failed), users=", ".join("@" + u for u in failed[:50]) + (" …" if len(failed) > 50 else "")))
    if csv_id is None or lost:
        await post_message(channel, texts.REPORT_UPLOAD_ISSUES.format(
            csv="ок" if csv_id else "не загружен", failed=lost, total=len(zip_parts)))
    log.info("Отчёт отправлен админу: победителей %d, архивов %d из %d", len(rows), len(zip_parts) - lost, len(zip_parts))


def _approve_button():
    return interactive.make_action(texts.BTN_APPROVE, {"action": "approve"}, style="good")


# ---------------------------------------------------------------------------
# Замена победителя: change_USERNAME и кнопки под предложением
# ---------------------------------------------------------------------------

async def change(username: str, channel_id: str):
    phase = db.cached_phase()
    if phase in ("broadcasting", "done"):
        await post_message(channel_id, texts.CHANGE_TOO_LATE)
    elif phase not in ("report", "report_sent"):
        await post_message(channel_id, texts.CHANGE_NOT_YET)
    elif (old_pid := await db.get_approved_participant_id(username)) is None:
        await post_message(channel_id, texts.CHANGE_NOT_A_WINNER.format(username=username))
    elif not await _offer(channel_id, old_pid, username):
        await post_message(channel_id, texts.CHANGE_NO_CANDIDATE)


async def _offer(channel_id, old_pid, old_username) -> bool:
    """Предлагает админу случайного кандидата. False, если предлагать некого."""
    cand = await db.offer_replacement()
    if cand is None:
        return False
    # Всё нужное — в самих кнопках: предложение переживёт перезапуск бота.
    ctx = {"old_pid": old_pid, "old_username": old_username,
           "new_pid": cand["id"], "new_username": cand["username"]}
    fid = await interactive.upload_local_file(channel_id, storage.abs_path(cand["photo_path"]))
    await interactive.post_with_actions(
        channel_id,
        texts.CHANGE_OFFER.format(old=old_username, new=cand["username"],
                                  yes=texts.BTN_REPLACE_YES, no=texts.BTN_REPLACE_NO),
        [
            interactive.make_action(texts.BTN_REPLACE_YES, {"action": "replace_yes", **ctx}, style="good"),
            interactive.make_action(texts.BTN_REPLACE_NO, {"action": "replace_no", **ctx}, style="danger"),
        ],
        file_ids=[fid] if fid else None,
    )
    return True


async def _on_replace_yes(payload):
    if not admin.is_admin_click(payload):
        return {"ephemeral_text": texts.NOT_ALLOWED}
    ctx = payload.get("context") or {}
    old, new = ctx.get("old_username", ""), ctx.get("new_username", "")
    result = await db.replace_winner(ctx.get("old_pid"), ctx.get("new_pid"))
    if result == "ok":
        return interactive.update_message(texts.CHANGE_DONE.format(old=old, new=new, approve=texts.BTN_APPROVE),
                       [_approve_button()])
    return interactive.update_message({
        "too_late": texts.CHANGE_TOO_LATE,
        "already": texts.CHANGE_ALREADY_REPLACED.format(username=old),
    }.get(result, texts.CHANGE_STALE))


async def _on_replace_no(payload):
    if not admin.is_admin_click(payload):
        return {"ephemeral_text": texts.NOT_ALLOWED}
    ctx = payload.get("context") or {}
    if not await db.reject_offer(ctx.get("new_pid")):
        return interactive.update_message(texts.CHANGE_STALE)
    if db.cached_phase() not in ("report", "report_sent"):
        return interactive.update_message(texts.CHANGE_TOO_LATE)
    old = ctx.get("old_username", "")
    if await db.get_selection_state(ctx.get("old_pid")) != "approved":
        return interactive.update_message(texts.CHANGE_ALREADY_REPLACED.format(username=old))
    if not await _offer(payload.get("channel_id"), ctx.get("old_pid"), old):
        return interactive.update_message(texts.CHANGE_NO_CANDIDATE)
    return interactive.update_message(texts.CHANGE_NEXT.format(new=ctx.get("new_username", "")))


# ---------------------------------------------------------------------------
# «Утвердить»
# ---------------------------------------------------------------------------

async def _on_approve(payload):
    if not admin.is_admin_click(payload):
        return {"ephemeral_text": texts.NOT_ALLOWED}
    if not texts.WIN_MESSAGE.strip():
        return {"ephemeral_text": texts.BROADCAST_EMPTY_TEXT}
    count = await db.count_selection("approved")
    if count == 0:
        return {"ephemeral_text": texts.BROADCAST_NO_WINNERS}
    if await broadcast.is_busy():        # например, идёт запрос данных
        return {"ephemeral_text": texts.BROADCAST_IN_PROGRESS}
    # Ровно одно нажатие запускает рассылку, даже если кнопок «Утвердить» несколько.
    try:
        run_id = await db.begin_win_run(texts.WIN_MESSAGE)
    except db.Busy:
        return {"ephemeral_text": texts.BROADCAST_IN_PROGRESS}
    if run_id is None:
        return {"ephemeral_text": texts.BROADCAST_ALREADY}
    broadcast.launch_win(run_id)
    return interactive.update_message(texts.APPROVED_BROADCASTING.format(count=count),
                                      broadcast.stop_actions(run_id))
