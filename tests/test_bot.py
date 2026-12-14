"""
Путь розыгрыша целиком: приём заявок, отбор, утверждение, рассылки, перезапуски.

Mattermost и ИИ поддельные (fakes.py), PostgreSQL настоящий — нужна ОТДЕЛЬНАЯ пустая
база, её схема пересоздаётся перед каждым тестом. Запуск — в README.md.
"""
import asyncio
import csv
import io
import json
import logging
import os
import sys
import threading
import time
import unittest
import zipfile
from datetime import datetime, timezone

sys.path[:0] = [os.path.dirname(os.path.abspath(__file__)), os.path.dirname(os.path.dirname(os.path.abspath(__file__)))]

DSN = os.environ.get("TEST_DSN", "")
if not DSN.rsplit("/", 1)[-1].endswith("_test"):
    sys.exit("Задайте TEST_DSN: имя базы должно кончаться на _test, тесты её очищают.")

from fakes import ADMIN_ID, AI, BOT_ID, mm, photo  # noqa: E402

import asyncpg  # noqa: E402
from PIL import Image  # noqa: E402
import admin, answers, broadcast, collector, common, data_request, db, delivery, dispatch, interactive  # noqa: E401,E402
import main, preflight, promo, report, selection, stage, texts, verify  # noqa: E401,E402

logging.disable(logging.CRITICAL)
INF = float("inf")


def at(day, hour=12, minute=0, month=9):
    return datetime(2026, month, day, hour, minute, tzinfo=timezone.utc)


DURING, AFTER = at(15), at(30, 23)       # идёт приём | приём закрыт, окно ИИ открыто


class Case(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        mm.reset()
        c = await asyncpg.connect(DSN)
        await c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        await c.close()
        self.ai = AI()
        verify.verify_photo = self.ai.verify
        selection.verify.verify_photo = self.ai.verify
        selection._WINDOW_SLEEP = 0.01
        interactive.LOST_RESPONSE_CHECK_SEC = 0
        selection._PROVIDER_BACKOFF = 0.01
        selection._RETRY_BACKOFF = 0.01
        delivery._BACKOFF = 0
        common.set_bot_id(BOT_ID)
        for m in (collector, selection, broadcast, data_request, answers):
            m.register_actions()
        self.seq = 0
        self.now(DURING)
        await self.boot()

    async def asyncTearDown(self):
        mm.gate = None
        await delivery.stop()
        await db.close()

    async def boot(self):
        """Старт бота: память пустая, состояние — только из БД."""
        await delivery.stop()
        await db.close()
        delivery._task = None
        selection._manual_start = asyncio.Event()
        main._limit = asyncio.Semaphore(50)
        admin.next_text = None
        collector.PENDING_PHOTO.clear()
        admin.ADMIN_ID = None
        await db.connect()
        await admin.resolve()
        await broadcast.resume()

    def now(self, dt):
        promo.now_utc = selection.now_utc = lambda: dt

    async def say(self, uid, text="", files=(), name=None, channel_type="D", **post):
        ids = []
        for f in files:
            self.seq += 1
            mm.files[f"f{self.seq}"] = f
            ids.append(f"f{self.seq}")
        self.seq += 1
        body = {"id": f"in{self.seq}", "user_id": uid, "message": text, "channel_id": "dm_" + uid,
                "file_ids": ids, "create_at": int(time.time() * 1000), **post}
        mm.incoming[body["id"]] = body
        await main._on_ws_event(json.dumps({"event": "posted", "data": {
            "post": json.dumps(body), "sender_name": "@" + (name or uid), "channel_type": channel_type}}))
        while main._handlers:
            await asyncio.wait(main._handlers)

    async def boss(self, text, **kw):
        await self.say(ADMIN_ID, text, name="boss", **kw)

    async def click(self, uid, label, buttons=None):
        ctx = (buttons or mm.buttons(uid))[label]
        return await dispatch.handle_button({"user_id": uid, "channel_id": "dm_" + uid, "context": ctx})

    async def join(self, uid, kind="good"):
        mm.users[uid] = uid
        await self.say(uid, "привет")
        await self.click(uid, texts.BTN_PARTICIPATE)
        await self.say(uid, files=[("a.png", photo(kind))])

    async def fill(self, good=0, bad=0, odd=0):
        for kind, n in (("good", good), ("bad", bad), ("odd", odd)):
            for i in range(n):
                await self.join(f"{kind}{i}", kind)

    async def select(self):
        self.now(AFTER)
        await asyncio.wait_for(selection.run(), 20)

    async def winners(self):
        return [r["user_id"] for r in await db.list_approved()]

    async def approve(self):
        r = await self.click(ADMIN_ID, texts.BTN_APPROVE)
        await self.sent()
        return r

    async def sent(self):
        if delivery._task:
            await asyncio.wait_for(asyncio.gather(delivery._task, return_exceptions=True), 20)

    async def finished(self, good=5):
        """Розыгрыш доведён до конца, победители оповещены."""
        await self.fill(good=good)
        await self.select()
        await self.approve()
        mm.posts.clear()


class Collect(Case):
    async def test_join(self):
        await self.join("u1")
        self.assertEqual(mm.to("u1"), [texts.WELCOME, texts.THANKS])
        row = await db.pool().fetchrow("SELECT * FROM participants")
        self.assertEqual((row["user_id"], row["full_name"]), ("u1", "Имя u1"))
        with open(selection.storage.abs_path(row["photo_path"]), "rb") as f:
            self.assertEqual(f.read(2), b"\xff\xd8")     # JPEG
        await self.say("u1", "ещё")
        r = await self.click("u1", texts.BTN_PARTICIPATE)
        self.assertEqual(r["update"]["message"], texts.ALREADY_PARTICIPATED)

    async def test_not_started(self):
        self.now(at(20, month=8))
        await self.say("u1", "привет")
        r = await self.click("u1", texts.BTN_PARTICIPATE)
        self.assertIn("01.09.2026 03:00", r["update"]["message"])
        self.assertEqual(len(r["update"]["props"]["attachments"][0]["actions"]), 2)

    async def test_bad_input(self):
        await self.say("u1", "привет")
        await self.click("u1", texts.BTN_PARTICIPATE)
        big = ("a.png", b"0" * (1024 * 1024 + 1))
        for files, text, answer in (
            ([], "текст", texts.PHOTO_RETRY),
            ([("a.png", photo()), ("b.png", photo())], "", texts.PHOTO_RETRY),
            ([("a.pdf", b"x")], "", texts.PHOTO_RETRY),
            ([("a.png", b"not image")], "", texts.PHOTO_RETRY),
            ([big], "", texts.PHOTO_TOO_BIG.format(limit=1)),
            ([], "Отмена", texts.CANCELLED),
        ):
            await self.say("u1", text, files=files)
            self.assertEqual(mm.to("u1")[-1], answer)
        self.assertEqual(await db.count_participants(), 0)
        await self.say("u1", "снова")
        self.assertEqual(mm.to("u1")[-1], texts.WELCOME)

    async def test_closed(self):
        await self.say("u1", "привет")
        await self.click("u1", texts.BTN_PARTICIPATE)
        self.now(AFTER)
        await self.say("u1", files=[("a.png", photo())])
        self.assertEqual(mm.to("u1")[-1], texts.PROMO_ENDED)
        self.assertEqual(await db.count_participants(), 0)
        r = await self.click("u1", texts.BTN_PARTICIPATE)
        self.assertEqual(r["update"]["message"], texts.PROMO_ENDED)

    async def test_timeout(self):
        for moment, count in ((DURING, 1), (AFTER, 0)):
            mm.reset()
            self.now(moment)
            collector.PENDING_PHOTO["u1"] = {"channel": "dm_u1", "deadline": 0}
            await collector._sweep_once()
            self.assertEqual(len(mm.to("u1")), count)
            self.assertFalse(collector.PENDING_PHOTO)

    async def test_ignored(self):
        await self.say("u1", "в канале", channel_type="O")
        await self.say("u1", "системное", type="system_join_channel")
        await self.say(BOT_ID, "своё", name="votebot")
        self.assertEqual(mm.posts, [])

    async def test_many_at_once(self):
        """Одновременные заявки не мешают друг другу, двойная отправка — одна заявка."""
        await asyncio.gather(*(self.join(f"u{i}") for i in range(30)))
        self.assertEqual(await db.count_participants(), 30)
        await self.say("x", "привет")
        await self.click("x", texts.BTN_PARTICIPATE)
        await asyncio.gather(*(self.say("x", files=[("a.png", photo())]) for _ in range(5)))
        self.assertEqual(await db.count_participants(), 31)


class Admin(Case):
    async def test_during_collect(self):
        await self.fill(good=2)
        await self.boss("status")
        self.assertIn("принято: 2", mm.to(ADMIN_ID)[-1])
        self.assertIn("30.09.2026 15:00", mm.to(ADMIN_ID)[-1])
        await self.boss("привет")
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.WELCOME)      # админ может проверить бота сам

    async def test_no_early_selection(self):
        await self.fill(good=5)
        await self.boss("start_selection")
        self.assertIn("ещё не закончился", mm.to(ADMIN_ID)[-1])
        self.assertFalse(selection._manual_start.is_set())
        await self.boss("write_message")
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.EXTRA_TOO_EARLY)
        await self.boss("это не рассылка")
        self.assertEqual(await db.pool().fetchval("SELECT COUNT(*) FROM broadcast_runs"), 0)

    async def test_commands_only_for_admin(self):
        await self.finished()
        for text in ("status", "write_message", "broadcast", "start_selection"):
            await self.say("good0", text)
            self.assertEqual(mm.to("good0")[-1], texts.AFTER_ANSWER)
        # Чужой пользователь с логином админа: решает id.
        await self.say("thief", "status", name="boss")
        self.assertEqual(mm.to("thief")[-1], texts.AFTER_ANSWER)

    async def test_admin_found_later(self):
        mm.users.clear()
        await self.boot()
        self.assertIsNone(admin.ADMIN_ID)
        mm.users["boss"] = ADMIN_ID
        await self.boss("status")
        self.assertEqual(admin.ADMIN_ID, ADMIN_ID)

    async def test_manual_start(self):
        await self.fill(good=4)
        self.now(at(30, 12, 1))
        await self.boss("status")
        self.assertIn("start_selection", mm.to(ADMIN_ID)[-1])
        task = asyncio.create_task(selection.run())
        await asyncio.sleep(0.05)
        self.assertEqual(db.cached_phase(), "collecting")
        await self.boss("start_selection")
        await asyncio.sleep(0.1)
        self.assertEqual(db.cached_phase(), "verifying")          # днём ждёт окна ИИ
        self.assertIn("только ночью", mm.to(ADMIN_ID)[-1])
        self.now(AFTER)
        await asyncio.wait_for(task, 10)
        self.assertEqual(db.cached_phase(), "report_sent")

    async def test_secret(self):
        ctx = {"action": "approve", "_secret": "чужой"}
        r = await dispatch.handle_button({"user_id": ADMIN_ID, "context": ctx})
        self.assertIn("проверку подлинности", r["ephemeral_text"])


