"""
Проверка настроек при старте. Печатает отчёт (✓/⚠/✗) в журнал.

  ✗ — без этого бот работать не может, запуск прерывается;
  ⚠ — бот запустится, но это стоит исправить.

Настройки ИИ относятся к ⚠: заявки можно принимать и без них. Перед отбором их
проверяет selection_problems() — пока они не исправлены, отбор не начнётся.
"""

import string
from datetime import timedelta

import texts
from config import (
    ADMIN_USERNAME, AI_CONCURRENCY, AI_RPM, AI_WINDOW_END, AI_WINDOW_START, BOT_PUBLIC_URL,
    BOT_USERNAME, BUTTON_PORT, BUTTON_SECRET, DB_DSN, DB_POOL_MAX, DB_POOL_MIN, MAGNIT_API_KEY,
    MAGNIT_API_URL, MAGNIT_MODEL, MAGNIT_VISION, MAX_AI_ATTEMPTS, MAX_BROADCAST_ATTEMPTS,
    MAX_PHOTO_MB, MAX_UPLOAD_MB, MM_PORT, MM_REQUEST_TIMEOUT_SEC, MM_SCHEME, PHOTO_JPEG_QUALITY, PHOTO_MAX_SIDE,
    PHOTO_TARGET_MB, PHOTO_WAIT_TIMEOUT_MIN, PROMO_END, PROMO_START, SELECTION_DELAY_MINUTES,
    URL, WINNERS_COUNT, log,
)
from db import _redact
from promo import current_phase, now_utc

_OK, _WARN, _CRIT = "✓", "⚠", "✗"


