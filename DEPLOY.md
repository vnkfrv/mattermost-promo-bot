# Установка на сервер

Схема: код в корпоративном репозитории → `git clone` на сервере → `docker compose up`.
Вместе с ботом поднимается его PostgreSQL, отдельно ставить базу не нужно. Если на сервере
нет доступа к репозиторию — [HANDOFF.md](HANDOFF.md), установка из готовых образов.

## 1. Настройки

```bash
cp .env.example .env && nano .env
```

Обязательно заполнить: `URL`, `BOT_TOKEN`, `BOT_USERNAME`, `ADMIN_USERNAME`, `PROMO_START`,
`PROMO_END`, `BOT_PUBLIC_URL`, `BUTTON_SECRET`, `POSTGRES_PASSWORD`. Для отбора победителей —
`MAGNIT_API_URL`, `MAGNIT_API_KEY`, `MAGNIT_MODEL`.

- Даты — **по UTC**. 23:59 по Москве — это 20:59 в `.env`.
- `BOT_PUBLIC_URL` — адрес, по которому бота видит сервер Mattermost, например
  `http://192.0.2.100:8085`. Порт тот же, что в `BOT_HOST_PORT`.
- `POSTGRES_PASSWORD` задаётся до первого запуска: в уже созданной базе он сам не поменяется.

Положите в папку проекта `testphoto.png` — фото для проверки ИИ-шлюза. В Git его нет.

В Mattermost: System Console → Environment → Developer → **Allow untrusted internal
connections to** → добавить адрес сервера с ботом. Иначе кнопки не работают.

Порт бота (`BOT_HOST_PORT`) нужен только серверу Tag: по нему приходят нажатия кнопок. Если на хосте
есть файрвол, откройте порт только для адреса Tag. Тот, кто узнает `BUTTON_SECRET` и достучится до
порта, сможет нажимать кнопки за админа.

## 2. Запуск

```bash
docker compose up -d --build
```
```bash
docker compose logs -f votebot
```

В начале журнала — проверка настроек. При ✗ бот не запускается и пишет, что исправить. После
запуска админу приходит сводка: стадия, число заявок, работает ли проверка фото.

Если хост закрыт от pypi.org, задайте своё зеркало: строки `PIP_…` в `.env`.

## 3. Управление

| Действие | Команда |
|---|---|
| Журнал | `docker compose logs -f votebot` |
| Обновить | `git pull && docker compose up -d --build` |
| Применить новый `.env` | `docker compose up -d` |
| Остановить, данные остаются | `docker compose down` |
| Проверить, что жив | `curl -s http://localhost:8085/health` |

**Не запускайте `docker compose down -v`:** ключ `-v` удаляет базу.

Убрать свою тестовую заявку, чтобы подать снова:
```bash
docker compose exec postgres psql -U votebot -d votebot -c "DELETE FROM participants WHERE username = 'ЛОГИН';"
```

Копия базы:
```bash
docker compose exec -T postgres pg_dump -U votebot votebot | gzip > votebot_$(date +%F).sql.gz
```

## 4. Следующий розыгрыш

Фото участников, ответы на запросы и отчёты лежат в `data/`, база — в томе PostgreSQL. Это личные
данные: когда победители получили призы, сделайте копию базы, если она нужна, и удалите папку с
фото этого розыгрыша.

Одна база — один розыгрыш. Старая остаётся нетронутой.

```bash
docker compose exec postgres createdb -U votebot votebot_2027
```

Затем в `.env` задать `POSTGRES_DB=votebot_2027`, `PHOTOS_DIR=./data/2027/photos`, новые даты,
обновить `texts.py` и выполнить `docker compose up -d --build`.

## 5. Переход с двух прежних ботов (votebot_step1 и votebot_step2)

Заявки и победители сохраняются. Прежний учёт рассылок остаётся в базе, но новый бот его не
показывает: дослать старую рассылку он не сможет.

1. Узнать версию базы и том. Версия должна быть 16, иначе сначала перенос через `pg_dump`
   (см. конец [HANDOFF.md](HANDOFF.md)):
   ```bash
   docker exec mm-votebot-postgres postgres --version && docker volume ls | grep pgdata
   ```
2. Сделать копию базы (команда из раздела 3, в папке votebot_step1).
3. Остановить обоих ботов — `docker compose down` в папке каждого, **без `-v`**. Два бота с
   одним токеном отвечали бы пользователям оба.
4. В `.env` нового бота: те же `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` и имя тома
   из шага 1, например `PGDATA_VOLUME=votebot_step1_pgdata`.
5. Перенести папку `data` из votebot_step1 в папку нового бота.
6. Запустить. Compose предупредит, что том создан другим проектом, — это нормально.
7. Написать боту `status`. Если розыгрыш уже проведён, а бот предлагает утвердить победителей
   или говорит, что идёт рассылка, закройте его вручную и перезапустите бота:
   ```bash
   docker compose exec postgres psql -U votebot -d votebot -c "UPDATE event_state SET phase = 'done';"
   ```