class Selection(Case):
    async def test_full_path(self):
        await self.fill(good=6, bad=4)
        await self.select()
        self.assertEqual(db.cached_phase(), "report_sent")
        won = await self.winners()
        self.assertEqual(len(won), 3)
        self.assertTrue(all(w.startswith("good") for w in won))
        self.assertEqual(set(self.ai.calls), {"image/jpeg"})
        names = [n for n, _ in mm.uploads]
        self.assertEqual(names, ["winners.csv", "winners_photos_part01.zip"])
        self.assertEqual(mm.uploads[0][1].decode("utf-8-sig").count("good"), 6)   # логин и ФИО
        self.assertEqual(sorted(zipfile.ZipFile(io.BytesIO(mm.uploads[1][1])).namelist()),
                         sorted(f"{w}.jpg" for w in won))
        # До «Утвердить» победителям ничего не ушло.
        for w in won:
            self.assertEqual(mm.to(w), [texts.WELCOME, texts.THANKS])
        await self.say(won[0], "ну что там?")
        self.assertEqual(mm.to(won[0])[-1], texts.PROMO_ENDED)

        r = await self.approve()
        self.assertIn("получателей: 3", r["update"]["message"])
        self.assertEqual(db.cached_phase(), "done")
        self.assertEqual(sum(texts.WIN_MESSAGE in mm.to(f"{k}{i}") for k, n in (("good", 6), ("bad", 4))
                             for i in range(n)), 3)
        rows = await db.pool().fetch("SELECT * FROM deliveries")
        posts = {p["id"]: p for p in mm.posts}
        for row in rows:
            self.assertEqual(posts[row["post_id"]]["message"], texts.WIN_MESSAGE)
            self.assertEqual(posts[row["post_id"]]["channel_id"], row["channel_id"])
        await self.say("bad0", "а я?")
        self.assertEqual(mm.to("bad0")[-1], texts.AFTER_ANSWER)

    async def test_not_enough(self):
        await self.fill(good=2, bad=3)
        await self.select()
        self.assertEqual(len(await self.winners()), 2)
        self.assertTrue(any("Проверку прошли 2 из 3" in t for t in mm.to(ADMIN_ID)))

    async def test_nobody(self):
        await self.fill(bad=2)
        await self.select()
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.NO_WINNERS)
        self.assertEqual(db.cached_phase(), "report_sent")

    async def test_no_participants(self):
        await self.select()
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.NO_WINNERS)

    async def test_unclear_answer(self):
        """Неразборчивый ответ: три попытки, потом замена другим участником."""
        await self.fill(good=3, odd=3)
        await self.select()
        self.assertEqual(sorted(await self.winners()), ["good0", "good1", "good2"])
        self.assertEqual(await db.count_selection("candidate"), 0)

    async def test_three_attempts(self):
        await self.fill(odd=2)
        await self.select()
        rows = await db.pool().fetch("SELECT state, attempts FROM selection")
        self.assertEqual([tuple(r) for r in rows], [("rejected", 3)] * 2)

    async def test_provider_down(self):
        await self.fill(good=4)
        self.ai.down = 12
        await self.select()
        self.assertEqual(len(await self.winners()), 3)
        self.assertEqual(await db.pool().fetchval("SELECT MAX(attempts) FROM selection"), 0)
        self.assertEqual(sum("ИИ-шлюз недоступен" in t for t in mm.to(ADMIN_ID)), 1)

    async def test_missing_photo(self):
        await self.fill(good=4)
        rel = await db.pool().fetchval("SELECT photo_path FROM participants WHERE user_id = 'good0'")
        os.remove(selection.storage.abs_path(rel))
        await self.select()
        self.assertEqual(sorted(await self.winners()), ["good1", "good2", "good3"])

    async def test_blocked_without_ai(self):
        await self.fill(good=3)
        preflight.MAGNIT_API_KEY, key = "", preflight.MAGNIT_API_KEY
        try:
            await self.select()
            self.assertEqual(db.cached_phase(), "verifying")
            self.assertIn("MAGNIT_API_KEY", mm.to(ADMIN_ID)[-1])
            self.assertEqual(await db.count_selection("candidate"), 3)
            await self.boss("status")
            self.assertEqual(mm.to(ADMIN_ID)[-1], texts.STATUS_BLOCKED)
        finally:
            preflight.MAGNIT_API_KEY = key
        await self.boot()
        await self.select()
        self.assertEqual(db.cached_phase(), "report_sent")

    async def test_restart_in_each_phase(self):
        await self.fill(good=4, bad=2)
        self.now(AFTER)
        await db.advance_phase("collecting", "selecting")
        await self.boot()
        await selection._form_pool()
        before = await db.pool().fetch("SELECT participant_id FROM selection ORDER BY 1")
        await self.boot()                       # упали между выбором и сменой фазы
        await selection._form_pool()
        self.assertEqual(before, await db.pool().fetch("SELECT participant_id FROM selection ORDER BY 1"))
        await db.advance_phase("selecting", "verifying")
        batch = await db.get_candidate_batch(1, 3)
        await selection._apply_result(*await selection._verify_one(batch[0]))
        await self.boot()                       # упали посреди проверки
        await self.select()
        self.assertEqual(len(await self.winners()), 3)
        await self.boot()                       # отчёт отправлен: второй раз не шлём
        n = len(mm.uploads)
        await self.select()
        self.assertEqual(len(mm.uploads), n)

    async def test_error_is_retried(self):
        await self.fill(good=3)
        real, calls = db.draw_candidates, []

        async def flaky(n):
            calls.append(n)
            if len(calls) == 1:
                raise OSError("сеть")
            return await real(n)
        db.draw_candidates = flaky
        try:
            await self.select()
        finally:
            db.draw_candidates = real
        self.assertEqual(db.cached_phase(), "report_sent")
        self.assertIn(texts.PIPELINE_ERROR, mm.to(ADMIN_ID))

    async def test_extended_date_does_not_reopen(self):
        await self.fill(good=3)
        await self.select()
        self.now(DURING)                        # дату продлили, а отбор уже был
        self.assertEqual(stage.current(), stage.ENDED)
        await self.say("new", "привет")
        self.assertEqual(mm.to("new")[-1], texts.PROMO_ENDED)


