"""
Конфигурация акционного бота: логирование, чтение .env, подключение к Mattermost,
даты акции, хранилище (Postgres + фото), приём фото, отбор победителей и рассылки.

Валидация в два слоя:
  1) здесь при импорте — жёстко обязательные для старта процесса (URL/BOT_TOKEN/
     BOT_USERNAME): без них клиент MM не создать, сразу выходим;
  2) `preflight.log_report()` при старте main — полная проверка ВСЕХ переменных с
     понятным отчётом (✓/⚠/✗) и окном приёма заявок; при ошибках бот не стартует.

Один бот ведёт розыгрыш целиком: до PROMO_END принимает заявки, после — отбирает
победителей, рассылает сообщения и отвечает пользователям. Даты обязательны.
"""

import logging
import os
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("votebot")

# Даты в .env задаются по UTC (время сервера — тестовый стенд в UTC). Внутри всё
# сравнивается в UTC; пользователю даты ПОКАЗЫВАЕМ в московском времени (UTC+3).
UTC = timezone.utc
MSK = ZoneInfo("Europe/Moscow")  # фиксированный UTC+3, для отображения пользователю

# ---------------------------------------------------------------------------
# Жёстко обязательные переменные (без них не создать MM-клиент) — проверяем сразу
# ---------------------------------------------------------------------------

_REQUIRED_ENV_VARS = ["URL", "BOT_TOKEN", "BOT_USERNAME"]

_missing = [v for v in _REQUIRED_ENV_VARS if not os.getenv(v)]
if _missing:
    for _v in _missing:
        log.critical("Отсутствует обязательная переменная окружения: %s", _v)
    log.critical("Проверьте .env — обязательны: %s", ", ".join(_REQUIRED_ENV_VARS))
    sys.exit(1)


def _env_int(name, default):
    raw = os.getenv(name, str(default))
    try:
        return int(raw)
    except ValueError:
        log.error("Некорректное значение %s=%r — использую %s", name, raw, default)
        return default


def _env_bool(name, default):
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "да")


# Форматы даты, которые принимаем в PROMO_START/PROMO_END.
_DATE_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%d.%m.%Y %H:%M")


