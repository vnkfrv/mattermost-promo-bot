"""
Живая проверка на одноразовом Mattermost (tests/live_stand.sh up): розыгрыш от первой
заявки до удаления рассылок и запросов данных, с перезапусками бота. ИИ-шлюз поддельный:
зелёное фото проходит, красное — нет.
"""
import base64
import csv
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests
from PIL import Image

DIR = os.environ.get("LIVE_DIR") or os.path.join(tempfile.gettempdir(), "votebot_live")
CFG = json.load(open(os.path.join(DIR, "live.json")))
API = CFG["url"] + "/api/v4"
_src = open(os.path.join(DIR, "bot", "texts.py"), encoding="utf-8").read()
T = {}
exec(_src, T)
ok = bad = 0


def check(cond, name, extra=""):
    global ok, bad
    ok, bad = ok + bool(cond), bad + (not cond)
    print(("  ✓ " if cond else "  ✗ ") + name, "" if cond else extra, flush=True)


class AI(BaseHTTPRequestHandler):
    calls = []

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        uri = body["messages"][1]["content"][1]["image_url"]["url"]
        img = Image.open(io.BytesIO(base64.b64decode(uri.split(",")[1])))
        if img.size == (900, 700):       # фото участника, а не testphoto.png при старте бота
            AI.calls.append((uri.split(";")[0], img.format))
        r, g, _ = img.convert("RGB").getpixel((5, 5))
        answer = "СООТВЕТСТВУЕТ" if g > r else "НЕ СООТВЕТСТВУЕТ: красное"
        out = json.dumps({"choices": [{"message": {"content": answer}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *_):
        pass


class User:
    def __init__(self, name):
        self.name, self.s = name, requests.Session()
        r = self.s.post(API + "/users/login", json={"login_id": name, "password": CFG["password"]})
        r.raise_for_status()
        self.s.headers["Authorization"] = "Bearer " + r.headers["Token"]
        self.id = r.json()["id"]
        bot = self.s.get(API + "/users/username/votebot").json()["id"]
        self.dm = self.s.post(API + "/channels/direct", json=[self.id, bot]).json()["id"]
        self.bot = bot

    def posts(self):
        """Сообщения бота, от старых к новым."""
        d = self.s.get(f"{API}/channels/{self.dm}/posts", params={"per_page": 100}).json()
        return [d["posts"][i] for i in reversed(d["order"]) if d["posts"][i]["user_id"] == self.bot]

    def texts(self):
        return [text(p) for p in self.posts()]

    def say(self, message="", file=None):
        ids = []
        if file:
            r = self.s.post(API + "/files", data={"channel_id": self.dm}, files={"files": ("photo.png", file)})
            ids = [r.json()["file_infos"][0]["id"]]
        self.s.post(API + "/posts", json={"channel_id": self.dm, "message": message, "file_ids": ids}).raise_for_status()

    def wait(self, pred, sec=25):
        """Ждёт сообщение бота, подходящее под pred(post)."""
        end = time.time() + sec
        while time.time() < end:
            for p in reversed(self.posts()):
                if pred(p):
                    return p
            time.sleep(0.4)
        return None

    def click(self, post, label):
        for a in post["props"]["attachments"][0]["actions"]:
            if a["name"] == label:
                return self.s.post(f"{API}/posts/{post['id']}/actions/{a['id']}", json={}).status_code
        raise RuntimeError(f"нет кнопки {label}")


def text(p):
    att = (p.get("props") or {}).get("attachments") or []
    return p["message"] or (att[0].get("text", "") if att else "")


def labels(p):
    att = (p.get("props") or {}).get("attachments") or []
    return [a["name"] for a in (att[0].get("actions") or [])] if att else []


def button(start):
    """Сообщение, под которым есть кнопка с таким началом надписи."""
    return lambda p: any(name.startswith(start) for name in labels(p))


def has(s):
    return lambda p: s.strip() in text(p)


def photo(color):
    buf = io.BytesIO()
    Image.new("RGB", (900, 700), color).save(buf, "PNG")
    return buf.getvalue()


def compose(*a):
    subprocess.run(["docker", "compose", "-p", "votebot-live", "--project-directory", DIR + "/bot",
                    "-f", DIR + "/bot/docker-compose.yml", *a], check=True, capture_output=True)


def restart(boss):
    """Перезапускает бота и ждёт сводку о запуске: до подключения он сообщений не видит."""
    started = sum("Бот запущен" in t for t in boss.texts())
    compose("restart", "votebot")
    for _ in range(120):
        if sum("Бот запущен" in t for t in boss.texts()) > started:
            return
        time.sleep(0.5)


def sql(q):
    r = subprocess.run(["docker", "exec", "mm-votebot-postgres", "psql", "-U", "votebot", "-d", "votebot", "-Atc", q],
                       capture_output=True, text=True)
    return r.stdout.strip()


def state(field):
    return subprocess.run(["docker", "inspect", "mm-votebot", "--format", field], capture_output=True, text=True).stdout.strip()


def main():
    server = ThreadingHTTPServer(("0.0.0.0", CFG["ai_port"]), AI)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    boss, users = User("boss"), [User(f"u{i}") for i in range(1, 7)]
    good = users[:4]

    print("— Запуск и приём заявок")
    compose("up", "-d")
    p = boss.wait(has(T["STARTUP_REPORT_HEADER"]), 60)
    check(p and "Идёт приём заявок" in text(p), "админ получил сводку о запуске", p and text(p))
    check(p and "работает, тестовое фото" in text(p), "ИИ-шлюз проверен на тестовом фото", p and text(p))
    for u in users:
        u.say("привет")
    welcome = users[0].wait(has(T["WELCOME"]))
    users[0].click(welcome, T["BTN_RULES"])
    rules = users[0].wait(has(T["RULES_FULL"]))
    check(rules and rules["root_id"], "кнопка «Правила участия» отвечает в треде")
    for u in users:
        u.click(u.wait(has(T["WELCOME"])), T["BTN_PARTICIPATE"])
    check(all(u.wait(has(T["PHOTO_REQUEST"])) for u in users), "кнопка «Участвовать!» просит фото")
    for u in users:
        u.say(file=photo((0, 200, 0) if u in good else (200, 0, 0)))
    check(all(u.wait(has(T["THANKS"])) for u in users), "шесть заявок приняты")
    boss.say("start_selection")
    check(boss.wait(has("ещё не закончился")), "отбор нельзя начать во время приёма")
    restart(boss)
    boss.say("status")
    check(boss.wait(has("принято: 6"), 40), "перезапуск во время приёма: заявки на месте")

    print("— Отбор")
    end = datetime.fromisoformat(CFG["end"]).replace(tzinfo=timezone.utc)
    left = (end - datetime.now(timezone.utc)).total_seconds()
    print(f"  … жду окончания приёма, {max(0, left):.0f} с", flush=True)
    report = boss.wait(has("Отбор завершён"), max(0, left) + 60)
    check(report is not None, "админ получил отчёт сам, без команды", boss.texts()[-3:])
    won = set(sql("SELECT p.username FROM selection s JOIN participants p ON p.id = s.participant_id WHERE s.state = 'approved'").split())
    check(len(won) == 3 and won <= {u.name for u in good}, "победители — три, все с подходящим фото", won)
    check(set(AI.calls) == {("data:image/jpeg", "JPEG")}, "фото участников ушли в шлюз как JPEG", set(AI.calls))
    zips = boss.wait(has("Фото победителей"))
    f = zips["metadata"]["files"][0]
    names = zipfile.ZipFile(io.BytesIO(boss.s.get(f"{API}/files/{f['id']}").content)).namelist()
    check({n[:-4] for n in names} == won, "в архиве фото ровно этих победителей", names)
    check(report["metadata"]["files"][0]["name"] == "winners.csv", "CSV приложен к отчёту")
    good[0].say("ну что?")
    check(good[0].wait(has(T["PROMO_ENDED"])), "участнику: розыгрыш завершён")
    check(not any(T["WIN_MESSAGE"] in u.texts() for u in users), "до «Утвердить» никому ничего не ушло")

    print("— Замена и утверждение")
    old = sorted(won)[0]
    boss.say(f"change_{old}")
    # Кандидаты на замену — только не участвовавшие в отборе; при шести заявках их может не быть.
    offer = boss.wait(lambda p: "предлагаю @" in text(p) or text(p) == T["CHANGE_NO_CANDIDATE"])
    check(offer is not None, "замена: бот предложил кандидата или сообщил, что их нет")
    if "предлагаю" in text(offer):
        boss.click(offer, T["BTN_REPLACE_YES"])
        check(boss.wait(has("Готово: вместо")), "замена принята")
        won = set(sql("SELECT p.username FROM selection s JOIN participants p ON p.id = s.participant_id WHERE s.state = 'approved'").split())
    reports = sum("Отбор завершён" in t for t in boss.texts())
    restart(boss)
    boss.say("status")
    check(boss.wait(has("Жду, когда вы нажмёте"), 40), "перезапуск перед утверждением: ждёт админа")
    check(sum("Отбор завершён" in t for t in boss.texts()) == reports, "отчёт повторно не отправлен")
    boss.click(report, T["BTN_APPROVE"])
    time.sleep(1.5)
    restart(boss)
    check(boss.wait(has("№1 завершена: доставлено 3 из 3"), 60), "перезапуск посреди рассылки выигрыша: дослал сам", boss.texts()[-3:])
    got = {u.name: u.texts().count(T["WIN_MESSAGE"]) for u in users}
    check(all(got[n] == (n in won) for n in got), "выигрыш получили победители, каждый один раз", got)
    good[0].say("а теперь?")
    check(good[0].wait(has(T["AFTER_ANSWER"])), "участнику: ответ после розыгрыша")

    print("— Дополнительное сообщение")
    boss.say("write_message")
    boss.wait(has(T["WRITE_MESSAGE_PROMPT"]))
    boss.say("status")
    time.sleep(3)
    check(not any("status" in u.texts() for u in users), "`status` вместо текста никому не ушёл")
    boss.say("write_message")
    time.sleep(2)
    boss.say("Баллы **начислены**")
    ask = boss.wait(has("Так сообщение увидят"))
    check(ask and not any("Баллы **начислены**" in u.texts() for u in users), "сначала предпросмотр")
    boss.click(ask, "Разослать (3)")
    time.sleep(1.5)
    restart(boss)
    check(boss.wait(has("Сам не продолжаю"), 40), "перезапуск посреди доп. сообщения: бот спрашивает", boss.texts()[-3:])
    boss.say("retry_broadcast")
    check(boss.wait(has("№2 завершена: доставлено 3 из 3"), 40), "retry_broadcast дослал остальным", boss.texts()[-3:])
    got = {u.name: u.texts().count("Баллы **начислены**") for u in users}
    check(all(got[n] == (n in won) for n in got), "каждому победителю один раз", got)

    print("— Замена текста")
    def count(t):
        return {u.name: u.texts().count(t) for u in users}

    def press(start, sec=15):
        """Нажимает кнопку под последним подходящим сообщением, возвращает её надпись."""
        p = boss.wait(button(start), sec)
        name = next(n for n in labels(p) if n.startswith(start))
        boss.click(p, name)
        return name

    before = {u.name: len(u.posts()) for u in users}
    press("Заменить текст")
    check(boss.wait(has("Пришлите новый текст для рассылки №2")), "кнопка «Заменить текст» просит новый текст")
    boss.say("Баллы **уже на карте**")
    check(boss.wait(has("Заменить у получателей: 3?")), "предпросмотр замены", boss.texts()[-3:])
    press("Заменить (3)")
    time.sleep(1.5)
    restart(boss)
    check(boss.wait(has("новый текст у 3 из 3"), 60), "перезапуск посреди замены: закончил сам", boss.texts()[-3:])
    got = count("Баллы **уже на карте**")
    check(all(got[n] == (n in won) for n in got), "новый текст у всех победителей", got)
    check(not any(count("Баллы **начислены**").values()), "старого текста ни у кого нет")
    check(before == {u.name: len(u.posts()) for u in users}, "новых сообщений не появилось")
    check(all(p["edit_at"] for u in users for p in u.posts() if text(p) == "Баллы **уже на карте**"), "сообщения помечены как изменённые")

    print("— Отмена и удаление")
    boss.say("write_message")
    time.sleep(2)
    boss.say("Ошибочное сообщение")
    press("Разослать (3)")
    check(press("Отменить рассылку", 5) == "Отменить рассылку", "под запущенной рассылкой есть кнопка «Отменить рассылку»")
    p = boss.wait(has("Рассылка №3 остановлена"), 20)
    n = sum(count("Ошибочное сообщение").values())
    check(p and 0 < n < 3 and f"доставлено {n} из 3" in text(p), "рассылка остановлена на полпути, счёт верный", (n, p and text(p)))
    time.sleep(5)
    check(sum(count("Ошибочное сообщение").values()) == n, "после остановки больше ничего не ушло")
    check(press("Удалить уже разосланное") == f"Удалить уже разосланное ({n})", "кнопка «Удалить уже разосланное» с верным числом")
    boss.wait(button("Да, удалить"))
    check(sum(count("Ошибочное сообщение").values()) == n, "до подтверждения ничего не удалено")
    press("Да, удалить")
    check(boss.wait(has(f"сообщения удалены: {n}"), 30), "бот сообщил об удалении", boss.texts()[-3:])
    check(not any(count("Ошибочное сообщение").values()), "у получателей сообщения нет", count("Ошибочное сообщение"))
    boss.say("status")
    p = boss.wait(has("Рассылка №3 (дополнительное сообщение): удалена"))
    check(p and len(text(p).split("\n")) == 3, "status показывает все три рассылки", p and text(p))
    boss.say("retry_broadcast")
    check(boss.wait(has("Отправить его заново?")), "повтор удалённой рассылки — только после вопроса")
    press("Не отправлять")
    time.sleep(4)
    check(not any(count("Ошибочное сообщение").values()), "без подтверждения заново не ушло")

    print("— Удаление завершённой рассылки, часть сообщений уже удалена")
    token = [l.split("=", 1)[1].strip() for l in open(DIR + "/bot/.env") if l.startswith("BOT_TOKEN=")][0]
    pid = sql("SELECT post_id FROM deliveries WHERE run_id = 2 LIMIT 1")
    requests.delete(f"{API}/posts/{pid}", headers={"Authorization": "Bearer " + token}).raise_for_status()
    boss.say("delete_broadcast 2")
    boss.wait(has("(рассылка №2) у получателей: 3?"))
    press("Да, удалить (3)")
    check(boss.wait(has("№2, сообщения удалены: 3"), 30), "удалены все, ошибок нет", boss.texts()[-3:])
    check(not any(count("Баллы **уже на карте**").values()), "у получателей рассылки №2 больше нет")
    check(all(count(T["WIN_MESSAGE"])[u] == 1 for u in won), "сообщение о выигрыше не задето")

    print("— Запрос данных победителям")
    w = [u for u in users if u.name in won]

    def files(name, sec=30):
        """Файл из последнего сообщения бота админу, имя которого начинается с name."""
        p = boss.wait(lambda p: any(f["name"].startswith(name) for f in p["metadata"].get("files") or []), sec)
        if not p:
            return None
        f = next(f for f in p["metadata"]["files"] if f["name"].startswith(name))
        return boss.s.get(f"{API}/files/{f['id']}").content

    def table(raw):
        return list(csv.reader(io.StringIO(raw.decode("utf-8-sig")), delimiter=";"))

    boss.say("request_winners")
    boss.wait(has("Запрос победителям, получателей: 3"))
    boss.say("Пришлите **номер карты**")
    boss.wait(button(T["BTN_REQUEST_TEXT"]))
    check(not any(count("Пришлите **номер карты**").values()), "до подтверждения запрос никому не ушёл")
    press(T["BTN_REQUEST_TEXT"])
    check(boss.wait(has("Рассылка №4 завершена: доставлено 3 из 3"), 30), "запрос доставлен победителям", boss.texts()[-3:])
    asks = {u.name: u.wait(has("Пришлите **номер карты**")) for u in w}
    check(all(labels(p) == [T["BTN_ANSWER"]] for p in asks.values()), "под запросом кнопка «Ответить»")
    w[0].click(asks[w[0].name], T["BTN_ANSWER"])
    check(w[0].wait(has(T["SEND_ANSWER"]["text"])), "после «Ответить» бот ждёт ответ")
    restart(boss)
    boss.say("answers")
    check(boss.wait(has("Ответили: **0**, не ответили: **3**"), 40), "команда answers показывает, сколько ответов", boss.texts()[-2:])
    w[0].say("2200123456789012")
    check(w[0].wait(has(T["ANSWER_SAVED"])), "ответ после перезапуска бота принят")
    w[0].say("спасибо")
    check(w[0].wait(lambda p: text(p) == T["AFTER_ANSWER"] and p["create_at"] > asks[w[0].name]["create_at"]), "«спасибо» ответом не стало")
    w[1].say("моя карта 5555")
    ask = w[1].wait(has("Это ответ на запрос «Пришлите номер карты»?"))
    check(ask, "написал без кнопки — бот переспросил", w[1].texts()[-2:])
    w[1].click(ask, T["BTN_THIS_IS_ANSWER"])
    check(w[1].wait(has(T["ANSWER_SAVED"])), "уже присланное сообщение принято как ответ")
    boss.say("answers 4")
    card = boss.wait(has("Ответили: **2**, не ответили: **1**"))
    check(labels(card) == ["Скачать ответы (2)", "Кто не ответил (1)", "Напомнить (1)", T["BTN_CLOSE"]], "кнопки карточки запроса", labels(card))
    boss.click(card, "Скачать ответы (2)")
    rows = {r[0]: r[2] for r in table(files("request_4_answers"))[1:]}
    check(rows == {w[0].name: "'2200123456789012", w[1].name: "моя карта 5555"}, "в CSV ответы обоих", rows)
    boss.click(card, "Кто не ответил (1)")
    check([r[0] for r in table(files("request_4_no_answer"))[1:]] == [w[2].name], "в списке не ответивших — третий")
    boss.click(card, "Напомнить (1)")
    press("Да, напомнить (1)")
    check(boss.wait(has("№4, напоминание отправлено: 1."), 20), "напоминание отправлено")
    remind = T["REMIND_HEAD"] + "Пришлите **номер карты**"
    check(count(remind) == {u.name: int(u is w[2]) for u in users}, "напоминание получил только не ответивший", count(remind))

    boss.say("edit_broadcast 4")
    boss.wait(has("новый текст для рассылки №4"))
    boss.say("Пришлите номер карты и ФИО")
    press("Заменить (3)")
    check(boss.wait(has("№4, текст заменён: новый текст у 3 из 3"), 30), "текст запроса заменён")
    both = [p for p in w[2].posts() if "Пришлите номер карты и ФИО" in text(p)]
    check(len(both) == 2 and all(labels(p) == [T["BTN_ANSWER"]] for p in both), "заменён и в напоминании, кнопка «Ответить» на месте", [text(p) for p in both])
    boss.click(card, T["BTN_CLOSE"])
    check(boss.wait(has("Приём ответов закрыт")), "приём закрыт, карточка обновилась")
    w[2].click(both[-1], T["BTN_ANSWER"])
    check(w[2].wait(has(T["ANSWERS_CLOSED"])), "после закрытия ответить нельзя")

    print("— Запрос фото одному участнику")
    loser = next(u for u in good if u.name not in won)
    boss.say(f"request_user @{loser.name} nobody")
    check(boss.wait(has("@nobody. Найдено: 1")), "бот сказал, кого не нашёл")
    time.sleep(1)
    boss.say("Фото чека")
    press(T["BTN_REQUEST_PHOTO"])
    ask = loser.wait(has("Фото чека"), 20)
    check(count("Фото чека") == {u.name: int(u is loser) for u in users}, "запрос получил только один человек")
    loser.click(ask, T["BTN_ANSWER"])
    loser.wait(has("Пришлите **одно фото**"))
    loser.say("вот", photo((10, 20, 200)))
    check(loser.wait(has(T["ANSWER_SAVED"])), "фото принято")
    p = boss.wait(has(f"от **@{loser.name}**"))
    check(p and p["metadata"].get("files"), "ответ сразу пришёл админу, вместе с фото", p and text(p))
    boss.say("answers 5")
    boss.click(boss.wait(has("**Запрос №5**")), "Скачать ответы (1)")
    z = zipfile.ZipFile(io.BytesIO(files("request_5_photos")))
    img = Image.open(io.BytesIO(z.read(f"{loser.name}_5.jpg"))).convert("RGB").getpixel((5, 5))
    check(img[2] > 150, "в архиве присланное фото", (z.namelist(), img))
    entry = sql(f"SELECT photo_path FROM participants WHERE username = '{loser.name}'")
    check(entry != sql("SELECT photo_path FROM answers WHERE run_id = 5"), "фото заявки не затронуто")
    left = subprocess.run(["docker", "exec", "mm-votebot", "sh", "-c", "ls -d /app/data/reports/tmp* 2>/dev/null"],
                          capture_output=True, text=True).stdout
    check(not left, "файлы выгрузок на диске бота не остались", left)

    print("— Защиты из ревью")
    probe = (
        "import asyncio, time, common, interactive\n"
        "from common import driver, run_in_thread\n"
        "async def main():\n"
        "    driver.login(); common.set_bot_id(common.validate_connection()['id'])\n"
        "    ch = common.get_dm_channel_id(driver.users.get_user_by_username('boss')['id'])\n"
        "    t = 'проверка поиска ' + str(time.time())\n"
        "    start = int(time.time() * 1000)\n"
        "    post = await run_in_thread(driver.posts.create_post, options={'channel_id': ch, 'message': t})\n"
        "    found = await interactive._created_despite_error(None, ch, t, start)\n"
        "    missing = await interactive._created_despite_error(None, ch, t + ' нет', start)\n"
        "    print('ПОИСК', found == post['id'], missing is None)\n"
        "asyncio.run(main())\n")
    r = subprocess.run(["docker", "exec", "mm-votebot", "python", "-c", probe], capture_output=True, text=True)
    check("ПОИСК True True" in r.stdout, "после потерянного ответа бот находит своё сообщение на сервере", (r.stdout + r.stderr)[-300:])
    r = subprocess.run(["docker", "compose", "-p", "votebot-live", "--project-directory", DIR + "/bot", "-f",
                        DIR + "/bot/docker-compose.yml", "run", "--rm", "--no-deps", "votebot", "python", "main.py"],
                       capture_output=True, text=True, timeout=120)
    check(r.returncode == 1 and "другой экземпляр" in r.stdout + r.stderr, "второй экземпляр бота не запускается",
          (r.returncode, (r.stdout + r.stderr)[-200:]))
    boss.say("write_message")
    boss.say("Сразу за командой")
    check(boss.wait(has("Так сообщение увидят победители"), 20), "текст сразу за командой не теряется", boss.texts()[-2:])
    press("Не отправлять")

    print("— Сбой: Mattermost недоступен")
    subprocess.run(["docker", "stop", "votebot-live-mm"], check=True, capture_output=True)
    compose("restart", "votebot")             # Mattermost выключен: ждать сводку не от кого
    time.sleep(25)
    check(int(state("{{.RestartCount}}")) > 0, "Docker перезапускает бота после сбоя", state("{{.RestartCount}} {{.State.Status}}"))
    subprocess.run(["docker", "start", "votebot-live-mm"], check=True, capture_output=True)
    for _ in range(60):
        try:
            if requests.get(API + "/system/ping", timeout=2).ok:
                break
        except requests.RequestException:
            pass
        time.sleep(1)
    time.sleep(3)
    good[1].say("ты живой?")
    check(good[1].wait(has(T["AFTER_ANSWER"]), 90) or _again(good[1]), "бот поднялся сам и отвечает")

    print(f"\nИтого: {ok} ✓, {bad} ✗")
    return 1 if bad else 0


def _again(user):
    user.say("а сейчас?")
    return user.wait(has(T["AFTER_ANSWER"]), 30)


if __name__ == "__main__":
    sys.exit(main())