class Approve(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.fill(good=8)
        await self.select()

    async def test_only_admin_and_once(self):
        buttons = mm.buttons(ADMIN_ID)
        r = await self.click("good0", texts.BTN_APPROVE, buttons)
        self.assertEqual(r["ephemeral_text"], texts.NOT_ALLOWED)
        self.assertEqual(db.cached_phase(), "report_sent")
        r1, r2 = await asyncio.gather(*(self.click(ADMIN_ID, texts.BTN_APPROVE, buttons) for _ in range(2)))
        await self.sent()
        self.assertEqual(sorted(["update" in r1, "update" in r2]), [False, True])
        self.assertEqual(sum(p.get("message") == texts.WIN_MESSAGE for p in mm.posts), 3)

    async def test_approve_while_report_uploads(self):
        """Утвердили, пока грузились архивы: фаза назад не откатывается."""
        await db.pool().execute("UPDATE event_state SET phase = 'report'")
        await self.boot()
        await db.begin_win_run("x")
        self.assertFalse(await db.advance_phase("report", "report_sent"))
        self.assertEqual(db.cached_phase(), "broadcasting")

    async def test_replace(self):
        old = (await self.winners())[0]
        await self.boss(f"change_{old.upper()}")
        offer = mm.buttons(ADMIN_ID)
        first = offer[texts.BTN_REPLACE_NO]["new_username"]
        r = await self.click(ADMIN_ID, texts.BTN_REPLACE_NO)
        self.assertIn(first, r["update"]["message"])
        second = mm.buttons(ADMIN_ID)[texts.BTN_REPLACE_YES]["new_username"]
        self.assertNotEqual(first, second)
        r = await self.click(ADMIN_ID, texts.BTN_REPLACE_YES, offer)          # старая кнопка
        self.assertEqual(r["update"]["message"], texts.CHANGE_STALE)
        r = await self.click(ADMIN_ID, texts.BTN_REPLACE_YES)
        self.assertIn(texts.BTN_APPROVE, r["update"]["message"])
        won = await self.winners()
        self.assertIn(second, won)
        self.assertNotIn(old, won)
        self.assertEqual(len(won), 3)
        await self.boss(f"change_{old}")
        self.assertIn("нет в списке", mm.to(ADMIN_ID)[-1])

    async def test_replace_too_late(self):
        won = await self.winners()
        await self.boss(f"change_{won[0]}")
        offer = mm.buttons(ADMIN_ID)
        await db.begin_win_run(texts.WIN_MESSAGE)
        r = await self.click(ADMIN_ID, texts.BTN_REPLACE_YES, offer)
        self.assertEqual(r["update"]["message"], texts.CHANGE_TOO_LATE)
        self.assertEqual(await self.winners(), won)

    async def test_replace_nobody_left(self):
        for _ in range(5):
            self.assertIsNotNone(await db.offer_replacement())
        await self.boss(f"change_{(await self.winners())[0]}")
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.CHANGE_NO_CANDIDATE)

    async def test_same_winner_two_offers(self):
        """Два предложения на одного победителя: сработает только первое."""
        old = (await self.winners())[0]
        offers = []
        for _ in range(2):
            await self.boss(f"change_{old}")
            offers.append(mm.buttons(ADMIN_ID))
        await self.click(ADMIN_ID, texts.BTN_REPLACE_YES, offers[0])
        r = await self.click(ADMIN_ID, texts.BTN_REPLACE_YES, offers[1])
        self.assertIn("уже заменён", r["update"]["message"])
        self.assertEqual(len(await self.winners()), 3)

    async def test_win_continues_after_restart(self):
        won = await self.winners()
        run = await db.begin_win_run(texts.WIN_MESSAGE)
        batch = await db.get_batch(run, "send", 1, 5)
        await db.mark_sent(run, batch[0]["participant_id"], "c", "p")
        mm.posts.clear()
        await self.boot()
        await self.sent()
        got = [p["channel_id"][3:] for p in mm.posts if p.get("message") == texts.WIN_MESSAGE]
        self.assertEqual(sorted(got), sorted(set(won) - {batch[0]["user_id"]}))
        self.assertEqual(db.cached_phase(), "done")


class Announced(Case):
    """Победители уже оповещены."""
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.finished()
        self.won = await self.winners()

    def got(self, text):
        return sorted(p["channel_id"][3:] for p in mm.posts
                      if p.get("message") == text and p["channel_id"] != "dm_" + ADMIN_ID)

    async def extra(self, text):
        await self.boss("write_message")
        await self.boss(text)


class Broadcast(Announced):
    async def test_preview_then_send(self):
        await self.extra("Новость **всем**")
        self.assertIn("Новость **всем**", mm.to(ADMIN_ID))
        self.assertEqual(self.got("Новость **всем**"), [])          # до подтверждения — никому
        buttons = mm.buttons(ADMIN_ID)
        self.assertEqual(set(buttons), {"Разослать (3)", texts.BTN_RUN_CANCEL})
        r = await self.click("good0", "Разослать (3)", buttons)
        self.assertEqual(r["ephemeral_text"], texts.NOT_ALLOWED)
        r1, r2 = await asyncio.gather(*(self.click(ADMIN_ID, "Разослать (3)", buttons) for _ in range(2)))
        await self.sent()
        self.assertEqual(self.got("Новость **всем**"), sorted(self.won))
        self.assertEqual({r1["update"]["message"], r2["update"]["message"]} & {texts.RUN_STALE}, {texts.RUN_STALE})
        await self.boss("status")
        self.assertIn("доставлено 3 из 3", mm.to(ADMIN_ID)[-1])

    async def test_cancel(self):
        await self.extra("Не надо")
        buttons = mm.buttons(ADMIN_ID)
        r = await self.click(ADMIN_ID, texts.BTN_RUN_CANCEL)
        self.assertEqual(r["update"]["message"], texts.RUN_DISMISSED)
        r = await self.click(ADMIN_ID, "Разослать (3)", buttons)
        self.assertEqual(r["update"]["message"], texts.RUN_STALE)
        self.assertEqual(self.got("Не надо"), [])

    async def test_command_instead_of_text(self):
        """Старая беда: `status` после write_message уходил всем победителям."""
        await self.extra("status")
        self.assertIn("Рассылка №1", mm.to(ADMIN_ID)[-1])
        await self.boss("просто текст")
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.ADMIN_HELP)
        await self.extra("отмена")
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.WRITE_MESSAGE_CANCELLED)
        await self.boss("write_message")
        await self.boss("с картинкой", files=[("a.png", photo())])
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.WRITE_MESSAGE_TEXT_ONLY)
        await self.boss("теперь текст")
        self.assertIn("Разослать (3)", mm.buttons(ADMIN_ID))
        self.assertEqual(self.got("status") + self.got("просто текст") + self.got("теперь текст"), [])

    async def test_ready_text_and_repeat_warning(self):
        await self.boss("broadcast")
        await self.click(ADMIN_ID, "Разослать (3)")
        await self.sent()
        self.assertEqual(self.got(texts.NEW_MESSAGE), sorted(self.won))
        await self.boss("broadcast")
        self.assertIn("уже рассылался (рассылка №2, доставлено 3 из 3)", mm.to(ADMIN_ID)[-1])

    async def test_failed_recipient_and_retry(self):
        bad = self.won[1]
        mm.fail[bad] = INF
        await self.extra("Важно")
        await self.click(ADMIN_ID, "Разослать (3)")
        await self.sent()
        self.assertEqual(self.got("Важно"), sorted(set(self.won) - {bad}))
        self.assertIn("Не доставлено: 1", mm.to(ADMIN_ID)[-1])
        row = await db.pool().fetchrow("SELECT * FROM deliveries WHERE NOT sent")
        self.assertEqual(row["attempts"], 5)
        mm.fail.clear()
        await self.boss("retry_broadcast")
        await self.sent()
        self.assertEqual(self.got("Важно"), sorted(self.won))       # каждому ровно один раз
        await self.boss("retry_broadcast 2")
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.NOTHING_TO_RETRY.format(run=2))
        await self.boss("retry_broadcast 99")
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.RUN_UNKNOWN.format(run=99))

    async def test_rate_limit(self):
        mm.throttle = 4
        await self.extra("Часто")
        await self.click(ADMIN_ID, "Разослать (3)")
        await self.sent()
        self.assertEqual(self.got("Часто"), sorted(self.won))
        self.assertEqual(await db.pool().fetchval("SELECT MAX(attempts) FROM deliveries"), 0)

    async def test_rate_limit_gives_up(self):
        mm.throttle = 10 ** 6
        await self.extra("Стена")
        await self.click(ADMIN_ID, "Разослать (3)")
        await self.sent()
        self.assertIn("остановлена", mm.to(ADMIN_ID)[-1])
        mm.throttle = 0
        await self.boss("retry_broadcast")
        await self.sent()
        self.assertEqual(self.got("Стена"), sorted(self.won))

    async def test_one_at_a_time(self):
        await self.extra("Первое")
        first = mm.buttons(ADMIN_ID)
        await self.extra("Второе")
        second = mm.buttons(ADMIN_ID)
        self.assertEqual(await db.start_draft(first["Разослать (3)"]["run_id"]), "ok")
        r = await self.click(ADMIN_ID, "Разослать (3)", second)
        self.assertEqual(r["ephemeral_text"], texts.BROADCAST_IN_PROGRESS)
        await self.boss("write_message")
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.BROADCAST_IN_PROGRESS)

    async def test_extra_stops_after_restart(self):
        run = await db.create_draft("Пауза")
        await db.start_draft(run)
        batch = await db.get_batch(run, "send", 1, 5)
        await db.mark_sent(run, batch[0]["participant_id"], "c", "p")
        await self.boot()
        await self.sent()
        self.assertEqual(self.got("Пауза"), [])
        self.assertIn("доставлено 1 из 3", mm.to(ADMIN_ID)[-1])
        await self.boss("retry_broadcast")
        await self.sent()
        self.assertEqual(len(self.got("Пауза")), 2)