def human(td) -> str:
    total = max(0, int(td.total_seconds()))
    d, rem = divmod(total, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    parts = [f"{n} {u}" for n, u in ((d, "д"), (h, "ч")) if n]
    if m or not parts:
        parts.append(f"{m} мин")
    return " ".join(parts)


def selection_problems() -> list[str]:
    """Чего не хватает, чтобы проверять фото победителей. Пусто — всё готово."""
    p = []
    if not MAGNIT_API_URL:
        p.append("MAGNIT_API_URL не задан")
    if not MAGNIT_API_KEY:
        p.append("MAGNIT_API_KEY не задан")
    if not MAGNIT_VISION:
        p.append("MAGNIT_VISION=false: модель не принимает фото")
    if "TODO" in texts.VISION_SYSTEM_PROMPT:
        p.append("VISION_SYSTEM_PROMPT в texts.py не заполнен")
    return p


# Какие подстановки код передаёт в тексты. Другое имя в {скобках} уронило бы отправку.
KNOWN_FIELDS = {
    "answer", "answered", "approve", "approved", "audience", "count", "csv", "deleted", "done", "end",
    "failed", "found", "fresh", "hours", "idx", "kind", "limit", "logins", "minutes", "missing", "new",
    "no", "old", "parts", "pct", "problems", "reminded", "request", "run", "selection", "sent", "silent",
    "stale", "start", "state", "status", "target", "to_remind", "total", "unsent", "username", "users", "yes",
}


def text_problems() -> list[str]:
    """Ошибки в {подстановках} texts.py: незакрытая скобка или имя, которого код не передаёт."""
    problems = []
    for name, value in vars(texts).items():
        if not name.isupper():
            continue
        items = value.items() if isinstance(value, dict) else [(None, value)]
        for key, text in items:
            if not isinstance(text, str):
                continue
            where = name if key is None else f"{name}[{key!r}]"
            try:
                fields = {f for _, f, _, _ in string.Formatter().parse(text) if f is not None}
            except ValueError as e:
                problems.append(f"{where}: {e} — одиночную фигурную скобку пишите двойной")
                continue
            unknown = sorted(fields - KNOWN_FIELDS)
            if unknown:
                problems.append(f"{where}: неизвестная подстановка {{{unknown[0]}}}")
    return problems


def _utc_hhmm_to_msk(hhmm: str) -> str:
    try:
        hh, mm = hhmm.strip().split(":")
        return f"{(int(hh) + 3) % 24:02d}:{int(mm):02d}"
    except Exception:
        return "?"


def _collect() -> list[tuple[str, str]]:
    c: list[tuple[str, str]] = []

    def need(ok, good, bad=None, level=_CRIT):
        c.append((_OK, good) if ok else (level, bad or good))

    # --- Mattermost (URL/BOT_TOKEN/BOT_USERNAME проверены в config при импорте) ---
    c.append((_OK, f"Mattermost: {URL}, бот @{BOT_USERNAME}"))
    need(MM_SCHEME in ("http", "https"), f"MM_SCHEME: {MM_SCHEME}",
         f"MM_SCHEME: {MM_SCHEME or 'не задан'} (нужно http или https)")
    need(1 <= MM_PORT <= 65535, f"MM_PORT: {MM_PORT}")
    need(ADMIN_USERNAME, f"ADMIN_USERNAME: @{ADMIN_USERNAME}",
         "ADMIN_USERNAME не задан — некому утвердить победителей и получить отчёт")

    # --- БД ---
    need(DB_DSN.startswith(("postgresql://", "postgres://")), f"БД: {_redact(DB_DSN)}",
         "DB_DSN некорректен (нужен postgresql://…)")
    need(1 <= DB_POOL_MIN <= DB_POOL_MAX, f"Пул БД: {DB_POOL_MIN}–{DB_POOL_MAX}",
         f"Пул БД некорректен: DB_POOL_MIN={DB_POOL_MIN}, DB_POOL_MAX={DB_POOL_MAX}")

    # --- Даты ---
    for name, value in (("PROMO_START", PROMO_START), ("PROMO_END", PROMO_END)):
        if value is None:
            c.append((_CRIT, f"{name} не задана или неверный формат (ГГГГ-ММ-ДД ЧЧ:ММ, UTC)"))
    if PROMO_START and PROMO_END:
        if PROMO_END <= PROMO_START:
            c.append((_CRIT, "PROMO_END ≤ PROMO_START — проверьте даты акции"))
        else:
            selection_at = PROMO_END + timedelta(minutes=SELECTION_DELAY_MINUTES)
            c.append((_OK, f"Приём заявок (UTC): с {PROMO_START:%d.%m.%Y %H:%M} по {PROMO_END:%d.%m.%Y %H:%M}, "
                           f"отбор — с {selection_at:%d.%m.%Y %H:%M}"))
            c.append((_OK, "Даты в .env — по UTC; в сообщениях бота — московское время (UTC+3)"))
            now = now_utc()
            c.append((_OK, "По часам: " + {
                "not_started": f"приём ещё не начался (откроется через {human(PROMO_START - now)})",
                "active": f"приём идёт (закроется через {human(PROMO_END - now)})",
                "ended": "приём закрыт",
            }[current_phase(now)]))

    # --- Кнопки: ими участвуют, утверждают победителей и запускают рассылки ---
    need(BOT_PUBLIC_URL.startswith(("http://", "https://")), f"BOT_PUBLIC_URL: {BOT_PUBLIC_URL}",
         f"BOT_PUBLIC_URL: {BOT_PUBLIC_URL or 'не задан'} (нужен полный адрес http://…) — кнопки не будут работать")
    need(BUTTON_SECRET, "BUTTON_SECRET: задан",
         "BUTTON_SECRET пуст — нажатие «Утвердить» и запуск рассылки можно подделать")
    need(1 <= BUTTON_PORT <= 65535, f"BUTTON_PORT: {BUTTON_PORT}")

    # --- Числа ---
    for name, value, low, high in (
        ("MAX_PHOTO_MB", MAX_PHOTO_MB, 1, None),
        ("PHOTO_TARGET_MB", PHOTO_TARGET_MB, 1, None),
        ("PHOTO_MAX_SIDE", PHOTO_MAX_SIDE, 256, None),
        ("PHOTO_JPEG_QUALITY", PHOTO_JPEG_QUALITY, 1, 100),
        ("PHOTO_WAIT_TIMEOUT_MIN", PHOTO_WAIT_TIMEOUT_MIN, 0, None),
        ("WINNERS_COUNT", WINNERS_COUNT, 1, None),
        ("SELECTION_DELAY_MINUTES", SELECTION_DELAY_MINUTES, 0, None),
        ("AI_RPM", AI_RPM, 1, None),
        ("AI_CONCURRENCY", AI_CONCURRENCY, 1, None),
        ("MAX_AI_ATTEMPTS", MAX_AI_ATTEMPTS, 1, None),
        ("MAX_BROADCAST_ATTEMPTS", MAX_BROADCAST_ATTEMPTS, 1, None),
        ("MAX_UPLOAD_MB", MAX_UPLOAD_MB, 1, None),
        ("MM_REQUEST_TIMEOUT_SEC", MM_REQUEST_TIMEOUT_SEC, 5, 300),
    ):
        if value < low or (high is not None and value > high):
            c.append((_CRIT, f"{name}={value}: допустимо от {low}" + (f" до {high}" if high else "")))
    c.append((_OK, f"Фото: до {MAX_PHOTO_MB} МБ, сжатие до {PHOTO_TARGET_MB} МБ и {PHOTO_MAX_SIDE}px, "
                   + (f"ждём {PHOTO_WAIT_TIMEOUT_MIN} мин" if PHOTO_WAIT_TIMEOUT_MIN else "ждём без ограничения")))
    c.append((_OK, f"Победителей: {WINNERS_COUNT}; ИИ-проверка {AI_WINDOW_START}–{AI_WINDOW_END} UTC "
                   f"({_utc_hhmm_to_msk(AI_WINDOW_START)}–{_utc_hhmm_to_msk(AI_WINDOW_END)} МСК), "
                   f"до {AI_RPM} запросов в минуту, модель {MAGNIT_MODEL}"))

    # --- ИИ и тексты ---
    for problem in text_problems():
        c.append((_CRIT, f"texts.py, {problem}"))
    for problem in selection_problems():
        c.append((_WARN, f"{problem} — отбор победителей не начнётся"))
    for name in ("WELCOME", "RULES_FULL", "WIN_MESSAGE", "AFTER_ANSWER"):
        value = getattr(texts, name)
        if not value.strip() or "TODO" in value:
            c.append((_WARN, f"{name} в texts.py не заполнен"))
    return c


def log_report() -> int:
    """Печатает отчёт; возвращает число критичных проблем (✗)."""
    checks = _collect()
    log.info("═══════════ Проверка настроек ═══════════")
    for sym, msg in checks:
        {_CRIT: log.error, _WARN: log.warning}.get(sym, log.info)("  %s %s", sym, msg)
    n_crit = sum(s == _CRIT for s, _ in checks)
    n_warn = sum(s == _WARN for s, _ in checks)
    log.info("Итог: критичных %d, предупреждений %d", n_crit, n_warn)
    return n_crit
