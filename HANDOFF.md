# Передача бота на прод без доступа к репозиторию

Идея: **ты собираешь готовый образ на тестовом стенде и отдаёшь начальнику архив**, а он на
проде только загружает образы и запускает — **ничего не собирает** (не нужен ни git, ни
pip-зеркало, ни интернет на проде).

## Что получит начальник (папка передачи)

```
votebot-handoff/
├── votebot-image.tar.gz     # образ бота (собран заранее)
├── postgres-16-alpine.tar.gz      # образ БД
├── docker-compose.prod.yml        # запуск БЕЗ сборки (только образы)
├── .env.example                   # шаблон конфигурации (заполнить прод-значениями)
└── HANDOFF.md                     # этот файл (раздел «ЧАСТЬ B»)
```

---

## ЧАСТЬ A — собрать и упаковать (ТЫ, на тестовом стенде)

### 0. Дозаполнить тексты ДО сборки (важно!)
Тексты бота и `testphoto.png` **вшиваются в образ** при сборке, на проде их не поправить.
Поэтому заранее проверь `texts.py` (что зависит от акции — в начале файла) и положи в папку
проекта `testphoto.png` — фото для проверки ИИ-шлюза.

### 1. Собрать образ бота
```bash
cd mattermost-promo-bot && docker compose build
```

### 2. Сохранить оба образа в файлы
```bash
docker save mm-votebot-nikiforov:latest | gzip > votebot-image.tar.gz
```
```bash
docker save postgres:16-alpine | gzip > postgres-16-alpine.tar.gz
```
Если `postgres:16-alpine` ещё не скачан: `docker pull postgres:16-alpine` и повтори save.

### 3. Собрать папку передачи и заархивировать
```bash
mkdir -p votebot-handoff && cp votebot-image.tar.gz postgres-16-alpine.tar.gz docker-compose.prod.yml .env.example HANDOFF.md votebot-handoff/ && tar czf votebot-handoff.tar.gz votebot-handoff
```
Передай начальнику `votebot-handoff.tar.gz` (образы ~150–250 МБ).

> Секреты (`BOT_TOKEN`, пароли) в образ НЕ попадают — их задаёт `.env` на проде.
> Свой тестовый `.env` НЕ передавай; прод-значения начальник (или ты) впишет отдельно.

---

## ЧАСТЬ B — развернуть на проде (НАЧАЛЬНИК)

### 1. Распаковать и загрузить образы
```bash
tar xzf votebot-handoff.tar.gz && cd votebot-handoff
```
```bash
docker load < votebot-image.tar.gz
```
```bash
docker load < postgres-16-alpine.tar.gz
```

### 2. Создать `.env` из шаблона и заполнить ПРОД-значения
```bash
cp .env.example .env && nano .env
```
Заполнить:

| Переменная | Значение на проде |
|---|---|
| `URL` | адрес прод-Mattermost (без схемы) |
| `BOT_TOKEN` | токен прод-бота |
| `BOT_USERNAME` | username бота |
| `ADMIN_USERNAME` | логин админа: он утверждает победителей и запускает рассылки |
| `MM_SCHEME` / `MM_PORT` | `https` / `443` |
| `PROMO_START` / `PROMO_END` | даты акции **по UTC** (формат `ГГГГ-ММ-ДД ЧЧ:ММ`) |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | придумать; **пароль — сильный** |
| `BOT_PUBLIC_URL` | `http://<IP прод-хоста>:<BOT_HOST_PORT>` (доступен С СЕРВЕРА MM) |
| `BUTTON_SECRET` | длинная случайная строка (`python3 -c "import secrets; print(secrets.token_urlsafe(24))"`) |
| `MAGNIT_API_URL` / `MAGNIT_API_KEY` / `MAGNIT_MODEL` | ИИ-шлюз для проверки фото победителей; можно дописать до конца приёма |
| `BOT_HOST_PORT` | внешний порт на хосте (по умолчанию 8085) |

### 3. Запустить
```bash
docker compose -f docker-compose.prod.yml up -d
```
Поднимутся `mm-votebot-postgres` (БД создастся сама) и `mm-votebot`. Сборка НЕ идёт —
используются загруженные образы.

Проверка:
```bash
curl -s http://localhost:${BOT_HOST_PORT:-8085}/health
```
Ожидается `{"status":"ok"}`. Логи: `docker compose -f docker-compose.prod.yml logs -f votebot`
(в начале — отчёт проверки конфигурации ✓/⚠/✗; при ✗ бот не стартует).

### 4. В Mattermost (иначе кнопки дадут «Action integration error»)
System Console → Environment → Developer → **Allow untrusted internal connections to** →
добавить IP прод-хоста → Save → перезапустить MM.

### Обновление образа (когда пришлёшь новую версию)
```bash
docker load < votebot-image.tar.gz && docker compose -f docker-compose.prod.yml up -d
```

> **Если на хосте уже есть база, созданная PostgreSQL 15.** На образе 16 она не запустится:
> форматы данных разных основных версий несовместимы. До перехода сделайте дамп на версии 15
> (`pg_dump`) и загрузите его в новую пустую базу 16. Старый том не удаляйте, пока не
> проверите, что все заявки на месте. При первой установке делать ничего не нужно.

---

## Альтернатива: если прод в ТОЙ ЖЕ корп-сети (есть git + pip-зеркало)
Тогда образы передавать не нужно — начальник делает как ты на стенде: клонирует репозиторий,
создаёт прод-`.env`, `docker compose up -d --build` (см. `DEPLOY.md`). Способ с архивом нужен,
когда прод изолирован от git/интернета.