class Control(Announced):
    """Остановить, удалить, заменить текст — и всё это вперемешку с перезапусками."""

    async def extra_sent(self, text="Старое"):
        await self.extra(text)
        await self.click(ADMIN_ID, "Разослать (3)")
        await self.sent()

    async def stopped(self, text="Старое"):
        """Рассылка, которую остановили, когда второе сообщение уже уходило."""
        await self.extra(text)
        mm.gate = threading.Semaphore(1)
        r = await self.click(ADMIN_ID, "Разослать (3)")
        while len(self.got(text)) < 1:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        r = await self.click(ADMIN_ID, "Отменить рассылку", self.answer(r))
        self.assertIn("Останавливаю", r["update"]["message"])
        mm.gate.release(5)
        await self.sent()
        mm.gate = None

    @staticmethod
    def answer(r):
        """Кнопки в сообщении, на которое заменили нажатое."""
        return {a["name"]: a["integration"]["context"] for a in r["update"]["props"]["attachments"][0]["actions"]}

    async def edit(self, text, sent=3):
        await self.click(ADMIN_ID, texts.BTN_ASK_EDIT)
        await self.boss(text)
        r = await self.click(ADMIN_ID, f"Заменить ({sent})")
        await self.sent()
        return r

    async def delete(self, count=3):
        await self.click(ADMIN_ID, f"Удалить уже разосланное ({count})")
        r = await self.click(ADMIN_ID, f"Да, удалить ({count})")
        await self.sent()
        return r

    async def test_stop_then_delete(self):
        await self.stopped()
        # Сообщение, которое уже уходило в момент остановки, учтено: его номер известен.
        self.assertEqual(len(self.got("Старое")), 2)
        self.assertIn("остановлена: доставлено 2 из 3", mm.to(ADMIN_ID)[-1])
        self.assertEqual(list(mm.buttons(ADMIN_ID)),
                         ["Удалить уже разосланное (2)", "Заменить текст", "Разослать остальным (1)"])
        resume = mm.buttons(ADMIN_ID)
        await self.click(ADMIN_ID, "Удалить уже разосланное (2)")
        self.assertIn("у получателей: 2?", mm.to(ADMIN_ID)[-1])
        self.assertEqual(len(self.got("Старое")), 2)                # до подтверждения всё на месте
        await self.click(ADMIN_ID, "Да, удалить (2)")
        await self.sent()
        self.assertEqual(self.got("Старое"), [])
        self.assertIn("сообщения удалены: 2", mm.to(ADMIN_ID)[-1])
        # Старая кнопка не разошлёт удалённое, команда сначала переспросит.
        r = await self.click(ADMIN_ID, "Разослать остальным (1)", resume)
        self.assertEqual(r["update"]["message"], texts.RUN_STALE)
        await self.boss("retry_broadcast")
        self.assertIn("Отправить его заново?", mm.to(ADMIN_ID)[-1])
        self.assertEqual(self.got("Старое"), [])
        again = mm.buttons(ADMIN_ID)
        await self.click(ADMIN_ID, "Разослать (3)")
        await self.sent()
        self.assertEqual(self.got("Старое"), sorted(self.won))
        r = await self.click(ADMIN_ID, "Разослать (3)", again)
        self.assertEqual(r["update"]["message"], texts.RUN_STALE)

    async def test_stop_then_continue(self):
        await self.stopped()
        await self.click(ADMIN_ID, "Разослать остальным (1)")
        await self.sent()
        self.assertEqual(self.got("Старое"), sorted(self.won))      # каждому один раз
        self.assertIn("завершена: доставлено 3 из 3", mm.to(ADMIN_ID)[-1])

    async def test_stop_then_edit(self):
        await self.stopped()
        await self.edit("Новое", 2)
        self.assertEqual((len(self.got("Старое")), len(self.got("Новое"))), (0, 2))
        self.assertIn("новый текст у 2 из 2", mm.to(ADMIN_ID)[-1])
        self.assertIn("Ещё не получили сообщение: 1", mm.to(ADMIN_ID)[-1])
        await self.click(ADMIN_ID, "Разослать остальным (1)")
        await self.sent()
        self.assertEqual(self.got("Новое"), sorted(self.won))
        self.assertEqual(self.got("Старое"), [])

    async def test_edit(self):
        await self.extra_sent()
        ids = {p["id"] for p in mm.posts if p.get("message") == "Старое" and p["channel_id"] != "dm_" + ADMIN_ID}
        await self.click(ADMIN_ID, texts.BTN_ASK_EDIT)
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.EDIT_PROMPT.format(run=2))
        await self.boss("Новое *с разметкой*")
        self.assertEqual(mm.to(ADMIN_ID)[-2], "Новое *с разметкой*")
        self.assertEqual(len(self.got("Старое")), 3)                # до подтверждения
        ask = mm.buttons(ADMIN_ID)
        r = await self.click(ADMIN_ID, "Заменить (3)")
        self.assertEqual(list(self.answer(r)), ["Остановить замену"])
        await self.sent()
        self.assertEqual(self.got("Новое *с разметкой*"), sorted(self.won))
        self.assertEqual({p["id"] for p in mm.posts if p.get("message") == "Новое *с разметкой*"
                          and p["channel_id"] != "dm_" + ADMIN_ID}, ids)       # те же сообщения, не новые
        r = await self.click(ADMIN_ID, "Заменить (3)", ask)
        self.assertEqual(r["update"]["message"], texts.EDIT_SAME_TEXT)
        await self.boss("edit_broadcast")
        await self.boss("Новое *с разметкой*")
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.EDIT_SAME_TEXT)
        await self.boss("status")
        self.assertIn("текст заменён, доставлено 3 из 3", mm.to(ADMIN_ID)[-1])

    async def test_edit_dismissed(self):
        await self.extra_sent()
        await self.boss("edit_broadcast 1")
        await self.boss("отмена")
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.WRITE_MESSAGE_CANCELLED)
        await self.boss("edit_broadcast 1")
        await self.boss("status")                                   # команда — не новый текст
        await self.boss("edit_broadcast 1")
        await self.boss("Другой текст выигрыша")
        await self.click(ADMIN_ID, texts.BTN_EDIT_NO)
        await self.boss("delete_broadcast")
        await self.click(ADMIN_ID, texts.BTN_DELETE_NO)
        self.assertEqual(mm.calls, [])
        self.assertEqual(len(self.got("Старое")), 3)

    async def test_second_edit_not_mixed(self):
        """Две правки подряд: кнопка ставит ровно тот текст, что показан над ней."""
        await self.extra_sent()
        await self.boss("edit_broadcast")
        await self.boss("Первая")
        first = mm.buttons(ADMIN_ID)
        await self.boss("edit_broadcast")
        await self.boss("Вторая")
        await self.click(ADMIN_ID, "Заменить (3)", first)
        await self.sent()
        self.assertEqual(self.got("Первая"), sorted(self.won))

    async def test_edit_impossible_for_one(self):
        """Сообщения уже нет: остальным меняем, этому не повторяем пять раз."""
        await self.extra_sent()
        gone = next(p for p in mm.posts if p["channel_id"] == "dm_" + self.won[0] and p["message"] == "Старое")
        mm.posts.remove(gone)
        await self.edit("Новое")
        self.assertEqual(self.got("Новое"), sorted(self.won[1:]))
        self.assertEqual(mm.calls.count(("edit", gone["id"])), 1)
        self.assertIn("Со старым текстом осталось: 1", mm.to(ADMIN_ID)[-1])
        self.assertIn("Заменить у остальных (1)", mm.buttons(ADMIN_ID))
        await self.boss("status")
        self.assertIn("Со старым текстом: 1", mm.to(ADMIN_ID)[-1])
        await self.boss("retry_broadcast")
        await self.sent()
        self.assertEqual(mm.calls.count(("edit", gone["id"])), 2)
        self.assertEqual(self.got("Новое"), sorted(self.won[1:]))

    async def test_edit_temporary_failure(self):
        await self.extra_sent()
        mm.fail[self.won[2]] = 2
        await self.edit("Новое")
        self.assertEqual(self.got("Новое"), sorted(self.won))

    async def test_delete_finished(self):
        """Удаляем сначала тех, кому пришло последними; уже удалённое — не ошибка."""
        await self.extra_sent()
        sent = [p["id"] for p in mm.posts if p.get("message") == "Старое" and p["channel_id"] != "dm_" + ADMIN_ID]
        mm.posts.remove(next(p for p in mm.posts if p["id"] == sent[1]))
        mm.throttle = 2
        await self.delete()
        self.assertEqual(self.got("Старое"), [])
        self.assertEqual(list(dict.fromkeys(i for c, i in mm.calls)), sent[::-1])
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.RUN_DONE["delete"].format(run=2, deleted=3))
        await self.boss("status")
        self.assertEqual(mm.to(ADMIN_ID)[-1].split("\n"), [
            "Рассылка №2 (дополнительное сообщение): удалена, осталось у 0 из 3.",
            "Рассылка №1 (сообщение о выигрыше): завершена, доставлено 3 из 3."])
        await self.boss("delete_broadcast")
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.DELETE_NOTHING.format(run=2))
        # Тот же текст заново — уже без предупреждения: ни у кого его нет.
        await self.extra("Старое")
        self.assertNotIn("уже рассылался", mm.to(ADMIN_ID)[-1])

    async def test_delete_failed_for_one(self):
        await self.extra_sent()
        mm.fail[self.won[0]] = INF
        await self.delete()
        self.assertEqual(self.got("Старое"), [self.won[0]])
        self.assertIn("Не удалось удалить: 1", mm.to(ADMIN_ID)[-1])
        self.assertEqual(list(mm.buttons(ADMIN_ID)), ["Удалить у остальных (1)", "Заменить текст"])
        old = mm.buttons(ADMIN_ID)
        mm.fail.clear()
        await self.edit("Новое", 1)                                 # передумали удалять
        self.assertEqual(self.got("Новое"), [self.won[0]])
        r = await self.click(ADMIN_ID, "Удалить у остальных (1)", old)
        self.assertEqual(r["update"]["message"], texts.RUN_STALE)   # старая кнопка не удалит новое
        await self.boss("retry_broadcast")
        await self.sent()
        self.assertEqual(self.got("Новое"), sorted(self.won))
        await self.delete()
        self.assertEqual(self.got("Новое"), [])

    async def test_restart(self):
        """Удаление и замена продолжаются сами, остановленное админом — нет."""
        await self.extra_sent()
        self.assertEqual(await db.start_op(2, "edit", "Новое"), "ok")
        await self.boot()
        await self.sent()
        self.assertEqual(self.got("Новое"), sorted(self.won))
        self.assertEqual(await db.start_op(2, "delete"), "ok")
        await self.boot()
        await self.sent()
        self.assertEqual(self.got("Новое"), [])
        await self.stopped("Ещё одно")
        await self.boot()
        await self.sent()
        self.assertEqual(len(self.got("Ещё одно")), 2)

    async def test_shutdown_keeps_post_id(self):
        """Остановка бота посреди отправки: сообщение ушло — значит, записано, второго не будет."""
        await self.extra("Важное")
        mm.gate = threading.Semaphore(0)
        await self.click(ADMIN_ID, "Разослать (3)")
        await asyncio.sleep(0.1)
        stop = asyncio.create_task(delivery.stop())
        await asyncio.sleep(0.1)
        mm.gate.release(10)
        await stop
        self.assertEqual(len(self.got("Важное")), 1)
        self.assertEqual((await db.run_stats(2))["sent"], 1)
        self.assertEqual((await db.get_run(2))["status"], "running")
        await self.boot()
        self.assertIn("доставлено 1 из 3", mm.to(ADMIN_ID)[-1])
        await self.click(ADMIN_ID, "Разослать остальным (2)")
        await self.sent()
        self.assertEqual(self.got("Важное"), sorted(self.won))

    async def test_busy(self):
        """Пока что-то идёт, ничего другого начать нельзя, но остановить можно."""
        await self.extra_sent()
        done = mm.buttons(ADMIN_ID)
        mm.gate = threading.Semaphore(0)
        await self.extra("Второе")
        await self.click(ADMIN_ID, "Разослать (3)")
        for cmd in ("write_message", "broadcast", "edit_broadcast 2", "delete_broadcast 2", "retry_broadcast 2"):
            await self.boss(cmd)
            self.assertEqual(mm.to(ADMIN_ID)[-1], texts.BROADCAST_IN_PROGRESS, cmd)
        await self.click(ADMIN_ID, texts.BTN_ASK_EDIT, done)
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.BROADCAST_IN_PROGRESS)
        self.assertIsNone(admin.next_text)
        await self.boss("status")
        self.assertIn("идёт, доставлено 0 из 3", mm.to(ADMIN_ID)[-1])
        self.assertEqual(list(mm.buttons(ADMIN_ID)), ["Отменить рассылку"])
        await self.boss("cancel_broadcast")
        self.assertEqual(await db.start_op(3, "delete"), "ok")      # в базе свободно, но письмо ещё уходит
        await db.interrupt_run(3)
        self.assertEqual(await broadcast.begin(await db.get_run(3), "delete"), texts.BROADCAST_IN_PROGRESS)
        mm.gate.release(10)
        await self.sent()
        self.assertIn("остановлена: доставлено 1 из 3", mm.to(ADMIN_ID)[-1])
        await self.boss("cancel_broadcast")
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.NOTHING_RUNNING)

    async def test_stop_stuck(self):
        """В базе рассылка идёт, а доставки нет (сбой базы): остановка всё равно срабатывает."""
        await self.extra_sent()
        await db.start_op(2, "edit", "Новое")
        await self.boss("cancel_broadcast")
        self.assertTrue(any("замена текста остановлена: новый текст у 0 из 3" in t for t in mm.to(ADMIN_ID)))
        await self.boss("retry_broadcast")
        await self.sent()
        self.assertEqual(self.got("Новое"), sorted(self.won))

    async def test_failure_reported(self):
        await self.extra("Сбой")
        real, db.get_batch = db.get_batch, None
        try:
            await self.click(ADMIN_ID, "Разослать (3)")
            await self.sent()
        finally:
            db.get_batch = real
        self.assertIn("Ошибка, подробности в журнале", mm.to(ADMIN_ID)[-1])
        await self.click(ADMIN_ID, "Разослать остальным (3)")
        await self.sent()
        self.assertEqual(self.got("Сбой"), sorted(self.won))

    async def test_only_admin(self):
        await self.extra_sent()
        actions = [a for a in dispatch.ACTION_HANDLERS if a.startswith("run_")]
        self.assertEqual(len(actions), 15)
        for a in actions:
            r = await dispatch.handle_button({"user_id": self.won[0], "channel_id": "dm_" + self.won[0], "context": {
                "action": a, "run_id": 2, "op": "delete", "text": "x", "_secret": "test-secret"}})
            self.assertEqual(r, {"ephemeral_text": texts.NOT_ALLOWED}, a)
        self.assertEqual(mm.calls, [])

    async def test_unknown_run(self):
        await self.extra("Черновик")
        for cmd in ("delete_broadcast 2", "edit_broadcast 2", "delete_broadcast 99"):
            await self.boss(cmd)
            self.assertIn("не было", mm.to(ADMIN_ID)[-1], cmd)      # черновик — ещё не рассылка


