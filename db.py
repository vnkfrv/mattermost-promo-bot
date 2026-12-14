"""
Слой БД (PostgreSQL, asyncpg).

  participants    — заявки, одна на человека;
  event_state     — фаза розыгрыша (см. stage.py), одна строка;
  selection       — итог отбора по каждому кандидату;
  broadcast_runs  — рассылки: выигрыш (одна на розыгрыш), дополнительные сообщения, запросы данных;
  deliveries      — кому и каким постом доставлена каждая рассылка;
  answers         — ответы на запросы данных, последний вариант от каждого.

Схема применяется при каждом старте и только добавляет недостающее
(CREATE ... IF NOT EXISTS): данные никогда не очищаются. Таблицы прежних версий
бота (`broadcast`, `announce`, `announce_state`) не читаются и не меняются.

Одна база — один розыгрыш. Для следующего задайте новую POSTGRES_DB.
"""

import asyncio
import os

import asyncpg

from config import DB_DSN, DB_POOL_MAX, DB_POOL_MIN, PHOTOS_DIR, log

_pool: asyncpg.Pool | None = None
# Отдельное соединение держит блокировку «бот запущен»: второй экземпляр на этой базе отвечал
# бы людям вторым голосом и рассылал бы те же сообщения ещё раз.
_lock_conn: asyncpg.Connection | None = None
_INSTANCE_LOCK = 707070
# Фаза розыгрыша в памяти: её смотрят на каждое сообщение пользователя.
# Процесс один, меняет фазу только этот модуль — расхождения с БД нет.
_phase = "collecting"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS participants (
    id          BIGSERIAL PRIMARY KEY,
    user_id     TEXT UNIQUE NOT NULL,          -- MM user id (одна заявка на человека)
    username    TEXT NOT NULL,
    full_name   TEXT NOT NULL DEFAULT '',
    photo_path  TEXT NOT NULL,                 -- относительный путь в PHOTOS_DIR
    orig_width  INTEGER NOT NULL DEFAULT 0,
    orig_height INTEGER NOT NULL DEFAULT 0,
    orig_size   BIGINT  NOT NULL DEFAULT 0,    -- исходный размер файла, байт
    mime        TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'submitted',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS selection (
    participant_id BIGINT PRIMARY KEY REFERENCES participants(id) ON DELETE CASCADE,
    state          TEXT NOT NULL DEFAULT 'candidate',  -- candidate|approved|rejected|replaced|offered
    ai_verdict     TEXT NOT NULL DEFAULT '',
    ai_reason      TEXT NOT NULL DEFAULT '',
    attempts       INTEGER NOT NULL DEFAULT 0,         -- попыток ИИ-проверки
    verified_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_selection_state ON selection(state);

CREATE TABLE IF NOT EXISTS event_state (
    id          INTEGER PRIMARY KEY,
    phase       TEXT NOT NULL DEFAULT 'collecting',
    done_count  INTEGER NOT NULL DEFAULT 0,
    total_count INTEGER NOT NULL DEFAULT 0,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO event_state (id, phase) VALUES (1, 'collecting') ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS broadcast_runs (
    id          BIGSERIAL PRIMARY KEY,
    kind        TEXT NOT NULL,                 -- win — выигрыш | extra — доп. сообщение | request — запрос данных
    audience    TEXT NOT NULL DEFAULT 'winners', -- winners | all — все участники | users — выбранные
    message     TEXT NOT NULL,                 -- действующий текст (после замены — новый)
    revision    INTEGER NOT NULL DEFAULT 1,    -- номер текста, растёт при каждой замене
    op          TEXT NOT NULL DEFAULT 'send',  -- что делали последним: send|edit|delete|remind
    answer_type TEXT NOT NULL DEFAULT '',      -- какой ответ ждём на запрос: text|photo
    accepting   BOOLEAN NOT NULL DEFAULT TRUE, -- принимаем ли ответы на запрос
    reminders   INTEGER NOT NULL DEFAULT 0,    -- сколько раз напоминали не ответившим
    status      TEXT NOT NULL,                 -- draft|running|interrupted|done|cancelled
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at  TIMESTAMPTZ,
    finished_at TIMESTAMPTZ
);
-- Выигрыш рассылается один раз; одновременно идёт не больше одной операции.
CREATE UNIQUE INDEX IF NOT EXISTS uq_run_win ON broadcast_runs(kind) WHERE kind = 'win';
CREATE UNIQUE INDEX IF NOT EXISTS uq_run_running ON broadcast_runs(status) WHERE status = 'running';

CREATE TABLE IF NOT EXISTS deliveries (
    run_id         BIGINT NOT NULL REFERENCES broadcast_runs(id) ON DELETE CASCADE,
    participant_id BIGINT NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    sent           BOOLEAN NOT NULL DEFAULT FALSE,  -- сообщение сейчас есть у получателя
    channel_id     TEXT NOT NULL DEFAULT '',
    post_id        TEXT NOT NULL DEFAULT '',   -- по нему сообщение удаляют и правят
    remind_ids     TEXT[] NOT NULL DEFAULT '{}', -- посты с напоминаниями
    revision       INTEGER NOT NULL DEFAULT 0, -- какой текст у получателя (см. broadcast_runs)
    reminded       INTEGER NOT NULL DEFAULT 0, -- номер последнего полученного напоминания
    asked_at       TIMESTAMPTZ,                -- нажал «Ответить», ждём от него сообщение
    attempts       INTEGER NOT NULL DEFAULT 0, -- неудачи в текущей операции
    error          TEXT NOT NULL DEFAULT '',
    sent_at        TIMESTAMPTZ,
    deleted_at     TIMESTAMPTZ,                -- удалили и заново не присылали
    PRIMARY KEY (run_id, participant_id)
);
CREATE INDEX IF NOT EXISTS idx_deliveries_unsent ON deliveries(run_id) WHERE sent = FALSE;
CREATE INDEX IF NOT EXISTS idx_deliveries_participant ON deliveries(participant_id);

CREATE TABLE IF NOT EXISTS answers (
    run_id         BIGINT NOT NULL REFERENCES broadcast_runs(id) ON DELETE CASCADE,
    participant_id BIGINT NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    text           TEXT NOT NULL DEFAULT '',
    photo_path     TEXT NOT NULL DEFAULT '',   -- относительный путь в PHOTOS_DIR
    versions       INTEGER NOT NULL DEFAULT 1, -- сколько раз присылал ответ
    answered_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, participant_id)
);
"""


async def connect() -> asyncpg.Pool:
    """Создаёт пул подключений, ждёт готовности БД и применяет схему."""
    global _pool, _phase
    os.makedirs(PHOTOS_DIR, exist_ok=True)

    last_exc: Exception | None = None
    for attempt in range(1, 11):
        try:
            _pool = await asyncpg.create_pool(
                dsn=DB_DSN, min_size=DB_POOL_MIN, max_size=DB_POOL_MAX
            )
            break
        except (OSError, asyncpg.PostgresError) as e:
            last_exc = e
            log.warning("БД недоступна (попытка %d/10): %s", attempt, e)
            await asyncio.sleep(2)
    if _pool is None:
        raise RuntimeError(f"Не удалось подключиться к Postgres: {last_exc}")
    await _take_instance_lock()

    async with _pool.acquire() as c:
        await c.execute(_SCHEMA)
        _phase = await c.fetchval("SELECT phase FROM event_state WHERE id = 1")
    log.info("БД готова (PostgreSQL): %s; фаза розыгрыша: %s", _redact(DB_DSN), _phase)
    return _pool


def _redact(dsn: str) -> str:
    """Прячет пароль в DSN для логов."""
    if "@" in dsn and "//" in dsn:
        head, tail = dsn.split("//", 1)
        creds, _, hostpart = tail.partition("@")
        if ":" in creds:
            user = creds.split(":", 1)[0]
            return f"{head}//{user}:***@{hostpart}"
    return dsn


def pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("БД не инициализирована — сначала вызовите db.connect()")
    return _pool


async def _take_instance_lock():
    global _lock_conn
    if _lock_conn is not None and not _lock_conn.is_closed():
        return
    _lock_conn = await asyncpg.connect(DB_DSN)
    if not await _lock_conn.fetchval("SELECT pg_try_advisory_lock($1)", _INSTANCE_LOCK):
        await _lock_conn.close()
        _lock_conn = None
        await close()
        raise RuntimeError("на этой базе уже работает другой экземпляр бота — остановите его")


async def close():
    global _pool, _lock_conn
    if _pool is not None:
        await _pool.close()
        _pool = None
    if _lock_conn is not None:
        await _lock_conn.close()
        _lock_conn = None


# ---------------------------------------------------------------------------
# event_state: фаза розыгрыша
# ---------------------------------------------------------------------------

def cached_phase() -> str:
    return _phase


async def advance_phase(old: str, new: str) -> bool:
    """Переводит фазу old -> new. False, если фаза уже другая (тогда ничего не меняет).

    Сравнение внутри UPDATE не даёт медленному шагу затереть более позднюю фазу:
    например, админ может нажать «Утвердить», пока ещё догружаются архивы отчёта."""
    global _phase
    ok = await pool().fetchval(
        "UPDATE event_state SET phase = $2, updated_at = now() "
        "WHERE id = 1 AND phase = $1 RETURNING TRUE",
        old, new,
    )
    if ok:
        _phase = new
        log.info("Фаза розыгрыша: %s -> %s", old, new)
    return bool(ok)


async def set_progress(done: int, total: int):
    await pool().execute(
        "UPDATE event_state SET done_count = $1, total_count = $2, updated_at = now() "
        "WHERE id = 1",
        done, total,
    )


# ---------------------------------------------------------------------------
# participants
# ---------------------------------------------------------------------------

async def has_participated(user_id: str) -> bool:
    val = await pool().fetchval(
        "SELECT 1 FROM participants WHERE user_id = $1", user_id
    )
    return val is not None


async def add_participant(
    user_id, username, full_name, photo_path, orig_width, orig_height, orig_size, mime
) -> str:
    """Создаёт заявку: 'ok' | 'exists' — уже участвует | 'closed' — отбор уже начался.

    Фаза проверяется в том же запросе: заявка не попадёт в базу после выбора кандидатов."""
    row = await pool().fetchrow(
        "INSERT INTO participants "
        "(user_id, username, full_name, photo_path, orig_width, orig_height, orig_size, mime) "
        "SELECT $1, $2, $3, $4, $5, $6, $7, $8 "
        "WHERE (SELECT phase FROM event_state WHERE id = 1) = 'collecting' "
        "ON CONFLICT (user_id) DO NOTHING RETURNING id",
        user_id, username, full_name, photo_path, orig_width, orig_height, orig_size, mime,
    )
    if row is not None:
        log.info("Заявка принята: @%s (user_id=%s)", username, user_id)
        return "ok"
    if await has_participated(user_id):
        log.info("Повторная заявка от @%s (user_id=%s) — игнор", username, user_id)
        return "exists"
    log.info("Заявка от @%s пришла после начала отбора — не принята", username)
    return "closed"


async def count_participants() -> int:
    return await pool().fetchval("SELECT COUNT(*) FROM participants")


# ---------------------------------------------------------------------------
# selection: случайный выбор, ИИ-проверка, замены
# ---------------------------------------------------------------------------

async def draw_candidates(n: int) -> int:
    """Случайно добирает n участников, ещё не попавших в selection, как 'candidate'.

    Возвращает фактически добавленное число (меньше n, если участники кончились)."""
    if n <= 0:
        return 0
    rows = await pool().fetch(
        "INSERT INTO selection (participant_id, state) "
        "SELECT id, 'candidate' FROM participants "
        "WHERE id NOT IN (SELECT participant_id FROM selection) "
        "ORDER BY random() LIMIT $1 "
        "RETURNING participant_id",
        n,
    )
    return len(rows)


async def count_selection(state: str) -> int:
    return await pool().fetchval("SELECT COUNT(*) FROM selection WHERE state = $1", state)


async def count_selection_any() -> int:
    return await pool().fetchval("SELECT COUNT(*) FROM selection")


async def count_verifiable(max_attempts: int) -> int:
    """Кандидаты, ещё подлежащие проверке (не исчерпавшие попытки)."""
    return await pool().fetchval(
        "SELECT COUNT(*) FROM selection WHERE state = 'candidate' AND attempts < $1",
        max_attempts,
    )


async def get_candidate_batch(limit: int, max_attempts: int):
    return await pool().fetch(
        "SELECT s.participant_id, s.attempts, p.username, p.full_name, p.photo_path, p.mime "
        "FROM selection s JOIN participants p ON p.id = s.participant_id "
        "WHERE s.state = 'candidate' AND s.attempts < $2 "
        "ORDER BY s.participant_id LIMIT $1",
        limit, max_attempts,
    )


async def set_selection_state(pid: int, state: str, verdict: str = "", reason: str = ""):
    await pool().execute(
        "UPDATE selection SET state = $2, ai_verdict = $3, ai_reason = $4, "
        "verified_at = now() WHERE participant_id = $1",
        pid, state, verdict, reason,
    )


async def increment_attempts(pid: int) -> int:
    return await pool().fetchval(
        "UPDATE selection SET attempts = attempts + 1 WHERE participant_id = $1 "
        "RETURNING attempts",
        pid,
    )


async def list_approved():
    return await pool().fetch(
        "SELECT s.participant_id, p.user_id, p.username, p.full_name, p.photo_path "
        "FROM selection s JOIN participants p ON p.id = s.participant_id "
        "WHERE s.state = 'approved' ORDER BY p.username"
    )


async def get_approved_participant_id(username: str):
    return await pool().fetchval(
        "SELECT s.participant_id FROM selection s "
        "JOIN participants p ON p.id = s.participant_id "
        "WHERE s.state = 'approved' AND lower(p.username) = lower($1)",
        username,
    )


async def rejected_without_verdict(prefix: str) -> list[str]:
    """Логины тех, кого отклонили не по фото, а потому что проверку так и не удалось провести."""
    rows = await pool().fetch(
        "SELECT p.username FROM selection s JOIN participants p ON p.id = s.participant_id "
        "WHERE s.state = 'rejected' AND s.ai_reason LIKE $1 || '%' ORDER BY p.username",
        prefix,
    )
    return [r["username"] for r in rows]


async def get_selection_state(pid: int) -> str | None:
    return await pool().fetchval(
        "SELECT state FROM selection WHERE participant_id = $1", pid
    )


async def offer_replacement():
    """Случайный участник вне отбора становится предложением ('offered'). Или None.

    Выбор и резервирование — один запрос, поэтому двум заменам подряд один и тот же
    человек не достанется."""
    return await pool().fetchrow(
        "WITH cand AS ("
        "  INSERT INTO selection (participant_id, state, verified_at) "
        "  SELECT id, 'offered', now() FROM participants "
        "  WHERE id NOT IN (SELECT participant_id FROM selection) "
        "  ORDER BY random() LIMIT 1 RETURNING participant_id) "
        "SELECT p.id, p.user_id, p.username, p.full_name, p.photo_path, p.mime "
        "FROM participants p JOIN cand ON cand.participant_id = p.id"
    )


async def reject_offer(pid: int) -> bool:
    """Предложенного кандидата отклонили. False, если предложение уже неактуально."""
    ok = await pool().fetchval(
        "UPDATE selection SET state = 'rejected', ai_reason = 'отклонён админом при замене', "
        "verified_at = now() WHERE participant_id = $1 AND state = 'offered' RETURNING TRUE",
        pid,
    )
    return bool(ok)


async def replace_winner(old_pid: int, new_pid: int) -> str:
    """Меняет победителя. 'ok' | 'too_late' | 'stale' | 'already'.

    Строка event_state блокируется, поэтому замена и «Утвердить» не пересекутся:
    либо новый победитель попадёт в рассылку, либо админ узнает, что уже поздно."""
    async with pool().acquire() as c, c.transaction():
        phase = await c.fetchval("SELECT phase FROM event_state WHERE id = 1 FOR UPDATE")
        if phase not in ("report", "report_sent"):
            return "too_late"
        if await c.fetchval("SELECT state FROM selection WHERE participant_id = $1", new_pid) != "offered":
            return "stale"
        if await c.fetchval("SELECT state FROM selection WHERE participant_id = $1", old_pid) != "approved":
            return "already"
        await c.execute(
            "UPDATE selection SET state = CASE participant_id WHEN $1 THEN 'replaced' ELSE 'approved' END, "
            "ai_verdict = '', ai_reason = 'ручная замена админом', verified_at = now() "
            "WHERE participant_id IN ($1, $2)",
            old_pid, new_pid,
        )
    return "ok"


# ---------------------------------------------------------------------------
# Рассылки
# ---------------------------------------------------------------------------

# Получатели, которых определяем в момент запуска. У audience = 'users' они известны заранее.
_AUDIENCE = {
    "winners": "SELECT participant_id AS id FROM selection WHERE state = 'approved'",
    "all": "SELECT id FROM participants",
}


async def count_audience(audience: str) -> int:
    return await pool().fetchval(f"SELECT COUNT(*) FROM ({_AUDIENCE[audience]}) a")


async def _fill_deliveries(conn, run_id: int, audience: str):
    if audience in _AUDIENCE:
        await conn.execute(
            f"INSERT INTO deliveries (run_id, participant_id) SELECT $1, id FROM ({_AUDIENCE[audience]}) a "
            "ON CONFLICT DO NOTHING",
            run_id,
        )


class Busy(Exception):
    """Уже выполняется другая рассылка."""


async def begin_win_run(message: str) -> int | None:
    """«Утвердить»: фаза -> broadcasting и рассылка выигрыша, всё одной транзакцией.

    Возвращает id рассылки — ровно один раз. None, если уже утверждено. Busy — идёт другая."""
    try:
        return await _begin_win_run(message)
    except asyncpg.UniqueViolationError as e:
        raise Busy() from e


async def _begin_win_run(message: str) -> int | None:
    global _phase
    async with pool().acquire() as c, c.transaction():
        phase = await c.fetchval("SELECT phase FROM event_state WHERE id = 1 FOR UPDATE")
        if phase not in ("report", "report_sent"):
            return None
        run_id = await c.fetchval(
            "INSERT INTO broadcast_runs (kind, message, status, started_at) "
            "VALUES ('win', $1, 'running', now()) RETURNING id",
            message,
        )
        await _fill_deliveries(c, run_id, "winners")
        await c.execute(
            "UPDATE event_state SET phase = 'broadcasting', updated_at = now() WHERE id = 1"
        )
    _phase = "broadcasting"
    log.info("Победители утверждены, рассылка выигрыша №%d", run_id)
    return run_id


async def create_draft(message: str, kind: str = "extra", audience: str = "winners",
                       participant_ids: list[int] | None = None) -> int:
    """Черновик рассылки: ждёт подтверждения админа. participant_ids — для audience = 'users'."""
    async with pool().acquire() as c, c.transaction():
        run_id = await c.fetchval(
            "INSERT INTO broadcast_runs (kind, audience, message, status) VALUES ($1, $2, $3, 'draft') RETURNING id",
            kind, audience, message,
        )
        if participant_ids:
            await c.execute(
                "INSERT INTO deliveries (run_id, participant_id) SELECT $1, unnest($2::bigint[])",
                run_id, participant_ids,
            )
    return run_id


async def cancel_draft(run_id: int) -> bool:
    ok = await pool().fetchval(
        "UPDATE broadcast_runs SET status = 'cancelled', finished_at = now() "
        "WHERE id = $1 AND status = 'draft' RETURNING TRUE",
        run_id,
    )
    return bool(ok)


async def start_draft(run_id: int, answer_type: str = "") -> str:
    """Подтверждение черновика. 'ok' | 'stale' (уже запущен или отменён) | 'busy'."""
    try:
        async with pool().acquire() as c, c.transaction():
            audience = await c.fetchval(
                "UPDATE broadcast_runs SET status = 'running', started_at = now(), answer_type = $2 "
                "WHERE id = $1 AND status = 'draft' RETURNING audience",
                run_id, answer_type,
            )
            if not audience:
                return "stale"
            await _fill_deliveries(c, run_id, audience)
    except asyncpg.UniqueViolationError:
        return "busy"
    return "ok"


async def start_op(run_id: int, op: str, message: str | None = None, new_reminder: bool = False) -> str:
    """Запускает операцию send|edit|delete|remind над уже начатой рассылкой. 'ok' | 'busy'.

    Новый текст сразу становится текстом рассылки: кто ещё не получил сообщение, получит
    его уже исправленным. new_reminder — новое напоминание, иначе продолжаем прежнее.
    Попытки сбрасываются — у каждой операции они свои."""
    try:
        async with pool().acquire() as c, c.transaction():
            ok = await c.fetchval(
                "UPDATE broadcast_runs SET status = 'running', op = $2, finished_at = NULL, "
                "message = COALESCE($3::text, message), "
                "revision = revision + CASE WHEN $3::text IS NULL THEN 0 ELSE 1 END, "
                "reminders = reminders + CASE WHEN $4 THEN 1 ELSE 0 END "
                "WHERE id = $1 AND status IN ('interrupted', 'done') RETURNING TRUE",
                run_id, op, message, new_reminder,
            )
            if not ok:
                return "busy"
            await c.execute("UPDATE deliveries SET attempts = 0, error = '' WHERE run_id = $1", run_id)
    except asyncpg.UniqueViolationError:
        return "busy"
    return "ok"


async def interrupt_run(run_id: int) -> bool:
    """Админ остановил операцию. False, если она уже не идёт."""
    ok = await pool().fetchval(
        "UPDATE broadcast_runs SET status = 'interrupted', finished_at = now() "
        "WHERE id = $1 AND status = 'running' RETURNING TRUE",
        run_id,
    )
    return bool(ok)


async def finish_run(run_id: int, status: str):
    await pool().execute(
        "UPDATE broadcast_runs SET status = $2, finished_at = now() WHERE id = $1", run_id, status
    )


async def get_run(run_id: int):
    return await pool().fetchrow("SELECT * FROM broadcast_runs WHERE id = $1", run_id)


async def running_run():
    return await pool().fetchrow("SELECT * FROM broadcast_runs WHERE status = 'running'")


async def recent_runs(limit: int):
    """Рассылки, которые действительно запускали, от последней к первой."""
    return await pool().fetch(
        "SELECT * FROM broadcast_runs WHERE started_at IS NOT NULL "
        "ORDER BY started_at DESC, id DESC LIMIT $1",
        limit,
    )


async def same_text_run(message: str):
    """Запускавшаяся ранее рассылка с точно таким же текстом."""
    return await pool().fetchrow(
        "SELECT * FROM broadcast_runs WHERE started_at IS NOT NULL AND kind <> 'request' AND message = $1 "
        "ORDER BY id DESC LIMIT 1",
        message,
    )


# Кого ещё касается операция и в каком порядке идти. Сначала те, кого не пробовали: сбойные
# получатели не держат очередь. Удаляем с последних доставленных: они вряд ли успели прочитать.
_TODO = {
    "send": ("NOT d.sent", "d.participant_id"),
    "edit": ("d.sent AND d.revision < r.revision", "d.participant_id"),
    "delete": ("d.sent", "d.sent_at DESC"),
    "remind": ("d.sent AND d.reminded < r.reminders AND NOT EXISTS (SELECT 1 FROM answers a "
               "WHERE a.run_id = d.run_id AND a.participant_id = d.participant_id)", "d.participant_id"),
}


async def get_batch(run_id: int, op: str, limit: int, max_attempts: int):
    """Получатели, для которых операция ещё не выполнена и остались попытки."""
    where, order = _TODO[op]
    return await pool().fetch(
        "SELECT d.participant_id, d.post_id, d.remind_ids, p.user_id, p.username FROM deliveries d "
        "JOIN broadcast_runs r ON r.id = d.run_id "
        "JOIN participants p ON p.id = d.participant_id "
        f"WHERE d.run_id = $1 AND d.attempts < $3 AND {where} "
        f"ORDER BY d.attempts, {order} LIMIT $2",
        run_id, limit, max_attempts,
    )


_CURRENT_REVISION = "(SELECT revision FROM broadcast_runs WHERE id = $1)"


async def mark_sent(run_id: int, pid: int, channel_id: str, post_id: str):
    await pool().execute(
        "UPDATE deliveries SET sent = TRUE, sent_at = now(), deleted_at = NULL, channel_id = $3, "
        f"post_id = $4, revision = {_CURRENT_REVISION}, error = '' "
        "WHERE run_id = $1 AND participant_id = $2",
        run_id, pid, channel_id, post_id,
    )


async def mark_edited(run_id: int, pid: int):
    await pool().execute(
        f"UPDATE deliveries SET revision = {_CURRENT_REVISION}, error = '' "
        "WHERE run_id = $1 AND participant_id = $2",
        run_id, pid,
    )


async def mark_deleted(run_id: int, pid: int):
    await pool().execute(
        "UPDATE deliveries SET sent = FALSE, deleted_at = now(), channel_id = '', post_id = '', "
        "remind_ids = '{}', asked_at = NULL, error = '' "
        "WHERE run_id = $1 AND participant_id = $2",
        run_id, pid,
    )


async def mark_reminded(run_id: int, pid: int, post_id: str):
    await pool().execute(
        "UPDATE deliveries SET reminded = (SELECT reminders FROM broadcast_runs WHERE id = $1), "
        "remind_ids = remind_ids || $3::text, error = '' WHERE run_id = $1 AND participant_id = $2",
        run_id, pid, post_id,
    )


async def mark_error(run_id: int, pid: int, err: str, attempts: int = 1):
    """Записывает ошибку и тратит попытки: одну или сразу все, если повтор не поможет."""
    await pool().execute(
        "UPDATE deliveries SET attempts = attempts + $4, error = $3 "
        "WHERE run_id = $1 AND participant_id = $2",
        run_id, pid, (err or "")[:500], attempts,
    )


async def run_stats(run_id: int):
    """total — получателей, sent — у скольких сообщение есть сейчас, stale — из них со старым
    текстом, deleted — у скольких удалено. Для запросов данных: answered — ответили, silent —
    получили и молчат, reminded — получили последнее напоминание, to_remind — ещё ждут его."""
    return await pool().fetchrow(
        "SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE d.sent) AS sent, "
        "COUNT(*) FILTER (WHERE d.sent AND d.revision < r.revision) AS stale, "
        "COUNT(*) FILTER (WHERE d.deleted_at IS NOT NULL) AS deleted, "
        "COUNT(a.run_id) AS answered, "
        "COUNT(*) FILTER (WHERE d.sent AND a.run_id IS NULL) AS silent, "
        "COUNT(*) FILTER (WHERE r.reminders > 0 AND d.reminded = r.reminders) AS reminded, "
        "COUNT(*) FILTER (WHERE d.sent AND a.run_id IS NULL AND d.reminded < r.reminders) AS to_remind "
        "FROM deliveries d JOIN broadcast_runs r ON r.id = d.run_id "
        "LEFT JOIN answers a ON a.run_id = d.run_id AND a.participant_id = d.participant_id "
        "WHERE d.run_id = $1",
        run_id,
    )


# ---------------------------------------------------------------------------
# Запросы данных и ответы
# ---------------------------------------------------------------------------

async def find_participants(logins: list[str], user_ids: list[str]):
    """Участники по логину или id пользователя."""
    return await pool().fetch(
        "SELECT id, user_id, username FROM participants "
        "WHERE lower(username) = ANY($1::text[]) OR user_id = ANY($2::text[]) ORDER BY username",
        logins, user_ids,
    )


async def last_request():
    return await pool().fetchrow(
        "SELECT * FROM broadcast_runs WHERE kind = 'request' AND started_at IS NOT NULL "
        "ORDER BY started_at DESC, id DESC LIMIT 1"
    )


async def set_accepting(run_id: int, accepting: bool):
    await pool().execute("UPDATE broadcast_runs SET accepting = $2 WHERE id = $1", run_id, accepting)


# Запрос, на который этот человек сейчас может ответить: доставлен, не удалён, приём открыт.
_CAN_ANSWER = (
    "r.id = d.run_id AND p.id = d.participant_id AND p.user_id = $1 AND d.run_id = $2 "
    "AND r.kind = 'request' AND d.sent AND r.accepting"
)


async def begin_answer(user_id: str, run_id: int):
    """Человек нажал «Ответить»: ждём от него сообщение. None — ответить уже нельзя.

    Ждём ответа только на один запрос, иначе следующее «спасибо» станет ответом на другой."""
    async with pool().acquire() as c, c.transaction():
        await c.execute(
            "UPDATE deliveries d SET asked_at = NULL FROM participants p "
            "WHERE p.id = d.participant_id AND p.user_id = $1 AND d.asked_at IS NOT NULL",
            user_id,
        )
        return await c.fetchrow(
            f"UPDATE deliveries d SET asked_at = now() FROM broadcast_runs r, participants p WHERE {_CAN_ANSWER} "
            "RETURNING d.run_id, r.answer_type, (SELECT a.answered_at FROM answers a "
            "WHERE a.run_id = d.run_id AND a.participant_id = d.participant_id) AS answered_at",
            user_id, run_id,
        )


async def claim_answer(user_id: str, max_age_hours: int):
    """Запрос, на который отвечает следующее сообщение человека, или None.

    Отметка сразу снимается: из двух сообщений подряд ответом станет только первое."""
    return await pool().fetchrow(
        "UPDATE deliveries d SET asked_at = NULL FROM broadcast_runs r, participants p "
        "WHERE r.id = d.run_id AND p.id = d.participant_id AND p.user_id = $1 "
        "AND d.asked_at > now() - make_interval(hours => $2) RETURNING d.run_id, r.answer_type",
        user_id, max_age_hours,
    )


async def is_answering(user_id: str, max_age_hours: int) -> bool:
    return bool(await pool().fetchval(
        "SELECT TRUE FROM deliveries d JOIN participants p ON p.id = d.participant_id "
        "WHERE p.user_id = $1 AND d.asked_at > now() - make_interval(hours => $2) LIMIT 1",
        user_id, max_age_hours,
    ))


async def unanswered_request(user_id: str):
    """Последний запрос, на который человек может ответить, но ещё не ответил."""
    return await pool().fetchrow(
        "SELECT r.id, r.message FROM deliveries d JOIN broadcast_runs r ON r.id = d.run_id "
        "JOIN participants p ON p.id = d.participant_id "
        "WHERE p.user_id = $1 AND r.kind = 'request' AND d.sent AND r.accepting AND NOT EXISTS ("
        "  SELECT 1 FROM answers a WHERE a.run_id = d.run_id AND a.participant_id = d.participant_id) "
        "ORDER BY r.id DESC LIMIT 1",
        user_id,
    )


async def save_answer(user_id: str, run_id: int, text: str, photo_path: str) -> int | None:
    """Сохраняет ответ, прежний заменяет. Возвращает, какой он по счёту, или None — приём закрыт."""
    return await pool().fetchval(
        "INSERT INTO answers (run_id, participant_id, text, photo_path) "
        f"SELECT r.id, p.id, $3, $4 FROM deliveries d, broadcast_runs r, participants p WHERE {_CAN_ANSWER} "
        "ON CONFLICT (run_id, participant_id) DO UPDATE SET text = EXCLUDED.text, "
        "photo_path = EXCLUDED.photo_path, answered_at = now(), versions = answers.versions + 1 "
        "RETURNING versions",
        user_id, run_id, text, photo_path,
    )


async def list_answers(run_id: int):
    return await pool().fetch(
        "SELECT p.username, p.full_name, a.text, a.photo_path, a.answered_at, a.versions "
        "FROM answers a JOIN participants p ON p.id = a.participant_id WHERE a.run_id = $1 ORDER BY p.username",
        run_id,
    )


async def list_silent(run_id: int):
    """Кто получил запрос и не ответил."""
    return await pool().fetch(
        "SELECT p.username, p.full_name FROM deliveries d JOIN participants p ON p.id = d.participant_id "
        "WHERE d.run_id = $1 AND d.sent AND NOT EXISTS (SELECT 1 FROM answers a "
        "WHERE a.run_id = d.run_id AND a.participant_id = d.participant_id) ORDER BY p.username",
        run_id,
    )
