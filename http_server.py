"""
HTTP-сервер бота (aiohttp): health-check (/health) и приём нажатий кнопок
Mattermost (/button) с маршрутизацией через dispatch.
"""

from aiohttp import web

import dispatch
from config import BUTTON_PORT, log


async def _health(_request):
    return web.json_response({"status": "ok"})


async def _button(request):
    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"ephemeral_text": "Некорректный запрос."}, status=400)
    response = await dispatch.handle_button(payload)
    return web.json_response(response or {})


def build_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/health", _health)
    app.router.add_post("/button", _button)
    return app


async def start_http_server() -> web.AppRunner:
    app = build_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", BUTTON_PORT)
    try:
        await site.start()
    except OSError as e:
        log.critical("Не удалось запустить HTTP-сервер на порту %s (занят другим процессом?): %s",
                     BUTTON_PORT, e)
        await runner.cleanup()
        raise
    log.info("HTTP-сервер запущен на 0.0.0.0:%s (/health, /button)", BUTTON_PORT)
    return runner