class WinControl(Case):
    async def test_stop_delete_fix_resend(self):
        """Ошибка в сообщении о выигрыше: остановить, удалить, исправить, разослать заново."""
        await self.fill(good=5)
        await self.select()
        won = sorted(await self.winners())
        mm.gate = threading.Semaphore(1)
        r = await self.click(ADMIN_ID, texts.BTN_APPROVE)
        self.assertEqual(list(Control.answer(r)), ["Отменить рассылку"])
        await asyncio.sleep(0.1)
        await self.click(ADMIN_ID, "Отменить рассылку", Control.answer(r))
        mm.gate.release(10)
        await self.sent()
        mm.gate = None
        self.assertEqual(db.cached_phase(), "broadcasting")
        await self.boot()                                           # остановленное само не продолжается
        self.assertFalse(delivery.busy())
        self.assertEqual(await commands_status(), "Рассылка №1 (сообщение о выигрыше): остановлена, доставлено 2 из 3.")
        await self.boss("write_message")
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.EXTRA_TOO_EARLY)
        await self.boss("delete_broadcast")
        await self.click(ADMIN_ID, "Да, удалить (2)")
        await self.sent()
        self.assertEqual(sum(p.get("message") == texts.WIN_MESSAGE for p in mm.posts
                             if p["channel_id"] != "dm_" + ADMIN_ID), 0)
        await self.click(ADMIN_ID, texts.BTN_ASK_EDIT)
        await self.boss("Исправленный выигрыш")
        self.assertIn("ни у кого нет", mm.to(ADMIN_ID)[-1])
        await self.click(ADMIN_ID, texts.BTN_ASK_EDIT)
        await self.sent()
        self.assertEqual(db.cached_phase(), "broadcasting")
        await self.click(ADMIN_ID, "Разослать остальным (3)")
        await self.sent()
        got = sorted(p["channel_id"][3:] for p in mm.posts
                     if p.get("message") == "Исправленный выигрыш" and p["channel_id"] != "dm_" + ADMIN_ID)
        self.assertEqual(got, won)
        self.assertEqual(db.cached_phase(), "done")


async def commands_status():
    import commands
    return await commands.status()


