"""
Точка входа акционного бота. Один процесс ведёт розыгрыш от начала до конца:

  приём заявок          — collector.py (до PROMO_END);
  отбор победителей     — selection.py (сам, после PROMO_END);
  рассылки победителям  — broadcast.py (после «Утвердить»);
  запросы данных        — data_request.py и answers.py;
  команды админа        — commands.py.

Что бот делает в данный момент, решает stage.py по часам и фазе из БД. Перезапуск в
любой момент безопасен: работа продолжается с сохранённой фазы.

Код выхода: 0 — остановили штатно, 1 — сбой (Docker перезапустит контейнер).
"""

import asyncio
import contextlib
import json
import signal
import sys
from concurrent.futures import ThreadPoolExecutor

from mattermostdriver.websocket import Websocket

import admin
import answers
import broadcast
import collector
import commands
import common
import data_request
import db
import delivery
import preflight
import selection
import selfcheck
from common import driver, is_direct_channel, run_in_thread, validate_connection
from config import BOT_USERNAME, DB_DSN, log
from http_server import start_http_server

# Столько сообщений обрабатываем одновременно, остальные ждут очереди.
_MAX_PARALLEL = 50
_limit = asyncio.Semaphore(_MAX_PARALLEL)
_handlers: set[asyncio.Task] = set()


# ---------------------------------------------------------------------------
# Приём сообщений
# ---------------------------------------------------------------------------

async def _on_ws_event(raw):
    """Событие websocket. Обработка — отдельной задачей: драйвер обрывает обработчик
    через 30 с, а пока он занят, не читает следующие события."""
    task = asyncio.create_task(_handle_event(raw))
    _handlers.add(task)
    task.add_done_callback(_handlers.discard)


async def _handle_event(raw):
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        log.warning("Событие websocket не разобрано")
        return
    if data.get("event") != "posted":
        return
    # Сообщения одного человека — строго по очереди, в порядке отправки: иначе текст,
    # присланный сразу за командой write_message, мог бы обработаться раньше неё.
    async with _in_order(_sender(data)), _limit:
        try:
            await _handle_post(data)
        except Exception as e:
            log.exception("Ошибка обработки сообщения: %s", e)


def _sender(data) -> str:
    try:
        return json.loads((data.get("data") or {}).get("post") or "{}").get("user_id") or ""
    except ValueError:
        return ""


_queues: dict[str, list] = {}   # user_id -> [замок, сколько сообщений ждёт или в работе]


@contextlib.asynccontextmanager
async def _in_order(user_id: str):
    entry = _queues.setdefault(user_id, [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if not entry[1]:
            _queues.pop(user_id, None)


async def _handle_post(data):
    meta = data.get("data") or {}
    if not meta.get("post"):
        return
    post = json.loads(meta["post"])
    username = (meta.get("sender_name") or "").lstrip("@")
    user_id = post.get("user_id")
    message = post.get("message") or ""
    channel_id = post.get("channel_id")
    has_files = bool(post.get("file_ids"))

    # Свои сообщения, системные посты (type не пустой) и пустые — мимо.
    if user_id == common.BOT_ID or username == BOT_USERNAME or post.get("type"):
        return
    if not message.strip() and not has_files:
        return
    # Тип канала берём из события (без лишнего REST); фолбэк — запрос.
    channel_type = meta.get("channel_type")
    if not (channel_type == "D" if channel_type else await is_direct_channel(channel_id)):
        return

    # Текст не пишем в журнал: личные данные и объём.
    log.info("[%s] сообщение (%d симв.)%s", username, len(message), " [+файл]" if has_files else "")
    if await admin.is_admin(user_id, username):
        if await commands.handle(message, channel_id, has_files):
            return
    if await answers.handle(post, user_id, message, channel_id):
        return
    await collector.handle_dm(post, username, user_id, message, channel_id)


# ---------------------------------------------------------------------------
# Работа бота
# ---------------------------------------------------------------------------

async def _cancel(*tasks):
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _startup_report():
    try:
        await selfcheck.run(await commands.status())
    except Exception as e:
        log.exception("Самопроверка при старте не удалась: %s", e)


async def _serve() -> int:
    """Работает до сигнала остановки (0) или падения websocket (1)."""
    for module in (collector, selection, broadcast, data_request, answers):
        module.register_actions()
    http_runner = await start_http_server()
    tasks = []
    try:
        await admin.resolve()
        await broadcast.resume()

        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop_event.set)

        driver.websocket = Websocket(driver.options, driver.client.token)
        ws_task = asyncio.create_task(driver.websocket.connect(_on_ws_event))
        stop_task = asyncio.create_task(stop_event.wait())
        tasks = [
            ws_task, stop_task,
            asyncio.create_task(collector.sweep_pending()),
            asyncio.create_task(selection.run()),
            asyncio.create_task(_startup_report()),
        ]
        log.info("Бот запущен.")
        await asyncio.wait({ws_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        if stop_event.is_set():
            return 0
        log.error("Websocket завершился: %s", ws_task.exception() if not ws_task.cancelled() else "отменён")
        return 1
    finally:
        if getattr(driver, "websocket", None):
            driver.websocket.disconnect()
        await _cancel(*tasks, *_handlers)
        await delivery.stop()
        await http_runner.cleanup()
        log.info("Бот остановлен.")


async def main() -> int:
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=32))
    if preflight.log_report() > 0:
        log.critical("Запуск прерван: исправьте отмеченные (✗) переменные в .env.")
        return 1
    try:
        await run_in_thread(driver.login)
    except Exception as e:
        log.critical("Не удалось выполнить login в Mattermost: %s", e)
        return 1
    common.set_bot_id(validate_connection()["id"])
    try:
        await db.connect()
    except Exception as e:
        log.critical("Не удалось подключиться к БД (%s): %s", db._redact(DB_DSN), e)
        return 1
    try:
        return await _serve()
    finally:
        await db.close()


if __name__ == "__main__":
    try:
        code = asyncio.run(main())
    except KeyboardInterrupt:
        code = 0
    except Exception as e:  # noqa: BLE001
        log.critical("Необработанная ошибка: %s", e, exc_info=True)
        code = 1
    sys.exit(code)
