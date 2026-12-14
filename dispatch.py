"""
Реестр обработчиков нажатий кнопок Mattermost.

Модули (collector, selection, broadcast) регистрируют обработчики по имени действия
(context.action); http_server вызывает handle_button для входящего POST /button.
Ответ — dict в формате интерактивных сообщений MM (update / ephemeral_text).
"""

import hmac

from config import BUTTON_SECRET, log

ACTION_HANDLERS = {}


def register(action: str, handler):
    ACTION_HANDLERS[action] = handler


async def handle_button(payload: dict) -> dict:
    context = payload.get("context", {}) or {}

    # Проверка подлинности: секрет должен совпасть с BUTTON_SECRET (пусто — выкл).
    if BUTTON_SECRET and not hmac.compare_digest(
            str(context.get("_secret") or "").encode(), BUTTON_SECRET.encode()):
        log.warning("Отклонён /button с неверным секретом (action=%r)", context.get("action"))
        return {"ephemeral_text": "Запрос не прошёл проверку подлинности."}

    action = context.get("action")
    handler = ACTION_HANDLERS.get(action)
    if handler is None:
        log.warning("Нажата кнопка с неизвестным действием: %r", action)
        return {"ephemeral_text": "Неизвестное или устаревшее действие."}
    try:
        return await handler(payload) or {}
    except Exception as e:
        log.exception("Ошибка обработки кнопки %r: %s", action, e)
        return {"ephemeral_text": "Произошла ошибка. Попробуйте ещё раз."}