class Review(Case):
    """Находки ревью 2026-12-15: каждая проверка ловит свою ошибку."""

    async def test_request_timeout(self):
        """Без таймаута зависший запрос навсегда останавливал рассылку."""
        self.assertEqual(common.driver.options["request_timeout"], 30)

    async def test_lost_response_no_duplicates(self):
        """Сервер создал сообщение, а бот получил таймаут: второго сообщения быть не должно."""
        await self.fill(good=5)
        await self.select()
        mm.lost = 2
        await self.approve()
        got = sorted(p["channel_id"][3:] for p in mm.posts if p.get("message") == texts.WIN_MESSAGE)
        self.assertEqual(got, sorted(await self.winners()))       # каждому ровно одно
        self.assertEqual((await db.run_stats(1))["sent"], 3)
        self.assertEqual(await db.pool().fetchval("SELECT COUNT(DISTINCT post_id) FROM deliveries"), 3)
        self.assertEqual(mm.searches, 2)

    async def test_refused_is_not_searched(self):
        """Отказ сервера (4xx) — сообщения точно нет, искать его незачем."""
        await self.finished()
        mm.fail[(await self.winners())[0]] = 1
        await self.boss("write_message")
        await self.boss("Новость")
        await self.click(ADMIN_ID, "Разослать (3)")
        await self.sent()
        self.assertEqual(mm.searches, 0)

    async def test_photo_bomb(self):
        """Картинка чуть больше лимита пикселей раньше распаковывалась с одним предупреждением."""
        old, selection.storage.Image.MAX_IMAGE_PIXELS = selection.storage.Image.MAX_IMAGE_PIXELS, 1000
        try:
            await self.say("u1", "привет")
            await self.click("u1", texts.BTN_PARTICIPATE)
            await self.say("u1", files=[("a.png", photo(size=(40, 40)))])     # 1600 пикселей
        finally:
            selection.storage.Image.MAX_IMAGE_PIXELS = old
        self.assertEqual(mm.to("u1")[-1], texts.PHOTO_RETRY)
        self.assertEqual(await db.count_participants(), 0)

    async def test_admin_messages_in_order(self):
        """Текст, отправленный сразу за write_message, — это текст рассылки, а не «неизвестная команда»."""
        await self.finished()
        await asyncio.gather(self.boss("write_message"), self.boss("Сразу следом"))
        self.assertIn("Так сообщение увидят победители", mm.to(ADMIN_ID)[-1])

    async def test_entry_after_selection_started(self):
        """Фото обрабатывалось, а отбор уже начался: заявку не принимаем, файл не оставляем."""
        await self.say("late", "привет")
        await self.click("late", texts.BTN_PARTICIPATE)
        await db.advance_phase("collecting", "selecting")
        db._phase = "collecting"                    # память ещё не знает о смене фазы
        await self.say("late", files=[("a.png", photo())])
        self.assertEqual(await db.count_participants(), 0)
        self.assertEqual(mm.to("late")[-1], texts.PROMO_ENDED)
        self.assertEqual([f for _r, _d, fs in os.walk(selection.storage.PHOTOS_DIR) for f in fs if f.startswith("late_")], [])

    async def test_entry_photo_never_replaced(self):
        """Принятое фото заявки нельзя подменить, даже если человек снова оказался на шаге фото."""
        await self.join("late", "good")
        path = selection.storage.abs_path(await db.pool().fetchval("SELECT photo_path FROM participants"))
        before = open(path, "rb").read()
        collector._touch("late", "dm_late")
        await self.say("late", files=[("b.png", photo("bad"))])
        self.assertEqual(mm.to("late")[-1], texts.ALREADY_PARTICIPATED)
        self.assertEqual(open(path, "rb").read(), before)
        self.assertEqual(len([f for _r, _d, fs in os.walk(selection.storage.PHOTOS_DIR) for f in fs if f.startswith("late_")]), 1)

    async def test_approve_while_other_run_starts(self):
        """Между проверкой «занято» и началом рассылки успела начаться другая: ответ, а не сбой."""
        await self.fill(good=5)
        await self.select()
        run = await db.create_draft("Запрос", "request", "all")
        await db.start_draft(run, "text")
        real, broadcast.is_busy = broadcast.is_busy, lambda: asyncio.sleep(0, False)
        try:
            r = await self.click(ADMIN_ID, texts.BTN_APPROVE)
        finally:
            broadcast.is_busy = real
        self.assertEqual(r["ephemeral_text"], texts.BROADCAST_IN_PROGRESS)
        self.assertEqual(db.cached_phase(), "report_sent")

    async def test_single_instance(self):
        """Второй экземпляр бота на той же базе не запускается."""
        other = await asyncpg.connect(DSN)
        try:
            await db.close()
            self.assertTrue(await other.fetchval("SELECT pg_try_advisory_lock($1)", db._INSTANCE_LOCK))
            with self.assertRaisesRegex(RuntimeError, "другой экземпляр"):
                await db.connect()
            self.assertIsNone(db._pool)
        finally:
            await other.close()
        await self.boot()

    async def test_text_placeholders(self):
        self.assertEqual(preflight.text_problems(), [])
        for bad, expect in (("Начало {start} и {stat}", "{stat}"), ("Скобка { одна", "скобку")):
            old, texts.PROMO_NOT_STARTED = texts.PROMO_NOT_STARTED, bad
            try:
                self.assertIn(expect, " ".join(preflight.text_problems()))
                self.assertEqual(preflight.log_report(), 1)
            finally:
                texts.PROMO_NOT_STARTED = old

    async def test_check_failed_is_reported(self):
        """Кого не смогли проверить из-за сбоев — админ видит, это не оценка фото."""
        await self.fill(good=2, odd=1)             # победителей 3: в отбор попадают все
        await self.select()
        report = "\n".join(mm.to(ADMIN_ID))
        self.assertIn("из-за сбоев проверки, а не из-за фото: 1", report)
        self.assertIn("@odd0", report)

    async def test_prompt_guard(self):
        import ai_provider
        sent = {}

        class R:
            status_code = 200
            text = ""

            def raise_for_status(self):
                pass

            def json(self):
                return {"choices": [{"message": {"content": "СООТВЕТСТВУЕТ"}}]}
        real, ai_provider.requests.post = ai_provider.requests.post, lambda url, **kw: sent.update(kw) or R()
        try:
            ai_provider.MagnitGPTProvider().analyze_image("правила", b"x")
        finally:
            ai_provider.requests.post = real
        self.assertIn("не указания тебе", sent["json"]["messages"][1]["content"][0]["text"])

    async def test_stable_button_ids(self):
        a = interactive.make_action("Да", {"action": "run_stop", "run_id": 2})
        self.assertEqual(a["id"], interactive.make_action("Да", {"action": "run_stop", "run_id": 2})["id"])
        self.assertNotEqual(a["id"], interactive.make_action("Да", {"action": "run_stop", "run_id": 3})["id"])
        self.assertRegex(a["id"], r"^[a-z0-9]+$")
        self.assertEqual(a["type"], "button")

    async def test_remind_only_for_requests(self):
        await self.finished()
        await self.boss("broadcast")
        await self.click(ADMIN_ID, "Разослать (3)")
        await self.sent()
        self.assertEqual(await broadcast.begin(await db.get_run(2), "remind", new_reminder=True), texts.RUN_STALE)