def _env_dt(name):
    """'ГГГГ-ММ-ДД ЧЧ:ММ' (UTC) -> aware datetime UTC. Пусто/битый формат -> None (+лог)."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    log.error("Некорректная дата %s=%r — ожидается 'ГГГГ-ММ-ДД ЧЧ:ММ' (UTC).", name, raw)
    return None


# ---------------------------------------------------------------------------
# Mattermost
# ---------------------------------------------------------------------------

URL = os.getenv("URL")
BOT_TOKEN = os.getenv("BOT_TOKEN")
BOT_USERNAME = os.getenv("BOT_USERNAME")
MM_SCHEME = (os.getenv("MM_SCHEME", "https") or "").strip().lower()
MM_PORT = _env_int("MM_PORT", 443)
# Сколько ждать ответа Mattermost на один запрос, с. Без предела зависший запрос навсегда
# занимает поток: рассылка встаёт и не слушается даже кнопки «Отменить».
MM_REQUEST_TIMEOUT_SEC = _env_int("MM_REQUEST_TIMEOUT_SEC", 30)

# Админ: получает отчёт, утверждает победителей и запускает рассылки. По логину бот
# находит его при старте, дальше узнаёт по id пользователя. Логины в MM — строчные.
ADMIN_USERNAME = (os.getenv("ADMIN_USERNAME") or "").strip().lstrip("@").lower()

# ---------------------------------------------------------------------------
# Даты акции (UTC) — ОБЯЗАТЕЛЬНЫ (проверяются в preflight, старт без них невозможен)
# ---------------------------------------------------------------------------
# PROMO_START — открытие приёма заявок; PROMO_END — закрытие. Через
# SELECTION_DELAY_MINUTES после PROMO_END бот сам начинает отбор победителей.
PROMO_START = _env_dt("PROMO_START")
PROMO_END = _env_dt("PROMO_END")

# ---------------------------------------------------------------------------
# Хранилище: PostgreSQL + папка фото
# ---------------------------------------------------------------------------


def _build_dsn() -> str:
    host = os.getenv("POSTGRES_HOST", "localhost")
    port = os.getenv("POSTGRES_PORT", "5432")
    user = os.getenv("POSTGRES_USER", "votebot")
    pwd = os.getenv("POSTGRES_PASSWORD", "votebot")
    name = os.getenv("POSTGRES_DB", "votebot")
    return f"postgresql://{user}:{pwd}@{host}:{port}/{name}"


# Строку подключения можно задать целиком (DB_DSN) или собрать из POSTGRES_*.
DB_DSN = os.getenv("DB_DSN") or _build_dsn()
DB_POOL_MIN = _env_int("DB_POOL_MIN", 1)
DB_POOL_MAX = _env_int("DB_POOL_MAX", 10)

# Фото — файлами на диске. Шардинг по хэшу user_id.
PHOTOS_DIR = os.getenv("PHOTOS_DIR", "./data/photos")
# Отчёты админу (CSV и ZIP с фото). По умолчанию рядом с фото.
REPORTS_DIR = os.getenv(
    "REPORTS_DIR", os.path.join(os.path.dirname(PHOTOS_DIR.rstrip("/")) or ".", "reports")
)

# Приём фото.
MAX_PHOTO_MB = _env_int("MAX_PHOTO_MB", 15)
MAX_PHOTO_BYTES = MAX_PHOTO_MB * 1024 * 1024
# heic/heif намеренно НЕ включены: Pillow без pillow-heif их не открывает.
ALLOWED_PHOTO_EXT = {"jpg", "jpeg", "png", "webp"}
ALLOWED_PHOTO_MIME = {"image/jpeg", "image/png", "image/webp"}

# Ресайз до PHOTO_MAX_SIDE по большей стороне (в БД пишем ИСХОДНЫЕ габариты/размер).
PHOTO_MAX_SIDE = _env_int("PHOTO_MAX_SIDE", 1280)
PHOTO_JPEG_QUALITY = _env_int("PHOTO_JPEG_QUALITY", 88)
# Целевой предел размера СОХРАНЁННОГО фото, МБ (дожимаем качество/геометрию до него).
PHOTO_TARGET_MB = _env_int("PHOTO_TARGET_MB", 2)
PHOTO_TARGET_BYTES = PHOTO_TARGET_MB * 1024 * 1024
# Таймаут ожидания фото от пользователя, мин (0 — без таймаута).
PHOTO_WAIT_TIMEOUT_MIN = _env_int("PHOTO_WAIT_TIMEOUT_MIN", 10)

# ---------------------------------------------------------------------------
# HTTP-сервер (health-check + кнопки)
# ---------------------------------------------------------------------------

BUTTON_PORT = _env_int("BUTTON_PORT", 8081)
BOT_PUBLIC_URL = (os.getenv("BOT_PUBLIC_URL", "") or "").strip()
BUTTON_SECRET = os.getenv("BUTTON_SECRET", "")

# ---------------------------------------------------------------------------
# Отбор победителей и рассылки
# ---------------------------------------------------------------------------

# Сколько победителей отбираем.
WINNERS_COUNT = _env_int("WINNERS_COUNT", 3000)
# Через сколько минут после завершения акции стартует отбор (0 — сразу).
SELECTION_DELAY_MINUTES = _env_int("SELECTION_DELAY_MINUTES", 10)
# Сколько раз повторить ИИ-проверку одного фото при транзиентной ошибке, прежде
# чем отклонить кандидата и заменить его.
MAX_AI_ATTEMPTS = _env_int("MAX_AI_ATTEMPTS", 3)
# Пауза между личными сообщениями при финальной рассылке, мс (троттлинг MM).
BROADCAST_DELAY_MS = _env_int("BROADCAST_DELAY_MS", 100)
# Сколько раз пытаться доставить выигрыш одному получателю, прежде чем пометить
# недоставленным (иначе стабильно «битый» получатель крутил бы рассылку вечно).
MAX_BROADCAST_ATTEMPTS = _env_int("MAX_BROADCAST_ATTEMPTS", 5)
# Лимит размера одного файла при загрузке в Mattermost, МБ. ZIP фото бьётся на
# части под этот лимит. По умолчанию — консервативно под типовой лимит MM; если ваш
# сервер разрешает больше (System Console -> File Storage), увеличьте.
MAX_UPLOAD_MB = _env_int("MAX_UPLOAD_MB", 45)
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024

# ---------------------------------------------------------------------------
# Окно работы ИИ (UTC) — проверка фото идёт ТОЛЬКО в этом окне (через полночь).
# ---------------------------------------------------------------------------
# По ТЗ окно ночное по Москве (23:00–06:00 МСК). Стенд в UTC, поэтому задаём в UTC:
# 20:00–03:00 UTC = 23:00–06:00 МСК. Проверяется по времени сервера (UTC).
AI_WINDOW_START = os.getenv("AI_WINDOW_START", "20:00")
AI_WINDOW_END = os.getenv("AI_WINDOW_END", "03:00")
# Ограничение частоты запросов к ИИ-шлюзу и число параллельных запросов.
AI_RPM = _env_int("AI_RPM", 30)
AI_CONCURRENCY = _env_int("AI_CONCURRENCY", 4)

# ---------------------------------------------------------------------------
# ИИ-шлюз (поля по образцу mattermost-moderator-bot)
# ---------------------------------------------------------------------------

AI_PROVIDER = (os.getenv("AI_PROVIDER") or "magnit").strip().lower()
MAGNIT_API_URL = os.getenv("MAGNIT_API_URL", "")
MAGNIT_API_KEY = os.getenv("MAGNIT_API_KEY", "")
MAGNIT_MODEL = os.getenv("MAGNIT_MODEL", "MagnitGPT")
MAGNIT_VISION = _env_bool("MAGNIT_VISION", True)

# ---------------------------------------------------------------------------
# Тестовое фото для живой проверки ИИ-шлюза при старте (см. selfcheck.py)
# ---------------------------------------------------------------------------
# Кладётся в корень проекта как testphoto.png / testphoto.jpg / testphoto.jpeg
# (или укажите путь в TEST_PHOTO). При КАЖДОМ старте бот прогоняет его через
# ИИ-шлюз, чтобы подтвердить, что проверка фото реально работает.
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _find_test_photo() -> str:
    explicit = (os.getenv("TEST_PHOTO") or "").strip()
    if explicit:
        return explicit if os.path.isabs(explicit) else os.path.join(_BASE_DIR, explicit)
    for name in ("testphoto.png", "testphoto.jpg", "testphoto.jpeg"):
        p = os.path.join(_BASE_DIR, name)
        if os.path.exists(p):
            return p
    return ""


TEST_PHOTO_PATH = _find_test_photo()
