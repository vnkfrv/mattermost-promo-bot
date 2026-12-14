"""
Живая проверка при каждом старте: база, папка с фото, ИИ-шлюз (на тестовом фото).
Итог уходит в журнал и админу. Запуску бота не мешает: проблемы видно заранее, пока
идёт приём заявок и есть время их исправить.
"""

import os

import admin
import db
import preflight
import storage
import texts
import verify
from config import BOT_PUBLIC_URL, MAGNIT_MODEL, PHOTOS_DIR, TEST_PHOTO_PATH, log

_OK, _WARN, _CRIT = "✅", "⚠️", "❌"
_MIME_BY_EXT = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
}


async def _check_storage():
    if not os.access(PHOTOS_DIR, os.W_OK):
        return _CRIT, f"Фото: нельзя записывать в {PHOTOS_DIR}"
    rel = await db.pool().fetchval("SELECT photo_path FROM participants ORDER BY id DESC LIMIT 1")
    if rel and not os.path.exists(storage.abs_path(rel)):
        return _CRIT, f"Фото: в базе есть заявки, а файла {rel} на диске нет — подключена не та папка data?"
    return _OK, "Фото: папка доступна"


async def _check_ai():
    problems = preflight.selection_problems()
    if problems:
        return _WARN, "ИИ-проверка фото не настроена, отбор не начнётся: " + "; ".join(problems)
    if not TEST_PHOTO_PATH or not os.path.exists(TEST_PHOTO_PATH):
        return _WARN, "ИИ-проверка: нет тестового фото (testphoto.png или .jpg), шлюз не проверен"
    with open(TEST_PHOTO_PATH, "rb") as f:
        content = f.read()
    mime = _MIME_BY_EXT.get(os.path.splitext(TEST_PHOTO_PATH)[1].lower(), "image/jpeg")
    passed, _raw, reason = await verify.verify_photo(content, mime)
    verdict = "соответствует" if passed else f"не соответствует ({reason})"
    return _OK, f"ИИ-проверка ({MAGNIT_MODEL}): работает, тестовое фото — {verdict}"


async def run(status: str):
    """status — строка о том, что сейчас происходит с розыгрышем (её видит админ)."""
    checks = [(_OK, f"База: подключена, заявок: {await db.count_participants()}")]
    for name, check in (("Фото", _check_storage), ("ИИ-проверка", _check_ai)):
        try:
            checks.append(await check())
        except Exception as e:  # noqa: BLE001 — любой сбой здесь и есть результат проверки
            checks.append((_CRIT, f"{name}: ошибка — {e}"))
    checks.append((_OK, f"Кнопки: {BOT_PUBLIC_URL}"))
    for sym, text in checks:
        {_CRIT: log.error, _WARN: log.warning}.get(sym, log.info)("Самопроверка: %s %s", sym, text)
    lines = "\n".join(f"{sym} {text}" for sym, text in checks)
    await admin.notify(f"{texts.STARTUP_REPORT_HEADER} {status}\n\n{lines}")