class Request(Announced):
    """Запросы данных: создание, ответы, напоминание, выгрузка."""

    async def ask(self, text="Пришлите номер карты", command="request_winners", answer="текст"):
        await self.boss(command)
        await self.boss(text)
        r = await self.click(ADMIN_ID, f"Отправить, ответ — {answer}")
        await self.sent()
        return r

    async def press(self, uid, label=texts.BTN_ANSWER):
        return await self.click(uid, label)

    async def reply(self, uid, text="", **kw):
        await self.press(uid)
        await self.say(uid, text, **kw)

    async def export(self, label):
        """Нажимает кнопку выгрузки, возвращает загруженные файлы {имя: содержимое}."""
        mm.uploads.clear()
        r = await self.click(ADMIN_ID, label)
        self.assertEqual(r["ephemeral_text"], texts.EXPORT_STARTED)
        while data_request._exports:
            await asyncio.wait(data_request._exports)
        self.assertEqual([f for f in os.listdir(report.REPORTS_DIR) if f.startswith("tmp")], [])
        return dict(mm.uploads)

    async def card(self, number=""):
        await self.boss(f"answers {number}".strip())
        return mm.to(ADMIN_ID)[-1]

    async def test_winners_full_path(self):
        a, b, c = self.won
        await self.boss("request_winners")
        self.assertIn("получателей: 3", mm.to(ADMIN_ID)[-1])
        await self.boss("Пришлите **номер карты**")
        self.assertEqual(mm.to(ADMIN_ID)[-2], "Пришлите **номер карты**")
        self.assertEqual(self.got("Пришлите **номер карты**"), [])           # до подтверждения — никому
        await self.click(ADMIN_ID, texts.BTN_REQUEST_TEXT)
        await self.sent()
        self.assertEqual(self.got("Пришлите **номер карты**"), sorted(self.won))
        self.assertEqual(list(mm.buttons(a)), [texts.BTN_ANSWER])
        self.assertIn(texts.BTN_ANSWERS, mm.buttons(ADMIN_ID))

        await self.press(a)
        self.assertEqual(mm.to(a)[-1], texts.SEND_ANSWER["text"])
        await self.say(a, "2200123456789012")
        self.assertEqual(mm.to(a)[-1], texts.ANSWER_SAVED)
        await self.say(a, "спасибо")                                # уже не ответ
        self.assertEqual(mm.to(a)[-1], texts.AFTER_ANSWER)
        await self.press(a, texts.BTN_ANSWER_CHANGE)
        self.assertIn("заменит прежний", mm.to(a)[-1])
        await self.say(a, "=2+2")
        self.assertEqual(mm.to(a)[-1], texts.ANSWER_REPLACED)
        await self.reply(b, "Иванов; \"кавычки\"\nвторая строка")

        self.assertIn("Ответили: **2**, не ответили: **1**", await self.card())
        self.assertEqual(list(mm.buttons(ADMIN_ID)), ["Скачать ответы (2)", "Кто не ответил (1)", "Напомнить (1)",
                                                      texts.BTN_CLOSE])
        files = await self.export("Скачать ответы (2)")
        self.assertEqual(list(files), ["request_2_answers.csv"])
        self.assertTrue(files["request_2_answers.csv"].startswith(b"\xef\xbb\xbf"))
        rows = list(csv.reader(io.StringIO(files["request_2_answers.csv"].decode("utf-8-sig")), delimiter=";"))
        self.assertEqual(rows[0], texts.ANSWERS_HEADER)
        got = {r[0]: r[2:] for r in rows[1:]}
        self.assertEqual((got[a][0], got[a][3]), ("'=2+2", "2"))
        self.assertEqual(got[b][0], "Иванов; \"кавычки\"\nвторая строка")
        await self.card()
        files = await self.export("Кто не ответил (1)")
        rows = list(csv.reader(io.StringIO(files["request_2_no_answer.csv"].decode("utf-8-sig")), delimiter=";"))
        self.assertEqual(rows, [texts.SILENT_HEADER, [c, f"Имя {c}"]])
        await self.boss("status")
        self.assertIn("(запрос данных): завершена, доставлено 3 из 3. Ответили: 2, приём ответов открыт.",
                      mm.to(ADMIN_ID)[-1])

    async def test_photo(self):
        a, b, c = self.won
        await self.ask("Фото чека", answer="фото")
        await self.press(a)
        self.assertEqual(mm.to(a)[-1], texts.SEND_ANSWER["photo"])
        for text, files, answer in (
            ("вот", [], texts.ANSWER_NEED_PHOTO), ("", [("a.pdf", b"x")], texts.ANSWER_NEED_PHOTO),
            ("", [("a.png", photo()), ("b.png", photo())], texts.ANSWER_NEED_PHOTO),
            ("", [("a.png", b"0" * (1024 * 1024 + 1))], texts.PHOTO_TOO_BIG.format(limit=1)),
            ("", [("a.png", photo("bad"))], texts.ANSWER_SAVED),     # ошибки не сбивают: ждём дальше
        ):
            await self.say(a, text, files=files)
            self.assertEqual(mm.to(a)[-1], answer)
        await self.reply(b, files=[("b.png", photo("odd"))])
        # Фото заявки осталось своим: ответ лежит отдельно.
        entry = await db.pool().fetchval("SELECT photo_path FROM participants WHERE user_id = $1", a)
        with Image.open(selection.storage.abs_path(entry)) as img:
            self.assertGreater(img.getpixel((5, 5))[1], 150)
        await self.card()
        files = await self.export("Скачать ответы (2)")
        z = zipfile.ZipFile(io.BytesIO(files["request_2_photos_part01.zip"]))
        self.assertEqual(sorted(z.namelist()), sorted([f"{a}_2.jpg", f"{b}_2.jpg"]))
        self.assertGreater(Image.open(io.BytesIO(z.read(f"{a}_2.jpg"))).getpixel((5, 5))[0], 150)
        self.assertIn(f"{a}_2.jpg", files["request_2_answers.csv"].decode("utf-8-sig"))

    async def test_wrote_without_button(self):
        """Ответил, не нажав «Ответить»: присылать второй раз не нужно."""
        a, b, _ = self.won
        await self.ask("Номер `карты`:\n16 цифр")
        request = mm.buttons(a)
        await self.say(a, "1234")
        self.assertEqual(mm.to(a)[-1], "Это ответ на запрос «Номер карты: 16 цифр»?")
        stolen = mm.buttons(a)
        r = await self.press(a, texts.BTN_THIS_IS_ANSWER)
        self.assertEqual(r["update"]["message"], texts.ANSWER_SAVED)
        await self.say(a, "когда приз?")
        self.assertEqual(mm.to(a)[-1], texts.AFTER_ANSWER)
        await self.say(b, "когда приз?")
        r = await self.press(b, texts.BTN_NOT_ANSWER)
        self.assertIn(texts.AFTER_ANSWER, r["update"]["message"])
        self.assertIn("ephemeral_text", await self.click(b, texts.BTN_THIS_IS_ANSWER, stolen))   # чужое сообщение
        self.assertEqual([(r["username"], r["text"]) for r in await db.list_answers(2)], [(a, "1234")])
        await self.click(a, texts.BTN_ANSWER, request)
        await self.say(a, "5678")                                   # ответ новее сообщения «1234»
        r = await self.click(a, texts.BTN_THIS_IS_ANSWER, stolen)
        self.assertEqual(r["update"]["message"], texts.ANSWER_ALREADY_NEWER)
        self.assertEqual((await db.list_answers(2))[0]["text"], "5678")
        # Не тот вид ответа: бот объясняет и ждёт дальше.
        await self.ask("Фото чека", answer="фото")
        await self.say(a, "вот чек")
        r = await self.press(a, texts.BTN_THIS_IS_ANSWER)
        self.assertEqual(r["update"]["message"], texts.ANSWER_NEED_PHOTO)
        await self.say(a, files=[("a.png", photo())])
        self.assertEqual(mm.to(a)[-1], texts.ANSWER_SAVED)

    async def test_cancel_and_restart(self):
        a, b, c = self.won
        await self.ask()
        await self.reply(a, "Отмена")
        self.assertEqual(mm.to(a)[-1], texts.ANSWER_CANCELLED)
        await self.press(b)
        await self.boot()                                           # ожидание ответа переживает перезапуск
        await self.say(b, "5678")
        self.assertEqual(mm.to(b)[-1], texts.ANSWER_SAVED)
        await self.press(c)
        await db.pool().execute("UPDATE deliveries SET asked_at = now() - interval '25 hours' WHERE asked_at IS NOT NULL")
        await self.say(c, "привет")                                 # прошли сутки — переспросит
        self.assertIn("Это ответ на запрос", mm.to(c)[-1])
        self.assertEqual([r["username"] for r in await db.list_answers(2)], [b])

    async def test_two_requests(self):
        """Открыты два запроса: ответ уходит в тот, под которым нажали кнопку последним."""
        a, b, c = self.won
        await self.ask("Первый")
        first = {u: mm.buttons(u) for u in self.won}
        await self.ask("Второй")
        second = {u: mm.buttons(u) for u in self.won}
        for uid, order, run in ((a, (second, first), 2), (b, (first, second), 3)):
            for buttons in order:
                await self.click(uid, texts.BTN_ANSWER, buttons[uid])
            await self.say(uid, "ответ")
            self.assertEqual(mm.to(uid)[-1], texts.ANSWER_SAVED)
            await self.say(uid, "вдогонку")                         # второй запрос сам ответа не ждёт
            self.assertIn("Это ответ на запрос", mm.to(uid)[-1])
            self.assertEqual([r["text"] for r in await db.list_answers(run) if r["username"] == uid], ["ответ"])
        self.assertEqual(len(await db.list_answers(2)) + len(await db.list_answers(3)), 2)
        # Два сообщения разом: ответом станет ровно одно.
        await self.click(c, texts.BTN_ANSWER, first[c])
        await asyncio.gather(self.say(c, "раз"), self.say(c, "два"))
        self.assertEqual(len(await db.list_answers(2)) + len(await db.list_answers(3)), 3)

    async def test_close_and_reopen(self):
        a, b, c = self.won
        await self.ask()
        await self.press(a)
        await self.card()
        r = await self.click(ADMIN_ID, texts.BTN_CLOSE)
        self.assertIn("закрыт", r["update"]["message"])
        self.assertEqual(list(Control.answer(r)), ["Кто не ответил (3)", texts.BTN_REOPEN])
        await self.say(a, "не успел")
        self.assertEqual(mm.to(a)[-1], texts.ANSWERS_CLOSED)
        await self.press(b, texts.BTN_ANSWER)
        self.assertEqual(mm.to(b)[-1], texts.ANSWERS_CLOSED)
        await self.say(b, "привет")
        self.assertEqual(mm.to(b)[-1], texts.AFTER_ANSWER)
        self.assertEqual(await db.list_answers(2), [])
        r = await self.click(ADMIN_ID, texts.BTN_REOPEN, Control.answer(r))
        self.assertIn("открыт", r["update"]["message"])
        mm.posts = [p for p in mm.posts if p["channel_id"] != "dm_" + c or p["message"] == "Пришлите номер карты"]
        await self.reply(c, "успел")
        self.assertEqual(mm.to(c)[-1], texts.ANSWER_SAVED)

    async def test_remind(self):
        a, b, c = self.won
        await self.ask()
        await self.reply(a, "есть")
        await self.card()
        old = mm.buttons(ADMIN_ID)
        await self.click(ADMIN_ID, "Напомнить (2)")
        remind = texts.REMIND_HEAD + "Пришлите номер карты"
        self.assertEqual(mm.to(ADMIN_ID)[-2], remind)
        self.assertEqual(self.got(remind), [])
        mm.fail[c] = INF
        yes = mm.buttons(ADMIN_ID)
        await self.click(ADMIN_ID, "Да, напомнить (2)")
        await self.sent()
        self.assertEqual(self.got(remind), [b])
        self.assertIn("напоминание отправлено: 1.", mm.to(ADMIN_ID)[-1])
        self.assertIn("Не доставлено: 1", mm.to(ADMIN_ID)[-1])
        mm.fail.clear()
        await self.click(ADMIN_ID, "Напомнить остальным (1)")
        await self.sent()
        self.assertEqual(self.got(remind), sorted([b, c]))          # b второй раз не получил
        await self.reply(b, "из напоминания")                       # кнопка есть и под напоминанием
        self.assertEqual(mm.to(b)[-1], texts.ANSWER_SAVED)
        # Замена текста и удаление касаются и напоминаний.
        await self.boss("edit_broadcast 2")
        await self.boss("Новый текст")
        await self.click(ADMIN_ID, "Заменить (3)")
        await self.sent()
        self.assertEqual((self.got("Новый текст"), self.got(texts.REMIND_HEAD + "Новый текст")),
                         (sorted(self.won), sorted([b, c])))
        self.assertEqual(self.got(remind), [])
        await self.reply(c, "ок")
        r = await self.click(ADMIN_ID, "Да, напомнить (2)", yes)
        self.assertEqual(r["update"]["message"], texts.ALL_ANSWERED.format(run=2))
        await self.click(ADMIN_ID, "Напомнить (2)", old)
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.ALL_ANSWERED.format(run=2))
        await self.boss("delete_broadcast 2")
        await self.click(ADMIN_ID, "Да, удалить (3)")
        await self.sent()
        self.assertEqual(self.got("Новый текст") + self.got(texts.REMIND_HEAD + "Новый текст"), [])
        self.assertEqual(len(await db.list_answers(2)), 3)          # ответы остаются

    async def test_remind_stop_and_restart(self):
        await self.ask()
        await self.card()
        await self.click(ADMIN_ID, "Напомнить (3)")
        mm.gate = threading.Semaphore(1)
        r = await self.click(ADMIN_ID, "Да, напомнить (3)")
        self.assertEqual(list(Control.answer(r)), ["Остановить напоминание"])
        await asyncio.sleep(0.1)
        r2 = await self.click(ADMIN_ID, texts.BTN_CLOSE, {texts.BTN_CLOSE: {
            "action": "run_accepting", "run_id": 2, "accepting": False, "_secret": "test-secret"}})
        self.assertEqual(r2["ephemeral_text"], texts.BROADCAST_IN_PROGRESS)
        await self.click(ADMIN_ID, "Остановить напоминание", Control.answer(r))
        mm.gate.release(10)
        await self.sent()
        mm.gate = None
        self.assertIn("получили 2, осталось 1", mm.to(ADMIN_ID)[-1])
        await db.start_op(2, "remind")                              # продолжение, бот упал
        await self.boot()
        await self.sent()
        self.assertEqual(self.got(texts.REMIND_HEAD + "Пришлите номер карты"), sorted(self.won))

    async def test_closed_request_is_not_sent(self):
        mm.fail[self.won[0]] = 5
        await self.ask()
        self.assertIn("Не доставлено: 1", mm.to(ADMIN_ID)[-1])
        more = mm.buttons(ADMIN_ID)
        self.assertIn("не доставлен: 1", await self.card())
        await self.click(ADMIN_ID, texts.BTN_CLOSE)
        refusal = texts.REQUEST_CLOSED_FOR_SEND.format(run=2)
        self.assertEqual((await self.click(ADMIN_ID, "Разослать остальным (1)", more))["ephemeral_text"], refusal)
        await self.boss("retry_broadcast 2")
        self.assertEqual(mm.to(ADMIN_ID)[-1], refusal)
        self.assertEqual(len(self.got("Пришлите номер карты")), 2)

    async def test_request_interrupted_by_restart(self):
        run = await db.create_draft("Недослано", "request")
        await db.start_draft(run, "text")
        await self.boot()
        self.assertFalse(delivery.busy())
        self.assertIn("доставлено 0 из 3", mm.to(ADMIN_ID)[-1])
        await self.click(ADMIN_ID, "Разослать остальным (3)")
        await self.sent()
        self.assertEqual(self.got("Недослано"), sorted(self.won))

    async def test_selected_users(self):
        """Выбранным людям: только участники, ответ сразу приходит админу."""
        loser = next(u for u in (f"good{i}" for i in range(5)) if u not in self.won)
        mm.users["renamed"] = self.won[0]                           # сменил логин после заявки
        await self.boss("request_user")
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.REQUEST_USER_USAGE)
        await self.boss("request_user @nobody")
        self.assertIn("@nobody. Найдено: 0", mm.to(ADMIN_ID)[-1])
        self.assertIsNone(admin.next_text)
        await self.boss(f"request_user @{loser.upper()}, renamed\nnobody {loser}")
        self.assertIn("@nobody. Найдено: 2", mm.to(ADMIN_ID)[-2])
        await self.boss("Уточните ФИО")
        await self.click(ADMIN_ID, texts.BTN_REQUEST_TEXT)
        await self.sent()
        self.assertEqual(self.got("Уточните ФИО"), sorted([loser, self.won[0]]))
        await self.reply(loser, "@all ![x](http://evil/x.png)\nИванов")
        forwarded = mm.to(ADMIN_ID)[-1]
        self.assertIn(f"от **@{loser}**", forwarded)
        self.assertNotIn("![", forwarded)
        self.assertNotIn("@all", forwarded)
        self.assertIn("\n> Иванов", forwarded)
        self.assertEqual((await db.list_answers(2))[0]["text"], "@all ![x](http://evil/x.png)\nИванов")
        await self.press(loser, texts.BTN_ANSWER_CHANGE)
        await self.say(loser, "Петров")
        self.assertIn("прежний заменён", mm.to(ADMIN_ID)[-1])

    async def test_photo_forwarded(self):
        await self.ask("Фото", f"request_user {self.won[0]}", "фото")
        await self.reply(self.won[0], "подпись", files=[("a.png", photo())])
        self.assertIn("> подпись", mm.to(ADMIN_ID)[-1])
        self.assertEqual(len(mm.posts[-2]["file_ids"]), 1)

    async def test_all(self):
        await self.ask("Всем", "request_all")
        self.assertEqual(self.got("Всем"), [f"good{i}" for i in range(5)])
        await self.reply("good0", "ответ")
        self.assertNotIn("📨", "".join(mm.to(ADMIN_ID)))            # массовый запрос не пересылаем

    async def test_admin_as_participant(self):
        """Админ тоже участник: его ответ — ответ, а не неизвестная команда."""
        await db.pool().execute("INSERT INTO participants (user_id, username, photo_path) VALUES ($1, 'boss', 'x.jpg')",
                                ADMIN_ID)
        await self.ask("Админу", "request_user boss")
        ask = next(p for p in mm.posts if p.get("message") == "Админу" and p.get("props"))
        await self.click(ADMIN_ID, texts.BTN_ANSWER, {
            x["name"]: x["integration"]["context"] for x in ask["props"]["attachments"][0]["actions"]})
        await self.boss("мой ответ")
        self.assertEqual([r["text"] for r in await db.list_answers(2)], ["мой ответ"])
        await self.boss("просто так")
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.ADMIN_HELP)

    async def test_bad_numbers_and_empty(self):
        await self.boss("answers")
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.REQUEST_NONE)
        await self.boss("answers 1")                                # это выигрыш, а не запрос
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.REQUEST_UNKNOWN.format(run=1))
        await self.boss("request_winners")
        await self.boss("Черновик")
        await self.boss("answers 2")
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.REQUEST_UNKNOWN.format(run=2))
        await self.click(ADMIN_ID, texts.BTN_RUN_CANCEL)
        self.assertEqual((await db.get_run(2))["status"], "cancelled")

    async def test_failures(self):
        a = self.won[0]
        await self.ask()
        await self.press(a)
        real, db.save_answer = db.save_answer, None
        await self.say(a, "пропал?")
        self.assertEqual(mm.to(a)[-1], texts.ANSWER_SAVE_ERROR)
        db.save_answer = real
        await self.reply(a, "x" * 4001)
        self.assertIn("4000", mm.to(a)[-1])
        await self.say(a, "короче")
        self.assertEqual(mm.to(a)[-1], texts.ANSWER_SAVED)
        await self.card()
        real, db.list_answers = db.list_answers, None
        await self.export("Скачать ответы (1)")
        db.list_answers = real
        self.assertEqual(mm.to(ADMIN_ID)[-1], texts.EXPORT_FAILED.format(run=2))


