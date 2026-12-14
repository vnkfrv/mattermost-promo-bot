"""
Время акции и окно работы ИИ. Всё считается в UTC.

Даты PROMO_START/PROMO_END и окно ИИ задаются в .env по UTC. Пользователю даты
показываем в московском времени (UTC+3) через to_moscow().

Здесь только часы: not_started | active | ended. Что бот делает прямо сейчас, решает
stage.py — он учитывает ещё и фазу розыгрыша из БД.
"""

from datetime import datetime, time

from config import AI_WINDOW_END, AI_WINDOW_START, MSK, PROMO_END, PROMO_START, UTC, log


def now_utc() -> datetime:
    return datetime.now(UTC)


def to_moscow(dt: datetime) -> datetime:
    """UTC-aware datetime -> московское время (UTC+3) для отображения пользователю."""
    return dt.astimezone(MSK)


def current_phase(now: datetime | None = None) -> str:
    """Фаза акции по часам: 'not_started' | 'active' | 'ended'."""
    now = now or now_utc()
    if PROMO_START is None:
        return "not_started"
    if now < PROMO_START:
        return "not_started"
    if PROMO_END is not None and now > PROMO_END:
        return "ended"
    return "active"


# ---------------------------------------------------------------------------
# Окно работы ИИ (может идти через полночь: 20:00..03:00 UTC = 23:00..06:00 МСК)
# ---------------------------------------------------------------------------

def _parse_hhmm(raw: str, default: time) -> time:
    try:
        hh, mm = raw.strip().split(":")
        return time(int(hh), int(mm), tzinfo=UTC)
    except Exception:
        log.error("Некорректное время окна ИИ %r — использую %s", raw, default)
        return default


# Разбираем один раз при старте: in_ai_window() зовётся на каждый батч проверки.
_WINDOW = (
    _parse_hhmm(AI_WINDOW_START, time(20, 0, tzinfo=UTC)),
    _parse_hhmm(AI_WINDOW_END, time(3, 0, tzinfo=UTC)),
)


def in_ai_window(now: datetime | None = None) -> bool:
    """True, если сейчас (UTC) внутри окна работы ИИ."""
    t = (now or now_utc()).timetz()
    start, end = _WINDOW
    if start <= end:
        return start <= t <= end
    return t >= start or t <= end