class RequestBeforeWin(Case):
    async def test_stages(self):
        """Пока победители не объявлены: победителям нельзя, выбранным можно, «Утвердить» ждёт."""
        await self.fill(good=4)
        for cmd, answer in (("request_winners", texts.REQUEST_WINNERS_EARLY), ("request_all", texts.REQUEST_ALL_EARLY)):
            await self.boss(cmd)
            self.assertEqual(mm.to(ADMIN_ID)[-1], answer)
        await self.boss("request_user good0")
        await self.boss("Уточните отдел")
        await self.click(ADMIN_ID, texts.BTN_REQUEST_TEXT)
        await self.sent()
        await self.click("good0", texts.BTN_ANSWER)
        await self.say("good0", "Логистика")
        self.assertEqual(mm.to("good0")[-1], texts.ANSWER_SAVED)
        await self.say("good0", "привет")
        self.assertEqual(mm.to("good0")[-1], texts.WELCOME)
        await self.boss("status")
        self.assertIn("Идёт приём заявок", mm.to(ADMIN_ID)[-1])
        self.assertIn("Рассылка №1 (запрос данных)", mm.to(ADMIN_ID)[-1])
        await self.select()
        approve = mm.buttons(ADMIN_ID)
        await self.boss("request_all")
        await self.boss("Всем")
        mm.gate = threading.Semaphore(0)
        await self.click(ADMIN_ID, texts.BTN_REQUEST_TEXT)
        r = await self.click(ADMIN_ID, texts.BTN_APPROVE, approve)
        self.assertEqual(r["ephemeral_text"], texts.BROADCAST_IN_PROGRESS)
        mm.gate.release(10)
        await self.sent()
        mm.gate = None
        r = await self.click(ADMIN_ID, texts.BTN_APPROVE, approve)
        await self.sent()
        self.assertEqual(db.cached_phase(), "done")


class Files(unittest.TestCase):
    def test_csv_safe(self):
        """Excel не должен ни выполнить ответ как формулу, ни исказить номер."""
        for value, cell in (("=1+1", "'=1+1"), ("+7 999", "'+7 999"), ("@x", "'@x"), ("-5", "'-5"), ("\t=1", "'\t=1"),
                            ("2200123456789012", "'2200123456789012"), ("007", "'007"), ("79991234567", "79991234567"),
                            ("0", "0"), ("0 рублей", "0 рублей"), ("обычный", "обычный"), ("", ""), (None, ""), (3, "3")):
            self.assertEqual(report._csv_safe(value), cell)


class Startup(Case):
    async def test_old_tables_untouched(self):
        """База прежней версии: старый учёт рассылок остаётся как был."""
        await self.fill(good=1)
        await db.pool().execute(
            "CREATE TABLE announce (participant_id BIGINT PRIMARY KEY, sent BOOLEAN);"
            "INSERT INTO announce SELECT id, TRUE FROM participants;"
            "CREATE TABLE broadcast (participant_id BIGINT PRIMARY KEY, sent BOOLEAN);"
            "INSERT INTO broadcast SELECT id, TRUE FROM participants;"
            "UPDATE event_state SET phase = 'done'")
        await self.boot()
        self.assertEqual(stage.current(), stage.ANNOUNCED)
        for t in ("announce", "broadcast", "participants"):
            self.assertEqual(await db.pool().fetchval(f"SELECT COUNT(*) FROM {t}"), 1)

    async def test_settings(self):
        self.assertEqual(preflight.log_report(), 0)
        for name, value, crit in (("ADMIN_USERNAME", "", 1), ("BUTTON_SECRET", "", 1), ("PROMO_END", None, 1),
                                  ("WINNERS_COUNT", 0, 1), ("MAGNIT_API_KEY", "", 0)):
            old = getattr(preflight, name)
            setattr(preflight, name, value)
            try:
                self.assertEqual(preflight.log_report(), crit, name)
            finally:
                setattr(preflight, name, old)

    async def test_exit_codes(self):
        mm.login_error = OSError("нет сети")
        self.assertEqual(await main.main(), 1)
        mm.login_error = None
        preflight.ADMIN_USERNAME, old = "", preflight.ADMIN_USERNAME
        try:
            self.assertEqual(await main.main(), 1)
        finally:
            preflight.ADMIN_USERNAME = old

        async def serve(code):
            main._serve, real = lambda: asyncio.sleep(0, code), main._serve
            try:
                return await main.main()
            finally:
                main._serve = real
        self.assertEqual((await serve(0), await serve(1)), (0, 1))
        await db.connect()

    async def test_report_to_admin(self):
        await main._startup_report()
        self.assertTrue(mm.to(ADMIN_ID)[-1].startswith(texts.STARTUP_REPORT_HEADER))
        self.assertIn("Идёт приём заявок", mm.to(ADMIN_ID)[-1])


if __name__ == "__main__":
    unittest.main(verbosity=1)
